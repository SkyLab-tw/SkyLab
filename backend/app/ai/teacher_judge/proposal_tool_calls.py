"""Per-call handling for the proposal tool loop: chat guards, error bookkeeping, execution (package-internal)."""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.ai.teacher_judge._types import VLLMMetrics
from app.ai.teacher_judge.chat_transport import tool_arguments
from app.ai.teacher_judge.proposal_dispatch import (
    ToolTurnState,
    execute_checklist_tool,
    first_nonblank_title,
)
from app.ai.teacher_judge.proposal_rules import normalized_title_key
from app.ai.teacher_judge.proposal_tools import (
    CREATE_CHECKLIST_ITEM_TOOL_NAME,
    EDIT_CHECKLIST_ITEM_TOOL_NAME,
    GET_CHECKLIST_ITEM_TOOL_NAME,
    LIST_CHECKLIST_TOOL_NAME,
    PROPOSAL_TOOL_NAMES,
)

logger = logging.getLogger(__name__)


_UNKNOWN_TOOL_ERROR = (
    "工具「{name}」不存在。可用工具只有 list_checklist、get_checklist_item、"
    "create_checklist_item、edit_checklist_item；最終回覆請直接在 content 輸出 JSON，不要呼叫工具。"
)


_AWAITING_TEACHER_ERROR = (
    "此項目需要老師補充資訊；本輪不要再呼叫工具，請在 reply 詢問老師，"
    "proposal_status 設為 needs_information。"
)


_STAGED_REVISIT_ERROR = (
    "本輪提案已建立，不需要再列出、讀取或修改；請停止呼叫工具，"
    "下一則訊息不帶工具呼叫，直接在 content 依「最終回覆格式」輸出 JSON。"
)


@dataclass
class LoopState:
    """Mutable bookkeeping of one ``run_proposal_tool_loop`` call."""

    turn: ToolTurnState
    base_request: dict[str, Any]
    messages: list[dict[str, Any]]
    metrics: VLLMMetrics
    chat_mode: bool
    rubric_available: bool
    require_rubric: bool
    reply_format: Any
    main_completion_budget: int
    per_call_max_tokens: int
    final_content: str = ""
    reminder_count: int = 0
    forced_tool_choice: dict[str, Any] | None = None
    finalizer_repair_fingerprints: set[str] = field(default_factory=set)
    error_counts: dict[str, int] = field(default_factory=dict)
    error_fingerprints: dict[str, int] = field(default_factory=dict)
    pending_errors: dict[str, dict[str, Any]] = field(default_factory=dict)
    terminal_errors: set[str] = field(default_factory=set)
    error_reply_reminders: set[str] = field(default_factory=set)
    # Chat only: items that already asked for teacher input, and hallucinated
    # tool names. Repeating either ends the tool phase instead of looping.
    awaiting_teacher: dict[str, str] = field(default_factory=dict)
    unknown_tool_calls: int = 0
    staged_revisit: bool = False
    stop_tools: bool = False
    # 工具回合因輸出截斷而提前結束：收尾回覆要提醒老師可能還有需求尚未處理。
    truncated_abort: bool = False

    def remaining_tokens(self) -> int:
        return self.main_completion_budget - int(
            self.metrics.get("completion_tokens") or 0
        )


def function_choice(name: str) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name}}


