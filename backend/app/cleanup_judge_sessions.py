"""一次性清理：讓 AI導師檢查符合「一週一個對話」。

會清掉兩種對話（teacher_judge_sessions）：
- 沒有掛週次的對話；
- 同一週有兩個以上對話的週次——那一週的對話全部刪除，由老師重新建立。

刪除時訊息、附件、腳本與執行紀錄、學生回報一併清掉，磁碟上的檔案也會刪。
這是系統的清理，直接刪除、不進資源回收桶；已經在資源回收桶裡的對話不會被列進來
（它不佔週次，到期自己會清掉）。乾跑的計數不排除回收桶裡的腳本：對話刪掉時，
底下已經丟進回收桶的腳本與執行紀錄也一併永久刪除，列出來的人要看得到。

查詢與刪除一律用只列必要欄位的 Core 陳述式，不用現行 ORM 模型：這支指令要能
在 tjsub03 上執行（tjweek01 要求先升到那裡再跑），而現行模型會用到後來才加的
欄位（``trashed_at``、``active_artifact_set_id``…），用 ORM 查詢在那個版本上
第一支查詢就會因欄位不存在而失敗。子表用到的表格與欄位也都只取 tjsub03 就
已經存在的；後來才出現的表格（例如學生回覆）存在才清，不存在就跳過。

預設只列出會刪什麼，加 --apply 才真的刪除。backend 容器在升級卡住時還沒啟動，
要用 ``docker compose run`` 起一個新的容器執行；不要用 backend 服務——backend
依賴 prestart 執行完畢（``service_completed_successfully``），
``docker compose run --rm backend`` 沒有加 ``--no-deps`` 時會先啟動 prestart，
而 prestart 會執行 ``alembic upgrade head`` 再次停在 tjweek01，清理指令不會被
執行。改用 prestart 服務執行：它只依賴 db、直連 PostgreSQL、也掛了同一批
上傳檔 volume。完整順序是先升到 tjsub03、再乾跑確認、加上 --apply 刪除，
最後讓 prestart 升到最新版：

    docker compose run --rm prestart alembic upgrade tjsub03
    docker compose run --rm prestart python app/cleanup_judge_sessions.py
    docker compose run --rm prestart python app/cleanup_judge_sessions.py --class <班級 id>
    docker compose run --rm prestart python app/cleanup_judge_sessions.py --apply
    docker compose up -d

加上「一週一個對話」限制的 migration 會先檢查這兩種資料；還有殘留就停下來，
請先依上面的順序跑完這支指令。
"""

from __future__ import annotations

import argparse
import logging
import sys
import uuid
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import sqlalchemy as sa
from sqlmodel import Session

from app.core.db import engine

logging.basicConfig(level=logging.INFO, format="%(message)s")
logger = logging.getLogger(__name__)

REASON_NO_WEEK = "no_week"
REASON_DUPLICATE_WEEK = "duplicate_week"
_REASON_LABELS = {
    REASON_NO_WEEK: "沒有週次",
    REASON_DUPLICATE_WEEK: "同週多個對話",
}

# 磁碟上的檔案位置，與 file_service / attachment_service 的 DATA_ROOT、
# ATTACHMENT_ROOT 相同（以 repo 根目錄為基準）。
_FILE_ROOT = Path(__file__).resolve().parents[2] / "data" / "teacher-judge" / "files"
_ATTACHMENT_ROOT = (
    Path(__file__).resolve().parents[2] / "data" / "teacher-judge" / "attachments"
)

