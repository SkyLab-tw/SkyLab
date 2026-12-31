"""Split from tests/test_rubric_template_commands.py: attachment item-wise rubric analysis.

Shared fixtures live in tests.ai.teacher_judge.helpers.
"""

from __future__ import annotations

import asyncio
import json
from time import perf_counter

import pytest
from fastapi import HTTPException

from app.ai.teacher_judge import attachment_itemwise, chat_transport
from app.ai.teacher_judge import service as teacher_judge_service
from app.ai.teacher_judge.check_plan_contract import analysis_write_issues
from app.ai.teacher_judge.schemas import TeacherJudgeRubricAnalysis
from app.ai.teacher_judge.template_command_service import (
    GENERAL_COMMAND,
)
from app.infrastructure.ai.vllm_client import VLLMTruncatedError
from tests.ai.teacher_judge.helpers import (
    patch_teacher_judge_vllm_settings,
    reply_message,
    tool_call_message,
)

MULTI_ROW_ATTACHMENT_CONTEXT = (
    "--- 附件：rubric.md ---\n"
    "| 審查重點 | AI 可以參考的線索 |\n"
    "| 確認 Python 版本 | python --version |\n"
    "| 檢查 Port 8080 | Listening ports |\n"
    "| 程式架構品質 | 主觀評分 |\n"
    "--- 附件結束 ---"
)


_ITEMWISE_TITLES = ("確認 Python 版本", "檢查 Port 8080", "程式架構品質")


def _itemwise_ready_tool_call(
    title: str, judgement_mode: str = "ai"
) -> dict[str, object]:
    """Round-1 tool call for one itemwise requirement: create a Ready proposal."""
    parameters: dict[str, object] = {

        "argv": ["python3", "--version"],
        "timeout_seconds": 30,
    }
    step = {
        "id": "version",
        "title": "取得版本",
        "collector": {"type": "command", **parameters},
    }
    if judgement_mode != "teacher":
        step["assertion"] = {"type": "text_contains", "expected": "Python 3"}
    return tool_call_message(
        "create_checklist_item",
        {
            "title": title,
            "checked": False,
            "detectable": "auto",
            "judgement_mode": judgement_mode,
            "detection_method": "執行唯讀指令並收集輸出。",
            "check_steps": [step],
        },
    )


def _assert_create_checklist_item_offered(payload: dict) -> None:
    """替身只應在請求實際提供 create_checklist_item 時才回工具呼叫。

    若 rubric_available 沒有往下傳，請求就不會有 tools，替身不檢查
    就會在沒有工具的模式下照樣形成提案，掩蓋工具提供路徑的回歸。
    """
    tool_names = {
        tool["function"]["name"]
        for tool in payload.get("tools") or []
        if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
    }
    assert "create_checklist_item" in tool_names


def _itemwise_extraction_payload() -> str:
    return json.dumps(
        {
            "items": [
                {
                    "source_index": 1,
                    "title": "確認 Python 版本",
                    "evidence_hint": "python --version",
                },
                {"source_index": 2, "title": "檢查 Port 8080"},
                {
                    "source_index": 3,
                    "title": "程式架構品質",
                    "description": "主觀評分",
                },
            ]
        },
        ensure_ascii=False,
    )


