"""課表存檔與課次產生：一個班級可以有好幾個每週時段，課次一次上課一列。

內容（主題、教材、AI 導師檢查）跟著「第幾週＋哪個時段」走：改時段的星期只搬
日期，新增時段多出空的課次，會少掉的課次只有空的才刪。
"""

import uuid
from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlmodel import Session, select

from app.exceptions import BadRequestError
from app.models import (
    TeacherJudgeSession,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassTaskFile,
    TeachingClassWeek,
)
from app.schemas.teaching_class import ScheduleSlotIn
from app.services.teaching import class_lifecycle_service as svc
from app.services.teaching import class_schedule_service
from tests.utils.sqlite import sqlite_engine

MON, TUE, WED, THU, FRI = 0, 1, 2, 3, 4


def _now_is(monkeypatch, moment: datetime) -> None:
    monkeypatch.setattr(svc, "get_datetime_utc", lambda: moment)


@pytest.fixture(autouse=True)
def _before_term(monkeypatch):
    """這裡的班級都排在 2026 年 9 月：把「現在」固定在開學前，課表才不會被當成已經結束。"""
    _now_is(monkeypatch, datetime(2026, 9, 1, tzinfo=UTC))


@pytest.fixture
def db():
    engine = sqlite_engine(
        tables=[
            TeachingClass.__table__,  # type: ignore[arg-type]
            TeachingClassScheduleSlot.__table__,  # type: ignore[arg-type]
            TeachingClassWeek.__table__,  # type: ignore[arg-type]
            TeachingClassTaskFile.__table__,  # type: ignore[arg-type]
            TeacherJudgeSession.__table__,  # type: ignore[arg-type]
        ]
    )
    with Session(engine) as session:
        yield session


def _class(db: Session, *, start=date(2026, 9, 7), end=date(2026, 9, 20)) -> TeachingClass:
    # 2026-09-07 是週一
    item = TeachingClass(
        owner_id=uuid.uuid4(),
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=start,
        end_date=end,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _slot(weekday, start=time(13, 10), end=time(16, 0), *, id=None) -> ScheduleSlotIn:
    return ScheduleSlotIn(id=id, weekday=weekday, start_time=start, end_time=end)


def _slots(db: Session, item: TeachingClass) -> dict[int, TeachingClassScheduleSlot]:
    """星期幾 → 時段（這些測試每個星期最多一段）。"""
    return {row.weekday: row for row in class_schedule_service.list_slots(db, item.id)}


def _keep(db: Session, item: TeachingClass, **changes) -> list[ScheduleSlotIn]:
    """把目前的時段原樣送回去，``changes`` 是 ``tue=WED`` 這種「哪一段改到星期幾」。"""
    moved = {globals()[name.upper()]: weekday for name, weekday in changes.items()}
    return [
        _slot(moved.get(row.weekday, row.weekday), row.start_time, row.end_time, id=row.id)
        for row in class_schedule_service.list_slots(db, item.id)
    ]


def _rows(db: Session, item: TeachingClass):
    weekdays = {row.id: row.weekday for row in class_schedule_service.list_slots(db, item.id)}
    weeks = db.exec(
        select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)
    ).all()
    return sorted(
        (week.session_date, week.week_number, weekdays[week.slot_id], week.title)
        for week in weeks
    )


def _titled(db: Session, item: TeachingClass, day: date, title: str) -> TeachingClassWeek:
    week = db.exec(
        select(TeachingClassWeek).where(
            TeachingClassWeek.class_id == item.id,
            TeachingClassWeek.session_date == day,
        )
    ).one()
    week.title = title
    db.add(week)
    db.commit()
    return week


