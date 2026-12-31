"""排程器自動開機的 GPU 失敗攔截測試。

qmstart 由 fire-and-forget 改為阻塞等待任務結果後：
- vGPU/vfio 類啟動失敗 → 寫 resource_warning（等待 GPU 釋出）、不標 failed、
  申請單留在 active 清單繼續重試
- 其他啟動失敗 → 照舊往外拋，由 runtime error 流程標 failed
- 開機成功 → 清除先前的 GPU 等待警示
- 開機任務逾時 → 不寫 completed、保留警示，下一輪仍停止就再送一次 start
"""

from __future__ import annotations

import uuid

import pytest

from app.exceptions import ProxmoxError
from app.models import VMRequest, VMRequestStatus
from app.services.scheduling import coordinator

GPU_TASK_ERROR = (
    "Task UPID:pve205:0018C3AD:qmstart:480:root@pam: failed with exitstatus: "
    "start failed: QEMU exited with code 1. Task log tail: kvm: -device "
    "vfio-pci,host=0000:15:00.6,id=hostpci0: vfio 0000:15:00.6: "
    "error getting device from group 146: Input/output error"
)

PLAIN_TASK_ERROR = (
    "Task UPID:pve205:0018C3AD:qmstart:480:root@pam: failed with exitstatus: "
    "start failed: org.freedesktop.systemd1 timed out"
)


class _FakeSession:
    def __init__(self) -> None:
        self.added: list = []
        self.commits = 0

    def add(self, obj) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        pass


def _request(**overrides) -> VMRequest:
    defaults: dict = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "hostname": "vm-test",
        "resource_type": "vm",
        "status": VMRequestStatus.approved,
        "vmid": 480,
        "cores": 2,
        "memory": 2048,
    }
    defaults.update(overrides)
    return VMRequest(**defaults)


def _patch_provisioned_vm(monkeypatch, req: VMRequest, *, status: str) -> None:
    """把 _ensure_request_running 的已開通分支外部依賴全部釘住。"""
    monkeypatch.setattr(
        coordinator,
        "_refresh_actual_node",
        lambda *, session, request: ("pve205", {}),
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "get_vm_request_by_id",
        lambda **kwargs: req,
    )
    monkeypatch.setattr(
        coordinator.vm_request_repo,
        "update_vm_request_provisioning",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        coordinator.audit_service, "log_action", lambda **kwargs: None
    )
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": status},
    )


class TestIsGpuStartFailure:
    def test_vfio_group_error_detected(self) -> None:
        assert coordinator._is_gpu_start_failure(GPU_TASK_ERROR)

    def test_nvidia_vgpu_marker_detected(self) -> None:
        assert coordinator._is_gpu_start_failure(
            "TASK ERROR: [nvidia-vgpu-vfio] 0000:15:00.6: start failed. status: 0x1"
        )

    def test_plain_error_not_detected(self) -> None:
        assert not coordinator._is_gpu_start_failure(PLAIN_TASK_ERROR)


