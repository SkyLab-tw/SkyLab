"""Recurrence schedule utilities.

This module owns RRULE parsing and "next window" computation used by the
scheduler. Stored fields on ``VMRequest`` / ``BatchProvisionJob``:

- ``recurrence_rule`` — RFC 5545 RRULE string (e.g. ``FREQ=WEEKLY;BYDAY=FR``).
- ``recurrence_duration_minutes`` — length of one occurrence window.
- ``schedule_timezone`` — IANA tz name; the RRULE is interpreted in this tz.

Window computation is timezone-aware: the RRULE start is anchored at a
fixed epoch (see ``_RRULE_DTSTART``) in the requested timezone, then
advanced via ``dateutil.rrule``. Returned datetimes are UTC-aware.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr
from sqlmodel import Session

from app.repositories import proxmox_config as proxmox_config_repo

DEFAULT_TIMEZONE = "Asia/Taipei"

# RRULE 的固定起點（1970-01-01 是星期四）。以今天為起點時，INTERVAL 規則的
# 週期相位會跟著呼叫當天漂移：同一條每兩週的規則，週一查與週二查算出的
# 下一個時段可能落在不同的週。固定起點讓同一條規則在任何時間查到的
# 下一個時段都一致，INTERVAL 的週次以這個起點為第 0 期。只存牆上時間，
# 呼叫時再換成規則的時區（當地午夜）。
_RRULE_DTSTART = datetime(1970, 1, 1)


@dataclass(frozen=True)
class SchedulePolicy:
    """Admin-tunable scheduled boot / auto-stop parameters."""

    boot_batch_size: int
    boot_batch_interval_seconds: int
    boot_lead_time_minutes: int
    window_grace_minutes: int
    practice_session_hours: int
    practice_warning_minutes: int
    expiry_warning_hours: int


# Defaults match the model's server defaults — used only when no
# ProxmoxConfig row exists yet (fresh installs).
_DEFAULT_POLICY = SchedulePolicy(
    boot_batch_size=5,
    boot_batch_interval_seconds=10,
    boot_lead_time_minutes=5,
    window_grace_minutes=30,
    practice_session_hours=3,
    practice_warning_minutes=30,
    expiry_warning_hours=24,
)


def _configured(value: int | None, default: int) -> int:
    """設定值；只有沒填（None）才用預設。

    批次間隔與寬限期的合法範圍包含 0，用 ``value or default`` 會把管理員
    明確設定的 0 悄悄換回預設值（例如寬限 0 分鐘實際仍多跑 30 分鐘）。
    """
    return default if value is None else int(value)


def get_schedule_policy(*, session: Session) -> SchedulePolicy:
    config = proxmox_config_repo.get_proxmox_config(session)
    if config is None:
        return _DEFAULT_POLICY
    return SchedulePolicy(
        boot_batch_size=max(int(config.scheduled_boot_batch_size or 5), 1),
        boot_batch_interval_seconds=max(
            _configured(config.scheduled_boot_batch_interval_seconds, 10), 0
        ),
        boot_lead_time_minutes=max(
            _configured(config.scheduled_boot_lead_time_minutes, 5), 0
        ),
        window_grace_minutes=max(
            _configured(config.window_grace_period_minutes, 30), 0
        ),
        practice_session_hours=max(int(config.practice_session_hours or 3), 1),
        practice_warning_minutes=max(int(config.practice_warning_minutes or 30), 1),
        expiry_warning_hours=max(int(config.expiry_warning_hours or 24), 1),
    )


def compute_next_window(
    rule: str,
    duration_minutes: int,
    timezone: str | None,
    after: datetime,
) -> tuple[datetime, datetime] | None:
    """Return (window_start_utc, window_end_utc) of the first occurrence
    starting at-or-after ``after`` (UTC). ``None`` if the RRULE has been
    exhausted (e.g. an UNTIL clause has passed).

    The RRULE is anchored at the fixed epoch ``_RRULE_DTSTART`` in the
    requested tz, then advanced. ``BYHOUR``/``BYMINUTE`` clauses in the
    rule pin the actual time-of-day; anchoring at ``after``'s day instead
    would shift ``INTERVAL`` rules to a different phase on every call.
    """
    if not rule or duration_minutes <= 0:
        return None

    tz = ZoneInfo(timezone or DEFAULT_TIMEZONE)
    after_utc = _ensure_utc(after)
    after_local = after_utc.astimezone(tz)
    dtstart = _RRULE_DTSTART.replace(tzinfo=tz)

    rule_set = rrulestr(rule, dtstart=dtstart)
    occurrence = rule_set.after(after_local, inc=True)
    if occurrence is None:
        return None

    # rrulestr returns a tz-aware datetime when dtstart is tz-aware.
    start_utc = occurrence.astimezone(UTC)
    end_utc = start_utc + timedelta(minutes=duration_minutes)
    return start_utc, end_utc


def is_in_window(
    window_start: datetime | None,
    window_end: datetime | None,
    now: datetime,
) -> bool:
    if window_start is None or window_end is None:
        return False
    now_utc = _ensure_utc(now)
    return _ensure_utc(window_start) <= now_utc < _ensure_utc(window_end)


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


__all__ = [
    "DEFAULT_TIMEZONE",
    "SchedulePolicy",
    "compute_next_window",
    "get_schedule_policy",
    "is_in_window",
]