# 只列 tjsub03 就已經存在的欄位；多定義的欄位（例如 trashed_at）只在
# 偵測到資料庫真的有這欄時才會被用到，查詢本身不會帶出它。
_SESSIONS = sa.table(
    "teacher_judge_sessions",
    sa.column("id", sa.Uuid),
    sa.column("teaching_class_id", sa.Uuid),
    sa.column("teaching_class_week_id", sa.Uuid),
    sa.column("title", sa.String),
    sa.column("selected_file_id", sa.Uuid),
    sa.column("trashed_at", sa.DateTime(timezone=True)),
)
_CLASSES = sa.table(
    "teaching_classes",
    sa.column("id", sa.Uuid),
    sa.column("name", sa.String),
)
_WEEKS = sa.table(
    "teaching_class_weeks",
    sa.column("id", sa.Uuid),
    sa.column("week_number", sa.Integer),
)
_ARTIFACTS = sa.table(
    "teacher_judge_script_artifacts",
    sa.column("id", sa.Uuid),
    sa.column("session_id", sa.Uuid),
    sa.column("status", sa.String),
    sa.column("source_file_id", sa.Uuid),
)
_RUNS = sa.table(
    "teacher_judge_script_runs",
    sa.column("id", sa.Uuid),
    sa.column("artifact_id", sa.Uuid),
)
_SUBMISSIONS = sa.table(
    "teacher_judge_student_submissions",
    sa.column("id", sa.Uuid),
    sa.column("session_id", sa.Uuid),
    sa.column("artifact_id", sa.Uuid),
)
_MESSAGES = sa.table(
    "teacher_judge_session_messages",
    sa.column("id", sa.Uuid),
    sa.column("session_id", sa.Uuid),
)
_ATTACHMENTS = sa.table(
    "teacher_judge_session_attachments",
    sa.column("id", sa.Uuid),
    sa.column("session_id", sa.Uuid),
    sa.column("storage_key", sa.String),
)
_FILES = sa.table(
    "teacher_judge_files",
    sa.column("id", sa.Uuid),
    sa.column("teaching_class_id", sa.Uuid),
    sa.column("original_filename", sa.String),
)
_BATCHES = sa.table(
    "teacher_judge_run_batches",
    sa.column("id", sa.Uuid),
    sa.column("session_id", sa.Uuid),
)
_TARGETS = sa.table(
    "teacher_judge_run_targets",
    sa.column("id", sa.Uuid),
    sa.column("run_id", sa.Uuid),
)
_SUBMISSION_ITEMS = sa.table(
    "teacher_judge_submission_items",
    sa.column("submission_id", sa.Uuid),
    sa.column("item_id", sa.String),
)
_MESSAGE_ATTACHMENTS = sa.table(
    "teacher_judge_message_attachments",
    sa.column("attachment_id", sa.Uuid),
    sa.column("message_id", sa.Uuid),
)
_REPLIES = sa.table(
    "teacher_judge_student_replies",
    sa.column("id", sa.Uuid),
    sa.column("session_id", sa.Uuid),
)


@dataclass(frozen=True)
class CleanupTarget:
    session_id: uuid.UUID
    reason: str
    class_name: str
    week_number: int | None
    title: str
    scripts: int
    approved_scripts: int
    runs: int
    submissions: int


def _inspector(session: Session) -> sa.Inspector:
    return sa.inspect(session.get_bind())


def _has_table(inspector: sa.Inspector, name: str) -> bool:
    return inspector.has_table(name)


def _has_column(inspector: sa.Inspector, table: str, column: str) -> bool:
    return any(item["name"] == column for item in inspector.get_columns(table))


def _count(session: Session, statement) -> int:
    return int(session.execute(statement).scalar_one() or 0)


def _is_approved(status) -> bool:
    return str(getattr(status, "value", status)) == "approved"