# ─── 建立 ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "slots",
    [
        [],
        [_slot(TUE, time(13, 0), time(13, 0))],
        [_slot(TUE, time(9, 0), time(12, 0)), _slot(TUE, time(11, 0), time(14, 0))],
        [_slot(day % 7, time(8 + day // 7), time(9 + day // 7)) for day in range(8)],
    ],
    ids=["no slot", "ends when it starts", "overlap on one day", "too many"],
)
def test_unusable_slots_are_rejected_before_anything_is_written(db, slots):
    item = _class(db)

    with pytest.raises(BadRequestError):
        svc.save_schedule(db, item, slots=slots)

    db.rollback()
    assert _slots(db, item) == {}
    assert _rows(db, item) == []


def test_end_date_before_start_date_is_rejected(db):
    item = _class(db, start=date(2026, 9, 20), end=date(2026, 9, 7))

    with pytest.raises(BadRequestError):
        svc.save_schedule(db, item, slots=[_slot(TUE)])


def test_moving_the_end_date_into_the_past_keeps_the_saved_schedule(db, monkeypatch):
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE)])
    before = _rows(db, item)
    # 開學一週後，老師把結束日改成已經過去的 9/13；時段不動
    _now_is(monkeypatch, datetime(2026, 9, 14, tzinfo=UTC))
    item.end_date = date(2026, 9, 13)

    with pytest.raises(BadRequestError):
        svc.save_schedule(db, item)

    db.rollback()
    assert item.end_date == date(2026, 9, 20)
    assert _rows(db, item) == before


# ─── 修改課表 ─────────────────────────────────────────────────────────────────


def _give_title(db, week):
    week.title = "systemd"
    db.add(week)


def _publish(db, week):
    week.status = "published"
    db.add(week)


def _attach_file(db, week):
    db.add(TeachingClassTaskFile(week_id=week.id, filename="lab.pdf"))


def _attach_judge_session(db, week):
    db.add(
        TeacherJudgeSession(
            teaching_class_id=week.class_id,
            teaching_class_week_id=week.id,
            title="第 2 週檢查",
        )
    )


@pytest.mark.parametrize(
    "fill",
    [_give_title, _publish, _attach_file, _attach_judge_session],
    ids=["title", "published", "file", "AI judge session"],
)
def test_removing_a_slot_whose_meeting_has_content_is_rejected(db, fill):
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU)])
    thursday_week = db.exec(
        select(TeachingClassWeek).where(
            TeachingClassWeek.session_date == date(2026, 9, 17)
        )
    ).one()
    fill(db, thursday_week)
    db.commit()
    tuesday = _slots(db, item)[TUE]

    with pytest.raises(BadRequestError) as caught:
        svc.save_schedule(db, item, slots=[_slot(TUE, id=tuesday.id)])

    # 訊息要講得出是哪一次上課
    assert "2026-09-17" in caught.value.message
    db.rollback()
    assert sorted(_slots(db, item)) == [TUE, THU]
    assert len(_rows(db, item)) == 4


# ─── 改時段或期間：每個時段的第 n 次上課還是第 n 次 ──────────────────────────
# 既有課次逐個時段對應：同一個時段的第 n 次上課，對到新課表裡這個時段的第 n 次。
# 週次從「所有時段裡第一次上課」那一週算起（週三開學、只上週一時是 9/7 那週；
# 加上週五就提前到 9/4 那週），別的時段一改就可能整串差一週，所以不拿週次比對；
# 週次跟著新課表重編。


def _term_from_wednesday(db: Session) -> TeachingClass:
    # 2026-09-02 是週三，10-31 是週六
    return _class(db, start=date(2026, 9, 2), end=date(2026, 10, 31))


def _mondays(first: int) -> list[tuple[date, int, int, str]]:
    """9/7 到 10/26 的八個週一，週次從 ``first`` 起算，都還沒有內容。"""
    return [
        (date(2026, 9, 7) + timedelta(weeks=index), first + index, MON, "")
        for index in range(8)
    ]


def _weekly(first_day: date, count: int, weekday: int, titles=None):
    """從 ``first_day`` 起每週一次、共 ``count`` 次的課次，週次從 1 起算。

    ``titles`` 是「第幾次（從 1 起算）→ 主題」，其餘沒有內容。
    """
    titles = titles or {}
    return [
        (first_day + timedelta(weeks=index), index + 1, weekday, titles.get(index + 1, ""))
        for index in range(count)
    ]


def _term_from_friday(db: Session) -> TeachingClass:
    # 2026-09-04 是週五
    return _class(db, start=date(2026, 9, 4), end=date(2026, 10, 31))


def test_moving_the_only_slot_into_fewer_meetings_drops_the_last_lesson(db):
    item = _term_from_friday(db)
    svc.save_schedule(db, item, slots=[_slot(FRI)])
    _titled(db, item, date(2026, 9, 4), "開學")
    _titled(db, item, date(2026, 10, 23), "期末")

    # 週五改週四：開學那週的週四（9/3）在開始日之前，週四比週五少一次
    svc.save_schedule(db, item, slots=_keep(db, item, fri=THU))

    assert _rows(db, item) == _weekly(
        date(2026, 9, 10), 8, THU, {1: "開學", 8: "期末"}
    )


