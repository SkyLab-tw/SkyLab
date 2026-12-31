"""Unit tests for the pure RRULE helpers in services.scheduling.recurrence.

These cover the core scheduler invariants:
- Window timing matches the configured timezone (cross-DST aware).
- ``is_in_window`` honors UTC/naive datetimes consistently.
- RRULE construction helpers produce valid strings.
- Exhausted RRULEs (``UNTIL`` already past) yield ``None``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.services.scheduling.recurrence import (
    compute_next_window,
    is_in_window,
)

# ─── compute_next_window ─────────────────────────────────────────────────────


def test_weekly_rule_picks_next_friday_in_taipei() -> None:
    """Friday 13:00 Asia/Taipei == 05:00 UTC the same day."""
    rule = "FREQ=WEEKLY;BYDAY=FR;BYHOUR=13;BYMINUTE=0"
    # 2026-04-26 is a Sunday; next Friday is 2026-05-01.
    after = datetime(2026, 4, 26, 10, 0, tzinfo=UTC)
    window = compute_next_window(rule, 240, "Asia/Taipei", after)
    assert window is not None
    start, end = window
    assert start == datetime(2026, 5, 1, 5, 0, tzinfo=UTC)
    assert end == datetime(2026, 5, 1, 9, 0, tzinfo=UTC)


def test_daily_rule_returns_today_when_after_is_exactly_at_window_start() -> None:
    rule = "FREQ=DAILY;BYHOUR=8;BYMINUTE=0"
    # 08:00 Asia/Taipei is 00:00 UTC; ``after`` lands exactly on the window
    # start, so the inclusive boundary must return today's window, not
    # tomorrow's.
    after = datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    window = compute_next_window(rule, 60, "Asia/Taipei", after)
    assert window is not None
    start, end = window
    assert start == after
    assert end == after + timedelta(minutes=60)


def test_daily_rule_returns_today_when_after_is_before_window() -> None:
    rule = "FREQ=DAILY;BYHOUR=8;BYMINUTE=0"
    # 07:00 Asia/Taipei (23:00 UTC the previous day) is one hour before the
    # 08:00 window, so the next window is still today.
    after = datetime(2026, 4, 30, 23, 0, tzinfo=UTC)
    window = compute_next_window(rule, 60, "Asia/Taipei", after)
    assert window is not None
    start, end = window
    assert start == datetime(2026, 5, 1, 0, 0, tzinfo=UTC)
    assert end == start + timedelta(minutes=60)


def test_returns_none_when_until_already_past() -> None:
    rule = "FREQ=WEEKLY;BYDAY=FR;BYHOUR=13;BYMINUTE=0;UNTIL=20200101T000000Z"
    after = datetime(2026, 4, 26, tzinfo=UTC)
    assert compute_next_window(rule, 240, "Asia/Taipei", after) is None


def test_returns_none_for_empty_rule_or_zero_duration() -> None:
    after = datetime(2026, 4, 26, tzinfo=UTC)
    assert compute_next_window("", 60, "UTC", after) is None
    assert compute_next_window("FREQ=DAILY", 0, "UTC", after) is None


def test_naive_after_is_treated_as_utc() -> None:
    """Defensive: callers occasionally pass naive datetimes; we should attach
    UTC rather than mis-interpret as local time."""
    rule = "FREQ=DAILY;BYHOUR=12;BYMINUTE=0"
    naive = datetime(2026, 4, 26, 0, 0)  # tzinfo=None
    aware = datetime(2026, 4, 26, 0, 0, tzinfo=UTC)
    assert compute_next_window(rule, 30, "UTC", naive) == compute_next_window(
        rule, 30, "UTC", aware
    )


def test_dst_boundary_us_pacific() -> None:
    """DST forward-jump (2026-03-08 02:00 → 03:00 in US/Pacific) should not
    drop or duplicate the daily 09:00 window."""
    rule = "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
    # The day before the spring-forward (Mar 7 PST = UTC-8).
    after = datetime(2026, 3, 7, 0, 0, tzinfo=UTC)
    w1 = compute_next_window(rule, 60, "America/Los_Angeles", after)
    assert w1 is not None
    # The day of (Mar 8 PDT = UTC-7) — windows shift by one hour in UTC.
    after2 = datetime(2026, 3, 8, 12, 0, tzinfo=UTC)
    w2 = compute_next_window(rule, 60, "America/Los_Angeles", after2)
    assert w2 is not None
    # PST → PDT means 09:00 local moves from 17:00 UTC to 16:00 UTC.
    assert w1[0].hour == 17
    assert w2[0].hour == 16


def test_default_timezone_used_when_none() -> None:
    rule = "FREQ=DAILY;BYHOUR=9;BYMINUTE=0"
    after = datetime(2026, 4, 26, 0, 0, tzinfo=UTC)
    # None and explicit "Asia/Taipei" should match the default.
    assert compute_next_window(rule, 60, None, after) == compute_next_window(
        rule, 60, "Asia/Taipei", after
    )


def test_biweekly_rule_phase_does_not_depend_on_the_call_day() -> None:
    """每兩週的規則：週一查與週二查，算出的是同一個下一個時段。

    起點若跟著呼叫當天，週一查會回當天 09:00、週二查會回下週的星期一，
    週期相位每輪都漂移；固定起點後同一條規則的時段集合不變，兩個呼叫
    都指向下一個在相位上的星期一（2026-05-04）。
    """
    rule = "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO;BYHOUR=9;BYMINUTE=0"
    # 2026-04-27 是星期一，2026-04-28 是星期二
    monday = compute_next_window(rule, 60, "UTC", datetime(2026, 4, 27, tzinfo=UTC))
    tuesday = compute_next_window(rule, 60, "UTC", datetime(2026, 4, 28, tzinfo=UTC))
    assert monday is not None and tuesday is not None
    assert monday == tuesday
    assert monday[0] == datetime(2026, 5, 4, 9, 0, tzinfo=UTC)
    # 時段過了之後，下一個才是 14 天後，不是 7 天後
    after = compute_next_window(
        rule, 60, "UTC", datetime(2026, 5, 4, 9, 0, tzinfo=UTC) + timedelta(seconds=1)
    )
    assert after is not None
    assert after[0] - monday[0] == timedelta(days=14)


def test_every_other_day_rule_keeps_its_parity() -> None:
    """INTERVAL=2 的每日規則：連續兩天查到的時段相隔 2 天，相位固定。"""
    rule = "FREQ=DAILY;INTERVAL=2;BYHOUR=9;BYMINUTE=0"
    first = compute_next_window(rule, 60, "UTC", datetime(2026, 4, 27, tzinfo=UTC))
    second = compute_next_window(
        rule, 60, "UTC", datetime(2026, 4, 27, tzinfo=UTC) + timedelta(days=1)
    )
    assert first is not None and second is not None
    assert second[0] - first[0] == timedelta(days=2)


# ─── is_in_window ────────────────────────────────────────────────────────────


def test_is_in_window_true_at_start() -> None:
    start = datetime(2026, 5, 1, 5, 0, tzinfo=UTC)
    end = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)
    assert is_in_window(start, end, start) is True


def test_is_in_window_false_at_end() -> None:
    start = datetime(2026, 5, 1, 5, 0, tzinfo=UTC)
    end = datetime(2026, 5, 1, 9, 0, tzinfo=UTC)
    # Inclusive start, exclusive end.
    assert is_in_window(start, end, end) is False


def test_is_in_window_false_when_either_bound_is_none() -> None:
    now = datetime(2026, 5, 1, 6, 0, tzinfo=UTC)
    assert is_in_window(None, now, now) is False
    assert is_in_window(now, None, now) is False
    assert is_in_window(None, None, now) is False


def test_is_in_window_handles_naive_datetimes_as_utc() -> None:
    start = datetime(2026, 5, 1, 5, 0)  # naive
    end = datetime(2026, 5, 1, 9, 0)  # naive
    now = datetime(2026, 5, 1, 7, 0, tzinfo=UTC)
    assert is_in_window(start, end, now) is True


# ─── get_schedule_policy ─────────────────────────────────────────────────────


def test_schedule_policy_keeps_explicit_zero_grace_and_interval(monkeypatch) -> None:
    """0 是合法設定（ge=0），不能被 ``or`` 換回預設的 30 分鐘／10 秒。"""
    from types import SimpleNamespace

    from app.services.scheduling import recurrence

    config = SimpleNamespace(
        scheduled_boot_batch_size=5,
        scheduled_boot_batch_interval_seconds=0,
        scheduled_boot_lead_time_minutes=5,
        window_grace_period_minutes=0,
        practice_session_hours=3,
        practice_warning_minutes=30,
        expiry_warning_hours=24,
    )
    monkeypatch.setattr(
        recurrence.proxmox_config_repo, "get_proxmox_config", lambda _session: config
    )

    policy = recurrence.get_schedule_policy(session=None)  # type: ignore[arg-type]

    assert policy.window_grace_minutes == 0
    assert policy.boot_batch_interval_seconds == 0
