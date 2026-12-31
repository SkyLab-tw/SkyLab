"""班級課表的純計算：每週時段、每次上課、開關機時段。

一個班級有 1～``MAX_SLOTS`` 個每週時段（星期幾＋上課–下課），各時段的時間可以
不同。課次要產生哪幾列、排程器什麼時候開關機、學生端現在算不算上課中，都從
這裡的同一組函式算，課表因此只需要存在班級的時段表一處。這個模組不碰資料庫。
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Literal

# 一週七天各一段已經涵蓋「每天都上課」；再多只會是填錯
MAX_SLOTS = 7

SlotProblem = Literal["no_slots", "too_many_slots", "end_not_after_start", "overlap"]
SessionState = Literal["now", "later", "ended", "available"]
# 要讓人分得出是哪一次上課，除了第幾週還要帶什麼
LabelDetail = Literal["week", "weekday", "weekday_time"]


@dataclass(frozen=True)
class Slot:
    """每週固定的一個上課時段。``weekday`` 週一是 0。"""

    weekday: int
    start_time: time
    end_time: time


@dataclass(frozen=True)
class Meeting:
    """一次上課。``slot_index`` 指回傳入的時段清單。"""

    week_number: int
    slot_index: int
    session_date: date


@dataclass(frozen=True)
class CurrentSession:
    """學生端要顯示的那一次上課，以及現在相對於它的狀態。"""

    session_date: date
    slot_index: int
    state: SessionState


def slot_problem(slots: Sequence[Slot]) -> SlotProblem | None:
    """時段清單不能用的原因；可以用就回 ``None``。

    同一天可以有兩段，只要時間不重疊（上午下課與下午上課同一分鐘不算重疊）。
    """
    if not slots:
        return "no_slots"
    if len(slots) > MAX_SLOTS:
        return "too_many_slots"
    if any(slot.end_time <= slot.start_time for slot in slots):
        return "end_not_after_start"
    for day_slots in _slots_by_weekday(slots).values():
        for (_, earlier), (_, later) in zip(day_slots, day_slots[1:], strict=False):
            if later.start_time < earlier.end_time:
                return "overlap"
    return None


def list_meetings(
    start_date: date,
    end_date: date,
    slots: Sequence[Slot],
    *,
    max_weeks: int | None = None,
) -> list[Meeting]:
    """課程期間內的每一次上課，依日期、上課時間排序。

    第 1 週是第一次上課所在的那一週（週一到週日），不是開始日期所在的那一週：
    週五開學、每週二上課的班級，第一個週二就是第 1 週。只有一個時段的班級
    因此和「每 7 天一次、從 1 編號」完全相同。期間內沒有任何上課日就回空清單。
    """
    week_one = week_one_monday(start_date, end_date, slots)
    if week_one is None:
        return []
    by_day = _slots_by_weekday(slots)
    meetings: list[Meeting] = []
    day = start_date
    while day <= end_date:
        week_number = (day - week_one).days // 7 + 1
        if max_weeks is not None and week_number > max_weeks:
            break
        for index, _slot in by_day.get(day.weekday(), ()):
            meetings.append(Meeting(week_number, index, day))
        day += timedelta(days=1)
    return meetings


def week_one_monday(
    start_date: date, end_date: date, slots: Sequence[Slot]
) -> date | None:
    """第 1 週的週一：期間內第一次上課所在那一週。期間內沒有上課日回 ``None``。

    ``list_meetings`` 的週次從這天起算，所以它不只看開始日，也看有哪些時段：
    週三開學、只上週一時是下週一；加上週五，週五那週就成了第 1 週。同一次上課
    的週次因此會隨其他時段的增減而變，既有課次不能拿週次去對應新課表
    （見 ``class_lifecycle_service._sync_schedule``）。
    """
    first = _first_meeting_date(start_date, end_date, _slots_by_weekday(slots))
    if first is None:
        return None
    return first - timedelta(days=first.weekday())


def upcoming_boot_windows(
    *,
    slots: Sequence[Slot],
    start_date: date,
    end_date: date,
    timezone: tzinfo,
    lead_minutes: int,
    grace_minutes: int,
    now: datetime,
    count: int,
) -> list[tuple[datetime, datetime]]:
    """還沒結束的開機時段（UTC），最多 ``count`` 個，由近到遠。

    每次上課的時段是「上課前 ``lead_minutes`` 分鐘」到「下課後 ``grace_minutes``
    分鐘」。兩次上課的時段重疊或剛好相接時合併成一段，機器才不會關了又馬上開。
    """
    # 昨天的課可能因為延後關機還開著；再往前的一定已經結束
    from_date = now.astimezone(timezone).date() - timedelta(days=1)
    windows: list[tuple[datetime, datetime]] = []
    for window in _boot_windows(
        slots, start_date, end_date, timezone, lead_minutes, grace_minutes, from_date
    ):
        if window[1] <= now:
            continue
        windows.append(window)
        if len(windows) >= count:
            break
    return windows


def next_boot_window(
    *,
    slots: Sequence[Slot],
    start_date: date,
    end_date: date,
    timezone: tzinfo,
    lead_minutes: int,
    grace_minutes: int,
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """包含 ``now`` 的開機時段，沒有就回下一個；之後都沒有課了回 ``None``。"""
    windows = upcoming_boot_windows(
        slots=slots,
        start_date=start_date,
        end_date=end_date,
        timezone=timezone,
        lead_minutes=lead_minutes,
        grace_minutes=grace_minutes,
        now=now,
        count=1,
    )
    return windows[0] if windows else None


def class_end_at(end_date: date, slots: Sequence[Slot], timezone: tzinfo) -> datetime:
    """班級到期的時間（UTC）：結束日當天最晚的下課時間。

    沒有任何時段的班級沒有下課時間可言，結束日過完就到期。
    """
    if not slots:
        return datetime.combine(
            end_date + timedelta(days=1), time.min, tzinfo=timezone
        ).astimezone(UTC)
    # 先把每個時段的下課時刻換成 UTC 再取最大值：日光節約跳時日，當地時刻
    # 較晚的下課時間換成 UTC 後不一定最晚（落在跳過的那一小時裡的時刻會
    # 以跳時前的偏移換算，比跳時之後的時刻更晚）。
    return max(
        datetime.combine(end_date, slot.end_time, tzinfo=timezone).astimezone(UTC)
        for slot in slots
    )


def session_for_now(
    start_date: date,
    end_date: date,
    slots: Sequence[Slot],
    local_now: datetime,
) -> CurrentSession | None:
    """學生端要顯示哪一次上課。``local_now`` 要帶班級的時區。

    今天有課：上課中的那一段；還沒開始的最近一段；都上完了就是最後一段。
    今天沒課：下一次上課，期間內已經沒有下一次就指回最後一次（``available``，
    機器可以課後練習）。期間內完全沒有上課日回 ``None``。
    """
    by_day = _slots_by_weekday(slots)
    today = local_now.date()
    todays = by_day.get(today.weekday(), ()) if start_date <= today <= end_date else ()
    if todays:
        zone = local_now.tzinfo
        for index, slot in todays:
            starts = datetime.combine(today, slot.start_time, tzinfo=zone)
            ends = datetime.combine(today, slot.end_time, tzinfo=zone)
            if starts <= local_now <= ends:
                return CurrentSession(today, index, "now")
        for index, slot in todays:
            if local_now < datetime.combine(today, slot.start_time, tzinfo=zone):
                return CurrentSession(today, index, "later")
        return CurrentSession(today, todays[-1][0], "ended")

    # 每週都有課，往後（或往前）看七天就一定找得到
    upcoming = _first_meeting_date(
        max(start_date, today + timedelta(days=1)), end_date, by_day
    )
    if upcoming is not None:
        return CurrentSession(upcoming, by_day[upcoming.weekday()][0][0], "available")
    day = min(end_date, today - timedelta(days=1))
    for _ in range(7):
        if day < start_date:
            break
        if day.weekday() in by_day:
            return CurrentSession(day, by_day[day.weekday()][-1][0], "available")
        day -= timedelta(days=1)
    return None


def meeting_label_detail(slots: Sequence[Slot], slot: Slot) -> LabelDetail:
    """這個時段的課次要怎麼標示才分得出來。

    一週只上一次：第幾週就夠（``week``）。一週上好幾次：加上星期幾
    （``weekday``）；同一天還有別段，再加上課時間（``weekday_time``）。
    """
    if len(slots) <= 1:
        return "week"
    same_day = sum(1 for other in slots if other.weekday == slot.weekday)
    return "weekday_time" if same_day > 1 else "weekday"


def _slots_by_weekday(slots: Sequence[Slot]) -> dict[int, list[tuple[int, Slot]]]:
    """星期幾 → 當天的時段（附在清單裡的位置），依上課時間排序。"""
    by_day: dict[int, list[tuple[int, Slot]]] = {}
    for index, slot in enumerate(slots):
        by_day.setdefault(slot.weekday, []).append((index, slot))
    for day_slots in by_day.values():
        day_slots.sort(key=lambda pair: (pair[1].start_time, pair[1].end_time))
    return by_day


def _first_meeting_date(
    start_date: date, end_date: date, by_day: dict[int, list[tuple[int, Slot]]]
) -> date | None:
    for offset in range(7):
        day = start_date + timedelta(days=offset)
        if day > end_date:
            return None
        if day.weekday() in by_day:
            return day
    return None


def _boot_windows(
    slots: Sequence[Slot],
    start_date: date,
    end_date: date,
    timezone: tzinfo,
    lead_minutes: int,
    grace_minutes: int,
    from_date: date,
) -> Iterator[tuple[datetime, datetime]]:
    """``from_date`` 起每次上課的開機時段，重疊或相接的已經合併。"""
    by_day = _slots_by_weekday(slots)
    lead = timedelta(minutes=lead_minutes)
    grace = timedelta(minutes=grace_minutes)
    # 先把每個時段換成 UTC 區間再依 UTC 起點排序：日光節約跳時日，當地
    # 時刻較早的時段（落在跳過的那一小時裡，以跳時前的偏移換算）換成
    # UTC 後可能比當地較晚的時段還晚，依當地順序合併會漏掉後一段的開頭。
    # 換成 UTC 後迄點早於起點的區間（起點在跳過的那一小時、迄點在跳時
    # 之後）要先取兩端的較小值與較大值當作起迄點，再減 lead、加 grace；
    # 先套緩衝再對調，緩衝會加到錯誤的一端，時段可能完全錯過上課。
    intervals: list[tuple[datetime, datetime]] = []
    day = max(start_date, from_date)
    while day <= end_date:
        for _index, slot in by_day.get(day.weekday(), ()):
            raw_start = datetime.combine(day, slot.start_time, tzinfo=timezone).astimezone(UTC)
            raw_end = datetime.combine(day, slot.end_time, tzinfo=timezone).astimezone(UTC)
            start = min(raw_start, raw_end) - lead
            end = max(raw_start, raw_end) + grace
            intervals.append((start, end))
        day += timedelta(days=1)
    intervals.sort(key=lambda interval: (interval[0], interval[1]))
    current: tuple[datetime, datetime] | None = None
    for start, end in intervals:
        if current is not None and start <= current[1]:
            current = (min(current[0], start), max(current[1], end))
            continue
        if current is not None:
            yield current
        current = (start, end)
    if current is not None:
        yield current


__all__ = [
    "MAX_SLOTS",
    "CurrentSession",
    "LabelDetail",
    "Meeting",
    "SessionState",
    "Slot",
    "SlotProblem",
    "class_end_at",
    "list_meetings",
    "meeting_label_detail",
    "next_boot_window",
    "session_for_now",
    "slot_problem",
    "upcoming_boot_windows",
    "week_one_monday",
]
