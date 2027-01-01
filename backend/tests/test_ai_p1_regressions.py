"""Isolated regressions for the backend AI P1 review findings."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from types import SimpleNamespace

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.ai.pve_log import collector
from app.ai.system_config import system_ai_env
from app.ai.teacher_judge import (
    chat_transport,
    proposal_dispatch,
    proposal_tools,
    reply_payload,
    service,
)
from app.ai.teacher_judge import script_executor_service as executor
from app.ai.teacher_judge.proposal_dispatch import ToolTurnState
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricChatMessage,
)
from app.models.teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptStatus,
)
from app.models.teacher_judge_script_run import (
    TeacherJudgeScriptRun,
    TeacherJudgeScriptRunStatus,
)
from app.models.teacher_judge_template_command import TeacherJudgeTemplateCommand


def test_create_tool_rejection_explains_invalid_step_to_model_only() -> None:
    read_ids: set[str] = set()
    staged_ops: list[dict[str, object]] = []
    rejected_ops: list[tuple[object, dict[str, object], str]] = []
    tool_calls: list[dict[str, object]] = []

    result = proposal_dispatch.execute_checklist_tool(
        proposal_tools.CREATE_CHECKLIST_ITEM_TOOL_NAME,
        {
            "title": "檢查 answer.txt 內容",
            "detectable": "auto",
            "judgement_mode": "ai",
            "detection_method": "讀取檔案並確認內容格式。",
            "missing_information": [],
            "check_steps": [
                {
                    "id": "answer.contents",
                    "title": "讀取 answer.txt",
                    "collector": {
                        "type": "file_text",
                        "path": "answer.txt",
                        "read_mode": "full",
                        "cwd": "/home/student",
                    },
                    "assertion": {
                        "type": "text_contains",
                        "expected": "OK",
                    },
                }
            ],
        },
        ToolTurnState(
            snapshot_items=[],
            analysis_revision=1,
            template_key="linux",
            template_commands=None,
            ready_only=True,
            read_ids=read_ids,
            staged_ops=staged_ops,
            rejected_ops=rejected_ops,
            tool_calls=tool_calls,
        ),
    )

    assert "error" in result
    assert "「檢查 answer.txt 內容」" in result["error"]
    assert "check_steps[0]" in result["error"]
    assert "collector.cwd" in result["error"]
    assert "完整 check_steps 陣列" in result["repair_hint"]
    assert staged_ops == []
    assert any(
        entry.get("status") == "error" for entry in tool_calls
    )


def test_create_tool_blocks_duplicate_title_of_existing_item() -> None:
    read_ids: set[str] = set()
    staged_ops: list[dict[str, object]] = []
    rejected_ops: list[tuple[object, dict[str, object], str]] = []
    tool_calls: list[dict[str, object]] = []
    snapshot_items = [
        {
            "id": "item-1",
            "title": "檢查 SSH 服務狀態",
            "detectable": "manual",
            "judgement_mode": "ai",
        }
    ]

    result = proposal_dispatch.execute_checklist_tool(
        proposal_tools.CREATE_CHECKLIST_ITEM_TOOL_NAME,
        {"title": "檢查 ssh 服務狀態"},
        ToolTurnState(
            snapshot_items=snapshot_items,
            analysis_revision=1,
            template_key="linux",
            template_commands=None,
            ready_only=True,
            read_ids=read_ids,
            staged_ops=staged_ops,
            rejected_ops=rejected_ops,
            tool_calls=tool_calls,
        ),
    )

    assert "error" in result
    assert "id=item-1" in result["error"]
    assert "edit_checklist_item" in result["error"]
    assert staged_ops == []
    assert rejected_ops == []
    duplicates = [entry for entry in tool_calls if entry.get("status") == "duplicate"]
    assert len(duplicates) == 1
    assert duplicates[0]["tool"] == proposal_tools.CREATE_CHECKLIST_ITEM_TOOL_NAME
    assert duplicates[0]["item_id"] == "item-1"


def test_create_tool_blocks_second_same_title_in_same_turn() -> None:
    read_ids: set[str] = set()
    staged_ops: list[dict[str, object]] = []
    rejected_ops: list[tuple[object, dict[str, object], str]] = []
    tool_calls: list[dict[str, object]] = []

    first = proposal_dispatch.execute_checklist_tool(
        proposal_tools.CREATE_CHECKLIST_ITEM_TOOL_NAME,
        {"title": "檢查磁碟空間", "detectable": "manual"},
        ToolTurnState(
            snapshot_items=[],
            analysis_revision=1,
            template_key="linux",
            template_commands=None,
            ready_only=False,
            read_ids=read_ids,
            staged_ops=staged_ops,
            rejected_ops=rejected_ops,
            tool_calls=tool_calls,
        ),
    )
    second = proposal_dispatch.execute_checklist_tool(
        proposal_tools.CREATE_CHECKLIST_ITEM_TOOL_NAME,
        {"title": "檢查磁碟空間 "},
        ToolTurnState(
            snapshot_items=[],
            analysis_revision=1,
            template_key="linux",
            template_commands=None,
            ready_only=False,
            read_ids=read_ids,
            staged_ops=staged_ops,
            rejected_ops=rejected_ops,
            tool_calls=tool_calls,
        ),
    )

    assert first.get("staged") == "add"
    assert "error" in second
    assert "同標題" in second["error"]
    staged_id = str(staged_ops[0]["item"].id)
    assert second["error"].find(f"id={staged_id}") >= 0
    duplicates = [entry for entry in tool_calls if entry.get("status") == "duplicate"]
    assert len(duplicates) == 1
    assert duplicates[0]["item_id"] == staged_id
    assert len(staged_ops) == 1


@pytest.mark.parametrize("content", ["null", "[]", '"text"'])
async def test_non_object_chat_output_fails_cleanly(monkeypatch, content):
    monkeypatch.setattr(system_ai_env, "vllm_model_name", "test-model")

    async def fake_call(*args, **kwargs):
        return content, {}

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call)
    reply, proposal, _ = await service.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="說明")], "{}"
    )
    assert reply == content
    assert proposal is None


@pytest.mark.asyncio
async def test_teacher_judge_session_proposal_keeps_only_ready_changes(monkeypatch):
    monkeypatch.setattr(system_ai_env, "vllm_model_name", "test-model")
    captured = {}
    calls, fake_call = _scripted_vllm(
        [
            # The model submits three candidates in turn: only the Ready
            # one may become a proposal; the partial (missing Port) and
            # manual candidates must be rejected server-side.
            _tool_call_message(
                "create_checklist_item",
                {
                    "title": "main.py 輸出 20",
                    "detectable": "auto",
                    "judgement_mode": "ai",
                    "detection_method": "比較 exit code 與 stdout。",
                    "missing_information": [],
                    "check_steps": [
                        {
                            "id": "main.output",
                            "title": "執行 main.py 並確認輸出",
                            "collector": {
                                "type": "command",
                                "argv": [
                                    "python3",
                                    "/home/student/project/main.py",
                                ],
                                "timeout_seconds": 30,
                            },
                            "assertion": {
                                "type": "text_equals",
                                "expected": "20",
                            },
                        }
                    ],
                },
            ),
            _tool_call_message(
                "create_checklist_item",
                {
                    "title": "Web 服務回傳 200",
                    "detectable": "partial",
                    "judgement_mode": "ai",
                    "missing_information": ["Port 號"],
                },
            ),
            _tool_call_message(
                "create_checklist_item",
                {
                    "title": "報告說明要清楚",
                    "detectable": "manual",
                    "judgement_mode": "ai",
                    "missing_information": [],
                },
            ),
            _reply_message(
                "1. main.py 輸出 20：Ready，已放入提案。\n"
                "2. Web 服務：缺少 Port。\n"
                "3. 報告清楚：不支援自動檢測，需人工評閱。",
                "ready",
            ),
        ],
    )

    async def capture_call(payload, timeout=60.0):
        captured.update(payload)
        return await fake_call(payload, timeout=timeout)

    monkeypatch.setattr(chat_transport, "call_vllm_message", capture_call)
    proposal_command = TeacherJudgeTemplateCommand(
        template_key="python",
        command_key="python.run_entrypoint",
        command_label="執行 Python 程式入口",
        category="execution",
        command_template="python3 main.py",
        description="執行老師指定目錄中的 Python 程式並收集輸出。",
        risk_level="executes_code",
        requires_confirmation=True,
    )

    result = await service.chat_with_rubric(
        [
            TeacherJudgeRubricChatMessage(
                role="user",
                content=(
                    "執行 main.py 輸出 20；Web 服務回傳 200；報告說明要清楚。"
                ),
            )
        ],
        json.dumps(
            {
                "items": [
                    {
                        "id": "item-existing",
                        "title": "既有檢查",
                        "detectable": "auto",
                        "detection_method": "比較 exit code 與 stdout。",
                        "check_steps": [
                            {
                                "template_key": "python",
                                "command_key": "python.run_entrypoint",
                                "parameters": {
                                    "cwd": "/home/student/existing",
                                    "argv": ["python3", "main.py"],
                                    "timeout_seconds": 30,
                                    "success_criteria": "exit code 為 0",
                                },
                            }
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        template_key="python",
        template_commands=[proposal_command],
        rubric_available=True,
    )

    assert "Web 服務回傳 200" in result.reply
    proposal = result.proposal
    assert proposal is not None
    assert len(proposal) == 1
    assert proposal[0]["title"] == "main.py 輸出 20"
    assert proposal[0]["id"].startswith("item-")
    assert proposal[0]["operation"] == "add"
    rejected = [
        entry
        for entry in result.tool_calls or []
        if entry.get("status") == "rejected"
    ]
    assert {entry["title"] for entry in rejected} == {
        "Web 服務回傳 200",
        "報告說明要清楚",
    }
    assert all(entry.get("reason") for entry in rejected)
    assert any(
        entry["title"] == "Web 服務回傳 200" and "Port" in entry["reason"]
        for entry in rejected
    )
    prompt_content = captured["messages"][0]["content"]
    assert (
        "每一輪最多呼叫 3 個 create_checklist_item 或 edit_checklist_item"
        in prompt_content
    )
    assert "list_checklist 與 get_checklist_item 不受此限" in prompt_content
    assert "可在同一輪一次讀取多個項目" in prompt_content
    assert "每一輪最多呼叫 3 個工具" not in prompt_content


@pytest.mark.asyncio
async def test_teacher_judge_rejects_fenced_json_tool_call_without_executing_it(
    monkeypatch,
):
    """普通 content 內的工具格式不得升格成可執行提案。"""
    monkeypatch.setattr(system_ai_env, "vllm_model_name", "test-model")
    fenced_call = (
        "```json\n"
        + json.dumps(
            {
                "name": "create_checklist_item",
                "arguments": {
                    "title": "main.py 輸出 20",
                    "detectable": "auto",
                    "judgement_mode": "ai",
                    "detection_method": "比較 exit code 與 stdout。",
                    "missing_information": [],
                    "check_steps": [
                        {
                            "template_key": "python",
                            "command_key": "python.run_entrypoint",
                            "parameters": {
                                "cwd": "/home/student/project",
                                "argv": ["python3", "main.py"],
                                "timeout_seconds": 30,
                                "success_criteria": (
                                    "exit code 為 0 且 stdout 等於 20"
                                ),
                            },
                        }
                    ],
                },
            },
            ensure_ascii=False,
        )
        + "\n```"
    )
    calls, fake_call = _scripted_vllm(
        [{"role": "assistant", "content": fenced_call}],
    )

    async def capture_call(payload, timeout=60.0):
        calls.append(payload)
        return await fake_call(payload, timeout=timeout)

    monkeypatch.setattr(chat_transport, "call_vllm_message", capture_call)
    proposal_command = TeacherJudgeTemplateCommand(
        template_key="python",
        command_key="python.run_entrypoint",
        command_label="執行 Python 程式入口",
        category="execution",
        command_template="python3 main.py",
        description="執行老師指定目錄中的 Python 程式並收集輸出。",
        risk_level="executes_code",
        requires_confirmation=True,
    )

    reply, proposal, _metrics = await service.chat_with_rubric(
        [
            TeacherJudgeRubricChatMessage(
                role="user",
                content="執行 main.py 輸出 20。",
            )
        ],
        json.dumps({"items": []}),
        template_key="python",
        template_commands=[proposal_command],
        rubric_available=True,
    )

    assert proposal is None
    assert "```" not in reply
    assert "create_checklist_item" not in reply
    assert "main.py 輸出 20" not in reply
    assert calls


def test_teacher_judge_structured_readers_unwrap_fenced_payload() -> None:
    """Focus and ready-claim detection must survive a fenced reply payload."""
    focus = _requirement_focus("ready", key="Python 版本檢查", title="目標版本為 3.12")
    fenced = (
        "```json\n"
        + json.dumps(
            {
                "reply": "我已將需求整理成提案。",
                "proposal_status": "ready",
                "conversation_focus": focus,
            },
            ensure_ascii=False,
        )
        + "\n```"
    )

    parsed_focus = reply_payload.conversation_focus_from_content(fenced, proposal=None)
    assert parsed_focus is not None
    assert parsed_focus["turn_kind"] == "requirement"
    assert parsed_focus["requirements"][0]["focus_key"] == "Python 版本檢查"
    assert reply_payload.structured_requirement_needs_candidate(fenced) is True

    # Bare JSON embedded in prose is unwrapped instead of leaked.
    bare = (
        "已記下。"
        + json.dumps(
            {"reply": "補充完成。", "proposal_status": "none"},
            ensure_ascii=False,
        )
        + "以上。"
    )
    leftover, parsed = reply_payload.reply_payload_object(bare)
    assert parsed is not None
    assert parsed["reply"] == "補充完成。"
    assert '"reply"' not in leftover

    # An unparseable fence with internal payload keys is dropped, not shown.
    broken = '```json\n{"reply": "提案已建立。", "proposal_status": "ready",}\n```'
    reply, status = reply_payload.parse_chat_reply_payload(broken)
    assert reply == ""
    assert status is None


def test_conversation_focus_caps_shrink_long_payload() -> None:
    """Server-side caps bound the focus metadata regardless of model output size."""
    focus = {
        "turn_kind": "requirement",
        "requirements": [
            {
                "focus_key": f"需求 {index} " + "細節" * 60,
                "status": "needs_information",
                "known_information": [f"已知 {index} " + "長" * 100] * 5,
                "missing_information": [f"缺口 {index} " + "缺" * 100] * 5,
                "target_item_id": None,
            }
            for index in range(6)
        ],
    }
    parsed = reply_payload.conversation_focus_from_content(
        json.dumps(
            {
                "reply": "還缺少檔案位置。",
                "proposal_status": "needs_information",
                "conversation_focus": focus,
            },
            ensure_ascii=False,
        ),
        proposal=None,
    )

    assert parsed is not None
    assert len(parsed["requirements"]) == 4
    for requirement in parsed["requirements"]:
        assert len(requirement["focus_key"]) <= 40
        assert len(requirement["known_information"]) == 3
        assert max(len(value) for value in requirement["known_information"]) <= 80
        assert len(requirement["missing_information"]) == 3
        assert max(len(value) for value in requirement["missing_information"]) <= 80


def _scripted_vllm(steps: list[object]):
    """Build a fake `call_vllm_message`; steps may carry (response, metrics)."""
    calls: list[dict[str, object]] = []

    async def fake_call(payload, timeout=60.0):
        calls.append(payload)
        step = steps.pop(0)
        if isinstance(step, tuple):
            return step
        return step, {}

    return calls, fake_call


def _tool_call_message(name: str, arguments: dict[str, object]) -> dict[str, object]:
    """Assistant message that invokes one checklist proposal tool."""
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": json.dumps(arguments, ensure_ascii=False),
                },
            }
        ],
    }


def _reply_message(
    reply: str, status: str, focus: dict[str, object] | None = None
) -> str:
    """Final assistant JSON reply without any tool calls."""
    payload: dict[str, object] = {"reply": reply, "proposal_status": status}
    if focus is not None:
        payload["conversation_focus"] = focus
    return json.dumps(payload, ensure_ascii=False)


def _requirement_focus(status: str, *, key: str, title: str) -> dict[str, object]:
    return {
        "turn_kind": "requirement",
        "requirements": [
            {
                "focus_key": key,
                "status": status,
                "known_information": [title],
                "missing_information": [],
                "target_item_id": None,
            }
        ],
    }


@pytest.mark.asyncio
async def test_teacher_judge_does_not_keep_false_ready_reply_after_failed_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(system_ai_env, "vllm_model_name", "test-model")
    calls, fake_call = _scripted_vllm(
        [
            # Round 1: the model claims Ready but submits a partial candidate;
            # the tool rejects it because it cannot produce an executable step.
            _tool_call_message(
                "create_checklist_item",
                {
                    "title": "檔案格式檢查",
                    "detectable": "partial",
                    "detection_method": "讀取檔案並逐行驗證。",
                    "missing_information": ["要檢查的檔案位置"],
                    "check_steps": [],
                },
            ),
            # Round 2: the model still claims Ready without a proposal.
            _reply_message("狀態：Ready，已放入提案。", "ready"),
        ],
    )

    monkeypatch.setattr(chat_transport, "call_vllm_message", fake_call)

    reply, proposal, _metrics = await service.chat_with_rubric(
        [TeacherJudgeRubricChatMessage(role="user", content="檢查檔案格式")],
        json.dumps({"items": []}),
        template_commands=[],
    )

    assert len(calls) == 2
    assert proposal is None
    assert "檔案格式檢查" in reply
    assert "檢查位置" in reply
    assert "已放入提案" not in reply


@pytest.mark.asyncio
async def test_teacher_judge_summary_uses_dedicated_low_budget_prompt(monkeypatch):
    monkeypatch.setattr(system_ai_env, "vllm_model_name", "test-model")
    captured = {}

    async def fake_call(payload, timeout=60.0, **_kwargs):
        captured["payload"] = payload
        captured["timeout"] = timeout
        captured["kwargs"] = _kwargs
        return "  已確認只保留 Python 檢查。  ", {}

    monkeypatch.setattr(chat_transport, "call_vllm", fake_call)
    summary, metrics = await service.summarize_conversation(
        [
            TeacherJudgeRubricChatMessage(role="user", content="保留 Python 檢查"),
            TeacherJudgeRubricChatMessage(role="assistant", content="好的"),
        ],
        previous_summary="舊方向",
    )

    payload = captured["payload"]
    assert summary == "已確認只保留 Python 檢查。"
    assert metrics == {}
    assert payload["max_tokens"] <= 768
    assert "response_format" not in payload
    assert "不新增、刪除或修改任何檢查項目" in payload["messages"][0]["content"]
    assert "舊方向" in payload["messages"][1]["content"]
    assert payload["messages"][-1]["role"] == "user"
    # 摘要提示詞允許空字串，呼叫端必須明確接受空回覆。
    assert captured["kwargs"].get("allow_empty_content") is True


async def test_truncated_model_output_is_not_accepted_as_complete_json(monkeypatch):
    async def fake_completion(*args, **kwargs):
        return {
            "choices": [
                {"finish_reason": "length", "message": {"content": '{"items": []}'}}
            ]
        }

    monkeypatch.setattr(
        chat_transport.teacher_judge_client, "create_chat_completion", fake_completion
    )
    from app.infrastructure.ai.vllm_client import VLLMTruncatedError

    with pytest.raises(VLLMTruncatedError):
        await chat_transport.call_vllm({"response_format": {"type": "json_object"}})


@pytest.mark.parametrize(
    "fetch,args",
    [
        ("_collect_storages_for_node", ("node",)),
        ("_collect_resource_status", ("node", 1, "qemu")),
        ("_collect_resource_config", ("node", 1, "qemu")),
        ("_collect_lxc_interfaces", ("node", 1)),
    ],
)
def test_collector_fetch_errors_reach_retry_layer(fetch, args):
    def unavailable(*args):
        raise OSError("synthetic unavailable")

    with pytest.raises(OSError):
        getattr(collector, fetch)(SimpleNamespace(nodes=unavailable), *args)


async def test_executor_sync_stage_does_not_block_loop(monkeypatch):
    entered = threading.Event()
    released = threading.Event()
    loop_thread = threading.get_ident()
    worker_threads = []

    def unexpected_load(**kwargs):
        raise AssertionError("Synchronous execution must run in the worker stage")

    monkeypatch.setattr(executor, "_load_run_and_artifact", unexpected_load)

    def execute_targets(run_id, *, stop_event=None):
        worker_threads.append(threading.get_ident())
        entered.set()
        assert released.wait(2)
        return None

    monkeypatch.setattr(executor, "_execute_targets", execute_targets, raising=False)
    task = asyncio.create_task(executor._execute_script_run(uuid.uuid4()))
    try:
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.005)
        assert entered.is_set()
        assert len(worker_threads) == 1
        assert worker_threads[0] != loop_thread
    finally:
        released.set()
        _ = await task


@pytest.mark.parametrize("stage", ["execute", "save"])
async def test_executor_cancellation_drains_worker_before_recording_failure(
    monkeypatch, stage
):
    entered = threading.Event()
    released = threading.Event()
    events = []

    def block():
        entered.set()
        assert released.wait(2)
        events.append("worker_finished")

    def execute_targets(run_id, *, stop_event=None):
        if stage == "execute":
            block()
        return executor._ExecutedTargets([])

    def save(run_id, results):
        assert stage == "save"
        block()

    monkeypatch.setattr(executor, "_execute_targets", execute_targets)
    monkeypatch.setattr(executor, "_save_results", save)
    monkeypatch.setattr(
        executor,
        "mark_run_executor_failed",
        lambda *args, **kwargs: events.append("failed"),
    )
    task = asyncio.create_task(executor.execute_script_run(uuid.uuid4()))
    try:
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.005)
        assert entered.is_set()
        task.cancel()
        await asyncio.sleep(0.02)
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        assert events == []
    finally:
        released.set()
        with pytest.raises(asyncio.CancelledError):
            _ = await task
    assert events == ["worker_finished", "failed"]


async def test_executor_sessions_and_ssh_wait_stay_off_loop(monkeypatch, tmp_path):
    db_engine = create_engine(f"sqlite:///{tmp_path / 'executor.sqlite'}")
    SQLModel.metadata.create_all(db_engine)
    with Session(db_engine) as session:
        artifact = TeacherJudgeScriptArtifact(
            teaching_class_id=uuid.uuid4(),
            name="test",
            template_key="linux",
            rubric_snapshot_json={},
            script_content="pass",
            status=TeacherJudgeScriptStatus.approved,
        )
        session.add(artifact)
        session.flush()
        run = TeacherJudgeScriptRun(
            artifact_id=artifact.id,
            target_snapshot_json={"targets": [{"vmid": 101}]},
        )
        session.add(run)
        session.commit()
        run_id = run.id

    entered = threading.Event()
    released = threading.Event()
    loop_thread = threading.get_ident()
    session_threads = []

    def owned_session(*args, **kwargs):
        session_threads.append(threading.get_ident())
        return Session(*args, **kwargs)

    def fake_ssh(**kwargs):
        entered.set()
        assert released.wait(2)
        return executor.RemoteScriptResult(
            0,
            json.dumps(
                {
                    "schema_version": "teacher_judge_result.v1",
                    "metadata": {
                        "timestamp": "2026-09-07T00:00:00Z",
                        "platform": "linux",
                    },
                    "summary": "done",
                    "checks": [],
                    "errors": [],
                }
            ),
            "",
        )

    monkeypatch.setattr(executor, "engine", db_engine)
    monkeypatch.setattr(executor, "Session", owned_session)
    monkeypatch.setattr(executor, "_live_running_by_vmid", lambda: {})
    monkeypatch.setattr(
        executor, "_resolve_runtime_target", lambda **kwargs: dict(kwargs["target"])
    )
    monkeypatch.setattr(executor, "_execute_target_script", fake_ssh)
    task = asyncio.create_task(executor.execute_script_run(run_id))
    try:
        for _ in range(100):
            if entered.is_set():
                break
            await asyncio.sleep(0.005)
        assert entered.is_set()
        assert not task.done()
    finally:
        released.set()
        _ = await task
    assert session_threads and loop_thread not in session_threads
    with Session(db_engine) as session:
        stored = session.get(TeacherJudgeScriptRun, run_id)
        assert stored.status == TeacherJudgeScriptRunStatus.completed
        assert stored.results_document["targets"][0]["vmid"] == 101
    # A late cancellation/failure cannot overwrite a committed completion.
    await asyncio.to_thread(executor.mark_run_executor_failed, run_id, "late failure")
    with Session(db_engine) as session:
        assert (
            session.get(TeacherJudgeScriptRun, run_id).status
            == TeacherJudgeScriptRunStatus.completed
        )
    db_engine.dispose()
