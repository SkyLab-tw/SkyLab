"""限制機器只能用平台配發給它的 IP（PVE 的 ipfilter）。

平台的入站白名單全部看來源 IP，而 PVE 預設只擋來源 MAC：有 root 的人把自己的網卡改成
Gateway 或同學的位址，就能通過那些規則。PVE 的做法是名稱固定的 ipset
``ipfilter-net<N>``：它存在時，那張網卡只能用裡面列的位址送封包與回應 ARP。

- 只管 ``net0``，平台配發的 IP 都寫在這張網卡；別張網卡沒有自己的 ipset，不受影響。
- 不設 PVE 的 ``ipfilter`` 選項：那會套到每一張網卡，VM 沒有對應 ipset 的那些會被擋掉
  所有 IPv4。
- ipset 存在但還是空的那一刻，機器所有 IPv4 都不通，所以先用別的名稱建好內容再改名。
- 限制會讓「不是用這個 IP」的機器斷網，只套在平台真的把 IP 寫進去的機器上
  （``_written_address``）；確認不了就不新建，已經建好的維持原狀。

``FIREWALL_IPFILTER_ENABLED`` 關閉時不建立，也不刪已經建好的；已經建好的仍會跟著 IP 更新。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlmodel import Session, and_, col, not_, or_, select

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import ProxmoxError
from app.infrastructure.proxmox.operations import ResourceType
from app.models import (
    AuditAction,
    AuditLog,
    IpAllocation,
    Resource,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.trash import get_with_trashed, with_trashed
from app.repositories import resource as resource_repo
from app.repositories import vm_template as template_repo
from app.services.network import ip_management_service
from app.services.proxmox import proxmox_service
from app.services.template import password_policy

logger = logging.getLogger(__name__)

IPSET = "ipfilter-net0"
# 建到一半用的名稱：PVE 只認得 ipfilter-net<N>，這個名稱的內容不會有作用
_STAGING_IPSET = "skylab-ipfilter-new"
# ipset 的備註帶著 VMID：PVE 複製機器時會整份複製防火牆設定，靠它認出是別台的
_SET_COMMENT_PREFIX = "SkyLab:ipfilter:"
_ENTRY_COMMENT = "SkyLab:allocated-ip"


def sync(
    firewall: Any,
    node: str,
    vmid: int,
    resource_type: ResourceType,
    *,
    just_created: bool = False,
    applies_cloud_init: bool | None = None,
) -> None:
    """讓這台機器的 ipset 符合平台現在配發給它的 IP；做不到就拋 ``ProxmoxError``。

    ``firewall`` 是這台機器的 PVE 防火牆端點。``just_created`` 代表機器剛建好、還沒開過
    機：這時就有的 ipset 一定是從來源機器複製來的。

    ``applies_cloud_init`` 是建機的呼叫端已經知道的答案：來源裡有沒有會套用平台設定的
    cloud-init／cloudbase-init。只有 ``just_created`` 的 VM 會用到，有值就不再推斷。
    """
    try:
        _sync(
            firewall,
            node,
            vmid,
            resource_type,
            just_created=just_created,
            told=applies_cloud_init if just_created else None,
        )
    except Exception as e:
        raise ProxmoxError(t("firewall.ipFilterFailed", vmid=vmid, error=e)) from e


def _sync(
    firewall: Any,
    node: str,
    vmid: int,
    resource_type: ResourceType,
    *,
    just_created: bool,
    told: bool | None = None,
) -> None:
    comments = {
        item["name"]: item.get("comment") or "" for item in firewall.ipset.get() or []
    }
    own_comment = f"{_SET_COMMENT_PREFIX}{vmid}"
    exists = IPSET in comments
    ours = comments.get(IPSET) == own_comment

    if exists and (
        just_created
        or (comments[IPSET].startswith(_SET_COMMENT_PREFIX) and not ours)
    ):
        # 裡面是來源機器的 IP，留著這台會完全沒有網路
        firewall.ipset(IPSET).delete(force=1)
        logger.info("機器 %s: 移除從來源機器複製來的 %s", vmid, IPSET)
        exists = False

    if not ours and not settings.FIREWALL_IPFILTER_ENABLED:
        return

    address, applied = _written_address(node, vmid, resource_type, told)
    if exists:
        # 確認不了（None）時照樣跟著 IP 更新：解除就等於讓它能冒用別人的 IP
        _update(firewall, vmid, None if applied is False else address, ours=ours)
    elif address is not None and not applied:
        logger.warning(
            "機器 %s: 無法確認裡面的 cloud-init 會套用配發的 IP %s，沒有限制它的來源 IP；"
            "確定要限制的話，請在 PVE 替它建立含這個 IP 的 IPSet %s",
            vmid,
            address,
            IPSET,
        )
    elif address is not None:
        if _STAGING_IPSET in comments:
            firewall.ipset(_STAGING_IPSET).delete(force=1)
        firewall.ipset.post(name=_STAGING_IPSET, comment=own_comment)
        firewall.ipset(_STAGING_IPSET).post(cidr=address, comment=_ENTRY_COMMENT)
        firewall.ipset.post(name=IPSET, rename=_STAGING_IPSET)
        logger.info("機器 %s: net0 只能使用配發的 IP %s", vmid, address)


def _update(firewall: Any, vmid: int, address: str | None, *, ours: bool) -> None:
    """既有的 ipset：補上現在的 IP、拿掉平台以前寫的舊 IP，管理員加的其他位址不動。"""
    if address is None:
        if ours and settings.FIREWALL_IPFILTER_ENABLED:
            # 這台已經不是「IP 由平台寫進去」的機器，繼續限制只會讓它斷網
            firewall.ipset(IPSET).delete(force=1)
            logger.warning("機器 %s: 不再符合限制來源 IP 的條件，移除 %s", vmid, IPSET)
        return
    entries = firewall.ipset(IPSET).get() or []
    # 先加新的再刪舊的，中間不會有空的 ipset
    if all(entry["cidr"] != address for entry in entries):
        firewall.ipset(IPSET).post(cidr=address, comment=_ENTRY_COMMENT)
        logger.info("機器 %s: net0 可使用的 IP 更新為 %s", vmid, address)
    for entry in entries:
        if entry.get("comment") == _ENTRY_COMMENT and entry["cidr"] != address:
            firewall.ipset(IPSET)(entry["cidr"]).delete()


# ─── 哪些機器可以套用 ────────────────────────────────────────────────────────


def _written_address(
    node: str, vmid: int, resource_type: ResourceType, told: bool | None
) -> tuple[str | None, bool | None]:
    """（平台配發而且寫進機器設定的 IP, 機器會不會套用它）；沒有這種 IP 就回 None。

    第二個值 None 代表確認不了。只看平台的紀錄與 PVE 設定，不看機器自己回報的 IP：
    那正是要防的人改得到的。``told`` 是建機的呼叫端已經知道的答案（只有 VM 用得到：
    容器的 IP 由 PVE 寫進去，和 cloud-init 無關）。
    """
    from app.core.db import engine

    if resource_type == "qemu" and told is False:
        return None, False
    with Session(engine) as session:
        address = resource_repo.get_allocated_ip_address(session=session, vmid=vmid)
        if address is None:
            return None, False
        if resource_type == "lxc" or told is not None:
            applied: bool | None = True
        else:
            applied = _applies_cloud_init(session, vmid)
    config = proxmox_service.get_config(node, vmid, resource_type)
    written = (
        _lxc_address(config) if resource_type == "lxc" else _cloud_init_address(config)
    )
    if written == address:
        return address, applied
    if resource_type == "qemu" and told:
        logger.warning(
            "機器 %s: 來源範本有 cloud-init，PVE 設定裡卻沒有會套用配發 IP %s 的內容"
            "（cloud-init 磁碟、登入密碼、固定 IP 缺一不可），沒有限制它的來源 IP",
            vmid,
            address,
        )
    return None, False


def _applies_cloud_init(session: Session, vmid: int) -> bool | None:
    """VM 裡有沒有會套用平台設定的 cloud-init／cloudbase-init；確認不了回 None。

    來源範本偵測到沒有，就是沒有。範本更新後會換 VMID，那時查不到當初的範本，改看
    機器自己的紀錄：建機時一定會記下平台金鑰，登入密碼則只有來源範本有 cloud-init
    時才寫、才有紀錄（``password_policy``）。例外是教學環境的「自訂來源」，那條建機
    路徑不看範本、一律寫密碼，所以它的密碼紀錄不能當成有 cloud-init。
    """
    updating = template_repo.get_updating_template_by_source_vmid(
        session=session, source_vmid=vmid
    )
    if updating is not None:
        # 範本更新中的暫存母機：內容就是那個範本，平台沒有另外替它設密碼
        return updating.password_settable
    resource = get_with_trashed(session, Resource, vmid)
    if resource is None:
        return _new_machine_applies(session, vmid)
    settable = _source_template_settable(session, resource)
    if settable is False or _credentials_changed(session, resource):
        return settable
    if resource.login_password_encrypted or resource.login_password_hash:
        return True if _password_implies_cloud_init(session, resource) else settable
    return False if resource.ssh_public_key else settable


def _new_machine_applies(session: Session, vmid: int) -> bool | None:
    """還沒登記、建機的呼叫端也沒說來源有沒有 cloud-init 的機器。

    班級與快速練習的機器由 IP 預留鍵查得到是哪個節點，也就知道來源範本；其他的
    沒有紀錄可查。PVE 的設定不能當證據：``cipassword`` 與 cloud-init 磁碟會跟著母機
    複製過來。
    """
    key = _reservation_key(session, vmid)
    if key is None:
        return None
    node = ip_management_service.machine_node_for_reservation(session, key)
    if node is None:
        return None
    template = password_policy.find_template(
        session,
        template_id=node.source_template_id,
        pve_vmid=int(node.custom_image_ref) if node.custom_image_ref else None,
    )
    return None if template is None else template.password_settable


def _password_implies_cloud_init(session: Session, resource: Resource) -> bool:
    """這台的建機路徑是不是只在來源範本有 cloud-init 時才寫密碼。"""
    key = _reservation_key(session, resource.vmid)
    if key is None:
        # 班級的機器都有預留鍵；早期沒有的看不出是不是自訂來源
        return resource.batch_job_id is None
    node = ip_management_service.machine_node_for_reservation(session, key)
    return node is not None and node.source_type == "template"


def _reservation_key(session: Session, vmid: int) -> str | None:
    return session.exec(
        select(IpAllocation.reservation_key).where(IpAllocation.vmid == vmid)
    ).first()


def _credentials_changed(session: Session, resource: Resource) -> bool:
    """建機之後從平台改過密碼或金鑰。

    沒有 cloud-init 的機器也按得了「重設密碼」，一樣會留下密碼紀錄，之後就不能再拿
    紀錄推斷建機當時的情況。
    """
    return (
        session.exec(
            select(AuditLog.id)
            .where(
                AuditLog.vmid == resource.vmid,
                AuditLog.action == AuditAction.credential_update.value,
                AuditLog.created_at >= resource.created_at,
            )
            .limit(1)
        ).first()
        is not None
    )


def _source_template_settable(session: Session, resource: Resource) -> bool | None:
    """來源範本偵測到的結果（後來才刪掉的也算）；確定不了是不是當初那個範本就回 None。

    PVE 會把空出來的 VMID 再發出去，所以同一個 VMID 要能確定機器建立時就是這個範本：
    更新過的範本是中途才搬到現在的 VMID，只有在機器建立後都沒再動過才確定。
    """
    if resource.template_id is None:
        return None
    unchanged_since = col(VMTemplate.updated_at) <= resource.created_at
    return session.exec(
        with_trashed(
            select(VMTemplate.password_settable).where(
                VMTemplate.pve_vmid == resource.template_id,
                VMTemplate.created_at <= resource.created_at,
                or_(
                    and_(
                        unchanged_since, VMTemplate.status != VMTemplateStatus.deleted
                    ),
                    and_(not_(unchanged_since), VMTemplate.version == 1),
                ),
            )
        )
    ).first()


def _lxc_address(config: dict[str, Any]) -> str | None:
    """PVE 開機時寫進容器的固定 IP；``unmanaged`` 的容器 PVE 不會幫它設定網路。"""
    if config.get("ostype") == "unmanaged":
        return None
    return _static_ip(config.get("net0"))


def _cloud_init_address(config: dict[str, Any]) -> str | None:
    """cloud-init 會套用的固定 IP。

    ``ipconfig0`` 每台 VM 都會寫，光有它不代表機器讀得到，要和 ``cipassword``、
    cloud-init 磁碟同時存在才算數。這只是必要條件：``cipassword`` 可能是從母機複製
    來的，教學環境的「自訂來源」更是不看範本一律會寫，所以還要 ``_applies_cloud_init``。
    """
    from app.services.template.template_service import has_cloud_init_drive

    if not config.get("cipassword") or not has_cloud_init_drive(config):
        return None
    return _static_ip(config.get("ipconfig0"))


def _static_ip(value: Any) -> str | None:
    """``name=eth0,ip=10.0.0.5/24,gw=…`` 裡的 IP；dhcp／manual 或沒有就回 None。"""
    for part in str(value or "").split(","):
        key, _, raw = part.partition("=")
        if key.strip() == "ip" and raw not in ("dhcp", "manual"):
            return raw.partition("/")[0].strip() or None
    return None


__all__ = ["IPSET", "sync"]
