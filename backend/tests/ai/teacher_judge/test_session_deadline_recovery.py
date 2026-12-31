"""Teacher-facing request deadlines and durable proposal recovery."""

import asyncio
import threading
import uuid
from types import SimpleNamespace

import anyio
import pytest
from fastapi import HTTPException
from sqlmodel import select

from app.ai.teacher_judge import attachment_itemwise, chat_transport, service
from app.ai.teacher_judge import session_chat_service as chat_flow
from app.ai.teacher_judge.schemas import TeacherJudgeSessionMessageCreateRequest
from app.ai.teacher_judge.service import TeacherJudgeChatResult
from app.api.routes import teacher_judge_sessions as routes
from app.models.teacher_judge_session import (
    TeacherJudgeMessageRole,
    TeacherJudgeSession,
    TeacherJudgeSessionMessage,
)
from tests.ai.teacher_judge.helpers import make_session, make_teacher_judge_file


@pytest.fixture
def context(monkeypatch):
    with make_session() as db:
        class_id = uuid.uuid4()
        file = make_teacher_judge_file(db, class_id)
        item = TeacherJudgeSession(
            teaching_class_id=class_id, title="Recovery", selected_file_id=file.id
        )
        db.add(item)
        db.commit()
        db.refresh(item)
        monkeypatch.setattr(routes, "_access", lambda *args: None)
        monkeypatch.setattr(chat_flow, "schedule_summary", lambda *args, **kwargs: None)
        monkeypatch.setattr(chat_flow, "record_ai_template_call", lambda **kwargs: None)
        monkeypatch.setattr(
            chat_flow,
            "teacher_judge_settings",
            SimpleNamespace(REQUEST_TIMEOUT_SECONDS=5, VLLM_MODEL_NAME="test"),
        )
        yield db, class_id, item, file, SimpleNamespace(id=uuid.uuid4())


async def send(context, **kwargs):
    db, class_id, item, file, user = context
    return await routes.create_message(
        class_id,
        item.id,
        TeacherJudgeSessionMessageCreateRequest(
            content="核對版本", analysis_revision=file.analysis_revision, **kwargs
        ),
        db,
        user,
    )


@pytest.mark.asyncio
async def test_total_deadline_cancels_all_children_and_persists_timeout(
    context, monkeypatch
):
    # 期限從受理時就起算，受理與讀取脈絡也算在裡面；給太短時假模型
    # 可能還沒開始就逾時，cancelled 會是空的。放寬到 0.8 秒、子任務
    # 睡 3 秒，語意不變：兩個子任務都應在期限內被取消。
    chat_flow.teacher_judge_settings.REQUEST_TIMEOUT_SECONDS = 0.8
    cancelled = []

    async def child(index):
        try:
            await asyncio.sleep(3.0)
        finally:
            cancelled.append(index)

    async def hanging_chat(*args, **kwargs):
        await asyncio.gather(child(1), child(2))
        return TeacherJudgeChatResult("不應完成", None, {})

    monkeypatch.setattr(routes, "chat_with_rubric", hanging_chat)
    with pytest.raises(HTTPException) as error:
        await send(context)
    assert error.value.status_code == 504
    assert sorted(cancelled) == [1, 2]
    db, *_ = context
    rows = db.exec(select(TeacherJudgeSessionMessage)).all()
    assert len(rows) == 2
    failure = next(row for row in rows if row.role == TeacherJudgeMessageRole.assistant)
    assert failure.metadata_json["reason_code"] == "teacher_judge_workflow_timeout"
    assert failure.metadata_json["script_ready"] is False
    assert "已停止" in failure.content
    assert "rubric_proposal" not in failure.metadata_json
    assert (
        next(
            row for row in rows if row.role == TeacherJudgeMessageRole.user
        ).metadata_json["processing"]
        is False
    )
    await asyncio.sleep(0.04)
    assert len(db.exec(select(TeacherJudgeSessionMessage)).all()) == 2


