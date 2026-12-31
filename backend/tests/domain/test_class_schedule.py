"""班級課表的純計算：每週時段、每次上課、開關機時段。"""

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

import pytest

from app.domain.class_schedule import (
    MAX_SLOTS,
    Slot,
    class_end_at,
    list_meetings,
    meeting_label_detail,
    next_boot_window,
    session_for_now,
    slot_problem,
    upcoming_boot_windows,
    week_one_monday,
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


def test_one_valid_slot_has_no_problem():
    assert slot_problem([TUE_PM]) is None


def test_no_slots_is_a_problem():
    assert slot_problem([]) == "no_slots"


def test_more_than_the_limit_is_a_problem():
    slots = [
        Slot(weekday=day % 7, start_time=time(8 + day // 7), end_time=time(9 + day // 7))
        for day in range(MAX_SLOTS + 1)
    ]
    assert slot_problem(slots) == "too_many_slots"


@pytest.mark.parametrize("end", [time(13, 10), time(9, 0)])
def test_end_must_be_after_start(end):
    slot = Slot(weekday=TUE, start_time=time(13, 10), end_time=end)
    assert slot_problem([slot]) == "end_not_after_start"


def test_two_slots_on_the_same_day_may_not_overlap():
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(12, 0))
    clash = Slot(weekday=TUE, start_time=time(11, 0), end_time=time(14, 0))
    assert slot_problem([morning, clash]) == "overlap"


def test_two_slots_on_the_same_day_may_touch():
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(12, 0))
    afternoon = Slot(weekday=TUE, start_time=time(12, 0), end_time=time(15, 0))
    assert slot_problem([morning, afternoon]) is None


def test_same_time_on_different_days_is_fine():
    assert slot_problem([TUE_PM, Slot(THU, TUE_PM.start_time, TUE_PM.end_time)]) is None


# ─── 每次上課 ─────────────────────────────────────────────────────────────────


def test_single_slot_meets_once_a_week_numbered_from_one():
    meetings = list_meetings(date(2026, 9, 7), date(2026, 9, 28), [TUE_PM])
    assert _rows(meetings) == [
        (1, 0, date(2026, 9, 8)),
        (2, 0, date(2026, 9, 15)),
        (3, 0, date(2026, 9, 22)),
    ]


def test_two_slots_give_two_meetings_per_week_in_date_order():
    # 時段清單的順序是週四、週二：課次仍照日期排，slot_index 指回原本的位置
    meetings = list_meetings(date(2026, 9, 7), date(2026, 9, 20), [THU_AM, TUE_PM])
    assert _rows(meetings) == [
        (1, 1, date(2026, 9, 8)),
        (1, 0, date(2026, 9, 10)),
        (2, 1, date(2026, 9, 15)),
        (2, 0, date(2026, 9, 17)),
    ]


def test_week_one_is_the_calendar_week_of_the_first_meeting():
    # 週三開學、每週二與週四：第一週只有週四，下週二算第二週
    meetings = list_meetings(date(2026, 9, 9), date(2026, 9, 17), [TUE_PM, THU_AM])
    assert _rows(meetings) == [
        (1, 1, date(2026, 9, 10)),
        (2, 0, date(2026, 9, 15)),
        (2, 1, date(2026, 9, 17)),
    ]


def test_start_date_whose_week_has_no_meeting_does_not_shift_numbering():
    # 週五開學、每週二上課：第一次上課那一週就是第 1 週
    meetings = list_meetings(date(2026, 9, 11), date(2026, 9, 22), [TUE_PM])
    assert _rows(meetings) == [(1, 0, date(2026, 9, 15)), (2, 0, date(2026, 9, 22))]


def test_two_slots_on_one_day_are_ordered_by_start_time():
    afternoon = Slot(weekday=TUE, start_time=time(14, 0), end_time=time(16, 0))
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(11, 0))
    meetings = list_meetings(date(2026, 9, 8), date(2026, 9, 8), [afternoon, morning])
    assert _rows(meetings) == [(1, 1, date(2026, 9, 8)), (1, 0, date(2026, 9, 8))]


