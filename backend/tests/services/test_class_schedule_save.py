"""課表存檔與課次產生：一個班級可以有好幾個每週時段，課次一次上課一列。

內容（主題、教材、AI 導師檢查）跟著「第幾週＋哪個時段」走：改時段的星期只搬
日期，新增時段多出空的課次，會少掉的課次只有空的才刪。
"""

import uuid
from datetime import UTC, date, datetime, time, timedelta

import pytest
from sqlalchemy import event
from sqlmodel import Session, SQLModel, create_engine, select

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

MON, TUE, WED, THU, FRI = 0, 1, 2, 3, 4


def _now_is(monkeypatch, moment: datetime) -> None:
    monkeypatch.setattr(svc, "get_datetime_utc", lambda: moment)


@pytest.fixture(autouse=True)
def _before_term(monkeypatch):
    """這裡的班級都排在 2026 年 9 月：把「現在」固定在開學前，課表才不會被當成已經結束。"""
    _now_is(monkeypatch, datetime(2026, 9, 1, tzinfo=UTC))


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(
        engine,
        tables=[
            TeachingClass.__table__,  # type: ignore[arg-type]
            TeachingClassScheduleSlot.__table__,  # type: ignore[arg-type]
            TeachingClassWeek.__table__,  # type: ignore[arg-type]
            TeachingClassTaskFile.__table__,  # type: ignore[arg-type]
            TeacherJudgeSession.__table__,  # type: ignore[arg-type]
        ],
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


def test_two_slots_give_one_row_per_meeting(db):
    item = _class(db)

    svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU, time(9, 10), time(12, 0))])

    assert _rows(db, item) == [
        (date(2026, 9, 8), 1, TUE, ""),
        (date(2026, 9, 10), 1, THU, ""),
        (date(2026, 9, 15), 2, TUE, ""),
        (date(2026, 9, 17), 2, THU, ""),
    ]
    stored = _slots(db, item)
    assert (stored[THU].start_time, stored[THU].end_time) == (time(9, 10), time(12, 0))
    assert (stored[TUE].start_time, stored[TUE].end_time) == (time(13, 10), time(16, 0))


def test_single_slot_is_numbered_like_before(db):
    item = _class(db, end=date(2026, 9, 28))

    svc.save_schedule(db, item, slots=[_slot(WED)])

    assert _rows(db, item) == [
        (date(2026, 9, 9), 1, WED, ""),
        (date(2026, 9, 16), 2, WED, ""),
        (date(2026, 9, 23), 3, WED, ""),
    ]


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


def test_range_without_any_class_day_is_rejected(db):
    # 每週二上課、期間只有週三到週四：一次課都沒有
    item = _class(db, start=date(2026, 9, 9), end=date(2026, 9, 10))

    with pytest.raises(BadRequestError):
        svc.save_schedule(db, item, slots=[_slot(TUE)])

    db.rollback()
    assert _slots(db, item) == {}


def test_end_date_before_start_date_is_rejected(db):
    item = _class(db, start=date(2026, 9, 20), end=date(2026, 9, 7))

    with pytest.raises(BadRequestError):
        svc.save_schedule(db, item, slots=[_slot(TUE)])


def test_schedule_that_is_already_over_is_rejected_before_anything_is_written(
    db, monkeypatch
):
    """結束時間已過的班級，排程器下一輪就封存、回收機器：存檔前就擋下。"""
    item = _class(db)  # 2026-09-07 ～ 09-20
    # 最晚 16:00 下課：2026-09-20 16:00 台北時間（08:00 UTC）一到班級就結束
    _now_is(monkeypatch, datetime(2026, 9, 20, 8, 0, tzinfo=UTC))

    with pytest.raises(BadRequestError) as error:
        svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU, time(9, 10), time(12, 0))])

    assert "結束時間已經過了" in str(error.value)
    db.rollback()
    assert _slots(db, item) == {}
    assert _rows(db, item) == []


def test_schedule_ending_later_today_can_still_be_saved(db, monkeypatch):
    item = _class(db)
    # 早上那段 12:00 已經下課，下午那段 16:00 還沒到
    _now_is(monkeypatch, datetime(2026, 9, 20, 7, 59, tzinfo=UTC))

    svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU, time(9, 10), time(12, 0))])

    assert set(_slots(db, item)) == {TUE, THU}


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


