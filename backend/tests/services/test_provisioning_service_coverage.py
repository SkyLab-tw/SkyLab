"""Coverage tests for app.services.proxmox.provisioning_service (provisioning flows)."""

from __future__ import annotations

import logging
import uuid
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.exceptions import BadRequestError, ConflictError, ProxmoxError
from app.schemas import LXCCreateRequest
from app.schemas.gpu import (
    GPUDeviceMap,
    GPUMappingDetail,
    GPUProfileOption,
    MdevStatus,
)
from app.services.proxmox import provisioning_service as svc
from app.services.template import clone_service

_NET_CFG = {
    "bridge_name": "vmbr0",
    "prefix_len": 24,
    "gateway": "10.0.0.1",
    "dns_servers": "1.1.1.1",
}


class _FakeResult:
    def __init__(self, value: Any) -> None:
        self._value = value

    def first(self) -> Any:
        return self._value


class _FakeSession:
    """Minimal Session stand-in: exec() returns queued values in order."""

    def __init__(self, exec_values: list[Any] | None = None) -> None:
        self.exec_values = list(exec_values or [])
        self.commits = 0
        self.rollbacks = 0

    def exec(self, _stmt: Any) -> _FakeResult:
        return _FakeResult(self.exec_values.pop(0) if self.exec_values else None)

    def get_bind(self) -> None:
        return None

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


