"""班級課表改成多個每週時段，課次一次上課一列。

Revision ID: clsslot01_schedule_slots
Revises: ufb02_feedback_attachments

以前一個班級只能有一組「星期幾、幾點到幾點」（``teaching_classes.weekday``、
``start_time``、``end_time``），一週上兩三次的課排不進來。

- 新表 ``teaching_class_schedule_slots``：一個班級一到多個每週時段，各段的
  時間可以不同。既有班級原本那一組搬成一個時段，班級上的三個欄位移除。
- ``teaching_class_weeks`` 多一個 ``slot_id``，一列是「第幾週的哪個時段」，
  唯一鍵從 (class_id, week_number) 改成 (class_id, week_number, slot_id)。
  既有課次全部掛到搬過去的那個時段，週次編號、主題、教材都不動。
- ``batch_provision_jobs`` 的 ``recurrence_rule``、``recurrence_duration_minutes``、
  ``schedule_timezone`` 移除：一條每週規則加一個時長表達不了各段時間不同的
  課表，排程器改成每輪直接從班級的時段算下一次開關機，課表只存一份。

降版只有在每個班級剛好一個時段時才做得到，否則直接中止（舊結構放不下，
不能悄悄丟掉其他時段和它們的課次）。
"""

from datetime import datetime, timedelta

import sqlalchemy as sa
from alembic import op

revision = "clsslot01_schedule_slots"
down_revision = "ufb02_feedback_attachments"
branch_labels = None
depends_on = None