def test_range_without_any_class_day_has_no_meetings():
    # 每週二上課、期間只有週三到週四
    assert list_meetings(date(2026, 9, 9), date(2026, 9, 10), [TUE_PM]) == []


def test_meetings_include_both_ends_of_the_range():
    meetings = list_meetings(date(2026, 9, 8), date(2026, 9, 15), [TUE_PM])
    assert [m.session_date for m in meetings] == [date(2026, 9, 8), date(2026, 9, 15)]


def test_max_weeks_stops_the_list():
    meetings = list_meetings(
        date(2026, 9, 7), date(2027, 9, 7), [TUE_PM, THU_AM], max_weeks=2
    )
    assert [m.week_number for m in meetings] == [1, 1, 2, 2]


def test_week_one_starts_on_the_monday_of_the_first_meeting():
    # 2026-09-02 是週三：只上週一的話第一次上課是 9/7，加上週五就提前到 9/4 那一週
    monday = Slot(weekday=MON, start_time=time(9, 0), end_time=time(12, 0))
    friday = Slot(weekday=FRI, start_time=time(9, 0), end_time=time(12, 0))
    assert week_one_monday(date(2026, 9, 2), date(2026, 10, 31), [monday]) == date(2026, 9, 7)
    assert week_one_monday(date(2026, 9, 2), date(2026, 10, 31), [monday, friday]) == date(
        2026, 8, 31
    )
    meetings = list_meetings(date(2026, 9, 2), date(2026, 10, 31), [monday, friday])
    assert _rows(meetings)[:2] == [(1, 1, date(2026, 9, 4)), (2, 0, date(2026, 9, 7))]


def test_week_one_does_not_exist_without_any_meeting():
    assert week_one_monday(date(2026, 9, 9), date(2026, 9, 10), [TUE_PM]) is None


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


def test_next_window_boots_early_and_stops_late():
    window = _window(_local(2026, 9, 7, 8))
    assert window == (_local(2026, 9, 8, 13, 0), _local(2026, 9, 8, 16, 30))
    assert window[0].tzinfo is UTC


def test_window_containing_now_is_returned():
    window = _window(_local(2026, 9, 8, 14))
    assert window == (_local(2026, 9, 8, 13, 0), _local(2026, 9, 8, 16, 30))


def test_after_the_window_ends_the_next_meeting_is_returned():
    window = _window(_local(2026, 9, 8, 16, 30))
    assert window == (_local(2026, 9, 15, 13, 0), _local(2026, 9, 15, 16, 30))


def test_slots_with_different_times_each_use_their_own():
    window = _window(_local(2026, 9, 8, 17), slots=[TUE_PM, THU_AM])
    assert window == (_local(2026, 9, 10, 9, 0), _local(2026, 9, 10, 12, 30))


def test_no_window_before_the_class_starts_other_than_the_first_meeting():
    # 現在離開學還很久：回的是開學後第一次上課，不是「這週二」
    window = _window(_local(2026, 8, 1, 9))
    assert window == (_local(2026, 9, 8, 13, 0), _local(2026, 9, 8, 16, 30))


def test_no_window_after_the_last_meeting():
    assert _window(_local(2026, 9, 29, 17)) is None


def test_no_window_when_the_range_has_no_class_day():
    assert _window(_local(2026, 9, 1, 9), start=date(2026, 9, 9), end=date(2026, 9, 10)) is None


def test_back_to_back_meetings_share_one_window():
    # 上午下課後 30 分鐘關機、下午上課前 10 分鐘開機：12:30 與 12:20 重疊，不要關了又開
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(12, 0))
    afternoon = Slot(weekday=TUE, start_time=time(12, 30), end_time=time(15, 0))
    window = _window(_local(2026, 9, 8, 8), slots=[morning, afternoon])
    assert window == (_local(2026, 9, 8, 8, 50), _local(2026, 9, 8, 15, 30))


def test_touching_windows_are_merged():
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(12, 0))
    afternoon = Slot(weekday=TUE, start_time=time(12, 40), end_time=time(15, 0))
    window = _window(_local(2026, 9, 8, 8), slots=[morning, afternoon])
    assert window == (_local(2026, 9, 8, 8, 50), _local(2026, 9, 8, 15, 30))


