"""回收桶：AI 導師檢查（一週一個對話）與檢查腳本。"""

from __future__ import annotations

import uuid

from sqlmodel import Session

from app.ai.teacher_judge import script_artifact_service, session_service
from app.models import TeachingClass
from app.models.teacher_judge_script_artifact import TeacherJudgeScriptArtifact
from app.models.teacher_judge_session import TeacherJudgeSession
from app.models.trash import get_with_trashed
from app.services.recycle_bin.core import TrashKind
from app.services.recycle_bin.rows import RowTrashHandler


def _class_name(session: Session, class_id: uuid.UUID) -> str | None:
    teaching_class = session.get(TeachingClass, class_id)
    return teaching_class.name if teaching_class is not None else None


class JudgeSessionHandler(RowTrashHandler[TeacherJudgeSession]):
    """對話連同訊息、附件、腳本、執行紀錄與評分來源檔一起留著；永久刪除才清掉。"""

    kind = TrashKind.judge_session
    model = TeacherJudgeSession

    def describe(
        self, session: Session, row: TeacherJudgeSession
    ) -> tuple[str, str | None]:
        return row.title, _class_name(session, row.teaching_class_id)

    def check_restore(self, session: Session, row: TeacherJudgeSession) -> None:
        session_service.ensure_session_restorable(session, row)

    def hard_delete(
        self,
        session: Session,
        row: TeacherJudgeSession,
        *,
        actor_id: uuid.UUID | None,
    ) -> None:
        session_service.purge_session_data(session, row)


class JudgeScriptHandler(RowTrashHandler[TeacherJudgeScriptArtifact]):
    """單一支腳本；所屬的對話在回收桶時要先還原對話。"""

    kind = TrashKind.judge_script
    model = TeacherJudgeScriptArtifact

    def describe(
        self, session: Session, row: TeacherJudgeScriptArtifact
    ) -> tuple[str, str | None]:
        # 所屬的對話可能也在回收桶裡
        judge_session = (
            get_with_trashed(session, TeacherJudgeSession, row.session_id)
            if row.session_id is not None
            else None
        )
        parts = [
            part
            for part in (
                _class_name(session, row.teaching_class_id),
                judge_session.title if judge_session is not None else None,
            )
            if part
        ]
        return row.name, " · ".join(parts) or None

    def check_restore(self, session: Session, row: TeacherJudgeScriptArtifact) -> None:
        script_artifact_service.ensure_artifact_restorable(session, row)

    def hard_delete(
        self,
        session: Session,
        row: TeacherJudgeScriptArtifact,
        *,
        actor_id: uuid.UUID | None,
    ) -> None:
        script_artifact_service.purge_artifact(session, row)


__all__ = ["JudgeScriptHandler", "JudgeSessionHandler"]
