from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time

import pytest
from sqlmodel import Session, SQLModel, create_engine, select

from app.ai.teacher_judge.run_record_service import initialize_targets
from app.core.i18n import t, translate
from app.core.request_context import RequestContext, set_request_context
from app.exceptions import NotFoundError
from app.models import User, UserRole
from app.models.base import get_datetime_utc
from app.models.teacher_judge_file import TeacherJudgeFile
from app.models.teacher_judge_run_target import TeacherJudgeRunTarget
from app.models.teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptStatus,
)
from app.models.teacher_judge_script_run import (
    TeacherJudgeScriptRun,
    TeacherJudgeScriptRunStatus,
    TeacherJudgeScriptRunTargetScope,
)
from app.models.teacher_judge_session import TeacherJudgeSession
from app.models.teacher_judge_student_reply import TeacherJudgeStudentReply
from app.models.teacher_judge_student_submission import TeacherJudgeStudentSubmission
from app.models.teaching_class import (
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStudent,
    TeachingClassWeek,
)
from app.services.course import ai_assignment_service, weekly_task_service
from app.services.course.ai_assignment_service import list_student_ai_assignments
from tests.utils.class_schedule import any_slot_id


def _session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def _published_week(
    session: Session, teaching_class_id: uuid.UUID
) -> TeachingClassWeek:
    """作業跟著每週內容發布：測試裡的對話都綁在已發布的週次上。"""
    number = (
        len(
            session.exec(
                select(TeachingClassWeek).where(
                    TeachingClassWeek.class_id == teaching_class_id
                )
            ).all()
        )
        + 1
    )
    week = TeachingClassWeek(
        class_id=teaching_class_id,
        slot_id=any_slot_id(session, teaching_class_id),
        week_number=number,
        session_date=date(2026, 9, number),
        title=f"第 {number} 週",
        status="published",
    )
    session.add(week)
    session.flush()
    return week


def _judge(
    session: Session, *, teaching_class_id: uuid.UUID, title: str
) -> TeacherJudgeSession:
    """一週一個對話：學生看到的作業就是這個對話。"""
    week = _published_week(session, teaching_class_id)
    judge = TeacherJudgeSession(
        teaching_class_id=teaching_class_id, title=title, teaching_class_week_id=week.id
    )
    session.add(judge)
    session.flush()
    return judge


def _artifact(
    *,
    db: Session | None = None,
    teaching_class_id: uuid.UUID,
    status: TeacherJudgeScriptStatus,
    name: str,
    session_id: uuid.UUID | None = None,
) -> TeacherJudgeScriptArtifact:
    artifact = TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        session_id=session_id,
        name=name,
        template_key="linux",
        rubric_snapshot_json={
            "summary": "完成 Linux 權限設定。",
            "items": [
                {
                    "id": "permissions",
                    "title": "設定檔案權限",
                    "description": "讓指定使用者可以讀寫檔案。",
                    "detectable": "auto",
                    "detection_method": "secret command",
                    "check_steps": [{"command_key": "do-not-leak"}],
                }
            ],
        },
        script_content="print('{}')",
        status=status,
    )
    if (
        db is not None
        and session_id is not None
        and artifact.status == TeacherJudgeScriptStatus.approved
    ):
        workspace = db.get(TeacherJudgeSession, session_id)
        artifact.artifact_set_id = artifact.artifact_set_id or uuid.uuid4()
        artifact.target_node_key = artifact.target_node_key or "web"
        workspace.active_artifact_set_id = artifact.artifact_set_id
        db.add(workspace)
    return artifact


def test_student_sees_only_approved_assignments_from_linked_class() -> None:
    session = _session()
    teacher_id = uuid.uuid4()
    other_teacher_id = uuid.uuid4()
    student_id = uuid.uuid4()
    own_class = TeachingClass(
        name="Linux A 班",
        code="linux-a",
        term="2026-1",
        owner_id=teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    other_class = TeachingClass(
        name="其他老師班級",
        code="other-a",
        term="2026-1",
        owner_id=other_teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=2,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    same_teacher_other_class = TeachingClass(
        name="同老師另一班",
        code="linux-b",
        term="2026-1",
        owner_id=teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=3,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    session.add(own_class)
    session.add(other_class)
    session.add(same_teacher_other_class)
    session.commit()

    session.add(TeachingClassStudent(class_id=own_class.id, user_id=student_id))
    session.add(TeachingClassStudent(class_id=other_class.id, user_id=student_id))
    session.add(
        TeachingClassStudent(class_id=same_teacher_other_class.id, user_id=student_id)
    )
    for class_id, status, name in [
        (own_class.id, TeacherJudgeScriptStatus.approved, "Linux 權限任務"),
        (
            same_teacher_other_class.id,
            TeacherJudgeScriptStatus.approved,
            "同老師但不同班的任務",
        ),
        (own_class.id, TeacherJudgeScriptStatus.reviewed, "尚未核准"),
        (other_class.id, TeacherJudgeScriptStatus.approved, "其他老師任務"),
    ]:
        judge = _judge(session, teaching_class_id=class_id, title=name)
        artifact = _artifact(
            db=session,
            teaching_class_id=class_id,
            status=status,
            name=name,
            session_id=judge.id,
        )
        if status != TeacherJudgeScriptStatus.approved:
            # 讓未核准的腳本也成為生效組的一員，隱藏的原因只剩腳本狀態本身。
            artifact.target_node_key = "web"
            artifact.artifact_set_id = artifact.artifact_set_id or uuid.uuid4()
            judge.active_artifact_set_id = artifact.artifact_set_id
        session.add(artifact)
    # 沒有對話的舊腳本：學生端看不到
    session.add(
        _artifact(
            db=session,
            teaching_class_id=own_class.id,
            status=TeacherJudgeScriptStatus.approved,
            name="沒有對話的舊腳本",
        )
    )
    session.commit()

    assignments = list_student_ai_assignments(
        session,
        user_id=student_id,
        class_id=own_class.id,
    )

    assert len(assignments) == 1
    assignment = assignments[0]
    assert assignment.title == "Linux 權限任務"
    assert assignment.teaching_class_name == "Linux A 班"
    assert assignment.items[0].title == "設定檔案權限"
    assert assignment.items[0].detectable == "auto"
    assert not hasattr(assignment.items[0], "detection_method")
    assert not hasattr(assignment.items[0], "check_steps")


def test_student_can_toggle_each_task_item_without_starting_ai_check() -> None:
    session = _session()
    teacher_id = uuid.uuid4()
    student_id = uuid.uuid4()
    teaching_class = TeachingClass(
        name="Linux Toggle",
        code="linux-toggle",
        term="2026-1",
        owner_id=teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    judge = _judge(
        session, teaching_class_id=teaching_class.id, title="Linux completion toggle"
    )
    artifact = _artifact(
        db=session,
        teaching_class_id=teaching_class.id,
        status=TeacherJudgeScriptStatus.approved,
        name="Linux completion toggle",
        session_id=judge.id,
    )
    artifact.rubric_snapshot_json["items"].append(
        {
            "id": "resources",
            "title": "Check system resources",
            "description": "Inspect RAM and CPU information.",
            "detectable": "auto",
        }
    )
    session.add(teaching_class)
    session.add(artifact)
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student_id))
    session.commit()

    first_item = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id="permissions",
        completed=True,
    )

    assert first_item.completed is False
    assert first_item.completed_item_ids == ["permissions"]
    assert first_item.ready_at is None
    assert list_student_ai_assignments(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
    )[0].completion.completed_item_ids == ["permissions"]
    assert session.exec(select(TeacherJudgeScriptRun)).all() == []

    all_completed = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id="resources",
        completed=True,
    )

    assert all_completed.completed is True
    assert all_completed.completed_item_ids == ["permissions", "resources"]
    assert all_completed.ready_at is not None

    first_item_unchecked = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id="permissions",
        completed=False,
    )

    assert first_item_unchecked.completed is False
    assert first_item_unchecked.completed_item_ids == ["resources"]
    assert first_item_unchecked.ready_at is None
    assert (
        list_student_ai_assignments(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
        )[0].completion.completed
        is False
    )
    assert session.exec(select(TeacherJudgeScriptRun)).all() == []