@pytest.mark.asyncio
async def test_attachment_itemwise_analysis_checks_each_row_in_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []
    empty_flags = []

    async def fake_call_vllm(payload, timeout=60.0, *, allow_empty_content=False):
        calls.append(payload)
        empty_flags.append(allow_empty_content)
        system_prompt = payload["messages"][0]["content"]
        if "評分表拆解器" in system_prompt:
            return (_itemwise_extraction_payload(), {"total_tokens": 1})
        if payload["messages"][-1]["role"] == "user":
            user_content = payload["messages"][-1]["content"]
            if "確認 Python 版本" in user_content:
                return (
                    _itemwise_ready_tool_call("確認 Python 版本"),
                    {"total_tokens": 1},
                )
            if "檢查 Port 8080" in user_content:
                return (
                    json.dumps(
                        {
                            "reply": "「檢查 Port 8080」還缺少要檢查的服務或連接埠範圍。",
                            "proposal_status": "needs_information",
                            "conversation_focus": {
                                "turn_kind": "requirement",
                                "requirements": [
                                    {
                                        "focus_key": "port-8080",
                                        "status": "needs_information",
                                        "known_information": [],
                                        "missing_information": [
                                            "要檢查的服務或連接埠範圍"
                                        ],
                                    }
                                ],
                            },
                        },
                        ensure_ascii=False,
                    ),
                    {"total_tokens": 1},
                )
            if "程式架構品質" in user_content:
                return (
                    _itemwise_ready_tool_call("程式架構品質", judgement_mode="teacher"),
                    {"total_tokens": 1},
                )
        if payload["messages"][-1]["role"] == "tool":
            return (
                reply_message("已把該需求整理成提案。", "ready"),
                {"total_tokens": 1},
            )
        raise AssertionError("unexpected model call")

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await attachment_itemwise.analyze_attachments_itemwise(
        teacher_message="幫我增加這些項目",
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        attachment_context=MULTI_ROW_ATTACHMENT_CONTEXT,
        rubric_available=True,
    )

    # 拆解與逐列分析都不接受空回覆：call_vllm 預設 False，且逐列呼叫
    # 直接走 call_vllm_message 時也必須是預設值。
    assert empty_flags
    assert all(flag is False for flag in empty_flags)

    item_calls = [
        payload
        for payload in calls
        if "評分表拆解器" not in payload["messages"][0]["content"]
    ]
    assert len(item_calls) == 5
    seen_titles = []
    for payload in item_calls:
        joined = "\n".join(
            str(message["content"] or "") for message in payload["messages"]
        )
        present = [title for title in _ITEMWISE_TITLES if title in joined]
        assert len(present) == 1
        seen_titles.append(present[0])
        assert "審查重點" not in joined
        for other in _ITEMWISE_TITLES:
            if other not in present:
                assert other not in joined
    assert set(seen_titles) == set(_ITEMWISE_TITLES)

    assert [row["source_index"] for row in result.item_results] == [1, 2, 3]
    assert [row["status"] for row in result.item_results] == [
        "ready",
        "needs_information",
        "teacher_review",
    ]
    assert result.proposal is not None
    proposal_ids = [operation["id"] for operation in result.proposal]
    assert len(proposal_ids) == 2
    assert len(set(proposal_ids)) == 2
    assert all(item_id.startswith("item-") for item_id in proposal_ids)
    assert result.proposal[0]["title"] == "確認 Python 版本"
    assert result.proposal[1]["judgement_mode"] == "teacher"
    assert result.item_results[0]["operation"]["id"] == proposal_ids[0]
    assert result.item_results[1]["missing_information"] == ["要檢查的服務或連接埠範圍"]
    assert "第 2 列" in result.reply
    assert "還缺少資訊" in result.reply


@pytest.mark.asyncio
async def test_attachment_itemwise_single_item_failure_keeps_other_proposals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    async def fake_call_vllm(payload, timeout=60.0, *, allow_empty_content=False):
        calls.append(payload)
        system_prompt = payload["messages"][0]["content"]
        if "評分表拆解器" in system_prompt:
            return (
                json.dumps(
                    {
                        "items": [
                            {"title": "第一項"},
                            {"title": "第二項"},
                            {"title": "第三項"},
                        ]
                    },
                    ensure_ascii=False,
                ),
                {"total_tokens": 1},
            )
        if payload["messages"][-1]["role"] == "user":
            user_content = payload["messages"][-1]["content"]
            if "第二項" in user_content:
                raise HTTPException(status_code=504, detail="AI 服務逾時")
            title = "第一項" if "第一項" in user_content else "第三項"
            _assert_create_checklist_item_offered(payload)
            return (_itemwise_ready_tool_call(title), {"total_tokens": 1})
        return (reply_message("已整理成提案。", "ready"), {"total_tokens": 1})

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        attachment_context=MULTI_ROW_ATTACHMENT_CONTEXT,
        rubric_available=True,
    )

    assert result.proposal is not None
    failure_ids = [operation["id"] for operation in result.proposal]
    assert len(failure_ids) == 2
    assert len(set(failure_ids)) == 2
    assert [row["status"] for row in result.item_results] == [
        "ready",
        "analysis_error",
        "ready",
    ]
    assert "AI 回覆失敗" in result.item_results[1]["detail"]
    assert "第 2 列" in result.reply


@pytest.mark.asyncio
async def test_attachment_itemwise_extraction_error_does_not_create_proposals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    async def fake_call_vllm(payload, timeout=60.0, *, allow_empty_content=False):
        calls.append(payload)
        return ("這不是 JSON", {"total_tokens": 1})

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        attachment_context=MULTI_ROW_ATTACHMENT_CONTEXT,
    )

    assert len(calls) == 1
    assert result.proposal is None
    assert result.item_results == []
    assert "無法逐項核查附件" in result.reply