@pytest.mark.asyncio
async def test_success_saves_recoverable_proposal_with_source_and_revision(
    context, monkeypatch
):
    proposal = [
        {"id": "version", "title": "版本", "operation": "add", "detectable": "manual"}
    ]

    async def chat(*args, **kwargs):
        return TeacherJudgeChatResult("請確認提案", proposal, {})

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    result = await send(context)
    db, _, _, file, _ = context
    db.expire_all()
    saved = db.get(TeacherJudgeSessionMessage, uuid.UUID(result.assistant_message.id))
    assert saved.metadata_json["rubric_proposal"] == proposal
    assert saved.metadata_json["source_file_id"] == str(file.id)
    assert saved.metadata_json["analysis_revision"] == file.analysis_revision
    assert saved.metadata_json["is_refine"] is False
    assert result.user_message.metadata_json["processing"] is False


@pytest.mark.asyncio
async def test_clearing_chat_during_ai_does_not_resurrect_answer(context, monkeypatch):
    db, _, item, _, _ = context

    async def chat(*args, **kwargs):
        routes.clear_session_messages(db, item)
        return TeacherJudgeChatResult("晚到回覆", None, {})

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    with pytest.raises(HTTPException) as error:
        await send(context)
    assert error.value.status_code == 409
    assert not db.exec(select(TeacherJudgeSessionMessage)).all()


@pytest.mark.asyncio
async def test_real_itemwise_pipeline_cancels_active_and_waiting_items(
    context, monkeypatch
):
    started, cancelled = [], []
    # 這個案例要求管線在總期限到期「之前」就已經啟動前兩個項目。期限只給
    # 0.15 秒時，CI（Python 3.11 加 coverage 追蹤）偶爾連第一個項目都還沒
    # 開始就逾時，started 會是空的。放寬到 0.8 秒、項目改睡 3 秒，
    # 語意不變：前兩個項目一定被取消、後三個一定沒機會開始。
    chat_flow.teacher_judge_settings.REQUEST_TIMEOUT_SECONDS = 0.8
    monkeypatch.setattr(chat_transport, "settings", SimpleNamespace(VLLM_MODEL_NAME="test"))

    async def extract(*args, **kwargs):
        return [{"source_index": i} for i in range(5)], None, {}

    async def analyze(*, source, **kwargs):
        started.append(source["source_index"])
        try:
            await asyncio.sleep(3.0)
        except asyncio.CancelledError:
            cancelled.append(source["source_index"])
            raise

    monkeypatch.setattr(attachment_itemwise, "extract_attachment_requirements", extract)
    monkeypatch.setattr(attachment_itemwise, "analyze_requirement_item", analyze)
    monkeypatch.setattr(chat_flow, "get_pending_attachments", lambda *args: [object()])
    monkeypatch.setattr(chat_flow, "bind_attachments_to_message", lambda *args: None)
    monkeypatch.setattr(chat_flow, "attachment_context", lambda *args: "附件")
    with pytest.raises(HTTPException) as error:
        await send(context)
    assert error.value.status_code == 504
    assert started == [0, 1]
    assert cancelled == [0, 1]
    await asyncio.sleep(0.05)
    assert started == [0, 1]


@pytest.mark.asyncio
async def test_cancellation_suppressed_by_model_cannot_publish_late_proposal(
    context, monkeypatch
):
    # 同樣給期限留足受理與讀取脈絡的時間，並在下面斷言假模型確實
    # 開始且收到取消，否則期限在模型開始前就到期時這個案例會
    # 通過，卻沒有測到取消被吞掉的路徑。
    chat_flow.teacher_judge_settings.REQUEST_TIMEOUT_SECONDS = 0.8
    started = False
    cancellation_seen = False

    async def chat(*args, **kwargs):
        nonlocal started, cancellation_seen
        started = True
        try:
            await asyncio.sleep(3.0)
        except asyncio.CancelledError:
            cancellation_seen = True
            return TeacherJudgeChatResult("晚到提案", [{"id": "late", "operation": "add"}], {})
        raise AssertionError("request deadline should have cancelled the model call")

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    with pytest.raises(HTTPException) as error:
        await send(context)
    assert error.value.status_code == 504
    assert started is True
    assert cancellation_seen is True
    db, *_ = context
    assert all(
        "rubric_proposal" not in row.metadata_json
        for row in db.exec(select(TeacherJudgeSessionMessage)).all()
    )


