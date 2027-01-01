"""快速練習的機器不計入個人配額：算用量、建機前檢查都要略過，又不能連帶放掉別的機器。

用真的資料列跑（SQLite），不替換 ``_owned_vmids``：這裡要驗的就是那支查詢。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import ConflictError
from app.models import (
    QuickPracticeSession,
    QuickPracticeSessionMachine,
    Resource,
    User,
    UserRole,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.services.resource import quota_service, reset_service
from app.services.resource.quota_policy import QuotaUsage
from app.services.scheduling import coordinator

_MIB = 1024**2
_GIB = 1024**3


class _Lab:
    """一個學生、他的機器，以及 PVE 上這些機器的規格。"""

    def __init__(self, session: Session) -> None:
        self.session = session
        self.user = self.add_user()
        self.cluster: list[dict[str, Any]] = []

    def add_user(self) -> User:
        user = User(
            email=f"{uuid.uuid4().hex}@example.com",
            hashed_password="x",
            role=UserRole.student,
        )
        self.session.add(user)
        self.session.commit()
        return user

    def on_pve(self, vmid: int, *, cores: int, memory_mb: int, disk_gb: int) -> None:
        self.cluster.append(
            {
                "vmid": vmid,
                "maxcpu": cores,
                "maxmem": memory_mb * _MIB,
                "maxdisk": disk_gb * _GIB,
            }
        )

    def add_request(
        self,
        *,
        kind: str = "research",
        vmid: int | None = None,
        cores: int = 2,
        disk_gb: int = 20,
        user: User | None = None,
    ) -> VMRequest:
        now = datetime.now(UTC)
        request = VMRequest(
            user_id=(user or self.user).id,
            reason="test",
            resource_type="vm",
            request_kind=kind,
            hostname=f"h-{uuid.uuid4().hex[:8]}",
            cores=cores,
            memory=1024,
            disk_size=disk_gb,
            status=VMRequestStatus.approved,
            vmid=vmid,
            provisioning_status=(
                VMProvisioningStatus.completed if vmid else VMProvisioningStatus.pending
            ),
            start_at=now,
            end_at=now + timedelta(hours=3),
            created_at=now,
        )
        self.session.add(request)
        self.session.commit()
        return request

    def add_machine(
        self,
        vmid: int,
        *,
        request: VMRequest | None = None,
        cores: int = 2,
        disk_gb: int = 20,
        trashed: bool = False,
        user: User | None = None,
    ) -> None:
        self.session.add(
            Resource(
                vmid=vmid,
                user_id=(user or self.user).id,
                request_id=request.id if request else None,
                environment_type="Custom",
                created_at=datetime.now(UTC),
                trashed_at=datetime.now(UTC) if trashed else None,
            )
        )
        self.session.commit()
        self.on_pve(vmid, cores=cores, memory_mb=1024, disk_gb=disk_gb)

    def add_practice(
        self, requests: list[VMRequest], *, status: str = "creating"
    ) -> QuickPracticeSession:
        practice = QuickPracticeSession(
            user_id=self.user.id,
            environment_version_id=uuid.uuid4(),
            expires_at=datetime.now(UTC) + timedelta(hours=3),
            status=status,
        )
        self.session.add(practice)
        self.session.flush()
        for index, request in enumerate(requests):
            self.session.add(
                QuickPracticeSessionMachine(
                    session_id=practice.id,
                    vm_request_id=request.id,
                    node_key=f"node-{index}",
                )
            )
        self.session.commit()
        return practice

    def owned(self, user: User | None = None) -> list[int]:
        return sorted(quota_service._owned_vmids(self.session, (user or self.user).id))

    def usage(self) -> QuotaUsage:
        return quota_service.get_usage(self.session, self.user.id)


@pytest.fixture
def lab(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Lab]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        lab = _Lab(session)
        monkeypatch.setattr(
            quota_service.proxmox_service,
            "list_all_resources",
            lambda **_kw: lab.cluster,
        )
        yield lab


# ---------------------------------------------------------------------------
# 用量
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status", ["creating", "ready", "partial_failed", "stopping", "reclaiming"]
)
def test_usage_skips_machines_of_a_practice_that_is_not_reclaimed(
    lab: _Lab, status: str
) -> None:
    lab.add_machine(101)  # 沒有申請單的個人機器（範本克隆）
    lab.add_machine(102, request=lab.add_request(vmid=102))  # 申請來的個人機器
    practice_requests = [
        lab.add_request(kind="quick_template", vmid=vmid) for vmid in (201, 202)
    ]
    for request in practice_requests:
        lab.add_machine(int(request.vmid or 0), request=request)
    lab.add_practice(practice_requests, status=status)

    assert lab.owned() == [101, 102]
    assert lab.usage() == QuotaUsage(
        cpu_cores=4, memory_mb=2048, disk_gb=40, instances=2
    )


def test_usage_still_counts_personal_machines_in_the_recycle_bin(lab: _Lab) -> None:
    """回收桶裡的個人機器仍佔配額；回收桶裡的練習機器一樣不計入。"""
    lab.add_machine(101, trashed=True)
    request = lab.add_request(kind="quick_template", vmid=201)
    lab.add_machine(201, request=request, trashed=True)
    lab.add_practice([request])

    assert lab.owned() == [101]


def test_machine_left_behind_by_a_reclaimed_practice_counts(lab: _Lab) -> None:
    """練習回收完就沒有人會再來收：留下的機器和個人機器一樣算，不能變成永久免費。"""
    request = lab.add_request(kind="quick_template", vmid=201)
    lab.add_machine(201, request=request)
    lab.add_practice([request], status="reclaimed")

    assert lab.owned() == [201]


def test_other_users_machines_are_not_affected_by_the_practice(lab: _Lab) -> None:
    """排除條件要逐台比對：別人的個人機器不會因為有人在練習就不算。"""
    request = lab.add_request(kind="quick_template", vmid=201)
    lab.add_machine(201, request=request)
    lab.add_practice([request])
    other = lab.add_user()
    lab.add_machine(301, request=lab.add_request(vmid=301, user=other), user=other)

    assert lab.owned(other) == [301]
    assert lab.owned() == []


def test_practice_does_not_use_up_the_quota_for_personal_requests(lab: _Lab) -> None:
    """預設上限 8 核：練習開著時，個人機器仍可用滿 8 核，但不能多一核。"""
    lab.add_machine(101, cores=6)
    requests = [
        lab.add_request(kind="quick_template", vmid=vmid) for vmid in (201, 202, 203)
    ]
    for request in requests:
        lab.add_machine(int(request.vmid or 0), request=request)
    lab.add_practice(requests, status="ready")

    quota_service.check_quota(
        lab.session, lab.user.id, delta_cores=2, delta_instances=1
    )
    with pytest.raises(ConflictError):
        quota_service.check_quota(
            lab.session, lab.user.id, delta_cores=3, delta_instances=1
        )


# ---------------------------------------------------------------------------
# 建機（coordinator._provision_new_resource）
# ---------------------------------------------------------------------------


@pytest.fixture
def provision(lab: _Lab, monkeypatch: pytest.MonkeyPatch) -> Any:
    """跑真的建機流程：配額檢查與寫回 Resource 都是真的，只替換 PVE 與 IP。"""
    vmids = count(500)
    engine = lab.session.get_bind()
    monkeypatch.setattr(coordinator, "engine", engine)
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "vmid_allocation_lock",
        lambda db_engine: nullcontext(),
    )

    def _plan(*, session: Session, db_request: VMRequest) -> dict[str, Any]:
        return {
            "vmid": next(vmids),
            "resource_type": "qemu",
            "placement_strategy": "test",
            "cores": db_request.cores,
            "memory": db_request.memory,
            "disk_gb": db_request.disk_size,
        }

    def _execute(plan: dict[str, Any]) -> tuple[int, str]:
        lab.on_pve(
            plan["vmid"],
            cores=plan["cores"],
            memory_mb=plan["memory"],
            disk_gb=plan["disk_gb"],
        )
        return plan["vmid"], "pve1"

    monkeypatch.setattr(coordinator.provisioning_service, "plan_provision", _plan)
    monkeypatch.setattr(coordinator.provisioning_service, "execute_provision", _execute)
    monkeypatch.setattr(coordinator, "get_connection_id_for_node", lambda _node: None)
    monkeypatch.setattr(
        coordinator.operation_lease_service, "lease", lambda *a, **k: nullcontext()
    )
    monkeypatch.setattr(
        coordinator.operation_lease_service,
        "ensure_current_owner",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        coordinator.ip_management_service, "link_ip_to_resource", lambda *a, **k: None
    )
    monkeypatch.setattr(coordinator.audit_service, "log_action", lambda **kw: None)
    monkeypatch.setattr(reset_service, "ensure_init_snapshot", lambda _vmid: None)

    def _run(request: VMRequest) -> SimpleNamespace:
        request_id = request.id
        error: Exception | None = None
        try:
            coordinator._provision_new_resource(session=lab.session, request=request)
        except ConflictError as exc:
            error = exc
        lab.session.expire_all()
        stored = lab.session.get(VMRequest, request_id)
        assert stored is not None
        return SimpleNamespace(status=stored.provisioning_status, error=error)

    return _run


def test_whole_practice_is_built_next_to_personal_machines(
    lab: _Lab, provision: Any
) -> None:
    """已有 6 核個人機器，再開 3 台各 2 核的練習：依序建，每一台都要建得起來。"""
    lab.add_machine(101, cores=3)
    lab.add_machine(102, cores=3)
    requests = [lab.add_request(kind="quick_template") for _ in range(3)]
    lab.add_practice(requests)

    results = [provision(request) for request in requests]

    assert [r.status for r in results] == [VMProvisioningStatus.completed] * 3
    assert lab.owned() == [101, 102]


def test_practice_is_built_when_the_personal_quota_is_already_full(
    lab: _Lab, provision: Any
) -> None:
    lab.add_machine(101, cores=8, disk_gb=100)
    request = lab.add_request(kind="quick_template")
    lab.add_practice([request])

    assert provision(request).status == VMProvisioningStatus.completed


def test_personal_request_over_quota_is_still_blocked_at_provision(
    lab: _Lab, provision: Any
) -> None:
    """豁免只給快速練習：一般申請在建機前超額照樣擋下。"""
    lab.add_machine(101, cores=7)

    result = provision(lab.add_request(cores=2))

    assert isinstance(result.error, ConflictError)
    assert result.status == VMProvisioningStatus.failed


def test_personal_request_can_be_built_while_a_practice_is_running(
    lab: _Lab, provision: Any
) -> None:
    """練習機器建好後不佔個人配額：6 核練習開著，8 核的個人申請仍建得起來。"""
    practice_requests = [lab.add_request(kind="quick_template") for _ in range(3)]
    lab.add_practice(practice_requests)
    for request in practice_requests:
        provision(request)

    result = provision(lab.add_request(cores=8))

    assert result.error is None
    assert result.status == VMProvisioningStatus.completed