def normalize_tool_calls(tool_calls: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for raw_call in tool_calls:
        if not isinstance(raw_call, dict):
            continue
        call = dict(raw_call)
        call["id"] = str(call.get("id") or f"call_{uuid.uuid4().hex[:8]}")
        call["type"] = "function"
        normalized.append(call)
    return normalized


def _chat_guard(
    state: LoopState,
    tool_name: str,
    arguments: dict[str, Any],
    attempt_key: str,
) -> dict[str, Any] | None:
    """Chat-only calls that are answered without running a tool."""
    if not state.chat_mode:
        return None
    if tool_name not in PROPOSAL_TOOL_NAMES:
        state.unknown_tool_calls += 1
        logger.warning(
            "Teacher Judge ignored unknown tool call: %s",
            tool_name or "(missing name)",
        )
        return {
            "error": _UNKNOWN_TOOL_ERROR.format(name=tool_name),
            "reason_code": "unknown_tool",
            "retryable": False,
        }
    if state.awaiting_teacher.get(attempt_key) == json.dumps(
        arguments, ensure_ascii=False, sort_keys=True
    ):
        state.stop_tools = True
        return {
            "error": _AWAITING_TEACHER_ERROR,
            "reason_code": "teacher_input_required",
            "retryable": False,
        }
    staged_ops = state.turn.staged_ops
    if staged_ops and (
        tool_name == LIST_CHECKLIST_TOOL_NAME
        or (
            tool_name in {GET_CHECKLIST_ITEM_TOOL_NAME, EDIT_CHECKLIST_ITEM_TOOL_NAME}
            and str(arguments.get("id") or "")
            in {str(entry["item"].id) for entry in staged_ops}
        )
    ):
        # Re-reading or re-editing this turn's own proposals only loops
        # (and invites guessed edits); the staged result is final.
        state.staged_revisit = True
        state.stop_tools = True
        return {
            "error": _STAGED_REVISIT_ERROR,
            "reason_code": "already_staged",
            "retryable": False,
        }
    return None


def _invalid_call_result(
    state: LoopState,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Result for a call that is not executed because its retries are exhausted.

    Unparsable arguments never reach this layer in production: the vLLM
    client validates tool-call arguments before ``call_vllm_message``
    returns, so a malformed call fails there instead of being repaired
    here. Callers that bypass that validation get the normal dispatch
    result for empty arguments.
    """
    result: dict[str, Any] = {
        "error": "此項目的有限重試已結束。",
        "reason_code": "tool_retry_exhausted",
        "retryable": False,
        "repair_hint": "此項目的有限重試已結束，請停止重試此項目。",
    }
    snapshot = (
        state.turn.snapshot_items if isinstance(state.turn.snapshot_items, list) else []
    )
    current = next(
        (
            item
            for item in snapshot
            if isinstance(item, dict) and item.get("id") == arguments.get("id")
        ),
        {},
    )
    title = (
        first_nonblank_title(
            arguments.get("title"),
            current.get("title"),
            arguments.get("id"),
        )
        or "未命名項目"
    )
    state.turn.tool_calls.append(
        {
            "tool": tool_name,
            "status": "error",
            "item_id": arguments.get("id"),
            "title": title,
            "reason": result["error"],
            "reason_code": result["reason_code"],
        }
    )
    return result


def _last_assistant_message_index(messages: list[dict[str, Any]]) -> int:
    """Position of the last assistant message, or -1 when there is none.

    All tool calls in one assistant response share this value, so a
    successful call with the same value was generated before the tool
    results it would need to react to.
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, dict) and message.get("role") == "assistant":
            return index
    return -1


def _in_later_assistant_message(error: dict[str, Any], current_index: int) -> bool:
    recorded = error.get("assistant_message_index")
    return isinstance(recorded, int) and recorded != current_index


def _normalized_target_node_key(value: Any) -> str | None:
    return str(value or "").strip() or None


def _record_tool_error(
    state: LoopState,
    result: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any],
    attempt_key: str,
) -> None:
    # Give the two "retry with a different identifier" failures a reason
    # code of their own. ``execute_checklist_tool`` otherwise defaults
    # both to ``tool_arguments_invalid``, which made a later success
    # under a new title or a corrected id indistinguishable from a
    # failure that was never superseded.
    recorded = state.turn.tool_calls[-1] if state.turn.tool_calls else {}
    if (
        recorded.get("status") == "duplicate"
        and tool_name == CREATE_CHECKLIST_ITEM_TOOL_NAME
    ):
        result["reason_code"] = "duplicate_title"
        recorded["reason_code"] = "duplicate_title"
    elif "找不到檢查項目" in str(result.get("error") or ""):
        result["reason_code"] = "item_not_found"
        recorded["reason_code"] = "item_not_found"
    state.error_counts[attempt_key] = state.error_counts.get(attempt_key, 0) + 1
    fingerprint_issues = [
        {key: value for key, value in issue.items() if key != "item_id"}
        for issue in result.get("issues", [])
    ]
    fingerprint = json.dumps(
        [
            attempt_key,
            result.get("reason_code"),
            fingerprint_issues or result["error"],
        ],
        ensure_ascii=False,
        sort_keys=True,
    )
    state.error_fingerprints[fingerprint] = (
        state.error_fingerprints.get(fingerprint, 0) + 1
    )
    retryable = (
        bool(result.get("retryable", True))
        and state.error_fingerprints[fingerprint] < 2
        and state.error_counts[attempt_key] < 3
    )
    result.update({"retryable": retryable, "attempt": state.error_counts[attempt_key]})
    outcome = state.turn.tool_calls[-1]
    outcome.update(
        {
            "attempt_key": attempt_key,
            "attempt": state.error_counts[attempt_key],
            "retryable": retryable,
        }
    )
    state.pending_errors[attempt_key] = {
        **result,
        "tool": tool_name,
        "title": outcome.get("title"),
        "item_id": outcome.get("item_id"),
        "assistant_message_index": _last_assistant_message_index(state.messages),
        "target_node_key": _normalized_target_node_key(
            arguments.get("target_node_key")
        ),
    }
    if result.get("teacher_input_required"):
        # Asking the teacher is the next step, not an AI retry.
        state.pending_errors.pop(attempt_key)
        if state.chat_mode:
            # A changed retry may still fix the item; a second gap
            # for the same item means only the teacher can.
            if attempt_key in state.awaiting_teacher:
                state.stop_tools = True
            state.awaiting_teacher[attempt_key] = json.dumps(
                arguments, ensure_ascii=False, sort_keys=True
            )
    if not retryable and not result.get("teacher_input_required"):
        state.terminal_errors.add(attempt_key)
    logger.warning(
        "Teacher Judge tool %s failed argument validation: %s",
        tool_name or "(missing name)",
        result["error"],
    )