# ─── 同時改課表 ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("action", ["save_schedule", "generate_weeks"])
def test_the_class_is_locked_before_its_schedule_is_read(db, monkeypatch, action):
    """鎖住班級之後才讀時段：兩個同時送出的修改才會一前一後，後到的看得到先到的。"""
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE)])
    slots = _keep(db, item)
    events: list[str] = []
    real_list = class_schedule_service.list_slots
    real_lock = getattr(svc, "_lock_schedule", None)

    def list_slots(session, class_id):
        events.append("read slots")
        return real_list(session, class_id)

    def lock(session, locked):
        events.append("lock")
        real_lock(session, locked)

    monkeypatch.setattr(class_schedule_service, "list_slots", list_slots)
    monkeypatch.setattr(svc, "_lock_schedule", lock, raising=False)

    if action == "save_schedule":
        svc.save_schedule(db, item, slots=[*slots, _slot(THU)])
    else:
        svc.generate_weeks(db, item)

    assert events[0] == "lock"
    assert "read slots" in events


def test_a_schedule_saved_while_waiting_for_the_lock_is_where_this_save_starts(
    db, monkeypatch
):
    """另一個請求在這邊等鎖時先存了課表：這邊照它存好的時段與課次往下改，
    以這邊送來的完整時段清單為準，不會多出兩段時段，也不會用舊的週次改號。"""
    item = _term_from_wednesday(db)
    svc.save_schedule(db, item, slots=[_slot(MON)])
    first = _titled(db, item, date(2026, 9, 7), "Linux 權限")
    # 這邊的表單是在對方存檔之前打開的：只有週一，再加週二
    ours = [*_keep(db, item), _slot(TUE)]
    _rows(db, item)  # 舊的課次（週一 1–8 週）留在這個 session 裡
    real_lock = svc._lock_schedule

    def other_request_saves_first(session, locked):
        if session is db:
            with Session(db.get_bind()) as other:
                theirs = other.get(TeachingClass, item.id)
                svc.save_schedule(other, theirs, slots=[*_keep(other, theirs), _slot(FRI)])
        real_lock(session, locked)

    monkeypatch.setattr(svc, "_lock_schedule", other_request_saves_first)

    svc.save_schedule(db, item, slots=ours)

    db.expire_all()
    assert sorted(_slots(db, item)) == [MON, TUE]
    rows = _rows(db, item)
    expected = _mondays(1)
    expected[0] = (date(2026, 9, 7), 1, MON, "Linux 權限")
    assert [row for row in rows if row[2] == MON] == expected
    assert [row[:2] for row in rows if row[2] == TUE][:2] == [
        (date(2026, 9, 8), 1),
        (date(2026, 9, 15), 2),
    ]
    assert db.get(TeachingClassWeek, first.id).week_number == 1


def test_slot_id_from_another_class_is_rejected(db):
    item = _class(db)
    other = _class(db)
    svc.save_schedule(db, other, slots=[_slot(TUE)])
    foreign = _slots(db, other)[TUE]

    with pytest.raises(BadRequestError):
        svc.save_schedule(db, item, slots=[_slot(TUE, id=foreign.id)])


# ─── 延長、重新產生 ───────────────────────────────────────────────────────────


def test_generate_weeks_after_extending_adds_meetings_for_every_slot(db):
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU)])
    _titled(db, item, date(2026, 9, 8), "Linux 權限")

    item.end_date = date(2026, 9, 27)
    svc.generate_weeks(db, item)

    assert _rows(db, item) == [
        (date(2026, 9, 8), 1, TUE, "Linux 權限"),
        (date(2026, 9, 10), 1, THU, ""),
        (date(2026, 9, 15), 2, TUE, ""),
        (date(2026, 9, 17), 2, THU, ""),
        (date(2026, 9, 22), 3, TUE, ""),
        (date(2026, 9, 24), 3, THU, ""),
    ]


def test_generate_weeks_rejects_a_course_longer_than_two_years(db):
    item = _class(db, end=date(2036, 9, 23))

    with pytest.raises(BadRequestError):
        svc.generate_weeks(db, item)
