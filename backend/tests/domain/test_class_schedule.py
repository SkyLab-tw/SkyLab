"""班級課表的純計算：每週時段、每次上課、開關機時段。"""

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from app.domain.class_schedule import (
    Slot,
    class_end_at,
    list_meetings,
    meeting_label_detail,
    next_boot_window,
    session_for_now,
    slot_problem,
    upcoming_boot_windows,
)

TAIPEI = ZoneInfo("Asia/Taipei")
NEW_YORK = ZoneInfo("America/New_York")

# 2026-09-07 是週一
MON, TUE, WED, THU, FRI = 0, 1, 2, 3, 4
TUE_PM = Slot(weekday=TUE, start_time=time(13, 10), end_time=time(16, 0))
THU_AM = Slot(weekday=THU, start_time=time(9, 10), end_time=time(12, 0))


def _local(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=TAIPEI)


def _rows(meetings):
    return [(m.week_number, m.slot_index, m.session_date) for m in meetings]


# ─── 時段檢查 ─────────────────────────────────────────────────────────────────


def test_no_slots_is_a_problem():
    assert slot_problem([]) == "no_slots"


def test_two_slots_on_the_same_day_may_touch():
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(12, 0))
    afternoon = Slot(weekday=TUE, start_time=time(12, 0), end_time=time(15, 0))
    assert slot_problem([morning, afternoon]) is None


# ─── 每次上課 ─────────────────────────────────────────────────────────────────


def test_two_slots_on_one_day_are_ordered_by_start_time():
    afternoon = Slot(weekday=TUE, start_time=time(14, 0), end_time=time(16, 0))
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(11, 0))
    meetings = list_meetings(date(2026, 9, 8), date(2026, 9, 8), [afternoon, morning])
    assert _rows(meetings) == [(1, 1, date(2026, 9, 8)), (1, 0, date(2026, 9, 8))]


def test_range_without_any_class_day_has_no_meetings():
    # 每週二上課、期間只有週三到週四
    assert list_meetings(date(2026, 9, 9), date(2026, 9, 10), [TUE_PM]) == []


# ─── 開關機時段 ───────────────────────────────────────────────────────────────


def _window(now, *, slots=(TUE_PM,), start=date(2026, 9, 7), end=date(2026, 9, 30), lead=10, grace=30):
    return next_boot_window(
        slots=list(slots),
        start_date=start,
        end_date=end,
        timezone=TAIPEI,
        lead_minutes=lead,
        grace_minutes=grace,
        now=now,
    )


def test_after_the_window_ends_the_next_meeting_is_returned():
    window = _window(_local(2026, 9, 8, 16, 30))
    assert window == (_local(2026, 9, 15, 13, 0), _local(2026, 9, 15, 16, 30))


def test_touching_windows_are_merged():
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(12, 0))
    afternoon = Slot(weekday=TUE, start_time=time(12, 40), end_time=time(15, 0))
    window = _window(_local(2026, 9, 8, 8), slots=[morning, afternoon])
    assert window == (_local(2026, 9, 8, 8, 50), _local(2026, 9, 8, 15, 30))


def test_grace_past_midnight_keeps_the_window_open_the_next_day():
    late = Slot(weekday=TUE, start_time=time(21, 0), end_time=time(23, 30))
    window = _window(_local(2026, 9, 9, 1), slots=[late], grace=240)
    assert window == (_local(2026, 9, 8, 20, 50), _local(2026, 9, 9, 3, 30))


def test_boot_window_straddling_a_dst_gap_applies_lead_and_grace_after_normalizing():
    # 同一段 02:30–03:10 帶 lead=15、grace=30：先把換算後的 07:10、07:30
    # 正規化成起迄，再減 lead、加 grace，結果是 06:55–08:00 UTC。先套
    # 緩衝再對調會得到 07:15–07:40，完全錯過 07:10 的開頭。
    slot = Slot(weekday=6, start_time=time(2, 30), end_time=time(3, 10))
    windows = upcoming_boot_windows(
        slots=[slot],
        start_date=date(2026, 3, 8),
        end_date=date(2026, 3, 8),
        timezone=NEW_YORK,
        lead_minutes=15,
        grace_minutes=30,
        now=datetime(2026, 3, 8, 0, 0, tzinfo=UTC),
        count=5,
    )
    assert windows == [
        (datetime(2026, 3, 8, 6, 55, tzinfo=UTC), datetime(2026, 3, 8, 8, 0, tzinfo=UTC))
    ]


# ─── 班級到期時間 ─────────────────────────────────────────────────────────────


def test_class_without_slots_ends_when_the_end_date_is_over():
    assert class_end_at(date(2026, 9, 30), [], TAIPEI) == _local(2026, 10, 1, 0, 0)


# ─── 學生端：最近的那一次上課 ─────────────────────────────────────────────────


def _session(now, slots=(TUE_PM, THU_AM), start=date(2026, 9, 7), end=date(2026, 9, 30)):
    found = session_for_now(start, end, list(slots), now)
    return None if found is None else (found.session_date, found.slot_index, found.state)


def test_during_class_it_is_now():
    assert _session(_local(2026, 9, 8, 14)) == (date(2026, 9, 8), 0, "now")
    assert _session(_local(2026, 9, 8, 16, 0)) == (date(2026, 9, 8), 0, "now")


def test_second_class_today_takes_over_once_the_first_is_done():
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(11, 0))
    afternoon = Slot(weekday=TUE, start_time=time(14, 0), end_time=time(16, 0))
    assert _session(_local(2026, 9, 8, 12), [morning, afternoon]) == (
        date(2026, 9, 8), 1, "later",
    )
    assert _session(_local(2026, 9, 8, 17), [morning, afternoon]) == (
        date(2026, 9, 8), 1, "ended",
    )


def test_day_without_class_points_at_the_next_meeting():
    # 週三：下一次是週四上午那個時段
    assert _session(_local(2026, 9, 9, 10)) == (date(2026, 9, 10), 1, "available")


# ─── 課次的標示要帶多少資訊 ────────────────────────────────────────────────────


def test_two_slots_on_the_same_day_also_need_the_time():
    tue_am = Slot(weekday=TUE, start_time=time(9, 10), end_time=time(12, 0))

    assert meeting_label_detail([tue_am, TUE_PM, THU_AM], TUE_PM) == "weekday_time"
    # 同一班裡別天只有一段的，只帶星期就分得出來
    assert meeting_label_detail([tue_am, TUE_PM, THU_AM], THU_AM) == "weekday"
