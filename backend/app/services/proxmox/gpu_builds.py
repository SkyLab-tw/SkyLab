"""正在替申請單建、卡已經掛上去，但申請單還沒記下 VMID 的機器。

建機時 ``hostpci`` 一寫進設定，PVE 的用量就看得到那張卡；申請單的 VMID 要等磁碟擴充、
防火牆與開機都做完，才由排程寫回資料庫。這段期間同一份需求會同時出現在「PVE 已用」和
「還沒建機的申請」兩邊。worker 會同時建好幾台，兩邊都算的話，名額剛好夠的下一台會被
擋下來。這裡把兩邊對起來，名額只算 PVE 上的那一份。

VMID 和申請單在寫回之前沒有直接的對應，只能用名稱、節點、規格與平台的登記狀態來認。
對不起來的一律照舊兩邊都算：寧可暫時少看到一個名額，也不能把答應給別人的卡再給出去。
"""

import uuid
from collections.abc import Iterable, Sequence
from typing import Any

from sqlmodel import Session, col, select

from app.models import (
    IpAllocation,
    Resource,
    ResourceOperationLease,
    VMProvisioningStatus,
    VMRequest,
)
from app.models.trash import with_trashed
from app.schemas.gpu import GPUUsageInfo

# 依申請單建機時握著的租約名稱（scheduling/coordinator、provisioning_service）
_REQUEST_BUILD_OPERATION = "provision"


def split_attached_requests(
    session: Session, requests: Iterable[Any], usage: Sequence[GPUUsageInfo]
) -> tuple[list[Any], frozenset[int]]:
    """把 ``requests`` 分成「還要另外預留名額的」和「卡已經在 PVE 用量裡的」。

    ``requests`` 是要同一張卡、還沒記下 VMID 的申請；``usage`` 是那張卡在 PVE 上的
    用量，要在讀完 ``requests`` 之後才掃描（見 ``free_slots_by_node``）。回傳前者，
    以及後者正在建的 VMID。
    """
    requests = list(requests)
    building = [
        request
        for request in requests
        if getattr(request, "provisioning_status", None) == VMProvisioningStatus.running
    ]
    holders = {
        int(info.vmid): info
        for info in usage
        if any(_could_be_for(info, request) for request in building)
    }
    if not holders:
        return requests, frozenset()

    # 這兩支查詢的順序不可對調：登記資源、連結 IP、寫回申請單在同一個交易裡。先看登記
    # 狀態，中間才完成的那台還會出現在第二支查詢；反過來兩支都看不到它，又會算成兩份
    unregistered = _unregistered_vmids(session, holders)
    recorded = _recorded_vmids(session, [request.id for request in building])

    attached = {
        request_id: vmid for request_id, vmid in recorded.items() if vmid in holders
    }
    available = sorted(unregistered - set(attached.values()))
    # 名稱可以重複，所以一台只抵一張申請；條件寫得越明確的越先配
    for request in sorted(building, key=_unspecified_count):
        if request.id in recorded:
            continue
        vmid = next(
            (item for item in available if _could_be_for(holders[item], request)), None
        )
        if vmid is not None:
            attached[request.id] = vmid
            available.remove(vmid)

    waiting = [
        request for request in requests if getattr(request, "id", None) not in attached
    ]
    return waiting, frozenset(attached.values())


def _target_node(request: Any) -> str:
    return str(request.assigned_node or request.desired_node or "")


def _could_be_for(info: GPUUsageInfo, request: Any) -> bool:
    """只看名稱、節點與規格，這台機器可不可能是替這張申請建的。"""
    hostname = str(request.hostname or "").strip()
    node = _target_node(request)
    return (
        bool(hostname)
        and info.vm_name == hostname
        and (not node or info.node == node)
        # 沒指定規格的申請由建機流程自動挑，掛上的是哪一種都可能
        and (not request.gpu_mdev_profile or info.mdev_type == request.gpu_mdev_profile)
    )


def _unspecified_count(request: Any) -> int:
    return (not request.gpu_mdev_profile) + (not _target_node(request))


def _unregistered_vmids(session: Session, vmids: Iterable[int]) -> set[int]:
    """這些 VMID 裡，平台正在依申請單建、還沒登記成資源的。

    建機前會先提交 IP 配發，登記資源時才連結，所以管理員自己在 PVE 建的機器（沒有
    配發紀錄）和已經有主人的機器都不算，在資源回收桶裡的也有主人。直接建立與範本克隆
    沒有申請單，它們到登記完為止都握著別的名稱的租約。
    """
    found = set(
        session.exec(
            select(IpAllocation.vmid).where(
                col(IpAllocation.vmid).in_(list(vmids)),
                col(IpAllocation.resource_vmid).is_(None),
            )
        ).all()
    )
    if not found:
        return set()
    registered = session.exec(
        with_trashed(select(Resource.vmid).where(col(Resource.vmid).in_(found)))
    ).all()
    without_request = session.exec(
        select(ResourceOperationLease.vmid).where(
            col(ResourceOperationLease.vmid).in_(found),
            col(ResourceOperationLease.operation) != _REQUEST_BUILD_OPERATION,
        )
    ).all()
    return {
        int(vmid)
        for vmid in found - set(registered) - set(without_request)
        if vmid is not None
    }


def _recorded_vmids(
    session: Session, request_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    """讀出申請單之後才建好、現在已經記下 VMID 的申請。"""
    rows = session.exec(
        select(VMRequest.id, VMRequest.vmid).where(
            col(VMRequest.id).in_(request_ids), col(VMRequest.vmid).is_not(None)
        )
    ).all()
    return {request_id: int(vmid) for request_id, vmid in rows if vmid is not None}