_SLOTS = "teaching_class_schedule_slots"
_DAY_CODE = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def upgrade() -> None:
    bind = op.get_bind()
    # 新表有「下課必須晚於上課」的檢查；舊資料不合的話在這裡講清楚是哪幾班，
    # 不要讓它變成一句看不出原因的 check constraint 錯誤
    broken = bind.execute(
        sa.text(
            "SELECT id FROM teaching_classes "
            "WHERE end_time <= start_time OR weekday NOT BETWEEN 0 AND 6"
        )
    ).fetchall()
    if broken:
        raise RuntimeError(
            "teaching_classes rows with an unusable schedule (end_time <= start_time "
            "or weekday outside 0-6); fix them before upgrading: "
            + ", ".join(str(row[0]) for row in broken)
        )

    op.create_table(
        _SLOTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("class_id", sa.Uuid(), nullable=False),
        sa.Column("weekday", sa.Integer(), nullable=False),
        sa.Column("start_time", sa.Time(), nullable=False),
        sa.Column("end_time", sa.Time(), nullable=False),
        sa.ForeignKeyConstraint(
            ["class_id"], ["teaching_classes.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "id", "class_id", name="uq_teaching_class_schedule_slots_id_class"
        ),
        sa.CheckConstraint(
            "weekday BETWEEN 0 AND 6",
            name="ck_teaching_class_schedule_slots_weekday",
        ),
        sa.CheckConstraint(
            "end_time > start_time",
            name="ck_teaching_class_schedule_slots_time_order",
        ),
    )
    op.create_index(f"ix_{_SLOTS}_class_id", _SLOTS, ["class_id"])
    op.execute(
        f"""
        INSERT INTO {_SLOTS} (id, class_id, weekday, start_time, end_time)
        SELECT gen_random_uuid(), id, weekday, start_time, end_time
        FROM teaching_classes
        """
    )

    op.add_column("teaching_class_weeks", sa.Column("slot_id", sa.Uuid(), nullable=True))
    op.execute(
        f"""
        UPDATE teaching_class_weeks AS w
        SET slot_id = s.id
        FROM {_SLOTS} AS s
        WHERE s.class_id = w.class_id
        """
    )
    op.alter_column("teaching_class_weeks", "slot_id", nullable=False)
    op.create_index(
        "ix_teaching_class_weeks_slot_id", "teaching_class_weeks", ["slot_id"]
    )
    op.drop_constraint("uq_teaching_class_week", "teaching_class_weeks", type_="unique")
    op.create_unique_constraint(
        "uq_teaching_class_week_slot",
        "teaching_class_weeks",
        ["class_id", "week_number", "slot_id"],
    )
    op.create_foreign_key(
        "fk_teaching_class_weeks_slot_same_class",
        "teaching_class_weeks",
        _SLOTS,
        ["slot_id", "class_id"],
        ["id", "class_id"],
    )

    op.drop_column("teaching_classes", "weekday")
    op.drop_column("teaching_classes", "start_time")
    op.drop_column("teaching_classes", "end_time")

    op.drop_column("batch_provision_jobs", "recurrence_rule")
    op.drop_column("batch_provision_jobs", "recurrence_duration_minutes")
    op.drop_column("batch_provision_jobs", "schedule_timezone")


def downgrade() -> None:
    bind = op.get_bind()
    unfit = bind.execute(
        sa.text(
            f"""
            SELECT c.id, count(s.id)
            FROM teaching_classes AS c
            LEFT JOIN {_SLOTS} AS s ON s.class_id = c.id
            GROUP BY c.id
            HAVING count(s.id) <> 1
            """
        )
    ).fetchall()
    if unfit:
        raise RuntimeError(
            "Cannot downgrade: the old schema holds exactly one weekly slot per "
            "class. Classes with a different number of slots: "
            + ", ".join(f"{row[0]} ({row[1]})" for row in unfit)
        )

    op.add_column(
        "batch_provision_jobs", sa.Column("recurrence_rule", sa.String(), nullable=True)
    )
    op.add_column(
        "batch_provision_jobs",
        sa.Column("recurrence_duration_minutes", sa.Integer(), nullable=True),
    )
    op.add_column(
        "batch_provision_jobs",
        sa.Column("schedule_timezone", sa.String(), nullable=True),
    )
    # 舊版排程器只看建機工作上的規則：照舊版 class_provision_service.recurrence_rule
    # 的算法從時段補回去，否則降版後班級機器不會再自動開機
    rows = bind.execute(
        sa.text(
            f"""
            SELECT c.id, c.timezone, c.boot_lead_minutes, c.shutdown_grace_minutes,
                   s.weekday, s.start_time, s.end_time
            FROM teaching_classes AS c
            JOIN {_SLOTS} AS s ON s.class_id = c.id
            """
        )
    ).fetchall()
    for class_id, timezone, lead, grace, weekday, start_time, end_time in rows:
        # 2024-01-01 是週一，加上 weekday 就是那個星期幾
        day = datetime(2024, 1, 1) + timedelta(days=weekday)
        starts = datetime.combine(day, start_time)
        boots = starts - timedelta(minutes=lead)
        minutes = int((datetime.combine(day, end_time) - starts).total_seconds() / 60)
        bind.execute(
            sa.text(
                "UPDATE batch_provision_jobs SET recurrence_rule = :rule, "
                "recurrence_duration_minutes = :duration, schedule_timezone = :tz "
                "WHERE teaching_class_id = :class_id"
            ),
            {
                "rule": (
                    f"FREQ=WEEKLY;BYDAY={_DAY_CODE[boots.weekday()]};"
                    f"BYHOUR={boots.hour};BYMINUTE={boots.minute}"
                ),
                "duration": minutes + lead + grace,
                "tz": timezone,
                "class_id": class_id,
            },
        )

    op.add_column("teaching_classes", sa.Column("weekday", sa.Integer(), nullable=True))
    op.add_column("teaching_classes", sa.Column("start_time", sa.Time(), nullable=True))
    op.add_column("teaching_classes", sa.Column("end_time", sa.Time(), nullable=True))
    op.execute(
        f"""
        UPDATE teaching_classes AS c
        SET weekday = s.weekday, start_time = s.start_time, end_time = s.end_time
        FROM {_SLOTS} AS s
        WHERE s.class_id = c.id
        """
    )
    op.alter_column("teaching_classes", "weekday", nullable=False)
    op.alter_column("teaching_classes", "start_time", nullable=False)
    op.alter_column("teaching_classes", "end_time", nullable=False)

    op.drop_constraint(
        "fk_teaching_class_weeks_slot_same_class",
        "teaching_class_weeks",
        type_="foreignkey",
    )
    op.drop_constraint(
        "uq_teaching_class_week_slot", "teaching_class_weeks", type_="unique"
    )
    op.create_unique_constraint(
        "uq_teaching_class_week", "teaching_class_weeks", ["class_id", "week_number"]
    )
    op.drop_index("ix_teaching_class_weeks_slot_id", table_name="teaching_class_weeks")
    op.drop_column("teaching_class_weeks", "slot_id")
    op.drop_index(f"ix_{_SLOTS}_class_id", table_name=_SLOTS)
    op.drop_table(_SLOTS)
