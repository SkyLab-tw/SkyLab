"""機器使用時段與自動關機提醒（``services/resource/resource_service``）的不變量。

``start_window_state`` 與 ``_session_status`` 本身不碰外部系統（資料由呼叫端傳入），
時間經 ``_utc_now`` 固定；開機檢查 ``_enforce_start_window`` 的兩個 repository 查詢
換成替身，驗證它與卡片上的判斷一致。
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.domain.resource_markers import RESOURCE_DELETED_MARKERS
from app.exceptions import BadRequestError
from app.models import TeachingClass, TeachingClassStatus
from app.repositories import resource as resource_repo
from app.repositories import vm_request as vm_request_repo
from app.services.governance.lifecycle_policy import expiry_datetime
from app.services.resource import resource_service as rs

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
seconds = st.integers(-10 * 86400, 10 * 86400)
moments = seconds.map(lambda s: NOW + timedelta(seconds=s))
# DB 讀回來可能沒有時區，程式一律當 UTC
maybe_naive = moments.flatmap(
    lambda dt: st.sampled_from([dt, dt.replace(tzinfo=None)])
)

requests = st.one_of(
    st.none(),
    st.builds(
        SimpleNamespace,
        start_at=st.one_of(st.none(), maybe_naive),
        end_at=st.one_of(st.none(), maybe_naive),
        resource_warning=st.sampled_from(
            [None, "", "PVE 回應慢", *sorted(RESOURCE_DELETED_MARKERS)]
        ),
    ),
)
personal_resources = st.builds(
    SimpleNamespace,
    teaching_class_id=st.just(None),
    request_id=st.just(None),
)
class_resources = st.builds(
    SimpleNamespace,
    teaching_class_id=st.uuids(),
    request_id=st.just(None),
)


class _ClassSession:
    """只實作 ``start_window_state`` 查班級狀態需要的 ``get``。"""

    def __init__(self, teaching_class: SimpleNamespace | None) -> None:
        self.teaching_class = teaching_class

    def get(self, model: object, _key: object) -> SimpleNamespace | None:
        return self.teaching_class if model is TeachingClass else None


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ── 核准使用時段 ──────────────────────────────────────────────────────────


@given(request=requests, resource=personal_resources)
def test_start_window_state_follows_the_approved_window(
    request: SimpleNamespace | None, resource: SimpleNamespace
) -> None:
    """時段還沒開始、已經結束才擋；時段完整才算數；回傳的起訖一律是 UTC。

    Regression: cbd66a35 機器刪除或轉範本後申請單仍保留 vmid，PVE 把同一個 VMID
    配給下一台新機器時，新機器沿用舊申請的時段，開機與主控台都被錯擋；已結案
    （RESOURCE_DELETED_MARKERS）的申請不算。
    """
    with mock.patch.object(rs, "_utc_now", return_value=NOW):
        reason, start, end = rs.start_window_state(
            session=None,  # type: ignore[arg-type]
            vmid=101,
            db_resource=resource,
            latest_request=request,
        )
    closed = request is not None and request.resource_warning in RESOURCE_DELETED_MARKERS
    if closed or request is None or not request.start_at or not request.end_at:
        assert (reason, start, end) == (None, None, None)
        return
    assert start == _utc(request.start_at) and end == _utc(request.end_at)
    assert start.tzinfo is not None and end.tzinfo is not None
    if NOW < start:
        assert reason == "window_not_started"
    elif NOW >= end:
        assert reason == "window_ended"
    else:
        assert reason is None


@given(request=requests, class_id=st.uuids())
def test_class_machines_ignore_request_windows(
    request: SimpleNamespace | None, class_id: object
) -> None:
    """班級為 active 時，課堂機器不受申請時段限制，不論申請單寫了什麼。"""
    resource = SimpleNamespace(teaching_class_id=class_id, request_id=None)
    with mock.patch.object(rs, "_utc_now", return_value=NOW):
        assert rs.start_window_state(
            session=None,  # type: ignore[arg-type]
            vmid=101,
            db_resource=resource,
            latest_request=request,
            teaching_class_status=TeachingClassStatus.active,
        ) == (None, None, None)


@given(
    request=requests,
    resource=st.one_of(st.none(), personal_resources, class_resources),
    class_status=st.one_of(st.sampled_from(list(TeachingClassStatus)), st.none()),
)
def test_start_check_agrees_with_the_card(
    request: SimpleNamespace | None,
    resource: SimpleNamespace | None,
    class_status: TeachingClassStatus | None,
) -> None:
    """按下開機時的檢查與卡片上的「能不能開」（start_blocked_reason）結果一致。

    包含課堂機器：班級不是 active（含查不到班級）時兩側都擋下，active 時
    不受申請時段限制。``class_status`` 為 None 表示 ``session.get`` 查不到班級。
    """
    teaching_class = (
        None if class_status is None else SimpleNamespace(status=class_status)
    )
    session = _ClassSession(teaching_class)
    with (
        mock.patch.object(rs, "_utc_now", return_value=NOW),
        mock.patch.object(resource_repo, "get_resource_by_vmid", return_value=resource),
        mock.patch.object(
            vm_request_repo, "get_window_request_for_vmid", return_value=request
        ),
    ):
        reason, _s, _e = rs.start_window_state(
            session=session,  # type: ignore[arg-type]
            vmid=101,
            db_resource=resource,
            latest_request=request,
        )
        if reason is None:
            rs._enforce_start_window(session=session, vmid=101)  # type: ignore[arg-type]
        else:
            with pytest.raises(BadRequestError):
                rs._enforce_start_window(session=session, vmid=101)  # type: ignore[arg-type]


# ── 自動關機與到期提醒 ────────────────────────────────────────────────────

policies = st.builds(
    SimpleNamespace,
    practice_warning_minutes=st.integers(1, 120),
    expiry_warning_hours=st.integers(1, 720),
)
session_resources = st.builds(
    SimpleNamespace,
    auto_stop_at=st.one_of(st.none(), moments),
    auto_stop_reason=st.sampled_from(
        [None, "ttl_expired", "idle", "practice_quota", "window_grace"]
    ),
    request_id=st.just(None),
    expiry_date=st.one_of(
        st.none(), st.integers(-5, 40).map(lambda d: NOW.date() + timedelta(days=d))
    ),
    batch_job_id=st.sampled_from([None, None, 7]),
)


def _status(resource: SimpleNamespace | None, running: bool, policy: SimpleNamespace):
    with mock.patch.object(rs, "_utc_now", return_value=NOW):
        return rs._session_status(
            session=None,  # type: ignore[arg-type]
            vmid=101,
            resource=resource,
            running=running,
            policy=policy,
        )


@given(resource=session_resources, policy=policies)
def test_auto_stop_countdown_never_reads_zero(
    resource: SimpleNamespace, policy: SimpleNamespace
) -> None:
    """自動關機倒數至少 1 分鐘，而且是無條件進位：剩 61 秒顯示 2 分鐘、時間到了顯示 1。

    Regression: ec9fdf70 分鐘數無條件捨去，最後一分鐘內、或時間到了但排程器（每 60 秒
    一輪）還沒關機時，畫面寫「將在約 0 分鐘後自動關機」。
    """
    status = _status(resource, True, policy)
    if resource.auto_stop_at is None:
        assert status.minutes_until_stop is None
        return
    minutes = status.minutes_until_stop
    assert minutes is not None and minutes >= 1
    remaining = (resource.auto_stop_at - NOW).total_seconds()
    if remaining > 0:
        assert minutes == math.ceil(remaining / 60)
        assert (minutes - 1) * 60 < remaining <= minutes * 60
    else:
        assert minutes == 1


@given(resource=session_resources, policy=policies, running=st.booleans())
def test_warning_flags_are_consistent(
    resource: SimpleNamespace, policy: SimpleNamespace, running: bool
) -> None:
    """要不要提醒只看提醒原因；關機提醒比到期提醒優先；沒開機的機器什麼都不提醒、不能延長。"""
    status = _status(resource, running, policy)
    assert status.should_warn == (status.warn_reason is not None)
    if not running:
        assert status.minutes_until_stop is None
        assert status.hours_until_expiry is None
        assert not status.should_warn
        assert not status.can_extend
        return
    stop_warn = (
        status.minutes_until_stop is not None
        and status.minutes_until_stop <= policy.practice_warning_minutes
    )
    if stop_warn:
        assert status.warn_reason == "auto_stop"
    if status.warn_reason == "expiry":
        assert not stop_warn
        assert status.expiry_at is not None and status.expiry_at > NOW
    assert status.can_extend == (resource.auto_stop_reason in {"practice_quota", "window_grace"})


@given(resource=session_resources, policy=policies)
def test_expiry_uses_the_lifecycle_policy_boundary(
    resource: SimpleNamespace, policy: SimpleNamespace
) -> None:
    """提醒卡片上的到期時間就是生命週期政策（TTL 刪除）用的那個界線，剩餘小時不為負。

    Regression: 1368bf2b 卡片原本把到期日的隔天 00:00 當成到期，生命週期政策用當天
    00:00，兩邊差一天，到期提醒反覆出現。
    """
    status = _status(resource, True, policy)
    if resource.expiry_date is None or resource.batch_job_id is not None:
        assert status.expiry_at is None and status.hours_until_expiry is None
        return
    assert status.expiry_at == expiry_datetime(resource.expiry_date)
    assert status.hours_until_expiry is not None and status.hours_until_expiry >= 0
    delta_h = (status.expiry_at - NOW).total_seconds() / 3600
    if delta_h > 0:
        assert status.hours_until_expiry == math.ceil(delta_h)


@given(day=st.dates(min_value=date(2000, 1, 1), max_value=date(2100, 1, 1)))
def test_expiry_boundary_is_midnight_utc_of_that_day(day: date) -> None:
    """到期界線是到期日當天 00:00 UTC，相鄰兩天剛好差 24 小時。"""
    boundary = expiry_datetime(day)
    assert boundary.date() == day and boundary.utcoffset() == timedelta(0)
    assert (boundary.hour, boundary.minute, boundary.second) == (0, 0, 0)
    assert expiry_datetime(day + timedelta(days=1)) - boundary == timedelta(days=1)