def test_student_can_toggle_the_whole_weekly_assignment() -> None:
    session = _session()
    student_id = uuid.uuid4()
    teacher_id = uuid.uuid4()
    teaching_class = TeachingClass(
        name="Linux Weekly",
        code="linux-weekly",
        term="2026-1",
        owner_id=teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    judge = _judge(
        session, teaching_class_id=teaching_class.id, title="Weekly Linux assignment"
    )
    artifact = _artifact(
        db=session,
        teaching_class_id=teaching_class.id,
        status=TeacherJudgeScriptStatus.approved,
        name="Weekly Linux assignment",
        session_id=judge.id,
    )
    artifact.rubric_snapshot_json["items"].append(
        {
            "id": "resources",
            "title": "Check system resources",
            "description": "Inspect RAM and CPU information.",
            "detectable": "auto",
        }
    )
    session.add_all(
        [
            teaching_class,
            artifact,
            TeachingClassStudent(class_id=teaching_class.id, user_id=student_id),
        ]
    )
    session.commit()

    completed = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id=None,
        completed=True,
    )

    assert completed.completed is True
    assert completed.completed_item_ids == ["permissions", "resources"]
    assert completed.ready_at is not None

    reopened = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id=None,
        completed=False,
    )

    assert reopened.completed is False
    assert reopened.completed_item_ids == []
    assert reopened.ready_at is None


def test_student_can_view_one_uploaded_pdf_for_multiple_checkpoints(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session()
    teacher_id = uuid.uuid4()
    student_id = uuid.uuid4()
    teaching_class = TeachingClass(
        name="Linux A 班",
        code="linux-pdf",
        term="2026-1",
        owner_id=teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    source_file = TeacherJudgeFile(
        teaching_class_id=teaching_class.id,
        uploaded_by=teacher_id,
        original_filename="linux-homework.pdf",
        file_hash="a" * 64,
        template_key="linux",
        source_type="uploaded",
        display_name="Linux 作業說明",
    )
    judge = _judge(session, teaching_class_id=teaching_class.id, title="Linux 權限任務")
    artifact = _artifact(
        db=session,
        teaching_class_id=teaching_class.id,
        status=TeacherJudgeScriptStatus.approved,
        name="Linux 權限任務",
        session_id=judge.id,
    )
    artifact.source_file_id = source_file.id
    artifact.rubric_snapshot_json["items"].append(
        {
            "id": "owner",
            "title": "確認檔案擁有者",
            "description": "依照 PDF 完成第二個檢查點。",
            "detectable": "auto",
        }
    )
    session.add(teaching_class)
    session.add(source_file)
    session.add(artifact)
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student_id))
    session.commit()

    monkeypatch.setattr(ai_assignment_service.file_service, "DATA_ROOT", tmp_path)
    expected_path = tmp_path / f"{source_file.id}.pdf"
    expected_path.write_bytes(b"%PDF-1.4 test")

    assignments = list_student_ai_assignments(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
    )

    assert len(assignments) == 1
    assert len(assignments[0].items) == 2
    assert assignments[0].source_document is not None
    assert assignments[0].source_document.filename == "linux-homework.pdf"
    assert assignments[0].source_document.display_name == "Linux 作業說明"

    document_path, filename = (
        ai_assignment_service.get_student_ai_assignment_source_document(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            assignment_id=judge.id,
        )
    )
    assert document_path == expected_path
    assert filename == "linux-homework.pdf"

    with pytest.raises(NotFoundError) as exc_info:
        ai_assignment_service.get_student_ai_assignment_source_document(
            session,
            user_id=uuid.uuid4(),
            class_id=teaching_class.id,
            assignment_id=judge.id,
        )
    assert exc_info.value.status_code == 404


def test_student_assignment_includes_only_safe_latest_ai_feedback() -> None:
    session = _session()
    teacher_id = uuid.uuid4()
    student_id = uuid.uuid4()
    teaching_class = TeachingClass(
        name="Linux A 班",
        code="linux-a",
        term="2026-1",
        owner_id=teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    session.add(teaching_class)
    session.commit()
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student_id))
    judge = _judge(session, teaching_class_id=teaching_class.id, title="Linux 權限任務")
    artifact = _artifact(
        db=session,
        teaching_class_id=teaching_class.id,
        status=TeacherJudgeScriptStatus.approved,
        name="Linux 權限任務",
        session_id=judge.id,
    )
    session.add(artifact)
    session.commit()
    session.refresh(artifact)
    session.add(
        TeacherJudgeScriptRun(
            artifact_id=artifact.id,
            target_scope=TeacherJudgeScriptRunTargetScope.manual,
            status=TeacherJudgeScriptRunStatus.completed,
            started_by=student_id,
            target_snapshot_json={
                "script": {"secret": "must-not-leak"},
                "requested_item_id": "permissions",
            },
            target_results_json={
                "targets": [
                    {
                        "stdout": "internal output must not leak",
                        "ai_judgement": {
                            "status": "completed",
                            "score": 4,
                            "max_score": 5,
                            "summary": "權限設定正確，說明可以再完整一點。",
                            "item_judgements": [
                                {
                                    "item_id": "permissions",
                                    "title": "設定檔案權限",
                                    "status": "passed",
                                    "score": 1,
                                    "max_score": 1,
                                    "comment": "chmod 結果符合要求。",
                                    "evidence_refs": ["secret-command-output"],
                                }
                            ],
                        },
                    }
                ]
            },
        )
    )
    session.commit()

    assignments = list_student_ai_assignments(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
    )

    check = assignments[0].latest_check
    assert check is not None
    assert check.status == "completed"
    assert check.score == 4
    assert check.summary == "權限設定正確，說明可以再完整一點。"
    assert check.items[0].comment == "chmod 結果符合要求。"
    checkpoint_check = assignments[0].checkpoint_checks["permissions"]
    assert checkpoint_check.score == 1
    assert checkpoint_check.max_score == 1
    assert [item.item_id for item in checkpoint_check.items] == ["permissions"]
    assert not hasattr(check, "target_snapshot_json")
    assert not hasattr(check.items[0], "evidence_refs")


def test_student_script_result_projection_uses_checks_and_coverage() -> None:
    teaching_class_id = uuid.uuid4()
    student_id = uuid.uuid4()
    artifact = _artifact(
        teaching_class_id=teaching_class_id,
        status=TeacherJudgeScriptStatus.approved,
        name="Linux 權限任務",
    )
    artifact.policy_check_result_json = {
        "coverage": {
            "mappings": [
                {
                    "check_id": "permissions.command",
                    "rubric_item_ids": ["permissions"],
                }
            ]
        }
    }
    run = TeacherJudgeScriptRun(
        artifact_id=artifact.id,
        status=TeacherJudgeScriptRunStatus.completed,
        target_results_json={
            "schema_version": "teacher_judge_run_results.v2",
            "targets": [
                {
                    "user": {"id": str(student_id)},
                    "stdout_excerpt": "must not be returned",
                    "parsed_result": {
                        "summary": "腳本完成收集。",
                        "checks": [
                            {
                                "id": "permissions.command",
                                "title": "收集檔案權限",
                                "status": "pass",
                                "evidence": "chmod 結果符合要求。",
                                "raw": "secret command output",
                            }
                        ],
                        "errors": [],
                    },
                }
            ],
        },
    )

    check = ai_assignment_service._check_to_student(
        run,
        artifact=artifact,
        item_id="permissions",
        user_id=student_id,
    )

    assert check.score is None
    assert check.max_score is None
    assert check.summary == "腳本完成收集。"
    assert check.items[0].item_id == "permissions"
    assert check.items[0].status == "pass"
    assert check.items[0].comment == "chmod 結果符合要求。"
    assert "secret command output" not in check.items[0].comment


