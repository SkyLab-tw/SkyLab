"""資源回收桶：使用者刪除的東西先標記、30 天內可還原。

Revision ID: trash01_recycle_bin
Revises: aiq02_drop_ai_rate_limit

- 十一張表各加 ``trashed_at``（進回收桶的時間）與 ``trashed_by_id``（按刪除的人，
  帳號刪除時 SET NULL）：機器、範本、範本附件、課程環境、環境文件、週次教材、
  使用者群組、使用者、使用者回饋、AI 導師檢查的對話與腳本。兩欄都是 NULL 代表
  不在回收桶，既有資料不用回填。
- ``resources.trash_snapshot``：機器進回收桶當下記下來的東西——PVE 上的名稱與類型
  （回收桶清單用），以及連結的申請單被標成已消耗之前的欄位值（還原時照這份寫回）。
- ``user.trash_was_active``：帳號進回收桶前是不是啟用中，還原時照這個寫回
  （刪除會把 ``is_active`` 改成 false，不記下來的話還原會把原本被停權的帳號啟用）。
- ``user`` 多一條檢查：在回收桶裡的帳號一定是已刪除的（``deleted_at`` 有值）。
- ``trashed_backups``：備份是 PVE 上的檔案、沒有資料列可標，另外記哪一份備份
  在回收桶裡（連同當下從 PVE 抄下來的說明與建立時間，清單顯示用）；機器刪掉時
  跟著外鍵消失。
- 兩個唯一索引改成不含回收桶裡的列：群組名稱（``uq_user_groups_name_lower``）與
  「一週一個 AI 導師檢查對話」（``uq_teacher_judge_sessions_week``）。回收桶裡的
  東西不佔名稱與週次，還原時若已被新的佔用由服務層拒絕。

降版：拿掉欄位與 ``trashed_backups``，兩個索引改回原樣。當時還在回收桶裡的東西
會變回一般資料重新出現（帳號除外，``deleted_at`` 還在）；回收桶裡的備份回到備份
清單。若回收桶裡的群組與現有群組同名、或同一週同時有回收桶裡的對話與新對話，
索引建不回去，降版會停下來並列出是哪些，先到回收桶還原或永久刪除再降版。
"""

import sqlalchemy as sa
from alembic import op

revision = "trash01_recycle_bin"
down_revision = "aiq02_drop_ai_rate_limit"
branch_labels = None
depends_on = None

_TABLES: tuple[str, ...] = (
    "resources",
    "vm_templates",
    "template_attachments",
    "course_environments",
    "course_environment_files",
    "teaching_class_task_files",
    "user_groups",
    "user",
    "user_feedback",
    "teacher_judge_sessions",
    "teacher_judge_script_artifacts",
)

_GROUP_NAME_INDEX = "uq_user_groups_name_lower"
_SESSION_WEEK_INDEX = "uq_teacher_judge_sessions_week"
_USER_CHECK = "ck_user_trashed_deleted"


def _fk_name(table: str) -> str:
    # 與 PostgreSQL 替未命名外鍵取的名字相同（模型上沒有指定約束名）
    return f"{table}_trashed_by_id_fkey"


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(
            table, sa.Column("trashed_at", sa.DateTime(timezone=True), nullable=True)
        )
        op.add_column(table, sa.Column("trashed_by_id", sa.Uuid(), nullable=True))
        op.create_foreign_key(
            _fk_name(table),
            table,
            "user",
            ["trashed_by_id"],
            ["id"],
            ondelete="SET NULL",
        )

    op.add_column(
        "resources", sa.Column("trash_snapshot", sa.JSON(), nullable=True)
    )
    op.add_column("user", sa.Column("trash_was_active", sa.Boolean(), nullable=True))
    op.create_check_constraint(
        _USER_CHECK, "user", "trashed_at IS NULL OR deleted_at IS NOT NULL"
    )

    op.create_table(
        "trashed_backups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("resource_vmid", sa.Integer(), nullable=False),
        sa.Column("volid", sa.String(length=500), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=True),
        sa.Column("backup_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("trashed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trashed_by_id", sa.Uuid(), nullable=True),
        sa.ForeignKeyConstraint(
            ["resource_vmid"], ["resources.vmid"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["trashed_by_id"], ["user.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "resource_vmid", "volid", name="uq_trashed_backups_resource_volid"
        ),
    )
    op.create_index(
        "ix_trashed_backups_resource_vmid", "trashed_backups", ["resource_vmid"]
    )

    op.drop_index(_GROUP_NAME_INDEX, table_name="user_groups")
    op.create_index(
        _GROUP_NAME_INDEX,
        "user_groups",
        [sa.text("lower(name)")],
        unique=True,
        postgresql_where=sa.text("trashed_at IS NULL"),
    )
    op.drop_index(_SESSION_WEEK_INDEX, table_name="teacher_judge_sessions")
    op.create_index(
        _SESSION_WEEK_INDEX,
        "teacher_judge_sessions",
        ["teaching_class_week_id"],
        unique=True,
        postgresql_where=sa.text(
            "teaching_class_week_id IS NOT NULL AND trashed_at IS NULL"
        ),
    )


def _refuse_downgrade_on_conflicts() -> None:
    bind = op.get_bind()
    group_names = (
        bind.execute(
            sa.text(
                "SELECT lower(name) FROM user_groups "
                "GROUP BY lower(name) HAVING count(*) > 1"
            )
        )
        .scalars()
        .all()
    )
    if group_names:
        raise RuntimeError(
            "user_groups has a group in the recycle bin with the same name as a "
            "live one; restore or permanently delete it first: "
            + ", ".join(group_names)
        )
    weeks = (
        bind.execute(
            sa.text(
                "SELECT teaching_class_week_id FROM teacher_judge_sessions "
                "WHERE teaching_class_week_id IS NOT NULL "
                "GROUP BY teaching_class_week_id HAVING count(*) > 1"
            )
        )
        .scalars()
        .all()
    )
    if weeks:
        raise RuntimeError(
            "teacher_judge_sessions has a session in the recycle bin for a week "
            "that already has a new session; restore or permanently delete it "
            "first. Weeks: " + ", ".join(str(week) for week in weeks)
        )


def downgrade() -> None:
    _refuse_downgrade_on_conflicts()

    op.drop_index(_SESSION_WEEK_INDEX, table_name="teacher_judge_sessions")
    op.create_index(
        _SESSION_WEEK_INDEX,
        "teacher_judge_sessions",
        ["teaching_class_week_id"],
        unique=True,
        postgresql_where=sa.text("teaching_class_week_id IS NOT NULL"),
    )
    op.drop_index(_GROUP_NAME_INDEX, table_name="user_groups")
    op.create_index(
        _GROUP_NAME_INDEX,
        "user_groups",
        [sa.text("lower(name)")],
        unique=True,
    )

    op.drop_index("ix_trashed_backups_resource_vmid", table_name="trashed_backups")
    op.drop_table("trashed_backups")

    op.drop_constraint(_USER_CHECK, "user", type_="check")
    op.drop_column("user", "trash_was_active")
    op.drop_column("resources", "trash_snapshot")

    for table in reversed(_TABLES):
        op.drop_constraint(_fk_name(table), table, type_="foreignkey")
        op.drop_column(table, "trashed_by_id")
        op.drop_column(table, "trashed_at")