@pytest.mark.asyncio
async def test_same_session_rejects_duplicate_while_previous_request_runs(
    context, monkeypatch
):
    entered, release = asyncio.Event(), asyncio.Event()

    async def chat(*args, **kwargs):
        entered.set()
        await release.wait()
        return TeacherJudgeChatResult("完成", None, {})

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    task = asyncio.create_task(send(context))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        with pytest.raises(HTTPException) as error:
            await send(context)
        assert error.value.status_code == 409
        assert error.value.detail["code"] == "teacher_judge_request_in_progress"
    finally:
        release.set()
        await asyncio.gather(task)
    db, *_ = context
    assert len(db.exec(select(TeacherJudgeSessionMessage)).all()) == 2


@pytest.mark.asyncio
async def test_dismissal_is_persistent_idempotent_and_scoped_to_session(
    context, monkeypatch
):
    async def chat(*args, **kwargs):
        return TeacherJudgeChatResult("請確認", [{"id": "new", "operation": "add"}], {})

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    result = await send(context)
    db, class_id, item, file, user = context
    other = TeacherJudgeSession(teaching_class_id=class_id, title="Other")
    db.add(other)
    db.commit()
    message_id = uuid.UUID(result.assistant_message.id)
    with pytest.raises(HTTPException) as error:
        routes.dismiss_message_proposal(class_id, other.id, message_id, db, user)
    assert error.value.status_code == 404
    for _ in range(2):
        routes.dismiss_message_proposal(class_id, item.id, message_id, db, user)
    db.expire_all()
    assert (
        db.get(TeacherJudgeSessionMessage, message_id).metadata_json[
            "proposal_dismissed"
        ]
        is True
    )
    assert file.analysis_revision == 1


@pytest.mark.asyncio
async def test_summary_scheduler_failure_does_not_hide_durable_success(
    context, monkeypatch
):
    async def chat(*args, **kwargs):
        return TeacherJudgeChatResult("完成", [{"id": "new", "operation": "add"}], {})

    def fail(*args, **kwargs):
        raise RuntimeError("scheduler unavailable")

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    monkeypatch.setattr(chat_flow, "schedule_summary", fail)
    result = await send(context)
    assert result.rubric_proposal[0]["id"] == "new"


@pytest.mark.asyncio
async def test_deadline_covers_multiple_calls_without_resetting_budget(
    context, monkeypatch
):
    # The request deadline starts during admission, before the thread-pool
    # context snapshot can schedule the model coroutine.  A very
    # small value makes this test scheduling-sensitive under the full CI suite
    # and can cancel ``generate`` before its first line runs.  Leave enough
    # headroom for that setup while keeping four calls (4 * 0.4 s) longer than
    # the single shared deadline.
    chat_flow.teacher_judge_settings.REQUEST_TIMEOUT_SECONDS = 1.0
    calls = []

    async def chat(*args, **kwargs):
        for index in range(4):
            calls.append(index)
            await asyncio.sleep(0.4)
        return TeacherJudgeChatResult("不應完成", None, {})

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    with pytest.raises(HTTPException) as error:
        await send(context)
    assert error.value.status_code == 504
    assert 0 < len(calls) < 4


@pytest.mark.asyncio
async def test_clear_then_timeout_does_not_recreate_failure_message(
    context, monkeypatch
):
    # 期限從受理時就起算；0.1 秒時受理與讀取脈絡就可能超過期限，
    # 假模型還沒清空對話就逾時，留下使用者訊息與失敗訊息。放寬到
    # 0.8 秒、睡眠改為 3 秒，確保清空先發生、逾時才發生。
    chat_flow.teacher_judge_settings.REQUEST_TIMEOUT_SECONDS = 0.8
    db, _, item, _, _ = context

    async def chat(*args, **kwargs):
        routes.clear_session_messages(db, item)
        await asyncio.sleep(3.0)
        return TeacherJudgeChatResult("不應完成", None, {})

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    with pytest.raises(HTTPException) as error:
        await send(context)
    assert error.value.status_code == 504
    assert not db.exec(select(TeacherJudgeSessionMessage)).all()


