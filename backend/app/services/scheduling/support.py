from __future__ import annotations

import logging
from typing import Any

from sqlmodel import Session, col, select

from app.exceptions import ProxmoxError
from app.models import (
    IpAllocation,
    Resource,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.trash import with_trashed
from app.repositories import resource as resource_repo
from app.repositories import vm_request as vm_request_repo
from app.services.proxmox import proxmox_service
from app.services.resource import operation_lease_service
from app.services.scheduling import policy as scheduling_policy

logger = logging.getLogger(__name__)


# 與 operations 共用同一個類別：呼叫端 catch 這個名字時，才接得到
# find_resource(strict=True) 丟出來的例外
ProxmoxConnectionUnavailableError = proxmox_service.ProxmoxConnectionUnavailableError


def find_resource_strict(vmid: int) -> dict[str, Any]:
    """依 VMID 找 pool 內的機器；確定不在任何 PVE 上時才回報找不到。

    直接委派給 ``proxmox_service.find_resource(vmid, strict=True)``。
    非嚴格模式在多連線時會略過連不上的那條，那條上的機器全都變成
    NotFoundError；排程器把 NotFoundError 當成「機器被刪了」（清掉
    Resource 重新 clone、或把申請單標 failed），所以一律用嚴格模式：有連線
    （含停用中的）答不出來，或機器還在停用的連線上、pool 之外時，丟
    ProxmoxConnectionUnavailableError（ProxmoxError 子類），讓呼叫端略過這一輪、
    之後再判斷。同一 VMID 出現在多個連線時丟一般的 ProxmoxError，不猜是哪一台。
    """
    return proxmox_service.find_resource(vmid, strict=True)


def _template_vmids(session: Session) -> set[int]:
    """平台登記中的範本相關 VMID（範本本身與更新循環的暫存母機）。

    資源回收桶裡的範本也算：母機還在 PVE 上，一樣不能被申請單認領。
    """
    vmids: set[int] = set()
    for template in session.exec(
        with_trashed(
            select(VMTemplate).where(VMTemplate.status != VMTemplateStatus.deleted)
        )
    ).all():
        for vmid in (
            getattr(template, "pve_vmid", None),
            getattr(template, "source_vmid", None),
        ):
            if vmid is not None:
                vmids.add(int(vmid))
    return vmids


def find_existing_resource_for_request(
    *,
    session: Session,
    request: VMRequest,
) -> dict | None:
    """Find an unclaimed Proxmox guest matching an approved request.

    認領的前提是「這台機器沒有主人」：同名（完全相同）、同型別，而且
    Proxmox 上這個 VMID 在 ``resources`` 裡沒有屬於別人的紀錄。少了最後
    這條，兩位使用者填同一個 hostname 時，後面那張申請單會直接把別人的
    機器認領過去 —— 對方的機器連同資料就這樣換了主人。

    已有資源列的機器只有資源列的 ``request_id`` 等於這張單才認領：正常
    建機時資源列與申請單的 vmid 在同一筆交易寫入，已登記而這張單沒有
    vmid 的機器一定不是這張單建的（例如申請人自己的範本克隆或班級機
    器），即使擁有者相同也不能認領。

    沒有資源列的機器還要看得到佈建階段配給這個 VMID 的 IP 分配
    （purpose 為 vm／lxc）：只有 plan 成功才會有這筆配發。沒有這筆
    配發的同名機器是未登記的基礎設施機器，不是這張單的半成品。

    清單有任何一條連線列不出來時拋 ``ProxmoxConnectionUnavailableError``
    而不是回 None：呼叫端把 None 當成「沒有可認領的機器」直接重新建機，
    連線恢復後那台半成品就成了沒人管的機器。
    """
    expected_type = scheduling_policy.resource_type_for_request(request)
    expected_hostname = str(request.hostname or "").strip()
    if not expected_hostname:
        # 沒有可比對的名字就不認領，否則會撿到任何一台同型別機器
        return None
    claimed_vmids = {
        int(item.vmid)
        for item in session.exec(
            select(VMRequest).where(
                VMRequest.status == VMRequestStatus.approved,
                VMRequest.vmid.is_not(None),
                VMRequest.id != request.id,
            )
        ).all()
        if item.vmid is not None
    }
    template_vmids = _template_vmids(session)
    # 資源回收桶裡的機器還在 PVE 上、資源列卻查不到，看起來也像「沒有主人」：
    # 認領它會在補建資源列時撞上同一個 VMID，申請單每個 tick 重試卡住
    trashed_vmids = resource_repo.trashed_vmids(session=session)
    try:
        resources = proxmox_service.list_all_resources(require_complete=True)
    except ProxmoxError as exc:
        # 部分連線列不出來時清單不是完整的；不可把沒列到的機器當成不存在
        raise ProxmoxConnectionUnavailableError(
            f"Cannot confirm whether a resource exists for request {request.id}: "
            "a Proxmox connection could not be listed"
        ) from exc
    for resource in resources:
        if str(resource.get("type") or "") != expected_type:
            continue
        if str(resource.get("name") or "") != expected_hostname:
            continue
        # 範本（轉換後母機的 Resource 已移除，看起來像「沒有主人」）不能
        # 認領：對範本開機一定失敗，申請單會每個 tick 重試卡住
        if resource.get("template") == 1:
            continue
        vmid = int(resource.get("vmid"))
        if vmid in claimed_vmids or vmid in template_vmids or vmid in trashed_vmids:
            continue
        # 租約還擋著的 VMID：PVE 可能還在建它，或是建到一半、等著被租約對帳刪掉的
        # 機器。對帳用的條件（同名、同型別、沒人登記）和這裡一樣，認領下去會留下一筆
        # 指向已刪除機器的資源列。圍欄從建立一直留到對帳結束，擋在這裡就不會重疊
        if operation_lease_service.blocks_vmid(session, vmid):
            logger.info(
                "Not adopting vmid=%s for request %s: its previous operation is "
                "not settled yet",
                vmid, request.id,
            )
            continue
        tracked = _tracked_resource(session=session, vmid=vmid)
        if tracked is not None and getattr(tracked, "request_id", None) != request.id:
            logger.warning(
                "Refusing to adopt vmid=%s for request %s: it is already "
                "tracked for request %s (owner %s)",
                vmid, request.id, getattr(tracked, "request_id", None),
                getattr(tracked, "user_id", None),
            )
            continue
        if tracked is None and not _has_planned_ip_allocation(session, vmid):
            # 沒有資源列、也沒有佈建階段配過的 IP：這台不是這張單 plan
            # 出來的半成品，而是未登記的基礎設施機器。只憑名稱認領下去，
            # 呼叫端還會把查不到 IP 分配的它當半成品刪掉。
            logger.warning(
                "Refusing to adopt untracked vmid=%s for request %s: no IP "
                "allocation from a provisioning plan for this VMID",
                vmid, request.id,
            )
            continue
        # list_all_resources() 已依各連線自己的 pool 過濾，這裡不需再比對
        return resource
    return None


def _tracked_resource(*, session: Session, vmid: int) -> Resource | None:
    """這個 VMID 在 ``resources`` 裡的紀錄；沒有紀錄回 None。"""
    return resource_repo.get_resource_by_vmid(session=session, vmid=vmid)


def _has_planned_ip_allocation(session: Session, vmid: int) -> bool:
    """這個 VMID 是否有佈建階段（plan_provision）配過的 IP。

    只有 plan 成功才會寫這筆配發（purpose 為 vm／lxc）；機器永久刪除後
    的 ``released`` 列不算，否則 VMID 被重用時舊配發會讓未登記的機器
    看起來像半成品。
    """
    result = session.exec(
        select(IpAllocation).where(
            IpAllocation.vmid == vmid,
            col(IpAllocation.purpose).in_(("vm", "lxc")),
        )
    )
    return result.first() is not None


def mark_request_runtime_error(
    *,
    session: Session,
    request_id,
    message: str,
) -> None:
    """Persist a provisioning failure while retaining capacity warnings."""
    request = vm_request_repo.get_vm_request_by_id(
        session=session,
        request_id=request_id,
        for_update=True,
    )
    if not request:
        return
    vm_request_repo.update_vm_request_provisioning(
        session=session,
        db_request=request,
        vmid=request.vmid,
        assigned_node=request.assigned_node,
        desired_node=request.desired_node,
        actual_node=request.actual_node,
        placement_strategy_used=request.placement_strategy_used,
        provisioning_status=VMProvisioningStatus.failed,
        provisioning_error=message[:500],
        commit=False,
    )
    if any(
        keyword in message.lower()
        for keyword in ("no feasible", "capacity", "no node", "cannot fit")
    ):
        request.resource_warning = message[:500]
        session.add(request)
    session.commit()


__all__ = [
    "ProxmoxConnectionUnavailableError",
    "find_existing_resource_for_request",
    "find_resource_strict",
    "mark_request_runtime_error",
]
