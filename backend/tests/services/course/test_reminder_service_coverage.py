"""Coverage tests for app.services.course.reminder_service labels and guards."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.models import (
    Resource,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassStudent,
    TeachingClassWeek,
    VMRequest,
    VMRequestStatus,
)
from app.services.course import reminder_service
from app.utils.hostname import to_punycode_hostname


@pytest.fixture
def session() -> Iterator[Session]:
    engine = create_engine("sqlite:///:memory:")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def test_reminders_cover_today_tomorrow_rejected_and_fallback_name(
    session: Session,
) -> None:
    student_id = uuid.uuid4()
    today = date(2026, 8, 25)
    # Naive "now" is treated as UTC: 01:00 UTC == 09:00 Asia/Taipei.
    now = datetime(2026, 8, 25, 1, 0)

    session.add(
        Resource(
            vmid=301,
            user_id=student_id,
            environment_type="LXC",
            expiry_date=today,
            created_at=datetime(2026, 8, 1),
        )
    )
    session.add(
        Resource(
            vmid=302,
            user_id=student_id,
            environment_type="LXC",
            expiry_date=today + timedelta(days=1),
            created_at=datetime(2026, 8, 1),
        )
    )
    request = VMRequest(
        user_id=student_id,
        reason="lab",
        resource_type="lxc",
        hostname="rejected-lab",
        password="test-password",
        status=VMRequestStatus.rejected,
        reviewed_at=datetime(2026, 8, 24, 0, 0),
        created_at=datetime(2026, 8, 23, 0, 0),
    )
    session.add(request)

    teaching_class = TeachingClass(
        name="Linux A",
        code="linux-a",
        term="2026-1",
        owner_id=uuid.uuid4(),
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        first_active_at=datetime(2026, 8, 1, 0, 0),
    )
    session.add(teaching_class)
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student_id))
    # 一週上兩次：週三上午、週三下午（同一天兩段，時間不同）
    morning = TeachingClassScheduleSlot(
        class_id=teaching_class.id, weekday=2, start_time=time(9), end_time=time(11)
    )
    afternoon = TeachingClassScheduleSlot(
        class_id=teaching_class.id, weekday=2, start_time=time(14), end_time=time(16)
    )
    session.add(morning)
    session.add(afternoon)
    session.flush()
    # 故意先放下午那一次，確認排序看的是上課時間
    session.add(
        TeachingClassWeek(
            class_id=teaching_class.id,
            slot_id=afternoon.id,
            week_number=2,
            session_date=today + timedelta(days=1),
            title="Afternoon task",
            status="published",
        )
    )
    session.add(
        TeachingClassWeek(
            class_id=teaching_class.id,
            slot_id=morning.id,
            week_number=2,
            session_date=today + timedelta(days=1),
            title="Tomorrow task",
            status="published",
        )
    )
    session.commit()

    rows = reminder_service.list_student_reminders(session, user_id=student_id, now=now)
    by_id = {row.id: row for row in rows}

    expiring_today = by_id[f"resource-expiry:301:{today.isoformat()}"]
    assert expiring_today.tone == "danger"
    assert "301" in expiring_today.title
    assert expiring_today.time_label == reminder_service._date_label(today, today)

    tomorrow = today + timedelta(days=1)
    expiring_tomorrow = by_id[f"resource-expiry:302:{tomorrow.isoformat()}"]
    assert expiring_tomorrow.tone == "danger"
    assert expiring_tomorrow.time_label != expiring_today.time_label
    assert expiring_tomorrow.time_label != f"{tomorrow.month}/{tomorrow.day}"

    review = by_id[f"request-review:{request.id}:rejected"]
    assert review.tone == "danger"
    assert review.icon == "cancel"
    assert review.time_label == "8/24"

    tasks = [row for row in rows if row.kind == "class_task"]
    task = tasks[0]
    assert task.tone == "info"
    assert task.time_label == expiring_tomorrow.time_label
    # 每次上課各一則提醒，時間是那一次自己的上課時間（台北 09:00、14:00）
    assert ["Tomorrow task" in tasks[0].title, "Afternoon task" in tasks[1].title] == [
        True,
        True,
    ]
    assert [row.occurred_at.hour for row in tasks] == [9, 14]


def test_class_task_reminder_does_not_wait_for_the_class_to_open(
    session: Session,
) -> None:
    """發布的週次學生就看得到，提醒也一樣，不必等班級第一次可上課。"""
    student_id = uuid.uuid4()
    today = date(2026, 8, 25)
    teaching_class = TeachingClass(
        name="Linux A",
        code="linux-a",
        term="2026-1",
        owner_id=uuid.uuid4(),
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        first_active_at=None,
    )
    session.add(teaching_class)
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student_id))
    # 每週二、週三上午各一次；2026-08-25 是週二
    tuesday = TeachingClassScheduleSlot(
        class_id=teaching_class.id, weekday=1, start_time=time(9), end_time=time(11)
    )
    wednesday = TeachingClassScheduleSlot(
        class_id=teaching_class.id, weekday=2, start_time=time(9), end_time=time(11)
    )
    session.add(tuesday)
    session.add(wednesday)
    session.flush()
    published = TeachingClassWeek(
        class_id=teaching_class.id,
        slot_id=tuesday.id,
        week_number=1,
        session_date=today,
        title="Today task",
        status="published",
    )
    session.add(published)
    session.add(
        TeachingClassWeek(
            class_id=teaching_class.id,
            slot_id=wednesday.id,
            week_number=1,
            session_date=today + timedelta(days=1),
            title="Still a draft",
            status="draft",
        )
    )
    session.commit()

    rows = reminder_service.list_student_reminders(
        session, user_id=student_id, now=datetime(2026, 8, 25, 1, 0)
    )
    assert [row.id for row in rows if row.kind == "class_task"] == [
        f"class-task:{published.id}"
    ]


class _Rows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return self._rows


class _FakeSession:
    """Returns a resource without expiry for the first query, nothing afterwards."""

    def __init__(self) -> None:
        self.calls = 0

    def exec(self, _statement: Any) -> _Rows:
        self.calls += 1
        if self.calls == 1:
            return _Rows([(Resource(vmid=1, user_id=uuid.uuid4()), None, None)])
        return _Rows([])


def test_reminders_skip_resource_without_expiry_date() -> None:
    fake = _FakeSession()
    rows = reminder_service.list_student_reminders(
        fake,  # type: ignore[arg-type]
        user_id=uuid.uuid4(),
    )
    assert rows == []
    assert fake.calls == 3


def test_teaching_class_machines_get_one_reminder_per_class(session: Session) -> None:
    """課堂機器不能個別延期：同一班級同一到期日只提醒一次，且不提申請延長。"""
    student_id = uuid.uuid4()
    today = date(2026, 8, 25)
    expiry = today + timedelta(days=1)
    teaching_class = TeachingClass(
        name="Linux A",
        code="linux-a",
        term="2026-1",
        owner_id=uuid.uuid4(),
        start_date=date(2026, 8, 1),
        end_date=expiry,
        first_active_at=datetime(2026, 8, 1, 0, 0),
    )
    session.add(teaching_class)
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student_id))
    for vmid in (401, 402, 403):
        session.add(
            Resource(
                vmid=vmid,
                user_id=student_id,
                environment_type="LXC",
                expiry_date=expiry,
                teaching_class_id=teaching_class.id,
                allocation_scope="teaching_class",
                created_at=datetime(2026, 8, 1),
            )
        )
    session.add(
        Resource(
            vmid=404,
            user_id=student_id,
            environment_type="LXC",
            expiry_date=expiry,
            created_at=datetime(2026, 8, 1),
        )
    )
    session.commit()

    rows = reminder_service.list_student_reminders(
        session, user_id=student_id, now=datetime(2026, 8, 25, 1, 0)
    )
    class_rows = [row for row in rows if row.id.startswith("class-machine-expiry:")]
    assert len(class_rows) == 1
    assert "Linux A" in class_rows[0].title
    assert "隨班級回收" in class_rows[0].description
    assert "申請延長" not in class_rows[0].description
    assert any(row.id == f"resource-expiry:404:{expiry.isoformat()}" for row in rows)
    assert not any(
        row.id.startswith(f"resource-expiry:{vmid}:")
        for row in rows
        for vmid in (401, 402, 403)
    )


def test_class_machine_expiry_uses_last_class_end_not_utc_midnight(
    session: Session,
) -> None:
    """課堂機器不受 00:00 UTC 界線管：結束日當天還在上課時不寫已結束。"""
    student_id = uuid.uuid4()
    end_date = date(2026, 8, 25)
    teaching_class = TeachingClass(
        name="Evening class",
        code="evening-a",
        term="2026-1",
        owner_id=uuid.uuid4(),
        start_date=date(2026, 8, 1),
        end_date=end_date,
        first_active_at=datetime(2026, 8, 1, 0, 0),
        timezone="Asia/Taipei",
    )
    session.add(teaching_class)
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student_id))
    session.add(
        TeachingClassScheduleSlot(
            class_id=teaching_class.id,
            weekday=1,
            start_time=time(18),
            end_time=time(20),
        )
    )
    session.add(
        Resource(
            vmid=801,
            user_id=student_id,
            environment_type="LXC",
            expiry_date=end_date,
            teaching_class_id=teaching_class.id,
            allocation_scope="teaching_class",
            created_at=datetime(2026, 8, 1),
        )
    )
    session.commit()

    # 台北 8/25 10:00（02:00 UTC）：已過 00:00 UTC，但 18:00 的課還沒開始
    [before] = [
        row
        for row in reminder_service.list_student_reminders(
            session,
            user_id=student_id,
            now=datetime(2026, 8, 25, 2, 0, tzinfo=UTC),
        )
        if row.id.startswith("class-machine-expiry:")
    ]
    assert before.description == "班級今天結束，機器將隨班級回收；請先備份需要的資料。"
    assert before.occurred_at == datetime(2026, 8, 25, 12, 0, tzinfo=UTC)

    # 台北 8/25 21:00（13:00 UTC）：20:00 下課之後才算已結束
    [after] = [
        row
        for row in reminder_service.list_student_reminders(
            session,
            user_id=student_id,
            now=datetime(2026, 8, 25, 13, 0, tzinfo=UTC),
        )
        if row.id.startswith("class-machine-expiry:")
    ]
    assert after.description == "班級已結束，機器將隨班級回收；請先備份需要的資料。"
    assert after.occurred_at == datetime(2026, 8, 25, 12, 0, tzinfo=UTC)


def test_class_zone_logs_error_for_invalid_timezone(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("ERROR", logger="app.services.course.reminder_service"):
        zone = reminder_service._class_zone("Not/AZone")
    assert str(zone) == "Asia/Taipei"
    assert any(record.levelno == 40 for record in caplog.records)


def test_quick_practice_resource_gets_no_expiry_reminder(session: Session) -> None:
    student_id = uuid.uuid4()
    today = date(2026, 8, 25)
    request = VMRequest(
        user_id=student_id,
        reason="quick practice",
        resource_type="lxc",
        hostname="practice-abc-node",
        password="test-password",
        request_kind="quick_template",
        status=VMRequestStatus.approved,
        created_at=datetime(2026, 8, 1, 0, 0),
    )
    session.add(request)
    session.flush()
    session.add(
        Resource(
            vmid=501,
            user_id=student_id,
            request_id=request.id,
            environment_type="LXC",
            expiry_date=today + timedelta(days=1),
            created_at=datetime(2026, 8, 1),
        )
    )
    session.commit()

    rows = reminder_service.list_student_reminders(
        session, user_id=student_id, now=datetime(2026, 8, 25, 1, 0)
    )
    assert not any(row.id.startswith("resource-expiry:501:") for row in rows)


def test_expiry_reminder_uses_utc_midnight_cutoff(session: Session) -> None:
    student_id = uuid.uuid4()
    expiry = date(2026, 8, 25)
    session.add(
        Resource(
            vmid=601,
            user_id=student_id,
            environment_type="LXC",
            expiry_date=expiry,
            created_at=datetime(2026, 8, 1),
        )
    )
    session.commit()

    # 台北 04:00（尚未到 08:00 截止）：文案要標出截止時刻
    [before] = reminder_service.list_student_reminders(
        session, user_id=student_id, now=datetime(2026, 8, 24, 20, 0, tzinfo=UTC)
    )
    assert "08:00" in before.description
    assert before.occurred_at == datetime(2026, 8, 25, 0, 0, tzinfo=UTC)

    # 台北 10:00（已過 08:00 截止）：不能再寫「今天到期」
    [after] = reminder_service.list_student_reminders(
        session, user_id=student_id, now=datetime(2026, 8, 25, 2, 0, tzinfo=UTC)
    )
    assert after.description.startswith("已到期")
    assert after.occurred_at == datetime(2026, 8, 25, 0, 0, tzinfo=UTC)


def test_punycode_hostname_is_decoded_in_reminders(session: Session) -> None:
    student_id = uuid.uuid4()
    today = date(2026, 8, 25)
    request = VMRequest(
        user_id=student_id,
        reason="lab",
        resource_type="lxc",
        hostname=to_punycode_hostname("資料庫作業"),
        password="test-password",
        status=VMRequestStatus.approved,
        reviewed_at=datetime(2026, 8, 24, 1, 0),
        created_at=datetime(2026, 8, 1, 0, 0),
    )
    session.add(request)
    session.flush()
    session.add(
        Resource(
            vmid=602,
            user_id=student_id,
            request_id=request.id,
            environment_type="LXC",
            expiry_date=today + timedelta(days=1),
            created_at=datetime(2026, 8, 1),
        )
    )
    session.commit()

    rows = reminder_service.list_student_reminders(
        session, user_id=student_id, now=datetime(2026, 8, 25, 1, 0)
    )
    by_id = {row.id: row for row in rows}
    expiry_row = by_id[f"resource-expiry:602:{(today + timedelta(days=1)).isoformat()}"]
    assert "資料庫作業" in expiry_row.title
    assert "xn--" not in expiry_row.title
    review_row = by_id[f"request-review:{request.id}:approved"]
    assert "資料庫作業" in review_row.description
    assert "xn--" not in review_row.description


def test_class_task_reminders_use_class_timezone(session: Session) -> None:
    student_id = uuid.uuid4()
    # 2026-08-24 15:30 UTC：東京已是 08-25 00:30，台北還在 08-24 23:30
    now = datetime(2026, 8, 24, 15, 30, tzinfo=UTC)
    teaching_class = TeachingClass(
        name="Tokyo class",
        code="tokyo-a",
        term="2026-1",
        owner_id=uuid.uuid4(),
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        first_active_at=datetime(2026, 8, 1, 0, 0),
        timezone="Asia/Tokyo",
    )
    session.add(teaching_class)
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student_id))
    slot = TeachingClassScheduleSlot(
        class_id=teaching_class.id, weekday=1, start_time=time(9), end_time=time(11)
    )
    session.add(slot)
    session.flush()
    week_ids: dict[date, uuid.UUID] = {}
    for week_number, session_date in enumerate(
        (
            date(2026, 8, 24),
            date(2026, 8, 25),
            date(2026, 8, 26),
            date(2026, 8, 27),
            date(2026, 8, 28),
        ),
        start=1,
    ):
        week = TeachingClassWeek(
            class_id=teaching_class.id,
            slot_id=slot.id,
            week_number=week_number,
            session_date=session_date,
            title=f"Task {session_date.month}/{session_date.day}",
            status="published",
        )
        session.add(week)
        week_ids[session_date] = week.id
    session.commit()

    rows = reminder_service.list_student_reminders(session, user_id=student_id, now=now)
    tasks = {row.id: row for row in rows if row.kind == "class_task"}
    # 以班級（東京）今天為準：08-24 已過、08-28 還在兩天之外
    assert set(tasks) == {
        f"class-task:{week_ids[date(2026, 8, 25)]}",
        f"class-task:{week_ids[date(2026, 8, 26)]}",
        f"class-task:{week_ids[date(2026, 8, 27)]}",
    }
    today_task = tasks[f"class-task:{week_ids[date(2026, 8, 25)]}"]
    assert today_task.time_label == "今天"
    assert today_task.occurred_at.hour == 9
    assert today_task.occurred_at.utcoffset() == timedelta(hours=9)


def test_upcoming_reminders_sort_before_reviews_and_survive_cap(
    session: Session,
) -> None:
    student_id = uuid.uuid4()
    now = datetime(2026, 8, 25, 1, 0)
    session.add(
        Resource(
            vmid=701,
            user_id=student_id,
            environment_type="LXC",
            expiry_date=date(2026, 8, 25),
            created_at=datetime(2026, 8, 1),
        )
    )
    teaching_class = TeachingClass(
        name="Linux A",
        code="linux-a",
        term="2026-1",
        owner_id=uuid.uuid4(),
        start_date=date(2026, 8, 1),
        end_date=date(2026, 12, 31),
        first_active_at=datetime(2026, 8, 1, 0, 0),
    )
    session.add(teaching_class)
    session.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student_id))
    slot = TeachingClassScheduleSlot(
        class_id=teaching_class.id, weekday=2, start_time=time(9), end_time=time(11)
    )
    session.add(slot)
    session.flush()
    session.add(
        TeachingClassWeek(
            class_id=teaching_class.id,
            slot_id=slot.id,
            week_number=2,
            session_date=date(2026, 8, 26),
            title="Tomorrow task",
            status="published",
        )
    )
    reviewed_ids: list[uuid.UUID] = []
    for days_ago in range(1, 14):
        request = VMRequest(
            user_id=student_id,
            reason="lab",
            resource_type="lxc",
            hostname=f"reviewed-{days_ago}",
            password="test-password",
            status=VMRequestStatus.approved,
            reviewed_at=now - timedelta(days=days_ago),
            created_at=datetime(2026, 8, 1, 0, 0),
        )
        session.add(request)
        session.flush()
        reviewed_ids.append(request.id)
    session.commit()

    rows = reminder_service.list_student_reminders(session, user_id=student_id, now=now)
    assert len(rows) == 12
    assert rows[0].kind == "resource_expiry"
    assert rows[1].kind == "class_task"
    # 審核結果接在後面、由新到舊，最舊的兩筆被截掉
    assert [row.id for row in rows[2:]] == [
        f"request-review:{request_id}:approved" for request_id in reviewed_ids[:10]
    ]