def find_targets(
    session: Session, *, class_id: uuid.UUID | None = None
) -> list[CleanupTarget]:
    """列出違反「一週一個對話」的對話，附上刪除後會一起消失的資料量。

    用 Core 查詢，所以回收桶裡的腳本也算在內（刪除時會一併永久刪除），
    也不會用到 tjsub03 還沒有的欄位。回收桶裡的對話本身不列入：那一週
    可以開新對話，它到期會自己清掉。
    """

    inspector = _inspector(session)
    statement = sa.select(
        _SESSIONS.c.id,
        _SESSIONS.c.teaching_class_id,
        _SESSIONS.c.teaching_class_week_id,
        _SESSIONS.c.title,
    ).select_from(_SESSIONS)
    if class_id is not None:
        statement = statement.where(_SESSIONS.c.teaching_class_id == class_id)
    if _has_column(inspector, "teacher_judge_sessions", "trashed_at"):
        statement = statement.where(_SESSIONS.c.trashed_at.is_(None))
    rows = session.execute(statement).mappings().all()
    week_counts = Counter(
        row["teaching_class_week_id"] for row in rows if row["teaching_class_week_id"]
    )

    targets: list[CleanupTarget] = []
    for row in rows:
        if row["teaching_class_week_id"] is None:
            reason = REASON_NO_WEEK
        elif week_counts[row["teaching_class_week_id"]] > 1:
            reason = REASON_DUPLICATE_WEEK
        else:
            continue
        class_name = session.execute(
            sa.select(_CLASSES.c.name).where(_CLASSES.c.id == row["teaching_class_id"])
        ).scalar_one_or_none()
        week_number = None
        if row["teaching_class_week_id"] is not None:
            week_number = session.execute(
                sa.select(_WEEKS.c.week_number).where(
                    _WEEKS.c.id == row["teaching_class_week_id"]
                )
            ).scalar_one_or_none()
        artifact_rows = session.execute(
            sa.select(_ARTIFACTS.c.id, _ARTIFACTS.c.status).where(
                _ARTIFACTS.c.session_id == row["id"]
            )
        ).mappings().all()
        artifact_ids = [artifact["id"] for artifact in artifact_rows]
        runs = 0
        if artifact_ids:
            runs = _count(
                session,
                sa.select(sa.func.count())
                .select_from(_RUNS)
                .where(_RUNS.c.artifact_id.in_(artifact_ids)),
            )
        submission_conditions = [_SUBMISSIONS.c.session_id == row["id"]]
        if artifact_ids:
            submission_conditions.append(_SUBMISSIONS.c.artifact_id.in_(artifact_ids))
        targets.append(
            CleanupTarget(
                session_id=row["id"],
                reason=reason,
                class_name=class_name or "",
                week_number=week_number,
                title=row["title"],
                scripts=len(artifact_rows),
                approved_scripts=sum(
                    1 for artifact in artifact_rows if _is_approved(artifact["status"])
                ),
                runs=runs,
                submissions=_count(
                    session,
                    sa.select(sa.func.count())
                    .select_from(_SUBMISSIONS)
                    .where(sa.or_(*submission_conditions)),
                ),
            )
        )
    return sorted(
        targets,
        key=lambda item: (item.class_name, item.week_number or 0, item.title),
    )


