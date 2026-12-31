"""Multi-round tool loop that turns a chat turn into staged checklist proposals (package-internal)."""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import HTTPException

from app.ai.adherence_check import ADHERENCE_MAX_TOKENS
from app.ai.teacher_judge import chat_transport
from app.ai.teacher_judge._types import VLLMMetrics
from app.ai.teacher_judge.chat_transport import (
    MAX_CHAT_COMPLETION_TOKENS,
    assistant_message,
    charge_missing_completion_usage,
    merge_vllm_metrics,
)
from app.ai.teacher_judge.check_plan_contract import TYPED_STEP_REPAIR_HINT
from app.ai.teacher_judge.proposal_dispatch import ToolTurnState
from app.ai.teacher_judge.proposal_replies import tool_error_reply
from app.ai.teacher_judge.proposal_rules import (
    finalizer_completion_blockers,
    normalized_title_key,
)
from app.ai.teacher_judge.proposal_tool_calls import (
    LoopState,
    function_choice,
    normalize_tool_calls,
    run_tool_call,
)
from app.ai.teacher_judge.proposal_tools import (
    CREATE_CHECKLIST_ITEM_TOOL_NAME,
    EDIT_CHECKLIST_ITEM_TOOL_NAME,
    GET_CHECKLIST_ITEM_TOOL_NAME,
    LIST_CHECKLIST_TOOL_NAME,
    PROPOSAL_TOOL_NAMES,
    build_proposal_tools,
)
from app.ai.teacher_judge.reply_payload import (
    contains_embedded_tool_call,
    parse_chat_reply_payload,
    reply_payload_object,
    structured_requirement_needs_candidate,
    structured_requirement_target_item,
)
from app.ai.teacher_judge.rubric_normalization import rubric_context_data
from app.ai.teacher_judge.schemas import TeacherJudgeRubricItem
from app.ai.utils import apply_thinking_control
from app.infrastructure.ai.vllm_client import VLLMTruncatedError
from app.models.teacher_judge_template_command import TeacherJudgeTemplateCommand

logger = logging.getLogger(__name__)


_JSON_REPLY_REPAIR_INSTRUCTION = (
    "上一則回覆不是 JSON，未被採用。把同一內容改寫成「最終回覆格式」規定的 JSON 物件，只輸出 JSON；"
    "reply 保留原本要對老師說的話，proposal_status 依本輪工具結果填寫。"
)


_READY_REMINDER_INSTRUCTION = (
    "上一則回覆標示 ready 或寫成已建立提案，但本輪沒有任何成功的提案工具呼叫，未被採用。"
    "下一步三選一：需求完整時呼叫 create_checklist_item 或 edit_checklist_item；"
    "缺資訊時把 proposal_status 改為 needs_information，並在 reply 說明缺什麼；"
    "不支援取證時改為 unsupported。"
)


_MAX_READY_REMINDERS = 2

_PLAIN_REPLY_INSTRUCTION = (
    "工具階段已結束，本輪不再提供工具。依已取得的資料輸出非空的 reply 與 proposal_status，"
    "說明已建立的提案、要老師補充的資訊或無須修改的依據；尚未細查的項目寫明未完成，不寫成檢查通過。"
)

_PENDING_ERROR_INSTRUCTION = (
    "上一則回覆是文字，但仍有 retryable=true 的工具錯誤未修正，未被採用。"
    "依該工具結果的 issues 與 repair_hint 修正參數，再呼叫一次工具。"
)

# 剩餘額度低於此值時，工具呼叫或 JSON 回覆幾乎必然被截斷成 502；
# 此時直接以已取得的 staged_ops／原文收尾，而不是再發一個注定失敗的請求。
_MIN_REMAINING_TOKENS = 256

_UNKNOWN_TOOL_ERROR = (
    "工具「{name}」不存在。可用工具只有 list_checklist、get_checklist_item、"
    "create_checklist_item、edit_checklist_item；最終回覆請直接在 content 輸出 JSON，不要呼叫工具。"
)

_STAGED_REVISIT_ERROR = (
    "本輪提案已建立，不需要再列出、讀取或修改；請停止呼叫工具，"
    "下一則訊息不帶工具呼叫，直接在 content 依「最終回覆格式」輸出 JSON。"
)

