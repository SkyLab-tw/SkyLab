from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.ai.pve_log import ssh_exec as ssh_exec_module


class _FakeSession:
    """模擬 end_read_transaction 需要的 session 介面，並記錄 commit。"""

    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0
        self.expire_on_commit = True
        self.new: set = set()
        self.dirty: set = set()
        self.deleted: set = set()

    def in_transaction(self) -> bool:
        return True

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


@pytest.mark.asyncio
async def test_resolve_vm_info_raises_when_no_cached_or_live_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = SimpleNamespace(ssh_private_key_encrypted="encrypted-key")

    monkeypatch.setattr(
        ssh_exec_module.resource_repo,
        "get_resource_by_vmid",
        lambda **_kwargs: resource,
    )
    monkeypatch.setattr(
        ssh_exec_module.resource_repo,
        "get_cached_ip_address",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        ssh_exec_module.proxmox_service,
        "find_resource",
        lambda _vmid: {"node": "pve", "type": "qemu"},
    )
    monkeypatch.setattr(
        ssh_exec_module.proxmox_service,
        "get_ip_address",
        lambda _node, _vmid, _rtype: None,
    )
    monkeypatch.setattr(ssh_exec_module, "decrypt_value", lambda _v: "PRIVATE_KEY")

    with pytest.raises(RuntimeError, match="沒有可用的 IP 位址"):
        await ssh_exec_module._resolve_vm_info_from_db(_FakeSession(), 157)