def _unlink_after_commit(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # 資料列已經刪掉、之後無從得知孤兒檔案在哪裡，至少記下來供人工處理。
        logger.error("Failed to remove Teacher Judge file: %s", path, exc_info=True)


def _delete_session_data(session: Session, session_id: uuid.UUID) -> bool:
    """永久刪除一個對話與底下的子資料；回傳對話是否存在。"""

    inspector = _inspector(session)
    session_row = session.execute(
        sa.select(_SESSIONS.c.teaching_class_id, _SESSIONS.c.selected_file_id).where(
            _SESSIONS.c.id == session_id
        )
    ).mappings().first()
    if session_row is None:
        return False

    artifact_rows = session.execute(
        sa.select(_ARTIFACTS.c.id, _ARTIFACTS.c.source_file_id).where(
            _ARTIFACTS.c.session_id == session_id
        )
    ).mappings().all()
    artifact_ids = [row["id"] for row in artifact_rows]
    run_ids: list[uuid.UUID] = []
    if artifact_ids:
        run_ids = list(
            session.execute(
                sa.select(_RUNS.c.id).where(_RUNS.c.artifact_id.in_(artifact_ids))
            ).scalars()
        )
    message_ids = list(
        session.execute(
            sa.select(_MESSAGES.c.id).where(_MESSAGES.c.session_id == session_id)
        ).scalars()
    )
    attachment_ids: list[uuid.UUID] = []
    storage_keys: list[str] = []
    if _has_table(inspector, "teacher_judge_session_attachments"):
        attachment_rows = session.execute(
            sa.select(_ATTACHMENTS.c.id, _ATTACHMENTS.c.storage_key).where(
                _ATTACHMENTS.c.session_id == session_id
            )
        ).mappings().all()
        attachment_ids = [row["id"] for row in attachment_rows]
        storage_keys = [row["storage_key"] for row in attachment_rows if row["storage_key"]]
    submission_ids: list[uuid.UUID] = []
    if _has_table(inspector, "teacher_judge_student_submissions"):
        submission_conditions = [_SUBMISSIONS.c.session_id == session_id]
        if artifact_ids:
            submission_conditions.append(
                _SUBMISSIONS.c.artifact_id.in_(artifact_ids)
            )
        submission_ids = list(
            session.execute(
                sa.select(_SUBMISSIONS.c.id).where(
                    sa.or_(*submission_conditions)
                )
            ).scalars()
        )

    # 來源檢查表只有在沒有其他對話、也沒有其他腳本指著它時才刪；
    # 刪掉的對話底下那幾支腳本一併消失，不算「其他」。
    source_file_to_delete: tuple[uuid.UUID, str | None] | None = None
    if session_row["selected_file_id"] and _has_table(inspector, "teacher_judge_files"):
        file_row = session.execute(
            sa.select(
                _FILES.c.id, _FILES.c.teaching_class_id, _FILES.c.original_filename
            ).where(_FILES.c.id == session_row["selected_file_id"])
        ).mappings().first()
        if file_row and file_row["teaching_class_id"] == session_row["teaching_class_id"]:
            other_sessions = _count(
                session,
                sa.select(sa.func.count())
                .select_from(_SESSIONS)
                .where(
                    _SESSIONS.c.selected_file_id == file_row["id"],
                    _SESSIONS.c.id != session_id,
                ),
            )
            other_artifact_statement = (
                sa.select(sa.func.count())
                .select_from(_ARTIFACTS)
                .where(_ARTIFACTS.c.source_file_id == file_row["id"])
            )
            if artifact_ids:
                other_artifact_statement = other_artifact_statement.where(
                    ~_ARTIFACTS.c.id.in_(artifact_ids)
                )
            if other_sessions == 0 and _count(session, other_artifact_statement) == 0:
                source_file_to_delete = (file_row["id"], file_row["original_filename"])

    try:
        if _has_table(inspector, "teacher_judge_message_attachments") and (
            message_ids or attachment_ids
        ):
            conditions = []
            if message_ids:
                conditions.append(_MESSAGE_ATTACHMENTS.c.message_id.in_(message_ids))
            if attachment_ids:
                conditions.append(
                    _MESSAGE_ATTACHMENTS.c.attachment_id.in_(attachment_ids)
                )
            session.execute(
                sa.delete(_MESSAGE_ATTACHMENTS).where(sa.or_(*conditions))
            )
        if _has_table(inspector, "teacher_judge_submission_items") and submission_ids:
            session.execute(
                sa.delete(_SUBMISSION_ITEMS).where(
                    _SUBMISSION_ITEMS.c.submission_id.in_(submission_ids)
                )
            )
        if _has_table(inspector, "teacher_judge_student_replies"):
            session.execute(
                sa.delete(_REPLIES).where(_REPLIES.c.session_id == session_id)
            )
        if _has_table(inspector, "teacher_judge_run_targets") and run_ids:
            session.execute(
                sa.delete(_TARGETS).where(_TARGETS.c.run_id.in_(run_ids))
            )
        if _has_table(inspector, "teacher_judge_run_batches"):
            session.execute(
                sa.delete(_BATCHES).where(_BATCHES.c.session_id == session_id)
            )
        if _has_table(inspector, "teacher_judge_student_submissions"):
            submission_conditions = [_SUBMISSIONS.c.session_id == session_id]
            if artifact_ids:
                submission_conditions.append(
                    _SUBMISSIONS.c.artifact_id.in_(artifact_ids)
                )
            session.execute(
                sa.delete(_SUBMISSIONS).where(sa.or_(*submission_conditions))
            )
        if artifact_ids:
            session.execute(
                sa.delete(_RUNS).where(_RUNS.c.artifact_id.in_(artifact_ids))
            )
        if _has_table(inspector, "teacher_judge_session_attachments"):
            session.execute(
                sa.delete(_ATTACHMENTS).where(_ATTACHMENTS.c.session_id == session_id)
            )
        session.execute(
            sa.delete(_MESSAGES).where(_MESSAGES.c.session_id == session_id)
        )
        session.execute(
            sa.delete(_ARTIFACTS).where(_ARTIFACTS.c.session_id == session_id)
        )
        if source_file_to_delete is not None:
            session.execute(
                sa.delete(_FILES).where(_FILES.c.id == source_file_to_delete[0])
            )
        session.execute(sa.delete(_SESSIONS).where(_SESSIONS.c.id == session_id))
        session.commit()
    except Exception:
        session.rollback()
        raise

    for storage_key in storage_keys:
        _unlink_after_commit(_ATTACHMENT_ROOT / storage_key)
    if source_file_to_delete is not None and source_file_to_delete[1]:
        _unlink_after_commit(
            _FILE_ROOT / f"{source_file_to_delete[0]}{Path(source_file_to_delete[1]).suffix.lower()}"
        )
    return True


def _describe(target: CleanupTarget) -> str:
    week = f"第 {target.week_number} 週" if target.week_number else "未指定週次"
    return (
        f"[{_REASON_LABELS[target.reason]}] {target.class_name}｜{week}｜{target.title}"
        f"（腳本 {target.scripts}，已核准 {target.approved_scripts}，"
        f"執行紀錄 {target.runs}，學生回報 {target.submissions}）"
        f"  id={target.session_id}"
    )


def cleanup(*, class_id: uuid.UUID | None = None, apply: bool = False) -> int:
    with Session(engine) as session:
        targets = find_targets(session, class_id=class_id)
    if not targets:
        logger.info("沒有需要清理的對話。")
        return 0

    for target in targets:
        logger.info(_describe(target))
    logger.info("共 %d 個對話。", len(targets))
    if not apply:
        logger.info("這是乾跑，沒有刪除任何資料；確認後加上 --apply 執行。")
        return 0

    failed = 0
    deleted = 0
    for target in targets:
        # 每個對話各自一個交易：某一個刪不掉不影響其他對話
        with Session(engine) as session:
            try:
                if _delete_session_data(session, target.session_id):
                    deleted += 1
            except Exception as exc:  # noqa: BLE001 - 記下來繼續處理下一個
                failed += 1
                logger.error("刪除失敗 %s：%s", target.session_id, exc)
    logger.info("已刪除 %d 個對話，失敗 %d 個。", deleted, failed)
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="清理沒有週次、或同週有多個對話的 AI導師檢查對話。"
    )
    parser.add_argument("--class", dest="class_id", type=uuid.UUID, help="只處理這個班級")
    parser.add_argument("--apply", action="store_true", help="實際刪除（預設只列出）")
    args = parser.parse_args(argv)
    return cleanup(class_id=args.class_id, apply=args.apply)


if __name__ == "__main__":
    sys.exit(main())