def _successful_step_ids(arguments: dict[str, Any]) -> set[str]:
    steps = arguments.get("check_steps")
    if not isinstance(steps, list):
        return set()
    return {
        str(step.get("id")).strip()
        for step in steps
        if isinstance(step, dict) and str(step.get("id") or "").strip()
    }


def _error_step_ids(error: dict[str, Any]) -> set[str]:
    return {
        str(issue.get("step_id")).strip()
        for issue in error.get("issues") or []
        if isinstance(issue, dict) and str(issue.get("step_id") or "").strip()
    }


def _earliest_repair_keys(
    candidates: list[str],
    pending_errors: dict[str, dict[str, Any]],
) -> set[str]:
    """Keep only the earliest candidate per assistant message.

    Several failures sent in one assistant response share an
    ``assistant_message_index``; one later success can only have fixed
    one of them, so the rest must stay pending. Failures from
    different messages keep one candidate each, so a success after
    them still clears all of those.
    """
    selected: set[str] = set()
    seen_indices: set[Any] = set()
    for key in candidates:
        index = pending_errors.get(key, {}).get("assistant_message_index")
        if index in seen_indices:
            continue
        seen_indices.add(index)
        selected.add(key)
    return selected


def _record_tool_success(
    state: LoopState,
    result: dict[str, Any],
    tool_name: str,
    arguments: dict[str, Any],
    attempt_key: str,
) -> None:
    tool_outcomes = state.turn.tool_calls
    if tool_name == LIST_CHECKLIST_TOOL_NAME:
        # The initial index read is a prerequisite, not a permanent
        # restriction on every subsequent model decision.
        state.base_request["tool_choice"] = "auto"
    write_accepted = bool(result.get("staged") or result.get("unchanged"))
    successful_step_ids = _successful_step_ids(arguments)
    current_assistant_index = _last_assistant_message_index(state.messages)
    # A successful edit can repair a duplicate-title failure or a
    # not-found failure from an earlier assistant message. A
    # successful create repairs duplicate titles in
    # ``_clear_resolved_pending_after_tool_call`` instead, so the
    # two places together clear at most one such failure per call.
    # Among failures from the same assistant message only the
    # earliest one is repaired by this success.
    repair_candidates = [
        key
        for key, error in state.pending_errors.items()
        if (
            (
                tool_name == EDIT_CHECKLIST_ITEM_TOOL_NAME
                and error.get("tool") == CREATE_CHECKLIST_ITEM_TOOL_NAME
                and error.get("reason_code") == "duplicate_title"
            )
            or (
                tool_name == EDIT_CHECKLIST_ITEM_TOOL_NAME
                and error.get("tool") == EDIT_CHECKLIST_ITEM_TOOL_NAME
                and error.get("reason_code") == "item_not_found"
            )
        )
        and _in_later_assistant_message(error, current_assistant_index)
    ]
    repaired_keys = _earliest_repair_keys(repair_candidates, state.pending_errors)
    for key, error in list(state.pending_errors.items()):
        read_repaired = (
            tool_name in {LIST_CHECKLIST_TOOL_NAME, GET_CHECKLIST_ITEM_TOOL_NAME}
            and error.get("tool") == tool_name
        )
        precondition_repaired = (
            tool_name == GET_CHECKLIST_ITEM_TOOL_NAME
            and error.get("reason_code") == "checklist_item_not_read"
            and error.get("item_id") == arguments.get("id")
        )
        anonymous_repaired = (
            key == f"{tool_name}:"
            and error.get("reason_code") == "tool_arguments_invalid"
        )
        # A duplicate title is repaired by editing the existing item;
        # creating it under a more precise title is handled by
        # ``_clear_resolved_pending_after_tool_call``. Editing changes
        # the attempt key, so neither the key nor the id match above
        # can clear it here.
        # A repair must come from a later assistant message: calls sent
        # together in one response were all generated before any of
        # their results was seen, so a parallel success cannot be a
        # correction of a sibling failure. Among failures from the
        # same assistant message only the earliest one is in
        # ``repaired_keys``.
        duplicate_repaired = (
            write_accepted
            and key in repaired_keys
            and error.get("reason_code") == "duplicate_title"
        )
        # An edit against a guessed id is repaired by listing, reading,
        # and editing the real id; the successful edit has a different
        # attempt key and item id than the failed one.
        not_found_repaired = (
            write_accepted
            and key in repaired_keys
            and error.get("reason_code") == "item_not_found"
        )
        # A contract failure on create mints a fresh item id on every
        # attempt, so it can only be matched by the check steps it
        # complained about on the same machine. Edits keep a stable id,
        # so the same-key / same-item-id rules above already cover them;
        # step ids are only unique within one machine, and a successful
        # write for another item must not clear this failure.
        contract_repaired = (
            write_accepted
            and tool_name == CREATE_CHECKLIST_ITEM_TOOL_NAME
            and error.get("tool") == CREATE_CHECKLIST_ITEM_TOOL_NAME
            and error.get("reason_code") == "check_plan_contract_invalid"
            and _in_later_assistant_message(error, current_assistant_index)
            and _normalized_target_node_key(error.get("target_node_key"))
            == _normalized_target_node_key(arguments.get("target_node_key"))
            and bool(successful_step_ids & _error_step_ids(error))
        )
        if (
            read_repaired
            or precondition_repaired
            or duplicate_repaired
            or not_found_repaired
            or contract_repaired
            or (
                write_accepted
                and (
                    key == attempt_key
                    or anonymous_repaired
                    or (
                        result.get("item_id")
                        and result.get("item_id") == error.get("item_id")
                    )
                )
            )
        ):
            state.pending_errors.pop(key)
            state.error_reply_reminders.discard(key)
            for outcome in tool_outcomes:
                if outcome.get("attempt_key") == key:
                    outcome["resolved"] = True
    if write_accepted:
        for outcome in tool_outcomes:
            if outcome.get("attempt_key") == attempt_key and outcome.get("reason"):
                outcome["resolved"] = True
    logger.debug(
        "Teacher Judge tool round executed: tool=%s staged=%d rejected=%d",
        tool_name,
        len(state.turn.staged_ops),
        len(state.turn.rejected_ops),
    )


