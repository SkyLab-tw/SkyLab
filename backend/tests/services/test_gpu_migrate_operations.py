"""顯卡調整的離線搬移：送給 PVE 的 API 路徑與參數，以及任務失敗／逾時的處理。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.exceptions import ProxmoxError
from app.infrastructure.proxmox import client as proxmox_client
from app.infrastructure.proxmox import operations

UPID = "UPID:pve-a:0000ABCD:00112233:675F0000:qmigrate:101:root@pam:"


@pytest.fixture()
def pve(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """假 PVE：操作與等待任務都打到同一個 MagicMock，等待用真的 basic_blocking_task_status。"""
    api = MagicMock()
    invalidated: list[bool] = []
    monkeypatch.setattr(operations, "get_proxmox_api_for_node", lambda node: api)
    monkeypatch.setattr(proxmox_client, "get_proxmox_api_for_node", lambda node: api)
    monkeypatch.setattr(proxmox_client, "get_connection_id_for_node", lambda node: 1)
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_settings",
        lambda connection_id: SimpleNamespace(task_check_interval=0.001),
    )
    monkeypatch.setattr(
        operations,
        "invalidate_cluster_resources_cache",
        lambda: invalidated.append(True),
    )
    vm = api.nodes.return_value.qemu.return_value
    vm.migrate.post.return_value = UPID
    task = api.nodes.return_value.tasks.return_value
    task.status.get.return_value = {"status": "stopped", "exitstatus": "OK"}
    task.log.get.return_value = []
    return {"api": api, "vm": vm, "task": task, "invalidated": invalidated}


def test_migrate_vm_posts_offline_with_local_disks(pve: dict[str, Any]) -> None:
    operations.migrate_vm(
        "pve-a",
        101,
        "pve-b",
        with_local_disks=True,
        targetstorage="local-lvm",
        timeout_seconds=60,
    )

    pve["api"].nodes.assert_any_call("pve-a")
    pve["api"].nodes.return_value.qemu.assert_called_with(101)
    pve["vm"].migrate.post.assert_called_once()
    assert pve["vm"].migrate.post.call_args.kwargs == {
        "target": "pve-b",
        "online": 0,
        "with-local-disks": 1,
        "targetstorage": "local-lvm",
    }
    # 等的是來源節點上的那個搬移任務
    pve["api"].nodes.return_value.tasks.assert_called_with(UPID)
    assert pve["invalidated"] == [True]


def test_migrate_vm_shared_disks_omits_local_flags(pve: dict[str, Any]) -> None:
    operations.migrate_vm(
        "pve-a", 101, "pve-b", with_local_disks=False, timeout_seconds=60
    )

    assert pve["vm"].migrate.post.call_args.kwargs == {"target": "pve-b", "online": 0}


def test_migrate_vm_raises_when_task_fails(pve: dict[str, Any]) -> None:
    pve["task"].status.get.return_value = {
        "status": "stopped",
        "exitstatus": "migration aborted",
    }

    with pytest.raises(ProxmoxError) as excinfo:
        operations.migrate_vm(
            "pve-a", 101, "pve-b", with_local_disks=True, timeout_seconds=60
        )

    assert "migration aborted" in str(excinfo.value)
    assert UPID in str(excinfo.value)
    # 搬到一半失敗，機器可能已經換節點：快取的叢集清單一樣要丟掉
    assert pve["invalidated"] == [True]


def test_migrate_vm_raises_proxmox_error_on_timeout(pve: dict[str, Any]) -> None:
    pve["task"].status.get.return_value = {"status": "running"}

    with pytest.raises(ProxmoxError) as excinfo:
        operations.migrate_vm(
            "pve-a", 101, "pve-b", with_local_disks=True, timeout_seconds=0
        )

    assert UPID in str(excinfo.value)
    assert "did not finish" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, TimeoutError)
    assert pve["invalidated"] == [True]


def test_migrate_precheck_gets_same_path_and_returns_raw(pve: dict[str, Any]) -> None:
    raw = {
        "running": 0,
        "allowed_nodes": ["pve-b"],
        "local_disks": [{"volid": "local-lvm:vm-101-disk-0", "size": 21474836480}],
        "local_resources": [],
    }
    pve["vm"].migrate.get.return_value = raw

    assert operations.migrate_precheck("pve-a", 101, "pve-b") is raw
    pve["api"].nodes.assert_called_with("pve-a")
    pve["api"].nodes.return_value.qemu.assert_called_with(101)
    pve["vm"].migrate.get.assert_called_once_with(target="pve-b")
    pve["vm"].migrate.post.assert_not_called()