@pytest.mark.asyncio
async def test_attachment_itemwise_without_rubric_rows_does_not_create_proposals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_call_vllm(payload, timeout=60.0, *, allow_empty_content=False):
        assert "評分表拆解器" in payload["messages"][0]["content"]
        return (json.dumps({"items": []}, ensure_ascii=False), {"total_tokens": 1})

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        attachment_context="--- 附件：notes.md ---\n這只是課程說明文字。\n--- 附件結束 ---",
    )

    assert result.proposal is None
    assert result.item_results == []
    assert "沒有辨識出可核查的評分列" in result.reply


@pytest.mark.asyncio
async def test_attachment_itemwise_keeps_duplicate_titles_as_separate_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_call_vllm(payload, timeout=60.0, *, allow_empty_content=False):
        system_prompt = payload["messages"][0]["content"]
        if "評分表拆解器" in system_prompt:
            return (
                json.dumps(
                    {"items": [{"title": "檢查 Port"}, {"title": "檢查 Port"}]},
                    ensure_ascii=False,
                ),
                {"total_tokens": 1},
            )
        if payload["messages"][-1]["role"] == "user":
            _assert_create_checklist_item_offered(payload)
            return (
                _itemwise_ready_tool_call("檢查 Port"),
                {"total_tokens": 1},
            )
        return (reply_message("已整理成提案。", "ready"), {"total_tokens": 1})

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        attachment_context=MULTI_ROW_ATTACHMENT_CONTEXT,
        rubric_available=True,
    )

    assert [row["source_index"] for row in result.item_results] == [1, 2]
    assert [row["title"] for row in result.item_results] == ["檢查 Port", "檢查 Port"]
    assert result.proposal is not None
    duplicate_ids = [operation["id"] for operation in result.proposal]
    assert len(duplicate_ids) == 2
    assert len(set(duplicate_ids)) == 2
    assert analysis_write_issues(TeacherJudgeRubricAnalysis(items=result.proposal), {"items": []}) == []


