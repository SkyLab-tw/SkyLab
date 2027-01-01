"""Coverage tests for app.ai.teacher_judge.service helper and orchestration paths."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from app.ai.teacher_judge import (
    attachment_itemwise,
    chat_transport,
    proposal_dispatch,
    proposal_replies,
    proposal_rules,
    proposal_tool_calls,
    proposal_tool_loop,
    reply_payload,
    rubric_normalization,
)
from app.ai.teacher_judge import service as svc
from app.ai.teacher_judge.proposal_dispatch import ToolTurnState
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricChatMessage,
    TeacherJudgeRubricCheckStep,
    TeacherJudgeRubricItem,
)
from app.ai.teacher_judge.template_command_service import (
    DEFAULT_SYSTEM_COMMAND_TIMEOUT_SECONDS,
)
from app.infrastructure.ai import VLLMRequestProfile
from app.models.teacher_judge_template_command import TeacherJudgeTemplateCommand


def _settings(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "VLLM_BASE_URL": "http://vllm.test/v1",
        "VLLM_MODEL_NAME": "test-model",
        "VLLM_ENABLE_THINKING": False,
        "VLLM_TIMEOUT": 60,
        "VLLM_MAX_TOKENS": 4096,
        "VLLM_CHAT_MAX_TOKENS": 4096,
        "VLLM_EXTRACTION_TEMPERATURE": 0.0,
        "VLLM_EXTRACTION_MAX_TOKENS": 8192,
        "VLLM_SUMMARY_TEMPERATURE": 0.2,
        "VLLM_SUMMARY_MAX_TOKENS": 768,
        "VLLM_CHAT_TEMPERATURE": 0.2,
        "VLLM_TOP_P": 1.0,
        "VLLM_TOP_K": 20,
        "VLLM_REPETITION_PENALTY": 1.0,
        "VLLM_CHAT_MAX_TOOL_ROUNDS": 6,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _metrics(completion_tokens: int = 10) -> dict[str, Any]:
    return {
        "prompt_tokens": 5,
        "completion_tokens": completion_tokens,
        "total_tokens": 5 + completion_tokens,
        "elapsed_seconds": 0.1,
        "tokens_per_second": 1.0,
        "usage_reported": True,
        "response_model": "m",
    }


def _item(**overrides: Any) -> TeacherJudgeRubricItem:
    values: dict[str, Any] = {"id": "i1", "title": "項目", "detectable": "manual"}
    values.update(overrides)
    return TeacherJudgeRubricItem(**values)


def _general_command() -> TeacherJudgeTemplateCommand:
    return TeacherJudgeTemplateCommand(
        template_key="system",
        command_key="system.run_command",
        command_label="一般命令",
        category="system",
        command_template="{argv}",
        description="general",
    )


# ------------------------------------------------------------ focus parsing


def test_conversation_focus_skips_invalid_entries() -> None:
    proposal = None
    assert (
        reply_payload.conversation_focus_from_content(
            json.dumps({"reply": "x", "conversation_focus": "bad"}), proposal=proposal
        )
        is None
    )
    assert (
        reply_payload.conversation_focus_from_content(
            json.dumps({"reply": "x", "conversation_focus": {"requirements": "x"}}),
            proposal=proposal,
        )
        is None
    )
    content = json.dumps(
        {
            "reply": "x",
            "conversation_focus": {
                "turn_kind": "question",
                "requirements": [
                    "bad",
                    {"focus_key": "  "},
                    {"focus_key": "k", "missing_information": "路徑"},
                ],
            },
        }
    )
    focus = reply_payload.conversation_focus_from_content(content, proposal=proposal)
    assert focus == {
        "turn_kind": "question",
        "requirements": [
            {
                "focus_key": "k",
                "status": "needs_information",
                "known_information": [],
                "missing_information": ["路徑"],
            }
        ],
    }


def test_structured_requirement_helpers() -> None:
    focus = {"reply": "x", "conversation_focus": {"turn_kind": "requirement"}}
    assert reply_payload.structured_requirement_needs_candidate(json.dumps(focus)) is False
    assert reply_payload.structured_requirement_target_item("") is None
    payload = {
        "reply": "x",
        "conversation_focus": {
            "requirements": ["bad", {"target_item_id": " "}, {"target_item_id": "i9"}]
        },
    }
    assert reply_payload.structured_requirement_target_item(json.dumps(payload)) == "i9"
    payload["conversation_focus"]["requirements"] = [{"target_item_id": None}]
    assert reply_payload.structured_requirement_target_item(json.dumps(payload)) is None


# ------------------------------------------------------- step normalization


def test_normalize_typed_steps_skip_bad_and_expand_legacy() -> None:
    typed = {
        "id": "s1",
        "title": "版本",
        "collector": {"type": "command", "argv": ["python3", "--version"]},
    }
    steps = rubric_normalization._normalize_check_steps(
        [
            "bad",
            typed,
            {"collector": {"type": "command"}, "unknown_field": 1},
            {"argv": ["ls", "/tmp"]},
        ]
    )
    assert steps[0].id == "s1"
    assert steps[-1].argv == ["ls", "/tmp"]
    assert len(steps) == 2


def test_normalize_template_command_steps_skip_non_dict() -> None:
    steps = rubric_normalization._normalize_check_steps(
        [
            "bad",
            {"command_key": "unknown.cmd", "parameters": {"argv": ["cat", "/etc/os"]}},
        ],
        template_key="linux",
        template_commands=[_general_command()],
    )
    # 未知 command_key 但帶 argv 時，應以通用指令復原成恰好一個步驟，
    # 而不是把老師的檢查步驟整批略過。
    assert len(steps) == 1
    assert isinstance(steps[0], TeacherJudgeRubricCheckStep)
    assert steps[0].template_key == "system"
    assert steps[0].command_key == "system.run_command"
    assert steps[0].parameters["argv"] == ["cat", "/etc/os"]


def test_normalize_legacy_steps_without_catalog() -> None:
    steps = rubric_normalization._normalize_check_steps(
        [
            "bad",
            {"argv": [], "cwd": "/srv"},
            {"argv": ["ls"], "cwd": " /srv ", "timeout_seconds": "5"},
            {"argv": ["ls"], "cwd": "  "},
            {"command_key": "x.y"},
            {"template_key": "", "command_key": ""},
            {"command_key": "svc.status", "command_label": "狀態", "parameters": "bad"},
        ],
        template_key="linux",
    )
    assert steps[0].argv == ["ls"] and steps[0].cwd == "/srv"
    assert steps[0].timeout_seconds == 5
    assert steps[1].cwd is None
    assert steps[1].timeout_seconds == DEFAULT_SYSTEM_COMMAND_TIMEOUT_SECONDS
    assert [step.command_key for step in steps[2:]] == ["x.y", "svc.status"]
    assert steps[3].command_label == "狀態"


def test_normalize_rubric_items_bad_shapes() -> None:
    assert rubric_normalization.normalize_rubric_items("bad") == []
    items = rubric_normalization.normalize_rubric_items(
        ["bad", {"title": "t", "judgement_mode": "robot"}]
    )
    assert len(items) == 1
    assert items[0].judgement_mode == "ai"


def test_context_and_latest_request_helpers() -> None:
    assert rubric_normalization.rubric_context_data("{bad") == {}
    assert rubric_normalization.rubric_context_data("[]") == {}
    assert (
        svc._latest_teacher_request(
            [TeacherJudgeRubricChatMessage(role="assistant", content="hi")]
        )
        == ""
    )


def test_finalizer_completion_blockers_skip_invalid_inputs() -> None:
    blockers = proposal_rules.finalizer_completion_blockers(
        ["bad", {"id": "i1"}],
        [{"item": "not-an-item"}, {"item": _item(id="i2")}],
        template_commands=None,
        machine_entries=None,
    )
    # 無效的快照與 staged 項目（字串、缺必填 title）都要被略過，
    # 但有效的 staged 項目 i2（detectable=manual）仍要被評估並回傳阻擋。
    assert [blocker["item_id"] for blocker in blockers] == ["i2"]
    assert blockers[0]["reason_code"] == "automatic_detection_unsupported"


def test_duplicate_title_owner_paths() -> None:
    assert proposal_rules.duplicate_title_owner("   ", [], []) is None
    assert (
        proposal_rules.duplicate_title_owner(
            "Same", ["bad", {"id": "", "title": "same"}], [{"item": None}]
        )
        is None
    )
    staged = [{"item": _item(id="i7", title="SAME")}]
    assert proposal_rules.duplicate_title_owner("same", "bad", staged) == ("i7", "SAME")


# ----------------------------------------------------- candidate rejection


def test_candidate_rejection_machine_issue() -> None:
    item = _item(target_node_key="web", peer_node_key="web")
    reason = proposal_rules.proposal_candidate_rejection(
        item,
        {},
        capability_declared=False,
        ready_only=True,
        template_commands=None,
    )
    assert reason is not None and "機器目標無效" in reason


def _typed_file_step() -> TeacherJudgeRubricCheckStep:
    return TeacherJudgeRubricCheckStep.model_validate(
        {
            "id": "file.content",
            "title": "讀取檔案",
            "collector": {"type": "file_text", "path": "/root/test/test.txt"},
            "assertion": {"type": "text_contains", "expected": "hello"},
        }
    )


def test_candidate_rejection_detection_method_only_is_model_recoverable() -> None:
    item = _item(
        detectable="partial",
        detection_method=None,
        missing_information=["腳本取證方式"],
        check_steps=[_typed_file_step()],
    )
    reason = proposal_rules.proposal_candidate_rejection(
        item,
        {"id": "i1", "detectable": "partial"},
        capability_declared=False,
        ready_only=True,
        template_commands=None,
    )
    assert reason is not None
    assert "detection_method" in reason
    assert "不需要老師補充" in reason
    assert "詢問老師" not in reason
    # _rejection_result derives retryable/teacher_input_required from
    # missing_information, so the model-only gap must be cleared here.
    assert item.missing_information == []


def test_candidate_rejection_other_gaps_still_ask_teacher() -> None:
    item = _item(
        detectable="partial",
        detection_method=None,
        missing_information=["腳本取證方式", "檔案的絕對路徑"],
        check_steps=[_typed_file_step()],
    )
    reason = proposal_rules.proposal_candidate_rejection(
        item,
        {"id": "i1", "detectable": "partial"},
        capability_declared=False,
        ready_only=True,
        template_commands=None,
    )
    assert reason is not None and "詢問老師" in reason
    assert item.missing_information == ["腳本取證方式", "檔案的絕對路徑"]

    # A bare step-parameter gap is no longer reported as a model-only
    # argv hint (that branch was unreachable behind typed validation).
    argv_gap = _item(
        detectable="partial",
        missing_information=["要檢查的檔案、服務或記錄範圍"],
        check_steps=[_typed_file_step()],
    )
    reason = proposal_rules.proposal_candidate_rejection(
        argv_gap,
        {"id": "i1", "detectable": "partial"},
        capability_declared=False,
        ready_only=True,
        template_commands=None,
    )
    assert reason is not None and "argv" not in reason
    assert "詢問老師" in reason


def test_dispatch_create_missing_detection_method_is_retryable_not_teacher_input() -> None:
    state = dict(
        snapshot_items=[],
        analysis_revision=1,
        template_key="linux",
        template_commands=[],
        machine_entries=[{"node_key": "linux"}],
        ready_only=True,
        finalizer=False,
        read_ids=set(),
        staged_ops=[],
        rejected_ops=[],
        tool_calls=[],
    )
    arguments = {
        "title": "檢查檔案內容",
        "judgement_mode": "ai",
        "target_node_key": "linux",
        "missing_information": [],
        "check_steps": [
            {
                "id": "file.content",
                "title": "讀取檔案",
                "collector": {"type": "file_text", "path": "/root/test/test.txt"},
                "assertion": {"type": "text_contains", "expected": "hello"},
            }
        ],
    }
    result = proposal_dispatch.execute_checklist_tool(
        "create_checklist_item", arguments, ToolTurnState(**state)
    )
    assert result["retryable"] is True
    assert result["teacher_input_required"] is False
    assert result["reason_code"] == "proposal_rejected"
    assert "detection_method" in result["error"]
    assert state["staged_ops"] == []
    assert len(state["rejected_ops"]) == 1

    # Retrying with detection_method filled in stages the proposal.
    retry = proposal_dispatch.execute_checklist_tool(
        "create_checklist_item",
        {**arguments, "detection_method": "讀取指定檔案並核對包含 hello"},
        ToolTurnState(**state),
    )
    assert retry["staged"] == "add"
    assert len(state["staged_ops"]) == 1


# ------------------------------------------------------ teacher-facing text


def test_teacher_missing_gap_reply_location_result_and_remaining() -> None:
    item = _item(
        title="版本輸出",
        detectable="partial",
        missing_information=["檔案路徑與服務名稱", "預期結果", "其他事項"],
    )
    reply = proposal_replies.teacher_missing_gap_reply(item)
    assert "檢查位置、通過方式與「其他事項」" in reply
    assert "請補充檔案或程式的絕對路徑，以及服務、連接埠或記錄範圍" in reply
    assert "請補充預期文字或內容、版本" in reply
    assert "請補充「其他事項」" in reply

    plain = _item(title="zzz", detectable="partial", missing_information=["預期答案"])
    assert "請補充可直接比對的預期結果" in proposal_replies.teacher_missing_gap_reply(plain)
    assert proposal_replies._teacher_result_hints(_item(title="連接埠狀態")) == ["Port", "狀態"]


def test_teacher_result_hints_do_not_match_single_characters_inside_words() -> None:
    # 「執行」「列出」「序列」 contain 行/列 but ask for no line count.
    assert proposal_replies._teacher_result_hints(
        _item(title="確認 app 能正確執行")
    ) == ["狀態"]
    assert proposal_replies._teacher_result_hints(_item(title="列出所有服務")) == []
    assert proposal_replies._teacher_result_hints(_item(title="檢查序列號")) == []
    assert proposal_replies._teacher_result_hints(_item(title="輸出幾行")) == [
        "預期文字或內容",
        "行數",
    ]
    assert proposal_replies._teacher_result_hints(_item(title="資料列數量")) == ["行數"]
    reply = proposal_replies.teacher_missing_gap_reply(
        _item(
            title="確認 app 能正確執行",
            detectable="partial",
            missing_information=["預期結果"],
        )
    )
    assert "行數" not in reply
    assert "請補充狀態" in reply


def test_has_gap_marker_ascii_markers_need_word_boundaries() -> None:
    internal = proposal_rules.TEACHER_INTERNAL_GAP_MARKERS
    for gap in (
        "要檢查的 container 名稱",
        "main 分支的預期提交編號",
        "email 位址",
        "domain 名稱",
    ):
        assert proposal_rules.has_gap_marker(gap, internal) is False
    for gap in (
        "AI 判斷方式",
        "proposal_status 未設定",
        "collector.argv 必須是非空的字串陣列",
        "timeout_seconds 必須是 1-300 的整數",
    ):
        assert proposal_rules.has_gap_marker(gap, internal) is True
    # "Port" inside an English word is not a location marker either.
    assert proposal_rules.has_gap_marker("report 內容", ("Port",)) is False
    assert proposal_rules.has_gap_marker("連接埠 Port", ("Port",)) is True
    # Chinese markers keep plain substring matching.
    assert (
        proposal_rules.has_gap_marker(
            "檔案路徑", proposal_rules.TEACHER_LOCATION_GAP_MARKERS
        )
        is True
    )


def test_teacher_missing_gap_reply_keeps_container_gap_visible() -> None:
    item = _item(
        title="檢查容器",
        detectable="partial",
        missing_information=["要檢查的 container 名稱"],
    )
    reply = proposal_replies.teacher_missing_gap_reply(item)
    assert "請補充「要檢查的 container 名稱」" in reply
    assert "會影響檢查範圍或判定的資訊" not in reply


def test_proposal_unavailable_reply_variants() -> None:
    first = _item(id="a", title="同名", detectable="partial", missing_information=["x"])
    second = _item(
        id="b", title="同名", detectable="partial", missing_information=["y"]
    )
    reply = proposal_replies.proposal_unavailable_reply([first, second], [])
    assert reply.count("同名") == 1

    manual = _item(id="i1", title="壞 auto")
    raw_items = [
        "bad",
        {
            "id": "i1",
            "detectable": "auto",
            "check_steps": ["bad", {"template_key": "x", "command_key": "y"}],
        },
    ]
    reply = proposal_replies.proposal_unavailable_reply([manual], raw_items, [])
    assert "x/y" in reply

    unsupported = proposal_replies.proposal_unavailable_reply(
        [manual], [{"id": "i1", "detectable": "manual"}]
    )
    assert "仍未建立提案" in unsupported

    same = proposal_replies.proposal_unavailable_reply(
        [_item(detectable="auto", detection_method="m")], []
    )
    assert "相同內容" in same


def test_dedupe_helpers_and_title_coverage() -> None:
    untitled = (_item(title="  "), {}, "r")
    kept = proposal_replies.dedupe_rejected_ops_keep_latest([untitled, untitled])
    assert len(kept) == 2

    outcomes = [
        "raw",
        {"status": "rejected", "title": ""},
        {"status": "rejected", "title": "A"},
        {"status": "rejected", "title": "a", "n": 2},
    ]
    result = proposal_replies.dedupe_tool_outcomes_keep_latest(outcomes)  # type: ignore[arg-type]
    assert result[0] == "raw"
    assert result[2]["n"] == 2

    assert proposal_replies._title_covered_by_reply("anything", "") is False
    assert proposal_replies._title_covered_by_reply("檢查 Nginx 服務", "nginx") is True
    assert proposal_replies._title_covered_by_reply("沒有", "「」") is False
    assert proposal_replies._title_covered_by_reply("請看 main.log", "取得 main.log 檔案") is True


def test_dedupe_rejected_ops_keeps_same_title_distinct_items() -> None:
    web = (_item(id="web", title="服務狀態", detectable="partial"), {}, "web")
    db = (_item(id="db", title="服務狀態", detectable="partial"), {}, "db")
    assert proposal_replies.dedupe_rejected_ops_keep_latest([web, db]) == [web, db]
    # Same existing item retried: only the latest rejection survives.
    assert proposal_replies.dedupe_rejected_ops_keep_latest(
        [web, (_item(id="web", title="服務狀態", detectable="partial"), {}, "newer")]
    )[-1][2] == "newer"
    assert len(
        proposal_replies.dedupe_rejected_ops_keep_latest(
            [web, (_item(id="web", title="服務狀態", detectable="partial"), {}, "newer")]
        )
    ) == 1


def test_dedupe_rejected_ops_still_merges_create_retries_by_title() -> None:
    first = (_item(id="item-aaaaaaaa", title="新檢查", detectable="partial"), {}, "old")
    second = (_item(id="item-bbbbbbbb", title="新檢查", detectable="partial"), {}, "new")
    # Neither id is in the checklist: both attempts are creates of the same
    # requirement, so only the latest rejection survives.
    kept = proposal_replies.dedupe_rejected_ops_keep_latest(
        [first, second], existing_ids=set()
    )
    assert kept == [second]


def test_dedupe_rejected_ops_keeps_existing_items_with_minted_looking_ids() -> None:
    first = (_item(id="item-aaaaaaaa", title="服務狀態", detectable="partial"), {}, "old")
    second = (_item(id="item-bbbbbbbb", title="服務狀態", detectable="partial"), {}, "new")
    # Both ids already exist in the checklist (created and applied in an
    # earlier turn), so the same title must not merge two distinct items.
    kept = proposal_replies.dedupe_rejected_ops_keep_latest(
        [first, second], existing_ids={"item-aaaaaaaa", "item-bbbbbbbb"}
    )
    assert kept == [first, second]


def test_dedupe_tool_outcomes_keeps_same_title_distinct_existing_items() -> None:
    outcomes = [
        {"status": "rejected", "item_id": "web", "title": "服務狀態"},
        {"status": "rejected", "item_id": "db", "title": "服務狀態"},
    ]
    # Both ids are in the checklist, so the same title must not merge
    # two distinct items in the tool outcome list.
    kept = proposal_replies.dedupe_tool_outcomes_keep_latest(
        outcomes, existing_ids={"web", "db"}
    )
    assert kept == outcomes
    # Retrying the same existing item keeps only the latest outcome.
    retried = [
        {"status": "rejected", "item_id": "web", "title": "服務狀態", "n": 1},
        {"status": "rejected", "item_id": "web", "title": "服務狀態", "n": 2},
    ]
    kept = proposal_replies.dedupe_tool_outcomes_keep_latest(
        retried, existing_ids={"web"}
    )
    assert len(kept) == 1 and kept[0]["n"] == 2
    # Create retries mint a fresh id each time and neither is in the
    # checklist, so they still collapse by title into one entry.
    creates = [
        {"status": "rejected", "item_id": "item-aaaaaaaa", "title": "新檢查", "n": 1},
        {"status": "rejected", "item_id": "item-bbbbbbbb", "title": "新檢查", "n": 2},
    ]
    kept = proposal_replies.dedupe_tool_outcomes_keep_latest(
        creates, existing_ids=set()
    )
    assert len(kept) == 1 and kept[0]["n"] == 2


def test_title_coverage_ignores_tokens_shared_with_established_items() -> None:
    reply = "已把 nginx 服務狀態整理成提案。"
    assert proposal_replies._title_covered_by_reply(reply, "nginx 設定檔內容") is True
    assert (
        proposal_replies._title_covered_by_reply(
            reply, "nginx 設定檔內容", other_titles=["nginx 服務狀態"]
        )
        is False
    )
    assert (
        proposal_replies._title_covered_by_reply(
            reply, "nginx 服務狀態", other_titles=["nginx 設定檔內容"]
        )
        is True
    )


# --------------------------------------------------------------- vLLM client


async def test_request_vllm_with_retry_deadline_and_second_connect_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(httpx.ReadTimeout):
        await chat_transport._request_vllm_with_retry(
            {}, profile=VLLMRequestProfile.CONFIGURED_TEXT, timeout=0
        )

    calls: list[float] = []

    async def failing(payload: Any, *, profile: Any, timeout: float) -> Any:
        calls.append(timeout)
        raise httpx.ConnectError("down")

    async def no_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr(
        chat_transport, "teacher_judge_client", SimpleNamespace(create_chat_completion=failing)
    )
    monkeypatch.setattr(
        chat_transport,
        "asyncio",
        SimpleNamespace(
            wait_for=asyncio.wait_for,
            sleep=no_sleep,
            TimeoutError=asyncio.TimeoutError,
        ),
    )
    with pytest.raises(httpx.ConnectError):
        await chat_transport._request_vllm_with_retry(
            {}, profile=VLLMRequestProfile.CONFIGURED_TEXT, timeout=30
        )
    assert len(calls) == 2


async def test_call_vllm_message_success_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_transport, "settings", _settings())
    responses: list[Any] = []

    async def fake_request(payload: Any, *, profile: Any, timeout: float) -> Any:
        step = responses.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    monkeypatch.setattr(chat_transport, "_request_vllm_with_retry", fake_request)

    responses.append({"choices": [{"message": {"content": 42}}]})
    message, metrics = await chat_transport.call_vllm_message({"messages": []})
    assert message["content"] == "42"
    assert metrics["usage_reported"] is False
    assert metrics["response_model"] is None

    responses.append({"choices": [{"message": "text"}]})
    with pytest.raises(HTTPException) as exc:
        await chat_transport.call_vllm_message({"messages": []})
    assert exc.value.status_code == 502

    responses.append(httpx.ReadTimeout("slow"))
    with pytest.raises(HTTPException) as exc:
        await chat_transport.call_vllm_message({"messages": []})
    assert exc.value.status_code == 504

    request = httpx.Request("POST", "http://vllm.test")
    responses.append(
        httpx.HTTPStatusError(
            "bad", request=request, response=httpx.Response(500, request=request)
        )
    )
    with pytest.raises(HTTPException) as exc:
        await chat_transport.call_vllm_message({"messages": []})
    assert exc.value.status_code == 502


def test_tool_arguments_and_embedded_calls() -> None:
    assert chat_transport.tool_arguments({"a": 1}) == {"a": 1}
    assert chat_transport.tool_arguments(5) is None
    assert reply_payload.contains_embedded_tool_call("<tool_call>x") is True
    assert reply_payload.contains_embedded_tool_call("```json\n{bad json}\n```") is False
    nested = '```json\n{"tool_call": {"name": "list_checklist"}}\n```'
    assert reply_payload.contains_embedded_tool_call(nested) is True


def test_reply_payload_object_variants() -> None:
    assert reply_payload._is_reply_payload_object({"conversation_focus": {}}) is True
    leftover, payload = reply_payload.reply_payload_object('前言 {"x": 1} 後記')
    assert payload is None
    assert leftover == '前言 {"x": 1} 後記'


# -------------------------------------------------------- tool dispatching


def _dispatch(
    name: str,
    arguments: dict[str, Any],
    *,
    snapshot: Any = None,
    staged: list[dict[str, Any]] | None = None,
    read_ids: set[str] | None = None,
    machine_entries: list[dict[str, Any]] | None = None,
    template_commands: list[TeacherJudgeTemplateCommand] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    tool_calls: list[dict[str, Any]] = []
    result = proposal_dispatch._dispatch_checklist_tool(
        name,
        arguments,
        ToolTurnState(
            snapshot_items=snapshot if snapshot is not None else [],
            analysis_revision=1,
            template_key="linux",
            template_commands=template_commands,
            machine_entries=machine_entries,
            ready_only=True,
            read_ids=read_ids if read_ids is not None else set(),
            staged_ops=staged if staged is not None else [],
            rejected_ops=[],
            tool_calls=tool_calls,
        ),
    )
    return result, tool_calls


_MACHINES = [{"node_key": "web", "display_label": "P1"}]


def test_dispatch_rejects_bad_read_arguments() -> None:
    assert _dispatch("list_checklist", {"x": 1})[0]["error"] == "不支援的工具或參數"
    # 提供含該 id 的 snapshot：拿掉未知參數檢查後，get 會直接回傳項目，
    # 因此錯誤文字必須是參數檢查的訊息，而非「找不到檢查項目」。
    assert (
        _dispatch(
            "get_checklist_item",
            {"id": "a", "x": 1},
            snapshot=[{"id": "a", "title": "甲", "detectable": "manual"}],
        )[0]["error"]
        == "不支援的工具或參數"
    )
    assert "項目 ID" in _dispatch("get_checklist_item", {"id": " "})[0]["error"]
    assert _dispatch("unknown_tool", {})[0]["error"] == "不支援的工具或參數"


def test_dispatch_create_rejections(monkeypatch: pytest.MonkeyPatch) -> None:
    # 必須是未知參數檢查的訊息：拿掉該檢查後，這筆候選會改走後續的
    # 候選拒絕路徑，錯誤文字就不同了。
    assert (
        _dispatch("create_checklist_item", {"title": "a", "bogus": 1})[0]["error"]
        == "不支援的工具或參數"
    )
    assert "title" in _dispatch("create_checklist_item", {"title": " "})[0]["error"]
    result, _ = _dispatch(
        "create_checklist_item",
        {"title": "新項目", "target_node_key": "P9"},
        machine_entries=_MACHINES,
    )
    assert "node_key" in result["error"]

    monkeypatch.setattr(proposal_dispatch, "normalize_rubric_items", lambda *_a, **_k: [])
    result, _ = _dispatch("create_checklist_item", {"title": "新項目"})
    assert "無法解析" in result["error"]


def test_dispatch_edit_rejects_blank_title_instead_of_renaming() -> None:
    snapshot = [{"id": "i1", "title": "舊標題", "detectable": "manual"}]
    for bad_title in ("", "   ", None, 123):
        result, tool_calls = _dispatch(
            "edit_checklist_item",
            {"id": "i1", "title": bad_title},
            snapshot=snapshot,
            read_ids={"i1"},
        )
        assert "title 不可空白" in result["error"], bad_title
        assert not any(call.get("status") == "staged" for call in tool_calls)


def test_error_outcome_uses_current_title_when_edit_title_is_blank() -> None:
    tool_calls: list[dict[str, Any]] = []
    result = proposal_dispatch.execute_checklist_tool(
        "edit_checklist_item",
        {"id": "i1", "title": "   "},
        ToolTurnState(
            snapshot_items=[{"id": "i1", "title": "舊標題", "detectable": "manual"}],
            analysis_revision=1,
            template_key="linux",
            template_commands=[],
            machine_entries=None,
            ready_only=True,
            read_ids={"i1"},
            staged_ops=[],
            rejected_ops=[],
            tool_calls=tool_calls,
        ),
    )
    assert "title 不可空白" in result["error"]
    assert "「舊標題」" in result["error"]
    assert len(tool_calls) == 1
    assert tool_calls[0]["status"] == "error"
    assert tool_calls[0]["item_id"] == "i1"
    assert tool_calls[0]["title"] == "舊標題"


def test_retry_exhausted_keeps_snapshot_title_when_edit_title_is_blank() -> None:
    turn = ToolTurnState(
        snapshot_items=[{"id": "i1", "title": "舊標題", "detectable": "manual"}],
        analysis_revision=1,
        template_key="linux",
        template_commands=[],
        machine_entries=None,
        ready_only=False,
        read_ids={"i1"},
        staged_ops=[],
        rejected_ops=[],
        tool_calls=[],
    )
    state = proposal_tool_calls.LoopState(
        turn=turn,
        base_request={},
        messages=[],
        metrics={},
        chat_mode=False,
        rubric_available=True,
        require_rubric=False,
        reply_format=None,
        main_completion_budget=4096,
        per_call_max_tokens=4096,
    )
    for attempt in range(3):
        proposal_tool_calls.run_tool_call(
            state,
            {
                "id": f"call_{attempt}",
                "type": "function",
                "function": {
                    "name": "edit_checklist_item",
                    "arguments": json.dumps(
                        {"id": "i1", "title": "   "}, ensure_ascii=False
                    ),
                },
            },
        )
    assert turn.tool_calls[-1]["reason_code"] == "tool_retry_exhausted"
    assert turn.tool_calls[-1]["title"] == "舊標題"
    reply = proposal_replies.tool_error_reply(list(state.pending_errors.values()))
    assert "舊標題" in reply
    assert "「   」" not in reply


def test_guard_error_constants_are_shared_between_loop_layers() -> None:
    assert proposal_tool_loop._UNKNOWN_TOOL_ERROR is (
        proposal_tool_calls._UNKNOWN_TOOL_ERROR
    )
    assert proposal_tool_loop._STAGED_REVISIT_ERROR is (
        proposal_tool_calls._STAGED_REVISIT_ERROR
    )


def test_dispatch_edit_rejections(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = [{"id": "i1", "title": "舊", "detectable": "manual"}]
    # 提供 snapshot 與 read_ids：拿掉未知參數檢查後，這筆呼叫會走
    # 「沒有提供任何變更欄位」分支而不報錯，因此錯誤文字必須是參數檢查的訊息。
    assert (
        _dispatch(
            "edit_checklist_item",
            {"id": "i1", "x": 1},
            snapshot=snapshot,
            read_ids={"i1"},
        )[0]["error"]
        == "不支援的工具或參數"
    )
    assert "ID" in _dispatch("edit_checklist_item", {"id": ""})[0]["error"]
    assert "找不到" in _dispatch("edit_checklist_item", {"id": "zz"})[0]["error"]

    result, _ = _dispatch(
        "edit_checklist_item",
        {"id": "i1", "target_node_key": "P9"},
        snapshot=snapshot,
        read_ids={"i1"},
        machine_entries=_MACHINES,
    )
    assert "node_key" in result["error"]

    original_normalize = proposal_dispatch.normalize_rubric_items
    monkeypatch.setattr(proposal_dispatch, "normalize_rubric_items", lambda *_a, **_k: [])
    result, _ = _dispatch(
        "edit_checklist_item",
        {"id": "i1", "title": "新"},
        snapshot=snapshot,
        read_ids={"i1"},
    )
    assert "無法解析" in result["error"]

    monkeypatch.setattr(proposal_dispatch, "normalize_rubric_items", original_normalize)
    monkeypatch.setattr(
        proposal_rules,
        "typed_item_issues",
        lambda *_a, **_k: [{"field": "check_steps", "message": "壞掉"}],
    )
    result, _ = _dispatch(
        "edit_checklist_item",
        {"id": "i1", "title": "新"},
        snapshot=snapshot,
        read_ids={"i1"},
    )
    assert result["reason_code"] == "check_plan_contract_invalid"


# ------------------------------------------------------------ tool loop


def _scripted(responses: list[dict[str, Any]]):
    calls: list[dict[str, Any]] = []

    async def fake_call(payload: dict[str, Any], timeout: float = 60.0) -> Any:
        calls.append(payload)
        return responses.pop(0), _metrics()

    return calls, fake_call


async def test_tool_loop_ignores_non_dict_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_transport, "settings", _settings())
    _calls, fake = _scripted(
        [{"role": "assistant", "content": "最後回覆", "tool_calls": ["bad"]}]
    )
    monkeypatch.setattr(chat_transport, "call_vllm_message", fake)
    content, *_rest = await proposal_tool_loop.run_proposal_tool_loop(
        {"messages": [], "max_tokens": 512},
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=None,
        machine_entries=None,
        analysis_revision=1,
        rubric_available=True,
    )
    assert content == "最後回覆"


# --------------------------------------------------------- chat orchestration


async def test_model_not_configured_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(chat_transport, "settings", _settings(VLLM_MODEL_NAME=""))

    async def _must_not_be_called(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("模型未設定時守衛應在呼叫上游之前擋下")

    # 守衛被拿掉時，流程會走到這些上游入口；它們被換成一被呼叫就
    # AssertionError 的替身，測試不會真的對外連線，也不會因連線失敗
    # 得到的 502／504 HTTPException 而誤判通過。
    monkeypatch.setattr(chat_transport, "call_vllm", _must_not_be_called)
    monkeypatch.setattr(chat_transport, "call_vllm_message", _must_not_be_called)
    monkeypatch.setattr(svc, "run_proposal_tool_loop", _must_not_be_called)

    message = TeacherJudgeRubricChatMessage(role="user", content="hi")
    with pytest.raises(HTTPException) as exc:
        await svc.summarize_conversation([message])
    assert exc.value.status_code == 503

    with pytest.raises(HTTPException) as exc:
        await svc.chat_with_rubric([message], "{}")
    assert exc.value.status_code == 503

    with pytest.raises(HTTPException) as exc:
        await attachment_itemwise.extract_attachment_requirements("doc")
    assert exc.value.status_code == 503

    # analyze_attachments_itemwise 自己的守衛在 extract 之前：若只刪掉
    # analyze 的守衛而 extract 的守衛仍在，仍會得到 503，因此把 extract
    # 也換成不可呼叫的替身，才能驗到 analyze 自己的守衛。
    monkeypatch.setattr(
        attachment_itemwise, "extract_attachment_requirements", _must_not_be_called
    )
    with pytest.raises(HTTPException) as exc:
        await attachment_itemwise.analyze_attachments_itemwise(
            rubric_context="{}", attachment_context="x"
        )
    assert exc.value.status_code == 503


def _patch_loop(
    monkeypatch: pytest.MonkeyPatch,
    *,
    content: str,
    staged: list[dict[str, Any]],
    completion_tokens: int = 10,
    rejected_ops: list[Any] | None = None,
    tool_outcomes: list[dict[str, Any]] | None = None,
) -> None:
    async def fake_loop(*_args: Any, **_kwargs: Any) -> Any:
        return (
            content,
            _metrics(completion_tokens),
            staged,
            rejected_ops or [],
            tool_outcomes or [],
        )

    monkeypatch.setattr(chat_transport, "settings", _settings())
    monkeypatch.setattr(svc, "run_proposal_tool_loop", fake_loop)


def _allow_check_adherence(
    monkeypatch: pytest.MonkeyPatch, calls: list[Any] | None = None
) -> None:
    from app.ai.role_contracts import (
        AdherenceReason,
        AdherenceResult,
        AdherenceVerdict,
    )

    async def allowed(*_args: Any, **_kwargs: Any) -> AdherenceResult:
        if calls is not None:
            calls.append(_args)
        return AdherenceResult(AdherenceVerdict.ALLOW, AdherenceReason.NONE)

    monkeypatch.setattr(svc, "check_adherence", allowed)


def _fail_check_adherence(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.ai.role_contracts import (
        AdherenceReason,
        AdherenceResult,
        AdherenceVerdict,
    )

    async def failed(*_args: Any, **_kwargs: Any) -> AdherenceResult:
        return AdherenceResult(
            AdherenceVerdict.INSUFFICIENT_CONTEXT, AdherenceReason.CHECK_FAILED
        )

    monkeypatch.setattr(svc, "check_adherence", failed)


def _staged_entry(title: str = "新項目") -> dict[str, Any]:
    item = _item(id="item-1", title=title)
    return {"item": item, "operation": "add", "raw": item.model_dump(mode="json")}


async def test_chat_blocks_action_when_budget_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_loop(
        monkeypatch,
        content=json.dumps({"reply": "好了", "proposal_status": "ready"}),
        staged=[_staged_entry()],
        completion_tokens=1000,
    )
    result = await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="新增")],
        json.dumps({"items": []}),
        rubric_available=True,
        completion_token_budget=1000,
    )
    assert result.reply == svc.TEACHER_ADHERENCE_FALLBACK
    assert result.proposal is None
    assert result.proposal_status == "none"


async def test_chat_empty_reply_with_staged_ops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_loop(monkeypatch, content="", staged=[_staged_entry("磁碟空間")])
    result = await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="新增")],
        json.dumps({"items": []}),
        rubric_available=True,
    )
    assert "「磁碟空間」整理成提案" in result.reply
    assert result.proposal and result.proposal[0]["operation"] == "add"


async def test_chat_refine_empty_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_loop(monkeypatch, content="", staged=[])
    with pytest.raises(HTTPException) as exc:
        await svc.chat_with_rubric(
            [TeacherJudgeRubricChatMessage(role="user", content="潤飾")],
            json.dumps({"items": []}),
            is_refine=True,
            rubric_available=True,
        )
    assert exc.value.status_code == 502
    assert "無法確認是否需要修改" in exc.value.detail


async def test_chat_refine_blocked_action_with_empty_reply_returns_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The action gate blocks on a token-budget shortfall and clears
    # staged_ops; an empty final reply must then reach the blocked branch
    # instead of raising 502 from _empty_reply_text in refine mode.
    _patch_loop(
        monkeypatch,
        content="",
        staged=[_staged_entry()],
        completion_tokens=1000,
        tool_outcomes=[
            {
                "status": "staged",
                "title": "新項目",
                "item_id": "item-1",
                "tool": "create_checklist_item",
            }
        ],
    )
    result = await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="潤飾")],
        json.dumps({"items": []}),
        is_refine=True,
        rubric_available=True,
        completion_token_budget=1000,
    )
    assert result.reply == svc.TEACHER_ADHERENCE_FALLBACK
    assert result.proposal == []
    assert result.proposal_status == "none"
    assert result.tool_calls is not None
    assert result.tool_calls[0]["status"] == "error"
    assert (
        result.tool_calls[0]["reason_code"]
        == "teacher_judge_action_adherence_blocked"
    )


async def test_chat_refine_with_rubric_skips_free_text_adherence_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Refine replies are replaced by the readiness workflow downstream, so
    # the free-text check must not run when a rubric file is selected.
    calls: list[Any] = []
    _allow_check_adherence(monkeypatch, calls)
    _patch_loop(
        monkeypatch,
        content=json.dumps({"reply": "潤飾完成", "proposal_status": "none"}),
        staged=[],
    )
    result = await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="潤飾")],
        json.dumps({"items": []}),
        is_refine=True,
        rubric_available=True,
    )
    assert calls == []
    assert result.reply == "潤飾完成"


async def test_chat_free_text_check_still_runs_without_refine_or_rubric(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    _allow_check_adherence(monkeypatch, calls)
    content = json.dumps({"reply": "你好", "proposal_status": "none"})
    _patch_loop(monkeypatch, content=content, staged=[])
    await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="你好")],
        json.dumps({"items": []}),
        rubric_available=True,
    )
    assert len(calls) == 1

    calls.clear()
    _patch_loop(monkeypatch, content=content, staged=[])
    await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="你好")],
        json.dumps({"items": []}),
        is_refine=True,
        rubric_available=False,
    )
    assert len(calls) == 1


async def test_chat_prior_proposal_follow_up_keeps_prose_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_check_adherence(monkeypatch)
    _patch_loop(
        monkeypatch,
        content=json.dumps(
            {
                "reply": "已建立提案，請在提案清單查看後套用。",
                "proposal_status": "none",
            }
        ),
        staged=[],
    )
    result = await svc.chat_with_rubric(
        [
            TeacherJudgeRubricChatMessage(role="user", content="檢查 Python 版本"),
            TeacherJudgeRubricChatMessage(
                role="assistant",
                content="已建立 1 項提案，請在下方提案清單確認後套用。",
            ),
            TeacherJudgeRubricChatMessage(
                role="user", content="剛剛做好了嗎？要去哪裡套用？"
            ),
        ],
        json.dumps({"items": []}),
        rubric_available=True,
    )
    assert result.reply == "已建立提案，請在提案清單查看後套用。"
    assert result.proposal is None

    # Without a prior proposal announcement, the same prose claim is a
    # current-turn false claim and is still replaced.
    _patch_loop(
        monkeypatch,
        content=json.dumps(
            {
                "reply": "已建立提案，請在提案清單查看後套用。",
                "proposal_status": "none",
            }
        ),
        staged=[],
    )
    result = await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="檢查 Python 版本")],
        json.dumps({"items": []}),
        rubric_available=True,
    )
    assert "沒有成功整理出可套用的提案" in result.reply


def _missing_location_rejected() -> tuple[TeacherJudgeRubricItem, dict[str, Any], str]:
    item = TeacherJudgeRubricItem.model_validate(
        {
            "id": "program",
            "title": "執行 main.py",
            "detectable": "partial",
            "missing_information": ["缺少檔案或程式的絕對路徑"],
            "check_steps": [
                {
                    "id": "check.1",
                    "title": "唯讀取證",
                    "collector": {"type": "command", "argv": ["python3", "main.py"]},
                    "assertion": {"type": "returncode_equals", "expected": 0},
                }
            ],
        }
    )
    return item, item.model_dump(mode="json"), "information_missing"


def _other_missing_location_rejected() -> tuple[
    TeacherJudgeRubricItem, dict[str, Any], str
]:
    item = TeacherJudgeRubricItem.model_validate(
        {
            "id": "other-program",
            "title": "執行 other.py",
            "detectable": "partial",
            "missing_information": ["缺少檔案或程式的絕對路徑"],
            "check_steps": [
                {
                    "id": "check.1",
                    "title": "唯讀取證",
                    "collector": {"type": "command", "argv": ["python3", "other.py"]},
                    "assertion": {"type": "returncode_equals", "expected": 0},
                }
            ],
        }
    )
    return item, item.model_dump(mode="json"), "information_missing"


def _staged_absolute_path_entry(
    *, item_id: str, title: str, operation: str = "add"
) -> dict[str, Any]:
    item = TeacherJudgeRubricItem.model_validate(
        {
            "id": item_id,
            "title": title,
            "detectable": "auto",
            "check_steps": [
                {
                    "id": "check.1",
                    "title": "唯讀取證",
                    "collector": {
                        "type": "command",
                        "argv": ["python3", "/srv/main.py"],
                    },
                    "assertion": {"type": "returncode_equals", "expected": 0},
                }
            ],
        }
    )
    return {"item": item, "operation": operation, "raw": item.model_dump(mode="json")}


def _rejected_main_outcome() -> dict[str, Any]:
    return {
        "tool": "create_checklist_item",
        "status": "rejected",
        "title": "執行 main.py",
        "item_id": "program",
        "reason": "缺少絕對路徑",
        "reason_code": "information_missing",
    }


def _contract_error_outcome() -> dict[str, Any]:
    return {
        "tool": "create_checklist_item",
        "status": "error",
        "attempt_key": "create_checklist_item:檢查設定檔",
        "title": "檢查設定檔",
        "reason": "檢查步驟驗證失敗",
        "reason_code": "check_plan_contract_invalid",
        "item_id": "config",
    }


async def test_chat_tool_error_keeps_missing_location_question_and_focus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_check_adherence(monkeypatch)
    _patch_loop(
        monkeypatch,
        content=json.dumps({"reply": "先看看", "proposal_status": "none"}),
        staged=[],
        rejected_ops=[_missing_location_rejected()],
        tool_outcomes=[_contract_error_outcome()],
    )
    result = await svc.chat_with_rubric(
        [
            TeacherJudgeRubricChatMessage(
                role="user", content="執行 main.py，另外檢查設定檔"
            )
        ],
        json.dumps({"items": []}),
        rubric_available=True,
    )
    assert "檢查設定檔" in result.reply
    assert "本次修正已停止" in result.reply
    assert "執行 main.py" in result.reply
    assert "絕對路徑" in result.reply
    assert result.proposal_status == "needs_information"
    assert result.conversation_focus is not None
    by_key = {
        requirement["focus_key"]: requirement
        for requirement in result.conversation_focus["requirements"]
    }
    assert by_key["program"]["status"] == "needs_information"
    assert by_key["config"]["status"] == "analysis_error"


async def test_chat_tool_error_keeps_other_rejected_gaps_when_nothing_staged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _allow_check_adherence(monkeypatch)
    gap_item = TeacherJudgeRubricItem.model_validate(
        {
            "id": "disk-usage",
            "title": "檢查磁碟用量",
            "detectable": "partial",
            "missing_information": ["預期結果"],
            "check_steps": [],
        }
    )
    _patch_loop(
        monkeypatch,
        content=json.dumps({"reply": "先看看", "proposal_status": "none"}),
        staged=[],
        rejected_ops=[(gap_item, gap_item.model_dump(mode="json"), "missing")],
        tool_outcomes=[_contract_error_outcome()],
    )
    result = await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="檢查磁碟用量")],
        json.dumps({"items": []}),
        rubric_available=True,
    )
    assert "本次修正已停止" in result.reply
    assert "檢查磁碟用量" in result.reply


async def test_chat_check_failed_after_same_title_restage_keeps_retryable_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fail_check_adherence(monkeypatch)
    _patch_loop(
        monkeypatch,
        content=json.dumps({"reply": "好了", "proposal_status": "ready"}),
        staged=[
            _staged_absolute_path_entry(
                item_id="program-retry", title="執行 main.py"
            )
        ],
        rejected_ops=[_missing_location_rejected()],
        tool_outcomes=[
            _rejected_main_outcome(),
            {
                "tool": "create_checklist_item",
                "status": "staged",
                "title": "執行 main.py",
                "item_id": "program-retry",
            },
        ],
    )
    result = await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="執行 main.py")],
        json.dumps({"items": []}),
        rubric_available=True,
    )
    assert result.reply == svc.TEACHER_ADHERENCE_CHECK_FAILED_FALLBACK
    assert "絕對路徑" not in result.reply
    assert result.proposal is None
    assert result.proposal_status != "needs_information"


async def test_chat_check_failed_after_same_id_rename_keeps_retryable_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fail_check_adherence(monkeypatch)
    _patch_loop(
        monkeypatch,
        content=json.dumps({"reply": "好了", "proposal_status": "ready"}),
        staged=[
            _staged_absolute_path_entry(
                item_id="program", title="執行結果", operation="update"
            )
        ],
        rejected_ops=[_missing_location_rejected()],
        tool_outcomes=[
            _rejected_main_outcome(),
            {
                "tool": "create_checklist_item",
                "status": "staged",
                "title": "執行結果",
                "item_id": "program",
            },
        ],
    )
    result = await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="執行 main.py")],
        json.dumps({"items": []}),
        rubric_available=True,
    )
    assert result.reply == svc.TEACHER_ADHERENCE_CHECK_FAILED_FALLBACK
    assert "絕對路徑" not in result.reply
    assert result.proposal is None
    assert result.proposal_status != "needs_information"


async def test_chat_check_failed_keeps_other_missing_location_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fail_check_adherence(monkeypatch)
    _patch_loop(
        monkeypatch,
        content=json.dumps({"reply": "好了", "proposal_status": "ready"}),
        staged=[
            _staged_absolute_path_entry(
                item_id="program-retry", title="執行 main.py"
            )
        ],
        rejected_ops=[
            _missing_location_rejected(),
            _other_missing_location_rejected(),
        ],
        tool_outcomes=[
            _rejected_main_outcome(),
            {
                "tool": "create_checklist_item",
                "status": "staged",
                "title": "執行 main.py",
                "item_id": "program-retry",
            },
            {
                "tool": "create_checklist_item",
                "status": "rejected",
                "title": "執行 other.py",
                "item_id": "other-program",
                "reason": "缺少絕對路徑",
                "reason_code": "information_missing",
            },
        ],
    )
    result = await svc.chat_with_rubric(
        [
            TeacherJudgeRubricChatMessage(
                role="user", content="執行 main.py，另外執行 other.py"
            )
        ],
        json.dumps({"items": []}),
        rubric_available=True,
    )
    assert svc.TEACHER_ADHERENCE_CHECK_FAILED_FALLBACK in result.reply
    assert "執行 other.py" in result.reply
    assert "絕對路徑" in result.reply
    assert "執行 main.py" not in result.reply


def test_merge_conversation_focuses_dedupes_and_caps() -> None:
    first = {
        "turn_kind": "follow_up",
        "requirements": [
            {"focus_key": f"a{i}", "status": "needs_information"}
            for i in range(5)
        ],
    }
    second = {
        "turn_kind": "follow_up",
        "requirements": [
            {"focus_key": "a0", "status": "analysis_error"},
            *[
                {"focus_key": f"b{i}", "status": "analysis_error"}
                for i in range(5)
            ],
        ],
    }
    merged = svc._merge_conversation_focuses(first, second)
    assert len(merged["requirements"]) == 8
    assert merged["requirements"][0]["focus_key"] == "a0"
    assert merged["requirements"][0]["status"] == "needs_information"


async def test_chat_reply_falls_back_when_no_budget_for_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_loop(
        monkeypatch,
        content=json.dumps({"reply": "你好", "proposal_status": "none"}),
        staged=[],
        completion_tokens=1000,
    )
    result = await svc.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="你好")],
        json.dumps({"items": []}),
        rubric_available=True,
        completion_token_budget=1000,
    )
    assert result.reply == svc.TEACHER_ADHERENCE_FALLBACK


# ---------------------------------------------------------- attachments


def test_parse_attachment_extraction_errors() -> None:
    assert attachment_itemwise._parse_attachment_extraction("[1]")[1] is not None
    assert attachment_itemwise._parse_attachment_extraction(json.dumps({"error": " 壞 "})) == (
        [],
        "壞",
    )
    assert attachment_itemwise._parse_attachment_extraction(json.dumps({"items": "x"})) == (
        [],
        "AI 拆解結果缺少項目清單",
    )


def _source() -> dict[str, Any]:
    return {
        "source_index": 1,
        "source_label": "第 1 列",
        "source_item_id": "src-1",
        "title": "需求",
        "description": "說明",
    }


def test_itemwise_result_variants() -> None:
    needs = svc.TeacherJudgeChatResult(
        reply="缺資訊",
        proposal=None,
        metrics=_metrics(),  # type: ignore[arg-type]
        conversation_focus={"requirements": ["bad", {"missing_information": [" "]}]},
        proposal_status="needs_information",
    )
    assert attachment_itemwise._itemwise_focus_missing(needs) == []
    assert attachment_itemwise._itemwise_result_from_chat(_source(), needs)["status"] == (
        "needs_information"
    )

    unsupported = svc.TeacherJudgeChatResult(
        reply="不支援",
        proposal=None,
        metrics=_metrics(),  # type: ignore[arg-type]
        proposal_status="unsupported",
    )
    row = attachment_itemwise._itemwise_result_from_chat(_source(), unsupported)
    assert row["status"] == "unsupported"

    error = svc.TeacherJudgeChatResult(
        reply="壞了",
        proposal=None,
        metrics=_metrics(),  # type: ignore[arg-type]
        proposal_status=None,
    )
    assert attachment_itemwise._itemwise_result_from_chat(_source(), error)["status"] == (
        "analysis_error"
    )

    failure = attachment_itemwise._itemwise_error_result(
        _source(), HTTPException(status_code=502, detail={"message": "上游失敗"})
    )
    assert failure["detail"] == "AI 回覆失敗：上游失敗"

    reply = attachment_itemwise._itemwise_reply([{**row, "detail": ""}], 1)
    assert "目前無法安全取證：沒有合適的檢查方式" in reply


async def test_itemwise_rejects_conflicting_merged_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_transport, "settings", _settings())

    async def fake_extract(*_args: Any, **_kwargs: Any) -> Any:
        return [_source()], None, _metrics()

    operation = {"id": "item-9", "title": "需求", "detectable": "manual"}

    async def fake_analyze(**_kwargs: Any) -> Any:
        return svc.TeacherJudgeChatResult(
            reply="ok",
            proposal=[dict(operation, operation="add")],
            metrics=_metrics(),  # type: ignore[arg-type]
            proposal_status="ready",
        )

    monkeypatch.setattr(attachment_itemwise, "extract_attachment_requirements", fake_extract)
    monkeypatch.setattr(attachment_itemwise, "analyze_requirement_item", fake_analyze)
    monkeypatch.setattr(
        attachment_itemwise,
        "typed_item_issues",
        lambda *_a, **_k: [{"message": "conflict"}],
    )
    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        attachment_context="附件",
    )
    assert result.item_results[0]["status"] == "analysis_error"
    assert result.proposal is None


async def test_itemwise_missing_target_node_only_marks_that_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(chat_transport, "settings", _settings())

    async def fake_extract(*_args: Any, **_kwargs: Any) -> Any:
        return [
            {**_source(), "source_index": 1, "source_label": "第 1 列", "title": "缺節點"},
            {**_source(), "source_index": 2, "source_label": "第 2 列", "title": "有節點"},
        ], None, _metrics()

    def _operation(title: str, target: str | None) -> dict[str, Any]:
        return {
            "id": f"item-{title}",
            "title": title,
            "detectable": "auto",
            "judgement_mode": "ai",
            "detection_method": "讀取 Python 版本",
            "missing_information": [],
            "check_steps": [
                {
                    "id": "version",
                    "title": "讀取版本",
                    "collector": {"type": "command", "argv": ["python3", "--version"]},
                    "assertion": {"type": "returncode_equals", "expected": 0},
                }
            ],
            **({"target_node_key": target} if target else {}),
            "operation": "add",
        }

    async def fake_analyze(**kwargs: Any) -> Any:
        title = kwargs["source"]["title"]
        return svc.TeacherJudgeChatResult(
            reply="ok",
            proposal=[
                _operation(title, "web" if title == "有節點" else None)
            ],
            metrics=_metrics(),  # type: ignore[arg-type]
            proposal_status="ready",
        )

    monkeypatch.setattr(attachment_itemwise, "extract_attachment_requirements", fake_extract)
    monkeypatch.setattr(attachment_itemwise, "analyze_requirement_item", fake_analyze)
    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        attachment_context="附件",
        machine_entries=[
            {"display_label": "P1", "node_key": "web"},
            {"display_label": "P2", "node_key": "db"},
        ],
    )
    assert [row["status"] for row in result.item_results] == [
        "needs_information",
        "ready",
    ]
    assert result.item_results[0]["operation"] is None
    assert result.item_results[0]["missing_information"] == ["要檢查哪一台機器"]
    assert result.proposal is not None
    assert [operation["title"] for operation in result.proposal] == ["有節點"]