def test_student_projection_hides_technical_validation_error() -> None:
    """輸出驗證失敗的原始錯誤（pydantic validation errors）只給老師看，學生看到一句說明。"""
    student_id = uuid.uuid4()
    raw_error = (
        "4 validation errors for ManagedScriptResult\n"
        "checks.0.raw\n"
        "  Input should be a valid string"
    )
    # 舊資料相容路徑：學生自己發起、只有一個沒帶 user 快照的 target
    run = TeacherJudgeScriptRun(
        status=TeacherJudgeScriptRunStatus.completed,
        started_by=student_id,
        target_results_json={
            "schema_version": "teacher_judge_run_results.v2",
            "targets": [
                {
                    "status": "failed",
                    "reason_code": "invalid_json",
                    "validation": {"valid": False, "error": raw_error},
                    "parsed_result": None,
                }
            ],
        },
    )

    check = ai_assignment_service._check_to_student(run, user_id=student_id)

    assert "validation error" not in check.error
    assert "ManagedScriptResult" not in check.error
    assert check.error == t("course.ai_check_incomplete")


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        pytest.param(
            {
                "status": "completed",
                "validation": {"valid": True},
                "parsed_result": {
                    "checks": [
                        {
                            "id": "service",
                            "title": "服務",
                            "status": "unknown",
                            "evidence": "找不到檔案",
                        }
                    ],
                    "errors": ["b.s1: path_not_found"],
                },
            },
            False,
            id="completed-valid-with-script-errors",
        ),
        pytest.param(
            {
                "status": "failed",
                "validation": {"valid": True},
                "parsed_result": {
                    "checks": [
                        {
                            "id": "service",
                            "title": "服務",
                            "status": "unknown",
                            "evidence": "部分證據",
                        }
                    ]
                },
            },
            True,
            id="failed-with-partial-evidence",
        ),
        pytest.param(
            {
                "status": "completed",
                "validation": {"valid": False},
                "parsed_result": {
                    "checks": [
                        {
                            "id": "service",
                            "title": "服務",
                            "status": "unknown",
                            "evidence": "部分證據",
                        }
                    ]
                },
            },
            True,
            id="completed-invalid-validation",
        ),
    ],
)
def test_student_projection_marks_execution_failed_only_without_verdict(
    target: dict, expected: bool
) -> None:
    """執行成功時腳本的 errors 只是 error 文字，不是執行失敗；只有沒有有效判定的
    target 才標 execution_failed，學生端才不會把等老師確認誤顯示成環境異常。"""
    run = TeacherJudgeScriptRun(status=TeacherJudgeScriptRunStatus.completed)

    check = ai_assignment_service._check_to_student(
        run, user_id=uuid.uuid4(), target=target
    )

    assert check.execution_failed is expected
    if not expected:
        assert check.error == "b.s1: path_not_found"
        assert check.items[0].status == "unknown"


def test_student_projection_hides_validation_error_in_legacy_judgement_summary() -> (
    None
):
    """舊資料（results v1）的 skipped AI 判讀把驗證錯誤寫進 summary；前端優先顯示 summary，
    不可原樣回給學生。"""
    raw_error = (
        "4 validation errors for ManagedScriptResult\n"
        "checks.0.raw\n"
        "  Input should be a valid string [type=string_type, input_value={}, input_type=dict]"
    )
    student_id = uuid.uuid4()
    # 舊資料相容路徑：學生自己發起、只有一個沒帶 user 快照的 target
    run = TeacherJudgeScriptRun(
        status=TeacherJudgeScriptRunStatus.completed,
        started_by=student_id,
        target_results_json={
            "schema_version": "teacher_judge_run_results.v1",
            "targets": [
                {
                    "status": "failed",
                    "reason_code": "invalid_json",
                    "validation": {"valid": False, "error": raw_error},
                    "parsed_result": None,
                    "ai_judgement": {
                        "status": "skipped",
                        "summary": raw_error,
                        "score": None,
                        "max_score": None,
                        "item_judgements": [],
                    },
                }
            ],
        },
    )

    check = ai_assignment_service._check_to_student(run, user_id=student_id)

    assert check.summary == ""
    assert check.error == t("course.ai_check_incomplete")
    assert all("ManagedScriptResult" not in item.comment for item in check.items)


def test_student_projection_uses_own_batch_target_and_teacher_review() -> None:
    teaching_class_id = uuid.uuid4()
    student_id = uuid.uuid4()
    other_student_id = uuid.uuid4()
    artifact = _artifact(
        teaching_class_id=teaching_class_id,
        status=TeacherJudgeScriptStatus.approved,
        name="人工核查任務",
    )
    run = TeacherJudgeScriptRun(
        artifact_id=artifact.id,
        status=TeacherJudgeScriptRunStatus.completed,
        target_results_json={
            "targets": [
                {
                    "vmid": 101,
                    "user": {"user_id": str(other_student_id)},
                    "parsed_result": {
                        "checks": [
                            {
                                "id": "log",
                                "title": "日誌",
                                "status": "unknown",
                                "evidence": "其他人的資料",
                            }
                        ]
                    },
                    "teacher_review": {
                        "feedback": "其他人的回饋",
                        "decisions": {"log": "fail"},
                    },
                },
                {
                    "vmid": 102,
                    "user": {"user_id": str(student_id)},
                    "parsed_result": {
                        "summary": "已收集",
                        "checks": [
                            {
                                "id": "log",
                                "title": "日誌",
                                "status": "unknown",
                                "evidence": "自己的摘要",
                                "raw": "private raw",
                            }
                        ],
                    },
                    "teacher_review": {
                        "feedback": "請補上例外處理",
                        "decisions": {"log": "pass"},
                    },
                },
            ]
        },
    )

    check = ai_assignment_service._check_to_student(
        run,
        artifact=artifact,
        user_id=student_id,
    )

    assert check.teacher_feedback == "請補上例外處理"
    assert check.items[0].status == "pass"
    assert check.items[0].comment == "自己的摘要"
    assert "其他人的" not in str(check.model_dump())
    assert "private raw" not in str(check.model_dump())


# ── 一週一個對話：多機器、重新製作都還是同一份作業 ─────────────────────────


def _class_with_student(
    session: Session,
) -> tuple[uuid.UUID, TeachingClass]:
    student_id = uuid.uuid4()
    teacher_id = uuid.uuid4()
    teaching_class = TeachingClass(
        name="網站部署",
        code="web-deploy",
        term="2026-1",
        owner_id=teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    session.add_all(
        [
            teaching_class,
            TeachingClassStudent(class_id=teaching_class.id, user_id=student_id),
        ]
    )
    session.commit()
    return student_id, teaching_class


def _machine_script(
    *,
    db: Session | None = None,
    teaching_class_id: uuid.UUID,
    session_id: uuid.UUID,
    set_id: uuid.UUID,
    node: str,
    item_id: str,
    version: int = 1,
    status: TeacherJudgeScriptStatus = TeacherJudgeScriptStatus.approved,
    created_at: datetime | None = None,
) -> TeacherJudgeScriptArtifact:
    artifact = TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class_id,
        session_id=session_id,
        artifact_set_id=set_id,
        target_node_key=node,
        name=f"網站部署 · {node}",
        template_key="linux",
        rubric_snapshot_json={
            "items": [{"id": item_id, "title": item_id, "detectable": "auto"}]
        },
        script_content="print('{}')",
        status=status,
        version=version,
    )
    if created_at is not None:
        artifact.created_at = created_at
    if (
        db is not None
        and session_id is not None
        and artifact.status == TeacherJudgeScriptStatus.approved
    ):
        workspace = db.get(TeacherJudgeSession, session_id)
        artifact.artifact_set_id = artifact.artifact_set_id or uuid.uuid4()
        artifact.target_node_key = artifact.target_node_key or "web"
        workspace.active_artifact_set_id = artifact.artifact_set_id
        db.add(workspace)
    return artifact