class TestEnsureRequestRunningStart:
    def test_gpu_failure_writes_warning_without_failing_request(
        self, monkeypatch
    ) -> None:
        req = _request()
        session = _FakeSession()
        _patch_provisioned_vm(monkeypatch, req, status="stopped")

        def _fail_start(node, vmid, rtype, action, **kwargs):
            raise ProxmoxError(GPU_TASK_ERROR)

        monkeypatch.setattr(coordinator.proxmox_service, "control", _fail_start)

        started = coordinator._ensure_request_running(
            session=session, request=req
        )

        assert started is False
        assert req.resource_warning == coordinator.GPU_WAIT_WARNING
        # 資料庫只存固定標記，不存中文原文；顯示時才依語言轉換
        assert req.resource_warning == "gpu_waiting"
        # 沒有丟例外 → 不會走 runtime error 流程標 failed，下一 tick 續retry
        assert session.commits >= 1

    def test_non_gpu_failure_propagates(self, monkeypatch) -> None:
        req = _request()
        session = _FakeSession()
        _patch_provisioned_vm(monkeypatch, req, status="stopped")

        def _fail_start(node, vmid, rtype, action, **kwargs):
            raise ProxmoxError(PLAIN_TASK_ERROR)

        monkeypatch.setattr(coordinator.proxmox_service, "control", _fail_start)

        with pytest.raises(ProxmoxError):
            coordinator._ensure_request_running(
                session=session, request=req
            )
        assert req.resource_warning is None

    def test_successful_start_clears_gpu_warning(self, monkeypatch) -> None:
        req = _request(resource_warning=coordinator.GPU_WAIT_WARNING)
        session = _FakeSession()
        _patch_provisioned_vm(monkeypatch, req, status="stopped")
        monkeypatch.setattr(
            coordinator.proxmox_service,
            "control",
            lambda node, vmid, rtype, action, **kwargs: None,
        )

        started = coordinator._ensure_request_running(
            session=session, request=req
        )

        assert started is True
        assert req.resource_warning is None

    def test_lxc_start_syncs_platform_key(self, monkeypatch) -> None:
        req = _request(resource_type="lxc")
        session = _FakeSession()
        _patch_provisioned_vm(monkeypatch, req, status="stopped")
        sync_calls: list[tuple[str, int, str]] = []
        monkeypatch.setattr(
            coordinator,
            "_sync_lxc_platform_key",
            lambda *, session, node, vmid, resource_type: sync_calls.append(
                (node, vmid, resource_type)
            ),
        )
        monkeypatch.setattr(
            coordinator.proxmox_service,
            "control",
            lambda node, vmid, rtype, action, **kwargs: None,
        )

        assert coordinator._ensure_request_running(
            session=session, request=req
        )
        assert sync_calls == [("pve205", 480, "lxc")]

    def test_legacy_chinese_gpu_warning_clears_on_successful_start(
        self, monkeypatch
    ) -> None:
        # 舊資料存的是中文原文：開機成功也要清掉，下一輪不要再當成欠開機
        from app.domain.resource_markers import GPU_WAIT_LEGACY_WARNING

        req = _request(resource_warning=GPU_WAIT_LEGACY_WARNING)
        session = _FakeSession()
        _patch_provisioned_vm(monkeypatch, req, status="stopped")
        monkeypatch.setattr(
            coordinator.proxmox_service,
            "control",
            lambda node, vmid, rtype, action, **kwargs: None,
        )

        assert coordinator._ensure_request_running(session=session, request=req)
        assert req.resource_warning is None

    def test_already_running_clears_gpu_warning(self, monkeypatch) -> None:
        req = _request(resource_warning=coordinator.GPU_WAIT_WARNING)
        session = _FakeSession()
        _patch_provisioned_vm(monkeypatch, req, status="running")

        started = coordinator._ensure_request_running(
            session=session, request=req
        )

        assert started is False
        assert req.resource_warning is None

    def test_start_task_timeout_keeps_status_for_next_tick(
        self, monkeypatch
    ) -> None:
        # 逾時不代表已啟動：保留 provisioning_status 與警示、不要同步鍵，
        # 下一輪看到機器在跑才寫 completed、沒在跑就重試
        from app.models import VMProvisioningStatus

        req = _request(
            provisioning_status=VMProvisioningStatus.pending,
            resource_warning=coordinator.GPU_WAIT_WARNING,
        )
        session = _FakeSession()
        updates: list[dict] = []
        _patch_provisioned_vm(monkeypatch, req, status="stopped")
        monkeypatch.setattr(
            coordinator.vm_request_repo,
            "update_vm_request_provisioning",
            lambda **kwargs: updates.append(kwargs),
        )
        synced: list = []
        monkeypatch.setattr(
            coordinator,
            "_sync_lxc_platform_key",
            lambda **kw: synced.append(kw),
        )

        control_calls: list[tuple] = []

        def _slow_start(node, vmid, rtype, action, **kwargs):
            control_calls.append((node, vmid, rtype, action))
            if len(control_calls) == 1:
                raise TimeoutError("PVE task did not finish within 60s")
            return None

        monkeypatch.setattr(coordinator.proxmox_service, "control", _slow_start)

        started = coordinator._ensure_request_running(
            session=session, request=req
        )

        assert started is False
        assert req.provisioning_status == VMProvisioningStatus.pending
        assert req.resource_warning == coordinator.GPU_WAIT_WARNING
        assert updates == []
        assert synced == []

        # 第二輪：機器仍是 stopped，必須再送一次 start，成功後才寫 completed
        started = coordinator._ensure_request_running(
            session=session, request=req
        )

        assert started is True
        assert control_calls == [("pve205", 480, "qemu", "start")] * 2
        assert updates[-1]["provisioning_status"] == VMProvisioningStatus.completed
        assert req.resource_warning is None
        assert synced == [
            {
                "session": session,
                "node": "pve205",
                "vmid": 480,
                "resource_type": "qemu",
            }
        ]


class TestClusterStatusShortcut:
    """活單每分鐘都會檢查一次：叢集清單已說在跑的就不再逐台問 status/current。"""

    def test_running_in_cluster_listing_skips_status_query(self, monkeypatch) -> None:
        req = _request()
        _patch_provisioned_vm(monkeypatch, req, status="stopped")
        monkeypatch.setattr(
            coordinator,
            "_refresh_actual_node",
            lambda *, session, request: ("pve205", {"status": "running"}),
        )

        def _no_status(*_args):
            raise AssertionError("叢集清單已顯示 running，不該再查 status/current")

        def _no_start(*_args, **_kwargs):
            raise AssertionError("已在跑的機器不該送 start")

        monkeypatch.setattr(coordinator.proxmox_service, "get_status", _no_status)
        monkeypatch.setattr(coordinator.proxmox_service, "control", _no_start)

        assert coordinator._ensure_request_running(session=_FakeSession(), request=req) is False

    def test_stale_stopped_listing_is_confirmed_before_starting(self, monkeypatch) -> None:
        """清單說停了、實際已在跑（清單稍舊）：以即時狀態為準，不送 start。"""
        req = _request()
        _patch_provisioned_vm(monkeypatch, req, status="running")
        monkeypatch.setattr(
            coordinator,
            "_refresh_actual_node",
            lambda *, session, request: ("pve205", {"status": "stopped"}),
        )

        def _no_start(*_args, **_kwargs):
            raise AssertionError("已在跑的機器不該送 start")

        monkeypatch.setattr(coordinator.proxmox_service, "control", _no_start)

        assert coordinator._ensure_request_running(session=_FakeSession(), request=req) is False