def test_separate_meetings_on_one_day_keep_separate_windows():
    morning = Slot(weekday=TUE, start_time=time(9, 0), end_time=time(11, 0))
    afternoon = Slot(weekday=TUE, start_time=time(14, 0), end_time=time(16, 0))
    assert _window(_local(2026, 9, 8, 8), slots=[morning, afternoon]) == (
        _local(2026, 9, 8, 8, 50),
        _local(2026, 9, 8, 11, 30),
    )
    assert _window(_local(2026, 9, 8, 12), slots=[morning, afternoon]) == (
        _local(2026, 9, 8, 13, 50),
        _local(2026, 9, 8, 16, 30),
    )


def test_grace_past_midnight_keeps_the_window_open_the_next_day():
    late = Slot(weekday=TUE, start_time=time(21, 0), end_time=time(23, 30))
    window = _window(_local(2026, 9, 9, 1), slots=[late], grace=240)
    assert window == (_local(2026, 9, 8, 20, 50), _local(2026, 9, 9, 3, 30))


def test_lead_before_midnight_starts_the_window_the_previous_day():
    early = Slot(weekday=TUE, start_time=time(0, 30), end_time=time(2, 0))
    window = _window(_local(2026, 9, 7, 23, 0), slots=[early], lead=120)
    assert window == (_local(2026, 9, 7, 22, 30), _local(2026, 9, 8, 2, 30))


def test_upcoming_windows_lists_the_next_few_in_order():
    windows = upcoming_boot_windows(
        slots=[TUE_PM, THU_AM],
        start_date=date(2026, 9, 7),
        end_date=date(2026, 9, 30),
        timezone=TAIPEI,
        lead_minutes=10,
        grace_minutes=30,
        now=_local(2026, 9, 8, 14),
        count=3,
    )
    assert windows == [
        (_local(2026, 9, 8, 13, 0), _local(2026, 9, 8, 16, 30)),
        (_local(2026, 9, 10, 9, 0), _local(2026, 9, 10, 12, 30)),
        (_local(2026, 9, 15, 13, 0), _local(2026, 9, 15, 16, 30)),
    ]


def test_upcoming_windows_stops_at_the_end_of_the_class():
    windows = upcoming_boot_windows(
        slots=[TUE_PM],
        start_date=date(2026, 9, 7),
        end_date=date(2026, 9, 16),
        timezone=TAIPEI,
        lead_minutes=10,
        grace_minutes=30,
        now=_local(2026, 9, 9, 0),
        count=5,
    )
    assert windows == [(_local(2026, 9, 15, 13, 0), _local(2026, 9, 15, 16, 30))]


def test_boot_windows_cover_a_meeting_in_a_dst_gap():
    # 紐約 2026-03-08（週日）02:00 跳到 03:00：02:30 不存在，以跳時前的
    # 偏移換算是 07:30 UTC，03:10 EDT 卻是 07:10 UTC。兩段課在 UTC 上
    # 重疊，開機時段要涵蓋較早的那一段開頭。
    slots = [
        Slot(weekday=6, start_time=time(2, 30), end_time=time(2, 50)),
        Slot(weekday=6, start_time=time(3, 10), end_time=time(4, 0)),
    ]
    windows = upcoming_boot_windows(
        slots=slots,
        start_date=date(2026, 3, 8),
        end_date=date(2026, 3, 8),
        timezone=NEW_YORK,
        lead_minutes=0,
        grace_minutes=0,
        now=datetime(2026, 3, 8, 0, 0, tzinfo=UTC),
        count=5,
    )
    assert windows == [
        (datetime(2026, 3, 8, 7, 10, tzinfo=UTC), datetime(2026, 3, 8, 8, 0, tzinfo=UTC))
    ]