def _student_run(
    artifact: TeacherJudgeScriptArtifact,
    student_id: uuid.UUID,
    checks: list[dict] | None,
    *,
    created_at: datetime | None = None,
) -> TeacherJudgeScriptRun:
    parsed = {"summary": "", "checks": checks} if checks is not None else None
    run = TeacherJudgeScriptRun(
        artifact_id=artifact.id,
        status=TeacherJudgeScriptRunStatus.completed,
        target_results_json={
            "targets": [{"user": {"id": str(student_id)}, "parsed_result": parsed}]
        },
    )
    if created_at is not None:
        run.created_at = created_at
    return run


def test_published_week_without_title_hides_the_ai_assignment() -> None:
    """已發布但主題空白的週次學生看不到：作業、單筆查詢與完成回報都不開放。"""
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    session.add(
        _machine_script(
            db=session,
            teaching_class_id=teaching_class.id,
            session_id=judge.id,
            set_id=uuid.uuid4(),
            node="web",
            item_id="service",
        )
    )
    session.commit()
    week = session.get(TeachingClassWeek, judge.teaching_class_week_id)
    assert week is not None
    week.title = ""
    session.add(week)
    session.commit()

    assert (
        list_student_ai_assignments(
            session, user_id=student_id, class_id=teaching_class.id
        )
        == []
    )
    assert (
        weekly_task_service.list_student_weekly_tasks(
            session, user_id=student_id, class_id=teaching_class.id
        )
        == []
    )
    with pytest.raises(NotFoundError):
        ai_assignment_service.get_student_ai_assignment(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            assignment_id=judge.id,
        )
    with pytest.raises(NotFoundError):
        ai_assignment_service.update_student_completion(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            assignment_id=judge.id,
            item_id=None,
            completed=True,
        )


def test_every_machine_of_the_week_shows_up_as_one_assignment() -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(
        session, teaching_class_id=teaching_class.id, title="第 3 週：網站部署"
    )
    set_id = uuid.uuid4()
    # 建立順序與建立時間都讓 db 排在 web 前面，但 sort_order 是 web（0）在 db（1）前：
    # 只有依機器順序排序，檢查點才會是 web、db。
    db_script = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=set_id,
        node="db",
        item_id="database",
        created_at=datetime(2026, 9, 1, tzinfo=UTC),
    )
    web_script = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=set_id,
        node="web",
        item_id="service",
        created_at=datetime(2026, 9, 2, tzinfo=UTC),
    )
    session.add_all(
        [
            TeachingClassMachineNode(
                class_id=teaching_class.id,
                node_key="db",
                name="資料庫",
                role="db",
                resource_type="lxc",
                cpu=1,
                memory_mb=1024,
                disk_gb=10,
                sort_order=1,
            ),
            TeachingClassMachineNode(
                class_id=teaching_class.id,
                node_key="web",
                name="網站",
                role="web",
                resource_type="lxc",
                cpu=1,
                memory_mb=1024,
                disk_gb=10,
                sort_order=0,
            ),
            db_script,
            web_script,
        ]
    )
    session.commit()

    assignments = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )

    assert len(assignments) == 1
    assert assignments[0].id == judge.id
    assert assignments[0].title == "第 3 週：網站部署"
    assert [(item.id, item.machine_node_key) for item in assignments[0].items] == [
        ("service", "web"),
        ("database", "db"),
    ]


def test_completion_survives_rebuild_but_old_results_stay_historical() -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    set_id = uuid.uuid4()
    first = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=set_id,
        node="web",
        item_id="service",
    )
    session.add(first)
    session.commit()
    ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id="service",
        completed=True,
    )
    session.add(_student_run(first, student_id, [{"id": "service", "status": "pass"}]))
    session.commit()

    # 老師重新製作：舊版封存、新版核准，學生回報與舊結果都還在
    first.status = TeacherJudgeScriptStatus.archived
    rebuilt = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=set_id,
        node="web",
        item_id="service",
        version=2,
    )
    session.add_all([first, rebuilt])
    session.commit()

    assignment = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )[0]
    assert assignment.version == 2
    assert assignment.completion.completed_item_ids == ["service"]
    assert assignment.checkpoint_checks == {}
    assert assignment.latest_check is None
    assert session.exec(select(TeacherJudgeScriptRun)).first() is not None
    submissions = session.exec(select(TeacherJudgeStudentSubmission)).all()
    assert [row.session_id for row in submissions] == [judge.id]


def test_an_environment_failure_keeps_the_last_real_verdict() -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    script = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=uuid.uuid4(),
        node="web",
        item_id="service",
    )
    session.add(script)
    session.commit()
    # 寫入順序刻意和新到舊、舊到新都不同：先建修正後的 pass，再建最新
    # 的無判定，最後才建最初的 fail。建立時間明確分開，只有依新舊排序，
    # 檢查點才會保留修正後的 pass、latest_check 才會是最新那筆。
    session.add(
        _student_run(
            script,
            student_id,
            [{"id": "service", "status": "pass"}],
            created_at=datetime(2026, 9, 2, tzinfo=UTC),
        )
    )
    session.commit()
    newest = _student_run(
        script,
        student_id,
        None,
        created_at=datetime(2026, 9, 3, tzinfo=UTC),
    )
    session.add(newest)
    session.commit()
    session.add(
        _student_run(
            script,
            student_id,
            [{"id": "service", "status": "fail"}],
            created_at=datetime(2026, 9, 1, tzinfo=UTC),
        )
    )
    session.commit()

    assignment = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )[0]
    assert assignment.checkpoint_checks["service"].items[0].status == "pass"
    # latest_check 是最新那筆（沒有逐項判定），而不是最早或修正後的那筆
    assert assignment.latest_check is not None
    assert assignment.latest_check.run_id == newest.id
    assert assignment.latest_check.submitted_at == newest.created_at
    assert assignment.latest_check.items == []