@pytest.mark.asyncio
async def test_interrupted_request_does_not_block_retry_after_deadline(
    context, monkeypatch
):
    db, _, item, _, user = context
    pending = TeacherJudgeSessionMessage(
        session_id=item.id,
        role=TeacherJudgeMessageRole.user,
        content="上次未完成",
        created_by=user.id,
        metadata_json={"processing": True, "processing_deadline": 1},
    )
    db.add(pending)
    db.commit()

    async def chat(*args, **kwargs):
        return TeacherJudgeChatResult("本次已完成", None, {})

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    result = await send(context)
    assert result.assistant_message.content == "本次已完成"


@pytest.mark.asyncio
async def test_revision_changed_during_ai_clears_processing_without_saving_proposal(
    context, monkeypatch
):
    db, _, _, file, _ = context

    async def chat(*args, **kwargs):
        file.analysis_revision += 1
        db.add(file)
        db.commit()
        return TeacherJudgeChatResult("舊版提案", [{"id": "new", "operation": "add"}], {})

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    with pytest.raises(HTTPException) as error:
        await send(context)
    assert error.value.status_code == 409
    rows = db.exec(select(TeacherJudgeSessionMessage)).all()
    assert len(rows) == 1
    assert rows[0].metadata_json["processing"] is False


@pytest.mark.asyncio
async def test_revision_changed_during_ai_records_usage_before_409(
    context, monkeypatch
):
    db, _, _, file, _ = context
    recorded: list[dict] = []
    monkeypatch.setattr(
        chat_flow,
        "record_ai_template_call",
        lambda **kwargs: recorded.append(kwargs),
    )
    metrics = {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
        "elapsed_seconds": 1.25,
        "tokens_per_second": 12.0,
        "usage_reported": True,
        "response_model": "test-model",
    }

    async def chat(*args, **kwargs):
        file.analysis_revision += 1
        db.add(file)
        db.commit()
        return TeacherJudgeChatResult(
            "舊版提案", [{"id": "new", "operation": "add"}], metrics
        )

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    with pytest.raises(HTTPException) as error:
        await send(context)

    assert error.value.status_code == 409
    assert len(recorded) == 1
    assert recorded[0]["status"] == "error"
    assert recorded[0]["error_message"] == "context_changed"
    assert recorded[0]["metrics"]["prompt_tokens"] == 10
    assert recorded[0]["metrics"]["completion_tokens"] == 5
    assert recorded[0]["metrics"]["usage_reported"] is True
    assert recorded[0]["metrics"]["request_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [422, 504])
async def test_build_chat_assistant_failure_keeps_model_usage(
    context, monkeypatch, status_code
):
    db, _, _, file, _ = context
    recorded: list[dict] = []
    monkeypatch.setattr(
        chat_flow,
        "record_ai_template_call",
        lambda **kwargs: recorded.append(kwargs),
    )
    metrics = {
        "prompt_tokens": 20,
        "completion_tokens": 7,
        "total_tokens": 27,
        "elapsed_seconds": 2.0,
        "tokens_per_second": 13.5,
        "usage_reported": True,
        "response_model": "test-model",
    }

    async def chat(*args, **kwargs):
        return TeacherJudgeChatResult("已完成", None, metrics)

    def fail_build(*args, **kwargs):
        raise HTTPException(status_code=status_code, detail="bad proposal")

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    monkeypatch.setattr(routes, "build_chat_assistant", fail_build)
    with pytest.raises(HTTPException) as error:
        await send(context)

    assert error.value.status_code == status_code
    assert len(recorded) == 1
    assert recorded[0]["status"] == "error"
    assert recorded[0]["metrics"]["prompt_tokens"] == 20
    assert recorded[0]["metrics"]["completion_tokens"] == 7
    assert recorded[0]["metrics"]["usage_reported"] is True
    assert recorded[0]["metrics"]["request_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["admission", "success"])
async def test_cancel_during_commit_recovers_only_pending_admission(
    context, monkeypatch, phase
):
    db, *_ = context
    entered, release = threading.Event(), threading.Event()
    original_commit = db.commit
    calls = 0
    gated = False

    def commit():
        nonlocal calls, gated
        calls += 1
        saving_answer = any(
            isinstance(row, TeacherJudgeSessionMessage)
            and row.role == TeacherJudgeMessageRole.assistant
            for row in db.new
        )
        original_commit()
        if not gated and (
            (phase == "admission" and calls == 1)
            or (phase == "success" and saving_answer)
        ):
            gated = True
            entered.set()
            assert release.wait(2)

    async def chat(*args, **kwargs):
        return TeacherJudgeChatResult("completed", None, {})

    monkeypatch.setattr(db, "commit", commit)
    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    task = asyncio.create_task(send(context))
    try:
        async with asyncio.timeout(1):
            while not entered.is_set():
                await asyncio.sleep(0.001)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.gather(task)
    rows = db.exec(select(TeacherJudgeSessionMessage)).all()
    assert len(rows) == 2
    assert (
        next(
            row for row in rows if row.role == TeacherJudgeMessageRole.user
        ).metadata_json["processing"]
        is False
    )
    answer = next(row for row in rows if row.role == TeacherJudgeMessageRole.assistant)
    if phase == "success":
        assert answer.content == "completed"
    assert (await send(context)).assistant_message.content == "completed"


@pytest.mark.asyncio
async def test_persist_db_error_rolls_back_and_clears_pending_guard(
    context, monkeypatch
):
    db, *_ = context
    original_refresh = db.refresh
    item_refreshes = 0

    def refresh(row, *args, **kwargs):
        nonlocal item_refreshes
        if isinstance(row, TeacherJudgeSession):
            item_refreshes += 1
            if item_refreshes == 2:
                raise RuntimeError("persist read failed")
        return original_refresh(row, *args, **kwargs)

    async def chat(*args, **kwargs):
        return TeacherJudgeChatResult("completed", None, {})

    monkeypatch.setattr(db, "refresh", refresh)
    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    with pytest.raises(RuntimeError, match="persist read failed"):
        await send(context)
    rows = db.exec(select(TeacherJudgeSessionMessage)).all()
    assert len(rows) == 2
    assert (
        next(
            row for row in rows if row.role == TeacherJudgeMessageRole.user
        ).metadata_json["processing"]
        is False
    )
    assert (await send(context)).assistant_message.content == "completed"


@pytest.mark.asyncio
async def test_failed_admission_does_not_commit_partial_message_or_failure(
    context, monkeypatch
):
    db, *_ = context

    def commit():
        raise RuntimeError("admission failed")

    monkeypatch.setattr(db, "commit", commit)
    with pytest.raises(RuntimeError, match="admission failed"):
        await send(context)
    assert not db.exec(select(TeacherJudgeSessionMessage)).all()


@pytest.mark.asyncio
async def test_level_cancellation_recovers_admitted_message(context, monkeypatch):
    async def chat(*args, **kwargs):
        scope.cancel()
        await asyncio.sleep(1)
        return TeacherJudgeChatResult("unexpected", None, {})

    monkeypatch.setattr(routes, "chat_with_rubric", chat)
    with anyio.CancelScope() as scope:
        await send(context)
    assert scope.cancelled_caught
    db, *_ = context
    rows = db.exec(select(TeacherJudgeSessionMessage)).all()
    assert len(rows) == 2
    assert (
        next(
            row for row in rows if row.role == TeacherJudgeMessageRole.user
        ).metadata_json["processing"]
        is False
    )