def test_moving_a_slot_to_another_weekday_keeps_its_content(db):
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU)])
    _titled(db, item, date(2026, 9, 8), "Linux 權限")
    _titled(db, item, date(2026, 9, 17), "systemd")

    svc.save_schedule(db, item, slots=_keep(db, item, tue=WED))

    assert _rows(db, item) == [
        (date(2026, 9, 9), 1, WED, "Linux 權限"),
        (date(2026, 9, 10), 1, THU, ""),
        (date(2026, 9, 16), 2, WED, ""),
        (date(2026, 9, 17), 2, THU, "systemd"),
    ]


def test_adding_a_slot_adds_empty_meetings_and_leaves_the_rest(db):
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE)])
    kept = _titled(db, item, date(2026, 9, 15), "SSH 金鑰")

    svc.save_schedule(db, item, slots=[*_keep(db, item), _slot(THU)])

    assert _rows(db, item) == [
        (date(2026, 9, 8), 1, TUE, ""),
        (date(2026, 9, 10), 1, THU, ""),
        (date(2026, 9, 15), 2, TUE, "SSH 金鑰"),
        (date(2026, 9, 17), 2, THU, ""),
    ]
    # 同一列：掛在這一列上的教材與 AI 導師檢查才不會斷
    assert db.get(TeachingClassWeek, kept.id).session_date == date(2026, 9, 15)


def test_removing_a_slot_deletes_its_empty_meetings(db):
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU)])
    _titled(db, item, date(2026, 9, 8), "Linux 權限")
    tuesday = _slots(db, item)[TUE]

    svc.save_schedule(db, item, slots=[_slot(TUE, id=tuesday.id)])

    assert list(_slots(db, item)) == [TUE]
    assert _rows(db, item) == [
        (date(2026, 9, 8), 1, TUE, "Linux 權限"),
        (date(2026, 9, 15), 2, TUE, ""),
    ]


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


def test_shortening_the_course_drops_empty_meetings_at_the_end(db):
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU)])

    item.end_date = date(2026, 9, 15)
    svc.save_schedule(db, item, slots=_keep(db, item))

    assert [row[0] for row in _rows(db, item)] == [
        date(2026, 9, 8),
        date(2026, 9, 10),
        date(2026, 9, 15),
    ]


def test_shortening_past_a_meeting_with_content_is_rejected(db):
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU)])
    _titled(db, item, date(2026, 9, 17), "systemd")

    item.end_date = date(2026, 9, 15)
    with pytest.raises(BadRequestError):
        svc.save_schedule(db, item, slots=_keep(db, item))

    db.rollback()
    assert len(_rows(db, item)) == 4


# ─── 改時段或期間：每個時段的第 n 次上課還是第 n 次 ──────────────────────────
# 既有課次逐個時段對應：同一個時段的第 n 次上課，對到新課表裡這個時段的第 n 次。
# 週次從「所有時段裡第一次上課」那一週算起（週三開學、只上週一時是 9/7 那週；
# 加上週五就提前到 9/4 那週），別的時段一改就可能整串差一週，所以不拿週次比對；
# 週次跟著新課表重編。


def _term_from_wednesday(db: Session) -> TeachingClass:
    # 2026-09-02 是週三，10-31 是週六
    return _class(db, start=date(2026, 9, 2), end=date(2026, 10, 31))


def _published(db: Session, item: TeachingClass, day: date, title: str) -> TeachingClassWeek:
    week = _titled(db, item, day, title)
    week.status = "published"
    db.add(week)
    db.commit()
    return week


def _mondays(first: int) -> list[tuple[date, int, int, str]]:
    """9/7 到 10/26 的八個週一，週次從 ``first`` 起算，都還沒有內容。"""
    return [
        (date(2026, 9, 7) + timedelta(weeks=index), first + index, MON, "")
        for index in range(8)
    ]


