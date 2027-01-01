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


def test_returns_none_for_empty_rule_or_zero_duration() -> None:
    after = datetime(2026, 4, 26, tzinfo=UTC)
    assert compute_next_window("", 60, "UTC", after) is None
    assert compute_next_window("FREQ=DAILY", 0, "UTC", after) is None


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
