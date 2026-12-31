"""資源進階設定：規格摘要、開機選項（開機順序 / ISO）。

Proxmox 的 guest config 是這些設定的 source of truth，這裡只做讀寫與驗證，
不在 DB 另存副本。

``onboot``（主機開機時自動啟動）不由使用者設定：``proxmox operations.control``
會在每次電源動作後自動對齊（開機→1、關機→0），這裡不再讀寫它。
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError, ProxmoxError
from app.infrastructure.proxmox import get_proxmox_settings_for_node
from app.schemas.resource_settings import (
    BootDevicePublic,
    BootOptionsPublic,
    BootOptionsUpdate,
    IsoImagePublic,
    ResourceSpecsPublic,
)
from app.services.proxmox import proxmox_service
from app.services.resource import operation_lease_service
from app.services.resource._guest_helpers import (
    is_running,
    read_config,
    resource_type,
)
from app.services.user import audit_service
from app.services.vm import gpu_change_guard

logger = logging.getLogger(__name__)

_DISK_KEY_RE = re.compile(r"^(scsi|virtio|sata|ide|nvme)(\d{1,2})$")
_NET_KEY_RE = re.compile(r"^net\d{1,2}$")
# cloud-init 磁碟的檔名比照 PVE（qemu-server Drive.pm）：可選 ``vm-<vmid>-``
# 前綴，檔案型儲存（dir、NFS、CIFS…）上還會帶磁碟格式副檔名，例如
# ``local:100/vm-100-cloudinit.qcow2``；LVM 等儲存則是無副檔名的
# ``local-lvm:vm-150-cloudinit`` 或 ``local:cloudinit``。
_CLOUDINIT_VOLID_RE = re.compile(
    r"(?:vm-\d+-)?cloudinit(?:\.(?:raw|qcow2|qcow|vmdk|qed|cow|cloop))?"
)
# 掛 ISO 的候選 ide 槽位（ide2 是 Proxmox 慣用的光碟槽，cloud-init 常也用 ide2）
_CDROM_SLOT_CANDIDATES = ("ide2", "ide0", "ide1", "ide3")


# ─── 規格摘要 ─────────────────────────────────────────────────────────────────


def get_specs(*, vmid: int, resource_info: dict[str, Any]) -> ResourceSpecsPublic:
    rtype = resource_type(resource_info)
    try:
        specs = proxmox_service.get_current_specs(resource_info["node"], vmid, rtype)
    except Exception as exc:
        logger.error("Failed to read specs for %s: %s", vmid, exc)
        raise ProxmoxError(t("resource_settings.readConfigFailed", vmid=vmid))
    return ResourceSpecsPublic(
        vmid=vmid,
        resource_type=rtype,
        cpu_cores=specs.get("cpu"),
        memory_mb=specs.get("memory"),
        disk_gb=specs.get("disk"),
    )


# ─── 開機選項 ─────────────────────────────────────────────────────────────────


def _parse_volid(value: str) -> str | None:
    head = str(value).split(",", 1)[0].strip()
    if not head or head == "none":
        return None
    return head


def _is_cloudinit_drive(value: str) -> bool:
    """磁碟設定值是不是 PVE 的 cloud-init 磁碟。

    只比對 volid 的磁碟名稱（``vm-<vmid>-cloudinit``，可帶磁碟格式副檔名，
    也可不帶 ``vm-<vmid>-`` 前綴），ISO 檔名裡含有 ``cloudinit`` 字樣
    （例如 ``local:iso/debian-cloudinit.iso``）不算。儲存之後以 ``iso/``
    開頭的內容一律是 ISO 映像，即使檔名恰好是 ``cloudinit``。
    """
    volid = _parse_volid(value)
    if not volid:
        return False
    path = volid.split(":", 1)[-1]
    if path == "iso" or path.startswith("iso/"):
        return False
    volume = path.rsplit("/", 1)[-1]
    return _CLOUDINIT_VOLID_RE.fullmatch(volume) is not None


def _parse_boot_order(raw: Any) -> list[str]:
    if not raw:
        return []
    text = str(raw).strip()
    for part in text.split(","):
        part = part.strip()
        if part.startswith("order="):
            return [p for p in part[len("order=") :].split(";") if p]
    # 舊格式（例如 "cdn"）不再轉換；使用者存一次新順序就會改成 order= 格式
    return []


def _collect_devices(
    config: dict[str, Any],
) -> tuple[list[BootDevicePublic], str | None]:
    """列出可當開機裝置的鍵，並找出目前的光碟槽（排除 cloud-init 磁碟）。"""
    devices: list[BootDevicePublic] = []
    cdrom_slot: str | None = None
    for key in sorted(config.keys()):
        value = config.get(key)
        if not isinstance(value, str):
            continue
        if _DISK_KEY_RE.match(key):
            if _is_cloudinit_drive(value):
                continue  # cloud-init 磁碟不能開機，也不能被拿去掛 ISO
            if "media=cdrom" in value:
                volid = _parse_volid(value)
                if cdrom_slot is None:
                    cdrom_slot = key
                devices.append(
                    BootDevicePublic(
                        key=key,
                        kind="cdrom",
                        description=volid.split("/")[-1] if volid else None,
                    )
                )
            else:
                size = None
                for part in value.split(","):
                    if part.startswith("size="):
                        size = part[len("size=") :]
                devices.append(
                    BootDevicePublic(
                        key=key,
                        kind="disk",
                        description=size,
                    )
                )
        elif _NET_KEY_RE.match(key):
            bridge = None
            for part in value.split(","):
                if part.startswith("bridge="):
                    bridge = part[len("bridge=") :]
            devices.append(
                BootDevicePublic(key=key, kind="network", description=bridge)
            )
    return devices, cdrom_slot


def get_boot_options(
    *, vmid: int, resource_info: dict[str, Any]
) -> BootOptionsPublic:
    rtype = resource_type(resource_info)
    node = resource_info["node"]
    config = read_config(resource_info, vmid, rtype)

    if rtype == "lxc":
        return BootOptionsPublic(
            vmid=vmid,
            resource_type="lxc",
            supports_boot_order=False,
            supports_cdrom=False,
            running=is_running(resource_info),
        )

    devices, cdrom_slot = _collect_devices(config)
    cdrom_iso = _parse_volid(str(config.get(cdrom_slot, ""))) if cdrom_slot else None
    try:
        iso_storage = get_proxmox_settings_for_node(node).iso_storage
    except Exception as exc:
        logger.error("Failed to read ISO storage for node %s: %s", node, exc)
        raise ProxmoxError(
            t("resource_settings.isoStorageLookupFailed", node=node)
        ) from exc
    # 只回傳 boot_devices 裡有的鍵：PVE 順序裡可能殘留已不存在或 cloud-init
    # 的槽，寫入端只接受 boot_devices 的鍵，照原樣送回會被拒絕。
    device_keys = {d.key for d in devices}
    boot_order = [k for k in _parse_boot_order(config.get("boot")) if k in device_keys]
    return BootOptionsPublic(
        vmid=vmid,
        resource_type="qemu",
        supports_boot_order=True,
        boot_order=boot_order,
        boot_devices=devices,
        supports_cdrom=True,
        cdrom_slot=cdrom_slot,
        cdrom_iso=cdrom_iso,
        iso_storage=iso_storage,
        running=is_running(resource_info),
    )


def list_iso_images(*, resource_info: dict[str, Any]) -> list[IsoImagePublic]:
    node = resource_info["node"]
    try:
        items = proxmox_service.list_iso_images(node)
    except Exception as exc:
        logger.error("Failed to list ISO images on %s: %s", node, exc)
        raise ProxmoxError(t("resource_settings.listIsoFailed"))
    images: list[IsoImagePublic] = []
    for item in items:
        volid = str(item.get("volid") or "")
        if not volid:
            continue
        images.append(
            IsoImagePublic(
                volid=volid,
                name=volid.split("/")[-1],
                size=item.get("size"),
            )
        )
    images.sort(key=lambda i: i.name.lower())
    return images


def _pick_cdrom_slot(config: dict[str, Any], current_slot: str | None) -> str:
    if current_slot:
        return current_slot
    for slot in _CDROM_SLOT_CANDIDATES:
        if slot not in config:
            return slot
    raise BadRequestError(t("resource_settings.noFreeCdromSlot"))


@operation_lease_service.leased_writer("boot_options")
def update_boot_options(
    *,
    session: Session,
    vmid: int,
    resource_info: dict[str, Any],
    user_id: uuid.UUID,
    data: BootOptionsUpdate,
) -> BootOptionsPublic:
    # 改開機順序、掛 ISO 都寫 VM 設定；顯卡調整套用中（搬移前掛上本機 ISO
    # 會讓離線搬移失敗）一律擋下
    gpu_change_guard.ensure_not_applying(session, vmid)
    rtype = resource_type(resource_info)
    node = resource_info["node"]

    if rtype == "lxc" and (
        data.boot_order is not None or data.cdrom_iso or data.eject_cdrom
    ):
        raise BadRequestError(t("resource_settings.lxcNoBootOrder"))

    config = read_config(resource_info, vmid, rtype)

    params: dict[str, Any] = {}
    to_delete: list[str] = []
    changes: list[str] = []

    if rtype == "qemu":
        devices, current_slot = _collect_devices(config)
        device_keys = {d.key for d in devices}

        if data.boot_order is not None:
            unknown = [k for k in data.boot_order if k not in device_keys]
            if unknown:
                raise BadRequestError(
                    t("resource_settings.unknownBootDevice", device=", ".join(unknown))
                )
            if data.boot_order:
                params["boot"] = "order=" + ";".join(data.boot_order)
                changes.append(f"boot={params['boot']}")
            else:
                to_delete.append("boot")
                changes.append("boot=(default)")

        if data.cdrom_iso:
            volid = data.cdrom_iso.strip()
            valid = {img.volid for img in list_iso_images(resource_info=resource_info)}
            if volid not in valid:
                raise BadRequestError(t("resource_settings.isoNotFound", volid=volid))
            slot = _pick_cdrom_slot(config, current_slot)
            params[slot] = f"{volid},media=cdrom"
            changes.append(f"{slot}={volid}")
        elif data.eject_cdrom:
            if current_slot is None:
                raise BadRequestError(t("resource_settings.noCdromMounted"))
            params[current_slot] = "none,media=cdrom"
            changes.append(f"{current_slot}=none")

    if not params and not to_delete:
        raise BadRequestError(t("resource_settings.nothingToUpdate"))

    try:
        if to_delete:
            params["delete"] = ",".join(to_delete)
        operation_lease_service.ensure_current_owner(session, vmid)
        proxmox_service.update_config(node, vmid, rtype, **params)
    except ConflictError:
        raise
    except Exception as exc:
        logger.error("Failed to update boot options for %s: %s", vmid, exc)
        raise ProxmoxError(
            t("resource_settings.updateConfigFailed", vmid=vmid, error=exc)
        )

    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="config_update",
        details=f"Boot options updated on {rtype} {vmid}: {', '.join(changes)}",
    )
    return get_boot_options(vmid=vmid, resource_info=resource_info)


__all__ = [
    "get_boot_options",
    "get_specs",
    "list_iso_images",
    "update_boot_options",
]