def test_adding_a_slot_that_starts_week_one_earlier_keeps_the_other_meetings(db):
    item = _term_from_wednesday(db)
    svc.save_schedule(db, item, slots=[_slot(MON)])
    assert [row[:2] for row in _rows(db, item)] == [row[:2] for row in _mondays(1)]
    first = _published(db, item, date(2026, 9, 7), "Linux 權限")
    later = _titled(db, item, date(2026, 10, 26), "期末")

    svc.save_schedule(db, item, slots=[*_keep(db, item), _slot(FRI)])

    rows = _rows(db, item)
    mondays = [row for row in rows if row[2] == MON]
    expected = _mondays(2)
    expected[0] = (date(2026, 9, 7), 2, MON, "Linux 權限")
    expected[-1] = (date(2026, 10, 26), 9, MON, "期末")
    assert mondays == expected
    fridays = [row for row in rows if row[2] == FRI]
    assert fridays[0] == (date(2026, 9, 4), 1, FRI, "")
    assert [row[1] for row in fridays] == list(range(1, 10))
    assert all(row[3] == "" for row in fridays)
    # 同一列：掛在這一列上的教材與 AI 導師檢查才不會斷
    kept = db.get(TeachingClassWeek, first.id)
    assert (kept.session_date, kept.week_number, kept.status) == (
        date(2026, 9, 7),
        2,
        "published",
    )
    assert db.get(TeachingClassWeek, later.id).session_date == date(2026, 10, 26)


def test_removing_the_slot_that_started_week_one_brings_the_numbers_back(db):
    item = _term_from_wednesday(db)
    svc.save_schedule(db, item, slots=[_slot(MON), _slot(FRI)])
    first_monday = _published(db, item, date(2026, 9, 7), "Linux 權限")
    assert first_monday.week_number == 2
    monday = _slots(db, item)[MON]

    svc.save_schedule(db, item, slots=[_slot(MON, id=monday.id)])

    expected = _mondays(1)
    expected[0] = (date(2026, 9, 7), 1, MON, "Linux 權限")
    assert _rows(db, item) == expected
    assert db.get(TeachingClassWeek, first_monday.id).status == "published"


def _weekly(first_day: date, count: int, weekday: int, titles=None):
    """從 ``first_day`` 起每週一次、共 ``count`` 次的課次，週次從 1 起算。

    ``titles`` 是「第幾次（從 1 起算）→ 主題」，其餘沒有內容。
    """
    titles = titles or {}
    return [
        (first_day + timedelta(weeks=index), index + 1, weekday, titles.get(index + 1, ""))
        for index in range(count)
    ]


def _week_ids(db: Session, item: TeachingClass) -> set[uuid.UUID]:
    return {
        week.id
        for week in db.exec(
            select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)
        ).all()
    }


def test_moving_the_only_slot_keeps_the_nth_lesson_the_nth_lesson(db):
    item = _term_from_wednesday(db)
    svc.save_schedule(db, item, slots=[_slot(MON)])
    first = _titled(db, item, date(2026, 9, 7), "Linux 權限")
    _titled(db, item, date(2026, 10, 26), "期末")
    before_ids = _week_ids(db, item)

    # 週一改週四：第一個週四是 9/3，比第一個週一早；期間內週四多一次
    svc.save_schedule(db, item, slots=_keep(db, item, mon=THU))

    assert _rows(db, item) == _weekly(
        date(2026, 9, 3), 9, THU, {1: "Linux 權限", 8: "期末"}
    )
    assert db.get(TeachingClassWeek, first.id).session_date == date(2026, 9, 3)
    # 多出來的是最後一個週四，是新的一列
    (added,) = _week_ids(db, item) - before_ids
    assert db.get(TeachingClassWeek, added).session_date == date(2026, 10, 29)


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


def test_dropping_a_last_lesson_with_content_changes_nothing(db):
    item = _term_from_friday(db)
    svc.save_schedule(db, item, slots=[_slot(FRI)])
    _titled(db, item, date(2026, 9, 4), "開學")
    _titled(db, item, date(2026, 10, 30), "期末考")
    before = _rows(db, item)

    with pytest.raises(BadRequestError) as caught:
        svc.save_schedule(db, item, slots=_keep(db, item, fri=THU))

    # 列的是會少掉的那一課（最後一課）的日期
    assert "2026-10-30" in caught.value.message
    assert "2026-09-04" not in caught.value.message
    db.rollback()
    assert _rows(db, item) == before
    assert list(_slots(db, item)) == [FRI]


def _fridays(db: Session, item: TeachingClass):
    friday = _slots(db, item)[FRI].id
    return sorted(
        (week.session_date, week.week_number, week.id, week.title, week.status)
        for week in db.exec(
            select(TeachingClassWeek).where(
                TeachingClassWeek.class_id == item.id,
                TeachingClassWeek.slot_id == friday,
            )
        ).all()
    )


