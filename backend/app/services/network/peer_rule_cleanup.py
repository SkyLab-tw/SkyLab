"""機器刪除後，清掉其他機器上還指向它的平台連線規則，再放行它的 IP。

平台的機器對機器連線（含課堂與快速練習的拓撲）寫在對方身上的是 IP：A→B 會在 B
留下「來源是 A 的 IP 就放行」。A 刪除時這條規則不會自己消失，IP 一旦配給別人的
新機器，那台就能連進 B。

所以 ``ip_management_service.release_ip`` 只把 IP 標成已釋放、不讓它重新配發，由刪除
佇列的排程每輪呼叫這裡：掃過所有機器、刪掉殘留規則，直到某一輪每台都讀得到、而且
再也找不到殘留，才放行重新配發。途中任何失敗都記 ERROR 並維持原狀，之後重來；連續
失敗時拉長間隔（``_RETRY_DELAYS``），長時間離線的節點不會讓排程每分鐘都卡在這裡。

清掉的規則也可能再回來：還原備份會把規則表換成備份當時的樣子。從平台還原的，在開機
之前就先清那一台（``clean_restored_machine``），工作結束後再重掃；平台不知道的變動
（直接在 PVE 還原或改規則）靠定期的完整掃描。

規則的對端沒有平台紀錄、又問不到它還在不在時，先留著規則並記 ERROR，之後再掃一次；
這種規則用的不是已釋放的 IP，所以不擋其他 IP 放行。
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlmodel import Session, col, or_, select

from app.core.i18n import t
from app.exceptions import ProxmoxError
from app.infrastructure.proxmox import get_proxmox_settings
from app.infrastructure.proxmox.operations import ResourceType
from app.infrastructure.proxmox.reachability import did_not_answer
from app.models import (
    AuditAction,
    AuditLog,
    DeletionRequest,
    DeletionRequestStatus,
    IpAllocation,
    Resource,
    TaskRecord,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.base import get_datetime_utc
from app.models.trash import with_trashed
from app.services.network import firewall_service, ip_management_service
from app.services.proxmox import proxmox_service

logger = logging.getLogger(__name__)

# 釋放後先等一下才掃：讀過舊 IP、正在寫規則的工作在這段時間內會寫完。最久的是整班的
# 連線同步，先算好全班的規則才逐台寫入
_SETTLE_DELAY = timedelta(minutes=5)
# 沒有任何已知的變化也隔一段時間完整掃一次：管理員直接在 PVE 還原機器、改規則，
# 或是寫得比 _SETTLE_DELAY 還久的同步，平台都不會知道
_FULL_SCAN_INTERVAL = timedelta(hours=6)
# 掃描沒有結論時多久之後再掃：第一次失敗下一輪（約一分鐘後）就重來，之後 5 分鐘、
# 15 分鐘，更多次都是 15 分鐘
_RETRY_DELAYS = (timedelta(0), timedelta(minutes=5), timedelta(minutes=15))
# 同時對 PVE 發出的規則查詢數，與拓撲圖相同
_SCAN_WORKERS = 6
# 建立連線的請求寫完規則才寫稽核。還原後的清理看到沒有稽核的規則時，等這麼久再看
# 一次，才認定不是剛好正在建立的連線
_AUDIT_WAIT_SECONDS = 10.0
# 專案改名前的規則備註開頭；連線規則後半段的格式和現在一樣
_LEGACY_PREFIX = "campus-cloud:"

# 哪一台機器上的哪一條規則：(機器 VMID, 方向, 對端 IP, 備註)
_RuleKey = tuple[int, str, str, str]


class _SweepState:
    """這個行程最近一次完整掃完、沒有殘留的那次是什麼時候開始掃的，以及那次的情況。

    行程剛啟動、或上次還有事沒確認完時，時間點是 None：之後一定再掃一次。都只放在
    記憶體裡：重啟或換另一個副本來跑就從頭來過，結果是多掃一次、晚一點刪。
    """

    scanned_at: datetime | None = None
    connections: frozenset[int | None] = frozenset()
    # 那次留下的規則裡，平台沒有配發給任何機器的 IP
    unowned_ips: frozenset[str] = frozenset()
    # 看過一次、還不確定是不是殘留的規則（``_LeftoverCheck``）：上一輪第一次看到的，
    # 加上更早看到、但那台機器之後一直沒處理完（讀不到、刪到一半失敗）的
    suspects: frozenset[_RuleKey] = frozenset()
    # 連續幾次沒有結論、最近那次什麼時候開始掃、最早什麼時候再掃
    failures: int = 0
    failed_at: datetime | None = None
    retry_at: datetime | None = None
    # 這一串失敗裡，已經為了再看一次而提早掃過的可疑規則；又有機器還原完就重新計
    expedited: frozenset[_RuleKey] = frozenset()


@dataclass(frozen=True)
class _Guest:
    vmid: int
    node: str
    resource_type: ResourceType


@dataclass(frozen=True)
class _Machine:
    """平台有登記的機器：現在是誰的、什麼時候建立的。"""

    user_id: uuid.UUID
    created_at: datetime


@dataclass(frozen=True)
class _Ownership:
    """現在每個 IP 是誰的，用來判斷規則裡的位址還算不算數。"""

    released_ips: frozenset[str]
    owner_by_ip: dict[str, int]
    machines: dict[int, _Machine]
    known_vmids: frozenset[int]


def settle_released_ips(session: Session) -> None:
    """清掉指向已刪除機器的規則並放行它們的 IP（排程每輪呼叫一次，不拋例外）。

    ``session`` 只用來取得資料庫連線：查 PVE 的期間不佔著交易。
    """
    now = get_datetime_utc()
    try:
        bind = session.get_bind()
        if not _waiting_to_retry(bind, now):
            _settle(bind, now)
    except Exception:
        _postpone_retry(now)
        logger.exception(
            "清理已刪除機器留在其他機器上的防火牆規則失敗；"
            "已釋放的 IP 暫不重新配發，%s 之後重試",
            _SweepState.retry_at,
        )


def _waiting_to_retry(bind: Any, now: datetime) -> bool:
    """上次沒有結論、還沒到重試的時間；這段期間 IP 照樣扣著。

    扣住 IP 擋不了的變化就不等，先掃一次：又有機器還原完（帶回來的規則指向的 IP 可能
    已經有新主人），留著的規則指向的 IP 剛配給機器，或上一輪第一次看到可疑的規則
    （要再看到一次才刪，這段期間它放行的可能已經是別人的機器）。
    """
    state = _SweepState
    if state.retry_at is None or state.failed_at is None or now >= state.retry_at:
        return False
    with Session(bind) as session:
        restored = session.exec(_restores_since(state.failed_at).limit(1)).first()
        taken = session.exec(_allocated_among(state.unowned_ips)).all()
    # 每個 IP 只讓它提早一次，帶著規則的那台要是一直讀不到，才不會又變成每分鐘掃
    state.unowned_ips = state.unowned_ips.difference(taken)
    if restored is not None:
        # 還原會把刪掉的規則原樣帶回來，同一條規則要能再提早一次。次數跟著還原的
        # 次數走，不會因此每分鐘都掃
        state.expedited = frozenset()
    # 可疑的規則也是每條只提早一次，到這一串失敗結束或又有機器還原為止：刪不掉、
    # 讀不到的規則會一直留在可疑的名單裡（見 ``_settle``），不記下來就每分鐘都掃
    doubted = state.suspects - state.expedited
    state.expedited |= doubted
    return restored is None and not taken and not doubted


def _postpone_retry(now: datetime) -> None:
    """這次沒有結論：記一次失敗，並決定最早什麼時候再掃（到時候一定會掃）。"""
    state = _SweepState
    state.scanned_at = None
    state.retry_at = now + _RETRY_DELAYS[min(state.failures, len(_RETRY_DELAYS) - 1)]
    state.failures += 1
    state.failed_at = now


def _clear_failures() -> None:
    _SweepState.failures = 0
    _SweepState.failed_at = _SweepState.retry_at = None
    _SweepState.expedited = frozenset()


def _settle(bind: Any, now: datetime) -> None:
    keys = proxmox_service.list_connection_keys()
    with Session(bind) as session:
        released = {
            row.id: row.ip_address
            for row in ip_management_service.list_released_ips(
                session, before=now - _SETTLE_DELAY
            )
        }
        if not released and _already_covered(session, now, keys):
            return

    if keys == [None]:
        # 一條啟用中的 PVE 連線都沒有：沒有機器可掃，也沒辦法確認規則清乾淨了
        if released:
            logger.error(
                "沒有啟用中的 PVE 連線，無法確認規則是否清除，已釋放的 IP 暫不重新配發: %s",
                sorted(released.values()),
            )
        return

    guests, problems = _guests_to_scan(bind, keys)
    seen_before = _SweepState.suspects
    scan = _Round(keys, suspected_before=seen_before)
    removed, scan_problems = _remove_leftovers(bind, guests, scan)
    _SweepState.suspects = frozenset(scan.suspects)
    problems += scan_problems
    if problems:
        _postpone_retry(now)
        # 讀不到的那幾台上次留著的規則還在，所以是加上去，不是換掉
        _SweepState.unowned_ips |= scan.unowned_ips
        # 可疑的規則也是：這一輪沒處理完的機器（讀不到、刪到一半失敗），之前看過的
        # 照樣算數。不然下次讀到又變成第一次看到，要多等一輪重試才刪
        carried = frozenset(key for key in seen_before if key[0] not in scan.settled)
        _SweepState.suspects |= carried
        logger.error(
            "有 %s 台機器無法確認是否還有指向已刪除機器的防火牆規則，"
            "已釋放的 IP %s 暫不重新配發，%s 之後重試: %s",
            len(problems),
            sorted(released.values()),
            _SweepState.retry_at,
            "; ".join(problems),
        )
        return
    if removed:
        _clear_failures()
        logger.info("已清掉 %s 條指向已刪除機器的規則，下一輪再確認一次", removed)
        return

    if released:
        with Session(bind) as session:
            freed = ip_management_service.free_released_ips(session, released)
            session.commit()
        logger.info("已確認沒有殘留規則，放行 %s 個 IP 重新配發", freed)
    if scan.unconfirmed:
        _postpone_retry(now)
    else:
        _clear_failures()
    _SweepState.scanned_at = None if scan.unconfirmed or scan.suspects else now
    _SweepState.connections = frozenset(keys)
    _SweepState.unowned_ips = frozenset(scan.unowned_ips)


def _allocated_among(addresses: Iterable[str]) -> Any:
    """``addresses`` 裡已經配發給機器的。"""
    return select(IpAllocation.ip_address).where(
        col(IpAllocation.ip_address).in_(addresses),
        col(IpAllocation.vmid).is_not(None),
    )


def _restores_since(moment: datetime) -> Any:
    """``moment`` 之後結束的還原工作。

    看工作紀錄而不是稽核紀錄：還原好了、開機卻失敗時不一定有完成的稽核。
    """
    from app.services.resource.backup_service import TASK_RESTORE

    return select(TaskRecord.id).where(
        TaskRecord.task_type == TASK_RESTORE,
        col(TaskRecord.finished_at) >= moment,
    )


def _already_covered(session: Session, now: datetime, keys: list[int | None]) -> bool:
    """上次掃完之後，沒有發生會讓留著的規則變成殘留的事。

    - 沒有配發紀錄的機器刪掉時不會留下已釋放的 IP，要靠刪除單才知道該掃。
    - 還原備份會把規則表整份換回備份當時的樣子，早就清掉的規則會跟著回來。
    - 停用中的連線不掃，重新啟用後要補掃它上面的機器。
    - 留著的規則可能指向平台沒有配發的 IP（例如對端的 VMID 早就換成別台機器）；
      這種 IP 一配給機器，那條規則放行的就是別人了。

    行程剛啟動也掃一次，把這套清理上線前就留下的規則一起收掉。
    """
    scanned_at = _SweepState.scanned_at
    if (
        scanned_at is None
        or now - scanned_at >= _FULL_SCAN_INTERVAL
        or not _SweepState.connections.issuperset(keys)
    ):
        return False
    changes = [
        _allocated_among(_SweepState.unowned_ips),
        _restores_since(scanned_at),
        select(DeletionRequest.id).where(
            DeletionRequest.status == DeletionRequestStatus.completed,
            col(DeletionRequest.completed_at) > scanned_at - _SETTLE_DELAY,
            col(DeletionRequest.completed_at) <= now - _SETTLE_DELAY,
        ),
    ]
    return all(session.exec(change.limit(1)).first() is None for change in changes)


# ─── 要掃哪些機器 ────────────────────────────────────────────────────────────


def _guests_to_scan(
    bind: Any, keys: list[int | None]
) -> tuple[list[_Guest], list[str]]:
    """啟用中連線上，平台 pool 內或平台有登記的所有機器（含範本與回收桶裡的）。

    已經有 IP 的 VMID 也算有登記：PVE 克隆一開始就把來源的規則整份複製過去，磁碟複製
    完才放進 pool，平台的資源列更晚才有；IP 則在送出克隆之前就寫好了。漏掉這段期間的
    機器，會在它還帶著規則時就把 IP 放出去。

    任何一條連線列不出來就直接拋出；有登記卻沒列到的，要確認真的不在才略過：帳號
    少了權限時 PVE 只會回一份比較短的清單，不會報錯。
    """
    listed = {key: proxmox_service.list_connection_vms(key) for key in keys}
    # 列完才讀登記：列的途中才開始克隆的，會因為有登記卻沒列到而被發現
    with Session(bind) as session:
        allocated = session.exec(
            select(IpAllocation.vmid).where(col(IpAllocation.vmid).is_not(None))
        ).all()
        rows = session.exec(
            with_trashed(select(Resource.vmid, Resource.connection_id))
        ).all()
    # 只有 IP、還沒有資源列的不知道在哪條連線，當成任何一條都可能
    registered: dict[int, int | None] = {
        **{vmid: None for vmid in allocated if vmid is not None},
        **dict(rows),
    }

    guests: list[_Guest] = []
    for key, vms in listed.items():
        pool = get_proxmox_settings(key).pool_name
        for vm in vms:
            vmid = int(vm["vmid"])
            if vm.get("pool") == pool or vmid in registered:
                guests.append(
                    _Guest(
                        vmid=vmid,
                        node=vm["node"],
                        resource_type="lxc" if vm.get("type") == "lxc" else "qemu",
                    )
                )

    problems: list[str] = []
    seen = {guest.vmid for guest in guests}
    for vmid, connection_id in registered.items():
        # 停用中的連線不擋：管理員停用後可能不會再啟用，IP 不能因此永遠放不掉
        if vmid in seen or (connection_id is not None and connection_id not in keys):
            continue
        try:
            if proxmox_service.find_vmid_on_connections(vmid, keys) is not None:
                problems.append(f"{vmid}: appeared after the machines were listed")
        except ProxmoxError as exc:
            problems.append(f"{vmid}: {exc}")
    return guests, problems


# ─── 哪些規則是殘留 ──────────────────────────────────────────────────────────


def _peer_of(rule: dict[str, Any]) -> tuple[int, str] | None:
    """平台連線規則的（對方 VMID, 對方 IP）；其他規則（含使用者自訂的）回 None。"""
    comment = rule.get("comment") or ""
    if comment.startswith(_LEGACY_PREFIX):
        comment = firewall_service._CC_PREFIX + comment.removeprefix(_LEGACY_PREFIX)
    parsed = firewall_service._parse_topology_comment(comment)
    if not parsed or parsed["type"] != "connection":
        return None
    if rule.get("type") == "in":
        return parsed["source_vmid"], rule.get("source") or ""
    if rule.get("type") == "out":
        return parsed["target_vmid"], rule.get("dest") or ""
    return None


def _load_ownership(bind: Any) -> _Ownership:
    with Session(bind) as session:
        rows = session.exec(
            select(IpAllocation.ip_address, IpAllocation.purpose, IpAllocation.vmid)
        ).all()
        resources = session.exec(
            with_trashed(select(Resource.vmid, Resource.user_id, Resource.created_at))
        ).all()
        templates = session.exec(
            with_trashed(
                select(VMTemplate.pve_vmid).where(
                    VMTemplate.status != VMTemplateStatus.deleted
                )
            )
        ).all()
    owner_by_ip = {ip: vmid for ip, _purpose, vmid in rows if vmid is not None}
    machines = {
        vmid: _Machine(user_id=user_id, created_at=created_at)
        for vmid, user_id, created_at in resources
    }
    return _Ownership(
        released_ips=frozenset(
            ip
            for ip, purpose, _vmid in rows
            if purpose == ip_management_service.RELEASED_PURPOSE
        ),
        owner_by_ip=owner_by_ip,
        machines=machines,
        known_vmids=frozenset([*owner_by_ip.values(), *machines, *templates]),
    )


class _Round:
    """一輪掃描裡大家共用的事實，以及決定之後什麼時候要再掃的發現（``_SweepState``）。

    ``unconfirmed`` 是問不到還在不在的對端，``unowned_ips`` 是留著的規則裡目前沒有
    配發給任何機器的 IP，``silent_nodes`` 是這一輪已經等到逾時的節點，``suspects``
    是第一次看到、下一輪再決定的規則，``settled`` 是這一輪規則讀得到、該刪的也都刪完
    的機器。
    """

    def __init__(
        self,
        keys: list[int | None],
        *,
        suspected_before: frozenset[_RuleKey] = frozenset(),
    ) -> None:
        self._keys = keys
        self._gone: dict[int, bool] = {}
        self._suspected_before = suspected_before
        self.unconfirmed: set[int] = set()
        self.unowned_ips: set[str] = set()
        self.silent_nodes: set[str] = set()
        self.suspects: set[_RuleKey] = set()
        self.settled: set[int] = set()

    def suspected_twice(self, key: _RuleKey) -> bool:
        """之前那一次就已經可疑才算；第一次看到的先記下來。"""
        if key in self._suspected_before:
            return True
        self.suspects.add(key)
        return False

    def note_failure(self, node: str, exc: Exception) -> None:
        """節點沒有回應時，這一輪不再逐台等它。"""
        if did_not_answer(exc):
            self.silent_nodes.add(node)

    def is_gone(self, vmid: int) -> bool:
        """這個對端已經不在 PVE 上；問不到時先留著規則。同一輪每台只問一次。

        只問啟用中的連線，和掃描的範圍一致：停用中的連線可能永遠連不上，不能因此
        永遠下不了結論。
        """
        if vmid not in self._gone:
            try:
                found = proxmox_service.find_vmid_on_connections(vmid, self._keys)
                self._gone[vmid] = found is None
            except ProxmoxError as exc:
                logger.error(
                    "無法確認機器 %s 是否還在，先保留其他機器上指向它的防火牆規則，"
                    "之後重試: %s",
                    vmid,
                    exc,
                )
                self._gone[vmid] = False
                self.unconfirmed.add(vmid)
        return self._gone[vmid]


class _LeftoverCheck:
    """判斷一條規則是不是指向已經不在的機器。

    一定要在讀完規則之後才建立：連線的兩端先有機器和配發紀錄、後有規則，反過來會把
    剛建好的連線當成殘留。
    """

    def __init__(self, bind: Any, scan: _Round) -> None:
        self._bind = bind
        self._ownership = _load_ownership(bind)
        self._scan = scan

    def __call__(self, guest_vmid: int, rule: dict[str, Any]) -> bool:
        """``rule`` 寫在 ``guest_vmid`` 這台機器上。"""
        peer = _peer_of(rule)
        if peer is None:
            return False
        vmid, address = peer
        if address in self._ownership.released_ips:
            return True
        owner = self._ownership.owner_by_ip.get(address)
        if owner is not None:
            # 位址已經配給別台：這條規則放行的不是原本說的那台機器
            if owner != vmid:
                return True
            # 規則先寫、稽核後寫：剛建立的連線這一刻也沒有稽核，再看一次才算
            return self._came_with_a_backup(
                guest_vmid, vmid
            ) and self._scan.suspected_twice(
                (guest_vmid, rule["type"], address, rule["comment"])
            )
        if vmid not in self._ownership.known_vmids and self._scan.is_gone(vmid):
            return True
        self._scan.unowned_ips.add(address)
        return False

    def _came_with_a_backup(self, guest_vmid: int, peer_vmid: int) -> bool:
        """VMID 和 IP 都對得上，說的卻是用過同一組號碼、已經刪掉的那台機器。

        兩種號碼都從最小的空號開始發，下一台機器很容易同時拿到兩個；還原舊備份再把
        規則帶回來時，光看號碼分不出來。只查還原過的機器，而且對端要是別人的：同一個
        人的機器之間（課堂與練習的拓撲都是）沒有誰繼承了誰的問題。真的連線是從平台
        建立的，對端建立之後一定留有稽核紀錄。
        """
        guest = self._ownership.machines.get(guest_vmid)
        peer = self._ownership.machines.get(peer_vmid)
        if guest is None or peer is None or guest.user_id == peer.user_id:
            return False
        restored = select(AuditLog.id).where(
            AuditLog.vmid == guest_vmid,
            AuditLog.action == AuditAction.backup_restore.value,
            AuditLog.created_at >= guest.created_at,
        )
        # 內容的寫法見 routes/firewall.create_connection
        connected = select(AuditLog.id).where(
            col(AuditLog.vmid).in_((guest_vmid, peer_vmid)),
            AuditLog.action == AuditAction.firewall_connection_create.value,
            AuditLog.created_at >= peer.created_at,
            or_(
                *(
                    col(AuditLog.details).contains(f"src={source} → dst={target} ")
                    for source, target in (
                        (guest_vmid, peer_vmid),
                        (peer_vmid, guest_vmid),
                    )
                )
            ),
        )
        with Session(self._bind) as session:
            return (
                session.exec(restored.limit(1)).first() is not None
                and session.exec(connected.limit(1)).first() is None
            )


# ─── 掃描與刪除 ──────────────────────────────────────────────────────────────


def _not_asked_again(node: str) -> ProxmoxError:
    return ProxmoxError(f"node {node} already failed to answer in this round")


def _read_rules(guest: _Guest, scan: _Round) -> list[dict[str, Any]] | ProxmoxError:
    if guest.node in scan.silent_nodes:
        return _not_asked_again(guest.node)
    try:
        return firewall_service.list_vm_firewall_rules_strict(
            guest.node, guest.vmid, guest.resource_type
        )
    except ProxmoxError as exc:
        scan.note_failure(guest.node, exc)
        return exc


def _remove_leftovers(
    bind: Any, guests: Iterable[_Guest], scan: _Round
) -> tuple[int, list[str]]:
    """回傳（刪掉的規則數, 每台的失敗原因）；一台失敗不影響其他台。"""
    guests = list(guests)
    with ThreadPoolExecutor(max_workers=_SCAN_WORKERS) as pool:
        read = pool.map(lambda guest: _read_rules(guest, scan), guests)
        scanned = list(zip(guests, read, strict=True))

    removed = 0
    problems: list[str] = []
    is_leftover = _LeftoverCheck(bind, scan)
    for guest, rules in scanned:
        if isinstance(rules, ProxmoxError):
            problems.append(f"{guest.vmid}: {rules}")
            continue
        if not any(is_leftover(guest.vmid, rule) for rule in rules):
            scan.settled.add(guest.vmid)
            continue
        if guest.node in scan.silent_nodes:
            problems.append(f"{guest.vmid}: {_not_asked_again(guest.node)}")
            continue
        try:
            removed += _remove_from(bind, guest, scan)
        except Exception as exc:
            scan.note_failure(guest.node, exc)
            logger.exception(
                "刪除機器 %s 上指向已刪除機器的防火牆規則失敗", guest.vmid
            )
            problems.append(f"{guest.vmid}: {exc}")
        else:
            scan.settled.add(guest.vmid)
    return removed, problems


def _remove_from(bind: Any, guest: _Guest, scan: _Round) -> int:
    def pick(rules: list[dict[str, Any]]) -> dict[str, Any] | None:
        # 規則每重讀一次，配發紀錄也跟著重讀：掃描期間可能剛有新機器、新連線
        is_leftover = _LeftoverCheck(bind, scan)
        return next((rule for rule in rules if is_leftover(guest.vmid, rule)), None)

    removed = firewall_service.delete_picked_rules(
        guest.node, guest.vmid, guest.resource_type, pick
    )
    if removed:
        logger.info(
            "機器 %s: 清掉 %s 條指向已刪除機器的防火牆規則", guest.vmid, removed
        )
    return removed


# ─── 剛從備份還原的機器 ──────────────────────────────────────────────────────


def clean_restored_machine(
    node: str, vmid: int, resource_type: ResourceType
) -> str | None:
    """還原備份把規則表整份換回舊的之後、開機之前，先清掉這台上面的殘留規則。

    不拋例外：清不掉就記 ERROR 並回傳給使用者看的警告（沒有是 None），還原照樣算
    成功；還原工作結束後的定期掃描會再清。對端問不到還在不在而留著的規則也算沒清完，
    一樣要讓使用者知道。只用這次的判斷，不動排程那邊的進度：還原在 worker 執行，和
    排程不是同一個行程。
    """
    from app.core.db import engine

    guest = _Guest(vmid=vmid, node=node, resource_type=resource_type)
    try:
        keys = proxmox_service.list_connection_keys()
        scan = _Round(keys)
        _remove_from(engine, guest, scan)
        if scan.suspects:
            # 多半是備份帶回來的，也可能是還原一結束就有人建立的連線：等它寫完稽核
            time.sleep(_AUDIT_WAIT_SECONDS)
            scan = _Round(keys, suspected_before=frozenset(scan.suspects))
            _remove_from(engine, guest, scan)
    except Exception as exc:
        logger.exception(
            "機器 %s 還原備份之後，清理指向已刪除機器的防火牆規則失敗；"
            "之後的定期掃描會再清",
            vmid,
        )
        return t("firewall.restoredRulesNotCleaned", error=exc)
    if scan.unconfirmed:
        # 每一台問不到的對端，_Round.is_gone 都已經記過 ERROR
        return t(
            "firewall.restoredRulesPeerUnconfirmed",
            vmids=", ".join(str(peer) for peer in sorted(scan.unconfirmed)),
        )
    return None


__all__ = ["clean_restored_machine", "settle_released_ips"]