@pytest.mark.parametrize(
    "script_status",
    [
        None,
        TeacherJudgeScriptStatus.draft,
        TeacherJudgeScriptStatus.reviewed,
        TeacherJudgeScriptStatus.review_failed,
        TeacherJudgeScriptStatus.archived,
    ],
)
def test_students_only_see_tasks_after_scripts_are_approved(
    script_status: TeacherJudgeScriptStatus | None,
) -> None:
    """發布週次不公開仍在設定的任務；製作並核准後才提供任務、PDF 與回報入口。"""
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    week = TeachingClassWeek(
        class_id=teaching_class.id,
        slot_id=any_slot_id(session, teaching_class.id),
        week_number=3,
        session_date=date(2026, 9, 15),
        title="網站部署",
        status="draft",
    )
    checklist = TeacherJudgeFile(
        teaching_class_id=teaching_class.id,
        uploaded_by=teaching_class.owner_id,
        original_filename="week3.pdf",
        file_hash="b" * 64,
        template_key="linux",
        source_type="uploaded",
        display_name="第 3 週檢查表",
        analysis_json={
            "summary": "把網站架起來。",
            "items": [
                {"id": "service", "title": "服務啟動", "detectable": "auto"},
                {"id": "database", "title": "資料庫連線", "detectable": "auto"},
            ],
        },
    )
    student = User(
        id=student_id,
        email="student@example.edu",
        role=UserRole.student,
        hashed_password="x",
    )
    session.add_all([week, checklist, student])
    session.flush()
    judge = TeacherJudgeSession(
        teaching_class_id=teaching_class.id,
        title="第 3 週",
        teaching_class_week_id=week.id,
        selected_file_id=checklist.id,
    )
    session.add(judge)
    session.commit()
    script = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=uuid.uuid4(),
        node="web",
        item_id="service",
        status=script_status or TeacherJudgeScriptStatus.draft,
    )
    script.source_file_id = checklist.id
    script.rubric_snapshot_json = checklist.analysis_json
    if script_status is not None:
        # 讓未核准的腳本也成為生效組的一員，隱藏的原因只剩腳本狀態本身。
        judge.active_artifact_set_id = script.artifact_set_id
        session.add(judge)
        session.add(script)
        session.commit()

    # 週次還是草稿：不外流給學生
    assert (
        list_student_ai_assignments(session, user_id=student_id, class_id=teaching_class.id) == []
    )

    week.status = "published"
    session.add(week)
    session.commit()

    # 已發布週次仍可看課程內容，但不能從每週內容的 fallback 取得 AI 草稿。
    assert (
        list_student_ai_assignments(session, user_id=student_id, class_id=teaching_class.id) == []
    )
    [student_week] = weekly_task_service.list_student_weekly_tasks(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
    )
    assert student_week.title == "網站部署"
    assert student_week.checkpoints == []
    assert student_week.source_documents == []
    assert ai_assignment_service.session_progress(session, judge)["items"]

    with pytest.raises(NotFoundError):
        ai_assignment_service.get_student_ai_assignment(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            assignment_id=judge.id,
        )
    with pytest.raises(NotFoundError):
        ai_assignment_service.get_student_ai_assignment_source_document(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            assignment_id=judge.id,
        )
    with pytest.raises(NotFoundError):
        ai_assignment_service.update_student_completion(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            assignment_id=judge.id,
            item_id=None,
            completed=True,
        )
    assert session.exec(select(TeacherJudgeStudentSubmission)).all() == []

    script.status = TeacherJudgeScriptStatus.approved
    judge.active_artifact_set_id = script.artifact_set_id
    session.add(judge)
    session.add(script)
    session.commit()
    [assignment] = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )
    assert assignment.id == judge.id
    assert assignment.check_available is True
    assert assignment.summary == "把網站架起來。"
    assert [item.id for item in assignment.items] == ["service", "database"]
    assert assignment.source_document is not None
    [student_week] = weekly_task_service.list_student_weekly_tasks(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
    )
    assert [item.id for item in student_week.checkpoints] == ["service", "database"]
    [document] = student_week.source_documents
    assert document.assignment_id == assignment.id
    assert document.filename == "week3.pdf"
    assert document.display_name == "第 3 週檢查表"

    ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id=None,
        completed=True,
    )
    progress = ai_assignment_service.session_progress(session, judge)
    assert [item["id"] for item in progress["items"]] == ["service", "database"]
    [row] = progress["students"]
    assert row["completed_item_ids"] == ["service", "database"]
    assert row["ready_at"] is not None


def test_editing_a_checklist_keeps_only_the_approved_snapshot_visible() -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    approved = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=uuid.uuid4(),
        node="web",
        item_id="published-service",
    )
    draft_file = TeacherJudgeFile(
        teaching_class_id=teaching_class.id,
        uploaded_by=teaching_class.owner_id,
        file_hash="d" * 64,
        source_type="created",
        template_key="linux",
        analysis_json={"items": [{"id": "secret-draft", "title": "尚未完成的任務"}]},
    )
    session.add_all([approved, draft_file])
    session.flush()
    judge.selected_file_id = draft_file.id
    session.add(judge)
    session.add(
        _machine_script(
            db=session,
            teaching_class_id=teaching_class.id,
            session_id=judge.id,
            set_id=uuid.uuid4(),
            node="web",
            item_id="secret-draft",
            status=TeacherJudgeScriptStatus.reviewed,
        )
    )
    session.commit()

    [assignment] = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )
    assert [item.id for item in assignment.items] == ["published-service"]
    [student_week] = weekly_task_service.list_student_weekly_tasks(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
    )
    assert [item.id for item in student_week.checkpoints] == ["published-service"]


def test_teacher_reply_is_per_week_overwritten_and_optional() -> None:
    """回覆對的是「這位學生的這一週」：再回覆覆蓋前一則，學生只看到最新的；空白＝不回覆。"""
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    session.add(
        User(
            id=student_id,
            email="s@example.edu",
            role=UserRole.student,
            hashed_password="x",
        )
    )
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    session.add(
        _machine_script(
            db=session,
            teaching_class_id=teaching_class.id,
            session_id=judge.id,
            set_id=uuid.uuid4(),
            node="web",
            item_id="service",
        )
    )
    session.commit()

    # 老師可以不回覆
    [assignment] = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )
    assert assignment.teacher_reply == ""
    assert assignment.teacher_reply_at is None

    first = ai_assignment_service.save_student_reply(
        session,
        judge,
        student_id=student_id,
        feedback="  服務有起來了  ",
        teacher_id=None,
    )
    assert first["teacher_reply"] == "服務有起來了"
    second = ai_assignment_service.save_student_reply(
        session,
        judge,
        student_id=student_id,
        feedback="記得補上日誌設定",
        teacher_id=None,
    )
    assert second["teacher_reply"] == "記得補上日誌設定"

    [assignment] = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )
    assert assignment.teacher_reply == "記得補上日誌設定"
    assert assignment.teacher_reply_at is not None
    [row] = ai_assignment_service.session_progress(session, judge)["students"]
    assert row["teacher_reply"] == "記得補上日誌設定"
    [week] = weekly_task_service.list_student_weekly_tasks(
        session, user_id=student_id, class_id=teaching_class.id
    )
    assert week.teacher_reply == "記得補上日誌設定"

    # 清空＝收回回覆
    cleared = ai_assignment_service.save_student_reply(
        session,
        judge,
        student_id=student_id,
        feedback="   ",
        teacher_id=None,
    )
    assert cleared == {
        "user_id": str(student_id),
        "teacher_reply": "",
        "teacher_reply_at": None,
    }
    [assignment] = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )
    assert assignment.teacher_reply == ""

    # 不在這個班的學生不能回覆
    with pytest.raises(NotFoundError):
        ai_assignment_service.save_student_reply(
            session,
            judge,
            student_id=uuid.uuid4(),
            feedback="hi",
            teacher_id=None,
        )


def test_incomplete_check_prefix_follows_request_language() -> None:
    artifact = _artifact(
        teaching_class_id=uuid.uuid4(),
        status=TeacherJudgeScriptStatus.approved,
        name="不完整檢查",
    )
    artifact.policy_check_result_json = {
        "coverage": {
            "mappings": [
                {
                    "check_id": "perm.one",
                    "rubric_item_ids": ["permissions"],
                },
                {
                    "check_id": "perm.two",
                    "rubric_item_ids": ["permissions"],
                },
            ]
        }
    }
    target = {
        "parsed_result": {
            "checks": [
                {
                    "id": "perm.one",
                    "title": "權限",
                    "status": "pass",
                    "evidence": "第一步通過。",
                }
            ]
        }
    }
    set_request_context(RequestContext(language="en"))
    try:
        [item] = ai_assignment_service._script_checks(
            target, artifact=artifact, item_id="permissions"
        )
    finally:
        set_request_context(RequestContext())
    assert item.comment.startswith(
        translate("course.ai_check_incomplete_partial", "en")
    )
    assert "第一步通過。" in item.comment
    assert "檢查結果不完整" not in item.comment
    # 三語都有對應 key，且彼此不同
    assert translate("course.ai_check_incomplete_partial", "zh-TW") != translate(
        "course.ai_check_incomplete_partial", "en"
    )
    assert translate("course.ai_check_incomplete_partial", "ja") != translate(
        "course.ai_check_incomplete_partial", "en"
    )


