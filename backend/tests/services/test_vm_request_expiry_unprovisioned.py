"""已核准但始終沒開出機器的申請：時段內佔配額，時段結束就過期並釋放。

- 時段內（end_at 未到）照常計入配額
- 時段結束、沒有 vmid → 排程標成 expired，配額不再計入
- clone 正在跑的不動；沒有結束時間（immediate 模式）的保守地一直計入
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session, select

from app.core.config import settings
from app.exceptions import ProxmoxError
from app.models import (
    AuditAction,
    User,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.repositories import vm_request as vm_request_repo
from app.services.resource import quota_service
from app.services.scheduling import coordinator
from app.services.vm import vm_request_expiry_service


def _db_fixture_available() -> bool:
    from tests.conftest import _assert_safe_pytest_database_target

    try:
        _assert_safe_pytest_database_target()
    except RuntimeError:
        return False
    return True


requires_test_db = pytest.mark.skipif(
    not _db_fixture_available(),
    reason="需要測試用資料庫（見 tests/conftest.py 的 _assert_safe_pytest_database_target）",
)

NOW = datetime.now(UTC)


def _row(
    user_id: uuid.UUID,
    *,
    status: VMRequestStatus = VMRequestStatus.approved,
    end_at: datetime | None,
    vmid: int | None = None,
    provisioning_status: VMProvisioningStatus = VMProvisioningStatus.failed,
    provisioning_started_at: datetime | None = None,
) -> VMRequest:
    return VMRequest(
        user_id=user_id,
        reason="unprovisioned expiry test",
        resource_type="lxc",
        hostname=f"unprov-{uuid.uuid4().hex[:8]}",
        password="encrypted-placeholder",
        cores=2,
        memory=2048,
        rootfs_size=10,
        status=status,
        vmid=vmid,
        provisioning_status=provisioning_status,
        provisioning_started_at=provisioning_started_at,
        start_at=NOW - timedelta(days=2),
        end_at=end_at,
        created_at=NOW - timedelta(days=3),
    )


def _superuser_id(db: Session) -> uuid.UUID:
    return db.exec(select(User).where(User.email == settings.FIRST_SUPERUSER)).one().id


@requires_test_db
def test_only_unprovisioned_approved_requests_past_end_are_selected(db: Session) -> None:
    user_id = _superuser_id(db)
    ended = _row(user_id, end_at=NOW - timedelta(hours=1))
    in_window = _row(user_id, end_at=NOW + timedelta(hours=1))
    open_ended = _row(user_id, end_at=None)
    provisioned = _row(user_id, end_at=NOW - timedelta(hours=1), vmid=987654)
    pending = _row(
        user_id, status=VMRequestStatus.pending, end_at=NOW - timedelta(hours=1)
    )

    try:
        db.add_all([ended, in_window, open_ended, provisioned, pending])
        db.flush()

        picked = {
            row.id
            for row in vm_request_repo.list_expired_unprovisioned_approved_vm_requests(
                session=db, at_time=NOW, limit=1000
            )
        }

        assert ended.id in picked
        assert in_window.id not in picked
        # immediate 模式沒有結束時間，沒有時段可結束
        assert open_ended.id not in picked
        # 已開出機器的由 process_due_request_stops 管
        assert provisioned.id not in picked
        # pending 走既有的 list_expired_pending_vm_requests
        assert pending.id not in picked
    finally:
        db.rollback()


@requires_test_db
def test_quota_releases_unprovisioned_request_only_after_window_ends(
    db: Session,
) -> None:
    user_id = _superuser_id(db)
    rows = {
        "ended": _row(user_id, end_at=NOW - timedelta(hours=1)),
        "in_window": _row(user_id, end_at=NOW + timedelta(hours=1)),
        "open_ended": _row(user_id, end_at=None),
        "ended_but_cloning": _row(
            user_id,
            end_at=NOW - timedelta(minutes=1),
            provisioning_status=VMProvisioningStatus.running,
            provisioning_started_at=NOW - timedelta(minutes=5),
        ),
        "pending_ended": _row(
            user_id, status=VMRequestStatus.pending, end_at=NOW - timedelta(hours=1)
        ),
    }

    try:
        db.add_all(rows.values())
        db.flush()

        # 以「排除某一張後少不少一張」比較，不受資料庫裡其他申請影響
        def reserved_count(exclude: uuid.UUID | None = None) -> int:
            return quota_service._reserved_by_requests(
                db, user_id, exclude_request_id=exclude
            )[3]

        total = reserved_count()
        # 時段內、沒有結束時間、clone 正在跑的都要算；時段已過的兩張不算
        for counted in ("in_window", "open_ended", "ended_but_cloning"):
            assert reserved_count(rows[counted].id) == total - 1
        for released in ("ended", "pending_ended"):
            assert reserved_count(rows[released].id) == total
    finally:
        db.rollback()


class _FakeSession:
    def __init__(self) -> None:
        self.committed = False
        self.rolled_back = False

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


def test_expiry_marks_unprovisioned_requests_but_not_inflight_clones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    failed = SimpleNamespace(
        id=uuid.uuid4(),
        end_at=now - timedelta(hours=1),
        provisioning_status=VMProvisioningStatus.failed,
        provisioning_started_at=None,
    )
    stale_running = SimpleNamespace(
        id=uuid.uuid4(),
        end_at=now - timedelta(hours=1),
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=now - timedelta(days=1),
    )
    cloning = SimpleNamespace(
        id=uuid.uuid4(),
        end_at=now - timedelta(minutes=1),
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=now - timedelta(minutes=2),
    )
    fake_session = _FakeSession()
    monkeypatch.setattr(
        vm_request_expiry_service, "Session", lambda _engine: fake_session
    )
    marked: list[Any] = []
    monkeypatch.setattr(
        vm_request_expiry_service,
        "vm_request_repo",
        SimpleNamespace(
            list_expired_unprovisioned_approved_vm_requests=lambda **kw: [
                failed,
                stale_running,
                cloning,
            ],
            mark_vm_request_expired=lambda **kw: marked.append(kw["db_request"]),
        ),
    )
    audited: list[dict[str, Any]] = []
    monkeypatch.setattr(
        vm_request_expiry_service,
        "audit_service",
        SimpleNamespace(log_action=lambda **kw: audited.append(kw)),
    )
    # stale running 的單要先確認 PVE 上沒有殘留機器；這裡假設沒有
    monkeypatch.setattr(
        vm_request_expiry_service,
        "scheduling_support",
        SimpleNamespace(find_existing_resource_for_request=lambda **kw: None),
    )

    assert vm_request_expiry_service.process_expired_unprovisioned_requests() == 2

    assert marked == [failed, stale_running]
    assert [entry["action"] for entry in audited] == [
        AuditAction.vm_request_expired,
        AuditAction.vm_request_expired,
    ]
    assert fake_session.committed


def _stale_running_row(now: datetime) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        end_at=now - timedelta(hours=1),
        hostname="leftover-host",
        resource_type="qemu",
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=now - timedelta(days=1),
    )


def _run_expiry(monkeypatch: pytest.MonkeyPatch, rows: list[Any]) -> list[Any]:
    """以假 session 跑過期流程，回傳被標成 expired 的列。"""
    fake_session = _FakeSession()
    monkeypatch.setattr(
        vm_request_expiry_service, "Session", lambda _engine: fake_session
    )
    marked: list[Any] = []
    monkeypatch.setattr(
        vm_request_expiry_service,
        "vm_request_repo",
        SimpleNamespace(
            list_expired_unprovisioned_approved_vm_requests=lambda **kw: rows,
            mark_vm_request_expired=lambda **kw: marked.append(kw["db_request"]),
        ),
    )
    monkeypatch.setattr(
        vm_request_expiry_service,
        "audit_service",
        SimpleNamespace(log_action=lambda **kw: None),
    )
    vm_request_expiry_service.process_expired_unprovisioned_requests()
    return marked


def test_stale_running_leftover_machine_is_removed_and_ip_released(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    stale = _stale_running_row(now)
    cleaned: list[Any] = []
    released: list[int] = []
    monkeypatch.setattr(
        vm_request_expiry_service,
        "scheduling_support",
        SimpleNamespace(
            find_existing_resource_for_request=lambda **kw: {
                "vmid": 4242,
                "node": "pve1",
                "type": "qemu",
            }
        ),
    )
    monkeypatch.setattr(
        vm_request_expiry_service,
        "provisioning_service",
        SimpleNamespace(
            cleanup_failed_resource=lambda node, vmid, rtype, **kw: (
                cleaned.append((node, vmid, rtype, kw.get("name"))) or True
            )
        ),
    )
    monkeypatch.setattr(
        vm_request_expiry_service,
        "ip_management_service",
        SimpleNamespace(
            release_ip=lambda session, vmid, **kw: released.append(vmid)
        ),
    )

    assert _run_expiry(monkeypatch, [stale]) == [stale]
    assert cleaned == [("pve1", 4242, "qemu", "leftover-host")]
    assert released == [4242]


def test_stale_running_is_deferred_when_pve_cannot_be_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    stale = _stale_running_row(now)
    failed = SimpleNamespace(
        id=uuid.uuid4(),
        end_at=now - timedelta(hours=1),
        provisioning_status=VMProvisioningStatus.failed,
        provisioning_started_at=None,
    )

    def _unavailable(**_kw: Any) -> None:
        raise ProxmoxError("connection down")

    monkeypatch.setattr(
        vm_request_expiry_service,
        "scheduling_support",
        SimpleNamespace(find_existing_resource_for_request=_unavailable),
    )

    def _must_not_clean(**_kw: Any) -> None:
        raise AssertionError("cleanup must not run when PVE is unreachable")

    monkeypatch.setattr(
        vm_request_expiry_service,
        "provisioning_service",
        SimpleNamespace(cleanup_failed_resource=_must_not_clean),
    )

    # 沒有殘留檢查結果就不能標成 expired；failed 的單照常過期
    assert _run_expiry(monkeypatch, [stale, failed]) == [failed]


def test_stale_running_is_deferred_when_leftover_cannot_be_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    stale = _stale_running_row(now)
    released: list[int] = []
    monkeypatch.setattr(
        vm_request_expiry_service,
        "scheduling_support",
        SimpleNamespace(
            find_existing_resource_for_request=lambda **kw: {
                "vmid": 4242,
                "node": "pve1",
                "type": "qemu",
            }
        ),
    )
    monkeypatch.setattr(
        vm_request_expiry_service,
        "provisioning_service",
        SimpleNamespace(cleanup_failed_resource=lambda *args, **kw: False),
    )
    monkeypatch.setattr(
        vm_request_expiry_service,
        "ip_management_service",
        SimpleNamespace(
            release_ip=lambda session, vmid, **kw: released.append(vmid)
        ),
    )

    assert _run_expiry(monkeypatch, [stale]) == []
    # 機器還在時不能放 IP，否則 IP 會被配給別台
    assert released == []


def test_stale_running_is_deferred_when_ip_release_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)
    stale = _stale_running_row(now)
    monkeypatch.setattr(
        vm_request_expiry_service,
        "scheduling_support",
        SimpleNamespace(
            find_existing_resource_for_request=lambda **kw: {
                "vmid": 4242,
                "node": "pve1",
                "type": "qemu",
            }
        ),
    )
    monkeypatch.setattr(
        vm_request_expiry_service,
        "provisioning_service",
        SimpleNamespace(cleanup_failed_resource=lambda *args, **kw: True),
    )

    def _release_boom(*_args: Any, **_kw: Any) -> None:
        raise RuntimeError("ip store unavailable")

    monkeypatch.setattr(
        vm_request_expiry_service,
        "ip_management_service",
        SimpleNamespace(release_ip=_release_boom),
    )

    assert _run_expiry(monkeypatch, [stale]) == []


def test_expiry_of_unprovisioned_requests_rolls_back_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = SimpleNamespace(
        id=uuid.uuid4(),
        end_at=datetime.now(UTC) - timedelta(hours=1),
        provisioning_status=VMProvisioningStatus.failed,
        provisioning_started_at=None,
    )
    fake_session = _FakeSession()
    monkeypatch.setattr(
        vm_request_expiry_service, "Session", lambda _engine: fake_session
    )

    def boom(**_kw: Any) -> None:
        raise RuntimeError("db is on fire")

    monkeypatch.setattr(
        vm_request_expiry_service,
        "vm_request_repo",
        SimpleNamespace(
            list_expired_unprovisioned_approved_vm_requests=lambda **kw: [row],
            mark_vm_request_expired=boom,
        ),
    )
    monkeypatch.setattr(
        vm_request_expiry_service,
        "audit_service",
        SimpleNamespace(log_action=lambda **kw: None),
    )

    assert vm_request_expiry_service.process_expired_unprovisioned_requests() == 0
    assert fake_session.rolled_back
    assert not fake_session.committed


def test_coordinator_runs_unprovisioned_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        vm_request_expiry_service,
        "process_expired_unprovisioned_requests",
        lambda: 4,
    )

    assert coordinator.process_expired_unprovisioned_requests_task() == 4
