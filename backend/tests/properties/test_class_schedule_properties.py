"""班級課表的不變量：時段檢查、每次上課、開關機時段、學生端顯示的那一次課。"""

from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

import pytest
from hypothesis import assume, example, given, settings
from hypothesis import strategies as st

from app.domain import class_schedule as cs
from app.domain.class_schedule import Meeting, Slot

# ── 產生器 ────────────────────────────────────────────────────────────────

MINUTES_PER_DAY = 24 * 60


def _clock(minute: int) -> time:
    return time(minute // 60, minute % 60)


any_times = st.builds(_clock, st.integers(0, MINUTES_PER_DAY - 1))
any_slots = st.builds(
    Slot, weekday=st.integers(0, 6), start_time=any_times, end_time=any_times
)


@st.composite
def valid_slots(draw: st.DrawFn, max_slots: int = cs.MAX_SLOTS) -> list[Slot]:
    """1～max_slots 個合法時段：同一天的不重疊（可以剛好相接），順序打亂。"""
    count = draw(st.integers(1, max_slots))
    weekdays = draw(st.lists(st.integers(0, 6), min_size=count, max_size=count))
    slots: list[Slot] = []
    for weekday in sorted(set(weekdays)):
        n = weekdays.count(weekday)
        points = sorted(
            draw(
                st.lists(
                    st.integers(0, MINUTES_PER_DAY - 1),
                    min_size=2 * n,
                    max_size=2 * n,
                    unique=True,
                )
            )
        )
        pairs = [[points[2 * i], points[2 * i + 1]] for i in range(n)]
        for i in range(1, n):
            # 有時讓上一段的下課與下一段的上課同一分鐘（相接不算重疊）
            if draw(st.booleans()):
                pairs[i][0] = pairs[i - 1][1]
        slots.extend(Slot(weekday, _clock(a), _clock(b)) for a, b in pairs)
    return draw(st.permutations(slots))


start_dates = st.dates(min_value=date(2025, 1, 1), max_value=date(2028, 12, 31))
period_days = st.integers(0, 140)
lead_minutes = st.integers(0, 120)  # 與 teaching_class.boot_lead_minutes 的上限相同
grace_minutes = st.integers(0, 240)  # 與 teaching_class.shutdown_grace_minutes 相同
fixed_zones = st.sampled_from(
    [
        UTC,
        timezone(timedelta(hours=8)),
        timezone(timedelta(hours=9)),
        timezone(timedelta(hours=-5)),
        timezone(timedelta(hours=5, minutes=45)),
        timezone(timedelta(hours=-9, minutes=-30)),
        ZoneInfo("Asia/Taipei"),
    ]
)
# 班級時區是任意 IANA 時區（require_known_timezone），包含有日光節約的
dst_zones = st.sampled_from(
    [
        ZoneInfo("America/New_York"),
        ZoneInfo("Europe/London"),
        ZoneInfo("Australia/Sydney"),
        ZoneInfo("America/Santiago"),
    ]
)


def _period(start: date, days: int) -> tuple[date, date]:
    return start, start + timedelta(days=days)


def _monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _meeting_bounds(
    meeting: Meeting, slots: Sequence[Slot], zone: tzinfo, lead: int, grace: int
) -> tuple[datetime, datetime]:
    slot = slots[meeting.slot_index]
    start = datetime.combine(meeting.session_date, slot.start_time, tzinfo=zone)
    end = datetime.combine(meeting.session_date, slot.end_time, tzinfo=zone)
    return (
        start.astimezone(UTC) - timedelta(minutes=lead),
        end.astimezone(UTC) + timedelta(minutes=grace),
    )


# ── 時段檢查 ──────────────────────────────────────────────────────────────


def _overlap_oracle(slots: Sequence[Slot]) -> bool:
    """兩兩比對：同一天、兩段區間有交集（相接不算）。"""
    for i, a in enumerate(slots):
        for b in slots[i + 1 :]:
            if a.weekday == b.weekday and max(a.start_time, b.start_time) < min(
                a.end_time, b.end_time
            ):
                return True
    return False


@given(slots=st.lists(any_slots, max_size=cs.MAX_SLOTS + 2))
def test_slot_problem_matches_a_pairwise_oracle(slots: list[Slot]) -> None:
    """時段檢查和「兩兩比對有沒有交集」的獨立做法結論相同。

    實作是依上課時間排序後只看相鄰兩段；這裡用 O(n²) 兩兩比對對照，確認
    排序後只比相鄰的做法沒有漏掉不相鄰的重疊。
    """
    if not slots:
        expected = "no_slots"
    elif len(slots) > cs.MAX_SLOTS:
        expected = "too_many_slots"
    elif any(s.end_time <= s.start_time for s in slots):
        expected = "end_not_after_start"
    elif _overlap_oracle(slots):
        expected = "overlap"
    else:
        expected = None
    assert cs.slot_problem(slots) == expected


@given(data=st.data(), slots=st.lists(any_slots, max_size=cs.MAX_SLOTS + 1))
def test_slot_problem_does_not_depend_on_slot_order(
    data: st.DataObject, slots: list[Slot]
) -> None:
    """時段清單換個順序，檢查結果不變。"""
    shuffled = data.draw(st.permutations(slots))
    assert cs.slot_problem(shuffled) == cs.slot_problem(slots)


@given(slots=valid_slots())
def test_generated_valid_slots_have_no_problem(slots: list[Slot]) -> None:
    """同一天剛好相接的時段不算重疊（產生器自我檢查兼性質）。"""
    assert cs.slot_problem(slots) is None


# ── 每次上課 ──────────────────────────────────────────────────────────────


@given(slots=valid_slots(), start=start_dates, days=period_days)
def test_meetings_cover_every_class_day_exactly_once_in_order(
    slots: list[Slot], start: date, days: int
) -> None:
    """期間內每個上課日的每個時段剛好一次，依日期、上課時間排序。"""
    start_date, end_date = _period(start, days)
    meetings = cs.list_meetings(start_date, end_date, slots)
    expected = {
        (start_date + timedelta(days=offset), index)
        for offset in range(days + 1)
        for index, slot in enumerate(slots)
        if (start_date + timedelta(days=offset)).weekday() == slot.weekday
    }
    got = [(m.session_date, m.slot_index) for m in meetings]
    assert len(got) == len(set(got))
    assert set(got) == expected
    order = [(m.session_date, slots[m.slot_index].start_time) for m in meetings]
    assert order == sorted(order)


@given(slots=valid_slots(), start=start_dates, days=period_days)
def test_week_numbers_count_calendar_weeks_from_the_first_meeting(
    slots: list[Slot], start: date, days: int
) -> None:
    """第一次上課是第 1 週；之後的週次＝相隔幾個週一到週日的週。"""
    start_date, end_date = _period(start, days)
    meetings = cs.list_meetings(start_date, end_date, slots)
    week_one = cs.week_one_monday(start_date, end_date, slots)
    if not meetings:
        assert week_one is None
        return
    first = meetings[0]
    assert first.week_number == 1
    assert week_one == _monday(first.session_date)
    assert week_one.weekday() == 0
    for earlier, later in zip(meetings, meetings[1:], strict=False):
        gap = (_monday(later.session_date) - _monday(earlier.session_date)).days // 7
        assert later.week_number - earlier.week_number == gap


@given(slot=valid_slots(max_slots=1), start=start_dates, days=period_days)
def test_single_slot_means_every_seven_days_numbered_from_one(
    slot: list[Slot], start: date, days: int
) -> None:
    """只有一個時段：每 7 天一次、週次從 1 連號。"""
    start_date, end_date = _period(start, days)
    meetings = cs.list_meetings(start_date, end_date, slot)
    assert [m.week_number for m in meetings] == list(range(1, len(meetings) + 1))
    for earlier, later in zip(meetings, meetings[1:], strict=False):
        assert (later.session_date - earlier.session_date).days == 7


@given(data=st.data(), slots=valid_slots(), start=start_dates, days=period_days)
def test_a_slots_dates_do_not_depend_on_the_other_slots(
    data: st.DataObject, slots: list[Slot], start: date, days: int
) -> None:
    """同一個時段的第 n 次上課，不因別的時段新增、移除而改變日期；週次只會整串平移。

    Regression: cfeba665 既有課次原本用「週次＋時段」對應新課表，但週次從
    所有時段裡第一次上課那一週算起，別的時段一新增、移除或改星期，週次就整串
    差一週，內容對到錯的課次或被當成要刪除。修正後改成同一個時段的第 n 次
    對新課表的第 n 次；這要求同一個時段的日期序列與其他時段無關。
    """
    start_date, end_date = _period(start, days)
    index = data.draw(st.integers(0, len(slots) - 1))
    alone = cs.list_meetings(start_date, end_date, [slots[index]])
    together = [
        m for m in cs.list_meetings(start_date, end_date, slots) if m.slot_index == index
    ]
    assert [m.session_date for m in together] == [m.session_date for m in alone]
    shifts = {t.week_number - a.week_number for t, a in zip(together, alone, strict=True)}
    # 多了別的時段，第 1 週只可能提早（最多一週），不會延後
    assert len(shifts) <= 1
    assert shifts <= {0, 1}


@given(
    slots=valid_slots(),
    start=start_dates,
    days=period_days,
    max_weeks=st.integers(0, 25),
)
def test_max_weeks_only_cuts_off_the_tail(
    slots: list[Slot], start: date, days: int, max_weeks: int
) -> None:
    """``max_weeks`` 等於把超過的週次濾掉，前面的課次完全不變。"""
    start_date, end_date = _period(start, days)
    full = cs.list_meetings(start_date, end_date, slots)
    capped = cs.list_meetings(start_date, end_date, slots, max_weeks=max_weeks)
    assert capped == [m for m in full if m.week_number <= max_weeks]


@given(slots=valid_slots(), start=start_dates, days=period_days)
def test_meeting_labels_tell_every_meeting_apart(
    slots: list[Slot], start: date, days: int
) -> None:
    """依 ``meeting_label_detail`` 組出的標示，任兩次上課都不相同。"""
    start_date, end_date = _period(start, days)
    labels = []
    for meeting in cs.list_meetings(start_date, end_date, slots):
        slot = slots[meeting.slot_index]
        detail = cs.meeting_label_detail(slots, slot)
        label: tuple[object, ...] = (meeting.week_number,)
        if detail in ("weekday", "weekday_time"):
            label += (slot.weekday,)
        if detail == "weekday_time":
            label += (slot.start_time,)
        labels.append(label)
    assert len(labels) == len(set(labels))


# ── 班級到期 ──────────────────────────────────────────────────────────────


@given(slots=valid_slots(), start=start_dates, days=period_days, zone=fixed_zones | dst_zones)
def test_class_expires_only_after_its_last_meeting_ends(
    slots: list[Slot], start: date, days: int, zone: tzinfo
) -> None:
    """班級到期時間不早於任何一次上課的下課時間，且是 UTC。"""
    start_date, end_date = _period(start, days)
    end_at = cs.class_end_at(end_date, slots, zone)
    assert end_at.utcoffset() == timedelta(0)
    for meeting in cs.list_meetings(start_date, end_date, slots):
        _start, ends = _meeting_bounds(meeting, slots, zone, 0, 0)
        assert ends <= end_at


@given(end=start_dates, zone=fixed_zones | dst_zones)
def test_class_without_slots_expires_when_its_last_day_is_over(
    end: date, zone: tzinfo
) -> None:
    """沒有時段的班級，結束日過完（隔天 0 點）才到期。"""
    expected = datetime.combine(end + timedelta(days=1), time.min, tzinfo=zone)
    # 換成 UTC 再比：當地 0 點落在日光節約跳過的那一小時時，Python 對跨時區的
    # 比較一律回 False（PEP 495），不是函式算錯
    assert cs.class_end_at(end, [], zone).astimezone(UTC) == expected.astimezone(UTC)


# ── 開關機時段 ────────────────────────────────────────────────────────────


@st.composite
def boot_scenarios(draw: st.DrawFn, zones: st.SearchStrategy[tzinfo]) -> dict:
    start = draw(start_dates)
    days = draw(st.integers(0, 60))
    start_date, end_date = _period(start, days)
    offset_minutes = draw(st.integers(-3 * MINUTES_PER_DAY, (days + 3) * MINUTES_PER_DAY))
    now = datetime.combine(start_date, time.min, tzinfo=UTC) + timedelta(
        minutes=offset_minutes
    )
    return {
        "slots": draw(valid_slots()),
        "start_date": start_date,
        "end_date": end_date,
        "timezone": draw(zones),
        "lead_minutes": draw(lead_minutes),
        "grace_minutes": draw(grace_minutes),
        "now": now,
    }


def _check_windows_cover_meetings(scenario: dict) -> None:
    windows = cs.upcoming_boot_windows(**scenario, count=10_000)
    meetings = cs.list_meetings(
        scenario["start_date"], scenario["end_date"], scenario["slots"]
    )
    bounds = [
        _meeting_bounds(
            m,
            scenario["slots"],
            scenario["timezone"],
            scenario["lead_minutes"],
            scenario["grace_minutes"],
        )
        for m in meetings
    ]
    for start, end in windows:
        assert start < end
        assert end > scenario["now"]
    for (_, earlier_end), (later_start, _) in zip(windows, windows[1:], strict=False):
        # 重疊或剛好相接的已經合併，所以兩段之間一定有空檔
        assert earlier_end < later_start
    for start, end in bounds:
        if end > scenario["now"]:
            assert any(ws <= start and end <= we for ws, we in windows), (start, end)


@settings(max_examples=150)
@given(scenario=boot_scenarios(fixed_zones))
def test_boot_windows_are_disjoint_and_cover_every_remaining_meeting(
    scenario: dict,
) -> None:
    """開機時段由近到遠、彼此不重疊也不相接，涵蓋每一次還沒結束的上課（含提早開機、延後關機）。"""
    _check_windows_cover_meetings(scenario)


@settings(max_examples=150)
@given(scenario=boot_scenarios(fixed_zones))
def test_boot_windows_never_invent_on_time(scenario: dict) -> None:
    """每段開機時段的起點是某次上課的開機時間、迄點是某次上課的關機時間。"""
    windows = cs.upcoming_boot_windows(**scenario, count=10_000)
    meetings = cs.list_meetings(
        scenario["start_date"], scenario["end_date"], scenario["slots"]
    )
    bounds = [
        _meeting_bounds(
            m,
            scenario["slots"],
            scenario["timezone"],
            scenario["lead_minutes"],
            scenario["grace_minutes"],
        )
        for m in meetings
    ]
    starts = {start for start, _ in bounds}
    ends = {end for _, end in bounds}
    for start, end in windows:
        assert start in starts
        assert end in ends


@settings(max_examples=150)
@given(scenario=boot_scenarios(fixed_zones), count=st.integers(1, 6))
def test_upcoming_windows_match_the_full_schedule_from_now_on(
    scenario: dict, count: int
) -> None:
    """只從昨天算起的結果，在 ``now`` 之後與從開課日整份算起的完全一致。

    ``upcoming_boot_windows`` 假設前天以前的課一定已經結束（延後關機最多 240
    分鐘）；這裡拿從開課日開始合併的完整時段對照，``now`` 之前的部分可以被截掉，
    之後的開關機時間必須相同。``count`` 只是取前幾段。
    """
    got = cs.upcoming_boot_windows(**scenario, count=count)
    now = scenario["now"]
    full = [
        window
        for window in cs._boot_windows(
            scenario["slots"],
            scenario["start_date"],
            scenario["end_date"],
            scenario["timezone"],
            scenario["lead_minutes"],
            scenario["grace_minutes"],
            scenario["start_date"],
        )
        if window[1] > now
    ][:count]
    assert [(max(s, now), e) for s, e in got] == [(max(s, now), e) for s, e in full]


@settings(max_examples=150)
@given(scenario=boot_scenarios(fixed_zones))
def test_next_boot_window_contains_now_during_class(scenario: dict) -> None:
    """有課在開機時段內時，下一段開機時段就包含現在；否則它在現在之後才開始。"""
    window = cs.next_boot_window(**scenario)
    meetings = cs.list_meetings(
        scenario["start_date"], scenario["end_date"], scenario["slots"]
    )
    now = scenario["now"]
    bounds = [
        _meeting_bounds(
            m,
            scenario["slots"],
            scenario["timezone"],
            scenario["lead_minutes"],
            scenario["grace_minutes"],
        )
        for m in meetings
    ]
    remaining = [(s, e) for s, e in bounds if e > now]
    if not remaining:
        assert window is None
        return
    assert window is not None
    if any(s <= now < e for s, e in remaining):
        assert window[0] <= now < window[1]
    else:
        assert window[0] > now
        assert window[0] == min(s for s, _ in remaining)


def _falls_in_dst_gap(scenario: dict) -> bool:
    """有沒有哪次上課的上課／下課時間落在日光節約跳過的那一小時（當地不存在的時刻）。"""
    zone = scenario["timezone"]
    for meeting in cs.list_meetings(
        scenario["start_date"], scenario["end_date"], scenario["slots"]
    ):
        slot = scenario["slots"][meeting.slot_index]
        for clock in (slot.start_time, slot.end_time):
            local = datetime.combine(meeting.session_date, clock, tzinfo=zone)
            if local.astimezone(UTC).astimezone(zone).replace(tzinfo=None) != local.replace(
                tzinfo=None
            ):
                return True
    return False


@settings(max_examples=200)
@given(scenario=boot_scenarios(dst_zones))
def test_boot_windows_cover_meetings_in_daylight_saving_zones(scenario: dict) -> None:
    """有日光節約的時區，開機時段同樣涵蓋每一次還沒結束的上課。

    上課時間落在跳過的那一小時的情形另由下一個測試處理（已知會漏）。
    """
    assume(not _falls_in_dst_gap(scenario))
    _check_windows_cover_meetings(scenario)


# 紐約 2026-03-08（週日）02:00 跳到 03:00
_NEW_YORK_GAP = {
    "slots": [
        Slot(weekday=6, start_time=time(2, 30), end_time=time(2, 50)),
        Slot(weekday=6, start_time=time(3, 10), end_time=time(4, 0)),
    ],
    "start_date": date(2026, 3, 8),
    "end_date": date(2026, 3, 8),
    "timezone": ZoneInfo("America/New_York"),
    "lead_minutes": 0,
    "grace_minutes": 0,
    "now": datetime(2026, 3, 8, 0, 0, tzinfo=UTC),
}


@pytest.mark.xfail(
    strict=True,
    reason="日光節約跳過的那一小時排了課，換成 UTC 後順序顛倒，合併時漏掉後一段的開頭",
)
@example(scenario=_NEW_YORK_GAP)
@settings(max_examples=50)
@given(scenario=boot_scenarios(dst_zones))
def test_boot_windows_cover_meetings_scheduled_in_a_dst_gap(scenario: dict) -> None:
    """上課時間落在日光節約跳過的那一小時，開機時段仍要涵蓋同一天之後的每一次課。

    反例：紐約 2026-03-08（週日）有 02:30–02:50 與 03:10–04:00 兩段課。02:30
    當天不存在，``datetime.combine`` 以 fold=0 解讀成 EST，換成 UTC 是 07:30；
    03:10 EDT 卻是 07:10 UTC。``_boot_windows`` 依當地時間排序後逐段合併，假設
    UTC 起點也是遞增的，所以合併出 07:30–08:00，03:10 那堂課的前 20 分鐘機器
    還沒開。函式說明：「每次上課的時段是『上課前 lead_minutes 分鐘』到『下課後
    grace_minutes 分鐘』」，兩次上課重疊時合併成一段，不該漏掉任何一段。
    """
    _check_windows_cover_meetings(scenario)


# ── 學生端顯示哪一次上課 ──────────────────────────────────────────────────


@settings(max_examples=200)
@given(
    slots=valid_slots(),
    start=start_dates,
    days=period_days,
    zone=fixed_zones,
    offset_minutes=st.integers(-10 * MINUTES_PER_DAY, 150 * MINUTES_PER_DAY),
)
def test_session_for_now_agrees_with_the_meeting_list(
    slots: list[Slot], start: date, days: int, zone: tzinfo, offset_minutes: int
) -> None:
    """學生端顯示的那一次課，與從課次清單直接推出來的一致。

    今天有課：上課中的那段（now）、否則最近還沒開始的（later）、否則今天最後
    一段（ended）。今天沒課：下一次上課（available）；之後都沒課就指回最後
    一次。期間內完全沒有課回 None。
    """
    start_date, end_date = _period(start, days)
    local_now = datetime.combine(start_date, time.min, tzinfo=zone) + timedelta(
        minutes=offset_minutes
    )
    today = local_now.date()
    meetings = cs.list_meetings(start_date, end_date, slots)
    got = cs.session_for_now(start_date, end_date, slots, local_now)
    if not meetings:
        assert got is None
        return

    def starts(m: Meeting) -> datetime:
        return datetime.combine(m.session_date, slots[m.slot_index].start_time, tzinfo=zone)

    def ends(m: Meeting) -> datetime:
        return datetime.combine(m.session_date, slots[m.slot_index].end_time, tzinfo=zone)

    todays = [m for m in meetings if m.session_date == today]
    if todays:
        in_class = [m for m in todays if starts(m) <= local_now <= ends(m)]
        upcoming = [m for m in todays if local_now < starts(m)]
        if in_class:
            expected = (today, in_class[0].slot_index, "now")
        elif upcoming:
            expected = (today, upcoming[0].slot_index, "later")
        else:
            expected = (today, todays[-1].slot_index, "ended")
    else:
        future = [m for m in meetings if m.session_date > today]
        past = [m for m in meetings if m.session_date < today]
        chosen = future[0] if future else past[-1]
        expected = (chosen.session_date, chosen.slot_index, "available")
    assert got is not None
    assert (got.session_date, got.slot_index, got.state) == expected