def test_student_runs_only_use_own_target_records() -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    other_id = uuid.uuid4()
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    script = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=uuid.uuid4(),
        node="web",
        item_id="service",
    )
    session.add(script)
    session.commit()
    # 真實寫入端把班級名單列的 id 寫進 student_id，使用者 id 只在
    # metadata_json["user"]["id"]；兩種 id 刻意用不同數值。
    own_enrollment = session.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == teaching_class.id,
            TeachingClassStudent.user_id == student_id,
        )
    ).first()
    assert own_enrollment is not None
    other_enrollment = TeachingClassStudent(
        class_id=teaching_class.id, user_id=other_id
    )
    session.add(other_enrollment)
    session.flush()

    def _target_row(run_id, enrollment_id, owner_id, status, evidence):
        return TeacherJudgeRunTarget(
            run_id=run_id,
            target_key=f"student:{enrollment_id}:node:web",
            student_id=str(enrollment_id),
            vmid=101,
            node_key="web",
            status="completed",
            metadata_json={
                "user": {
                    "id": str(owner_id),
                    "email": "student@example.edu",
                    "full_name": "學生",
                }
            },
            result_json={
                "parsed_result": {
                    "checks": [
                        {
                            "id": "service",
                            "status": status,
                            "evidence": evidence,
                        }
                    ]
                }
            },
        )

    own_run = TeacherJudgeScriptRun(
        artifact_id=script.id, status=TeacherJudgeScriptRunStatus.completed
    )
    other_run = TeacherJudgeScriptRun(
        artifact_id=script.id, status=TeacherJudgeScriptRunStatus.completed
    )
    session.add_all([own_run, other_run])
    session.flush()
    session.add_all(
        [
            _target_row(own_run.id, own_enrollment.id, student_id, "pass", "自己的證據"),
            _target_row(own_run.id, other_enrollment.id, other_id, "fail", "別人的證據"),
            _target_row(other_run.id, other_enrollment.id, other_id, "fail", "只有別人的"),
        ]
    )
    session.commit()

    runs = ai_assignment_service._student_runs(
        session, artifact_ids=[script.id], user_id=student_id
    )
    assert [run.id for run in runs] == [own_run.id]
    [assignment] = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )
    assert assignment.checkpoint_checks["service"].items[0].status == "pass"
    assert assignment.checkpoint_checks["service"].items[0].comment == "自己的證據"
    assert "別人的證據" not in str(assignment.model_dump())


def _initialized_target_assignment(mode: str):
    """用寫入端的 ``initialize_targets`` 從快照建 target，再走學生清單。

    ``mode`` 決定快照裡的 ``student_id``：目前的名單列 id、已不存在的舊
    名單列 id、或不帶 ``student_id``。使用者 id 一律放在 ``user.id``。
    """
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    script = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=uuid.uuid4(),
        node="web",
        item_id="service",
    )
    session.add(script)
    session.commit()
    enrollment = session.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == teaching_class.id,
            TeachingClassStudent.user_id == student_id,
        )
    ).first()
    assert enrollment is not None
    if mode == "current_enrollment":
        student_id_value: str | None = str(enrollment.id)
    elif mode == "stale_enrollment":
        student_id_value = str(uuid.uuid4())
    elif mode == "no_student_id":
        student_id_value = None
    else:  # pragma: no cover - 測試參數寫錯
        raise AssertionError(mode)
    target: dict = {
        "vmid": 101,
        "node_key": "web",
        "status": "completed",
        "user": {
            "id": str(student_id),
            "email": "student@example.edu",
            "full_name": "學生",
        },
        "parsed_result": {
            "checks": [{"id": "service", "status": "pass", "evidence": "mine"}]
        },
    }
    if student_id_value is not None:
        target["student_id"] = student_id_value
    run = TeacherJudgeScriptRun(
        artifact_id=script.id,
        status=TeacherJudgeScriptRunStatus.completed,
        target_snapshot_json={"targets": [target]},
    )
    session.add(run)
    session.flush()
    initialize_targets(session, run)
    session.commit()
    return list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )[0]


def test_student_target_owner_condition_compiles_for_postgresql() -> None:
    """巢狀 JSON 路徑在 PostgreSQL 要編譯成 ``->>`` 取文字值，SQLite 測試驗不到。"""
    from sqlalchemy.dialects import postgresql

    user_id = uuid.uuid4()
    condition = ai_assignment_service._student_target_owner_condition(
        enrollment_ids=[str(uuid.uuid4())], user_id=user_id
    )
    compiled = " ".join(
        str(condition.compile(dialect=postgresql.dialect())).split()
    )
    assert "->" in compiled and "->>" in compiled
    assert "teacher_judge_run_targets.student_id" in compiled
    assert "teacher_judge_run_targets.metadata_json" in compiled


def test_student_sees_initialized_target_with_current_enrollment_id() -> None:
    assignment = _initialized_target_assignment("current_enrollment")
    assert assignment.checkpoint_checks["service"].items[0].status == "pass"
    assert assignment.checkpoint_checks["service"].items[0].comment == "mine"
    assert assignment.latest_check is not None


@pytest.mark.parametrize("mode", ["stale_enrollment", "no_student_id"])
def test_student_sees_initialized_target_by_user_id_when_enrollment_id_unusable(
    mode: str,
) -> None:
    """名單列 id 已變或 target 沒帶 student_id 時，仍靠 metadata_json 的 user.id 認出本人。"""
    assignment = _initialized_target_assignment(mode)
    assert assignment.checkpoint_checks["service"].items[0].status == "pass"
    assert assignment.checkpoint_checks["service"].items[0].comment == "mine"
    assert assignment.latest_check is not None


@pytest.mark.parametrize(
    "failure",
    [
        {"status": "failed"},
        {"status": "completed", "validation": {"valid": False}},
    ],
)
def test_failed_rerun_with_partial_checks_keeps_last_real_verdict(
    failure: dict,
) -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    script = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=uuid.uuid4(),
        node="web",
        item_id="service",
    )
    session.add(script)
    session.commit()
    session.add(_student_run(script, student_id, [{"id": "service", "status": "pass"}]))
    session.commit()
    rerun = _student_run(
        script,
        student_id,
        [{"id": "service", "status": "pass", "evidence": "部分輸出"}],
    )
    rerun.target_results_json["targets"][0].update(failure)
    session.add(rerun)
    session.commit()

    assignment = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )[0]
    assert assignment.checkpoint_checks["service"].items[0].status == "pass"


def test_published_week_with_blank_title_is_hidden_from_students() -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    week = session.get(TeachingClassWeek, judge.teaching_class_week_id)
    assert week is not None
    week.title = ""
    session.add(week)
    session.add(
        _machine_script(
            db=session,
            teaching_class_id=teaching_class.id,
            session_id=judge.id,
            set_id=uuid.uuid4(),
            node="web",
            item_id="service",
        )
    )
    session.commit()

    assert (
        list_student_ai_assignments(
            session, user_id=student_id, class_id=teaching_class.id
        )
        == []
    )
    assert (
        weekly_task_service.list_student_weekly_tasks(
            session, user_id=student_id, class_id=teaching_class.id
        )
        == []
    )
    with pytest.raises(NotFoundError):
        ai_assignment_service.get_student_ai_assignment(
            session,
            user_id=student_id,
            class_id=teaching_class.id,
            assignment_id=judge.id,
        )