@pytest.mark.asyncio
async def test_attachment_itemwise_results_carry_source_item_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3: item_results keep the server-owned id for history dedup tracking."""

    async def fake_call_vllm(payload, timeout=60.0, *, allow_empty_content=False):
        system_prompt = payload["messages"][0]["content"]
        if "評分表拆解器" in system_prompt:
            return (_itemwise_extraction_payload(), {"total_tokens": 1})
        if payload["messages"][-1]["role"] == "user":
            user_content = payload["messages"][-1]["content"]
            for title in _ITEMWISE_TITLES:
                if title in user_content:
                    return (
                        _itemwise_ready_tool_call(title),
                        {"total_tokens": 1},
                    )
        return (reply_message("已整理成提案。", "ready"), {"total_tokens": 1})

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        attachment_context=MULTI_ROW_ATTACHMENT_CONTEXT,
        rubric_available=True,
    )

    assert result.item_results
    for row in result.item_results:
        assert str(row.get("source_item_id") or "").startswith("src-")
    assert len({row["source_item_id"] for row in result.item_results}) == len(
        result.item_results
    )


def _usage_metrics(completion_tokens: int = 10) -> dict:
    return {
        "prompt_tokens": 5,
        "completion_tokens": completion_tokens,
        "total_tokens": 5 + completion_tokens,
        "elapsed_seconds": 0.1,
        "tokens_per_second": 1.0,
        "usage_reported": True,
        "response_model": "m",
    }


def _source(index: int, title: str) -> dict:
    return {
        "source_index": index,
        "source_label": f"第 {index} 列",
        "source_item_id": f"src-{index}",
        "title": title,
        "description": "",
    }


@pytest.mark.asyncio
async def test_itemwise_deadline_keeps_completed_and_marks_unfinished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_teacher_judge_vllm_settings(monkeypatch)
    sources = [_source(1, "快的項目"), _source(2, "慢的項目")]

    async def fake_extract(*_args, **_kwargs):
        return sources, None, _usage_metrics()

    async def fake_analyze(**kwargs):
        if kwargs["source"]["title"] == "慢的項目":
            await asyncio.sleep(5)
        return teacher_judge_service.TeacherJudgeChatResult(
            reply="需要資訊",
            proposal=None,
            metrics=_usage_metrics(),
            proposal_status="needs_information",
        )

    monkeypatch.setattr(attachment_itemwise, "extract_attachment_requirements", fake_extract)
    monkeypatch.setattr(attachment_itemwise, "analyze_requirement_item", fake_analyze)
    started = perf_counter()
    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        attachment_context="附件",
        time_budget_seconds=0.2,
    )
    assert perf_counter() - started < 2
    assert [row["status"] for row in result.item_results] == [
        "needs_information",
        "analysis_error",
    ]
    assert "時間不足" in result.item_results[1]["detail"]
    assert "時間不足" in result.reply


@pytest.mark.asyncio
async def test_itemwise_per_item_budget_has_floor_for_many_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_teacher_judge_vllm_settings(monkeypatch)
    sources = [_source(index, f"項目{index}") for index in range(1, 51)]
    budgets: list[int] = []

    async def fake_extract(*_args, **_kwargs):
        return sources, None, _usage_metrics(completion_tokens=5000)

    async def fake_analyze(**kwargs):
        budgets.append(kwargs["completion_token_budget"])
        return teacher_judge_service.TeacherJudgeChatResult(
            reply="需要資訊",
            proposal=None,
            metrics=_usage_metrics(),
            proposal_status="needs_information",
        )

    monkeypatch.setattr(attachment_itemwise, "extract_attachment_requirements", fake_extract)
    monkeypatch.setattr(attachment_itemwise, "analyze_requirement_item", fake_analyze)
    await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        attachment_context="附件",
    )
    assert len(budgets) == 50
    assert min(budgets) >= 4096
    assert max(budgets) <= 16384


@pytest.mark.asyncio
async def test_itemwise_failed_item_without_metrics_flags_usage_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_teacher_judge_vllm_settings(monkeypatch)
    sources = [_source(1, "成功項目"), _source(2, "失敗項目")]

    async def fake_extract(*_args, **_kwargs):
        return sources, None, _usage_metrics()

    async def fake_analyze(**kwargs):
        if kwargs["source"]["title"] == "失敗項目":
            raise RuntimeError("boom")
        return teacher_judge_service.TeacherJudgeChatResult(
            reply="需要資訊",
            proposal=None,
            metrics=_usage_metrics(),
            proposal_status="needs_information",
        )

    monkeypatch.setattr(attachment_itemwise, "extract_attachment_requirements", fake_extract)
    monkeypatch.setattr(attachment_itemwise, "analyze_requirement_item", fake_analyze)
    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        attachment_context="附件",
    )
    assert result.item_results[1]["status"] == "analysis_error"
    assert result.metrics["usage_reported"] is False


@pytest.mark.asyncio
async def test_itemwise_failed_item_recovers_metrics_attached_to_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_teacher_judge_vllm_settings(monkeypatch)
    sources = [_source(1, "成功項目"), _source(2, "失敗項目")]

    class _WithMetrics(RuntimeError):
        def __init__(self) -> None:
            super().__init__("boom")
            self.metrics = _usage_metrics(completion_tokens=7)

    async def fake_extract(*_args, **_kwargs):
        return sources, None, _usage_metrics(completion_tokens=1)

    async def fake_analyze(**kwargs):
        if kwargs["source"]["title"] == "失敗項目":
            raise _WithMetrics()
        return teacher_judge_service.TeacherJudgeChatResult(
            reply="需要資訊",
            proposal=None,
            metrics=_usage_metrics(completion_tokens=3),
            proposal_status="needs_information",
        )

    monkeypatch.setattr(attachment_itemwise, "extract_attachment_requirements", fake_extract)
    monkeypatch.setattr(attachment_itemwise, "analyze_requirement_item", fake_analyze)
    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        attachment_context="附件",
    )
    assert result.metrics["completion_tokens"] == 1 + 3 + 7
    assert result.metrics["usage_reported"] is True


@pytest.mark.asyncio
async def test_itemwise_row_timeout_through_real_chat_marks_usage_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Only the transport is replaced; the row goes through the real
    # chat_with_rubric/tool loop, so the timeout's missing usage must
    # surface in the aggregate instead of being reported as complete.
    async def fake_call_vllm(payload, timeout=60.0, *, allow_empty_content=False):
        system_prompt = payload["messages"][0]["content"]
        if "評分表拆解器" in system_prompt:
            return (
                json.dumps(
                    {"items": [{"title": "第一項"}, {"title": "第二項"}]},
                    ensure_ascii=False,
                ),
                _usage_metrics(completion_tokens=1),
            )
        if payload["messages"][-1]["role"] == "user":
            user_content = payload["messages"][-1]["content"]
            if "第二項" in user_content:
                raise HTTPException(status_code=504, detail="AI 服務逾時")
            return (_itemwise_ready_tool_call("第一項"), _usage_metrics())
        return (reply_message("已整理成提案。", "ready"), _usage_metrics())

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        attachment_context=MULTI_ROW_ATTACHMENT_CONTEXT,
        rubric_available=True,
    )

    assert [row["status"] for row in result.item_results] == [
        "ready",
        "analysis_error",
    ]
    assert result.metrics["usage_reported"] is False


@pytest.mark.asyncio
async def test_itemwise_rows_editing_same_existing_item_ask_for_combined_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_item = {
        "id": "existing-1",
        "title": "既有項目",
        "detectable": "auto",
        "judgement_mode": "ai",
        "detection_method": "執行唯讀指令並收集輸出。",
        "check_steps": [
            {
                "id": "version",
                "title": "取得版本",
                "collector": {
                    "type": "command",
                    "argv": ["python3", "--version"],
                    "timeout_seconds": 30,
                },
                "assertion": {"type": "text_contains", "expected": "Python 3"},
            }
        ],
    }

    def _row_title(payload) -> str:
        for message in payload["messages"]:
            if message.get("role") == "user":
                content = str(message.get("content") or "")
                if "第一項" in content:
                    return "第一項"
                if "第二項" in content:
                    return "第二項"
        raise AssertionError("missing row title")

    async def fake_call_vllm(payload, timeout=60.0, *, allow_empty_content=False):
        system_prompt = payload["messages"][0]["content"]
        if "評分表拆解器" in system_prompt:
            return (
                json.dumps(
                    {"items": [{"title": "第一項"}, {"title": "第二項"}]},
                    ensure_ascii=False,
                ),
                _usage_metrics(),
            )
        tool_messages = [
            message for message in payload["messages"] if message.get("role") == "tool"
        ]
        if not tool_messages:
            return (
                tool_call_message("get_checklist_item", {"id": "existing-1"}),
                _usage_metrics(),
            )
        if len(tool_messages) == 1:
            return (
                tool_call_message(
                    "edit_checklist_item",
                    {"id": "existing-1", "title": _row_title(payload)},
                ),
                _usage_metrics(),
            )
        return (reply_message("已整理成提案。", "ready"), _usage_metrics())

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await attachment_itemwise.analyze_attachments_itemwise(
        rubric_context=json.dumps({"items": [existing_item]}, ensure_ascii=False),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        attachment_context=MULTI_ROW_ATTACHMENT_CONTEXT,
        rubric_available=True,
    )

    assert [row["status"] for row in result.item_results] == [
        "analysis_error",
        "analysis_error",
    ]
    assert all(row["detail_actionable"] for row in result.item_results)
    assert result.proposal is None
    assert "請將這些要求合成一則訊息後再送出" in result.reply
    assert "這項分析沒有成功" not in result.reply


@pytest.mark.asyncio
async def test_attachment_extraction_truncation_returns_error_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 第一階段拆解被截斷時要回帶 error 的結果（附上截斷輪的用量），
    # 不可讓 VLLMTruncatedError 漏出去變成 500。
    async def truncated_call_vllm(payload, timeout=60.0, *, allow_empty_content=False):
        exc = VLLMTruncatedError("Model output was truncated before completion")
        exc.metrics = {  # type: ignore[attr-defined]
            "prompt_tokens": 200,
            "completion_tokens": 8192,
            "total_tokens": 8392,
            "elapsed_seconds": 2.0,
            "tokens_per_second": 4096.0,
            "usage_reported": True,
            "response_model": "test-model",
        }
        raise exc

    monkeypatch.setattr(chat_transport, "call_vllm", truncated_call_vllm)
    patch_teacher_judge_vllm_settings(monkeypatch)

    result = await attachment_itemwise.analyze_attachments_itemwise(
        teacher_message="核查附件中的全部檢查項目",
        rubric_context=json.dumps({"items": []}),
        template_key="linux",
        template_commands=[GENERAL_COMMAND],
        attachment_context=MULTI_ROW_ATTACHMENT_CONTEXT,
        rubric_available=True,
    )

    assert result.proposal is None
    assert result.item_results == []
    assert result.error is not None
    assert "拆分附件" in result.error
    assert "拆分附件" in result.reply
    assert result.metrics["prompt_tokens"] == 200
    assert result.metrics["completion_tokens"] == 8192