_TRUNCATION_BATCH_INSTRUCTION = (
    "上一輪輸出達到上限被截斷，未被採用。請改為每一輪最多呼叫 3 個 "
    "create_checklist_item 或 edit_checklist_item；list_checklist 與 "
    "get_checklist_item 不受此限，可在同一輪一次讀取多個項目。"
    "依序分批處理尚未完成的寫入項目；已 staged 的提案不要重送，"
    "只補上尚未建立的項目。"
)

_MAX_TRUNCATION_RETRIES = 1


def _empty_metrics() -> VLLMMetrics:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "elapsed_seconds": 0.0,
        "tokens_per_second": 0.0,
        "usage_reported": True,
        "response_model": None,
    }


def _build_base_request(
    payload_data: dict[str, Any],
    *,
    machine_entries: list[dict[str, Any]] | None,
    chat_mode: bool,
    rubric_available: bool,
    require_rubric: bool,
) -> dict[str, Any]:
    base_request = dict(payload_data)
    base_request.pop("messages", None)
    if rubric_available:
        base_request["tools"] = build_proposal_tools(
            machine_entries,
            chat=chat_mode,
        )
        base_request["tool_choice"] = (
            function_choice(LIST_CHECKLIST_TOOL_NAME) if require_rubric else "auto"
        )
        base_request.pop("response_format", None)
    else:
        base_request.pop("tools", None)
        base_request.pop("tool_choice", None)
    return base_request


async def _call_round(state: LoopState, payload: dict[str, Any]) -> dict[str, Any]:
    """Send one request, fold its usage into the run and return the raw message."""
    request = apply_thinking_control(
        payload, chat_transport.settings.VLLM_ENABLE_THINKING
    )
    try:
        raw_message, round_metrics = await chat_transport.call_vllm_message(
            request, timeout=float(chat_transport.settings.VLLM_TIMEOUT)
        )
    except Exception as exc:
        # A failed round still spent tokens (truncated replies and rejected
        # generations carry their usage on the exception). Fold that usage
        # into the run and carry the cumulative total on the exception so
        # callers above the loop can account for it even when the loop
        # re-raises instead of returning.
        failed_metrics = getattr(exc, "metrics", None)
        if isinstance(failed_metrics, dict) and failed_metrics:
            state.metrics = merge_vllm_metrics(state.metrics, failed_metrics)
        else:
            # A timeout or upstream error carries no usage of its own, so
            # the run's usage is incomplete even if earlier rounds reported
            # theirs. Mark it before attaching, so callers (and a loop
            # return that keeps staged proposals) do not report it complete.
            state.metrics = {**state.metrics, "usage_reported": False}
        exc.metrics = dict(state.metrics)  # type: ignore[attr-defined]
        raise
    round_metrics = charge_missing_completion_usage(
        round_metrics, int(payload["max_tokens"])
    )
    state.metrics = merge_vllm_metrics(state.metrics, round_metrics)
    return raw_message


async def _call_tool_round(state: LoopState) -> dict[str, Any]:
    payload = {**state.base_request, "messages": list(state.messages)}
    payload["max_tokens"] = min(state.per_call_max_tokens, state.remaining_tokens())
    if state.forced_tool_choice is not None:
        payload["tool_choice"] = state.forced_tool_choice
        state.forced_tool_choice = None
    return await _call_round(state, payload)


def _append_guard_result(
    state: LoopState, call: dict[str, Any], result: dict[str, Any]
) -> None:
    state.messages.append(
        {
            "role": "tool",
            "tool_call_id": str(call["id"]),
            "content": json.dumps(result, ensure_ascii=False),
        }
    )