def run_tool_call(state: LoopState, tool_call: dict[str, Any]) -> None:
    function = tool_call.get("function")
    function = function if isinstance(function, dict) else {}
    tool_name = str(function.get("name") or "")
    parsed_arguments = tool_arguments(function.get("arguments"))
    arguments = parsed_arguments or {}
    attempt_key = f"{tool_name}:{arguments.get('id') or normalized_title_key(arguments.get('title'))}"
    result = _chat_guard(state, tool_name, arguments, attempt_key)
    if result is None:
        if attempt_key in state.terminal_errors:
            result = _invalid_call_result(state, tool_name, arguments)
        else:
            # ``parsed_arguments is None`` (unparsable or non-object
            # arguments) falls through as ``{}``: the client validates
            # arguments before this layer in production, and dispatch
            # reports the missing fields as a normal retryable error.
            result = execute_checklist_tool(tool_name, arguments, state.turn)
        if result.get("error"):
            _record_tool_error(state, result, tool_name, arguments, attempt_key)
        else:
            _record_tool_success(state, result, tool_name, arguments, attempt_key)
    # A chat guard answer is not a proposal outcome: it stays out of
    # tool_outcomes/pending errors so the teacher never sees a fake per-item failure.
    state.messages.append(
        {
            "role": "tool",
            "tool_call_id": str(tool_call["id"]),
            "content": json.dumps(result, ensure_ascii=False),
        },
    )
