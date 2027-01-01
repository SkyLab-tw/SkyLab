"""判斷一筆沒有人在等的 PVE 任務圍欄能不能解除。

操作租約在送出 PVE 任務前寫下圍欄、確認任務結束才拿掉（見
``operation_lease_service``）。等到逾時、程式被中止、或根本不知道任務有沒有開始
時，圍欄會留著擋住那台機器。這裡去問 PVE 現在的狀況：

* 有 UPID：問那個任務結束了沒。
* 沒有 UPID（送出後沒收到回應）：過了沉澱時間之後，看機器還在不在、那個節點上
  有沒有和它有關的任務在跑。都沒有就代表沒有東西會再動它。
* 建立新機器的圍欄：任務結束不等於沒事，機器可能已經建出來卻沒有人知道。沒人
  認領的要刪掉，IP 也在確認機器不存在之後才放。

問不到 PVE 時一律拋例外，由呼叫端保留圍欄：不能把「不知道」當成「沒有」。
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

from proxmoxer.core import ResourceException
from sqlmodel import Session, or_, select

from app.exceptions import ProxmoxError
from app.infrastructure.proxmox import get_connection_id_for_node, operations
from app.models import (
    IpAllocation,
    Resource,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.trash import with_trashed
from app.repositories import proxmox_connection as proxmox_connection_repo
from app.services.network import ip_management_service

logger = logging.getLogger(__name__)

# 送出後沒收到回應的請求，要多久才能相信「PVE 清單上沒有就是沒有」。請求本身的
# 逾時不到一分鐘，PVE 收到後幾秒內就會開任務並寫下設定檔，10 分鐘很寬。
UNKNOWN_SETTLE_SECONDS = 600.0
# 刪除半成品失敗後，隔多久再試；每次加倍
_RECLAIM_RETRY_SECONDS = 600.0
_RECLAIM_RETRY_MAX_SECONDS = 6 * 3600.0

# 開著主控台也是 PVE 任務，但不會改動機器
_CONSOLE_TASK_TYPES = frozenset(
    {"vncproxy", "vncshell", "termproxy", "spiceproxy", "spiceshell"}
)
# 複製任務掛在來源機器的 VMID 底下，看不出要建立的是哪一台
_CLONE_TASK_TYPES = frozenset({"qmclone", "vzclone"})
# PVE 在設定檔還沒寫完（複製、建立），或磁碟刪完、設定檔還沒拿掉（刪除）時上的鎖
_HALFWAY_LOCKS = frozenset({"clone", "create", "destroyed"})


class FenceState(Enum):
    PENDING = "pending"
    SETTLED = "settled"
    # 任務結束了，但留下一台沒人認領的新機器
    ABANDONED = "abandoned"


@dataclass(frozen=True)
class FenceVerdict:
    state: FenceState
    # 只有 ABANDONED 才有：那台機器在 /cluster/resources 的條目
    guest: dict | None = None
    # 要建立的機器不存在，也沒人登記這個 VMID：配給它的 IP 可以放了。只有搶到這一列
    # 的人才能放（見 ``release_leftover_ip``），所以這裡只回報
    ip_unused: bool = False
    # 已知 UPID 的任務結束時，exitstatus 是否為 OK；查不到成功與否時為 None。
    # 關機任務逾時放手後要補寫 onboot 的判斷只認這個，失敗的任務不可補寫。
    task_exit_ok: bool | None = None


def inspect_fence(
    session: Session,
    item: dict,
    *,
    vmid: int,
    expires_at: datetime,
    now: datetime,
    task_status: Callable[[str, str], dict],
) -> FenceVerdict:
    """這筆圍欄現在的結論。只讀不寫；問不到 PVE 時拋例外。

    問 PVE 要時間，這段期間別的行程可能已經把同一列結清、VMID 也配給了新機器。
    所以結論只對問的當下那一列成立，呼叫端要先確認那一列沒變才能照著做。
    """
    is_over, task_exit_ok = _task_is_over(
        session,
        item,
        vmid=vmid,
        expires_at=expires_at,
        now=now,
        task_status=task_status,
    )
    if not is_over:
        return FenceVerdict(FenceState.PENDING)
    creates = item.get("creates")
    if creates is None:
        return FenceVerdict(FenceState.SETTLED, task_exit_ok=task_exit_ok)
    return _inspect_created_guest(session, item, creates, vmid=vmid, now=now)


# ─── 任務結束了沒 ───────────────────────────────────────────────────────────


def _task_is_over(
    session: Session,
    item: dict,
    *,
    vmid: int,
    expires_at: datetime,
    now: datetime,
    task_status: Callable[[str, str], dict],
) -> tuple[bool, bool | None]:
    """``(任務是否已結束, exitstatus 是否為 OK)``；後者只有已知 UPID 才有。"""
    task_id = str(item.get("task_id") or "")
    node = str(item.get("node") or "")
    if not item.get("unknown"):
        # 欄位不齊的紀錄看不出是哪個任務，不猜
        if not (task_id and node):
            return False, None
        return _known_task_is_over(node, task_id, task_status)

    # 改版前寫的圍欄沒有送出時間，改從租約到期起算
    submitted_at = _submitted_at(item) or expires_at
    if now < submitted_at + timedelta(seconds=UNKNOWN_SETTLE_SECONDS):
        return False, None
    if item.get("ip_only"):
        # 沒有送出過任務，只剩 IP 要放
        return True, None
    if item.get("creates") is None:
        # 建立與複製在一開始就會寫下新機器的設定檔，刪除到最後才拿掉；
        # PVE 上沒有這台機器，就沒有任務還能動它
        guest = _find_guest(session, vmid, node)
        if guest is None:
            return True, None
        node = node or str(guest["node"])
    return not _has_related_task(node, vmid, item), None


def _known_task_is_over(
    node: str, task_id: str, task_status: Callable[[str, str], dict]
) -> tuple[bool, bool | None]:
    try:
        status = task_status(node, task_id)
    except ResourceException as exc:
        if exc.status_code != 400 or "no such task" not in str(exc):
            raise
        # PVE 只保留最近的任務紀錄，舊的會清掉。清單上也沒有才算結束
        return (
            all(
                task.get("upid") != task_id
                for task in operations.list_running_tasks(node)
            ),
            None,
        )
    if not isinstance(status, dict):
        raise ProxmoxError(f"PVE returned no usable status for task {task_id}")
    if status.get("status") != "stopped":
        return False, None
    return True, status.get("exitstatus") == "OK"


def _has_related_task(node: str, vmid: int, item: dict) -> bool:
    creates = item.get("creates") or {}
    source_vmid = creates.get("source_vmid")
    for task in operations.list_running_tasks(node):
        task_type = str(task.get("type") or "")
        if task_type in _CONSOLE_TASK_TYPES:
            continue
        task_target = str(task.get("id") or "")
        if _mentions(task_target, vmid):
            return True
        if task_type not in _CLONE_TASK_TYPES:
            continue
        if source_vmid is not None and _mentions(task_target, int(source_vmid)):
            return True
        if not item.get("submitted_at"):
            # 改版前的圍欄沒記下在做什麼，任何複製都可能就是它
            return True
    return False


def _mentions(task_target: str, vmid: int) -> bool:
    """任務的 id 通常就是 VMID，也有 ``150@local-lvm`` 這種。"""
    return re.search(rf"(?<!\d){vmid}(?!\d)", task_target) is not None


# ─── 建立到一半的機器 ───────────────────────────────────────────────────────


def _inspect_created_guest(
    session: Session, item: dict, creates: dict, *, vmid: int, now: datetime
) -> FenceVerdict:
    guest = _find_guest(session, vmid, str(item.get("node") or ""))
    claimed = _is_claimed(session, vmid)
    if guest is None:
        return FenceVerdict(FenceState.SETTLED, ip_unused=not claimed)
    if claimed:
        # 排程可能已經把機器認領給原本的申請單
        return FenceVerdict(FenceState.SETTLED)
    if guest.get("status") == "unknown":
        # 節點離線，看不出機器現在的樣子
        return FenceVerdict(FenceState.PENDING)
    # 接下來要等 PVE，不佔著資料庫交易
    session.rollback()
    guest = _as_seen_by_its_node(guest)
    if _is_remnant(guest, str(creates.get("resource_type") or "")):
        # 可能是這次留下的，也可能是別人正在建的，不刪，也不當成別台而丟掉紀錄。
        # 別人建完就會有名稱；殘骸由管理員刪掉之後，下一輪才放 IP
        logger.warning(
            "vmid=%s on %s is an unfinished %s without a name (lock=%s); its IP stays "
            "reserved until PVE completes the machine or an administrator removes it",
            vmid,
            guest.get("node"),
            guest.get("type"),
            guest.get("lock"),
        )
        return FenceVerdict(FenceState.PENDING)
    if not _is_unfinished_creation(guest, item, creates):
        logger.warning(
            "vmid=%s was being created by the platform, but the machine on PVE "
            "(name=%s type=%s status=%s) is not recognizably that one; leaving it "
            "for an administrator",
            vmid,
            guest.get("name"),
            guest.get("type"),
            guest.get("status"),
        )
        return FenceVerdict(FenceState.SETTLED)
    if now < _reclaim_due_at(item, now):
        return FenceVerdict(FenceState.PENDING)
    return FenceVerdict(FenceState.ABANDONED, guest)


def _as_seen_by_its_node(guest: dict) -> dict:
    """這台機器現在的名稱、範本標記、鎖與電源狀態，直接向它的節點讀。

    ``/cluster/resources`` 的 VMID、型別與節點是即時的，名稱與狀態卻是 pvestatd 約
    10 秒統計一次的結果，儲存卡住時更久：剛複製完的機器還叫「VM <vmid>」，號碼剛被
    重複使用時還是前一台的名稱。照著判斷會把自己的半成品當成別台而丟掉紀錄，或反過來
    刪到別台。
    """
    node, vmid, guest_type = str(guest["node"]), int(guest["vmid"]), guest["type"]
    config = operations.get_config(node, vmid, guest_type)
    return {
        **guest,
        "name": str(config.get("hostname" if guest_type == "lxc" else "name") or ""),
        "template": str(config.get("template") or "0") == "1",
        "lock": str(config.get("lock") or ""),
        "status": operations.get_status(node, vmid, guest_type).get("status"),
    }


def _is_remnant(guest: dict, resource_type: str) -> bool:
    """建立或刪除到一半的空殼：上著鎖、連名稱都沒有，看不出是哪一次建的。

    通常 PVE 建立失敗會自己收乾淨；任務行程被殺，或磁碟刪不掉時會留下這種殘骸。
    """
    return (
        guest.get("type") == resource_type
        and not guest["name"]
        and guest["lock"] in _HALFWAY_LOCKS
    )


def _is_unfinished_creation(guest: dict, item: dict, creates: dict) -> bool:
    """這台是不是平台建到一半的那台。會刪機器，任何一項對不上就不算。

    ``guest`` 要先經過 ``_as_seen_by_its_node``。
    """
    name = str(creates.get("name") or "")
    return (
        bool(name)
        and str(guest.get("name") or "") == name
        and guest.get("type") == creates.get("resource_type")
        and not guest.get("template")
        and (guest.get("status") == "stopped" or may_be_running(item))
    )


def may_be_running(item: dict) -> bool:
    """這筆建立紀錄的機器開著時，是不是仍然看得出是平台自己建的那台。

    * ``started``：PVE 確認建好之後，平台送出開機前寫下的。建機行程在登記之前被砍掉
      就會留下這種機器：沒有人看得到它，申請單會另建一台，所以舊的要刪。
    * ``abandoned``：建機流程自己交出來的，可能死在開機那一步。

    兩者都沒有的機器開著，就不是平台開的，留給管理員決定。
    """
    return bool(item.get("started") or item.get("abandoned"))


def failed_creation_left_guest(
    session: Session, vmid: int, node: str, *, resource_type: str, name: str
) -> bool:
    """建立任務失敗之後，PVE 上還有沒有那一次建的機器；問不到 PVE 時拋例外。

    同一個 VMID 底下是別的機器時（送出後才發現號碼被佔用）不算：那台不是這次建的，
    也沒有用到這次配的 IP。看不出是不是別的機器時當成還有，由對帳之後再判斷。
    """
    guest = _find_guest(session, vmid, node)
    if guest is None:
        return False
    guest = _as_seen_by_its_node(guest)
    if _is_remnant(guest, resource_type) or (
        guest["name"] == name and guest.get("type") == resource_type
    ):
        return True
    logger.warning(
        "Creating vmid=%s failed, but PVE has a machine under that VMID which is "
        "not the one being created (name=%s type=%s status=%s); leaving it alone",
        vmid,
        guest.get("name"),
        guest.get("type"),
        guest.get("status"),
    )
    return False


def _is_claimed(session: Session, vmid: int) -> bool:
    """平台上有沒有東西登記著這個 VMID（含資源回收桶裡的）。"""
    statements = (
        select(Resource.vmid).where(Resource.vmid == vmid),
        select(VMTemplate.id).where(
            or_(VMTemplate.pve_vmid == vmid, VMTemplate.source_vmid == vmid),
            VMTemplate.status != VMTemplateStatus.deleted,
        ),
        select(VMRequest.id).where(
            VMRequest.vmid == vmid,
            VMRequest.status == VMRequestStatus.approved,
        ),
    )
    return any(
        session.exec(with_trashed(statement)).first() is not None
        for statement in statements
    )


def release_leftover_ip(session: Session, vmid: int) -> None:
    """放掉沒建成的機器的 IP；不 commit。

    IP 是用 VMID 找的，而圍欄一解除，VMID 就會配給別的機器。呼叫端要在同一個
    交易裡先搶到這個 VMID 的租約列，否則放掉的可能是新機器的 IP。
    """
    ip_management_service.release_ip(session, vmid, restore_reservation=True)


def has_leftover_ip(session: Session, vmid: int, *, allocated_before: datetime) -> bool:
    """這個 VMID 是不是還佔著 IP，平台上卻沒有東西登記它。

    ``allocated_before`` 之後才配的不算：那是剛拿到同一個號碼的另一次建機。
    """
    allocated_at = session.exec(
        select(IpAllocation.allocated_at).where(IpAllocation.vmid == vmid)
    ).first()
    if allocated_at is None or _as_utc(allocated_at) > allocated_before:
        return False
    return not _is_claimed(session, vmid)


def _reclaim_due_at(item: dict, now: datetime) -> datetime:
    attempts = int(item.get("reclaim_attempts") or 0)
    submitted_at = _submitted_at(item)
    if not attempts or submitted_at is None:
        return now
    delay = min(
        _RECLAIM_RETRY_SECONDS * 2 ** (attempts - 1), _RECLAIM_RETRY_MAX_SECONDS
    )
    return submitted_at + timedelta(seconds=delay)


# ─── 共用 ──────────────────────────────────────────────────────────────────


def _find_guest(session: Session, vmid: int, node: str) -> dict | None:
    """PVE 上的這台機器，不套 pool、不略過列不出來的連線（那會拋例外）。"""
    connection_id = get_connection_id_for_node(node) if node else None
    connection_ids: list[int | None]
    if connection_id is not None:
        connection_ids = [connection_id]
    else:
        connection_ids = [
            connection.id
            for connection in proxmox_connection_repo.get_all_connections(session)
        ] or [None]
        # 接下來要等 PVE，不佔著資料庫交易
        session.rollback()
    hit = operations.find_vmid_on_connections(vmid, connection_ids)
    return hit[1] if hit is not None else None


def _submitted_at(item: dict) -> datetime | None:
    raw = item.get("submitted_at")
    if not raw:
        return None
    return _as_utc(datetime.fromisoformat(str(raw)))


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


__all__ = [
    "UNKNOWN_SETTLE_SECONDS",
    "FenceState",
    "FenceVerdict",
    "failed_creation_left_guest",
    "has_leftover_ip",
    "inspect_fence",
    "may_be_running",
    "release_leftover_ip",
]