def _guarded_tool_call(state: LoopState, call: dict[str, Any]) -> bool:
    """Answer unknown tools and same-turn duplicate creates without dispatch.

    ``_chat_guard`` in ``proposal_tool_calls`` only runs in chat mode, so
    Finalizer rounds would otherwise record an unknown name as a retryable
    pending error and later force that (non-existent) name as
    ``tool_choice``. The same gap let a repeated create of an item already
    staged this turn fall through to a duplicate pending error. Handling
    both here keeps them out of ``pending_errors`` in every mode.
    """
    function = call.get("function")
    function = function if isinstance(function, dict) else {}
    tool_name = str(function.get("name") or "")
    if tool_name not in PROPOSAL_TOOL_NAMES:
        state.unknown_tool_calls += 1
        logger.warning(
            "Teacher Judge ignored unknown tool call: %s",
            tool_name or "(missing name)",
        )
        _append_guard_result(
            state,
            call,
            {
                "error": _UNKNOWN_TOOL_ERROR.format(name=tool_name),
                "reason_code": "unknown_tool",
                "retryable": False,
            },
        )
        return True
    parsed_arguments = chat_transport.tool_arguments(function.get("arguments"))
    if parsed_arguments is None:
        return False
    if state.chat_mode and tool_name == CREATE_CHECKLIST_ITEM_TOOL_NAME:
        title_key = normalized_title_key(parsed_arguments.get("title"))
        if title_key and any(
            entry.get("item") is not None
            and normalized_title_key(entry["item"].title) == title_key
            for entry in state.turn.staged_ops
        ):
            state.staged_revisit = True
            state.stop_tools = True
            _append_guard_result(
                state,
                call,
                {
                    "error": _STAGED_REVISIT_ERROR,
                    "reason_code": "already_staged",
                    "retryable": False,
                },
            )
            return True
    return False


def _classify_pending_errors(state: LoopState) -> None:
    """Give duplicate-title and not-found errors their own reason codes.

    The dispatch layer returns those errors without a ``reason_code``, so
    ``execute_checklist_tool`` fills in ``tool_arguments_invalid``. Without
    a distinct code the retry would force the same failing tool again.
    """
    for error in state.pending_errors.values():
        if error.get("reason_code") in {"duplicate_title", "item_not_found"}:
            continue
        text = str(error.get("error") or "")
        if error.get("tool") == CREATE_CHECKLIST_ITEM_TOOL_NAME and (
            "同標題" in text or "未建立重複" in text
        ):
            error["reason_code"] = "duplicate_title"
        elif error.get("tool") in {
            GET_CHECKLIST_ITEM_TOOL_NAME,
            EDIT_CHECKLIST_ITEM_TOOL_NAME,
        } and "找不到檢查項目" in text:
            error["reason_code"] = "item_not_found"


def _in_later_assistant_message(state: LoopState, error: dict[str, Any]) -> bool:
    """Whether the current call came after the assistant message that failed.

    Calls in one assistant response share the same last-assistant
    position, so a sibling success in that response was not a reaction
    to the failure and must not clear it.
    """
    recorded = error.get("assistant_message_index")
    if not isinstance(recorded, int):
        return False
    current = -1
    for index, message in enumerate(state.messages):
        if isinstance(message, dict) and message.get("role") == "assistant":
            current = index
    return recorded != current


def _clear_resolved_pending_after_tool_call(state: LoopState) -> None:
    """Clear pending errors a successful read/write has now resolved.

    ``_record_tool_success`` only clears a read when the pending error was
    for the same tool, so a duplicate ``create`` is not cleared by the
    ``get_checklist_item`` the error message tells the model to call next,
    and a not-found error is not cleared by ``list_checklist``.
    """
    _classify_pending_errors(state)
    if not state.turn.tool_calls:
        return
    outcome = state.turn.tool_calls[-1]
    tool = outcome.get("tool")
    if outcome.get("status") == "read" and tool == LIST_CHECKLIST_TOOL_NAME:
        keys = [
            key
            for key, error in state.pending_errors.items()
            if error.get("reason_code") == "item_not_found"
            and _in_later_assistant_message(state, error)
        ]
    elif outcome.get("status") == "read" and tool == GET_CHECKLIST_ITEM_TOOL_NAME:
        keys = [
            key
            for key, error in state.pending_errors.items()
            if error.get("reason_code") in {"duplicate_title", "item_not_found"}
            and error.get("item_id") == outcome.get("item_id")
            and _in_later_assistant_message(state, error)
        ]
    elif outcome.get("status") == "staged" and tool == CREATE_CHECKLIST_ITEM_TOOL_NAME:
        # A new create with a different title resolves the duplicate-title
        # question instead of repeating it, but only when the model made
        # that create after seeing the duplicate error. Duplicate
        # failures sent in one assistant response share an index, and
        # this one create can only have fixed the earliest of them;
        # failures from different messages keep one candidate each.
        # ``_record_tool_success`` no longer clears duplicate-title
        # failures for creates, so this branch is the only place that
        # does and one successful create clears at most one failure
        # per assistant message.
        keys = []
        seen_indices: set[Any] = set()
        for key, error in state.pending_errors.items():
            if error.get("reason_code") != "duplicate_title" or not (
                _in_later_assistant_message(state, error)
            ):
                continue
            index = error.get("assistant_message_index")
            if index in seen_indices:
                continue
            seen_indices.add(index)
            keys.append(key)
    else:
        return
    for key in keys:
        state.pending_errors.pop(key, None)
        state.error_reply_reminders.discard(key)
        # service 會再從 tool_calls 檢查未解決的錯誤；只清 pending
        # 不標 resolved 的話，回覆仍會被 tool_error_reply 取代。
        for tool_outcome in state.turn.tool_calls:
            if tool_outcome.get("attempt_key") == key:
                tool_outcome["resolved"] = True