def test_completion_insert_race_retries_onto_existing_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session()
    teacher_id = uuid.uuid4()
    student_id = uuid.uuid4()
    teaching_class = TeachingClass(
        name="Linux Race",
        code="linux-race",
        term="2026-1",
        owner_id=teacher_id,
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9),
        end_time=time(11),
        first_active_at=datetime(2026, 8, 1, tzinfo=UTC),
    )
    judge = _judge(
        session, teaching_class_id=teaching_class.id, title="Linux race"
    )
    artifact = _artifact(
        db=session,
        teaching_class_id=teaching_class.id,
        status=TeacherJudgeScriptStatus.approved,
        name="Linux race",
        session_id=judge.id,
    )
    artifact.rubric_snapshot_json["items"].append(
        {
            "id": "resources",
            "title": "Check system resources",
            "description": "Inspect RAM and CPU information.",
            "detectable": "auto",
        }
    )
    session.add_all(
        [
            teaching_class,
            artifact,
            TeachingClassStudent(class_id=teaching_class.id, user_id=student_id),
        ]
    )
    session.commit()
    # 另一個請求已經先建立好回報（只勾了第一項）
    competing = TeacherJudgeStudentSubmission(
        session_id=judge.id, student_id=student_id, updated_at=get_datetime_utc()
    )
    session.add(competing)
    session.flush()
    from app.models.teacher_judge_student_submission import (
        TeacherJudgeSubmissionItem,
    )

    session.add(
        TeacherJudgeSubmissionItem(submission_id=competing.id, item_id="permissions")
    )
    session.commit()

    original = ai_assignment_service._locked_student_submission
    calls = {"count": 0}

    def _hide_first_lookup(*args, **kwargs):
        calls["count"] += 1
        # 第一次鎖定查詢假裝還沒有，模擬兩個請求同時第一次勾選；
        # 重試時照實查到另一個請求建立好的回報。
        if calls["count"] == 1:
            return None
        return original(*args, **kwargs)

    monkeypatch.setattr(
        ai_assignment_service, "_locked_student_submission", _hide_first_lookup
    )
    result = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id="resources",
        completed=True,
    )
    assert result.completed is True
    assert result.completed_item_ids == ["permissions", "resources"]
    assert len(session.exec(select(TeacherJudgeStudentSubmission)).all()) == 1


def test_reply_insert_race_retries_onto_existing_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    session.add(
        User(
            id=student_id,
            email="s@example.edu",
            role=UserRole.student,
            hashed_password="x",
        )
    )
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    session.add(
        _machine_script(
            db=session,
            teaching_class_id=teaching_class.id,
            session_id=judge.id,
            set_id=uuid.uuid4(),
            node="web",
            item_id="service",
        )
    )
    session.add(
        TeacherJudgeStudentReply(
            session_id=judge.id, student_id=student_id, feedback="舊回覆"
        )
    )
    session.commit()

    original = ai_assignment_service._student_reply

    def _hide_existing(*args, **kwargs):
        if not _hide_existing.done:
            _hide_existing.done = True
            return None
        return original(*args, **kwargs)

    _hide_existing.done = False  # type: ignore[attr-defined]
    monkeypatch.setattr(ai_assignment_service, "_student_reply", _hide_existing)

    result = ai_assignment_service.save_student_reply(
        session,
        judge,
        student_id=student_id,
        feedback="新回覆",
        teacher_id=None,
    )
    assert result["teacher_reply"] == "新回覆"
    assert len(session.exec(select(TeacherJudgeStudentReply)).all()) == 1


def _two_item_assignment(session: Session, student_id: uuid.UUID, teaching_class):
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    artifact = _artifact(
        db=session,
        teaching_class_id=teaching_class.id,
        status=TeacherJudgeScriptStatus.approved,
        name="兩項作業",
        session_id=judge.id,
    )
    artifact.rubric_snapshot_json["items"].append(
        {
            "id": "resources",
            "title": "檢查系統資源",
            "description": "查看記憶體與 CPU 資訊。",
            "detectable": "auto",
        }
    )
    session.add(artifact)
    session.commit()
    return judge, artifact


def test_removed_item_makes_student_ready_without_new_write() -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    session.add(
        User(
            id=student_id,
            email="s@example.edu",
            role=UserRole.student,
            hashed_password="x",
        )
    )
    judge, artifact = _two_item_assignment(session, student_id, teaching_class)
    # 只勾第一項，ready_at 還沒設
    ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id="permissions",
        completed=True,
    )
    # 老師重新製作：只剩第一項
    artifact.rubric_snapshot_json = {
        **artifact.rubric_snapshot_json,
        "items": [
            item
            for item in artifact.rubric_snapshot_json["items"]
            if item["id"] == "permissions"
        ],
    }
    session.add(artifact)
    session.commit()

    [assignment] = list_student_ai_assignments(
        session, user_id=student_id, class_id=teaching_class.id
    )
    assert assignment.completion.completed is True
    assert assignment.completion.ready_at is not None
    [row] = ai_assignment_service.session_progress(session, judge)["students"]
    assert row["ready_at"] is not None


def test_added_item_resets_ready_at_when_student_completes_again() -> None:
    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    artifact = _artifact(
        db=session,
        teaching_class_id=teaching_class.id,
        status=TeacherJudgeScriptStatus.approved,
        name="新增項目作業",
        session_id=judge.id,
    )
    session.add(artifact)
    session.commit()
    first = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id=None,
        completed=True,
    )
    assert first.ready_at is not None
    # 老師重新製作後多了一項；學生補勾新項，這次才是重新全部完成
    artifact.rubric_snapshot_json = {
        **artifact.rubric_snapshot_json,
        "items": [
            *artifact.rubric_snapshot_json["items"],
            {
                "id": "resources",
                "title": "檢查系統資源",
                "description": "查看記憶體與 CPU 資訊。",
                "detectable": "auto",
            },
        ],
    }
    session.add(artifact)
    session.commit()
    second = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id="resources",
        completed=True,
    )
    assert second.completed is True
    assert second.ready_at is not None
    assert second.ready_at > first.ready_at


