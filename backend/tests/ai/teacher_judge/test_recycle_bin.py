"""資源回收桶：AI 導師檢查對話與檢查腳本。

刪除＝移到回收桶（資料都留著、一般查詢查不到）；回收桶裡的對話底下的腳本、
執行紀錄與評分來源檔一律當作不存在；還原有放不回去的情況要拒絕；永久刪除要
清乾淨。
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlmodel import Session, col, select

from app.ai.teacher_judge import (
    file_service,
    script_artifact_service,
    script_run_service,
    session_chat_service,
    session_service,
)
from app.ai.teacher_judge.run_record_service import initialize_targets
from app.ai.teacher_judge.schemas import TeacherJudgeSessionMessageCreateRequest
from app.api.routes import teacher_judge_scripts as script_routes
from app.api.routes import teacher_judge_sessions as session_routes
from app.exceptions import ConflictError
from app.models import AuditLog, TeachingClass
from app.models.teacher_judge_attachment import TeacherJudgeSessionAttachment
from app.models.teacher_judge_file import TeacherJudgeFile
from app.models.teacher_judge_run_batch import TeacherJudgeRunBatch
from app.models.teacher_judge_run_target import TeacherJudgeRunTarget
from app.models.teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptStatus,
)
from app.models.teacher_judge_script_run import TeacherJudgeScriptRun
from app.models.teacher_judge_session import (
    TeacherJudgeMessageRole,
    TeacherJudgeMessageType,
    TeacherJudgeSession,
    TeacherJudgeSessionMessage,
)
from app.models.trash import with_trashed
from app.services.recycle_bin.core import TrashKind
from app.services.recycle_bin.handlers.teacher_judge import (
    JudgeScriptHandler,
    JudgeSessionHandler,
)
from tests.ai.teacher_judge.helpers import (
    make_script_workspace,
    make_session,
    make_teacher_judge_file,
)

TEACHER_ID = uuid.uuid4()


@pytest.fixture
def db():
    with make_session() as session:
        yield session


def _teaching_class(db: Session, name: str = "網路管理 A 班") -> TeachingClass:
    item = TeachingClass(
        owner_id=TEACHER_ID,
        name=name,
        code="NET-A",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2027, 1, 15),
    )
    db.add(item)
    db.commit()
    return item


def _artifact(
    db: Session,
    judge_session: TeacherJudgeSession,
    *,
    name: str = "第 3 週檢查 · web",
    artifact_set_id: uuid.UUID | None = None,
) -> TeacherJudgeScriptArtifact:
    artifact = TeacherJudgeScriptArtifact(
        teaching_class_id=judge_session.teaching_class_id,
        session_id=judge_session.id,
        artifact_set_id=artifact_set_id or uuid.uuid4(),
        target_node_key="web",
        name=name,
        template_key="linux",
        script_content="print('ok')",
        status=TeacherJudgeScriptStatus.approved,
    )
    db.add(artifact)
    db.commit()
    return artifact


def _populated_session(db: Session) -> SimpleNamespace:
    """一週一個對話，底下有評分來源檔、訊息、附件、腳本與執行紀錄。"""
    teaching_class = _teaching_class(db)
    rubric = make_teacher_judge_file(db, teaching_class.id)
    item = make_script_workspace(db, teaching_class.id, source_file_id=rubric.id)
    item.title = "第 3 週：Nginx"
    db.add(item)
    message = TeacherJudgeSessionMessage(
        session_id=item.id, role=TeacherJudgeMessageRole.user, content="檢查 nginx"
    )
    attachment = TeacherJudgeSessionAttachment(
        session_id=item.id,
        original_filename="需求.md",
        media_type="text/markdown",
        size_bytes=10,
        file_hash="b" * 64,
        storage_key=f"{uuid.uuid4()}.md",
        extracted_text="需求",
    )
    db.add_all([message, attachment])
    db.commit()
    artifact = _artifact(db, item)
    run = TeacherJudgeScriptRun(artifact_id=artifact.id)
    db.add(run)
    db.commit()
    return SimpleNamespace(
        teaching_class=teaching_class,
        class_id=teaching_class.id,
        item=item,
        session_id=item.id,
        week_id=item.teaching_class_week_id,
        rubric_id=rubric.id,
        message_id=message.id,
        attachment_id=attachment.id,
        artifact_id=artifact.id,
        run_id=run.id,
    )


def _audit_details(db: Session) -> list[str]:
    return [row.details for row in db.exec(select(AuditLog)).all()]


# ── 刪除＝移到回收桶 ──────────────────────────────────────────────────────────


def test_deleting_a_session_moves_it_to_the_recycle_bin_and_keeps_its_data(
    db, monkeypatch
) -> None:
    data = _populated_session(db)
    monkeypatch.setattr(session_routes, "_access", lambda *args: None)

    session_routes.delete_session(
        data.class_id, data.session_id, db, SimpleNamespace(id=TEACHER_ID)
    )
    db.expire_all()

    row = db.exec(
        with_trashed(
            select(TeacherJudgeSession).where(TeacherJudgeSession.id == data.session_id)
        )
    ).one()
    assert row.trashed_at is not None
    assert row.trashed_by_id == TEACHER_ID
    # 資料原樣留著
    assert db.get(TeacherJudgeSessionMessage, data.message_id) is not None
    assert db.get(TeacherJudgeSessionAttachment, data.attachment_id) is not None
    assert db.get(TeacherJudgeFile, data.rubric_id) is not None
    assert db.exec(
        with_trashed(
            select(TeacherJudgeScriptArtifact).where(
                TeacherJudgeScriptArtifact.id == data.artifact_id
            )
        )
    ).one()
    assert db.exec(
        with_trashed(
            select(TeacherJudgeScriptRun).where(TeacherJudgeScriptRun.id == data.run_id)
        )
    ).one()
    assert _audit_details(db) == [
        "Moved Teacher Judge session 第 3 週：Nginx to the recycle bin"
    ]
    # 一般查詢查不到
    with pytest.raises(HTTPException) as exc:
        session_service.get_session(db, data.class_id, data.session_id)
    assert exc.value.status_code == 404
    assert (
        session_routes.list_sessions(
            data.class_id, db, SimpleNamespace(id=TEACHER_ID), skip=0, limit=50
        )
        == []
    )


def test_trashed_session_frees_its_week_for_a_new_session(db) -> None:
    data = _populated_session(db)
    session_service.trash_session(db, data.item, actor_id=TEACHER_ID)

    assert session_routes._week_session(db, data.week_id) is None
    replacement = TeacherJudgeSession(
        teaching_class_id=data.class_id,
        teaching_class_week_id=data.week_id,
        title="重新開的對話",
    )
    db.add(replacement)
    db.commit()  # 唯一索引不算回收桶裡的對話

    assert session_routes._week_session(db, data.week_id).id == replacement.id


def test_deleting_a_script_moves_it_to_the_recycle_bin(db, monkeypatch) -> None:
    teaching_class = _teaching_class(db)
    item = make_script_workspace(db, teaching_class.id)
    artifact = _artifact(db, item, name="舊版腳本 · web")
    monkeypatch.setattr(script_routes, "require_teaching_access", lambda *a: None)

    script_routes.delete_class_teacher_judge_script(
        teaching_class.id, artifact.id, db, SimpleNamespace(id=TEACHER_ID)
    )
    db.expire_all()

    row = db.exec(
        with_trashed(
            select(TeacherJudgeScriptArtifact).where(
                TeacherJudgeScriptArtifact.id == artifact.id
            )
        )
    ).one()
    assert row.trashed_by_id == TEACHER_ID
    assert _audit_details(db) == [
        "Moved Teacher Judge script 舊版腳本 · web to the recycle bin"
    ]
    assert (
        script_artifact_service.list_artifacts(
            session=db, teaching_class_id=teaching_class.id
        )
        == []
    )
    with pytest.raises(HTTPException) as exc:
        script_artifact_service.get_artifact(
            session=db, teaching_class_id=teaching_class.id, artifact_id=artifact.id
        )
    assert exc.value.status_code == 404
    # 對話的腳本數也不算它
    assert session_service.session_public(db, item).script_count == 0


def test_script_in_use_still_cannot_be_deleted(db) -> None:
    teaching_class = _teaching_class(db)
    item = make_script_workspace(db, teaching_class.id)
    artifact = _artifact(db, item)
    db.add(TeacherJudgeScriptRun(artifact_id=artifact.id))
    db.commit()

    with pytest.raises(HTTPException) as exc:
        script_artifact_service.delete_artifact(
            session=db,
            teaching_class_id=teaching_class.id,
            artifact_id=artifact.id,
            actor_id=TEACHER_ID,
        )

    assert exc.value.detail["code"] == "teacher_judge_script_in_use"
    db.rollback()
    assert db.get(TeacherJudgeScriptArtifact, artifact.id).trashed_at is None


# ── 回收桶裡對話底下的資料不外露 ──────────────────────────────────────────────


def test_children_of_a_trashed_session_are_hidden_everywhere(db) -> None:
    data = _populated_session(db)
    legacy = TeacherJudgeScriptArtifact(
        teaching_class_id=data.class_id,
        name="沒有掛對話的舊腳本",
        template_key="linux",
        script_content="print('legacy')",
    )
    db.add(legacy)
    db.commit()
    session_service.trash_session(db, data.item, actor_id=TEACHER_ID)
    db.expire_all()

    # 班級層級的腳本清單只剩沒有掛對話的舊腳本
    listed = script_artifact_service.list_artifacts(
        session=db, teaching_class_id=data.class_id
    )
    assert [row.id for row in listed] == [str(legacy.id)]
    assert (
        script_artifact_service.list_artifacts(
            session=db, teaching_class_id=data.class_id, session_id=data.session_id
        )
        == []
    )
    # 以腳本 id、執行紀錄 id 直接查
    with pytest.raises(HTTPException):
        script_artifact_service.get_artifact(
            session=db, teaching_class_id=data.class_id, artifact_id=data.artifact_id
        )
    with pytest.raises(HTTPException):
        script_run_service.get_script_run_public(
            session=db,
            teaching_class_id=data.class_id,
            artifact_id=data.artifact_id,
            run_id=data.run_id,
        )
    # 逐台結果清單的路由沒有先查對話本身
    with pytest.raises(HTTPException) as exc:
        script_run_service.get_session_run_record(
            db, data.class_id, data.session_id, data.run_id
        )
    assert exc.value.status_code == 404
    # 評分來源檔：不列出、不能讀、別的對話不能拿去用
    assert file_service.list_files(session=db, teaching_class_id=data.class_id) == []
    with pytest.raises(HTTPException) as exc:
        file_service.get_file(
            session=db, teaching_class_id=data.class_id, file_id=data.rubric_id
        )
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        session_service.validate_selected_file(db, data.class_id, data.rubric_id)
    assert exc.value.status_code == 400


def test_children_of_a_live_session_stay_visible(db) -> None:
    data = _populated_session(db)

    assert [
        row.id
        for row in script_artifact_service.list_artifacts(
            session=db, teaching_class_id=data.class_id
        )
    ] == [str(data.artifact_id)]
    assert script_run_service.get_script_run_public(
        session=db,
        teaching_class_id=data.class_id,
        artifact_id=data.artifact_id,
        run_id=data.run_id,
    ).id == str(data.run_id)
    assert [
        row.id
        for row in file_service.list_files(session=db, teaching_class_id=data.class_id)
    ] == [str(data.rubric_id)]


def test_late_write_to_a_session_trashed_mid_request_is_rejected(db) -> None:
    """請求先拿到對話、等模型時對話被移到回收桶：保存回覆要被拒，不寫入助理回覆。

    對話不選評分來源檔，避免來源檢查先擋下；移到回收桶用另一個 Session
    模擬另一個請求，受理時的那個 Session 還沒 refresh，必須靠保存時
    重新讀取才看得到回收桶標記。
    """
    teaching_class = _teaching_class(db)
    item = make_script_workspace(db, teaching_class.id)
    admission = session_chat_service.admit_chat_message(
        db,
        teaching_class_id=teaching_class.id,
        session_id=item.id,
        payload=TeacherJudgeSessionMessageCreateRequest(content="先討論檢查需求"),
        user_id=TEACHER_ID,
        on_staged=lambda _admission: None,
    )
    with Session(db.get_bind()) as other:
        trashed = session_service.get_session(other, teaching_class.id, item.id)
        session_service.trash_session(other, trashed, actor_id=TEACHER_ID)

    assistant = TeacherJudgeSessionMessage(
        session_id=item.id,
        role=TeacherJudgeMessageRole.assistant,
        content="晚到回覆",
        message_type=TeacherJudgeMessageType.chat,
        metadata_json={},
    )
    with pytest.raises(HTTPException) as exc:
        session_chat_service.persist_chat_reply(
            db,
            admission,
            assistant,
            user_id=TEACHER_ID,
            is_refine=False,
            proposal=None,
            metrics={
                "prompt_tokens": 1,
                "completion_tokens": 1,
                "total_tokens": 2,
                "elapsed_seconds": 0.1,
                "tokens_per_second": 20.0,
            },
        )
    assert exc.value.status_code == 404

    db.expire_all()
    rows = db.exec(
        select(TeacherJudgeSessionMessage).where(
            TeacherJudgeSessionMessage.session_id == item.id
        )
    ).all()
    assert [row.role for row in rows] == [TeacherJudgeMessageRole.user]


# ── 還原 ─────────────────────────────────────────────────────────────────────


def test_restore_session_brings_everything_back(db) -> None:
    data = _populated_session(db)
    session_service.trash_session(db, data.item, actor_id=TEACHER_ID)
    handler = JudgeSessionHandler()

    handler.restore(db, str(data.session_id), actor_id=TEACHER_ID)
    db.commit()
    db.expire_all()

    restored = session_service.get_session(db, data.class_id, data.session_id)
    assert restored.trashed_at is None and restored.trashed_by_id is None
    assert [
        row.id
        for row in script_artifact_service.list_artifacts(
            session=db, teaching_class_id=data.class_id
        )
    ] == [str(data.artifact_id)]
    assert session_service.session_public(db, restored).message_count == 1


def test_restore_session_is_refused_when_its_week_is_taken(db) -> None:
    data = _populated_session(db)
    session_service.trash_session(db, data.item, actor_id=TEACHER_ID)
    db.add(
        TeacherJudgeSession(
            teaching_class_id=data.class_id,
            teaching_class_week_id=data.week_id,
            title="同一週新開的對話",
        )
    )
    db.commit()

    with pytest.raises(ConflictError):
        JudgeSessionHandler().restore(db, str(data.session_id), actor_id=TEACHER_ID)
    db.rollback()
    trashed = db.exec(
        with_trashed(
            select(TeacherJudgeSession).where(TeacherJudgeSession.id == data.session_id)
        )
    ).one()
    assert trashed.trashed_at is not None


def test_restore_script_is_refused_while_its_session_is_trashed(db) -> None:
    teaching_class = _teaching_class(db)
    item = make_script_workspace(db, teaching_class.id)
    artifact = _artifact(db, item)
    script_artifact_service.delete_artifact(
        session=db,
        teaching_class_id=teaching_class.id,
        artifact_id=artifact.id,
        actor_id=TEACHER_ID,
    )
    session_service.trash_session(db, item, actor_id=TEACHER_ID)
    handler = JudgeScriptHandler()

    with pytest.raises(ConflictError):
        handler.restore(db, str(artifact.id), actor_id=TEACHER_ID)
    db.rollback()

    # 先還原對話，再還原腳本
    JudgeSessionHandler().restore(db, str(item.id), actor_id=TEACHER_ID)
    db.commit()
    handler.restore(db, str(artifact.id), actor_id=TEACHER_ID)
    db.commit()
    assert (
        script_artifact_service.get_artifact(
            session=db, teaching_class_id=teaching_class.id, artifact_id=artifact.id
        ).id
        == artifact.id
    )


def test_restore_script_is_refused_when_it_would_change_the_active_set(db) -> None:
    teaching_class = _teaching_class(db)
    item = make_script_workspace(db, teaching_class.id)
    artifact = _artifact(db, item)
    script_artifact_service.delete_artifact(
        session=db,
        teaching_class_id=teaching_class.id,
        artifact_id=artifact.id,
        actor_id=TEACHER_ID,
    )
    # 正常流程做不到（新的一組一律換新 id），直接改資料模擬
    item.active_artifact_set_id = artifact.artifact_set_id
    db.add(item)
    db.commit()

    with pytest.raises(ConflictError):
        JudgeScriptHandler().restore(db, str(artifact.id), actor_id=TEACHER_ID)


# ── 回收桶清單的顯示 ─────────────────────────────────────────────────────────


def test_recycle_bin_entries_describe_sessions_and_scripts(db) -> None:
    data = _populated_session(db)
    other_teacher = uuid.uuid4()
    script = _artifact(db, data.item, name="第 3 週檢查 · db")
    script_artifact_service.delete_artifact(
        session=db,
        teaching_class_id=data.class_id,
        artifact_id=script.id,
        actor_id=other_teacher,
    )
    session_service.trash_session(db, data.item, actor_id=TEACHER_ID)

    sessions = JudgeSessionHandler().list_entries(db, trashed_by=TEACHER_ID)
    scripts = JudgeScriptHandler().list_entries(db)

    assert [(entry.kind, entry.name, entry.detail) for entry in sessions] == [
        (TrashKind.judge_session, "第 3 週：Nginx", "網路管理 A 班")
    ]
    # 對話也在回收桶裡，補充說明照樣帶出對話標題
    assert [(entry.kind, entry.name, entry.detail) for entry in scripts] == [
        (TrashKind.judge_script, "第 3 週檢查 · db", "網路管理 A 班 · 第 3 週：Nginx")
    ]
    assert JudgeScriptHandler().list_entries(db, trashed_by=TEACHER_ID) == []


# ── 永久刪除 ─────────────────────────────────────────────────────────────────


def test_purge_session_removes_everything_including_trashed_scripts(db) -> None:
    data = _populated_session(db)
    # 執行過整班檢查的對話：執行紀錄掛在全班執行批次上，批次底下有逐台結果
    run = db.get(TeacherJudgeScriptRun, data.run_id)
    batch = TeacherJudgeRunBatch(
        teaching_class_id=data.class_id,
        session_id=data.session_id,
        status="completed",
    )
    db.add(batch)
    db.flush()
    run.run_batch_id = batch.id
    run.target_snapshot_json = {
        "targets": [
            {"student_id": "S001", "vmid": 101, "node_key": "web"},
            {"student_id": "S002", "vmid": 102, "node_key": "web"},
        ]
    }
    db.add(run)
    initialize_targets(db, run)
    db.commit()
    assert db.exec(select(TeacherJudgeRunBatch)).all()
    assert len(db.exec(select(TeacherJudgeRunTarget)).all()) == 2

    trashed_script = _artifact(db, data.item, name="已刪除的舊版")
    script_artifact_service.delete_artifact(
        session=db,
        teaching_class_id=data.class_id,
        artifact_id=trashed_script.id,
        actor_id=TEACHER_ID,
    )
    session_service.trash_session(db, data.item, actor_id=TEACHER_ID)

    # 永久刪除前開外鍵檢查，模擬 PostgreSQL：批次沒刪乾淨就刪對話會被外鍵擋下
    db.connection().exec_driver_sql("PRAGMA foreign_keys=ON")
    JudgeSessionHandler().purge(db, str(data.session_id), actor_id=TEACHER_ID)
    db.expire_all()

    assert not db.exec(with_trashed(select(TeacherJudgeSession))).all()
    assert not db.exec(with_trashed(select(TeacherJudgeScriptArtifact))).all()
    assert not db.exec(with_trashed(select(TeacherJudgeScriptRun))).all()
    assert not db.exec(select(TeacherJudgeSessionMessage)).all()
    assert not db.exec(select(TeacherJudgeSessionAttachment)).all()
    assert not db.exec(select(TeacherJudgeRunBatch)).all()
    assert not db.exec(select(TeacherJudgeRunTarget)).all()
    assert db.get(TeacherJudgeFile, data.rubric_id) is None


def test_purge_session_keeps_a_rubric_still_held_by_another_trashed_session(
    db,
) -> None:
    """舊資料可能兩個對話共用一份來源檔：另一個在回收桶裡的對話也算持有者。"""
    data = _populated_session(db)
    session_service.trash_session(db, data.item, actor_id=TEACHER_ID)
    # 唯一索引擋得住新資料；拿掉索引模擬加索引之前的舊資料
    db.connection().exec_driver_sql(
        "DROP INDEX uq_teacher_judge_sessions_selected_file"
    )
    legacy_owner = TeacherJudgeSession(
        teaching_class_id=data.class_id,
        title="舊資料的共用者",
        selected_file_id=data.rubric_id,
    )
    db.add(legacy_owner)
    db.commit()
    session_service.trash_session(db, legacy_owner, actor_id=TEACHER_ID)

    JudgeSessionHandler().purge(db, str(data.session_id), actor_id=None)

    assert db.get(TeacherJudgeFile, data.rubric_id) is not None


def test_purge_script_deletes_the_row(db) -> None:
    teaching_class = _teaching_class(db)
    item = make_script_workspace(db, teaching_class.id)
    artifact = _artifact(db, item)
    keep = _artifact(db, item, name="留著的腳本")
    script_artifact_service.delete_artifact(
        session=db,
        teaching_class_id=teaching_class.id,
        artifact_id=artifact.id,
        actor_id=TEACHER_ID,
    )

    JudgeScriptHandler().purge(db, str(artifact.id), actor_id=None)
    db.expire_all()

    remaining = db.exec(
        with_trashed(
            select(TeacherJudgeScriptArtifact.id).where(
                col(TeacherJudgeScriptArtifact.session_id) == item.id
            )
        )
    ).all()
    assert remaining == [keep.id]