def _forced_tool_for_pending(error: dict[str, Any]) -> str | None:
    reason_code = error.get("reason_code")
    if reason_code in {"checklist_item_not_read", "duplicate_title"}:
        # Read the existing item first; editing without a read is rejected.
        return GET_CHECKLIST_ITEM_TOOL_NAME
    if reason_code == "item_not_found":
        return LIST_CHECKLIST_TOOL_NAME
    text = str(error.get("error") or "")
    tool = str(error.get("tool") or "")
    if tool == CREATE_CHECKLIST_ITEM_TOOL_NAME and (
        "同標題" in text or "未建立重複" in text
    ):
        return GET_CHECKLIST_ITEM_TOOL_NAME
    if tool in {GET_CHECKLIST_ITEM_TOOL_NAME, EDIT_CHECKLIST_ITEM_TOOL_NAME} and (
        "找不到檢查項目" in text
    ):
        return LIST_CHECKLIST_TOOL_NAME
    if tool not in PROPOSAL_TOOL_NAMES:
        return None
    return tool or None


def _retry_pending_error(state: LoopState, content: str) -> bool:
    """Send the model back to a retryable tool error it answered with prose."""
    for key, error in list(state.pending_errors.items()):
        if not error.get("retryable") or key in state.error_reply_reminders:
            continue
        forced_tool = _forced_tool_for_pending(error)
        if forced_tool is None:
            continue
        state.error_reply_reminders.add(key)
        state.messages.extend(
            [
                {"role": "assistant", "content": content},
                {"role": "system", "content": _PENDING_ERROR_INSTRUCTION},
            ]
        )
        state.forced_tool_choice = function_choice(forced_tool)
        return True
    return False


