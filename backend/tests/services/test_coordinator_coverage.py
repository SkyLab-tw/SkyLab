"""app.services.scheduling.coordinator 的分支覆蓋測試（全部以假 session／monkeypatch 進行）。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.exceptions import NotFoundError
from app.models import VMProvisioningStatus, VMRequest, VMRequestStatus
from app.services.scheduling import coordinator
from app.services.scheduling import support as scheduling_support

NOW = datetime(2026, 10, 14, 8, 0, tzinfo=UTC)


class _FakeSession:
    def __init__(self, rows: list | None = None) -> None:
        self.rows = rows or []
        self.added: list = []
        self.commits = 0
        self.rollbacks = 0
        self.expired = 0

    def add(self, obj) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def refresh(self, _obj) -> None:
        # 預設不改值：到期關機重讀現值的測試自己覆寫這個方法
        return None

    def expire_all(self) -> None:
        self.expired += 1

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def exec(self, _statement):
        rows = self.rows
        return SimpleNamespace(all=lambda: rows)

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


def _request(**overrides) -> VMRequest:
    defaults: dict = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "hostname": "host-1",
        "resource_type": "vm",
        "status": VMRequestStatus.approved,
        "vmid": None,
        "cores": 2,
        "memory": 2048,
        "environment_type": "Custom",
    }
    defaults.update(overrides)
    return VMRequest(**defaults)


@pytest.fixture
def noop_audit(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        coordinator.audit_service, "log_action", lambda **kw: calls.append(kw)
    )
    return calls


# ---------------------------------------------------------------------------
# _sync_lxc_platform_key
# ---------------------------------------------------------------------------


def test_sync_lxc_platform_key_lxc_sets_key_and_password(monkeypatch) -> None:
    from app.services.resource import resource_service

    calls: list[str] = []
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_platform_key",
        lambda **kw: calls.append(f"key:{kw['node']}:{kw['vmid']}"),
    )
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_login_password",
        lambda **kw: calls.append(f"pw:{kw['node']}:{kw['vmid']}"),
    )
    monkeypatch.setattr(
        coordinator.guest_ssh_login,
        "schedule_after_start",
        lambda *a: calls.append("ssh"),
    )

    coordinator._sync_lxc_platform_key(
        session=_FakeSession(), node="pve1", vmid=101, resource_type="lxc"
    )

    assert calls == ["key:pve1:101", "pw:pve1:101"]


# ---------------------------------------------------------------------------
# _adopt_existing_resource
# ---------------------------------------------------------------------------


@pytest.fixture
def blocked_subnets(monkeypatch) -> list[tuple]:
    from app.services.network import firewall_service

    applied: list[tuple] = []
    monkeypatch.setattr(
        firewall_service, "ensure_blocked_subnets", lambda *a: applied.append(a)
    )
    return applied


def test_adopt_returns_none_when_no_existing_resource(monkeypatch) -> None:
    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: None,
    )
    assert (
        coordinator._adopt_existing_resource(session=_FakeSession(), request=_request())
        is None
    )


def test_adopt_untracked_lxc_creates_resource_and_starts(
    monkeypatch, noop_audit, blocked_subnets
) -> None:
    req = _request(
        resource_type="lxc",
        password="enc-copy",
        password_hash="hash-copy",
        desired_node=None,
        assigned_node=None,
        placement_strategy_used=None,
    )
    session = _FakeSession()
    created: dict = {}
    updates: list[dict] = []
    controls: list[tuple] = []
    synced: list[dict] = []

    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: {"vmid": "321", "node": "pve2"},
    )
    monkeypatch.setattr(coordinator, "_machine_fully_configured", lambda **kw: True)
    monkeypatch.setattr(
        coordinator.resource_repo, "get_resource_by_vmid", lambda **kw: None
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "request_password_plan",
        lambda r: {"plan": "lxc"},
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "pending_login_password_encrypted",
        lambda plan: "pending-enc",
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "pending_login_password_hash",
        lambda plan: "pending-hash",
    )
    monkeypatch.setattr(coordinator, "get_connection_id_for_node", lambda node: 7)
    monkeypatch.setattr(
        coordinator.resource_repo, "create_resource", lambda **kw: created.update(kw)
    )
    linked: list[int] = []
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "link_ip_to_resource",
        lambda session, vmid, **kw: linked.append(vmid),
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "update_vm_request_provisioning",
        lambda **kw: updates.append(kw),
    )
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "control",
        lambda *a, **k: controls.append(a),
    )
    monkeypatch.setattr(
        coordinator, "_sync_lxc_platform_key", lambda **kw: synced.append(kw)
    )

    result = coordinator._adopt_existing_resource(session=session, request=req)

    assert result == (
        321,
        "pve2",
        coordinator.vm_request_placement_service.DEFAULT_PLACEMENT_STRATEGY,
        True,
    )
    assert linked == [321]
    assert created["connection_id"] == 7
    assert created["login_password_pending_encrypted"] == "pending-enc"
    assert created["login_password_pending_hash"] == "pending-hash"
    assert req.password is None
    assert req.password_hash is None
    assert req in session.added
    assert updates[0]["assigned_node"] == "pve2"
    assert controls == [("pve2", 321, "lxc", "start")]
    assert synced[0]["resource_type"] == "lxc"
    assert noop_audit[0]["action"] == "resource_start"
    assert blocked_subnets == [("pve2", 321, "lxc")]


def test_adopt_is_deferred_when_blocked_subnets_cannot_be_applied(monkeypatch) -> None:
    # 建機行程可能在寫封鎖網段之前就中斷：補不上就不登記、不開機，下一輪再試
    from app.exceptions import ProxmoxError
    from app.services.network import firewall_service

    def _fail(*_args) -> None:
        raise ProxmoxError("extra-block rules not fully applied")

    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: {"vmid": "321", "node": "pve2"},
    )
    monkeypatch.setattr(coordinator, "_machine_fully_configured", lambda **kw: True)
    monkeypatch.setattr(firewall_service, "ensure_blocked_subnets", _fail)
    monkeypatch.setattr(
        coordinator.resource_repo,
        "create_resource",
        lambda **kw: pytest.fail("不該登記"),
    )
    monkeypatch.setattr(
        coordinator.proxmox_service, "control", lambda *a, **k: pytest.fail("不該開機")
    )

    with pytest.raises(coordinator._AdoptTransient):
        coordinator._adopt_existing_resource(session=_FakeSession(), request=_request())


# ---------------------------------------------------------------------------
# _machine_fully_configured / 半成品認領
# ---------------------------------------------------------------------------


def _complete_config(**overrides) -> dict:
    config = {
        "cores": 2,
        "memory": 2048,
        "sshkeys": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5",
        "ipconfig0": "ip=10.0.0.9/24,gw=10.0.0.1",
    }
    config.update(overrides)
    return config


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (_complete_config(), True),
        (_complete_config(cores=4), False),
        (_complete_config(memory=4096), False),
        (_complete_config(ipconfig0="ip=10.0.0.10/24,gw=10.0.0.1"), False),
        (_complete_config(sshkeys=""), False),
        (_complete_config(cores="two"), False),
        ({}, False),
    ],
)
def test_config_matches_request_vm(config, expected) -> None:
    req = _request(cores=2, memory=2048)
    assert (
        coordinator._config_matches_request(config, req, "10.0.0.9", "qemu") is expected
    )


def test_config_matches_request_vm_requires_hostpci_for_gpu() -> None:
    req = _request(cores=2, memory=2048, gpu_mapping_id="gpu-1")
    assert (
        coordinator._config_matches_request(_complete_config(), req, "10.0.0.9", "qemu")
        is False
    )
    assert (
        coordinator._config_matches_request(
            _complete_config(hostpci0="0000:65:00.0"), req, "10.0.0.9", "qemu"
        )
        is True
    )


def test_config_matches_request_lxc() -> None:
    req = _request(resource_type="lxc", cores=2, memory=2048)
    # PVE 設定查詢的真實回傳格式：不含 ssh-public-keys（建立容器時的一次性
    # 參數），只比對 cores、memory 與 net0 的配發 IP。
    config = {
        "cores": 2,
        "memory": 2048,
        "swap": 512,
        "hostname": "a",
        "unprivileged": 1,
        "rootfs": "local-lvm:8",
        "net0": "name=eth0,bridge=vmbr0,firewall=1,gw=10.0.0.1,ip=10.0.0.9/24",
    }
    assert coordinator._config_matches_request(config, req, "10.0.0.9", "lxc") is True
    # 有沒有 ssh-public-keys 都不影響判定：設定查詢本來就回傳不到它。
    assert (
        coordinator._config_matches_request(
            {**config, "ssh-public-keys": ""}, req, "10.0.0.9", "lxc"
        )
        is True
    )
    assert (
        coordinator._config_matches_request(
            {**config, "cores": 4}, req, "10.0.0.9", "lxc"
        )
        is False
    )
    assert (
        coordinator._config_matches_request(
            {**config, "memory": 4096}, req, "10.0.0.9", "lxc"
        )
        is False
    )
    assert (
        coordinator._config_matches_request(
            {
                **config,
                "net0": "name=eth0,bridge=vmbr0,firewall=1,gw=10.0.0.1,ip=10.0.0.10/24",
            },
            req,
            "10.0.0.9",
            "lxc",
        )
        is False
    )


def test_machine_fully_configured_requires_allocation(monkeypatch) -> None:
    monkeypatch.setattr(
        coordinator.resource_repo,
        "get_allocated_ip_address",
        lambda **kw: None,
    )
    assert (
        coordinator._machine_fully_configured(
            session=_FakeSession(),
            request=_request(),
            node="pve1",
            vmid=321,
            resource_type="qemu",
        )
        is False
    )


def test_machine_fully_configured_requires_firewall_rules(monkeypatch) -> None:
    from app.services.network import firewall_service

    monkeypatch.setattr(
        coordinator.resource_repo,
        "get_allocated_ip_address",
        lambda **kw: "10.0.0.9",
    )
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "get_config",
        lambda node, vmid, rtype: _complete_config(),
    )
    monkeypatch.setattr(
        firewall_service,
        "list_vm_firewall_rules_strict",
        lambda *a, **k: [],
    )
    assert (
        coordinator._machine_fully_configured(
            session=_FakeSession(),
            request=_request(),
            node="pve1",
            vmid=321,
            resource_type="qemu",
        )
        is False
    )
    monkeypatch.setattr(
        firewall_service,
        "list_vm_firewall_rules_strict",
        lambda *a, **k: [{"type": "out", "action": "ACCEPT"}],
    )
    assert (
        coordinator._machine_fully_configured(
            session=_FakeSession(),
            request=_request(),
            node="pve1",
            vmid=321,
            resource_type="qemu",
        )
        is True
    )


def test_adopt_fully_configured_lxc_without_ssh_public_keys(
    monkeypatch, noop_audit, blocked_subnets
) -> None:
    # 端到端走真實的 _machine_fully_configured：LXC 設定查詢不回傳
    # ssh-public-keys，但規格、配發 IP 與防火牆規則都已就緒時要認領，
    # 而不是刪掉重建；認領補建 Resource 後也要把 IP 連回去。
    from app.services.network import firewall_service

    req = _request(
        resource_type="lxc",
        password="enc-copy",
        password_hash="hash-copy",
        desired_node=None,
        assigned_node=None,
        placement_strategy_used=None,
    )
    session = _FakeSession()
    created: dict = {}
    linked: list[int] = []
    cleaned: list[tuple] = []
    controls: list[tuple] = []

    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: {"vmid": "321", "node": "pve2"},
    )
    monkeypatch.setattr(
        coordinator.resource_repo,
        "get_allocated_ip_address",
        lambda **kw: "10.0.0.9",
    )
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "get_config",
        lambda node, vmid, rtype: {
            "cores": 2,
            "memory": 2048,
            "swap": 512,
            "hostname": "a",
            "unprivileged": 1,
            "rootfs": "local-lvm:8",
            "net0": "name=eth0,bridge=vmbr0,firewall=1,gw=10.0.0.1,ip=10.0.0.9/24",
        },
    )
    monkeypatch.setattr(
        firewall_service,
        "list_vm_firewall_rules_strict",
        lambda *a, **k: [{"type": "out", "action": "ACCEPT"}],
    )
    monkeypatch.setattr(
        coordinator.resource_repo, "get_resource_by_vmid", lambda **kw: None
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "request_password_plan",
        lambda r: {"plan": "lxc"},
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "pending_login_password_encrypted",
        lambda plan: "pending-enc",
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "pending_login_password_hash",
        lambda plan: "pending-hash",
    )
    monkeypatch.setattr(coordinator, "get_connection_id_for_node", lambda node: 7)
    monkeypatch.setattr(
        coordinator.resource_repo, "create_resource", lambda **kw: created.update(kw)
    )
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "link_ip_to_resource",
        lambda session, vmid, **kw: linked.append(vmid),
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "update_vm_request_provisioning",
        lambda **kw: None,
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "cleanup_failed_resource",
        lambda *a, **k: cleaned.append(a) or True,
    )
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "control",
        lambda *a, **k: controls.append(a),
    )
    monkeypatch.setattr(coordinator, "_sync_lxc_platform_key", lambda **kw: None)

    result = coordinator._adopt_existing_resource(session=session, request=req)

    assert result == (
        321,
        "pve2",
        coordinator.vm_request_placement_service.DEFAULT_PLACEMENT_STRATEGY,
        True,
    )
    assert created["vmid"] == 321
    assert cleaned == []
    assert linked == [321]
    assert controls == [("pve2", 321, "lxc", "start")]


def test_adopt_half_configured_machine_is_removed(monkeypatch) -> None:
    req = _request(hostname="host-1")
    session = _FakeSession()
    cleaned: list[tuple] = []
    released: list[tuple] = []
    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: {"vmid": "321", "node": "pve2"},
    )
    monkeypatch.setattr(coordinator, "_machine_fully_configured", lambda **kw: False)
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "cleanup_failed_resource",
        lambda node, vmid, rtype, *, name: (
            cleaned.append((node, vmid, rtype, name)) or True
        ),
    )
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "release_ip",
        lambda s, vmid, **kw: released.append((vmid, kw)),
    )

    assert coordinator._adopt_existing_resource(session=session, request=req) is None
    assert cleaned == [("pve2", 321, "qemu", "host-1")]
    assert released == [(321, {"restore_reservation": True})]
    assert session.commits == 1


def test_adopt_half_configured_cleanup_failure_defers(monkeypatch) -> None:
    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: {"vmid": "321", "node": "pve2"},
    )
    monkeypatch.setattr(coordinator, "_machine_fully_configured", lambda **kw: False)
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "cleanup_failed_resource",
        lambda *a, **k: False,
    )
    with pytest.raises(coordinator._AdoptTransient):
        coordinator._adopt_existing_resource(session=_FakeSession(), request=_request())


def test_adopt_config_unreadable_defers(monkeypatch) -> None:
    from app.exceptions import ProxmoxError

    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: {"vmid": "321", "node": "pve2"},
    )

    def _unreadable(**kw):
        raise ProxmoxError("node down")

    monkeypatch.setattr(coordinator, "_machine_fully_configured", _unreadable)
    with pytest.raises(coordinator._AdoptTransient):
        coordinator._adopt_existing_resource(session=_FakeSession(), request=_request())


def test_adopt_get_config_resource_exception_defers(monkeypatch) -> None:
    # 走真實的 _machine_fully_configured：get_config 拋 proxmoxer 的
    # ResourceException（PVE API 失敗）時，要視為暫時性錯誤得到
    # _AdoptTransient，而且不要刪機器（cleanup_failed_resource 不呼叫）。
    from proxmoxer.core import ResourceException

    cleaned: list[tuple] = []
    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_existing_resource_for_request",
        lambda **kw: {"vmid": "321", "node": "pve2"},
    )
    monkeypatch.setattr(
        coordinator.resource_repo,
        "get_allocated_ip_address",
        lambda **kw: "10.0.0.9",
    )

    def _get_config(*_args, **_kwargs):
        raise ResourceException(500, "Internal Server Error", "node unreachable")

    monkeypatch.setattr(coordinator.proxmox_service, "get_config", _get_config)
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "cleanup_failed_resource",
        lambda *a, **k: cleaned.append(a) or True,
    )

    with pytest.raises(coordinator._AdoptTransient):
        coordinator._adopt_existing_resource(session=_FakeSession(), request=_request())
    assert cleaned == []


# ---------------------------------------------------------------------------
# _provision_new_resource
# ---------------------------------------------------------------------------


def _patch_plan_phase(monkeypatch, plan: dict | Exception) -> None:
    from app.services.resource import quota_service

    monkeypatch.setattr(quota_service, "check_quota_for_provision", lambda s, r: None)
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "vmid_allocation_lock",
        lambda db_engine: nullcontext(),
    )

    def _plan(**_kw):
        if isinstance(plan, Exception):
            raise plan
        return plan

    monkeypatch.setattr(coordinator.provisioning_service, "plan_provision", _plan)


def test_provision_plan_failure_marks_request_failed(monkeypatch) -> None:
    req = _request()
    session = _FakeSession()
    _patch_plan_phase(monkeypatch, RuntimeError("no storage"))
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: req
    )

    with pytest.raises(RuntimeError, match="no storage"):
        coordinator._provision_new_resource(session=session, request=req)

    assert session.rollbacks == 1
    assert req.provisioning_status == VMProvisioningStatus.failed
    assert req.provisioning_error == "Failed to plan provisioning: no storage"
    # plan 階段根本沒碰到 PVE：清掉 started_at，下次重試不走認領
    assert req.provisioning_started_at is None


def test_provision_execute_failure_keeps_provisioning_started_at(monkeypatch) -> None:
    """clone 階段失敗時 PVE 上可能留著機器：started_at 要留著讓下一輪認領。"""
    req = _request()
    _patch_plan_phase(monkeypatch, {"vmid": 502})
    monkeypatch.setattr(coordinator, "Session", lambda engine: _FakeSession())
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: req
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "execute_provision",
        lambda plan: (_ for _ in ()).throw(RuntimeError("clone failed")),
    )

    with pytest.raises(RuntimeError, match="clone failed"):
        coordinator._provision_new_resource(session=_FakeSession(), request=req)

    assert req.provisioning_status == VMProvisioningStatus.failed
    assert req.provisioning_started_at is not None


def test_provision_execute_failure_releases_ip_and_marks_failed(monkeypatch) -> None:
    req = _request()
    plan = {"vmid": 500, "ip_reservation_key": "rk"}
    _patch_plan_phase(monkeypatch, plan)
    rollback_session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: rollback_session)
    released: list[tuple] = []
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "release_ip",
        lambda s, vmid, **kw: released.append((vmid, kw)),
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: req
    )

    def _execute(_plan):
        raise RuntimeError("clone failed")

    monkeypatch.setattr(coordinator.provisioning_service, "execute_provision", _execute)

    with pytest.raises(RuntimeError, match="clone failed"):
        coordinator._provision_new_resource(session=_FakeSession(), request=req)

    assert released == [(500, {"restore_reservation": True, "reservation_key": "rk"})]
    assert req.provisioning_status == VMProvisioningStatus.failed
    assert req.provisioning_error == "Failed to execute provisioning: clone failed"
    assert rollback_session.commits == 2


def test_provision_execute_failure_tolerates_release_error(monkeypatch) -> None:
    # 釋放 IP 失敗時要先 rollback、把 IP 交給租約對帳，再重讀申請單；
    # 申請單已有 vmid（別的 worker 寫回）時不覆寫成 failed。
    req = _request()
    _patch_plan_phase(monkeypatch, {"vmid": 501})
    rollback_session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: rollback_session)

    def _release(*_a, **_kw):
        raise RuntimeError("ip db down")

    monkeypatch.setattr(coordinator.ip_management_service, "release_ip", _release)
    left: list[tuple] = []
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "leave_ip_to_reconciliation",
        lambda vmid, **kw: left.append((vmid, kw)),
    )
    already = _request(vmid=777, provisioning_status=VMProvisioningStatus.completed)

    def _get(**_kw):
        # 重讀前 session 必須已 rollback，否則查詢會拿到失敗的交易狀態
        assert rollback_session.rollbacks >= 1
        return already

    monkeypatch.setattr(coordinator.vm_request_repo, "get_vm_request_by_id", _get)
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "execute_provision",
        lambda plan: (_ for _ in ()).throw(RuntimeError("clone failed")),
    )

    with pytest.raises(RuntimeError, match="clone failed"):
        coordinator._provision_new_resource(session=_FakeSession(), request=req)

    assert rollback_session.rollbacks >= 1
    assert left == [(501, {"node": ""})]
    assert already.provisioning_status == VMProvisioningStatus.completed


def test_provision_execute_failure_keeps_ip_when_machine_may_exist(
    monkeypatch,
) -> None:
    """建機失敗但 PVE 上可能還留著機器時，不能釋放它的 IP。"""
    req = _request()
    _patch_plan_phase(monkeypatch, {"vmid": 510, "machine_may_exist": True})
    monkeypatch.setattr(coordinator, "Session", lambda engine: _FakeSession())
    released: list[int] = []
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "release_ip",
        lambda s, vmid, **kw: released.append(vmid),
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: req
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "execute_provision",
        lambda plan: (_ for _ in ()).throw(RuntimeError("clone timed out")),
    )

    with pytest.raises(RuntimeError, match="clone timed out"):
        coordinator._provision_new_resource(session=_FakeSession(), request=req)

    assert released == []
    assert req.provisioning_status == VMProvisioningStatus.failed
    assert req.provisioning_error == "Failed to execute provisioning: clone timed out"


def test_provision_execute_failure_marks_failed_even_when_release_fails(
    monkeypatch,
) -> None:
    """釋放 IP 拋資料庫錯誤時，session 必須 rollback，申請單仍要標成 failed。"""
    req = _request()
    _patch_plan_phase(monkeypatch, {"vmid": 511})
    rollback_session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: rollback_session)

    def _release(*_a, **_kw):
        raise RuntimeError("ip db down")

    monkeypatch.setattr(coordinator.ip_management_service, "release_ip", _release)
    left: list[tuple] = []
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "leave_ip_to_reconciliation",
        lambda vmid, **kw: left.append((vmid, kw)),
    )

    def _get(**_kw):
        # 重讀前 session 必須已 rollback，否則查詢會拿到失敗的交易狀態
        assert rollback_session.rollbacks >= 1
        return req

    monkeypatch.setattr(coordinator.vm_request_repo, "get_vm_request_by_id", _get)
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "execute_provision",
        lambda plan: (_ for _ in ()).throw(RuntimeError("clone failed")),
    )

    with pytest.raises(RuntimeError, match="clone failed"):
        coordinator._provision_new_resource(session=_FakeSession(), request=req)

    assert rollback_session.rollbacks >= 1
    assert left == [(511, {"node": ""})]
    assert req.provisioning_status == VMProvisioningStatus.failed
    assert req.provisioning_error == "Failed to execute provisioning: clone failed"


def test_provision_request_vanished_after_clone_raises(monkeypatch) -> None:
    req = _request()
    _patch_plan_phase(
        monkeypatch, {"vmid": 502, "resource_type": "qemu", "hostname": "host-1"}
    )
    monkeypatch.setattr(
        coordinator.provisioning_service, "execute_provision", lambda p: (502, "pve1")
    )
    monkeypatch.setattr(coordinator, "Session", lambda engine: _FakeSession())
    # finish 階段鎖定重讀時申請單已不存在
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: None
    )
    # 沒有申請單可以掛的機器不能留在 PVE 上沒人管
    steps: list[tuple] = []
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "cleanup_failed_resource",
        lambda node, vmid, rtype, *, name: (
            steps.append(("remove", node, vmid, rtype, name)) or True
        ),
    )
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "release_ip",
        lambda _s, vmid, **_kw: steps.append(("release_ip", vmid)),
    )

    with pytest.raises(NotFoundError):
        coordinator._provision_new_resource(session=_FakeSession(), request=req)

    assert steps == [("remove", "pve1", 502, "qemu", "host-1"), ("release_ip", 502)]


@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_provision_orphan_removed_when_request_no_longer_approved(
    monkeypatch, cleanup_fails: bool
) -> None:
    req = _request()
    _patch_plan_phase(
        monkeypatch,
        {
            "vmid": 503,
            "resource_type": "qemu",
            "hostname": "host-1",
            "ip_reservation_key": None,
        },
    )
    monkeypatch.setattr(
        coordinator.provisioning_service, "execute_provision", lambda p: (503, "pve1")
    )
    finish_session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: finish_session)
    cancelled = _request(status=VMRequestStatus.cancelled)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: cancelled
    )
    cleaned: list[tuple] = []
    released: list[int] = []

    def _cleanup(node, vmid, rtype, *, name) -> bool:
        # 要帶名稱：PVE 連不上時才留得下回收紀錄
        cleaned.append((node, vmid, rtype, name))
        return not cleanup_fails

    def _release(_s, vmid, **_kw):
        released.append(vmid)

    monkeypatch.setattr(
        coordinator.provisioning_service, "cleanup_failed_resource", _cleanup
    )
    monkeypatch.setattr(coordinator.ip_management_service, "release_ip", _release)

    result = coordinator._provision_new_resource(session=_FakeSession(), request=req)

    assert result is None
    assert cleaned == [("pve1", 503, "qemu", "host-1")]
    if cleanup_fails:
        # 機器還在 PVE 上：IP 留給它
        assert released == []
        assert finish_session.commits == 1
    else:
        assert released == [503]
        assert finish_session.commits == 2


def test_provision_orphan_delete_failure_keeps_ip(monkeypatch) -> None:
    """PVE 刪除失敗時，真正的 cleanup_failed_resource 只回 False 不拋例外；
    協調器看到 False 就不能釋放 IP，機器留給租約對帳。"""
    req = _request()
    _patch_plan_phase(
        monkeypatch,
        {
            "vmid": 504,
            "resource_type": "qemu",
            "hostname": "host-1",
            "ip_reservation_key": None,
        },
    )
    monkeypatch.setattr(
        coordinator.provisioning_service, "execute_provision", lambda p: (504, "pve1")
    )
    finish_session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: finish_session)
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kw: _request(status=VMRequestStatus.cancelled),
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "_ensure_resource_stopped",
        lambda *a, **k: None,
    )

    def _delete_fails(*_a, **_kw):
        raise RuntimeError("destroy failed")

    monkeypatch.setattr(coordinator.proxmox_service, "delete_resource", _delete_fails)
    attempts: list[int] = []
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "release_ip",
        lambda _s, vmid, **_kw: attempts.append(vmid),
    )

    assert (
        coordinator._provision_new_resource(session=_FakeSession(), request=req) is None
    )
    assert attempts == []
    assert finish_session.commits == 1


def test_provision_orphan_release_failure_is_tolerated(monkeypatch) -> None:
    """機器已刪掉但釋放 IP 失敗是另一種失敗：rollback 後把 IP 交給租約
    對帳，收尾不往外拋例外。"""
    req = _request()
    _patch_plan_phase(
        monkeypatch,
        {
            "vmid": 505,
            "resource_type": "qemu",
            "hostname": "host-1",
            "ip_reservation_key": None,
        },
    )
    monkeypatch.setattr(
        coordinator.provisioning_service, "execute_provision", lambda p: (505, "pve1")
    )
    finish_session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: finish_session)
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kw: _request(status=VMRequestStatus.cancelled),
    )
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "cleanup_failed_resource",
        lambda *a, **k: True,
    )

    def _release_fails(*_a, **_kw):
        raise RuntimeError("ip db down")

    monkeypatch.setattr(coordinator.ip_management_service, "release_ip", _release_fails)
    left: list[tuple] = []
    monkeypatch.setattr(
        coordinator.provisioning_service,
        "leave_ip_to_reconciliation",
        lambda vmid, **kw: left.append((vmid, kw)),
    )

    assert (
        coordinator._provision_new_resource(session=_FakeSession(), request=req) is None
    )
    assert left == [(505, {"node": "pve1"})]
    assert finish_session.rollbacks >= 1
    assert finish_session.commits == 1


# ---------------------------------------------------------------------------
# _mark_request_runtime_error / _refresh_actual_node
# ---------------------------------------------------------------------------


def test_mark_request_runtime_error_delegates(monkeypatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        coordinator.scheduling_support,
        "mark_request_runtime_error",
        lambda **kw: calls.append(kw),
    )
    rid = uuid.uuid4()
    coordinator._mark_request_runtime_error(
        session=_FakeSession(), request_id=rid, message="bad"
    )
    assert calls[0]["request_id"] == rid
    assert calls[0]["message"] == "bad"


def test_refresh_actual_node_requires_vmid(monkeypatch) -> None:
    req = _request(vmid=None)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: None
    )
    with pytest.raises(NotFoundError, match="no provisioned VMID"):
        coordinator._refresh_actual_node(session=_FakeSession(), request=req)


def test_refresh_actual_node_rejects_hostname_mismatch(monkeypatch) -> None:
    req = _request(vmid=600, hostname="mine")
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: req
    )
    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_resource_strict",
        lambda vmid: {"name": "someone-else", "node": "pve1"},
    )
    with pytest.raises(NotFoundError, match="does not match"):
        coordinator._refresh_actual_node(session=_FakeSession(), request=req)


def test_refresh_actual_node_skips_write_when_already_recorded(monkeypatch) -> None:
    req = _request(
        vmid=601,
        hostname="h",
        assigned_node="pve1",
        desired_node="pve1",
        actual_node="pve1",
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: req
    )
    monkeypatch.setattr(
        coordinator.scheduling_support,
        "find_resource_strict",
        lambda vmid: {"name": "h", "node": "pve1"},
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "update_vm_request_provisioning",
        lambda **kw: (_ for _ in ()).throw(AssertionError("no write")),
    )
    node, entry = coordinator._refresh_actual_node(session=_FakeSession(), request=req)
    assert node == "pve1"
    assert entry["name"] == "h"


# ---------------------------------------------------------------------------
# _adopt_or_provision_due_request
# ---------------------------------------------------------------------------


def test_adopt_or_provision_skips_when_locked_elsewhere(monkeypatch) -> None:
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: None
    )
    assert (
        coordinator._adopt_or_provision_due_request(
            session=_FakeSession(), request=_request()
        )
        is None
    )


def test_adopt_or_provision_skips_when_vmid_already_set(monkeypatch) -> None:
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kw: _request(vmid=700),
    )
    assert (
        coordinator._adopt_or_provision_due_request(
            session=_FakeSession(), request=_request()
        )
        is None
    )


def test_adopt_or_provision_skips_fresh_running_provision(monkeypatch) -> None:
    locked = _request(
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=NOW - timedelta(minutes=1),
    )
    monkeypatch.setattr(coordinator, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: locked
    )
    assert (
        coordinator._adopt_or_provision_due_request(
            session=_FakeSession(), request=locked
        )
        is None
    )


def test_adopt_or_provision_takes_over_stale_and_adopts(monkeypatch) -> None:
    locked = _request(
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=NOW - timedelta(hours=2),
    )
    session = _FakeSession()
    monkeypatch.setattr(coordinator, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: locked
    )
    monkeypatch.setattr(
        coordinator,
        "_adopt_existing_resource",
        lambda **kw: (800, "pve1", "balanced", True),
    )

    result = coordinator._adopt_or_provision_due_request(
        session=session, request=locked
    )

    assert result == (800, "pve1", "balanced", True)
    assert session.commits == 1


@pytest.mark.parametrize("refreshed_vmid", [None, 801])
def test_adopt_or_provision_falls_back_to_provision(
    monkeypatch, refreshed_vmid: int | None
) -> None:
    locked = _request(provisioning_started_at=NOW - timedelta(hours=2))
    refreshed = _request(
        id=locked.id,
        vmid=refreshed_vmid,
        actual_node="pve2",
        placement_strategy_used="balanced",
    )
    lookups = iter([locked, refreshed])
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kw: next(lookups),
    )
    monkeypatch.setattr(coordinator, "_adopt_existing_resource", lambda **kw: None)
    provisioned: list = []
    monkeypatch.setattr(
        coordinator,
        "_provision_new_resource",
        lambda **kw: provisioned.append(kw["request"]),
    )

    result = coordinator._adopt_or_provision_due_request(
        session=_FakeSession(), request=locked
    )

    assert provisioned == [locked]
    if refreshed_vmid is None:
        assert result is None
    else:
        assert result == (801, "pve2", "balanced", True)


# ---------------------------------------------------------------------------
# _adopt_or_provision_due_request：認領失敗的出口
# ---------------------------------------------------------------------------


def _stale_locked(**overrides) -> VMRequest:
    defaults = {
        "provisioning_status": VMProvisioningStatus.running,
        "provisioning_started_at": NOW - timedelta(hours=2),
    }
    defaults.update(overrides)
    return _request(**defaults)


def _patch_adopt_outcome(monkeypatch, *, outcome, marks: list) -> _FakeSession:
    session = _FakeSession()
    monkeypatch.setattr(coordinator, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kw: _stale_locked(),
    )
    monkeypatch.setattr(coordinator, "_adopt_existing_resource", outcome)
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )
    return session


def test_adopt_or_provision_marks_failed_on_adopt_proxmox_error(monkeypatch) -> None:
    from app.exceptions import ProxmoxError

    def _boom(**kw):
        raise ProxmoxError("qmstart rejected")

    marks: list = []
    session = _patch_adopt_outcome(monkeypatch, outcome=_boom, marks=marks)
    result = coordinator._adopt_or_provision_due_request(
        session=session, request=_stale_locked()
    )
    assert result is None
    assert session.rollbacks == 1
    assert marks[0]["message"] == "qmstart rejected"


def test_adopt_or_provision_defers_on_adopt_transient(monkeypatch) -> None:
    def _defer(**kw):
        raise coordinator._AdoptTransient("node unreachable")

    marks: list = []
    session = _patch_adopt_outcome(monkeypatch, outcome=_defer, marks=marks)
    result = coordinator._adopt_or_provision_due_request(
        session=session, request=_stale_locked()
    )
    assert result is None
    assert session.rollbacks == 1
    assert marks == []


def test_adopt_or_provision_defers_on_connection_unavailable(monkeypatch) -> None:
    def _unavailable(**kw):
        raise scheduling_support.ProxmoxConnectionUnavailableError("listing down")

    marks: list = []
    session = _patch_adopt_outcome(monkeypatch, outcome=_unavailable, marks=marks)
    result = coordinator._adopt_or_provision_due_request(
        session=session, request=_stale_locked()
    )
    assert result is None
    assert session.rollbacks == 1
    assert marks == []


def test_adopt_or_provision_defers_on_conflict_error_within_lease_ttl(
    monkeypatch,
) -> None:
    from app.exceptions import ConflictError

    locked = _stale_locked(
        provisioning_started_at=NOW - timedelta(minutes=45),
    )

    def _busy(**kw):
        raise ConflictError("lease busy")

    marks: list = []
    session = _FakeSession()
    monkeypatch.setattr(coordinator, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: locked
    )
    monkeypatch.setattr(coordinator, "_adopt_existing_resource", _busy)
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )

    result = coordinator._adopt_or_provision_due_request(
        session=session, request=locked
    )
    assert result is None
    assert session.rollbacks == 1
    assert marks == []


def test_adopt_or_provision_marks_failed_on_conflict_error_past_lease_ttl(
    monkeypatch,
) -> None:
    from app.exceptions import ConflictError

    ttl = coordinator.operation_lease_service.GPU_APPLY_TTL_SECONDS
    locked = _stale_locked(
        provisioning_started_at=NOW - timedelta(seconds=ttl + 60),
    )

    def _busy(**kw):
        raise ConflictError("lease busy")

    marks: list = []
    session = _FakeSession()
    monkeypatch.setattr(coordinator, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: locked
    )
    monkeypatch.setattr(coordinator, "_adopt_existing_resource", _busy)
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )

    result = coordinator._adopt_or_provision_due_request(
        session=session, request=locked
    )
    assert result is None
    assert session.rollbacks == 1
    assert marks[0]["message"] == "lease busy"


def test_adopt_or_provision_gpu_start_failure_keeps_waiting(monkeypatch) -> None:
    from app.exceptions import ProxmoxError

    locked = _stale_locked()

    def _gpu(**kw):
        raise ProxmoxError("qmstart failed: nvidia-vgpu memory exhausted")

    marks: list = []
    session = _FakeSession()
    monkeypatch.setattr(coordinator, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: locked
    )
    monkeypatch.setattr(coordinator, "_adopt_existing_resource", _gpu)
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )

    result = coordinator._adopt_or_provision_due_request(
        session=session, request=locked
    )
    assert result is None
    assert locked.resource_warning == coordinator.GPU_WAIT_WARNING
    assert session.commits == 1
    assert marks == []


# ---------------------------------------------------------------------------
# _ensure_request_running
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [(None, False), ((1, "pve1", "b", True), True), ((1, "pve1", "b", False), False)],
)
def test_ensure_running_without_vmid_delegates_to_provision(
    monkeypatch, outcome, expected
) -> None:
    monkeypatch.setattr(
        coordinator, "_adopt_or_provision_due_request", lambda **kw: outcome
    )
    assert (
        coordinator._ensure_request_running(session=_FakeSession(), request=_request())
        is expected
    )


def test_ensure_running_syncs_platform_key_when_start_timeout_then_running(
    monkeypatch, noop_audit
) -> None:
    """開機逾時那一輪回 False；下一輪清單說機器已在跑時，仍要補做開機後設定。"""
    req = _request(
        vmid=201,
        resource_type="lxc",
        provisioning_status=VMProvisioningStatus.running,
    )
    session = _FakeSession()
    synced: list[dict] = []
    updates: list[dict] = []
    controls: list[tuple] = []
    cluster_status = {"status": "stopped"}

    monkeypatch.setattr(
        coordinator,
        "_refresh_actual_node",
        lambda **kw: ("pve1", dict(cluster_status)),
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kw: req,
    )
    monkeypatch.setattr(coordinator.mining_guard, "is_held", lambda *a, **k: False)
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )

    def _control(*a, **k):
        controls.append(a)
        raise TimeoutError("task still running")

    monkeypatch.setattr(coordinator.proxmox_service, "control", _control)
    monkeypatch.setattr(
        coordinator, "_sync_lxc_platform_key", lambda **kw: synced.append(kw)
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "update_vm_request_provisioning",
        lambda **kw: updates.append(kw),
    )

    # 第一輪：開機任務逾時，回 False，不寫 completed、不補設定
    assert coordinator._ensure_request_running(session=session, request=req) is False
    assert synced == []
    assert updates == []
    assert len(controls) == 1

    # 第二輪：清單說機器已在跑：補做開機後設定、寫 completed、不再送 start
    cluster_status["status"] = "running"
    assert coordinator._ensure_request_running(session=session, request=req) is False
    assert len(controls) == 1
    assert synced == [
        {"session": session, "node": "pve1", "vmid": 201, "resource_type": "lxc"}
    ]
    assert updates[-1]["provisioning_status"] == VMProvisioningStatus.completed


# ---------------------------------------------------------------------------
# process_single_request_start
# ---------------------------------------------------------------------------


def test_single_start_returns_false_for_missing_request(monkeypatch) -> None:
    monkeypatch.setattr(coordinator, "Session", lambda engine: _FakeSession())
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: None
    )
    assert coordinator.process_single_request_start(uuid.uuid4()) is False


def test_single_start_runs_and_reconciles_quick_practice(monkeypatch) -> None:
    from app.services import quick_practice

    req = _request()
    session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: session)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: req
    )
    monkeypatch.setattr(coordinator, "_ensure_request_running", lambda **kw: True)
    reconciled: list = []
    monkeypatch.setattr(
        quick_practice,
        "reconcile_for_request",
        lambda s, *, request_id: reconciled.append(request_id),
    )

    assert coordinator.process_single_request_start(req.id) is True
    assert reconciled == [req.id]
    assert session.expired == 1
    # 建機結果先 commit 一次，拓撲再 commit 一次
    assert session.commits == 2


def test_single_start_keeps_provisioning_when_reconcile_fails(monkeypatch) -> None:
    """快速練習的拓撲／發布出錯不能把建機結果 rollback，也不能把機器標成失敗。"""
    from app.services import quick_practice

    req = _request(vmid=55)
    session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: session)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: req
    )
    monkeypatch.setattr(coordinator, "_ensure_request_running", lambda **kw: True)
    marked: list = []
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marked.append(kw)
    )

    def broken(_session, *, request_id):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(quick_practice, "reconcile_for_request", broken)

    assert coordinator.process_single_request_start(req.id) is True
    assert session.commits == 1
    assert marked == []


def test_single_start_defers_on_conflict_error_without_marking_failed(
    monkeypatch,
) -> None:
    """重試已建好機器的開機撞到租約衝突時不標 failed，留給下一輪再試。"""
    from app.exceptions import ConflictError

    req = _request(vmid=55)
    session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: session)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: req
    )

    def _busy(**kw):
        raise ConflictError("lease held")

    monkeypatch.setattr(coordinator, "_ensure_request_running", _busy)
    marks: list = []
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )

    assert coordinator.process_single_request_start(req.id) is False
    assert marks == []
    assert session.rollbacks == 1


# ---------------------------------------------------------------------------
# process_due_request_starts
# ---------------------------------------------------------------------------


def _patch_due_starts(monkeypatch, requests: list[VMRequest]) -> _FakeSession:
    session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: session)
    monkeypatch.setattr(coordinator, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "list_active_approved_vm_requests",
        lambda **kw: requests,
    )
    monkeypatch.setattr(coordinator.time, "sleep", lambda s: None)
    return session


def test_due_starts_submits_unprovisioned_and_skips_in_flight(monkeypatch) -> None:
    in_flight = _request(
        provisioning_status=VMProvisioningStatus.running,
        provisioning_started_at=NOW - timedelta(minutes=1),
    )
    pending = _request(provisioning_status=VMProvisioningStatus.pending)
    _patch_due_starts(monkeypatch, [in_flight, pending])
    submitted: list[dict] = []
    monkeypatch.setattr(
        coordinator.provision_pool,
        "submit_provision",
        lambda s, **kw: submitted.append(kw),
    )

    assert coordinator.process_due_request_starts() == 0
    assert [s["request_id"] for s in submitted] == [pending.id]
    assert "concurrency" not in submitted[0]


def test_due_starts_counts_started_and_handles_generic_error(monkeypatch) -> None:
    ok = _request(vmid=10)
    bad = _request(vmid=11)
    session = _patch_due_starts(monkeypatch, [ok, bad])

    def _ensure(*, session, request):
        if request is bad:
            raise RuntimeError("weird")
        return True

    monkeypatch.setattr(coordinator, "_ensure_request_running", _ensure)
    marks: list[dict] = []
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )

    assert coordinator.process_due_request_starts() == 1
    assert marks[0]["request_id"] == bad.id
    assert marks[0]["message"] == "weird"
    assert session.rollbacks == 1


def test_due_starts_defers_on_conflict_error_without_marking_failed(
    monkeypatch,
) -> None:
    """租約被其他操作持有只是暫時狀態：rollback 後等下一輪，不標 failed。"""
    from app.exceptions import ConflictError

    busy = _request(vmid=22)
    ok = _request(vmid=23)
    session = _patch_due_starts(monkeypatch, [busy, ok])

    def _ensure(*, session, request):
        if request is busy:
            raise ConflictError("套用作業正在進行中")
        return True

    monkeypatch.setattr(coordinator, "_ensure_request_running", _ensure)
    marks: list[dict] = []
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )

    assert coordinator.process_due_request_starts() == 1
    assert marks == []
    assert session.rollbacks == 1


def test_due_starts_stale_vmid_still_exists_after_retry(monkeypatch) -> None:
    req = _request(vmid=12)
    _patch_due_starts(monkeypatch, [req])

    def _ensure(**_kw):
        raise NotFoundError("missing")

    monkeypatch.setattr(coordinator, "_ensure_request_running", _ensure)
    attempts: list[int] = []

    def _find(vmid):
        attempts.append(vmid)
        if len(attempts) == 1:
            raise NotFoundError("hiccup")
        return {"vmid": vmid, "node": "pve1"}

    monkeypatch.setattr(scheduling_support, "find_resource_strict", _find)
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kw: (_ for _ in ()).throw(AssertionError("no recovery")),
    )

    assert coordinator.process_due_request_starts() == 0
    assert attempts == [12, 12]


def _confirm_gone(monkeypatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(coordinator.time, "sleep", sleeps.append)

    def _find(_vmid):
        raise NotFoundError("gone")

    monkeypatch.setattr(scheduling_support, "find_resource_strict", _find)
    return sleeps


@pytest.mark.parametrize(
    "fresh",
    [
        None,
        "failed",
        "rejected",
    ],
)
def test_due_starts_stale_vmid_skips_consumed_request(monkeypatch, fresh) -> None:
    req = _request(vmid=13)
    _patch_due_starts(monkeypatch, [req])
    monkeypatch.setattr(
        coordinator,
        "_ensure_request_running",
        lambda **kw: (_ for _ in ()).throw(NotFoundError("missing")),
    )
    sleeps = _confirm_gone(monkeypatch)
    fresh_obj = {
        None: None,
        "failed": _request(
            id=req.id, vmid=13, provisioning_status=VMProvisioningStatus.failed
        ),
        "rejected": _request(id=req.id, vmid=13, status=VMRequestStatus.rejected),
    }[fresh]
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: fresh_obj
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "clear_vm_request_provisioning",
        lambda **kw: (_ for _ in ()).throw(AssertionError("no clear")),
    )

    assert coordinator.process_due_request_starts() == 0
    assert sleeps == [2, 2]


def _patch_stale_recovery(monkeypatch, req, fresh, *, old_resource=None):
    """把 stale-VMID 復原的外部依賴釘住，預設沒有舊 Resource 列。"""
    _patch_due_starts(monkeypatch, [req])
    _confirm_gone(monkeypatch)

    def _ensure(**_kw):
        raise NotFoundError("missing")

    monkeypatch.setattr(coordinator, "_ensure_request_running", _ensure)
    monkeypatch.setattr(
        coordinator.vm_request_repo, "get_vm_request_by_id", lambda **kw: fresh
    )
    monkeypatch.setattr(
        coordinator.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: old_resource,
    )

    def _clear(*, session, db_request, commit):
        db_request.vmid = None

    monkeypatch.setattr(
        coordinator.vm_request_repo, "clear_vm_request_provisioning", _clear
    )
    released: list[tuple] = []
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "release_ip",
        lambda s, vmid, **kw: released.append((vmid, kw)),
    )
    submitted: list[dict] = []
    monkeypatch.setattr(
        coordinator.provision_pool,
        "submit_provision",
        lambda s, **kw: submitted.append(kw),
    )
    return released, submitted


def test_due_starts_recovers_stale_vmid_by_queueing(monkeypatch) -> None:
    req = _request(vmid=14)
    fresh = _request(id=req.id, vmid=14)
    released, submitted = _patch_stale_recovery(monkeypatch, req, fresh)

    assert coordinator.process_due_request_starts() == 0
    assert fresh.status == VMRequestStatus.approved
    assert fresh.vmid is None
    assert released == [(14, {"restore_reservation": True})]
    assert submitted == [{"request_id": req.id, "user_id": fresh.user_id}]


def test_due_starts_stale_recovery_cleans_network_rules_before_clear(
    monkeypatch,
) -> None:
    """清 Resource 列之前要先清 NAT／反向代理規則，再放 IP。"""
    req = _request(vmid=14)
    fresh = _request(id=req.id, vmid=14)
    released, submitted = _patch_stale_recovery(monkeypatch, req, fresh)
    order: list[str] = []
    monkeypatch.setattr(
        coordinator,
        "_cleanup_stale_network_rules",
        lambda *, session, vmid: order.append(f"rules:{vmid}"),
    )

    # 把 release_ip 的記錄也接進同一個順序清單
    def _release(session, vmid, **kw):
        order.append(f"release:{vmid}")
        released.append((vmid, kw))

    monkeypatch.setattr(coordinator.ip_management_service, "release_ip", _release)

    assert coordinator.process_due_request_starts() == 0
    assert order == ["rules:14", "release:14"]
    assert submitted and submitted[0]["request_id"] == req.id


def test_due_starts_stale_recovery_defers_when_network_cleanup_fails(
    monkeypatch,
) -> None:
    """網路規則清不完就等下一輪：不刪列、不放 IP、不入列重建。"""
    req = _request(vmid=14)
    fresh = _request(id=req.id, vmid=14)
    released, submitted = _patch_stale_recovery(monkeypatch, req, fresh)

    def _cleanup_fails(*, session, vmid):
        raise RuntimeError("gateway sync failed")

    monkeypatch.setattr(coordinator, "_cleanup_stale_network_rules", _cleanup_fails)

    assert coordinator.process_due_request_starts() == 0
    assert released == []
    assert submitted == []
    assert fresh.vmid == 14


def test_due_starts_stale_recovery_restores_owner_and_password(
    monkeypatch,
) -> None:
    applicant = uuid.uuid4()
    current_owner = uuid.uuid4()
    req = _request(vmid=16, user_id=applicant, template_id=99)
    fresh = _request(id=req.id, vmid=16, user_id=applicant, template_id=99)
    old_resource = SimpleNamespace(
        user_id=current_owner,
        login_password_encrypted=None,
        login_password_pending_encrypted=None,
        login_password_hash="stored-hash",
        login_password_pending_hash=None,
    )
    released, submitted = _patch_stale_recovery(
        monkeypatch, req, fresh, old_resource=old_resource
    )
    monkeypatch.setattr(
        coordinator.provisioning_service, "template_is_windows", lambda tid: False
    )

    assert coordinator.process_due_request_starts() == 0
    assert fresh.user_id == current_owner
    assert fresh.password is None
    assert fresh.password_hash == "stored-hash"
    assert released == [(16, {"restore_reservation": True})]
    assert submitted[0]["user_id"] == current_owner


def test_due_starts_stale_recovery_restores_generated_password(
    monkeypatch,
) -> None:
    req = _request(vmid=17)
    fresh = _request(id=req.id, vmid=17)
    old_resource = SimpleNamespace(
        user_id=fresh.user_id,
        login_password_encrypted="enc-generated",
        login_password_pending_encrypted=None,
        login_password_hash=None,
        login_password_pending_hash=None,
    )
    _patch_stale_recovery(monkeypatch, req, fresh, old_resource=old_resource)

    assert coordinator.process_due_request_starts() == 0
    assert fresh.password == "enc-generated"
    assert fresh.password_hash is None


def test_due_starts_stale_recovery_windows_hash_marks_failed(
    monkeypatch,
) -> None:
    req = _request(vmid=18, template_id=99)
    fresh = _request(id=req.id, vmid=18, template_id=99)
    old_resource = SimpleNamespace(
        user_id=fresh.user_id,
        login_password_encrypted=None,
        login_password_pending_encrypted=None,
        login_password_hash="windows-hash-only",
        login_password_pending_hash=None,
    )
    released, submitted = _patch_stale_recovery(
        monkeypatch, req, fresh, old_resource=old_resource
    )
    monkeypatch.setattr(
        coordinator.provisioning_service, "template_is_windows", lambda tid: True
    )
    marks: list[dict] = []
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )

    assert coordinator.process_due_request_starts() == 0
    assert submitted == []
    assert released == []
    assert fresh.vmid == 18
    # 機器已不在 PVE 上，重設密碼做不到；訊息要請使用者刪除後重新申請
    assert "Windows" in marks[0]["message"]
    assert "reset the password" not in marks[0]["message"]
    assert "無法自動重建" in marks[0]["message"]
    assert "重新申請" in marks[0]["message"]
    assert "18" in marks[0]["message"]


def test_due_starts_recovery_submit_failure_defers_without_marking(
    monkeypatch,
) -> None:
    req = _request(vmid=15)
    session = _patch_due_starts(monkeypatch, [req])
    _confirm_gone(monkeypatch)

    def _ensure(**_kw):
        raise NotFoundError("missing")

    monkeypatch.setattr(coordinator, "_ensure_request_running", _ensure)
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kw: _request(id=req.id, vmid=15),
    )
    monkeypatch.setattr(
        coordinator.resource_repo, "get_resource_by_vmid", lambda **kw: None
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "clear_vm_request_provisioning",
        lambda **kw: None,
    )
    monkeypatch.setattr(
        coordinator.ip_management_service, "release_ip", lambda *a, **kw: None
    )

    def _submit_fails(*_a, **_kw):
        raise RuntimeError("redis down")

    monkeypatch.setattr(coordinator.provision_pool, "submit_provision", _submit_fails)
    marks: list[dict] = []
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )

    assert coordinator.process_due_request_starts() == 0
    assert marks == []
    assert session.rollbacks == 2


def test_due_starts_recovery_clear_failure_marks_error(monkeypatch) -> None:
    req = _request(vmid=19)
    session = _patch_due_starts(monkeypatch, [req])
    _confirm_gone(monkeypatch)

    def _ensure(**_kw):
        raise NotFoundError("missing")

    monkeypatch.setattr(coordinator, "_ensure_request_running", _ensure)
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kw: _request(id=req.id, vmid=19),
    )
    monkeypatch.setattr(
        coordinator.resource_repo, "get_resource_by_vmid", lambda **kw: None
    )
    monkeypatch.setattr(
        coordinator.ip_management_service, "release_ip", lambda *a, **kw: None
    )

    def _clear_fails(**_kw):
        raise RuntimeError("clear failed")

    monkeypatch.setattr(
        coordinator.vm_request_repo, "clear_vm_request_provisioning", _clear_fails
    )
    marks: list[dict] = []
    monkeypatch.setattr(
        coordinator, "_mark_request_runtime_error", lambda **kw: marks.append(kw)
    )

    assert coordinator.process_due_request_starts() == 0
    assert marks[0]["message"] == "clear failed"
    assert session.rollbacks == 2


def test_due_starts_submit_failure_continues_to_next_request(
    monkeypatch,
) -> None:
    pending = _request(provisioning_status=VMProvisioningStatus.pending)
    running = _request(vmid=21)
    _patch_due_starts(monkeypatch, [pending, running])

    def _submit_fails(*_a, **_kw):
        raise RuntimeError("redis down")

    monkeypatch.setattr(coordinator.provision_pool, "submit_provision", _submit_fails)
    ensured: list[uuid.UUID] = []

    def _ensure(*, session, request):
        ensured.append(request.id)
        return True

    monkeypatch.setattr(coordinator, "_ensure_request_running", _ensure)

    assert coordinator.process_due_request_starts() == 1
    assert ensured == [running.id]


def _old_resource(**overrides) -> SimpleNamespace:
    defaults: dict = {
        "user_id": uuid.uuid4(),
        "login_password_encrypted": None,
        "login_password_pending_encrypted": None,
        "login_password_hash": None,
        "login_password_pending_hash": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_restore_password_uses_pending_encrypted_and_pending_hash(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        coordinator.provisioning_service, "template_is_windows", lambda tid: False
    )
    req = _request(resource_type="lxc", template_id=None)
    assert (
        coordinator._restore_password_for_stale_recovery(
            req, _old_resource(login_password_pending_encrypted="enc-pending")
        )
        is True
    )
    assert req.password == "enc-pending"
    assert req.password_hash is None

    req2 = _request(resource_type="lxc", template_id=None)
    assert (
        coordinator._restore_password_for_stale_recovery(
            req2, _old_resource(login_password_pending_hash="hash-pending")
        )
        is True
    )
    assert req2.password is None
    assert req2.password_hash == "hash-pending"


def test_restore_password_without_record_keeps_template_credentials() -> None:
    req = _request(password=None, password_hash=None)
    assert coordinator._restore_password_for_stale_recovery(req, _old_resource())
    assert req.password is None
    assert req.password_hash is None
    assert coordinator._restore_password_for_stale_recovery(req, None)


# ---------------------------------------------------------------------------
# process_due_request_stops
# ---------------------------------------------------------------------------


def _patch_due_stops(monkeypatch, rows: list[VMRequest]) -> _FakeSession:
    session = _FakeSession(rows)
    monkeypatch.setattr(coordinator, "Session", lambda engine: session)
    monkeypatch.setattr(coordinator, "_utc_now", lambda: NOW)
    # 預設沒有未結案的挖礦事件：到期關機的各個分支都假定這台可以關
    monkeypatch.setattr(
        coordinator.mining_repo, "has_open_incident", lambda **kw: False
    )
    return session


@pytest.mark.parametrize(
    ("db_resource", "expect_set"),
    [
        (None, False),
        (SimpleNamespace(auto_stop_at=None), True),
        (SimpleNamespace(auto_stop_at=NOW + timedelta(days=1)), True),
        (SimpleNamespace(auto_stop_at=NOW - timedelta(days=1)), False),
    ],
)
def test_due_stops_shuts_down_running_machine(
    monkeypatch, noop_audit, db_resource, expect_set: bool
) -> None:
    req = _request(vmid=30, end_at=NOW - timedelta(minutes=5))
    session = _patch_due_stops(monkeypatch, [req])
    monkeypatch.setattr(
        scheduling_support,
        "find_resource_strict",
        lambda vmid: {"node": "pve1", "status": "running"},
    )
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "running"},
    )
    monkeypatch.setattr(
        coordinator.resource_repo, "get_resource_by_vmid", lambda **kw: db_resource
    )
    auto_stops: list[dict] = []
    monkeypatch.setattr(
        coordinator.resource_repo, "set_auto_stop", lambda **kw: auto_stops.append(kw)
    )
    controls: list[tuple] = []
    monkeypatch.setattr(
        coordinator.proxmox_service, "control", lambda *a: controls.append(a)
    )

    assert coordinator.process_due_request_stops() == 1
    assert controls == [("pve1", 30, "qemu", "shutdown")]
    assert bool(auto_stops) is expect_set
    if expect_set:
        assert auto_stops[0]["auto_stop_reason"] == "window_grace"
    assert noop_audit[0]["action"] == "resource_shutdown"
    assert session.commits == 1


def test_due_stops_skips_machine_with_open_mining_incident(
    monkeypatch, noop_audit
) -> None:
    """未結案挖礦事件的機器不送關機：暫停中的 guest 不回應，升級強制斷電
    會毀掉待審的記憶體狀態。也不寫自動關機時間，事件結案後下一輪恢復。"""
    req = _request(vmid=35, end_at=NOW - timedelta(minutes=5))
    session = _patch_due_stops_running(monkeypatch, [req], noop_audit=noop_audit)
    monkeypatch.setattr(coordinator.mining_repo, "has_open_incident", lambda **kw: True)
    controls: list = []
    monkeypatch.setattr(
        coordinator.proxmox_service, "control", lambda *a, **k: controls.append(a)
    )
    auto_stops: list[dict] = []
    monkeypatch.setattr(
        coordinator.resource_repo, "set_auto_stop", lambda **kw: auto_stops.append(kw)
    )

    assert coordinator.process_due_request_stops() == 0
    assert controls == []
    assert auto_stops == []
    assert noop_audit == []
    assert session.commits == 0


def test_due_stops_skips_without_vmid_and_already_stopped(
    monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    no_vmid = _request(vmid=None, end_at=NOW - timedelta(hours=1))
    listed_stopped = _request(vmid=20, end_at=NOW - timedelta(hours=1))
    live_stopped = _request(vmid=21, end_at=NOW - timedelta(hours=1))
    session = _patch_due_stops(monkeypatch, [no_vmid, listed_stopped, live_stopped])
    monkeypatch.setattr(
        scheduling_support,
        "find_resource_strict",
        lambda vmid: {
            "node": "pve1",
            "status": "stopped" if vmid == 20 else "running",
        },
    )
    status_calls: list[int] = []

    def _get_status(node: str, vmid: int, rtype: str) -> dict:
        status_calls.append(vmid)
        # 叢集清單已說停了就不該再逐台查狀態
        if vmid == 20:
            raise AssertionError("listed-stopped machine should not be re-queried")
        return {"status": "paused"}

    monkeypatch.setattr(coordinator.proxmox_service, "get_status", _get_status)
    monkeypatch.setattr(
        coordinator.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: SimpleNamespace(auto_stop_at=None),
    )
    auto_stops: list[dict] = []
    monkeypatch.setattr(
        coordinator.resource_repo, "set_auto_stop", lambda **kw: auto_stops.append(kw)
    )
    controls: list[tuple] = []
    monkeypatch.setattr(
        coordinator.proxmox_service, "control", lambda *a, **k: controls.append(a)
    )

    with caplog.at_level(logging.ERROR, logger="app.services.scheduling.coordinator"):
        assert coordinator.process_due_request_stops() == 0

    assert controls == []
    assert auto_stops == []
    assert status_calls == [21]
    assert session.commits == 0
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def _patch_due_stops_running(
    monkeypatch, rows: list[VMRequest], *, noop_audit
) -> _FakeSession:
    """把到期關機的 PVE 查詢釘成全部在跑；set_auto_stop 只記錄不 commit。"""
    session = _patch_due_stops(monkeypatch, rows)
    monkeypatch.setattr(
        scheduling_support,
        "find_resource_strict",
        lambda vmid: {"node": "pve1", "status": "running"},
    )
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "running"},
    )
    monkeypatch.setattr(
        coordinator.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: SimpleNamespace(auto_stop_at=None),
    )
    monkeypatch.setattr(coordinator.resource_repo, "set_auto_stop", lambda **kw: None)
    return session


def test_due_stops_skips_request_extended_during_loop(monkeypatch, noop_audit) -> None:
    """迴圈中途核准延期（重讀後 end_at 已在未來）：不送關機。"""
    req = _request(vmid=31, end_at=NOW - timedelta(minutes=5))
    session = _patch_due_stops_running(monkeypatch, [req], noop_audit=noop_audit)

    def _refresh(obj):
        obj.end_at = NOW + timedelta(hours=6)

    session.refresh = _refresh  # type: ignore[method-assign]
    controls: list = []
    monkeypatch.setattr(
        coordinator.proxmox_service, "control", lambda *a, **k: controls.append(a)
    )

    assert coordinator.process_due_request_stops() == 0
    assert controls == []
    assert noop_audit == []
    assert session.commits == 0


def test_due_stops_skips_request_consumed_during_loop(monkeypatch, noop_audit) -> None:
    """重讀後已標 failed（已消耗）：不送關機。"""
    req = _request(vmid=32, end_at=NOW - timedelta(minutes=5))
    session = _patch_due_stops_running(monkeypatch, [req], noop_audit=noop_audit)

    def _refresh(obj):
        obj.provisioning_status = VMProvisioningStatus.failed

    session.refresh = _refresh  # type: ignore[method-assign]
    controls: list = []
    monkeypatch.setattr(
        coordinator.proxmox_service, "control", lambda *a, **k: controls.append(a)
    )

    assert coordinator.process_due_request_stops() == 0
    assert controls == []


def test_due_stops_bounds_wait_and_counts_timeout_as_sent(
    monkeypatch, noop_audit
) -> None:
    """關機任務等逾時代表已送出：用短等待上限包住 control，仍記稽核與計數。"""
    from contextlib import contextmanager

    req = _request(vmid=33, end_at=NOW - timedelta(minutes=5))
    session = _patch_due_stops_running(monkeypatch, [req], noop_audit=noop_audit)
    ceilings: list[float] = []

    @contextmanager
    def _ceiling(seconds):
        ceilings.append(seconds)
        yield

    monkeypatch.setattr(coordinator.proxmox_service, "task_wait_ceiling", _ceiling)
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "control",
        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("still running")),
    )

    assert coordinator.process_due_request_stops() == 1
    assert ceilings == [coordinator._DUE_STOP_TASK_WAIT_SECONDS]
    assert noop_audit[0]["action"] == "resource_shutdown"
    assert session.commits == 1


def test_due_stops_counts_failed_task_as_sent(
    monkeypatch, noop_audit, caplog: pytest.LogCaptureFixture
) -> None:
    """關機任務以失敗結束代表 guest 還沒關完、關機已送出：仍記稽核與計數，
    且警告日誌要帶上任務失敗的原因。"""
    from app.exceptions import PveTaskFailedError

    req = _request(vmid=34, end_at=NOW - timedelta(minutes=5))
    session = _patch_due_stops_running(monkeypatch, [req], noop_audit=noop_audit)
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "control",
        lambda *a, **k: (_ for _ in ()).throw(
            PveTaskFailedError("guest slow: VM is locked")
        ),
    )

    with caplog.at_level(logging.WARNING, logger="app.services.scheduling.coordinator"):
        assert coordinator.process_due_request_stops() == 1

    assert noop_audit[0]["action"] == "resource_shutdown"
    assert session.commits == 1
    assert any(
        record.levelno == logging.WARNING
        and "guest slow: VM is locked" in record.getMessage()
        for record in caplog.records
    )


def test_due_stops_rolls_back_and_continues_after_error(
    monkeypatch, noop_audit
) -> None:
    """第一台出資料庫錯誤時 rollback，同輪後面的機器仍要關機。"""
    first = _request(vmid=40, end_at=NOW - timedelta(minutes=5))
    second = _request(vmid=41, end_at=NOW - timedelta(minutes=5))
    session = _patch_due_stops_running(
        monkeypatch, [first, second], noop_audit=noop_audit
    )

    def _status(node, vmid, rtype):
        if vmid == 40:
            raise RuntimeError("db down")
        return {"status": "running"}

    monkeypatch.setattr(coordinator.proxmox_service, "get_status", _status)
    controls: list = []
    monkeypatch.setattr(
        coordinator.proxmox_service, "control", lambda *a, **k: controls.append(a)
    )

    assert coordinator.process_due_request_stops() == 1
    assert controls == [("pve1", 41, "qemu", "shutdown")]
    assert session.rollbacks == 1
    assert session.commits == 1


def test_due_stops_commits_audit_before_later_machine_fails(
    monkeypatch, noop_audit
) -> None:
    """第一台送出後立刻 commit：第二台失敗也不影響第一台的稽核紀錄。"""
    first = _request(vmid=42, end_at=NOW - timedelta(minutes=5))
    second = _request(vmid=43, end_at=NOW - timedelta(minutes=5))
    session = _patch_due_stops_running(
        monkeypatch, [first, second], noop_audit=noop_audit
    )

    def _status(node, vmid, rtype):
        if vmid == 43:
            raise RuntimeError("db down")
        return {"status": "running"}

    monkeypatch.setattr(coordinator.proxmox_service, "get_status", _status)
    monkeypatch.setattr(coordinator.proxmox_service, "control", lambda *a, **k: None)

    assert coordinator.process_due_request_stops() == 1
    assert len(noop_audit) == 1
    assert session.commits == 1
    assert session.rollbacks == 1


def test_due_stops_round_budget_defers_remaining_and_rotates(
    monkeypatch, noop_audit
) -> None:
    """每台都等滿等待上限時，一輪的總時間有上限：處理不完的留給
    下一輪，下一輪從第一台沒處理到的開始。"""
    monkeypatch.setattr(coordinator, "_due_stop_next_vmid", None)
    assert coordinator._DUE_STOP_TASK_WAIT_SECONDS <= 2.0
    rows = [
        _request(vmid=vmid, end_at=NOW - timedelta(minutes=5))
        for vmid in (51, 52, 53, 54, 55)
    ]
    _patch_due_stops_running(monkeypatch, rows, noop_audit=noop_audit)
    clock = [0.0]
    monkeypatch.setattr(coordinator.time, "monotonic", lambda: clock[0])
    controls: list[tuple] = []

    def _control(*args, **kwargs):
        controls.append(args)
        clock[0] += 10.0

    monkeypatch.setattr(coordinator.proxmox_service, "control", _control)

    assert coordinator.process_due_request_stops() == 3
    assert [c[1] for c in controls] == [51, 52, 53]
    assert coordinator._due_stop_next_vmid == 54

    clock[0] = 0.0
    controls.clear()
    assert coordinator.process_due_request_stops() == 3
    assert [c[1] for c in controls] == [54, 55, 51]
    assert coordinator._due_stop_next_vmid == 52


# ---------------------------------------------------------------------------
# run_scheduler 與各 tick 包裝
# ---------------------------------------------------------------------------


def test_run_scheduler_registers_all_tasks(monkeypatch) -> None:
    captured: dict = {}

    async def _fake_runner(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(coordinator, "run_polling_scheduler", _fake_runner)
    asyncio.run(coordinator.run_scheduler(asyncio.Event()))

    from app.services.scheduling.leader import scheduler_leader_lock

    names = [task.name for task in captured["tasks"]]
    assert captured["interval_seconds"] == coordinator.SCHEDULER_POLL_SECONDS
    assert captured["leader_gate"] is scheduler_leader_lock
    assert captured["observer"].loop == "scheduler"
    assert "process_due_request_starts" in names
    assert "process_system_health_alerts" in names
    # 資源回收桶的到期清除、回收桶裡的機器保持關機：接在刪除佇列之後
    at = names.index("process_pending_deletions")
    assert names[at + 1] == "process_pending_backup_purges"
    assert names[at + 2] == "process_orphan_ip_allocations"
    assert names[at + 3 : at + 6] == [
        "enforce_removed_uplinks",
        "purge_expired_recycle_bin",
        "keep_trashed_machines_stopped",
    ]
    assert len(names) == 24


@pytest.mark.parametrize(
    ("task", "module", "attr"),
    [
        (
            "reap_stale_batch_jobs_task",
            "app.services.vm.batch_provision_service",
            "reap_stale_batch_jobs",
        ),
        (
            "requeue_stalled_batch_jobs_task",
            "app.services.vm.batch_provision_service",
            "requeue_stalled_approved_jobs",
        ),
        (
            "process_expired_requests_task",
            "app.services.vm.vm_request_expiry_service",
            "process_expired_requests",
        ),
        (
            "process_expired_unprovisioned_requests_task",
            "app.services.vm.vm_request_expiry_service",
            "process_expired_unprovisioned_requests",
        ),
        (
            "process_quick_practice_lifecycle_task",
            "app.services.quick_practice",
            "process_lifecycle",
        ),
        (
            "process_resource_alerts_task",
            "app.services.monitoring.alert_service",
            "process_resource_alerts",
        ),
        (
            "process_system_health_alerts_task",
            "app.services.monitoring.system_health_service",
            "process_system_health_alerts",
        ),
        (
            "process_ttl_lifecycle_task",
            "app.services.governance.lifecycle_service",
            "process_ttl_lifecycle",
        ),
        (
            "process_idle_detection_task",
            "app.services.governance.lifecycle_service",
            "process_idle_detection",
        ),
        (
            "process_mining_detection_task",
            "app.services.security.mining_service",
            "process_mining_detection",
        ),
        (
            "process_snapshot_cleanup_task",
            "app.services.governance.snapshot_cleanup_service",
            "process_snapshot_cleanup",
        ),
        (
            "purge_expired_recycle_bin_task",
            "app.services.recycle_bin.service",
            "purge_expired_task",
        ),
    ],
)
def test_tick_wrappers_delegate(monkeypatch, task: str, module: str, attr: str) -> None:
    import importlib

    target = importlib.import_module(module)
    monkeypatch.setattr(target, attr, lambda: 42)
    assert getattr(coordinator, task)() == 42


def test_reap_stale_task_records_task(monkeypatch) -> None:
    from app.repositories import task_record as task_record_repo

    session = _FakeSession()
    monkeypatch.setattr(coordinator, "Session", lambda engine: session)
    monkeypatch.setattr(
        task_record_repo, "reap_stale_task_records", lambda *, session: 3
    )
    assert coordinator.reap_stale_task_records_task() == 3

    def _boom(*, session):
        raise RuntimeError("db down")

    monkeypatch.setattr(task_record_repo, "reap_stale_task_records", _boom)
    assert coordinator.reap_stale_task_records_task() == 0


def test_reap_stale_script_runs_task(monkeypatch) -> None:
    from app.ai.teacher_judge import script_executor_service

    monkeypatch.setattr(coordinator, "Session", lambda engine: _FakeSession())
    monkeypatch.setattr(script_executor_service, "reap_stale_script_runs", lambda s: 2)
    assert coordinator.reap_stale_script_runs_task() == 2

    def _boom(_s):
        raise RuntimeError("db down")

    monkeypatch.setattr(script_executor_service, "reap_stale_script_runs", _boom)
    assert coordinator.reap_stale_script_runs_task() == 0


def test_process_pending_deletions_task(monkeypatch) -> None:
    from app.services.resource import deletion_service

    monkeypatch.setattr(coordinator, "Session", lambda engine: _FakeSession())
    processed: list = []
    monkeypatch.setattr(deletion_service, "process_pending_deletions", processed.append)
    assert coordinator.process_pending_deletions_task() == 0
    assert len(processed) == 1

    def _boom(_s):
        raise RuntimeError("db down")

    monkeypatch.setattr(deletion_service, "process_pending_deletions", _boom)
    assert coordinator.process_pending_deletions_task() == 0


# ---------------------------------------------------------------------------
# 孤兒 IP 配發對帳
# ---------------------------------------------------------------------------


class _OrphanSession(_FakeSession):
    """exec 依查詢回不同結果：配發清單用 .all()、申請單查詢用 .first()。"""

    def exec(self, _statement):
        return SimpleNamespace(all=lambda: self.rows, first=lambda: None)


def _orphan_allocation(vmid: int = 900) -> Any:
    from app.models import IpAllocation

    return IpAllocation(
        ip_address="10.0.0.9",
        purpose="vm",
        vmid=vmid,
        allocated_at=datetime.now(UTC) - timedelta(days=2),
    )


def _patch_orphan_sweep(monkeypatch, session, *, blocks=False, find=None) -> list:
    released: list[int] = []
    monkeypatch.setattr(
        coordinator.resource_repo, "get_resource_by_vmid", lambda **kw: None
    )
    monkeypatch.setattr(
        coordinator.operation_lease_service, "blocks_vmid", lambda s, v: blocks
    )

    def _find(vmid):
        if find is None:
            raise NotFoundError("gone")
        if isinstance(find, Exception):
            raise find
        return find

    monkeypatch.setattr(scheduling_support, "find_resource_strict", _find)
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "release_ip",
        lambda s, vmid, **kw: released.append(vmid),
    )
    return released


def test_orphan_ip_sweep_releases_unclaimed_allocation(monkeypatch) -> None:
    session = _OrphanSession(rows=[_orphan_allocation()])
    released = _patch_orphan_sweep(monkeypatch, session)
    assert coordinator._release_orphan_ip_allocations(session) == 1
    assert released == [900]
    assert session.commits == 1


def test_orphan_ip_sweep_keeps_allocation_when_machine_exists(
    monkeypatch,
) -> None:
    session = _OrphanSession(rows=[_orphan_allocation()])
    released = _patch_orphan_sweep(
        monkeypatch, session, find={"vmid": 900, "node": "pve1"}
    )
    assert coordinator._release_orphan_ip_allocations(session) == 0
    assert released == []


def test_orphan_ip_sweep_keeps_allocation_when_lease_blocks(monkeypatch) -> None:
    session = _OrphanSession(rows=[_orphan_allocation()])
    released = _patch_orphan_sweep(monkeypatch, session, blocks=True)
    assert coordinator._release_orphan_ip_allocations(session) == 0
    assert released == []


def test_orphan_ip_sweep_keeps_allocation_when_listing_unavailable(
    monkeypatch,
) -> None:
    session = _OrphanSession(rows=[_orphan_allocation()])
    released = _patch_orphan_sweep(
        monkeypatch,
        session,
        find=scheduling_support.ProxmoxConnectionUnavailableError("listing down"),
    )
    assert coordinator._release_orphan_ip_allocations(session) == 0
    assert released == []


def _orphan_allocation_at(vmid: int, days_ago: int, id_int: int) -> Any:
    from app.models import IpAllocation

    return IpAllocation(
        id=uuid.UUID(int=id_int),
        ip_address=f"10.0.0.{id_int}",
        purpose="vm",
        vmid=vmid,
        allocated_at=datetime.now(UTC) - timedelta(days=days_ago),
    )


def test_orphan_ip_sweep_cap_counts_only_pve_checks_and_rotates(monkeypatch) -> None:
    # 900 已有資源列（DB 檢查就跳過）、901 會被查到 PVE 已消失；
    # 依 allocated_at 由舊到新：903、900、901、902
    rows = [
        _orphan_allocation_at(902, 1, 4),
        _orphan_allocation_at(900, 3, 2),
        _orphan_allocation_at(901, 2, 3),
        _orphan_allocation_at(903, 4, 1),
    ]
    session = _OrphanSession(rows=rows)
    released: list[int] = []
    monkeypatch.setattr(coordinator, "_orphan_ip_cursor", None)
    monkeypatch.setattr(coordinator, "_ORPHAN_IP_BATCH_SIZE", 2)
    monkeypatch.setattr(
        coordinator.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: object() if kw.get("vmid") == 900 else None,
    )
    monkeypatch.setattr(
        coordinator.operation_lease_service, "blocks_vmid", lambda s, v: False
    )

    def _find(vmid):
        raise NotFoundError("gone")

    monkeypatch.setattr(scheduling_support, "find_resource_strict", _find)
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "release_ip",
        lambda s, vmid, **kw: released.append(vmid),
    )

    # 900 不算進上限：這一輪查到 903、901 就用完上限，902 留給下一輪
    assert coordinator._release_orphan_ip_allocations(session) == 2
    assert released == [903, 901]
    assert coordinator._orphan_ip_cursor is not None

    # 下一輪從 901 之後接著掃：900 仍被跳過，902 終於輪到
    session.rows = [r for r in rows if r.vmid in (900, 902)]
    assert coordinator._release_orphan_ip_allocations(session) == 1
    assert released == [903, 901, 902]
    assert coordinator._orphan_ip_cursor is None


def test_orphan_ip_sweep_existing_machine_does_not_block_later_rows(
    monkeypatch,
) -> None:
    # 900 在 PVE 上還有機器（查過但跳過）：算進上限，但下一輪要接著往後
    rows = [
        _orphan_allocation_at(901, 1, 2),
        _orphan_allocation_at(900, 2, 1),
    ]
    session = _OrphanSession(rows=rows)
    released: list[int] = []
    monkeypatch.setattr(coordinator, "_orphan_ip_cursor", None)
    monkeypatch.setattr(coordinator, "_ORPHAN_IP_BATCH_SIZE", 1)
    monkeypatch.setattr(
        coordinator.resource_repo, "get_resource_by_vmid", lambda **kw: None
    )
    monkeypatch.setattr(
        coordinator.operation_lease_service, "blocks_vmid", lambda s, v: False
    )

    def _find(vmid):
        if vmid == 900:
            return {"vmid": 900, "node": "pve1"}
        raise NotFoundError("gone")

    monkeypatch.setattr(scheduling_support, "find_resource_strict", _find)
    monkeypatch.setattr(
        coordinator.ip_management_service,
        "release_ip",
        lambda s, vmid, **kw: released.append(vmid),
    )

    assert coordinator._release_orphan_ip_allocations(session) == 0
    assert released == []
    assert coordinator._release_orphan_ip_allocations(session) == 1
    assert released == [901]