def test_student_list_prefetches_only_own_targets_once() -> None:
    """八個檢查點、十次失敗重跑、每跑五位同學的 target：

    本人的 target 只能用常數次查詢取回，同學的 target 列不應載入
    session。重跑都沒有有效判定時，檢查點要掃完所有 run 才能回填，
    這正是逐檢查點重查會放大查詢次數的情況。
    """
    from sqlalchemy import event
    from sqlalchemy.pool import StaticPool

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    session = Session(engine)
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    checkpoint_ids = [f"check-{index}" for index in range(1, 9)]
    set_id = uuid.uuid4()
    script = TeacherJudgeScriptArtifact(
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        artifact_set_id=set_id,
        target_node_key="web",
        name="網站部署 · web",
        template_key="linux",
        rubric_snapshot_json={
            "items": [
                {"id": checkpoint_id, "title": checkpoint_id, "detectable": "auto"}
                for checkpoint_id in checkpoint_ids
            ]
        },
        script_content="print('{}')",
        status=TeacherJudgeScriptStatus.approved,
    )
    judge.active_artifact_set_id = set_id
    session.add(judge)
    session.add(script)
    session.commit()

    classmates = [uuid.uuid4() for _ in range(5)]
    # 真實寫入端把班級名單列的 id 寫進 student_id，使用者 id 只在
    # metadata_json["user"]["id"]；兩種 id 刻意用不同數值。
    enrollment_by_user: dict[uuid.UUID, uuid.UUID] = {}
    own_enrollment = session.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == teaching_class.id,
            TeachingClassStudent.user_id == student_id,
        )
    ).first()
    assert own_enrollment is not None
    enrollment_by_user[student_id] = own_enrollment.id
    for classmate in classmates:
        enrollment = TeachingClassStudent(
            class_id=teaching_class.id, user_id=classmate
        )
        session.add(enrollment)
        session.flush()
        enrollment_by_user[classmate] = enrollment.id
    classmate_target_ids: list[uuid.UUID] = []
    own_target_ids: list[uuid.UUID] = []
    for run_index in range(10):
        run = TeacherJudgeScriptRun(
            artifact_id=script.id,
            status=TeacherJudgeScriptRunStatus.failed,
            created_at=datetime(2026, 9, 1 + run_index, tzinfo=UTC),
        )
        session.add(run)
        session.flush()
        for owner, vmid in [
            (student_id, 100 + run_index),
            *[(classmate, 200 + run_index * 10 + offset) for offset, classmate in enumerate(classmates)],
        ]:
            target = TeacherJudgeRunTarget(
                run_id=run.id,
                target_key=f"student:{enrollment_by_user[owner]}:run:{run_index}",
                student_id=str(enrollment_by_user[owner]),
                vmid=vmid,
                node_key="web",
                status="failed",
                metadata_json={
                    "user": {
                        "id": str(owner),
                        "email": "student@example.edu",
                        "full_name": "學生",
                    }
                },
                result_json={
                    "parsed_result": {
                        "checks": [
                            {
                                "id": checkpoint_id,
                                "status": "pass",
                                "evidence": (
                                    f"own-{run_index}-{checkpoint_id}"
                                    if owner == student_id
                                    else "classmate evidence"
                                ),
                            }
                            for checkpoint_id in checkpoint_ids
                        ]
                    }
                },
            )
            session.add(target)
            if owner == student_id:
                own_target_ids.append(target.id)
            else:
                classmate_target_ids.append(target.id)
    session.commit()
    teaching_class_id = teaching_class.id
    session.expunge_all()

    target_statements: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001, ANN202
        if "teacher_judge_run_targets" in statement:
            target_statements.append(statement)

    # identity_map 是弱引用：載入後沒人持有就回收。先用事件保留強引用，
    # 底下查 identity_map 才量得到這次清單真的載入了哪些 target。
    loaded_targets: list[TeacherJudgeRunTarget] = []

    def _capture_loaded(_session, instance):  # noqa: ANN001, ANN202
        if isinstance(instance, TeacherJudgeRunTarget):
            loaded_targets.append(instance)

    event.listen(engine, "before_cursor_execute", _record)
    event.listen(session, "loaded_as_persistent", _capture_loaded)
    try:
        [assignment] = list_student_ai_assignments(
            session, user_id=student_id, class_id=teaching_class_id
        )
    finally:
        event.remove(engine, "before_cursor_execute", _record)
        event.remove(session, "loaded_as_persistent", _capture_loaded)

    assert set(assignment.checkpoint_checks) == set(checkpoint_ids)
    # 找 run 的 id、取本人 target、舊資料 NOT EXISTS 共三句；
    # 不應隨 run 數與檢查點數增加（逐檢查點重查會是上百句）。
    assert len(target_statements) <= 3
    loaded_target_ids = {
        pk[0] if isinstance(pk, tuple) else pk
        for cls, pk, *_rest in session.identity_map
        if cls is TeacherJudgeRunTarget
    }
    assert set(own_target_ids) <= loaded_target_ids
    assert not (set(classmate_target_ids) & loaded_target_ids)
    assert "classmate evidence" not in str(assignment.model_dump())


def test_student_runs_legacy_query_uses_not_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """沒有 target 列的舊 run 用關聯 NOT EXISTS 判斷，不掃全平台 target 表。"""
    from sqlalchemy.dialects import postgresql

    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge = _judge(session, teaching_class_id=teaching_class.id, title="第 3 週")
    script = _machine_script(
        db=session,
        teaching_class_id=teaching_class.id,
        session_id=judge.id,
        set_id=uuid.uuid4(),
        node="web",
        item_id="service",
    )
    session.add(script)
    session.commit()
    run = _student_run(
        script, student_id, [{"id": "service", "status": "pass"}]
    )
    session.add(run)
    session.commit()

    statements: list[str] = []
    original_exec = session.exec

    def _capture(statement, *args, **kwargs):  # noqa: ANN001, ANN202
        statements.append(
            " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
        )
        return original_exec(statement, *args, **kwargs)

    monkeypatch.setattr(session, "exec", _capture)
    runs = ai_assignment_service._student_runs(
        session, artifact_ids=[script.id], user_id=student_id
    )
    assert [item.id for item in runs] == [run.id]
    # ~exists 編譯成 NOT (EXISTS (...))，語意就是關聯的 NOT EXISTS。
    assert any(
        "EXISTS" in statement and "NOT" in statement and "teacher_judge_run_targets" in statement
        for statement in statements
    ), statements
    assert not any(
        "NOT IN" in statement and "teacher_judge_run_targets" in statement
        for statement in statements
    )


def test_update_completion_locks_submission_before_reading_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """寫入路徑要先鎖回報列（帶 populate_existing），才讀已勾項目集合。"""
    from sqlalchemy.dialects import postgresql

    session = _session()
    student_id, teaching_class = _class_with_student(session)
    judge, _artifact = _two_item_assignment(session, student_id, teaching_class)
    session.add(
        TeacherJudgeStudentSubmission(
            session_id=judge.id, student_id=student_id, updated_at=get_datetime_utc()
        )
    )
    session.commit()

    captured: list[tuple[str, dict]] = []
    real_exec = Session.exec

    def _spy(self, statement, *args, **kwargs):  # noqa: ANN001, ANN202
        captured.append(
            (
                " ".join(
                    str(statement.compile(dialect=postgresql.dialect())).split()
                ),
                dict(getattr(statement, "_execution_options", {}) or {}),
            )
        )
        return real_exec(self, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "exec", _spy)
    result = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id="permissions",
        completed=True,
    )
    assert result.completed_item_ids == ["permissions"]

    locked = [
        (index, options)
        for index, (sql, options) in enumerate(captured)
        if "teacher_judge_student_submissions" in sql and "FOR UPDATE" in sql
    ]
    assert locked, "寫入路徑沒有鎖住回報列"
    locked_index, locked_options = locked[0]
    assert locked_options.get("populate_existing") is True
    # 鎖到的下一句讀項目集合，才是決定要保留哪些勾選的那次讀取。
    assert any(
        "teacher_judge_submission_items" in sql
        for sql, _options in captured[locked_index + 1 :]
    )


def test_update_completion_keeps_items_committed_before_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """另一個 session 在取得鎖之前先勾 resources，這邊勾 permissions 兩項都要在。"""
    from sqlalchemy.pool import StaticPool

    from app.models.teacher_judge_student_submission import (
        TeacherJudgeSubmissionItem,
    )

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    session = Session(engine)
    student_id, teaching_class = _class_with_student(session)
    judge, _artifact = _two_item_assignment(session, student_id, teaching_class)
    submission = TeacherJudgeStudentSubmission(
        session_id=judge.id, student_id=student_id, updated_at=get_datetime_utc()
    )
    session.add(submission)
    session.commit()
    submission_id = submission.id

    original = ai_assignment_service._locked_student_submission

    def _other_commits_first(*args, **kwargs):  # noqa: ANN001, ANN202
        with Session(engine) as other:
            other.add(
                TeacherJudgeSubmissionItem(
                    submission_id=submission_id, item_id="resources"
                )
            )
            other.commit()
        return original(*args, **kwargs)

    monkeypatch.setattr(
        ai_assignment_service, "_locked_student_submission", _other_commits_first
    )
    result = ai_assignment_service.update_student_completion(
        session,
        user_id=student_id,
        class_id=teaching_class.id,
        assignment_id=judge.id,
        item_id="permissions",
        completed=True,
    )
    assert result.completed_item_ids == ["permissions", "resources"]
    assert result.completed is True