def _repair_finalizer_candidate(state: LoopState) -> bool:
    """Ask the Finalizer to fix a candidate that still fails typed Check Plan checks.

    Missing ``target_node_key`` on an auto item is repairable the same way:
    the model must read the item and edit it with a node from the machine
    topology (or report that it cannot be determined) instead of leaving
    the whole table blocked on one item.
    """
    turn = state.turn
    blockers = finalizer_completion_blockers(
        turn.snapshot_items,
        turn.staged_ops,
        template_commands=turn.template_commands,
        machine_entries=turn.machine_entries,
    )
    repairable = [
        {
            "item_id": blocker.get("item_id"),
            "reason_code": blocker.get("reason_code"),
            "detail": blocker.get("detail"),
            "issues": blocker.get("issues", []),
            "missing_information": blocker.get("missing_information", []),
        }
        for blocker in blockers
        if blocker.get("item_id")
        and (
            blocker.get("reason_code") == "check_plan_contract_invalid"
            or (
                blocker.get("reason_code")
                == "automatic_detection_information_missing"
                and "target_node_key" in (blocker.get("missing_information") or [])
            )
        )
    ]
    if not repairable:
        return False
    fingerprint = json.dumps(
        repairable,
        ensure_ascii=False,
        sort_keys=True,
    )
    if fingerprint in state.finalizer_repair_fingerprints:
        return False
    state.finalizer_repair_fingerprints.add(fingerprint)
    has_target_gap = any(
        issue.get("reason_code") == "automatic_detection_information_missing"
        for issue in repairable
    )
    instruction = (
        "Finalizer 候選內容仍未通過 typed Check Plan 驗證，"
        "上一則文字回覆不算完成。下一步：尚未讀過的項目先呼叫 "
        "get_checklist_item，再依下列問題呼叫 edit_checklist_item "
        "修正對應欄位，已有效的步驟與已知路徑照留。"
        + TYPED_STEP_REPAIR_HINT
    )
    if has_target_gap:
        instruction += (
            "缺少 target_node_key 的項目：依機器拓撲填入可唯一確定的"
            "執行節點，保留既有步驟與已知路徑；無法唯一確定時不要猜測，"
            "維持缺資訊並說明需要老師指定哪一台機器。"
        )
    state.messages = [
        *state.messages,
        {"role": "assistant", "content": state.final_content},
        {
            "role": "system",
            "content": instruction
            + "\n"
            + json.dumps(
                repairable,
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        },
    ]
    state.forced_tool_choice = function_choice(
        GET_CHECKLIST_ITEM_TOOL_NAME
        if any(issue["item_id"] not in turn.read_ids for issue in repairable)
        else EDIT_CHECKLIST_ITEM_TOOL_NAME
    )
    return True


def _remind_unbacked_ready_claim(state: LoopState, claims_ready: bool) -> bool:
    """Push back on a Ready claim that no proposal tool call backs up."""
    if not (
        claims_ready
        and not state.turn.staged_ops
        and not state.turn.rejected_ops
        and state.rubric_available
        and not state.require_rubric
        and state.reminder_count < _MAX_READY_REMINDERS
    ):
        return False
    state.reminder_count += 1
    if state.reminder_count == 1:
        state.messages = [
            *state.messages,
            {"role": "assistant", "content": state.final_content},
            {"role": "system", "content": _READY_REMINDER_INSTRUCTION},
        ]
        return True
    # Second reminder: stop re-prompting prose and force the model
    # through the proposal tool channel so the loop converges even
    # for models that keep claiming Ready without calling tools.
    target_item_id = structured_requirement_target_item(state.final_content)
    state.forced_tool_choice = function_choice(
        GET_CHECKLIST_ITEM_TOOL_NAME
        if target_item_id
        else CREATE_CHECKLIST_ITEM_TOOL_NAME
    )
    logger.warning(
        "Teacher Judge ready claim without tools persisted; forcing tool_choice=%s",
        state.forced_tool_choice["function"]["name"],
    )
    return True


def _continue_after_plain_reply(state: LoopState, content: str) -> bool:
    """Handle a round without tool calls; True asks for another tool round."""
    if contains_embedded_tool_call(content):
        logger.warning(
            "Teacher Judge ignored a content-encoded tool call; native "
            "tool_calls is required"
        )
        state.final_content = ""
        return False
    state.final_content = content
    if _retry_pending_error(state, content):
        return True
    _, proposal_status = parse_chat_reply_payload(state.final_content)
    claims_ready = proposal_status == "ready" or structured_requirement_needs_candidate(
        state.final_content
    )
    if state.turn.finalizer and _repair_finalizer_candidate(state):
        return True
    return _remind_unbacked_ready_claim(state, claims_ready)


def _staged_reply_content(state: LoopState) -> str:
    """Neutral reply naming the staged proposals, for a failed final round."""
    titles = "、".join(
        f"「{title}」"
        for title in dict.fromkeys(entry["item"].title for entry in state.turn.staged_ops)
    )
    text = f"我已把{titles}整理成提案。請先查看提案內容，確認後再套用。"
    if state.truncated_abort:
        text += (
            "另外，模型輸出超過上限，可能還有其餘需求尚未處理；"
            "請把其餘需求分批送出。"
        )
    if state.reply_format:
        return json.dumps(
            {"reply": text, "proposal_status": "ready"}, ensure_ascii=False
        )
    return text


async def _force_plain_reply(state: LoopState) -> None:
    """The model kept calling tools: one plain reply round so the teacher gets an answer."""
    reply_payload = {
        **state.base_request,
        "messages": [
            *state.messages,
            {"role": "system", "content": _PLAIN_REPLY_INSTRUCTION},
        ],
    }
    reply_payload.pop("tools", None)
    reply_payload.pop("tool_choice", None)
    if state.reply_format:
        reply_payload["response_format"] = state.reply_format
    remaining_tokens = state.remaining_tokens()
    if remaining_tokens < _MIN_REMAINING_TOKENS or state.pending_errors:
        return
    reply_payload["max_tokens"] = min(state.per_call_max_tokens, remaining_tokens)
    try:
        raw_message = await _call_round(state, reply_payload)
    except (HTTPException, VLLMTruncatedError):
        if not state.turn.staged_ops:
            raise
        # 已通過驗證的提案不能因為最後一輪回覆失敗而整輪變成 502；
        # 沒有 staged 提案時仍回報失敗（契約 6.3）。
        logger.error(
            "Teacher Judge final reply round failed with staged proposals; "
            "keeping staged proposals",
            exc_info=True,
        )
        state.final_content = _staged_reply_content(state)
        return
    state.final_content = str(assistant_message(raw_message).get("content") or "")


async def _restate_reply_as_json(state: LoopState) -> None:
    """Chat final reply came back as prose: one no-tool JSON-mode round restates it
    so proposal_status / focus are not lost."""
    remaining_tokens = state.remaining_tokens()
    if remaining_tokens < _MIN_REMAINING_TOKENS:
        return
    repair_payload = {
        **state.base_request,
        "messages": [
            *state.messages,
            {"role": "assistant", "content": state.final_content},
            {"role": "system", "content": _JSON_REPLY_REPAIR_INSTRUCTION},
        ],
        "response_format": state.reply_format,
        "max_tokens": min(state.per_call_max_tokens, remaining_tokens),
    }
    repair_payload.pop("tools", None)
    repair_payload.pop("tool_choice", None)
    logger.warning("Teacher Judge chat final reply was not JSON; restating it")
    try:
        raw_message = await _call_round(state, repair_payload)
    except (HTTPException, VLLMTruncatedError):
        # 改寫是選用步驟：失敗時保留原本的文字回覆與 staged 提案，
        # 不能讓一次 JSON 模式呼叫把整輪變成 502／504。
        logger.error(
            "Teacher Judge reply restatement failed; keeping original reply",
            exc_info=True,
        )
        return
    repaired = str(assistant_message(raw_message).get("content") or "")
    if reply_payload_object(repaired)[1] is not None:
        state.final_content = repaired


async def run_proposal_tool_loop(
    payload_data: dict[str, Any],
    *,
    rubric_context: str,
    template_key: str,
    template_commands: list[TeacherJudgeTemplateCommand] | None,
    machine_entries: list[dict[str, Any]] | None,
    analysis_revision: int | None,
    rubric_available: bool,
    require_rubric: bool = False,
    ready_only: bool = True,
    finalizer: bool = False,
    completion_token_budget: int = MAX_CHAT_COMPLETION_TOKENS,
) -> tuple[
    str,
    VLLMMetrics,
    list[dict[str, Any]],
    list[tuple[TeacherJudgeRubricItem, dict[str, Any], str]],
    list[dict[str, Any]],
]:
    """Run bounded read/propose tool rounds, then return the final reply content.

    Proposal operations only stage candidates for this turn; the persisted
    rubric is never mutated here. The caller assembles ``updated_items`` from
    the staged entries, and ``tool_outcomes`` records every tool invocation
    for teacher-facing status display.
    """
    # Chat (and attachment-item) proposals; refine/Finalizer keep their loop.
    chat_mode = ready_only and not finalizer
    base_request = _build_base_request(
        payload_data,
        machine_entries=machine_entries,
        chat_mode=chat_mode,
        rubric_available=rubric_available,
        require_rubric=require_rubric,
    )
    state = LoopState(
        turn=ToolTurnState(
            snapshot_items=rubric_context_data(rubric_context).get("items"),
            analysis_revision=analysis_revision,
            template_key=template_key,
            template_commands=template_commands,
            ready_only=ready_only,
            read_ids=set(),
            staged_ops=[],
            rejected_ops=[],
            tool_calls=[],
            machine_entries=machine_entries,
            finalizer=finalizer,
        ),
        base_request=base_request,
        messages=list(payload_data.get("messages") or []),
        metrics=_empty_metrics(),
        chat_mode=chat_mode,
        rubric_available=rubric_available,
        require_rubric=require_rubric,
        # Tool rounds cannot use JSON mode; chat no-tool reply rounds restore it.
        reply_format=payload_data.get("response_format") if chat_mode else None,
        main_completion_budget=max(
            max(int(completion_token_budget), 0) - ADHERENCE_MAX_TOKENS * 2,
            0,
        ),
        per_call_max_tokens=max(int(base_request.get("max_tokens") or 0), 1),
    )
    turn = state.turn

    max_rounds = max(int(chat_transport.settings.VLLM_CHAT_MAX_TOOL_ROUNDS), 1)
    tools_exhausted = False
    truncation_retries = 0
    for _ in range(max_rounds):
        if state.remaining_tokens() < _MIN_REMAINING_TOKENS:
            break
        try:
            assistant = assistant_message(await _call_tool_round(state))
        except VLLMTruncatedError:
            # _call_round 已把截斷輪的用量計入 state.metrics。先請模型
            # 分批重送一次（不是重送同一份請求），已有 staged 提案也
            # 一樣先分批補上尚未建立的項目；重送次數用完後仍無提案時，
            # 把截斷例外帶用量拋出；已有 staged 提案時保留已建立的
            # 部分收尾，並標記截斷中止讓收尾回覆提醒老師分批送出。
            if (
                truncation_retries < _MAX_TRUNCATION_RETRIES
                and state.remaining_tokens() >= _MIN_REMAINING_TOKENS
            ):
                truncation_retries += 1
                state.messages.append(
                    {"role": "system", "content": _TRUNCATION_BATCH_INSTRUCTION}
                )
                continue
            if not turn.staged_ops:
                raise
            state.truncated_abort = True
            state.final_content = ""
            logger.error(
                "Teacher Judge tool round truncated with staged proposals; "
                "keeping staged proposals",
                exc_info=True,
            )
            break
        except HTTPException:
            if not turn.staged_ops:
                raise
            # 已 staged 的提案不能因為後續一輪失敗而整輪變成 502／504；
            # 保留已取得的回覆與提案，讓上層以中性說明收尾。
            logger.error(
                "Teacher Judge tool round failed with staged proposals; "
                "keeping staged proposals",
                exc_info=True,
            )
            break
        content = str(assistant.get("content") or "")
        tool_calls = assistant.get("tool_calls")
        if not tool_calls:
            if _continue_after_plain_reply(state, content):
                continue
            break
        calls = normalize_tool_calls(tool_calls)
        if not calls:
            state.final_content = content
            break
        state.messages = [*state.messages, {**assistant, "content": content or None}]
        for call in calls:
            if _guarded_tool_call(state, call):
                continue
            run_tool_call(state, call)
            _clear_resolved_pending_after_tool_call(state)
        if state.pending_errors and all(
            not error.get("retryable") for error in state.pending_errors.values()
        ):
            break
        if state.chat_mode and (state.stop_tools or state.unknown_tool_calls >= 2):
            state.stop_tools = True
            logger.warning(
                "Teacher Judge chat tool phase stopped: repeated_teacher_input=%s "
                "staged_revisit=%s unknown_tool_calls=%d staged=%d rejected=%d",
                bool(state.awaiting_teacher),
                state.staged_revisit,
                state.unknown_tool_calls,
                len(turn.staged_ops),
                len(turn.rejected_ops),
            )
            break
    else:
        tools_exhausted = True
        logger.warning(
            "Teacher Judge tool round budget (%s) exhausted with staged=%d "
            "rejected=%d failed=%d",
            max_rounds,
            len(turn.staged_ops),
            len(turn.rejected_ops),
            len(state.pending_errors),
        )
    if tools_exhausted or state.stop_tools:
        await _force_plain_reply(state)
    elif (
        state.reply_format
        and state.final_content.strip()
        and not state.pending_errors
        and reply_payload_object(state.final_content)[1] is None
    ):
        await _restate_reply_as_json(state)

    if turn.staged_ops and not state.final_content.strip():
        # The loop ended without a usable final reply (a truncated final
        # round, or the budget ran out before one). The staged proposals
        # are server-validated, so answer with server-generated text
        # instead of returning an empty reply that loses them upstream.
        state.final_content = _staged_reply_content(state)

    if state.pending_errors:
        state.final_content = json.dumps(
            {
                "reply": tool_error_reply(
                    list(state.pending_errors.values()), staged=bool(turn.staged_ops)
                ),
                "proposal_status": "ready" if turn.staged_ops else "none",
            },
            ensure_ascii=False,
        )
    return (
        state.final_content,
        state.metrics,
        turn.staged_ops,
        turn.rejected_ops,
        turn.tool_calls,
    )