def test_moving_one_of_two_slots_leaves_the_other_one_alone(db):
    item = _term_from_wednesday(db)
    svc.save_schedule(db, item, slots=[_slot(MON), _slot(FRI)])
    first_monday = _titled(db, item, date(2026, 9, 7), "Linux 權限")
    _published(db, item, date(2026, 9, 4), "開學")
    fridays = _fridays(db, item)

    svc.save_schedule(db, item, slots=_keep(db, item, mon=THU))

    rows = _rows(db, item)
    # 週一那一串的第 n 課落在第 n 個週四；九個週四比八個週一多出最後一個
    assert [row for row in rows if row[2] == THU] == _weekly(
        date(2026, 9, 3), 9, THU, {1: "Linux 權限"}
    )
    assert db.get(TeachingClassWeek, first_monday.id).session_date == date(2026, 9, 3)
    assert _fridays(db, item) == fridays


def test_moving_the_start_date_of_two_slots_drops_the_last_meeting_that_no_longer_fits(db):
    item = _term_from_wednesday(db)
    svc.save_schedule(db, item, slots=[_slot(MON), _slot(FRI)])
    _titled(db, item, date(2026, 9, 7), "Linux 權限")
    _titled(db, item, date(2026, 9, 4), "開學")

    # 開學改到 9/7（週一）：9/4 已經不在期間內，週五少一次，週一的次數不變
    item.start_date = date(2026, 9, 7)
    svc.save_schedule(db, item, slots=_keep(db, item))

    rows = _rows(db, item)
    assert [row for row in rows if row[2] == MON] == _weekly(
        date(2026, 9, 7), 8, MON, {1: "Linux 權限"}
    )
    assert [row for row in rows if row[2] == FRI] == _weekly(
        date(2026, 9, 11), 8, FRI, {1: "開學"}
    )


def test_moving_the_start_date_keeps_the_nth_lesson_the_nth_lesson(db):
    # 時段沒動、只改期間：第 n 課還是第 n 課，日期整批往後
    item = _class(db, end=date(2026, 9, 27))
    svc.save_schedule(db, item, slots=[_slot(TUE)])
    _titled(db, item, date(2026, 9, 8), "Linux 權限")
    _titled(db, item, date(2026, 9, 22), "期末")

    item.start_date = date(2026, 9, 14)
    item.end_date = date(2026, 10, 4)
    svc.save_schedule(db, item, slots=_keep(db, item))

    assert _rows(db, item) == _weekly(
        date(2026, 9, 15), 3, TUE, {1: "Linux 權限", 3: "期末"}
    )


def test_saving_an_unchanged_schedule_writes_nothing(db):
    item = _term_from_wednesday(db)
    svc.save_schedule(db, item, slots=[_slot(MON)])
    _titled(db, item, date(2026, 9, 7), "Linux 權限")
    slots = _keep(db, item)
    writes: list[str] = []

    def record(_conn, _cursor, statement, *_args):
        if statement.lstrip().split(" ", 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(statement)

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", record)
    try:
        svc.save_schedule(db, item, slots=slots)
        svc.generate_weeks(db, item)
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert writes == []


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


def test_saving_without_slots_keeps_the_current_ones(db):
    # 只改期間（或其他欄位）、沒送時段：時段不動，課次照新的期間重算
    item = _class(db)
    svc.save_schedule(db, item, slots=[_slot(TUE), _slot(THU)])

    item.end_date = date(2026, 9, 24)
    svc.save_schedule(db, item)

    assert sorted(_slots(db, item)) == [TUE, THU]
    assert [row[0] for row in _rows(db, item)][-2:] == [date(2026, 9, 22), date(2026, 9, 24)]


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


def test_ordered_weeks_follow_the_calendar_then_the_start_time(db):
    item = _class(db, end=date(2026, 9, 13))
    svc.save_schedule(
        db,
        item,
        slots=[
            _slot(THU, time(14, 0), time(16, 0)),
            _slot(THU, time(9, 0), time(11, 0)),
            _slot(TUE),
        ],
    )
    starts = {row.id: row.start_time for row in class_schedule_service.list_slots(db, item.id)}

    weeks = class_schedule_service.ordered_weeks(db, item.id)

    assert [(week.session_date, starts[week.slot_id]) for week in weeks] == [
        (date(2026, 9, 8), time(13, 10)),
        (date(2026, 9, 10), time(9, 0)),
        (date(2026, 9, 10), time(14, 0)),
    ]
