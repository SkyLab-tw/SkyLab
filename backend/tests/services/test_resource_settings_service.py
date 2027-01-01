"""開機選項：Proxmox config 的解析與寫回。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.exceptions import BadRequestError
from app.schemas.resource_settings import BootOptionsUpdate
from app.services.resource import _guest_helpers
from app.services.resource import settings_service as svc

_QEMU_CONFIG = {
    "cores": 2,
    "memory": 2048,
    "onboot": 1,
    "boot": "order=scsi0;net0",
    "scsi0": "local-lvm:vm-150-disk-0,size=32G",
    "ide2": "local-lvm:vm-150-cloudinit,media=cdrom",
    "ide0": "local:iso/ubuntu.iso,media=cdrom",
    "net0": "virtio=AA:BB,bridge=vmbr1,firewall=1",
    "description": "期末專題",
}


@pytest.fixture()
def fake_proxmox(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    calls = SimpleNamespace(updates=[])
    fake = SimpleNamespace(
        get_config=lambda node, vmid, rtype, **kw: dict(_QEMU_CONFIG),
        update_config=lambda node, vmid, rtype, **params: calls.updates.append(params),
        list_iso_images=lambda node: [{"volid": "local:iso/ubuntu.iso", "size": 1}],
        get_current_specs=lambda node, vmid, rtype: {
            "cpu": 2,
            "memory": 2048,
            "disk": 32,
        },
    )
    monkeypatch.setattr(svc, "proxmox_service", fake)
    # get_config 由共用的 _guest_helpers.read_config 呼叫
    monkeypatch.setattr(_guest_helpers, "proxmox_service", fake)
    monkeypatch.setattr(
        svc,
        "get_proxmox_settings_for_node",
        lambda node: SimpleNamespace(iso_storage="local"),
    )
    monkeypatch.setattr(svc.audit_service, "log_action", lambda **kwargs: None)
    return calls


def _info(rtype: str = "qemu") -> dict[str, Any]:
    return {"node": "pve1", "type": rtype, "vmid": 150, "status": "running"}


def test_update_boot_order_and_eject(fake_proxmox: SimpleNamespace) -> None:
    svc.update_boot_options(
        session=None,
        vmid=150,
        resource_info=_info(),
        user_id=None,
        data=BootOptionsUpdate(boot_order=["ide0", "scsi0"], eject_cdrom=True),
    )
    assert fake_proxmox.updates == [
        {"boot": "order=ide0;scsi0", "ide0": "none,media=cdrom"}
    ]


def test_unknown_boot_device_rejected(fake_proxmox: SimpleNamespace) -> None:
    with pytest.raises(BadRequestError):
        svc.update_boot_options(
            session=None,
            vmid=150,
            resource_info=_info(),
            user_id=None,
            data=BootOptionsUpdate(boot_order=["scsi9"]),
        )


def test_lxc_has_no_boot_order(fake_proxmox: SimpleNamespace) -> None:
    opts = svc.get_boot_options(vmid=150, resource_info=_info("lxc"))
    assert opts.supports_boot_order is False
    assert opts.supports_cdrom is False
    with pytest.raises(BadRequestError):
        svc.update_boot_options(
            session=None,
            vmid=150,
            resource_info=_info("lxc"),
            user_id=None,
            data=BootOptionsUpdate(boot_order=[]),
        )
