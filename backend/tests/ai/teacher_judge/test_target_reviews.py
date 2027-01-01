"""Teacher review persistence for managed-script target results."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.ai.teacher_judge.schemas import TeacherJudgeTargetReviewUpdate
from app.api.routes import teacher_judge_sessions
from app.models.teacher_judge_script_artifact import TeacherJudgeScriptArtifact
from app.models.teacher_judge_script_run import (
    TeacherJudgeScriptRun,
    TeacherJudgeScriptRunStatus,
)
from app.models.teacher_judge_session import TeacherJudgeSession
from tests.ai.teacher_judge.helpers import make_session


def _completed_run():
    db = make_session()
    class_id = uuid.uuid4()
    judge_session = TeacherJudgeSession(
        teaching_class_id=class_id,
        title="第 3 週任務",
    )
    db.add(judge_session)
    db.commit()
    db.refresh(judge_session)
    artifact = TeacherJudgeScriptArtifact(
        teaching_class_id=class_id,
        session_id=judge_session.id,
        name="n8n 檢查",
        template_key="n8n",
        script_content="print('{}')",
    )
    db.add(artifact)
    db.commit()
    db.refresh(artifact)
    run = TeacherJudgeScriptRun(
        artifact_id=artifact.id,
        status=TeacherJudgeScriptRunStatus.completed,
        target_results_json={
            "schema_version": "teacher_judge_run_results.v2",
            "targets": [
                {
                    "vmid": 483,
                    "status": "completed",
                    "validation": {"valid": True},
                    "parsed_result": {
                        "checks": [
                            {"id": "service", "status": "pass"},
                            {"id": "log", "status": "unknown"},
                            {"id": "evidence", "status": "collected"},
                        ]
                    },
                }
            ],
        },
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return db, class_id, judge_session, run


def test_teacher_can_save_optional_feedback_and_manual_decision(monkeypatch) -> None:
    db, class_id, judge_session, run = _completed_run()
    teacher_id = uuid.uuid4()
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)

    result = teacher_judge_sessions.update_target_review(
        class_id,
        judge_session.id,
        run.id,
        483,
        TeacherJudgeTargetReviewUpdate(
            feedback="  請補充錯誤處理。  ",
            decisions={"log": "fail", "evidence": "pass"},
        ),
        db,
        SimpleNamespace(id=teacher_id),
    )

    review = result.target_results_json["targets"][0]["teacher_review"]
    assert review["feedback"] == "請補充錯誤處理。"
    assert review["decisions"] == {"log": "fail", "evidence": "pass"}
    assert review["reviewed_by"] == str(teacher_id)
    assert review["updated_at"]


def test_teacher_run_response_keeps_vmid_needed_to_review_legacy_results(
    monkeypatch,
) -> None:
    db, class_id, judge_session, run = _completed_run()
    # 先把內部欄位寫回 run，否則下面的 not in 斷言對沒有這些欄位的
    # 測試資料永遠成立，驗不到回應過濾是否真的把它們濾掉。
    document = dict(run.target_results_json or {})
    target = dict(document["targets"][0])
    target.update({"proxmox_node": "pve-1", "ip_address": "192.0.2.10"})
    document["targets"] = [target]
    run.target_results_json = document
    db.add(run)
    db.commit()
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)

    result = teacher_judge_sessions.get_session_run(
        class_id,
        judge_session.id,
        run.id,
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    public_target = result.target_results_json["targets"][0]
    assert public_target["vmid"] == 483
    assert "proxmox_node" not in public_target
    assert "ip_address" not in public_target


def test_teacher_can_save_feedback_for_preflight_failure_without_vmid(
    monkeypatch,
) -> None:
    db, class_id, judge_session, run = _completed_run()
    student_id = uuid.uuid4()
    result_document = dict(run.target_results_json or {})
    target = dict(result_document["targets"][0])
    target.update(
        {
            "vmid": None,
            "student_id": str(student_id),
            "status": "failed",
            "reason_code": "missing_vmid",
        }
    )
    result_document["targets"] = [target]
    run.target_results_json = result_document
    db.add(run)
    db.commit()
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)

    result = teacher_judge_sessions.update_student_target_review(
        class_id,
        judge_session.id,
        run.id,
        str(student_id),
        TeacherJudgeTargetReviewUpdate(feedback="請先確認虛擬機配置。"),
        db,
        SimpleNamespace(id=uuid.uuid4()),
    )

    saved_target = result.target_results_json["targets"][0]
    assert saved_target["student_id"] == str(student_id)
    assert saved_target["teacher_review"]["feedback"] == "請先確認虛擬機配置。"
    db.refresh(run)
    assert run.target_results_json["targets"][0]["vmid"] is None


def test_teacher_cannot_override_an_objective_ai_result(monkeypatch) -> None:
    db, class_id, judge_session, run = _completed_run()
    monkeypatch.setattr(teacher_judge_sessions, "_access", lambda *args: None)

    with pytest.raises(HTTPException) as exc_info:
        teacher_judge_sessions.update_target_review(
            class_id,
            judge_session.id,
            run.id,
            483,
            TeacherJudgeTargetReviewUpdate(decisions={"service": "fail"}),
            db,
            SimpleNamespace(id=uuid.uuid4()),
        )

    assert exc_info.value.status_code == 400
    assert "service" in str(exc_info.value.detail)


def test_target_review_does_not_overwrite_concurrent_review_of_other_target() -> None:
    """另一個請求先存了別的學生的檢閱時，手上的舊 run 快照不可把它蓋掉。"""
    from sqlmodel import Session

    from app.ai.teacher_judge.script_run_service import update_target_review

    db, _class_id, _judge_session, run = _completed_run()
    document = dict(run.target_results_json)
    document["targets"] = [
        *document["targets"],
        {**document["targets"][0], "vmid": 484},
    ]
    run.target_results_json = document
    db.add(run)
    db.commit()
    db.refresh(run)
    stale_run = run

    with Session(db.get_bind()) as other:
        update_target_review(
            other,
            other.get(TeacherJudgeScriptRun, run.id),
            vmid=484,
            feedback="先存的檢閱",
            decisions={},
            reviewer_id=uuid.uuid4(),
        )

    update_target_review(
        db,
        stale_run,
        vmid=483,
        feedback="後存的檢閱",
        decisions={},
        reviewer_id=uuid.uuid4(),
    )

    db.expire_all()
    targets = db.get(TeacherJudgeScriptRun, run.id).target_results_json["targets"]
    feedback_by_vmid = {
        target["vmid"]: target.get("teacher_review", {}).get("feedback")
        for target in targets
    }
    assert feedback_by_vmid == {483: "後存的檢閱", 484: "先存的檢閱"}