def test_boot_window_for_a_slot_straddling_a_dst_gap():
    # 單段 02:30–03:10：起點落在跳過的那一小時，換成 UTC 後迄點（07:10）
    # 早於起點（07:30），開機時段要涵蓋兩個換算後的時刻。
    slot = Slot(weekday=6, start_time=time(2, 30), end_time=time(3, 10))
    windows = upcoming_boot_windows(
        slots=[slot],
        start_date=date(2026, 3, 8),
        end_date=date(2026, 3, 8),
        timezone=NEW_YORK,
        lead_minutes=0,
        grace_minutes=0,
        now=datetime(2026, 3, 8, 0, 0, tzinfo=UTC),
        count=5,
    )
    assert windows == [
        (datetime(2026, 3, 8, 7, 10, tzinfo=UTC), datetime(2026, 3, 8, 7, 30, tzinfo=UTC))
    ]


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


def test_class_ends_at_the_latest_end_time_on_the_end_date():
    assert class_end_at(date(2026, 9, 30), [TUE_PM, THU_AM], TAIPEI) == _local(
        2026, 9, 30, 16, 0
    )


def test_class_without_slots_ends_when_the_end_date_is_over():
    assert class_end_at(date(2026, 9, 30), [], TAIPEI) == _local(2026, 10, 1, 0, 0)


def test_class_end_at_uses_the_latest_end_time_in_utc_on_a_dst_transition_day():
    # 紐約 2026-03-08（週日）02:00 跳到 03:00：02:50 不存在，以跳時前的
    # 偏移換算是 07:50 UTC，雖然當地時刻較晚的 03:10 EDT 只有 07:10 UTC。
    # 班級到期時間要是換成 UTC 後最晚的那個，不能早於 02:50 那堂課。
    slots = [
        Slot(weekday=6, start_time=time(2, 0), end_time=time(2, 50)),
        Slot(weekday=6, start_time=time(2, 55), end_time=time(3, 10)),
    ]
    assert class_end_at(date(2026, 3, 8), slots, NEW_YORK) == datetime(
        2026, 3, 8, 7, 50, tzinfo=UTC
    )


# ─── 學生端：最近的那一次上課 ─────────────────────────────────────────────────


def _session(now, slots=(TUE_PM, THU_AM), start=date(2026, 9, 7), end=date(2026, 9, 30)):
    found = session_for_now(start, end, list(slots), now)
    return None if found is None else (found.session_date, found.slot_index, found.state)


def test_before_todays_class_it_is_later_today():
    assert _session(_local(2026, 9, 8, 9)) == (date(2026, 9, 8), 0, "later")


def test_during_class_it_is_now():
    assert _session(_local(2026, 9, 8, 14)) == (date(2026, 9, 8), 0, "now")
    assert _session(_local(2026, 9, 8, 16, 0)) == (date(2026, 9, 8), 0, "now")


def test_after_todays_class_it_is_ended():
    assert _session(_local(2026, 9, 8, 17)) == (date(2026, 9, 8), 0, "ended")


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


def test_after_the_last_meeting_points_back_at_it():
    # 9/30 是週三，最後一次上課是 9/29（週二）
    assert _session(_local(2026, 9, 30, 10)) == (date(2026, 9, 29), 0, "available")


def test_range_without_meetings_has_no_session():
    assert _session(_local(2026, 9, 9, 10), [TUE_PM], date(2026, 9, 9), date(2026, 9, 10)) is None


# ─── 課次的標示要帶多少資訊 ────────────────────────────────────────────────────


def test_single_slot_meetings_are_labelled_by_week_only():
    assert meeting_label_detail([TUE_PM], TUE_PM) == "week"


def test_meetings_of_a_multi_slot_class_add_the_weekday():
    assert meeting_label_detail([TUE_PM, THU_AM], THU_AM) == "weekday"


def test_two_slots_on_the_same_day_also_need_the_time():
    tue_am = Slot(weekday=TUE, start_time=time(9, 10), end_time=time(12, 0))

    assert meeting_label_detail([tue_am, TUE_PM, THU_AM], TUE_PM) == "weekday_time"
    # 同一班裡別天只有一段的，只帶星期就分得出來
    assert meeting_label_detail([tue_am, TUE_PM, THU_AM], THU_AM) == "weekday"
