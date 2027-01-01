"""排程器的純計算不變量：設定值、RRULE 下一個時段、自動關機判斷、班級到期。

對象是 ``services/scheduling/recurrence.py`` 與 ``recurrence_scheduler.py``
裡不碰資料庫、PVE 的輔助函式；ORM 物件一律用 ``SimpleNamespace`` 代替。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from app.models import TeachingClassStatus, VMProvisioningStatus, VMRequestStatus
from app.services.scheduling import coordinator, recurrence
from app.services.scheduling import recurrence_scheduler as rs

# 沒有日光節約時間的時區：本地時刻與 UTC 一對一
FIXED_ZONES = ("Asia/Taipei", "UTC", "Asia/Tokyo", "Asia/Kolkata")
# 有日光節約時間的時區：一年兩次有重複或不存在的本地時刻
DST_ZONES = ("America/New_York", "Europe/Berlin", "Australia/Sydney")

utc_datetimes = st.datetimes(
    min_value=datetime(2020, 1, 1),
    max_value=datetime(2035, 12, 31),
    timezones=st.just(UTC),
)
hours = st.integers(min_value=0, max_value=23)
minutes = st.integers(min_value=0, max_value=59)
durations = st.integers(min_value=1, max_value=24 * 60)
WEEKDAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")


# ── 設定值 ────────────────────────────────────────────────────────────────


@given(value=st.integers(min_value=0, max_value=10_000), default=st.integers(0, 10_000))
def test_configured_keeps_an_explicit_zero(value: int, default: int) -> None:
    """管理員明確填的值（含 0）原樣保留，只有沒填（None）才用預設。

    Regression: bda91456 原本用 ``value or 預設``，寬限期與批次間隔設成 0
    會被換回 30 分鐘／10 秒。
    """
    assert recurrence._configured(value, default) == value
    assert recurrence._configured(None, default) == default


optional_ints = st.one_of(st.none(), st.integers(min_value=-50, max_value=500))


@given(
    batch_size=optional_ints,
    interval=optional_ints,
    lead=optional_ints,
    grace=optional_ints,
    practice_hours=optional_ints,
    warning=optional_ints,
    expiry=optional_ints,
)
def test_schedule_policy_fields_stay_in_range_and_keep_zero(
    batch_size: int | None,
    interval: int | None,
    lead: int | None,
    grace: int | None,
    practice_hours: int | None,
    warning: int | None,
    expiry: int | None,
) -> None:
    """排程設定讀出來一律落在合法範圍；寬限期、批次間隔與提前開機的 0 不會變回預設。

    批次大小至少 1：``process_scheduled_boot`` 以它當除數算「最後一批之後不睡」。

    Regression: bda91456 寬限 0 分鐘實際仍多跑 30 分鐘；提前開機（分）設成 0
    也曾被 ``value or 5`` 換回 5 分鐘。
    """
    config = SimpleNamespace(
        scheduled_boot_batch_size=batch_size,
        scheduled_boot_batch_interval_seconds=interval,
        scheduled_boot_lead_time_minutes=lead,
        window_grace_period_minutes=grace,
        practice_session_hours=practice_hours,
        practice_warning_minutes=warning,
        expiry_warning_hours=expiry,
    )
    with mock.patch.object(
        recurrence.proxmox_config_repo, "get_proxmox_config", return_value=config
    ):
        policy = recurrence.get_schedule_policy(session=None)  # type: ignore[arg-type]
    assert policy.boot_batch_size >= 1
    assert policy.boot_batch_interval_seconds >= 0
    assert policy.boot_lead_time_minutes >= 0
    assert policy.window_grace_minutes >= 0
    assert policy.practice_session_hours >= 1
    assert policy.practice_warning_minutes >= 1
    assert policy.expiry_warning_hours >= 1
    if grace is not None and grace >= 0:
        assert policy.window_grace_minutes == grace
    if interval is not None and interval >= 0:
        assert policy.boot_batch_interval_seconds == interval
    if grace is None:
        assert policy.window_grace_minutes == 30
    if interval is None:
        assert policy.boot_batch_interval_seconds == 10
    if lead is not None and lead >= 0:
        assert policy.boot_lead_time_minutes == lead
    if lead is None:
        assert policy.boot_lead_time_minutes == 5


# ── RRULE 下一個時段 ──────────────────────────────────────────────────────


@given(
    after=utc_datetimes,
    hour=hours,
    minute=minutes,
    duration=durations,
    zone=st.sampled_from(FIXED_ZONES),
)
def test_daily_window_starts_at_or_after_now_within_a_day(
    after: datetime, hour: int, minute: int, duration: int, zone: str
) -> None:
    """每日規則的下一個時段：不早於 ``after``、一天之內、本地時刻就是 BYHOUR:BYMINUTE，長度等於 duration。"""
    rule = f"FREQ=DAILY;BYHOUR={hour};BYMINUTE={minute}"
    window = recurrence.compute_next_window(rule, duration, zone, after)
    assert window is not None
    start, end = window
    assert start.utcoffset() == timedelta(0)
    assert after <= start < after + timedelta(days=1)
    assert end - start == timedelta(minutes=duration)
    local = start.astimezone(ZoneInfo(zone))
    assert (local.hour, local.minute, local.second) == (hour, minute, 0)
    # 同樣的輸入永遠得到同樣的時段
    assert recurrence.compute_next_window(rule, duration, zone, after) == window


@given(
    after=utc_datetimes,
    weekday=st.integers(min_value=0, max_value=6),
    hour=hours,
    minute=minutes,
    zone=st.sampled_from(FIXED_ZONES),
)
def test_weekly_window_lands_on_the_requested_weekday_within_a_week(
    after: datetime, weekday: int, hour: int, minute: int, zone: str
) -> None:
    """每週規則的下一個時段落在指定的星期、不早於 ``after``、七天之內。"""
    rule = f"FREQ=WEEKLY;BYDAY={WEEKDAYS[weekday]};BYHOUR={hour};BYMINUTE={minute}"
    window = recurrence.compute_next_window(rule, 50, zone, after)
    assert window is not None
    start, _end = window
    assert after <= start < after + timedelta(days=7)
    assert start.astimezone(ZoneInfo(zone)).weekday() == weekday


@given(
    after=utc_datetimes,
    window_at=utc_datetimes,
    hour=hours,
    minute=minutes,
    zone=st.sampled_from(FIXED_ZONES),
)
def test_naive_after_is_read_as_utc(
    after: datetime, window_at: datetime, hour: int, minute: int, zone: str
) -> None:
    """``after`` 不帶時區時當成 UTC，結果與帶 UTC 的同一時刻相同。"""
    rule = f"FREQ=DAILY;BYHOUR={hour};BYMINUTE={minute}"
    assert recurrence.compute_next_window(
        rule, 30, zone, after.replace(tzinfo=None)
    ) == recurrence.compute_next_window(rule, 30, zone, after)


@given(after=utc_datetimes, duration=st.integers(max_value=0), zone=st.sampled_from(FIXED_ZONES))
def test_non_positive_duration_or_empty_rule_has_no_window(
    after: datetime, duration: int, zone: str
) -> None:
    """長度不是正數、或沒有規則時沒有時段（不拋例外）。"""
    assert recurrence.compute_next_window("FREQ=DAILY", duration, zone, after) is None
    assert recurrence.compute_next_window("", 30, zone, after) is None


@given(after=utc_datetimes, days_before=st.integers(min_value=1, max_value=400))
def test_exhausted_rule_has_no_window(after: datetime, days_before: int) -> None:
    """UNTIL 早於 ``after`` 當天的規則已經用完，回 None。"""
    until = (after - timedelta(days=days_before)).strftime("%Y%m%dT%H%M%SZ")
    rule = f"FREQ=DAILY;BYHOUR=9;BYMINUTE=0;UNTIL={until}"
    assert recurrence.compute_next_window(rule, 60, "Asia/Taipei", after) is None


@pytest.mark.xfail(
    strict=True,
    reason="日光節約時間結束那一小時，回傳的時段開始於 after 之前",
)
@example(
    after=datetime(2026, 11, 1, 6, 20, tzinfo=UTC),
    hour=1,
    minute=40,
    zone="America/New_York",
)
@given(after=utc_datetimes, hour=hours, minute=minutes, zone=st.sampled_from(DST_ZONES))
def test_window_never_starts_before_after_in_dst_zones(
    after: datetime, hour: int, minute: int, zone: str
) -> None:
    """有日光節約時間的時區，下一個時段也不能早於 ``after``（docstring：at-or-after ``after``）。

    反例：紐約 2026-11-01 06:20 UTC（本地第二次的 01:20 EST），規則每天 01:40，
    回傳 05:40 UTC（第一次的 01:40 EDT），比 ``after`` 早 40 分鐘。rrule 以同一個
    tzinfo 的牆上時間比大小，重複的那一小時被當成還沒過。
    """
    rule = f"FREQ=DAILY;BYHOUR={hour};BYMINUTE={minute}"
    window = recurrence.compute_next_window(rule, 60, zone, after)
    assert window is not None
    assert window[0] >= after


@given(
    start=utc_datetimes,
    length=st.integers(min_value=-3600, max_value=86400),
    now=utc_datetimes,
)
def test_is_in_window_is_half_open_and_reads_naive_as_utc(
    start: datetime, length: int, now: datetime
) -> None:
    """時段是 [開始, 結束)；不帶時區的時間當成 UTC；缺一端一律不在時段內。"""
    end = start + timedelta(seconds=length)
    expected = start <= now < end
    assert recurrence.is_in_window(start, end, now) is expected
    assert (
        recurrence.is_in_window(
            start.replace(tzinfo=None), end.replace(tzinfo=None), now.replace(tzinfo=None)
        )
        is expected
    )
    assert recurrence.is_in_window(None, end, now) is False
    assert recurrence.is_in_window(start, None, now) is False


# ── 自動關機：關機後被開回來 ──────────────────────────────────────────────


@given(
    uptime=st.integers(min_value=0, max_value=10**6),
    elapsed=st.floats(min_value=0, max_value=10**6, allow_nan=False),
    later=st.floats(min_value=0, max_value=10**6, allow_nan=False),
)
def test_restart_detection_respects_staleness_margin_and_is_monotone(
    uptime: int, elapsed: float, later: float
) -> None:
    """uptime 加上 15 秒誤差仍比「送出關機至今」短，才算關機後又被開回來；時間越久越可能成立。

    Regression: d190fa6f 申請時段內的機器被關掉後先被開回來，排程沒認出來，
    反覆強制斷電。
    """
    restarted = rs._restarted_since_shutdown({"uptime": uptime}, elapsed=elapsed)
    assert restarted is (uptime + rs._UPTIME_STALENESS_SECONDS < elapsed)
    # 開機秒數比送出關機至今還長：一定是關機前就在跑的那一次
    if uptime >= elapsed:
        assert not restarted
    if restarted:
        assert rs._restarted_since_shutdown(
            {"uptime": uptime}, elapsed=elapsed + later
        )
    # uptime 以字串回報也一樣
    assert rs._restarted_since_shutdown({"uptime": str(uptime)}, elapsed=elapsed) is restarted


def _not_an_int(value: str) -> bool:
    try:
        int(value)
    except ValueError:
        return True
    return False


@given(
    info=st.one_of(
        st.just({}),
        st.fixed_dictionaries(
            {
                "uptime": st.one_of(
                    st.none(),
                    st.text(max_size=5).filter(_not_an_int),
                    st.lists(st.integers(), max_size=2),
                )
            }
        ),
    ),
    elapsed=st.floats(min_value=0, max_value=10**7, allow_nan=False),
)
def test_unknown_uptime_never_counts_as_restarted(info: dict, elapsed: float) -> None:
    """uptime 缺欄位或不是數字時無法判斷，一律回 False（照原本流程等待／升級），不拋例外。"""
    assert rs._restarted_since_shutdown(info, elapsed=elapsed) is False


# ── 分批開機 ──────────────────────────────────────────────────────────────


@given(items=st.lists(st.integers(), max_size=60), size=st.integers(min_value=1, max_value=20))
def test_chunks_partition_items_and_agree_with_sleep_count(items: list[int], size: int) -> None:
    """分批後串回去等於原清單、每批不超過 size、只有最後一批可以不滿。

    ``process_scheduled_boot`` 用 ``batch_idx < (len - 1) // size`` 決定批次之間
    要不要睡：只有最後一批之後不睡，所以那個式子要剛好等於最後一批的索引。
    """
    chunks = rs._chunk(items, size)
    assert [item for chunk in chunks for item in chunk] == items
    assert all(1 <= len(chunk) <= size for chunk in chunks)
    assert all(len(chunk) == size for chunk in chunks[:-1])
    if items:
        assert len(chunks) == -(-len(items) // size)
        last_index = len(chunks) - 1
        sleeps = [
            index for index in range(len(chunks)) if index < (len(items) - 1) // size
        ]
        assert sleeps == list(range(last_index))
    else:
        assert chunks == []


@given(items=st.lists(st.integers(), max_size=10), size=st.integers(max_value=0))
def test_non_positive_chunk_size_keeps_one_batch(items: list[int], size: int) -> None:
    """批次大小不是正數時整份當一批，不拋例外。"""
    assert rs._chunk(items, size) == [items]


# ── 班級生命週期 ──────────────────────────────────────────────────────────

statuses = st.sampled_from(list(TeachingClassStatus))
optional_utc = st.one_of(st.none(), utc_datetimes)


@given(
    status=statuses,
    reclaimed_at=optional_utc,
    requested_at=optional_utc,
    now=utc_datetimes,
    later=st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=30)),
)
def test_reclaim_retry_only_for_archived_unreclaimed_and_never_undoes_itself(
    status: TeachingClassStatus,
    reclaimed_at: datetime | None,
    requested_at: datetime | None,
    now: datetime,
    later: timedelta,
) -> None:
    """只有已封存、尚未回收完的班級要重試；上次送出未滿 15 分鐘不重試；到期後時間再往後仍是到期。"""
    item = SimpleNamespace(
        status=status,
        resources_reclaimed_at=reclaimed_at,
        reclaim_requested_at=requested_at,
    )
    due = rs._class_reclaim_retry_due(item, now)
    if status != TeachingClassStatus.archived or reclaimed_at is not None:
        assert not due
    elif requested_at is None:
        assert due
    else:
        assert due is (now - requested_at >= rs.CLASS_RECLAIM_RETRY_INTERVAL)
    if due:
        assert rs._class_reclaim_retry_due(item, now + later)


end_dates = st.dates(min_value=date(2021, 1, 1), max_value=date(2034, 12, 31))


@given(
    status=statuses,
    end_date=end_dates,
    zone=st.sampled_from(FIXED_ZONES + DST_ZONES),
    now=utc_datetimes,
    earlier=st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=400)),
)
def test_class_schedule_enabled_until_the_local_end_date(
    status: TeachingClassStatus,
    end_date: date,
    zone: str,
    now: datetime,
    earlier: timedelta,
) -> None:
    """排程開機只在未封存、且班級時區的今天不晚於結束日時啟用；啟用時往前的任何時刻也啟用。"""
    item = SimpleNamespace(status=status, timezone=zone, end_date=end_date)
    enabled = rs._class_schedule_enabled(item, now)
    if status == TeachingClassStatus.archived:
        assert not enabled
    else:
        assert enabled is (now.astimezone(ZoneInfo(zone)).date() <= end_date)
    if enabled:
        assert rs._class_schedule_enabled(item, now - earlier)
    assert rs._class_schedule_enabled(None, now) is False


slot_rows = st.lists(
    st.builds(
        lambda weekday, start, length: SimpleNamespace(
            weekday=weekday,
            start_time=time(start // 60, start % 60),
            end_time=time(min(start + length, 24 * 60 - 1) // 60, min(start + length, 24 * 60 - 1) % 60),
        ),
        weekday=st.integers(min_value=0, max_value=6),
        start=st.integers(min_value=0, max_value=22 * 60),
        length=st.integers(min_value=10, max_value=240),
    ),
    max_size=4,
)


@settings(max_examples=150)
@given(
    end_date=end_dates,
    zone=st.sampled_from(FIXED_ZONES + DST_ZONES),
    rows=slot_rows,
    now=utc_datetimes,
    later=st.timedeltas(min_value=timedelta(0), max_value=timedelta(days=400)),
)
def test_class_expiry_is_monotone_and_never_before_the_end_date(
    end_date: date,
    zone: str,
    rows: list[SimpleNamespace],
    now: datetime,
    later: timedelta,
) -> None:
    """班級到期：結束日（班級時區）之前一定沒到期，結束日隔天零點一定到期，到期後永遠是到期。"""
    item = SimpleNamespace(end_date=end_date, timezone=zone)
    tz = ZoneInfo(zone)
    expired = rs._class_expired(item, rows, now)
    if expired:
        assert now.astimezone(tz).date() >= end_date
        assert rs._class_expired(item, rows, now + later)
    next_midnight = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=tz)
    assert rs._class_expired(item, rows, next_midnight.astimezone(UTC))
    day_before = datetime.combine(end_date, time.min, tzinfo=tz) - timedelta(seconds=1)
    assert not rs._class_expired(item, rows, day_before.astimezone(UTC))


@given(
    status=st.sampled_from(list(VMRequestStatus)),
    provisioning=st.one_of(st.none(), st.sampled_from(list(VMProvisioningStatus))),
)
def test_only_approved_unfailed_requests_are_live(
    status: VMRequestStatus, provisioning: VMProvisioningStatus | None
) -> None:
    """申請單只有「已核准、而且沒有標成 failed（已消耗）」才算活單；其他一律不再接管。

    Regression: efb37b88 使用者刪機後申請單被標成已消耗，排程器在鎖定後沒再確認，
    把它寫回 completed，下個 tick 發現機器不見又重新 clone 出來。
    """
    request = SimpleNamespace(status=status, provisioning_status=provisioning)
    inactive = coordinator._is_consumed_or_inactive(request)
    assert inactive is (
        status != VMRequestStatus.approved or provisioning == VMProvisioningStatus.failed
    )
    if provisioning == VMProvisioningStatus.failed:
        assert inactive


@given(
    prefix=st.text(max_size=20),
    suffix=st.text(max_size=20),
    marker=st.sampled_from(coordinator._GPU_START_ERROR_MARKERS),
    data=st.data(),
)
def test_gpu_start_failure_markers_match_in_any_case(
    prefix: str, suffix: str, marker: str, data: st.DataObject
) -> None:
    """qmstart 任務 log 裡出現任何一個 vGPU／直通的特徵字串（不分大小寫）就算顯卡開不了機。"""
    flips = data.draw(st.lists(st.booleans(), min_size=len(marker), max_size=len(marker)))
    variant = "".join(
        ch.upper() if flip else ch for ch, flip in zip(marker, flips, strict=True)
    )
    assert coordinator._is_gpu_start_failure(prefix + variant + suffix)


@given(message=st.text(alphabet="abcdefghijklmnopqrstuvwxyz :-0123456789", max_size=40))
def test_messages_without_markers_are_not_gpu_failures(message: str) -> None:
    """沒有任何特徵字串的錯誤訊息不算顯卡問題（不會被當成等 GPU 而一直重試）。"""
    lower = message.lower()
    if not any(marker in lower for marker in coordinator._GPU_START_ERROR_MARKERS):
        assert not coordinator._is_gpu_start_failure(message)


@given(name=st.one_of(st.none(), st.text(max_size=80)))
def test_safe_zone_is_total(name: str | None) -> None:
    """任何時區字串（含空字串、路徑、NUL、超長字串）都解析得出 ZoneInfo，不讓整輪排程中斷。"""
    with mock.patch.object(rs.logger, "warning"):
        zone = rs._safe_zone(name)
    assert isinstance(zone, ZoneInfo)
    if not name:
        assert zone.key == recurrence.DEFAULT_TIMEZONE
