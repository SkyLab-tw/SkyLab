"""Coverage tests for app.services.resource.settings_service."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.exceptions import BadRequestError, ProxmoxError
from app.schemas.resource_settings import BootOptionsUpdate
from app.services.resource import _guest_helpers
from app.services.resource import settings_service as svc

_QEMU_CONFIG: dict[str, Any] = {
    "boot": "order=scsi0;net0",
    "scsi0": "local-lvm:vm-150-disk-0,size=32G",
    "ide2": "local-lvm:vm-150-cloudinit,media=cdrom",
    "net0": "virtio=AA:BB,bridge=vmbr1,firewall=1",
}


class _FakePve:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.updates: list[dict[str, Any]] = []
        self.isos: list[dict[str, Any]] | Exception = [
            {"volid": "local:iso/Zeta.iso", "size": 2},
            {"volid": "", "size": 0},
            {"volid": "local:iso/alpha.iso", "size": 1},
        ]
        self.specs: dict[str, Any] | Exception = {"cpu": 2, "memory": 2048, "disk": 32}
        self.update_error: Exception | None = None

    def get_config(self, _node: str, _vmid: int, _rtype: str) -> dict[str, Any]:
        return dict(self.config)

    def update_config(self, _node: str, _vmid: int, _rtype: str, **params: Any) -> None:
        if self.update_error is not None:
            raise self.update_error
        self.updates.append(params)

    def list_iso_images(self, _node: str) -> list[dict[str, Any]]:
        if isinstance(self.isos, Exception):
            raise self.isos
        return self.isos

    def get_current_specs(self, _node: str, _vmid: int, _rtype: str) -> dict[str, Any]:
        if isinstance(self.specs, Exception):
            raise self.specs
        return self.specs


@pytest.fixture()
def pve(monkeypatch: pytest.MonkeyPatch) -> _FakePve:
    fake = _FakePve(dict(_QEMU_CONFIG))
    monkeypatch.setattr(svc, "proxmox_service", fake)
    monkeypatch.setattr(_guest_helpers, "proxmox_service", fake)
    monkeypatch.setattr(
        svc,
        "get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(iso_storage="local"),
    )
    monkeypatch.setattr(svc.audit_service, "log_action", lambda **_kw: None)
    return fake


def _info(rtype: str = "qemu") -> dict[str, Any]:
    return {"node": "pve1", "type": rtype, "status": "stopped"}


def _update(data: BootOptionsUpdate, rtype: str = "qemu") -> Any:
    return svc.update_boot_options(
        session=None,  # type: ignore[arg-type]
        vmid=150,
        resource_info=_info(rtype),
        user_id=None,  # type: ignore[arg-type]
        data=data,
    )


# ── get_specs ──────────────────────────────────────────────────────────────


def test_get_specs_maps_values(pve: _FakePve) -> None:
    specs = svc.get_specs(vmid=150, resource_info=_info("lxc"))
    assert specs.resource_type == "lxc"
    assert (specs.cpu_cores, specs.memory_mb, specs.disk_gb) == (2, 2048, 32)


def test_get_specs_failure_raises_proxmox_error(pve: _FakePve) -> None:
    pve.specs = RuntimeError("down")
    with pytest.raises(ProxmoxError):
        svc.get_specs(vmid=150, resource_info=_info())


# ── parsing helpers ────────────────────────────────────────────────────────


def test_parse_boot_order_variants() -> None:
    assert svc._parse_boot_order(None) == []
    assert svc._parse_boot_order("cdn") == []
    assert svc._parse_boot_order("legacy=1, order=scsi0;;net0") == ["scsi0", "net0"]


def test_collect_devices_ignores_non_string_and_empty_cdrom() -> None:
    devices, slot = svc._collect_devices(
        {
            "cores": 2,
            "ide0": "none,media=cdrom",
            "ide1": "local:iso/b.iso,media=cdrom",
            "net0": "virtio=AA",
        }
    )
    by_key = {d.key: d for d in devices}
    assert slot == "ide0"
    assert by_key["ide0"].description is None
    assert by_key["ide1"].description == "b.iso"
    assert by_key["net0"].description is None


# ── get_boot_options ───────────────────────────────────────────────────────


def test_get_boot_options_iso_storage_lookup_failure(
    pve: _FakePve,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _boom(_node: str) -> Any:
        raise RuntimeError("no connection")

    monkeypatch.setattr(svc, "get_proxmox_settings_for_node", _boom)
    with caplog.at_level(logging.ERROR, logger=svc.__name__):
        with pytest.raises(ProxmoxError):
            svc.get_boot_options(vmid=150, resource_info=_info())
    # 讀不到節點設定不可無聲退回 None：要記 ERROR 並往外拋。
    assert "Failed to read ISO storage for node pve1" in caplog.text
    assert "no connection" in caplog.text


def test_is_cloudinit_drive_only_matches_vm_cloudinit_volid() -> None:
    assert svc._is_cloudinit_drive("local-lvm:vm-150-cloudinit,media=cdrom")
    assert svc._is_cloudinit_drive("local:vm-150-cloudinit")
    # ISO 檔名含有 cloudinit 字樣不算 cloud-init 磁碟。
    assert not svc._is_cloudinit_drive("local:iso/debian-cloudinit.iso,media=cdrom")
    assert not svc._is_cloudinit_drive("local:iso/cloudinit.iso,media=cdrom")
    assert not svc._is_cloudinit_drive("local-lvm:vm-150-disk-0,size=32G")
    assert not svc._is_cloudinit_drive("none,media=cdrom")


def test_is_cloudinit_drive_file_storage_extensions() -> None:
    # 檔案型儲存（dir、NFS、CIFS…）上的 cloud-init 磁碟帶磁碟格式副檔名。
    assert svc._is_cloudinit_drive(
        "local:100/vm-100-cloudinit.qcow2,media=cdrom,size=4M"
    )
    assert svc._is_cloudinit_drive("nfs:100/vm-100-cloudinit.raw,media=cdrom")
    assert svc._is_cloudinit_drive("local:100/vm-100-cloudinit.qcow,media=cdrom")
    assert svc._is_cloudinit_drive("local:100/vm-100-cloudinit.vmdk,media=cdrom")
    assert svc._is_cloudinit_drive("local:100/vm-100-cloudinit.qed,media=cdrom")
    assert svc._is_cloudinit_drive("local:100/vm-100-cloudinit.cow,media=cdrom")
    assert svc._is_cloudinit_drive("local:100/vm-100-cloudinit.cloop,media=cdrom")
    # 不帶 vm-<vmid>- 前綴的 cloudinit 也是 cloud-init 磁碟。
    assert svc._is_cloudinit_drive("local:cloudinit")
    assert svc._is_cloudinit_drive("local:cloudinit.qcow2,media=cdrom")
    assert svc._is_cloudinit_drive("local:100/cloudinit.raw,media=cdrom")


def test_is_cloudinit_drive_iso_path_is_never_cloudinit() -> None:
    assert not svc._is_cloudinit_drive("local:iso/vm-100-cloudinit.iso,media=cdrom")
    assert not svc._is_cloudinit_drive("local:iso/vm-100-cloudinit.qcow2,media=cdrom")
    assert not svc._is_cloudinit_drive("local:iso/cloudinit,media=cdrom")
    # 副檔名不是磁碟格式時也不是 cloud-init 磁碟。
    assert not svc._is_cloudinit_drive("local:100/vm-100-cloudinit.iso,media=cdrom")
    assert not svc._is_cloudinit_drive("local:100/vm-100-cloudinit.txt,media=cdrom")


def test_collect_devices_cloudinit_named_iso_is_cdrom_not_cloudinit() -> None:
    devices, slot = svc._collect_devices(
        {
            "ide0": "local-lvm:vm-150-cloudinit,media=cdrom",
            "ide2": "local:iso/debian-cloudinit.iso,media=cdrom",
            "scsi0": "local-lvm:vm-150-disk-0,size=32G",
        }
    )
    by_key = {d.key: d for d in devices}
    assert set(by_key) == {"ide2", "scsi0"}
    assert by_key["ide2"].kind == "cdrom"
    assert by_key["ide2"].description == "debian-cloudinit.iso"
    assert slot == "ide2"


_CLOUDINIT_NAMED_ISO_CONFIG: dict[str, Any] = {
    "boot": "order=scsi0;ide2;net0",
    "scsi0": "local-lvm:vm-150-disk-0,size=32G",
    "ide2": "local:iso/debian-cloudinit.iso,media=cdrom",
    "net0": "virtio=AA:BB,bridge=vmbr1",
}


def test_get_boot_options_cloudinit_named_iso_is_mounted_cdrom(pve: _FakePve) -> None:
    pve.config = dict(_CLOUDINIT_NAMED_ISO_CONFIG)
    opts = svc.get_boot_options(vmid=150, resource_info=_info())
    assert opts.cdrom_slot == "ide2"
    assert opts.cdrom_iso == "local:iso/debian-cloudinit.iso"
    assert {d.key for d in opts.boot_devices} == {"ide2", "scsi0", "net0"}
    assert opts.boot_order == ["scsi0", "ide2", "net0"]


def test_update_eject_cloudinit_named_iso_uses_its_slot(pve: _FakePve) -> None:
    pve.config = dict(_CLOUDINIT_NAMED_ISO_CONFIG)
    _update(BootOptionsUpdate(eject_cdrom=True))
    assert pve.updates == [{"ide2": "none,media=cdrom"}]


def test_update_mount_iso_replaces_cloudinit_named_iso_in_same_slot(
    pve: _FakePve,
) -> None:
    pve.config = dict(_CLOUDINIT_NAMED_ISO_CONFIG)
    _update(BootOptionsUpdate(cdrom_iso="local:iso/alpha.iso"))
    assert pve.updates == [{"ide2": "local:iso/alpha.iso,media=cdrom"}]


_FILE_STORAGE_CLOUDINIT_CONFIG: dict[str, Any] = {
    "boot": "order=scsi0;net0",
    "scsi0": "local-lvm:vm-100-disk-0,size=32G",
    "ide2": "local:100/vm-100-cloudinit.qcow2,media=cdrom,size=4M",
    "net0": "virtio=AA:BB,bridge=vmbr1",
}


def test_collect_devices_file_storage_cloudinit_is_not_cdrom_slot() -> None:
    devices, slot = svc._collect_devices(dict(_FILE_STORAGE_CLOUDINIT_CONFIG))
    assert slot is None
    assert {d.key for d in devices} == {"scsi0", "net0"}


def test_update_eject_file_storage_cloudinit_rejected(pve: _FakePve) -> None:
    # ide2 是 cloud-init 磁碟、沒有掛載光碟：退出要被拒絕且不寫入，
    # 不可把 cloud-init 碟換成 none。
    pve.config = dict(_FILE_STORAGE_CLOUDINIT_CONFIG)
    with pytest.raises(BadRequestError):
        _update(BootOptionsUpdate(eject_cdrom=True))
    assert pve.updates == []


def test_update_mount_iso_with_file_storage_cloudinit_uses_free_slot(
    pve: _FakePve,
) -> None:
    # ide2 被 cloud-init 磁碟佔用，掛 ISO 要用第一個空槽 ide0，
    # 不可蓋掉 ide2 的 cloud-init 磁碟。
    pve.config = dict(_FILE_STORAGE_CLOUDINIT_CONFIG)
    _update(BootOptionsUpdate(cdrom_iso="local:iso/alpha.iso"))
    assert pve.updates == [{"ide0": "local:iso/alpha.iso,media=cdrom"}]


# ── boot_order 與 boot_devices 必須用同一套清單 ─────────────────────────────


def test_get_boot_options_filters_boot_order_to_known_devices(pve: _FakePve) -> None:
    pve.config = {
        "boot": "order=scsi0;ide2;net0;scsi9",
        "scsi0": "local-lvm:vm-150-disk-0,size=32G",
        # ide2 已改成 cloud-init 磁碟，不在 boot_devices 裡。
        "ide2": "local-lvm:vm-150-cloudinit,media=cdrom",
        "net0": "virtio=AA:BB,bridge=vmbr1",
    }
    opts = svc.get_boot_options(vmid=150, resource_info=_info())
    assert {d.key for d in opts.boot_devices} == {"scsi0", "net0"}
    assert opts.boot_order == ["scsi0", "net0"]


def test_update_accepts_reordered_filtered_boot_order(pve: _FakePve) -> None:
    pve.config = {
        "boot": "order=scsi0;ide2;net0",
        "scsi0": "local-lvm:vm-150-disk-0,size=32G",
        "ide2": "local-lvm:vm-150-cloudinit,media=cdrom",
        "net0": "virtio=AA:BB,bridge=vmbr1",
    }
    opts = svc.get_boot_options(vmid=150, resource_info=_info())
    _update(BootOptionsUpdate(boot_order=list(reversed(opts.boot_order))))
    assert pve.updates == [{"boot": "order=net0;scsi0"}]


# ── list_iso_images ────────────────────────────────────────────────────────


def test_list_iso_images_failure(pve: _FakePve) -> None:
    pve.isos = RuntimeError("boom")
    with pytest.raises(ProxmoxError):
        svc.list_iso_images(resource_info=_info())


# ── _pick_cdrom_slot ───────────────────────────────────────────────────────


def test_pick_cdrom_slot_branches() -> None:
    assert svc._pick_cdrom_slot({}, "ide1") == "ide1"
    assert svc._pick_cdrom_slot({"ide2": "x"}, None) == "ide0"
    full = dict.fromkeys(svc._CDROM_SLOT_CANDIDATES, "x")
    with pytest.raises(BadRequestError):
        svc._pick_cdrom_slot(full, None)


# ── update_boot_options ────────────────────────────────────────────────────


def test_update_empty_boot_order_deletes_boot(pve: _FakePve) -> None:
    _update(BootOptionsUpdate(boot_order=[]))
    assert pve.updates == [{"delete": "boot"}]


def test_update_mount_iso_picks_free_slot(pve: _FakePve) -> None:
    _update(BootOptionsUpdate(cdrom_iso=" local:iso/alpha.iso "))
    assert pve.updates == [{"ide0": "local:iso/alpha.iso,media=cdrom"}]


def test_update_mount_unknown_iso_rejected(pve: _FakePve) -> None:
    with pytest.raises(BadRequestError):
        _update(BootOptionsUpdate(cdrom_iso="local:iso/missing.iso"))
    assert pve.updates == []


def test_update_eject_without_cdrom_rejected(pve: _FakePve) -> None:
    with pytest.raises(BadRequestError):
        _update(BootOptionsUpdate(eject_cdrom=True))


def test_update_nothing_to_update_for_lxc(pve: _FakePve) -> None:
    # cdrom_iso="" passes schema validation but carries no change
    with pytest.raises(BadRequestError):
        _update(BootOptionsUpdate(cdrom_iso=""), rtype="lxc")
    assert pve.updates == []


def test_update_config_failure_raises_proxmox_error(pve: _FakePve) -> None:
    pve.update_error = RuntimeError("locked")
    with pytest.raises(ProxmoxError):
        _update(BootOptionsUpdate(boot_order=["net0", "scsi0"]))