@pytest.fixture
def pm(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Replace proxmox_service in the module namespace with a MagicMock."""
    mock = MagicMock()
    mock.get_status.return_value = {"status": "stopped"}
    mock.vmid_allocation_lock.side_effect = lambda **_: nullcontext()
    mock.next_vmid.return_value = 500
    mock.find_vm_template.return_value = {"node": "pve1", "vmid": 9000}
    mock.get_config.return_value = {}
    monkeypatch.setattr(svc, "proxmox_service", mock)
    return mock


@pytest.fixture
def fw(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock()
    mock.get_vm_firewall_rules.return_value = []
    monkeypatch.setattr(svc, "firewall_service", mock)
    return mock


@pytest.fixture
def stack(
    monkeypatch: pytest.MonkeyPatch, pm: MagicMock, fw: MagicMock
) -> SimpleNamespace:
    """Stub every collaborator used by create_lxc / create_vm / execute_provision."""
    ipm = MagicMock()
    ipm.get_network_config_for_vm.return_value = dict(_NET_CFG)
    ipm.allocate_ip.return_value = "10.0.0.50"
    monkeypatch.setattr(svc, "ip_management_service", ipm)

    repo = MagicMock()
    repo.get_allocated_ip_address.return_value = None
    repo.get_resource_by_vmid.return_value = None
    repo.create_resource.side_effect = lambda **kw: SimpleNamespace(guest_os=None, **kw)
    monkeypatch.setattr(svc, "resource_repo", repo)

    audit = MagicMock()
    monkeypatch.setattr(svc, "audit_service", audit)
    guest_login = MagicMock()
    monkeypatch.setattr(svc, "guest_ssh_login", guest_login)

    monkeypatch.setattr(
        svc,
        "get_proxmox_settings_for_node",
        lambda node: SimpleNamespace(pool_name="skylab"),
    )
    monkeypatch.setattr(svc, "get_connection_id_for_node", lambda node: 1)
    monkeypatch.setattr(
        svc, "generate_ed25519_keypair", lambda: ("PRIVATE", "ssh-ed25519 AAAA")
    )
    monkeypatch.setattr(svc, "_resolve_managed_storage", lambda **_: "local-lvm")
    monkeypatch.setattr(
        svc,
        "initial_guest_os_identity",
        lambda **_: {"family": "linux", "id": "debian"},
    )
    return SimpleNamespace(pm=pm, fw=fw, ipm=ipm, repo=repo, audit=audit)


def _gpu_detail(
    *,
    available: int = 1,
    profiles: list[GPUProfileOption] | None = None,
    mdev_status: MdevStatus | None = "passthrough",
    has_mdev: bool = False,
) -> GPUMappingDetail:
    # 用真的 GPUMappingDetail：mdev_status 與 has_mdev 缺一不可，否則
    # _build_gpu_hostpci 的 profile_aware 判斷會走錯分支
    return GPUMappingDetail(
        id="gpu0",
        available_count=available,
        used_count=1,
        capacity_count=1,
        profiles=profiles or [],
        maps=[GPUDeviceMap(node="pve1", path="0000:01:00.0")],
        mdev_status=mdev_status,
        has_mdev=has_mdev,
    )


def _patch_gpu_quota(
    monkeypatch: pytest.MonkeyPatch, *, remaining: dict[str, int]
) -> list[dict[str, Any]]:
    """替身 free_slots_by_node 與 Session，讓 profile_aware 分支不必連資料庫。

    回傳呼叫紀錄，供測試斷言名額檢查真的被呼叫、參數正確。
    """
    calls: list[dict[str, Any]] = []

    def free_slots_by_node(mapping_id: str, **kwargs: Any) -> dict[str, int]:
        calls.append({"mapping_id": mapping_id, **kwargs})
        return remaining

    monkeypatch.setattr(
        svc.gpu_assignment_service, "free_slots_by_node", free_slots_by_node
    )

    class _FakeSession:
        def __init__(self, _bind: Any) -> None:
            self.session = MagicMock()

        def __enter__(self) -> MagicMock:
            return self.session

        def __exit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr(svc, "Session", _FakeSession)
    return calls


def _patch_gpu(monkeypatch: pytest.MonkeyPatch, getter) -> None:
    def get_gpu_mapping(mapping_id: str, *, node: str | None = None):
        return getter(mapping_id)

    monkeypatch.setattr(
        svc,
        "gpu_service",
        SimpleNamespace(
            is_valid_mapping_id=lambda _m: True,
            get_gpu_mapping=get_gpu_mapping,
            invalidate_caches=lambda: None,
        ),
    )


# ── should_start_now ───────────────────────────────────────


def test_should_start_now_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(svc, "_utc_now", lambda: now)

    assert svc.should_start_now(SimpleNamespace(start_at=None)) is True
    naive_past = (now - timedelta(hours=1)).replace(tzinfo=None)
    naive_future = (now + timedelta(hours=1)).replace(tzinfo=None)
    # Naive timestamps are treated as UTC; an ended window never starts.
    assert (
        svc.should_start_now(
            SimpleNamespace(start_at=naive_past - timedelta(hours=2), end_at=naive_past)
        )
        is False
    )
    assert (
        svc.should_start_now(SimpleNamespace(start_at=naive_past, end_at=naive_future))
        is True
    )
    assert (
        svc.should_start_now(
            SimpleNamespace(start_at=now + timedelta(minutes=5), end_at=None)
        )
        is False
    )


def test_utc_now_is_timezone_aware() -> None:
    assert svc._utc_now().tzinfo is not None


# ── _ensure_resource_stopped ───────────────────────────────


def _fake_clock(monkeypatch: pytest.MonkeyPatch, step: float) -> None:
    ticks = {"now": 0.0}

    def _monotonic() -> float:
        ticks["now"] += step
        return ticks["now"]

    monkeypatch.setattr(
        svc, "time", SimpleNamespace(monotonic=_monotonic, sleep=lambda _s: None)
    )


def test_ensure_resource_stopped_waits_until_stopped(
    monkeypatch: pytest.MonkeyPatch, pm: MagicMock
) -> None:
    _fake_clock(monkeypatch, 1.0)
    pm.get_status.side_effect = [
        {"status": "running"},
        RuntimeError("transient"),
        {"status": "running"},
        {"status": "stopped"},
    ]
    svc._ensure_resource_stopped("pve1", 100, "qemu")
    pm.control.assert_called_once_with("pve1", 100, "qemu", "stop")


def test_ensure_resource_stopped_times_out(
    monkeypatch: pytest.MonkeyPatch, pm: MagicMock
) -> None:
    _fake_clock(monkeypatch, 10.0)
    pm.get_status.return_value = {"status": "running"}
    with pytest.raises(ProxmoxError):
        svc._ensure_resource_stopped("pve1", 100, "qemu", timeout_seconds=25)


# ── cleanup helpers ────────────────────────────────────────


def test_cleanup_failed_resource_qemu_survives_stop_error(
    monkeypatch: pytest.MonkeyPatch, pm: MagicMock
) -> None:
    def _stop_fails(*_a: Any, **_k: Any) -> None:
        raise ProxmoxError("still running")

    monkeypatch.setattr(svc, "_ensure_resource_stopped", _stop_fails)
    assert svc.cleanup_failed_resource("pve1", 101, "qemu") is True
    pm.delete_resource.assert_called_once_with(
        "pve1", 101, "qemu", purge=1, **{"destroy-unreferenced-disks": 1}
    )


def test_cleanup_failed_resource_reports_delete_failure(
    pm: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    # 刪不掉要回 False 告訴呼叫端，並且留下帶例外內容的 ERROR，
    # 不能只記一筆看不出原因的日誌
    pm.delete_resource.side_effect = RuntimeError("locked")
    with caplog.at_level(logging.ERROR, logger=svc.__name__):
        assert svc.cleanup_failed_resource("pve1", 102, "lxc") is False
    pm.delete_resource.assert_called_once_with("pve1", 102, "lxc", purge=1)
    records = [
        r
        for r in caplog.records
        if "Failed to clean up partially provisioned" in r.getMessage()
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is not None
    assert "locked" in str(records[0].exc_info[1])


def test_cleanup_failed_qemu_clears_gpu_usage_cache(
    monkeypatch: pytest.MonkeyPatch, pm: MagicMock
) -> None:
    """半成品剛掛上顯卡就失敗、刪掉之後，用量快取還留著它的 hostpci；
    下一台的名額檢查會看到一張已經不存在的卡。"""
    invalidations: list[str] = []
    monkeypatch.setattr(
        svc,
        "gpu_service",
        SimpleNamespace(invalidate_caches=lambda: invalidations.append("gpu")),
    )

    assert svc.cleanup_failed_resource("pve1", 101, "qemu") is True

    assert invalidations == ["gpu"]


def test_cleanup_failed_lxc_does_not_clear_gpu_usage_cache(
    monkeypatch: pytest.MonkeyPatch, pm: MagicMock
) -> None:
    invalidations: list[str] = []
    monkeypatch.setattr(
        svc,
        "gpu_service",
        SimpleNamespace(invalidate_caches=lambda: invalidations.append("gpu")),
    )

    assert svc.cleanup_failed_resource("pve1", 102, "lxc") is True

    assert invalidations == []


def test_build_gpu_hostpci_clears_cache_before_reading_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """檢查前先清快取：別台剛掛上的卡不會被這次的檢查讀成掛卡前的用量。"""
    order: list[str] = []

    def get_gpu_mapping(mapping_id: str, *, node: str | None = None):
        order.append("read")
        return _gpu_detail(available=1)

    monkeypatch.setattr(
        svc,
        "gpu_service",
        SimpleNamespace(
            is_valid_mapping_id=lambda _m: True,
            get_gpu_mapping=get_gpu_mapping,
            invalidate_caches=lambda: order.append("invalidate"),
        ),
    )

    assert svc._build_gpu_hostpci("gpu0", None) == "mapping=gpu0"

    assert order == ["invalidate", "read"]


def test_cleanup_provisioned_resource_looks_up_node(
    monkeypatch: pytest.MonkeyPatch, pm: MagicMock
) -> None:
    pm.find_resource.return_value = {"node": "pve3", "type": "lxc"}
    calls: list[tuple] = []
    monkeypatch.setattr(svc, "cleanup_failed_resource", lambda *a: calls.append(a))
    svc.cleanup_provisioned_resource(103)
    assert calls == [("pve3", 103, "lxc")]


def test_rollback_created_resource_ignores_rule_delete_errors(
    monkeypatch: pytest.MonkeyPatch, fw: MagicMock
) -> None:
    # A rule without "pos" sorts as 0 and is skipped.
    fw.get_vm_firewall_rules.return_value = [{"pos": 0}, {}, {"pos": 2}]
    fw.delete_rule_by_pos.side_effect = RuntimeError("rule gone")
    cleaned: list[tuple] = []
    monkeypatch.setattr(svc, "cleanup_failed_resource", lambda *a: cleaned.append(a))
    svc._rollback_created_resource("pve1", 104, "qemu")
    assert [c.args[3] for c in fw.delete_rule_by_pos.call_args_list] == [2, 0]
    assert cleaned == [("pve1", 104, "qemu")]


def test_release_ip_after_failure_attempts_release_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ipm = MagicMock()
    ipm.release_ip.side_effect = RuntimeError("db gone")
    monkeypatch.setattr(svc, "ip_management_service", ipm)

    class _Session:
        def __init__(self, _bind: Any) -> None:
            pass

        def __enter__(self) -> _Session:
            return self

        def __exit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr(svc, "Session", _Session)
    svc._release_ip_after_failure(None, 105, "key", label="VM")
    ipm.release_ip.assert_called_once()


def test_release_ip_after_failure_logs_error_and_leaves_ip_to_reconciliation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ipm = MagicMock()
    ipm.release_ip.side_effect = RuntimeError("db gone")
    monkeypatch.setattr(svc, "ip_management_service", ipm)
    left: list[int] = []
    monkeypatch.setattr(
        svc, "leave_ip_to_reconciliation", lambda vmid, **_: left.append(vmid)
    )

    class _Session:
        def __init__(self, _bind: Any) -> None:
            pass

        def __enter__(self) -> _Session:
            return self

        def __exit__(self, *_exc: Any) -> None:
            return None

    monkeypatch.setattr(svc, "Session", _Session)
    with caplog.at_level(logging.ERROR, logger=svc.__name__):
        svc._release_ip_after_failure(None, 105, "key", label="VM")

    records = [
        r for r in caplog.records if "Failed to release IP" in r.getMessage()
    ]
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].exc_info is not None
    assert records[0].exc_info[1] is not None
    assert "db gone" in str(records[0].exc_info[1])
    assert left == [105]


def test_undo_failed_creation_keeps_ip_when_gone_check_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 確認 PVE 上有沒有機器時出錯（例如連不上 PVE），要回 False 把 IP 留給
    # 對帳，不讓這個例外蓋掉建機失敗的原因
    monkeypatch.setattr(
        svc.operation_lease_service, "has_unresolved_tasks", lambda: False
    )

    def _boom(*_a: Any, **_k: Any) -> bool:
        raise RuntimeError("PVE unreachable")

    monkeypatch.setattr(svc, "_creation_left_nothing", _boom)
    assert (
        svc.undo_failed_creation(
            "pve1", 106, "qemu", name="vm-x", created=False
        )
        is False
    )


# ── GPU hostpci ────────────────────────────────────────────


def test_build_gpu_hostpci_rejects_exhausted_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_gpu(monkeypatch, lambda _m: _gpu_detail(available=0))
    with pytest.raises(ProxmoxError):
        svc._build_gpu_hostpci("gpu0", None)


def test_build_gpu_hostpci_wraps_lookup_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(_m: str) -> Any:
        raise RuntimeError("PVE unreachable")

    _patch_gpu(monkeypatch, _boom)
    with pytest.raises(ProxmoxError):
        svc._build_gpu_hostpci("gpu0", None)


@pytest.mark.parametrize(
    ("machine", "expected"),
    [
        ("q35", "mapping=gpu0,pcie=1"),
        ("pc-q35-9.0+pve1", "mapping=gpu0,pcie=1"),
        ("type=q35,viommu=virtio", "mapping=gpu0,pcie=1"),
        ("viommu=intel,type=pc-q35-8.1", "mapping=gpu0,pcie=1"),
        # PCIe 只有 q35 機型能用：i440fx 帶了 pcie=1 會開不了機
        ("pc-i440fx-9.0", "mapping=gpu0"),
        ("pc", "mapping=gpu0"),
        ("viommu=virtio", "mapping=gpu0"),
        (None, "mapping=gpu0"),
    ],
)
def test_gpu_hostpci_for_vm_enables_pcie_only_on_q35(
    monkeypatch: pytest.MonkeyPatch,
    pm: MagicMock,
    machine: str | None,
    expected: str,
) -> None:
    _patch_gpu(monkeypatch, lambda _m: _gpu_detail())
    pm.get_config.return_value = {"machine": machine} if machine else {}

    assert svc.build_gpu_hostpci_for_vm("pve1", 900, "gpu0", None) == expected
    pm.get_config.assert_called_once_with("pve1", 900, "qemu")


def test_gpu_hostpci_for_vm_keeps_vgpu_profile_with_pcie(
    monkeypatch: pytest.MonkeyPatch, pm: MagicMock
) -> None:
    profile = GPUProfileOption(
        mdev_type="nvidia-1436", name="NVIDIA H200-4C", vram_mb=4096, creatable=True
    )
    _patch_gpu(
        monkeypatch,
        lambda _m: _gpu_detail(
            profiles=[profile], mdev_status="mdev", has_mdev=True
        ),
    )
    _patch_gpu_quota(monkeypatch, remaining={"pve1": 1})
    pm.get_config.return_value = {"machine": "pc-q35-9.0+pve1"}

    assert (
        svc.build_gpu_hostpci_for_vm("pve1", 900, "gpu0", "nvidia-1436")
        == "mapping=gpu0,mdev=nvidia-1436,pcie=1"
    )


def test_build_gpu_hostpci_vgpu_success_uses_profile_aware_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # vGPU 卡要走 free_slots_by_node 的規格別名額檢查（含排除申請單自己），
    # 不能落回 available_count 減預留的直通卡路徑
    profiles = [
        GPUProfileOption(
            mdev_type="nvidia-1436", name="NVIDIA H200-4C", vram_mb=4096,
            creatable=True,
        ),
        GPUProfileOption(
            mdev_type="nvidia-4096", name="NVIDIA H200-8C", vram_mb=8192,
            creatable=True,
        ),
        GPUProfileOption(
            mdev_type="nvidia-512", name="NVIDIA H200-1C", vram_mb=1024,
            creatable=False,
        ),
    ]
    _patch_gpu(
        monkeypatch,
        lambda _m: _gpu_detail(
            profiles=profiles, mdev_status="mdev", has_mdev=True
        ),
    )
    calls = _patch_gpu_quota(monkeypatch, remaining={"pve1": 1})
    reserved: list[tuple] = []
    monkeypatch.setattr(
        svc.gpu_assignment_service,
        "reserved_total",
        lambda mapping_id, **kwargs: reserved.append((mapping_id, kwargs)) or 0,
    )
    request_id = uuid.uuid4()

    hostpci = svc._build_gpu_hostpci(
        "gpu0",
        None,
        node="pve1",
        vm_request_id=request_id,
        occupied_until=datetime(2026, 12, 31, tzinfo=UTC),
    )

    # 未指定規格時自動配最小的可建規格，建不了的 1C 不會被選到
    assert hostpci == "mapping=gpu0,mdev=nvidia-1436"
    assert len(calls) == 1
    assert calls[0]["mapping_id"] == "gpu0"
    assert calls[0]["node"] == "pve1"
    assert calls[0]["vmid"] == -1
    assert calls[0]["exclude_vm_request_id"] == request_id
    assert calls[0]["requested"] == [
        svc.gpu_assignment_service.GpuSpec("gpu0", "nvidia-1436")
    ]
    assert calls[0]["fresh_usage"] is True
    assert len(calls[0]["window"]) == 2
    assert reserved == []


def test_build_gpu_hostpci_vgpu_rejects_when_no_free_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = GPUProfileOption(
        mdev_type="nvidia-1436", name="NVIDIA H200-4C", vram_mb=4096, creatable=True
    )
    _patch_gpu(
        monkeypatch,
        lambda _m: _gpu_detail(
            profiles=[profile], mdev_status="mdev", has_mdev=True
        ),
    )
    _patch_gpu_quota(monkeypatch, remaining={"pve1": -1})

    with pytest.raises(ProxmoxError):
        svc._build_gpu_hostpci("gpu0", "nvidia-1436", node="pve1")


def test_gpu_hostpci_for_vm_fails_when_machine_type_unreadable(
    monkeypatch: pytest.MonkeyPatch, pm: MagicMock
) -> None:
    # 讀不到機型就不知道能不能開 PCIe：讓建機失敗，不可猜一個值繼續
    _patch_gpu(monkeypatch, lambda _m: _gpu_detail())
    pm.get_config.side_effect = RuntimeError("PVE unreachable")

    with pytest.raises(RuntimeError, match="PVE unreachable"):
        svc.build_gpu_hostpci_for_vm("pve1", 900, "gpu0", None)


# ── _select_request_placement ──────────────────────────────


def _placement(node: str | None, feasible: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        node=node, strategy="balanced", plan=SimpleNamespace(feasible=feasible)
    )


@pytest.fixture
def placement_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    env = SimpleNamespace(
        gpu_nodes=["pve1"],
        template_nodes=None,
        pinned_plan_feasible=True,
        fallback=_placement(None, feasible=False),
        selection=_placement("pve1"),
        overlapping=[],
    )
    _patch_gpu(
        monkeypatch,
        lambda _m: SimpleNamespace(
            maps=[SimpleNamespace(node=n) for n in env.gpu_nodes]
        ),
    )
    monkeypatch.setattr(
        svc,
        "placement_support",
        SimpleNamespace(
            allowed_template_nodes_for_request=lambda _r: env.template_nodes,
            load_cluster_state=lambda: ([], []),
            build_live_node_capacities=lambda **_: [
                SimpleNamespace(node="pve1"),
                SimpleNamespace(node="pve2"),
            ],
        ),
    )
    monkeypatch.setattr(
        svc,
        "placement_advisor",
        SimpleNamespace(decide_resource_type=lambda _r: ("vm", "rule")),
    )
    monkeypatch.setattr(
        svc,
        "vm_request_placement_service",
        SimpleNamespace(
            get_overcommit_ratios=lambda _s: (1.0, 1.0),
            get_memory_overcommit_ratio=lambda _s: 1.0,
            get_node_priorities=lambda _s: {},
            build_plan=lambda **_: SimpleNamespace(feasible=env.pinned_plan_feasible),
            CurrentPlacementSelection=SimpleNamespace,
            select_reserved_target_node=lambda **_: env.fallback,
            select_current_target_node=lambda **_: env.selection,
        ),
    )
    monkeypatch.setattr(
        svc,
        "vm_request_repo",
        SimpleNamespace(
            get_approved_vm_requests_overlapping_window=lambda **_: env.overlapping
        ),
    )
    return env


def _placement_request_row(**overrides: Any) -> SimpleNamespace:
    row = SimpleNamespace(
        id=uuid.uuid4(),
        gpu_mapping_id="gpu0",
        desired_node=None,
        assigned_node=None,
        start_at=None,
        end_at=None,
        ostemplate=None,
        template_id=9000,
    )
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


def _select(row: SimpleNamespace) -> Any:
    return svc._select_request_placement(
        session=MagicMock(),
        db_request=row,
        placement_request=object(),
        placement_strategy="balanced",
    )


def test_pinned_node_incompatible_with_gpu(placement_env: SimpleNamespace) -> None:
    with pytest.raises(ProxmoxError, match="Pinned node"):
        _select(_placement_request_row(desired_node="pve2"))


def test_pinned_infeasible_fallback_not_gpu_compatible(
    placement_env: SimpleNamespace,
) -> None:
    placement_env.pinned_plan_feasible = False
    placement_env.fallback = _placement("pve3")
    row = _placement_request_row(
        desired_node="pve1",
        start_at=datetime(2026, 10, 1, tzinfo=UTC),
        end_at=datetime(2026, 10, 2, tzinfo=UTC),
    )
    placement_env.overlapping = [SimpleNamespace(id=row.id), SimpleNamespace(id=1)]
    with pytest.raises(ProxmoxError, match="GPU-compatible"):
        _select(row)


def test_pinned_infeasible_fallback_outside_template_whitelist(
    placement_env: SimpleNamespace,
) -> None:
    # 不帶 GPU 限制，否則 pinned 節點會先被 GPU 相容性檢查擋下，
    # 測不到 fallback 節點不在範本白名單的分支
    placement_env.template_nodes = {"pve1"}
    placement_env.pinned_plan_feasible = False
    placement_env.fallback = _placement("pve3")
    with pytest.raises(ProxmoxError, match="pve3"):
        _select(
            _placement_request_row(
                desired_node="pve1", gpu_mapping_id=None, ostemplate="local:vz"
            )
        )


def test_pinned_infeasible_without_fallback_returns_pinned(
    placement_env: SimpleNamespace,
) -> None:
    placement_env.pinned_plan_feasible = False
    result = _select(_placement_request_row(desired_node="pve1"))
    assert result.node == "pve1"
    assert result.plan.feasible is False


def test_auto_selection_incompatible_with_gpu(
    placement_env: SimpleNamespace,
) -> None:
    placement_env.selection = _placement("pve2")
    with pytest.raises(ProxmoxError, match="Selected node"):
        _select(_placement_request_row())


def test_auto_selection_outside_template_whitelist(
    placement_env: SimpleNamespace,
) -> None:
    placement_env.template_nodes = set()
    with pytest.raises(ProxmoxError):
        _select(_placement_request_row(template_id=None))


def test_auto_selection_returned(placement_env: SimpleNamespace) -> None:
    placement_env.gpu_nodes = []
    placement_env.template_nodes = {"pve1"}
    assert _select(_placement_request_row(gpu_mapping_id=None)) is (
        placement_env.selection
    )


# ── _resolve_managed_storage ───────────────────────────────


def test_resolve_managed_storage_without_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        svc,
        "vm_request_placement_service",
        SimpleNamespace(select_best_storage_name=lambda **_: None),
    )
    with pytest.raises(
        svc._NoSuitableStorageError, match="No enabled managed storage"
    ):
        svc._resolve_managed_storage(
            session=MagicMock(),
            node="pve1",
            resource_type="vm",
            requested_storage=None,
            disk_gb=20,
            required_content="images",
        )


def _patch_storage_resolution(
    monkeypatch: pytest.MonkeyPatch,
    *,
    preferred: str,
    resolved: str,
    has_managed: bool,
) -> None:
    monkeypatch.setattr(
        svc,
        "vm_request_placement_service",
        SimpleNamespace(select_best_storage_name=lambda **_: preferred),
    )
    monkeypatch.setattr(
        svc,
        "proxmox_service",
        SimpleNamespace(resolve_target_storage=lambda *_a, **_k: resolved),
    )
    monkeypatch.setattr(
        svc,
        "placement_support",
        SimpleNamespace(
            build_storage_pool_state=lambda **_: ({}, has_managed)
        ),
    )


def test_resolve_managed_storage_refuses_fallback_when_managed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 挑好的受管儲存區此刻在 PVE 上不可用，resolve 退回第一個相容的（停用的
    # local）也不接受：有受管紀錄時不同就失敗
    _patch_storage_resolution(
        monkeypatch, preferred="ceph-vm", resolved="local", has_managed=True
    )
    with pytest.raises(
        svc._NoSuitableStorageError, match="Managed storage ceph-vm is unavailable"
    ):
        svc._resolve_managed_storage(
            session=MagicMock(),
            node="pve1",
            resource_type="vm",
            requested_storage="ceph-vm",
            disk_gb=20,
            required_content="images",
        )


def test_resolve_managed_storage_keeps_pve_fallback_without_managed_records(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_storage_resolution(
        monkeypatch, preferred="ceph-vm", resolved="local", has_managed=False
    )
    assert (
        svc._resolve_managed_storage(
            session=MagicMock(),
            node="pve1",
            resource_type="vm",
            requested_storage="ceph-vm",
            disk_gb=20,
            required_content="images",
        )
        == "local"
    )


def test_resolve_managed_storage_accepts_the_preferred_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_storage_resolution(
        monkeypatch, preferred="ceph-vm", resolved="ceph-vm", has_managed=True
    )
    assert (
        svc._resolve_managed_storage(
            session=MagicMock(),
            node="pve1",
            resource_type="vm",
            requested_storage="ceph-vm",
            disk_gb=20,
            required_content="images",
        )
        == "ceph-vm"
    )


# ── _cross_node_template_storage ───────────────────────────


def _patch_cross_node(
    monkeypatch: pytest.MonkeyPatch, *, has_managed: bool
) -> None:
    monkeypatch.setattr(
        svc,
        "placement_support",
        SimpleNamespace(
            build_storage_pool_state=lambda **_: ({}, has_managed)
        ),
    )


def test_cross_node_storage_returns_none_when_no_shared_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_cross_node(monkeypatch, has_managed=True)

    def _no_shared(**_kwargs: Any) -> str:
        raise svc._NoSuitableStorageError("No enabled managed storage is available")

    monkeypatch.setattr(svc, "_resolve_managed_storage", _no_shared)
    assert (
        svc._cross_node_template_storage(
            session=MagicMock(),
            template_node="pve1",
            target_node="pve2",
            resource_type="vm",
            requested_storage=None,
            disk_gb=20,
            required_content="images",
        )
        is None
    )


def test_cross_node_storage_propagates_read_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # PVE 逾時或資料庫錯誤不是「沒有共享儲存」：往上拋，讓建置失敗後重試，
    # 不要把機器默默建在範本節點
    _patch_cross_node(monkeypatch, has_managed=True)

    def _timeout(**_kwargs: Any) -> str:
        raise RuntimeError("PVE storage query timed out")

    monkeypatch.setattr(svc, "_resolve_managed_storage", _timeout)
    with pytest.raises(RuntimeError, match="timed out"):
        svc._cross_node_template_storage(
            session=MagicMock(),
            template_node="pve1",
            target_node="pve2",
            resource_type="vm",
            requested_storage=None,
            disk_gb=20,
            required_content="images",
        )


def test_cross_node_storage_returns_none_on_bad_request_from_pve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_cross_node(monkeypatch, has_managed=True)

    def _no_storage(**_kwargs: Any) -> str:
        raise BadRequestError("No enabled Proxmox storage is available")

    monkeypatch.setattr(svc, "_resolve_managed_storage", _no_storage)
    assert (
        svc._cross_node_template_storage(
            session=MagicMock(),
            template_node="pve1",
            target_node="pve2",
            resource_type="vm",
            requested_storage=None,
            disk_gb=20,
            required_content="images",
        )
        is None
    )


def test_cross_node_storage_propagates_plain_proxmox_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 連線不可用等一般 ProxmoxError 不是「沒有共享儲存」：受管挑選拋出
    # 一般 ProxmoxError 時要往上拋，不要以 INFO 記成沒有共享儲存就退回範本節點
    _patch_cross_node(monkeypatch, has_managed=True)

    def _unavailable(**_kwargs: Any) -> str:
        raise ProxmoxError("unavailable")

    monkeypatch.setattr(svc, "_resolve_managed_storage", _unavailable)
    with pytest.raises(ProxmoxError, match="unavailable"):
        svc._cross_node_template_storage(
            session=MagicMock(),
            template_node="pve1",
            target_node="pve2",
            resource_type="vm",
            requested_storage=None,
            disk_gb=20,
            required_content="images",
        )


def test_cross_node_storage_propagates_list_node_storages_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 沒有受管紀錄時直接問 PVE；list_node_storages 因連線不可用拋出
    # ProxmoxError 時要往上拋，不要當成沒有共享儲存退回範本節點
    _patch_cross_node(monkeypatch, has_managed=False)

    def _unavailable(_node: str) -> list[dict]:
        raise ProxmoxError("unavailable")

    monkeypatch.setattr(
        svc,
        "proxmox_service",
        SimpleNamespace(list_node_storages=_unavailable),
    )
    with pytest.raises(ProxmoxError, match="unavailable"):
        svc._cross_node_template_storage(
            session=MagicMock(),
            template_node="pve1",
            target_node="pve2",
            resource_type="vm",
            requested_storage=None,
            disk_gb=20,
            required_content="images",
        )


# ── _open_lxc_ssh_login ────────────────────────────────────


def test_open_lxc_ssh_login_success_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        clone_service, "inject_lxc_platform_key", lambda *a: calls.append(a)
    )
    svc._open_lxc_ssh_login("pve1", 200, "ssh-ed25519 KEY")
    assert calls == [("pve1", 200, "ssh-ed25519 KEY")]

    def _boom(*_a: Any) -> None:
        raise RuntimeError("pct exec failed")

    monkeypatch.setattr(clone_service, "inject_lxc_platform_key", _boom)
    svc._open_lxc_ssh_login("pve1", 200, "ssh-ed25519 KEY")


@pytest.mark.parametrize(
    ("balloon", "memory", "expected"),
    [
        # 範本 balloon 高於新 memory 時降到新 memory，同一筆寫入才不會被 PVE 拒絕
        ("4096", 2048, {"balloon": 2048}),
        (8192, 2048, {"balloon": 2048}),
        # balloon 不高於新 memory 時不動它
        ("1024", 2048, {}),
        (2048, 2048, {}),
        # 沒設 balloon 或讀不到數字時不寫這個鍵
        (None, 2048, {}),
        ("not-a-number", 2048, {}),
        # 沒給新 memory 時不查、不寫
        ("4096", None, {}),
    ],
)
def test_balloon_update_for_memory(
    pm: MagicMock, balloon: Any, memory: int | None, expected: dict[str, int]
) -> None:
    pm.get_config.return_value = {"balloon": balloon} if balloon is not None else {}
    assert svc.balloon_update_for_memory("pve1", 500, memory) == expected


# ── create_lxc / create_vm ─────────────────────────────────


def test_create_lxc_with_dns_and_guest_os(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    opened: list[tuple] = []
    monkeypatch.setattr(svc, "_open_lxc_ssh_login", lambda *a: opened.append(a))
    session = _FakeSession()
    commits_before_create: list[int] = []

    def fake_create_lxc(*_args: object, **_kwargs: object) -> str:
        commits_before_create.append(session.commits)
        return "UPID:lxc"

    stack.pm.create_lxc.side_effect = fake_create_lxc
    data = LXCCreateRequest(
        hostname="ct-one",
        ostemplate="local:vztmpl/debian.tar.zst",
        password="Secret123",
        environment_type="personal",
    )

    response = svc.create_lxc(session=session, lxc_data=data, user_id=uuid.uuid4())

    assert response.vmid == 500
    assert stack.pm.create_lxc.call_args.kwargs["nameserver"] == "1.1.1.1"
    created = stack.repo.create_resource.call_args.kwargs
    assert created["vmid"] == 500
    assert opened == [(stack.pm.pick_target_node.return_value, 500, "ssh-ed25519 AAAA")]
    # VMID 與 IP 在送出建立之前就已提交，不會握著列鎖等 PVE；第二次是資源紀錄
    assert commits_before_create == [1]
    assert session.commits == 2


def test_create_lxc_always_builds_unprivileged(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    # 請求帶 unprivileged=False（例如舊資料列或直接呼叫 API）也不照做：
    # 送給 PVE 的永遠是 1
    monkeypatch.setattr(svc, "_open_lxc_ssh_login", lambda *a: None)
    stack.pm.create_lxc.return_value = "UPID:lxc"
    data = LXCCreateRequest(
        hostname="ct-priv",
        ostemplate="local:vztmpl/debian.tar.zst",
        password="Secret123",
        environment_type="personal",
        unprivileged=False,
    )
    svc.create_lxc(session=_FakeSession(), lxc_data=data, user_id=uuid.uuid4())
    assert stack.pm.create_lxc.call_args.kwargs["unprivileged"] == 1


def test_create_vm_with_gpu_and_guest_os(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    _patch_gpu(monkeypatch, lambda _m: _gpu_detail())
    session = _FakeSession()
    commits_before_clone: list[int] = []

    def fake_clone(*_args: object, **_kwargs: object) -> str:
        commits_before_clone.append(session.commits)
        return "UPID:clone"

    stack.pm.clone_vm.side_effect = fake_clone
    # 只有克隆出來的那台回 q35：讀錯機器（例如範本 9000）就不會帶 pcie
    stack.pm.get_config.side_effect = lambda node, vmid, *_a, **_k: (
        {"machine": "pc-q35-9.0+pve1"} if (node, vmid) == ("pve1", 500) else {}
    )
    vm_data = SimpleNamespace(
        hostname="vm-one",
        template_id=9000,
        username="student",
        password="Str0ng!Pass",
        cores=2,
        memory=2048,
        disk_size=None,
        storage="local-lvm",
        environment_type="personal",
        os_info=None,
        expiry_date=None,
        start=True,
        gpu_mapping_id="gpu0",
        gpu_mdev_profile=None,
    )

    response = svc.create_vm(session=session, vm_data=vm_data, user_id=uuid.uuid4())

    assert response.vmid == 500
    updates = stack.pm.update_config.call_args.kwargs
    assert updates["hostpci0"] == "mapping=gpu0,pcie=1"
    assert updates["ciuser"] == "student"
    assert updates["nameserver"] == "1.1.1.1"
    # VMID 與 IP 在送出複製之前就已提交，不會握著列鎖等 PVE；第二次是資源紀錄
    assert commits_before_clone == [1]
    assert session.commits == 2


def test_create_vm_clamps_balloon_above_new_memory(
    stack: SimpleNamespace,
) -> None:
    # 範本 balloon 高於新 memory 時，和 memory 放在同一筆設定裡降下來
    stack.pm.get_config.return_value = {"balloon": "4096"}
    stack.pm.clone_vm.return_value = "UPID:clone"
    vm_data = SimpleNamespace(
        hostname="vm-balloon",
        template_id=9000,
        username=None,
        password="Str0ng!Pass",
        cores=2,
        memory=2048,
        disk_size=None,
        storage="local-lvm",
        environment_type="personal",
        os_info=None,
        expiry_date=None,
        start=False,
    )
    svc.create_vm(session=_FakeSession(), vm_data=vm_data, user_id=uuid.uuid4())
    updates = stack.pm.update_config.call_args.kwargs
    assert updates["memory"] == 2048
    assert updates["balloon"] == 2048


def test_create_vm_rolls_back_after_config_failure(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    rolled: list[tuple] = []
    released: list[tuple] = []
    monkeypatch.setattr(svc, "_rollback_created_resource", lambda *a: rolled.append(a))
    monkeypatch.setattr(
        svc,
        "_release_ip_after_failure",
        lambda bind, vmid, key, *, label: released.append((vmid, label)),
    )
    stack.pm.update_config.side_effect = RuntimeError("config locked")
    vm_data = SimpleNamespace(
        hostname="vm-two",
        template_id=9000,
        username=None,
        password="Str0ng!Pass",
        cores=2,
        memory=2048,
        disk_size=None,
        storage="local-lvm",
        environment_type="personal",
        os_info=None,
        expiry_date=None,
        start=False,
    )
    session = _FakeSession()

    with pytest.raises(ProxmoxError, match="Failed to create VM"):
        svc.create_vm(session=session, vm_data=vm_data, user_id=uuid.uuid4())

    assert rolled == [("pve1", 500, "qemu")]
    assert released == [(500, "VM")]
    assert session.rollbacks == 1


def _patch_clone_failure(
    monkeypatch: pytest.MonkeyPatch,
    stack: SimpleNamespace,
    *,
    left_nothing: bool,
) -> SimpleNamespace:
    """clone 失敗的共用替身：created 仍是 False，不直接回滾，
    是否釋放 IP 由 undo_failed_creation 問 PVE 確認的結果決定。"""
    seen: dict[str, Any] = {"undo_calls": []}
    rolled: list[tuple] = []
    released: list[tuple] = []
    monkeypatch.setattr(svc, "_rollback_created_resource", lambda *a: rolled.append(a))
    monkeypatch.setattr(
        svc,
        "_release_ip_after_failure",
        lambda bind, vmid, key, *, label: released.append((vmid, label)),
    )
    monkeypatch.setattr(
        svc.operation_lease_service, "has_unresolved_tasks", lambda: False
    )
    monkeypatch.setattr(
        svc, "_creation_left_nothing", lambda *a, **k: left_nothing
    )
    real_undo = svc.undo_failed_creation

    def _undo(*args: Any, **kwargs: Any) -> bool:
        seen["undo_calls"].append((args, kwargs))
        return real_undo(*args, **kwargs)

    monkeypatch.setattr(svc, "undo_failed_creation", _undo)
    stack.pm.clone_vm.side_effect = TimeoutError("clone timed out")
    seen["rolled"] = rolled
    seen["released"] = released
    return seen


def _clone_failure_vm_data() -> SimpleNamespace:
    return SimpleNamespace(
        hostname="vm-clone-timeout",
        template_id=9000,
        username=None,
        password="Str0ng!Pass",
        cores=2,
        memory=2048,
        disk_size=None,
        storage="local-lvm",
        environment_type="personal",
        os_info=None,
        expiry_date=None,
        start=False,
    )


def test_create_vm_clone_failure_keeps_ip_when_leftover_may_exist(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    seen = _patch_clone_failure(monkeypatch, stack, left_nothing=False)

    with pytest.raises(ProxmoxError, match="Failed to create VM"):
        svc.create_vm(
            session=_FakeSession(),
            vm_data=_clone_failure_vm_data(),
            user_id=uuid.uuid4(),
        )

    assert len(seen["undo_calls"]) == 1
    assert seen["undo_calls"][0][1]["created"] is False
    assert seen["rolled"] == []
    assert seen["released"] == []


def test_create_vm_clone_failure_releases_ip_when_nothing_left(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    seen = _patch_clone_failure(monkeypatch, stack, left_nothing=True)

    with pytest.raises(ProxmoxError, match="Failed to create VM"):
        svc.create_vm(
            session=_FakeSession(),
            vm_data=_clone_failure_vm_data(),
            user_id=uuid.uuid4(),
        )

    assert len(seen["undo_calls"]) == 1
    assert seen["undo_calls"][0][1]["created"] is False
    assert seen["rolled"] == []
    assert seen["released"] == [(500, "VM")]


def test_create_vm_initial_clone_and_cleanup_stay_leased(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    owners: list[object] = []

    def fake_clone(*_args: object, **_kwargs: object) -> str:
        owners.append(svc.operation_lease_service.current_owner())
        return "UPID:clone"

    stack.pm.clone_vm.side_effect = fake_clone
    stack.pm.update_config.side_effect = RuntimeError("config locked")
    monkeypatch.setattr(
        svc,
        "_rollback_created_resource",
        lambda *_args: owners.append(svc.operation_lease_service.current_owner()),
    )
    vm_data = SimpleNamespace(
        hostname="vm-lease",
        template_id=9000,
        username=None,
        password="Str0ng!Pass",
        cores=2,
        memory=2048,
        disk_size=None,
        storage="local-lvm",
        environment_type="personal",
        os_info=None,
        expiry_date=None,
        start=False,
    )

    with pytest.raises(ProxmoxError):
        svc.create_vm(session=_FakeSession(), vm_data=vm_data, user_id=uuid.uuid4())

    assert len(owners) == 2
    assert all(owner is not None for owner in owners)


def test_create_vm_writes_sockets_one(stack: SimpleNamespace) -> None:
    # clone 會沿用範本的 sockets，總 vCPU 是 sockets × cores；只寫 cores 會讓
    # 多 socket 範本開出好幾倍的 vCPU（M-508）
    stack.pm.clone_vm.return_value = "UPID:clone"
    vm_data = SimpleNamespace(
        hostname="vm-sockets",
        template_id=9000,
        username=None,
        password="Str0ng!Pass",
        cores=4,
        memory=4096,
        disk_size=None,
        storage="local-lvm",
        environment_type="personal",
        os_info=None,
        expiry_date=None,
        start=False,
    )
    svc.create_vm(session=_FakeSession(), vm_data=vm_data, user_id=uuid.uuid4())
    updates = stack.pm.update_config.call_args.kwargs
    assert updates["cores"] == 4
    assert updates["sockets"] == 1


def test_create_vm_keeps_ip_when_undo_reports_machine_left(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    # 回滾確認不了 PVE 上沒有機器時不能放 IP，否則下一台會拿到還在用的位址
    monkeypatch.setattr(svc, "undo_failed_creation", lambda *_a, **_k: False)
    released: list[tuple] = []
    monkeypatch.setattr(
        svc,
        "_release_ip_after_failure",
        lambda bind, vmid, key, *, label: released.append((vmid, label)),
    )
    stack.pm.update_config.side_effect = RuntimeError("config locked")
    vm_data = SimpleNamespace(
        hostname="vm-keep-ip",
        template_id=9000,
        username=None,
        password="Str0ng!Pass",
        cores=2,
        memory=2048,
        disk_size=None,
        storage="local-lvm",
        environment_type="personal",
        os_info=None,
        expiry_date=None,
        start=False,
    )
    with pytest.raises(ProxmoxError, match="Failed to create VM"):
        svc.create_vm(session=_FakeSession(), vm_data=vm_data, user_id=uuid.uuid4())
    assert released == []


# ── plan_provision ─────────────────────────────────────────


def _db_request(**overrides: Any) -> SimpleNamespace:
    row = SimpleNamespace(
        id=uuid.uuid4(),
        resource_type="vm",
        username="student",
        placement_strategy_used=None,
        hostname="host-a",
        cores=2,
        memory=2048,
        password=None,
        password_hash=None,
        request_kind="",
        start_at=None,
        end_at=None,
        user_id=uuid.uuid4(),
        environment_type="personal",
        os_info=None,
        expiry_date=None,
        storage="local-lvm",
        template_id=9000,
        rootfs_size=None,
        ostemplate=None,
        unprivileged=True,
        disk_size=30,
        gpu_mapping_id=None,
        gpu_mdev_profile=None,
    )
    for key, value in overrides.items():
        setattr(row, key, value)
    return row


@pytest.fixture
def plan_env(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> SimpleNamespace:
    env = SimpleNamespace(
        placement=_placement("pve2"),
        storages=[],
        # 兩個開關供測試明確指定：有沒有共享儲存、範本節點承不承接 GPU。
        # 不可留給真的查詢自己猜，否則結果只是「查不到」被吞掉後的預設值。
        cross_node_storage=None,
        template_node_accepts_gpu=True,
    )
    monkeypatch.setattr(svc, "allocate_free_vmid", lambda _s: 700)
    monkeypatch.setattr(
        svc,
        "vm_request_placement_service",
        SimpleNamespace(
            _to_placement_request=lambda _r: object(),
            DEFAULT_PLACEMENT_STRATEGY="priority_dominant_share",
        ),
    )
    monkeypatch.setattr(svc, "_select_request_placement", lambda **_: env.placement)
    # 跨節點共享儲存的查詢行為另有專屬測試；這裡由開關決定
    monkeypatch.setattr(
        svc, "_cross_node_template_storage", lambda **_: env.cross_node_storage
    )
    monkeypatch.setattr(
        svc,
        "_template_node_accepts_gpu",
        lambda _plan, _node: env.template_node_accepts_gpu,
    )

    def _storage(**kwargs: Any) -> str:
        env.storages.append(kwargs)
        return f"store-{kwargs['node']}"

    monkeypatch.setattr(svc, "_resolve_managed_storage", _storage)
    env.stack = stack
    return env


def test_plan_provision_rejects_infeasible_placement(
    plan_env: SimpleNamespace,
) -> None:
    plan_env.placement = _placement(None, feasible=False)
    with pytest.raises(ProxmoxError, match="No feasible placement"):
        svc.plan_provision(session=_FakeSession(), db_request=_db_request())


def test_plan_provision_vm_cross_node_with_shared_storage_and_quick_key(
    plan_env: SimpleNamespace,
) -> None:
    plan_env.cross_node_storage = "shared-store"
    practice = SimpleNamespace(session_id="sess-1", node_key="web")
    session = _FakeSession([practice])
    row = _db_request(
        request_kind="quick_template",
        placement_strategy_used="balanced",
        gpu_mapping_id="gpu0",
        gpu_mdev_profile="nvidia-1",
    )

    plan = svc.plan_provision(session=session, db_request=row)

    assert plan["vmid"] == 700
    assert plan["target_node"] == "pve2"
    assert plan["resource_type"] == "qemu"
    assert plan["ip_reservation_key"] == "quick:sess-1:web"
    assert plan["gpu_mapping_id"] == "gpu0"
    assert plan["gpu_mdev_profile"] == "nvidia-1"
    assert plan["target_storage"] == "shared-store"
    assert plan["fallback_storage"] == "store-pve1"
    assert plan["password_custom"] is False


def test_plan_provision_vm_no_shared_storage_falls_back_to_template_node(
    plan_env: SimpleNamespace,
) -> None:
    # 目標節點沒有共享儲存、範本節點能掛 GPU：直接在範本節點建，不送注定
    # 失敗的跨節點 clone
    plan_env.template_node_accepts_gpu = True
    row = _db_request(gpu_mapping_id="gpu0", gpu_mdev_profile="nvidia-1")

    plan = svc.plan_provision(session=_FakeSession(), db_request=row)

    assert plan["target_node"] == "pve1"
    assert plan["template_node"] == "pve1"
    assert plan["target_storage"] == "store-pve1"
    assert "fallback_storage" not in plan


def test_plan_provision_vm_no_shared_storage_stays_on_target_without_gpu(
    plan_env: SimpleNamespace,
) -> None:
    # 範本節點掛不上指定的 GPU：留在目標節點，讓跨節點 clone 失敗時明確
    # 回報 GPU 不相容，不改在範本節點建一台掛不上卡的機器
    plan_env.template_node_accepts_gpu = False
    row = _db_request(gpu_mapping_id="gpu0", gpu_mdev_profile="nvidia-1")

    plan = svc.plan_provision(session=_FakeSession(), db_request=row)

    assert plan["target_node"] == "pve2"
    assert plan["template_node"] == "pve1"
    assert plan["target_storage"] == "store-pve2"
    assert plan["fallback_storage"] == "store-pve1"


def test_plan_provision_lxc_cross_node_with_shared_storage(
    plan_env: SimpleNamespace,
) -> None:
    plan_env.cross_node_storage = "shared-store"
    template_row = SimpleNamespace(node="pve1", default_disk=12)
    row = _db_request(resource_type="lxc", template_id=8000)

    plan = svc.plan_provision(session=_FakeSession([template_row]), db_request=row)

    assert plan["lxc_clone"] is True
    assert plan["cross_node_clone"] is True
    assert plan["target_node"] == "pve2"
    assert plan["template_node"] == "pve1"
    assert plan["target_storage"] == "shared-store"
    assert plan["fallback_storage"] == "store-pve1"
    assert plan["template_disk_gb"] == 12


def test_plan_provision_lxc_template_clone(plan_env: SimpleNamespace) -> None:
    template_row = SimpleNamespace(node="pve3", default_disk=12)
    row = _db_request(resource_type="lxc", template_id=8000, username="Bad User")
    plan = svc.plan_provision(session=_FakeSession([template_row]), db_request=row)
    assert plan["lxc_clone"] is True
    assert plan["target_node"] == "pve3"
    assert plan["template_node"] == "pve3"
    assert plan["target_storage"] == "store-pve3"
    assert plan["rootfs_size"] == 8
    assert plan["template_disk_gb"] == 12


def test_plan_provision_lxc_template_not_registered(
    plan_env: SimpleNamespace,
) -> None:
    row = _db_request(resource_type="lxc", template_id=8001)
    with pytest.raises(ProxmoxError, match="not registered"):
        svc.plan_provision(session=_FakeSession([None]), db_request=row)


def test_plan_provision_lxc_ostemplate_missing_on_node(
    plan_env: SimpleNamespace,
) -> None:
    plan_env.stack.pm.get_lxc_template_node_map.return_value = {
        "local:vztmpl/other.tar.zst": {"pve1"}
    }
    row = _db_request(
        resource_type="lxc", template_id=None, ostemplate="local:vztmpl/deb.tar.zst"
    )
    with pytest.raises(ProxmoxError):
        svc.plan_provision(session=_FakeSession(), db_request=row)


def test_plan_provision_lxc_ostemplate(plan_env: SimpleNamespace) -> None:
    plan_env.stack.pm.get_lxc_template_node_map.return_value = {
        "local:vztmpl/deb.tar.zst": {"pve2"}
    }
    row = _db_request(
        resource_type="lxc",
        template_id=None,
        ostemplate="local:vztmpl/deb.tar.zst",
        rootfs_size=16,
        unprivileged=False,
    )
    plan = svc.plan_provision(session=_FakeSession(), db_request=row)
    assert plan["ostemplate"] == "local:vztmpl/deb.tar.zst"
    assert plan["rootfs_size"] == 16
    assert plan["unprivileged"] is False
    assert plan["target_storage"] == "store-pve2"


def test_plan_provision_vm_fallback_rejects_disabled_template_node(
    plan_env: SimpleNamespace,
) -> None:
    # 目標節點沒有共享儲存時要退回範本節點，範本節點被停用就不能退回（L-1349）
    plan_env.stack.pm.admin_disabled_node_names.return_value = {"pve1"}
    with pytest.raises(ProxmoxError, match="pve1"):
        svc.plan_provision(session=_FakeSession(), db_request=_db_request())


def test_plan_provision_lxc_template_clone_rejects_disabled_template_node(
    plan_env: SimpleNamespace,
) -> None:
    template_row = SimpleNamespace(node="pve3", default_disk=12)
    plan_env.stack.pm.admin_disabled_node_names.return_value = {"pve3"}
    row = _db_request(resource_type="lxc", template_id=8000)
    with pytest.raises(ProxmoxError, match="pve3"):
        svc.plan_provision(session=_FakeSession([template_row]), db_request=row)


# ── execute_provision ──────────────────────────────────────


def _lxc_plan(**overrides: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "vmid": 800,
        "target_node": "pve1",
        "resource_type": "lxc",
        "hostname": "ct-x",
        "cores": 1,
        "memory": 512,
        "start_immediately": True,
        "ssh_public_key": "ssh-ed25519 PLATFORM",
        "password": "Rand0mPass",
        "allocated_ip": "10.0.0.80",
        "net_cfg": dict(_NET_CFG),
        "ostemplate": "local:vztmpl/deb.tar.zst",
        "target_storage": "local-lvm",
        "rootfs_size": 8,
        "unprivileged": True,
    }
    plan.update(overrides)
    return plan


def _vm_plan(**overrides: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "vmid": 900,
        "target_node": "pve1",
        "template_node": "pve1",
        "template_id": 9000,
        "resource_type": "qemu",
        "hostname": "vm-x",
        "cores": 2,
        "memory": 2048,
        "start_immediately": True,
        "ssh_public_key": "ssh-ed25519 PLATFORM",
        "password": None,
        "password_hash": None,
        "username": "student",
        "allocated_ip": "10.0.0.90",
        "net_cfg": dict(_NET_CFG),
        "target_storage": "local-lvm",
        "disk_size": 40,
    }
    plan.update(overrides)
    return plan


def test_execute_provision_lxc_network_incomplete(stack: SimpleNamespace) -> None:
    with pytest.raises(ProxmoxError):
        svc.execute_provision(_lxc_plan(allocated_ip=None))
    stack.pm.create_lxc.assert_not_called()


def test_execute_provision_lxc_ostemplate_with_dns(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    monkeypatch.setattr(svc, "_open_lxc_ssh_login", lambda *a: None)
    plan = _lxc_plan()
    assert svc.execute_provision(plan) == (800, "pve1")
    config = stack.pm.create_lxc.call_args.kwargs
    assert config["nameserver"] == "1.1.1.1"
    assert config["password"] == "Rand0mPass"
    assert plan["login_password_applied"] is True


def test_execute_provision_lxc_always_builds_unprivileged(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    monkeypatch.setattr(svc, "_open_lxc_ssh_login", lambda *a: None)
    assert svc.execute_provision(_lxc_plan(unprivileged=False)) == (800, "pve1")
    assert stack.pm.create_lxc.call_args.kwargs["unprivileged"] == 1


def test_execute_provision_lxc_clone_with_dns(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    monkeypatch.setattr(clone_service, "clone_with_fallback", lambda **_: None)
    monkeypatch.setattr(clone_service, "set_lxc_root_password", lambda *a, **k: True)
    monkeypatch.setattr(clone_service, "inject_lxc_platform_key", lambda *a: None)
    plan = _lxc_plan(
        lxc_clone=True,
        template_node="pve2",
        template_id=8000,
        template_disk_gb=8,
    )
    assert svc.execute_provision(plan) == (800, "pve2")
    assert stack.pm.update_config.call_args.kwargs["nameserver"] == "1.1.1.1"
    assert plan["login_password_applied"] is True


def test_execute_provision_qemu_same_node_clone(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    clones: list[dict] = []
    monkeypatch.setattr(
        clone_service, "clone_with_fallback", lambda **kw: clones.append(kw)
    )
    _patch_gpu(monkeypatch, lambda _m: _gpu_detail())
    monkeypatch.setattr(svc, "template_disk_floor_gb", lambda _t: 20)
    monkeypatch.setattr(svc, "_clone_boot_disk_key", lambda _n, _v: "scsi0")
    plan = _vm_plan(password_hash="$6$salt$hash", gpu_mapping_id="gpu0")

    assert svc.execute_provision(plan) == (900, "pve1")

    assert clones[0]["node"] == "pve1"
    updates = stack.pm.update_config.call_args.kwargs
    assert updates["cipassword"] == "$6$salt$hash"
    assert updates["ciuser"] == "student"
    assert updates["hostpci0"] == "mapping=gpu0"
    assert updates["ipconfig0"] == "ip=10.0.0.90/24,gw=10.0.0.1"
    assert plan["login_password_applied"] is True
    stack.pm.resize_disk.assert_called_once_with("pve1", 900, "qemu", "scsi0", "40G")
    stack.pm.control.assert_called_once_with("pve1", 900, "qemu", "start")


def test_execute_provision_qemu_cross_node_clone(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    plan = _vm_plan(
        target_node="pve2",
        username=None,
        start_immediately=False,
        disk_size=None,
    )
    assert svc.execute_provision(plan) == (900, "pve2")
    assert stack.pm.clone_vm.call_args.kwargs["target"] == "pve2"
    updates = stack.pm.update_config.call_args.kwargs
    assert "cipassword" not in updates
    assert "ciuser" not in updates
    assert plan["login_password_applied"] is False


@pytest.mark.parametrize(
    ("known", "told"),
    [
        ({"applies_cloud_init": True}, True),
        ({"applies_cloud_init": False}, False),
        ({"applies_cloud_init": None}, None),
        ({}, None),
    ],
    ids=["has", "has-not", "unknown", "missing"],
)
def test_execute_provision_passes_on_whether_the_source_has_cloud_init(
    stack: SimpleNamespace, known: dict[str, Any], told: bool | None
) -> None:
    """執行時不查資料庫，計畫說什麼就是什麼；計畫沒寫不能當成有。"""
    svc.execute_provision(_vm_plan(target_node="pve2", disk_size=None, **known))
    stack.fw.setup_default_rules.assert_called_once_with(
        "pve2", 900, "qemu", applies_cloud_init=told
    )


def test_execute_provision_qemu_gpu_enables_pcie_on_q35_clone(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    _patch_gpu(monkeypatch, lambda _m: _gpu_detail())
    # 跨節點克隆後機器在 pve2：機型要讀那台的，讀成範本節點就不會帶 pcie
    stack.pm.get_config.side_effect = lambda node, vmid, *_a, **_k: (
        {"machine": "q35"} if (node, vmid) == ("pve2", 900) else {}
    )
    plan = _vm_plan(
        target_node="pve2",
        gpu_mapping_id="gpu0",
        start_immediately=False,
        disk_size=None,
    )

    assert svc.execute_provision(plan) == (900, "pve2")
    updates = stack.pm.update_config.call_args.kwargs
    assert updates["hostpci0"] == "mapping=gpu0,pcie=1"


def test_execute_provision_qemu_cross_node_falls_back_to_template_node(
    stack: SimpleNamespace,
) -> None:
    stack.pm.clone_vm.side_effect = [RuntimeError("cross-node failed"), "UPID"]
    plan = _vm_plan(
        target_node="pve2",
        fallback_storage="fallback-store",
        start_immediately=False,
        disk_size=None,
    )
    assert svc.execute_provision(plan) == (900, "pve1")
    second = stack.pm.clone_vm.call_args_list[1]
    assert second.args == ("pve1", 9000)
    assert second.kwargs["storage"] == "fallback-store"
    assert "target" not in second.kwargs


def test_execute_provision_qemu_cross_node_collision_raises_without_fallback(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    # PVE 回 VMID 已存在時不能用同一個 VMID 再 clone 一次，也不能清掉別人的機器
    monkeypatch.setattr(svc, "undo_failed_creation", lambda *_a, **_k: True)
    discarded: list[int] = []
    monkeypatch.setattr(svc, "discard_failed_attempt", lambda vmid: discarded.append(vmid))
    stack.pm.clone_vm.side_effect = ProxmoxError("VM 900 already exists")
    plan = _vm_plan(
        target_node="pve2",
        fallback_storage="fallback-store",
        start_immediately=False,
        disk_size=None,
    )
    with pytest.raises(ProxmoxError, match="already exists"):
        svc.execute_provision(plan)
    assert stack.pm.clone_vm.call_count == 1
    assert discarded == []


def test_execute_provision_qemu_cross_node_fallback_cleans_leftover_first(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    # 跨節點 clone 可能已在目標節點留下半成品，退回範本節點重來前要先清掉，
    # 否則同一個 VMID 會被 PVE 以已存在拒絕（M-243）
    events: list[str] = []

    def fake_clone(*_args: object, **_kwargs: object) -> str:
        events.append("clone")
        if len(events) == 1:
            raise RuntimeError("cross-node failed")
        return "UPID"

    stack.pm.clone_vm.side_effect = fake_clone
    monkeypatch.setattr(svc, "discard_failed_attempt", lambda _v: events.append("discard"))
    plan = _vm_plan(
        target_node="pve2",
        fallback_storage="fallback-store",
        start_immediately=False,
        disk_size=None,
    )
    assert svc.execute_provision(plan) == (900, "pve1")
    assert events == ["clone", "discard", "clone"]


def test_execute_provision_qemu_cross_node_fallback_rejects_disabled_template_node(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    # 跨節點 clone 失敗、要退回範本節點時，範本節點被停用就不能退回（L-1349）
    monkeypatch.setattr(svc, "undo_failed_creation", lambda *_a, **_k: True)
    discarded: list[int] = []
    monkeypatch.setattr(svc, "discard_failed_attempt", lambda vmid: discarded.append(vmid))
    stack.pm.admin_disabled_node_names.return_value = {"pve1"}
    stack.pm.clone_vm.side_effect = [RuntimeError("cross-node failed"), "UPID"]
    plan = _vm_plan(
        target_node="pve2",
        fallback_storage="fallback-store",
        start_immediately=False,
        disk_size=None,
    )
    with pytest.raises(ProxmoxError, match="pve1"):
        svc.execute_provision(plan)
    assert stack.pm.clone_vm.call_count == 1
    assert discarded == []


def test_execute_provision_writes_sockets_one(stack: SimpleNamespace) -> None:
    # clone 會沿用範本的 sockets，總 vCPU 是 sockets × cores；只寫 cores 會讓
    # 多 socket 範本開出好幾倍的 vCPU（M-508）
    plan = _vm_plan(target_node="pve2", start_immediately=False, disk_size=None)
    assert svc.execute_provision(plan) == (900, "pve2")
    updates = stack.pm.update_config.call_args.kwargs
    assert updates["cores"] == 2
    assert updates["sockets"] == 1


def test_execute_provision_clamps_balloon_above_new_memory(
    stack: SimpleNamespace,
) -> None:
    # 範本 balloon 高於新 memory 時，和 memory 放在同一筆設定裡降下來
    stack.pm.get_config.return_value = {"balloon": 4096}
    plan = _vm_plan(target_node="pve2", start_immediately=False, disk_size=None)
    assert svc.execute_provision(plan) == (900, "pve2")
    updates = stack.pm.update_config.call_args.kwargs
    assert updates["memory"] == 2048
    assert updates["balloon"] == 2048


def test_execute_provision_qemu_network_incomplete_rolls_back(
    monkeypatch: pytest.MonkeyPatch, stack: SimpleNamespace
) -> None:
    monkeypatch.setattr(clone_service, "clone_with_fallback", lambda **_: None)
    rolled: list[tuple] = []
    monkeypatch.setattr(svc, "_rollback_created_resource", lambda *a: rolled.append(a))
    with pytest.raises(ProxmoxError):
        svc.execute_provision(_vm_plan(net_cfg={}))
    assert rolled == [("pve1", 900, "qemu")]


# ── disk helpers / template helpers ────────────────────────


def test_clone_source_disk_gb_non_numeric_custom_image() -> None:
    node = SimpleNamespace(
        source_type="custom",
        source_template_id=None,
        resource_type="qemu",
        custom_image_ref="not-a-vmid",
        disk_gb=15,
    )
    assert svc.clone_source_disk_gb(MagicMock(), node) == 15


def test_resize_clone_disk_skips_when_template_is_larger(pm: MagicMock) -> None:
    pm.find_vm_template.return_value = {"node": "pve1", "maxdisk": 40 * 1024**3}
    svc._resize_clone_disk_if_needed("pve1", 900, 9000, 20)
    pm.resize_disk.assert_not_called()


def test_lxc_rootfs_gb_config_error_returns_zero(pm: MagicMock) -> None:
    pm.get_config.side_effect = RuntimeError("down")
    assert svc._lxc_rootfs_gb("pve1", 800) == 0


def test_template_ostype_reads_config(pm: MagicMock) -> None:
    pm.get_config.return_value = {"ostype": "win11"}
    assert svc._template_ostype({"node": "pve1", "vmid": "9000"}) == "win11"
    pm.get_config.return_value = {}
    assert svc._template_ostype({"node": "pve1", "vmid": 9000}) is None


def test_is_windows_template_lookup_failure(pm: MagicMock) -> None:
    pm.find_vm_template.side_effect = RuntimeError("missing")
    assert svc.is_windows_template(9000) is False


def test_execute_provision_rejects_inherited_lease_for_another_vmid(
    stack: SimpleNamespace,
) -> None:
    # An outer coordinator lease for one VM must never authorize writes for a
    # different VMID in the Proxmox-only provisioning helper.
    with svc.operation_lease_service.lease(
        _FakeSession(), 801, "snapshot", owner="outer-owner", ttl_seconds=60
    ):
        with pytest.raises(ConflictError):
            svc.execute_provision(_lxc_plan())
    stack.pm.create_lxc.assert_not_called()
