"""個人申請機器的核准使用時段：start_window_state 與開機檢查共用同一份判斷。"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.i18n import t
from app.exceptions import BadRequestError
from app.models import TeachingClass, TeachingClassStatus
from app.services.resource import resource_service

WINDOW_START = datetime(2026, 9, 2, 9, 10, tzinfo=UTC)
WINDOW_END = datetime(2026, 9, 9, 15, 59, 59, tzinfo=UTC)


def _patch(monkeypatch, *, now, request, resource=None):
    monkeypatch.setattr(resource_service, "_utc_now", lambda: now)
    monkeypatch.setattr(
        resource_service.vm_request_repo,
        "get_window_request_for_vmid",
        lambda **_kwargs: request,
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **_kwargs: resource or SimpleNamespace(teaching_class_id=None),
    )


def _request():
    return SimpleNamespace(start_at=WINDOW_START, end_at=WINDOW_END)


@pytest.mark.parametrize(
    ("now", "reason"),
    [
        (datetime(2026, 9, 1, 0, 0, tzinfo=UTC), "window_not_started"),
        (datetime(2026, 9, 5, 0, 0, tzinfo=UTC), None),
        (datetime(2026, 9, 26, 4, 38, tzinfo=UTC), "window_ended"),
    ],
)
def test_start_window_state_reports_reason_and_window(monkeypatch, now, reason) -> None:
    _patch(monkeypatch, now=now, request=_request())

    got_reason, start_at, end_at = resource_service.start_window_state(
        session=object(), vmid=484,
    )

    assert got_reason == reason
    assert start_at == WINDOW_START
    assert end_at == WINDOW_END


class _ClassSession:
    """只回答班級查詢的假 session（start_window_state 的班級狀態來源）。"""

    def __init__(self, status):
        self.status = status

    def get(self, model, _key):
        if model is TeachingClass:
            return SimpleNamespace(status=self.status)
        return None


def test_start_window_state_ignores_class_machines(monkeypatch) -> None:
    _patch(
        monkeypatch,
        now=datetime(2026, 9, 26, tzinfo=UTC),
        request=_request(),
        resource=SimpleNamespace(teaching_class_id="class-1"),
    )

    assert (
        resource_service.start_window_state(
            session=_ClassSession(TeachingClassStatus.active), vmid=478
        )
        == (None, None, None)
    )


def test_start_window_state_without_window(monkeypatch) -> None:
    _patch(monkeypatch, now=datetime(2026, 9, 26, tzinfo=UTC), request=None)

    assert resource_service.start_window_state(session=object(), vmid=484) == (None, None, None)


def test_enforce_start_window_raises_translated_message_after_window(monkeypatch) -> None:
    _patch(monkeypatch, now=datetime(2026, 9, 26, 4, 38, tzinfo=UTC), request=_request())

    with pytest.raises(BadRequestError) as exc:
        resource_service._enforce_start_window(session=object(), vmid=484)

    assert exc.value.message == t("resource.start_window_ended")


@pytest.mark.parametrize(
    ("action", "resource_type"), [("start", "lxc"), ("reboot", "lxc"), ("reset", "qemu")]
)
def test_expired_window_rejects_power_on_actions(monkeypatch, action, resource_type) -> None:
    # reset 只送 qemu：LXC 的 reset 由 test_control_rejects_reset_for_lxc 另外驗證
    _patch(monkeypatch, now=datetime(2026, 9, 26, tzinfo=UTC), request=_request())
    calls = []
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "control",
        lambda *args: calls.append(args),
    )

    with pytest.raises(BadRequestError) as exc:
        resource_service.control(
            session=object(),
            vmid=484,
            action=action,
            resource_info={"node": "pve1", "type": resource_type},
            user_id=uuid4(),
        )

    assert exc.value.message == t("resource.start_window_ended")
    assert calls == []


@pytest.mark.parametrize("action", ["stop", "shutdown"])
def test_user_stop_keeps_expired_window_auto_stop(monkeypatch, action) -> None:
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **_: SimpleNamespace(auto_stop_reason="window_grace"),
    )
    cleared = []
    monkeypatch.setattr(
        resource_service.resource_repo,
        "set_auto_stop",
        lambda **kwargs: cleared.append(kwargs),
    )
    monkeypatch.setattr(resource_service.proxmox_service, "control", lambda *_: None)
    monkeypatch.setattr(resource_service.audit_service, "log_action", lambda **_: None)

    resource_service.control(
        session=object(),
        vmid=484,
        action=action,
        resource_info={"node": "pve1", "type": "lxc"},
        user_id=uuid4(),
    )

    assert cleared == []


def test_start_window_state_ignores_request_of_deleted_machine(monkeypatch) -> None:
    """機器刪除後申請單仍保留 vmid；VMID 被新機器回收時不能沿用舊時段擋開機。"""
    from app.domain.resource_markers import RESOURCE_DELETED_BY_USER_MARKER

    consumed = SimpleNamespace(
        start_at=WINDOW_START,
        end_at=WINDOW_END,
        resource_warning=RESOURCE_DELETED_BY_USER_MARKER,
    )
    _patch(monkeypatch, now=datetime(2026, 9, 26, tzinfo=UTC), request=consumed)

    assert resource_service.start_window_state(session=object(), vmid=484) == (
        None,
        None,
        None,
    )


def test_start_window_state_reports_class_inactive(monkeypatch) -> None:
    """班級非 active（例如 partial_failed）時卡片也要看到阻擋原因，不能只擋在開機檢查。"""
    _patch(
        monkeypatch,
        now=datetime(2026, 9, 5, tzinfo=UTC),
        request=_request(),
        resource=SimpleNamespace(teaching_class_id="class-1"),
    )

    assert (
        resource_service.start_window_state(
            session=_ClassSession(TeachingClassStatus.partial_failed), vmid=478
        )
        == ("class_inactive", None, None)
    )


def test_start_window_state_active_class_ignores_expiry(monkeypatch) -> None:
    """班級 active 時到期日與申請時段都不擋（課後練習照常開機）。"""
    _patch(
        monkeypatch,
        now=datetime(2026, 9, 26, tzinfo=UTC),
        request=_request(),
        resource=SimpleNamespace(
            teaching_class_id="class-1", expiry_date=datetime(2026, 9, 1).date()
        ),
    )

    assert (
        resource_service.start_window_state(
            session=_ClassSession(TeachingClassStatus.active), vmid=478
        )
        == (None, None, None)
    )


def test_start_window_state_reports_expired(monkeypatch) -> None:
    """到期日已過（00:00 UTC 起）就擋開機，即使核准時段還在進行中。"""
    _patch(
        monkeypatch,
        now=datetime(2026, 9, 5, tzinfo=UTC),
        request=_request(),
        resource=SimpleNamespace(
            teaching_class_id=None, expiry_date=datetime(2026, 9, 5).date()
        ),
    )

    assert resource_service.start_window_state(session=object(), vmid=484) == (
        "expired",
        None,
        None,
    )


def test_enforce_start_window_raises_translated_expired(monkeypatch) -> None:
    _patch(
        monkeypatch,
        now=datetime(2026, 9, 26, tzinfo=UTC),
        request=_request(),
        resource=SimpleNamespace(
            teaching_class_id=None, expiry_date=datetime(2026, 9, 1).date()
        ),
    )

    with pytest.raises(BadRequestError) as exc:
        resource_service._enforce_start_window(session=object(), vmid=484)

    assert exc.value.message == t("resource.start_expired")


def test_enforce_start_window_raises_translated_class_inactive(monkeypatch) -> None:
    _patch(
        monkeypatch,
        now=datetime(2026, 9, 5, tzinfo=UTC),
        request=_request(),
        resource=SimpleNamespace(teaching_class_id="class-1"),
    )

    with pytest.raises(BadRequestError) as exc:
        resource_service._enforce_start_window(
            session=_ClassSession(TeachingClassStatus.partial_failed), vmid=478
        )

    assert exc.value.message == t("resource.teaching_class_not_active")


def test_control_rejects_reset_for_lxc(monkeypatch) -> None:
    """PVE 的 LXC 沒有 reset 端點：後端先回清楚的 400，不送去 PVE。"""
    calls = []
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "control",
        lambda *args: calls.append(args),
    )

    with pytest.raises(BadRequestError) as exc:
        resource_service.control(
            session=object(),
            vmid=484,
            action="reset",
            resource_info={"node": "pve1", "type": "lxc"},
            user_id=uuid4(),
        )

    assert exc.value.message == t("resource.reset_not_supported_lxc")
    assert calls == []
