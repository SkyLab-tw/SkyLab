"""IP 管理服務 — 子網配置、IP 分配/釋放、系統防護。

設計原則：
- SubnetConfig 為 singleton（id=1），管理者設定一次即啟用 IP 管理
- IpAllocation 以 ip_address 的 UNIQUE 約束確保不重複
- allocate_ip 使用 SELECT ... FOR UPDATE 防止並發衝突
- ensure_subnet_configured() 作為所有 VM/LXC 操作的前置防護
"""

import ipaddress
import itertools
import logging
import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING

from sqlmodel import Session, func, select

from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError
from app.models import ProxmoxConnection, Resource
from app.models.base import get_datetime_utc
from app.models.ip_allocation import IpAllocation
from app.models.subnet_config import (
    SubnetBlockedSubnet,
    SubnetConfig,
    SubnetDnsServer,
)
from app.repositories import resource as resource_repo
from app.schemas.ip_management import join_dns_servers, split_dns_servers

if TYPE_CHECKING:
    from app.models import CourseEnvironmentNode, TeachingClassMachineNode

logger = logging.getLogger(__name__)


# ─── 子網配置 CRUD ──────────────────────────────────────────────────────────


def get_subnet_config(session: Session) -> SubnetConfig | None:
    """取得子網配置（singleton）"""
    return session.get(SubnetConfig, 1)


def _lock_subnet_config(session: Session) -> SubnetConfig | None:
    """鎖住子網配置列（singleton），與 ``allocate_ip``／``reserve_ips`` 用同一把列鎖。

    改 CIDR 或刪除設定前先拿鎖，配發與預留的檢查才不會在對方交易未提交時
    看到舊的結果；對方的 ``SELECT ... FOR UPDATE`` 也會等這裡先提交。
    """
    return session.exec(
        select(SubnetConfig).where(SubnetConfig.id == 1).with_for_update()
    ).first()


def _lease_blocks_vmid(session: Session, vmid: int) -> bool:
    """這個 VMID 現在是否還被未結束的操作租約擋著（clone 等 PVE 任務未結算時算擋著）。

    租約未過期、或 PVE 任務還沒確認結算，代表舊的建機工作可能還在進行，
    不能把綁在它身上的 IP 預留當成孤兒回收。
    """
    from app.services.resource import operation_lease_service

    return operation_lease_service.is_held(session, vmid)


def _resource_exists_including_trashed(session: Session, vmid: int) -> bool:
    """這個 VMID 在平台上有資源列嗎？資源回收桶裡的也算（機器還在 PVE 上）。"""
    return resource_repo.get_resource_with_trashed(session=session, vmid=vmid) is not None


def get_extra_blocked_subnets(config: SubnetConfig | None) -> list[str]:
    """管理員設定的額外封鎖網段（subnet_blocked_subnets，依 position 排序）。"""
    if config is None:
        return []
    return config.blocked_subnet_list


def get_dns_servers(config: SubnetConfig | None) -> str | None:
    """DNS 伺服器組成逗號分隔字串（API 與 PVE nameserver 用）；沒設定回 None。"""
    if config is None:
        return None
    return join_dns_servers(config.dns_server_list)


def _replace_list_rows(
    session: Session,
    config: SubnetConfig,
    *,
    dns_servers: list[str],
    blocked_subnets: list[str] | None,
) -> None:
    """整批換掉子網設定的 DNS／封鎖網段子表。

    先清空並 flush 讓舊列真的刪掉，再插入新列，避免同一個
    (subnet_config_id, position) 主鍵在同一次 flush 裡先插後刪而撞鍵。
    """
    config.dns_server_rows.clear()
    if blocked_subnets is not None:
        config.blocked_subnet_rows.clear()
    session.flush()
    config.dns_server_rows.extend(
        SubnetDnsServer(subnet_config_id=config.id, position=index, address=address)
        for index, address in enumerate(dns_servers)
    )
    if blocked_subnets is not None:
        config.blocked_subnet_rows.extend(
            SubnetBlockedSubnet(subnet_config_id=config.id, position=index, cidr=cidr)
            for index, cidr in enumerate(dict.fromkeys(blocked_subnets))
        )


def blocked_subnet_overlapping(
    lab: ipaddress.IPv4Network, blocked: list[str]
) -> str | None:
    """第一個與實驗室子網重疊的封鎖網段；沒有就回 None（純函式）。

    不是 IPv4 CIDR 的項目（PVE alias / ipset 名稱）無從比對，放行。
    """
    for item in blocked:
        try:
            net = ipaddress.IPv4Network(item.strip(), strict=False)
        except ValueError:
            continue
        if net.overlaps(lab):
            return item.strip()
    return None


def get_forward_port_range(config: SubnetConfig | None) -> tuple[int, int] | None:
    """對外 port 自動配號池；沒有子網設定就沒有池子。"""
    if config is None:
        return None
    return int(config.forward_port_start), int(config.forward_port_end)


def _has_vm_allocations(session: Session) -> bool:
    """是否已有任何 VM/LXC 的 IP 分配（有的話不能改 CIDR 或刪除子網設定）。"""
    return (
        session.exec(
            select(IpAllocation).where(
                IpAllocation.purpose.in_(["vm", "lxc"])  # type: ignore[union-attr]
            )
        ).first()
        is not None
    )


_SYSTEM_PURPOSES = ("subnet_gateway", "gateway_vm", "platform_host")
# 尚未綁到機器的整組預留（綁定後 purpose 會改成 vm／lxc）
_RESERVATION_PURPOSES = ("class_reserved", "quick_practice_reserved")
# 快速練習的預留鍵格式見 quick_practice._ip_reservation_key：quick:<session>:<node>
_QUICK_PRACTICE_KEY_PREFIX = "quick:"
# 機器已經不用、還不能重新配發的 IP：其他機器的防火牆可能還放行這個位址，
# 要等 peer_rule_cleanup 把那些規則清完才刪掉這一列
RELEASED_PURPOSE = "released"


def _quick_practice_holder_label(session: Session, practice_raw: str) -> str:
    from app.models import QuickPracticeSession, User

    owner = "—"
    try:
        practice = session.get(QuickPracticeSession, uuid.UUID(practice_raw))
    except ValueError:
        practice = None
    if practice is not None:
        user = session.get(User, practice.user_id)
        if user is not None:
            owner = user.email
    return t(
        "ipManagement.reservationHolderQuickPractice",
        session=practice_raw,
        owner=owner,
    )


def _reservation_holder_label(session: Session, alloc: IpAllocation) -> str | None:
    """預留列屬於哪個班級／快速練習（給管理員看的錯誤訊息用）；認不出來回 None。"""
    if alloc.teaching_class_id is not None:
        from app.models import TeachingClass

        teaching_class = session.get(TeachingClass, alloc.teaching_class_id)
        if teaching_class is None:
            name = str(alloc.teaching_class_id)
        else:
            name = f"{teaching_class.name}（{teaching_class.code}）"
        return t("ipManagement.reservationHolderClass", name=name)
    key = alloc.reservation_key or ""
    if key.startswith(_QUICK_PRACTICE_KEY_PREFIX):
        practice_raw = key[len(_QUICK_PRACTICE_KEY_PREFIX):].split(":", 1)[0]
        return _quick_practice_holder_label(session, practice_raw)
    return None


def _reservation_holders(session: Session) -> list[str]:
    """還有未綁定預留的班級／快速練習（依出現順序去重）。

    這些預留是依目前網段算出的具體 IP；改 CIDR 或刪除子網設定後它們會落在
    網段外或整筆消失，等班級真的建機時才失敗，所以要先擋下並告訴管理員是誰。
    """
    rows = session.exec(
        select(IpAllocation).where(
            IpAllocation.purpose.in_(_RESERVATION_PURPOSES)  # type: ignore[union-attr]
        )
    ).all()
    holders: list[str] = []
    for row in rows:
        label = _reservation_holder_label(session, row) or (
            row.description or row.purpose
        )
        if label not in holders:
            holders.append(label)
    return holders


def _ip_holder_label(session: Session, alloc: IpAllocation) -> str:
    if alloc.vmid is not None:
        return t("ipManagement.ipHolderVm", vmid=alloc.vmid)
    if alloc.purpose == RELEASED_PURPOSE:
        return t("ipManagement.ipHolderReleased")
    return _reservation_holder_label(session, alloc) or (
        alloc.description or alloc.purpose
    )


def machine_node_for_reservation(
    session: Session, reservation_key: str
) -> "TeachingClassMachineNode | CourseEnvironmentNode | None":
    """預留鍵指的是班級或快速練習裡的哪一台機器；認不出來或節點已經不在回 None。

    鍵的格式見 ``class_capacity_service.class_ip_reservation_key`` 與
    ``quick_practice._ip_reservation_key``。
    """
    from app.models import (
        CourseEnvironmentNode,
        QuickPracticeSession,
        TeachingClassMachineNode,
    )

    is_practice = reservation_key.startswith(_QUICK_PRACTICE_KEY_PREFIX)
    owner_raw, _, node_key = reservation_key.removeprefix(
        _QUICK_PRACTICE_KEY_PREFIX
    ).partition(":")
    try:
        owner_id = uuid.UUID(owner_raw)
    except ValueError:
        return None
    if is_practice:
        practice = session.get(QuickPracticeSession, owner_id)
        if practice is None:
            return None
        return session.exec(
            select(CourseEnvironmentNode).where(
                CourseEnvironmentNode.version_id == practice.environment_version_id,
                CourseEnvironmentNode.node_key == node_key,
            )
        ).first()
    return session.exec(
        select(TeachingClassMachineNode).where(
            TeachingClassMachineNode.class_id == owner_id,
            # 班級的鍵後面還接著學生 id
            TeachingClassMachineNode.node_key == node_key.rpartition(":")[0],
        )
    ).first()


def _system_ip_fields(
    gateway: str, gateway_vm_ip: str, platform_ip: str | None
) -> list[tuple[str, str]]:
    """系統保留 IP 與其標籤 key；主系統 IP 選填，沒填就不列。"""
    fields = [
        (gateway, "ipManagement.gatewayIpLabel"),
        (gateway_vm_ip, "ipManagement.gatewayVmIpLabel"),
    ]
    if platform_ip:
        fields.append((platform_ip, "ipManagement.platformIpLabel"))
    return fields


def _assert_system_ips_available(
    session: Session,
    *,
    gateway: str,
    gateway_vm_ip: str,
    platform_ip: str | None = None,
) -> None:
    """閘道／Gateway VM／主系統 IP 不可是已配發給機器或被預留的位址。

    不先擋的話 ``_reserve_system_ips`` 會撞到 ip_address 的 UNIQUE 約束變成 500。
    原本的系統保留列會整批重建，不算衝突。
    """
    for ip_str, label_key in _system_ip_fields(gateway, gateway_vm_ip, platform_ip):
        normalized = str(ipaddress.IPv4Address(ip_str))
        holder = session.exec(
            select(IpAllocation).where(
                IpAllocation.ip_address.in_({ip_str, normalized})  # type: ignore[attr-defined]
            )
        ).first()
        if holder is None or holder.purpose in _SYSTEM_PURPOSES:
            continue
        raise ConflictError(
            t(
                "ipManagement.systemIpInUse",
                label=t(label_key),
                ip=ip_str,
                holder=_ip_holder_label(session, holder),
            )
        )


def _assert_dns_servers_available(
    session: Session,
    *,
    network: ipaddress.IPv4Network,
    dns_servers: list[str],
) -> None:
    """落在實驗室子網內的 DNS 伺服器不可已配給機器或被預留。

    DNS 位址之後會被配號排除（見 ``_unallocatable_ips``），但已存在的配發
    不會自動移走；存檔時就擋下，避免把 DNS 主機的位址配給機器。
    """
    for ip_str in dns_servers:
        try:
            ip = ipaddress.IPv4Address(ip_str)
        except ValueError:
            continue
        if ip not in network:
            continue
        holder = session.exec(
            select(IpAllocation).where(
                IpAllocation.ip_address.in_({ip_str, str(ip)})  # type: ignore[attr-defined]
            )
        ).first()
        if holder is None:
            continue
        # 系統保留列就是閘道／Gateway VM／主系統本身，DNS 與它們同一台主機是合法的
        if holder.purpose in _SYSTEM_PURPOSES:
            continue
        raise ConflictError(
            t(
                "ipManagement.dnsServerInUse",
                ip=ip_str,
                holder=_ip_holder_label(session, holder),
            )
        )


def upsert_subnet_config(
    session: Session,
    *,
    cidr: str,
    gateway: str,
    bridge_name: str,
    gateway_vm_ip: str,
    platform_ip: str | None = None,
    dns_servers: str | None = None,
    extra_blocked_subnets: list[str] | None = None,
    forward_port_start: int | None = None,
    forward_port_end: int | None = None,
    forward_public_host: str | None = None,
    vlan_tag: int | None = None,
) -> SubnetConfig:
    """設定或更新子網配置，並保留系統 IP。

    若已有 VM/LXC 類型的 IP 分配或班級／快速練習的預留且 CIDR 改變，則拒絕操作；
    閘道／Gateway VM／主系統 IP 撞到已配發或預留的位址時回 409。
    VLAN 只在建立機器時寫進網卡，改了不會回頭改既有機器。
    """
    # 先鎖住子網配置列：配發／預留檢查要看對方已提交的結果，否則 allocate_ip
    # 還沒 commit 的配發會被漏掉，CIDR 仍被改掉
    existing = _lock_subnet_config(session)

    network = ipaddress.IPv4Network(cidr, strict=False)
    system_ips = _system_ip_fields(gateway, gateway_vm_ip, platform_ip)

    # 驗證所有 IP 都在 CIDR 範圍內
    for ip_str, label_key in system_ips:
        ip = ipaddress.IPv4Address(ip_str)
        if ip not in network:
            raise BadRequestError(
                t("ipManagement.ipNotInSubnet", label=t(label_key), ip=ip_str, cidr=cidr)
            )
        # 網段位址與廣播位址也在 ``in`` 判斷之內，但不是能用的主機位址；
        # /31 與 /32 的兩個位址都是主機位址（點對點鏈路），不擋
        if network.prefixlen <= 30 and ip in (
            network.network_address,
            network.broadcast_address,
        ):
            raise BadRequestError(
                t(
                    "ipManagement.ipIsNetworkOrBroadcastAddress",
                    label=t(label_key),
                    ip=ip_str,
                    cidr=cidr,
                )
            )

    # 閘道與 Gateway VM IP 不可相同
    if gateway == gateway_vm_ip:
        raise BadRequestError(t("ipManagement.gatewayIpsMustDiffer"))
    # 主系統 IP 也不可跟閘道或 Gateway VM 共用
    if platform_ip and platform_ip in (gateway, gateway_vm_ip):
        raise BadRequestError(t("ipManagement.platformIpMustDiffer"))

    # 額外封鎖網段會變成每台機器的 out-DROP，而且排在往網關的 ACCEPT 前面；
    # 跟實驗室子網重疊的話，機器連閘道、DNS、其他機器都會被自己擋掉。
    overlapping = blocked_subnet_overlapping(network, extra_blocked_subnets or [])
    if overlapping is not None:
        raise BadRequestError(
            t(
                "ipManagement.blockedSubnetOverlapsLab",
                blocked=overlapping,
                cidr=str(network),
            )
        )

    if existing:
        old_network = ipaddress.IPv4Network(existing.cidr, strict=False)
        if old_network != network:
            # CIDR 改變 → 檢查是否有 VM/LXC 分配
            if _has_vm_allocations(session):
                raise ConflictError(
                    t("ipManagement.cidrChangeBlockedByAllocations")
                )
            holders = _reservation_holders(session)
            if holders:
                raise ConflictError(
                    t(
                        "ipManagement.cidrChangeBlockedByReservations",
                        holders=", ".join(holders),
                    )
                )

    _assert_system_ips_available(
        session,
        gateway=gateway,
        gateway_vm_ip=gateway_vm_ip,
        platform_ip=platform_ip,
    )
    _assert_dns_servers_available(
        session,
        network=network,
        dns_servers=split_dns_servers(dns_servers),
    )

    if existing:

        existing.cidr = str(network)
        existing.gateway = gateway
        existing.bridge_name = bridge_name
        existing.vlan_tag = vlan_tag
        existing.gateway_vm_ip = gateway_vm_ip
        existing.platform_ip = platform_ip
        if forward_port_start is not None:
            existing.forward_port_start = forward_port_start
        if forward_port_end is not None:
            existing.forward_port_end = forward_port_end
        existing.forward_public_host = forward_public_host
        existing.updated_at = get_datetime_utc()
        session.add(existing)
        config = existing
    else:
        config = SubnetConfig(
            id=1,
            cidr=str(network),
            gateway=gateway,
            bridge_name=bridge_name,
            vlan_tag=vlan_tag,
            gateway_vm_ip=gateway_vm_ip,
            platform_ip=platform_ip,
            forward_port_start=forward_port_start or 30000,
            forward_port_end=forward_port_end or 39999,
            forward_public_host=forward_public_host,
        )
        session.add(config)

    session.flush()
    _replace_list_rows(
        session,
        config,
        dns_servers=split_dns_servers(dns_servers),
        # 新建時沒給清單就是空的；更新時 None 代表沿用原本的封鎖網段
        blocked_subnets=(
            extra_blocked_subnets or []
            if existing is None
            else extra_blocked_subnets
        ),
    )
    session.flush()

    # 清除舊的系統 IP 保留並重新建立
    _reserve_system_ips(session, config)

    session.commit()
    session.refresh(config)
    logger.info("子網配置已更新: %s (bridge=%s)", config.cidr, config.bridge_name)
    return config


def delete_subnet_config(session: Session) -> None:
    """刪除子網配置（需先確認無 VM/LXC 分配，也沒有班級／快速練習的預留）"""
    # 先鎖住子網配置列，和 allocate_ip／reserve_ips 序列化，檢查後才刪除
    config = _lock_subnet_config(session)
    if config is None:
        raise BadRequestError(t("ipManagement.subnetConfigNotFound"))

    if _has_vm_allocations(session):
        raise ConflictError(t("ipManagement.subnetConfigDeleteBlocked"))
    holders = _reservation_holders(session)
    if holders:
        raise ConflictError(
            t(
                "ipManagement.subnetConfigDeleteBlockedByReservations",
                holders=", ".join(holders),
            )
        )

    # 刪除所有 IP 分配（含系統保留）
    all_allocs = session.exec(select(IpAllocation)).all()
    for alloc in all_allocs:
        session.delete(alloc)

    session.delete(config)
    session.commit()
    logger.info("子網配置已刪除")


# ─── 系統 IP 保留 ───────────────────────────────────────────────────────────


def _reserve_system_ips(session: Session, config: SubnetConfig) -> None:
    """保留系統級 IP（閘道、Gateway VM、有填時的主系統）。

    先清除既有系統保留，再重新建立。
    """
    old_allocs = session.exec(
        select(IpAllocation).where(
            IpAllocation.purpose.in_(_SYSTEM_PURPOSES)  # type: ignore[union-attr]
        )
    ).all()
    for alloc in old_allocs:
        session.delete(alloc)
    session.flush()

    reserves = [
        (config.gateway, "subnet_gateway", "子網閘道"),
        (config.gateway_vm_ip, "gateway_vm", "Gateway VM"),
    ]
    if config.platform_ip:
        reserves.append((config.platform_ip, "platform_host", "主系統"))
    for ip, purpose, desc in reserves:
        alloc = IpAllocation(
            ip_address=ip,
            purpose=purpose,
            description=desc,
        )
        session.add(alloc)

    session.flush()


# ─── IP 分配與釋放 ──────────────────────────────────────────────────────────


def _unallocatable_ips(
    session: Session, config: SubnetConfig, network: ipaddress.IPv4Network
) -> set[str]:
    """平台明知、但不可配給學生機器的位址：子網內的 DNS 伺服器與 PVE 連線主機。

    閘道／Gateway VM／主系統已由 ``_reserve_system_ips`` 建保留列擋住，這裡
    補上 DNS 與各 PVE 連線的 ``host``／``gateway_ip``（與
    ``publish_target_policy`` 的內部主機清單同一份來源）。只收落在網段
    內的 IPv4；hostname 或網段外位址不影響配號。
    """
    values: list[str] = list(config.dns_server_list)
    for connection in session.exec(select(ProxmoxConnection)).all():
        values.extend(
            value for value in (connection.host, connection.gateway_ip) if value
        )
    unallocatable: set[str] = set()
    for value in values:
        try:
            ip = ipaddress.IPv4Address(str(value).strip())
        except ValueError:
            continue
        if ip in network:
            unallocatable.add(str(ip))
    return unallocatable


def reserve_ips(
    session: Session,
    *,
    teaching_class_id,
    reservation_keys: list[str],
) -> dict[str, str]:
    """Atomically reserve concrete IPs for one complete environment group.

    ``teaching_class_id`` is set for formal classes. Quick-practice sessions use
    globally unique ``quick:<session>:<node>`` keys with a null class id.
    """
    config = session.exec(
        select(SubnetConfig).where(SubnetConfig.id == 1).with_for_update()
    ).first()
    if config is None:
        raise BadRequestError(t("ipManagement.subnetNotConfigured"))

    existing_rows = session.exec(
        select(IpAllocation).where(
            IpAllocation.teaching_class_id == teaching_class_id,
            IpAllocation.reservation_key.in_(reservation_keys),  # type: ignore[union-attr]
        )
    ).all()
    result = {
        str(row.reservation_key): row.ip_address
        for row in existing_rows
        if row.reservation_key
    }
    missing = [key for key in reservation_keys if key not in result]
    if not missing:
        return result

    network = ipaddress.IPv4Network(config.cidr, strict=False)
    allocated = set(session.exec(select(IpAllocation.ip_address)).all())
    # DNS 與 PVE 主機的位址不可預留給學生機器
    allocated |= _unallocatable_ips(session, config, network)
    # 惰性走訪：找到足夠的空位就停，不在 /8 之類的大網段展開整張清單。
    # 只有空位不夠時才會走完整個網段，這時 len(available) 就是真實剩餘數。
    available = list(
        itertools.islice(
            (s for s in map(str, network.hosts()) if s not in allocated),
            len(missing),
        )
    )
    if len(available) < len(missing):
        raise ConflictError(
            t(
                "ipManagement.insufficientIpsForReservation",
                needed=len(missing),
                available=len(available),
            )
        )
    for key, ip_address in zip(missing, available, strict=True):
        session.add(
            IpAllocation(
                ip_address=ip_address,
                purpose=(
                    "class_reserved"
                    if teaching_class_id is not None
                    else "quick_practice_reserved"
                ),
                reservation_key=key,
                teaching_class_id=teaching_class_id,
                description=(
                    f"班級預留 {key}"
                    if teaching_class_id is not None
                    else f"快速練習預留 {key}"
                ),
            )
        )
        result[key] = ip_address
    session.flush()
    return result


def _release_orphaned_bound_row(session: Session, row: IpAllocation) -> bool:
    """綁著 VMID、但沒有資源列、租約也沒擋著的預留，轉成已釋放的保留列。

    建機 worker 在 clone 之前就把預留綁上 VMID 並 commit；行程被強制終止時
    沒有例外處理可還原，預留就一直綁在不存在的機器上，之後也沒有人刪它。
    轉成 ``released`` 後由 ``peer_rule_cleanup`` 確認防火牆規則清完才刪列，
    既不會永遠佔著 IP，也不會在機器可能還在 PVE 上時就重新配發。
    仍有資源列（機器建好了）或租約還擋著（建機還在進行）時不動它。
    """
    if row.vmid is None:
        return False
    if _resource_exists_including_trashed(session, row.vmid):
        return False
    if _lease_blocks_vmid(session, row.vmid):
        return False
    _hold_released_ip(row)
    session.add(row)
    return True


def release_class_reservations(session: Session, teaching_class_id) -> int:
    rows = session.exec(
        select(IpAllocation).where(
            IpAllocation.teaching_class_id == teaching_class_id,
        )
    ).all()
    released = 0
    for row in rows:
        if row.vmid is None:
            session.delete(row)
            released += 1
        elif _release_orphaned_bound_row(session, row):
            released += 1
    session.flush()
    return released


def release_reservations_by_prefix(session: Session, prefix: str) -> int:
    """Release unused group reservations after rollback or final reclaim.

    綁著 VMID 但沒有資源列、租約也沒擋著的孤兒預留，一併轉成已釋放的
    保留列（見 ``_release_orphaned_bound_row``），不然練習回收後就沒人再清它。
    """
    rows = session.exec(
        select(IpAllocation).where(
            IpAllocation.reservation_key.startswith(prefix),  # type: ignore[union-attr]
        )
    ).all()
    released = 0
    for row in rows:
        if row.vmid is None:
            session.delete(row)
            released += 1
        elif _release_orphaned_bound_row(session, row):
            released += 1
    session.flush()
    return released


def allocate_ip(
    session: Session,
    vmid: int,
    purpose: str,
    *,
    reservation_key: str | None = None,
) -> str:
    """為 VM/LXC 分配下一個可用 IP。

    使用 SELECT FOR UPDATE 鎖定 subnet_config 防止並發衝突，
    ip_allocation 表的 UNIQUE 約束作為最終保障。
    """
    # 鎖定 subnet_config 確保串行化
    config = session.exec(
        select(SubnetConfig).where(SubnetConfig.id == 1).with_for_update()
    ).first()
    if config is None:
        raise BadRequestError(t("ipManagement.subnetNotConfigured"))

    if reservation_key:
        reserved = session.exec(
            select(IpAllocation)
            .where(IpAllocation.reservation_key == reservation_key)
            .with_for_update()
        ).first()
        if reserved is None:
            raise ConflictError(t("ipManagement.reservedIpNotFound"))
        if reserved.vmid not in (None, vmid):
            if not _reclaim_stale_class_reservation(session, reserved):
                raise ConflictError(t("ipManagement.reservedIpAlreadyUsed"))
        reserved.vmid = vmid
        reserved.resource_vmid = resource_repo.linked_resource_vmid(session, vmid)
        reserved.purpose = purpose
        reserved.description = f"VMID {vmid}（課程預留）"
        session.add(reserved)
        session.flush()
        return reserved.ip_address

    network = ipaddress.IPv4Network(config.cidr, strict=False)

    # 取得所有已分配的 IP
    allocated = set(
        session.exec(select(IpAllocation.ip_address)).all()
    )
    # DNS 與 PVE 主機的位址不可配給機器
    allocated |= _unallocatable_ips(session, config, network)

    # 遍歷 host IPs（排除 network 和 broadcast）
    for host_ip in network.hosts():
        ip_str = str(host_ip)
        if ip_str not in allocated:
            alloc = IpAllocation(
                ip_address=ip_str,
                purpose=purpose,
                vmid=vmid,
                resource_vmid=resource_repo.linked_resource_vmid(session, vmid),
                description=f"VMID {vmid}",
            )
            session.add(alloc)
            session.flush()
            logger.info("已為 VMID %s 分配 IP %s (purpose=%s)", vmid, ip_str, purpose)
            return ip_str

    raise ConflictError(t("ipManagement.ipPoolExhausted"))


def _restore_reservation(alloc: IpAllocation) -> None:
    """把分配列還原成未使用的預留（purpose／說明的規則與 reserve_ips 相同）。"""
    alloc.vmid = None
    alloc.resource_vmid = None
    if alloc.teaching_class_id is not None:
        alloc.purpose = "class_reserved"
        alloc.description = f"班級預留 {alloc.reservation_key}"
    else:
        alloc.purpose = "quick_practice_reserved"
        alloc.description = f"快速練習預留 {alloc.reservation_key}"


def _owner_gave_up_reservation(session: Session, alloc: IpAllocation) -> bool:
    """這筆預留的主人（班級或快速練習）是不是已經放掉預留、不會再用到它。

    主人放掉預留時只刪得掉還沒綁到機器的（``release_class_reservations``、
    ``release_reservations_by_prefix``）。綁著機器的要等機器的 IP 釋放才輪得到，可能
    晚很久：建機失敗而機器還可能在 PVE 上時，IP 要等租約對帳確認機器不在才放。那時
    再還原成預留就沒有人會刪它，IP 一直少一個，還會擋住之後修改網段。

    班級在兩種時候放掉預留：封存，以及退回規劃中（重設失敗的班級、審核退回、送出
    失敗後的復原）。後者之後是 planning 而且沒有鎖定，重新送出時才鎖定並重新保留。
    快速練習只有回收的時候。

    先鎖住主人那一列再看，兩邊才分得出先後：班級保留與放掉預留之前先鎖自己那一列
    （``class_capacity_service`` 的 ``reserve``、``release``），快速練習先寫下已回收
    才刪預留（``quick_practice._mark_reclaimed``）。這裡先的話，對方接著會刪掉或沿用
    還原好的預留；對方先的話，這裡看到的是它提交之後的樣子。用 ``FOR NO KEY UPDATE``
    （和 UPDATE 取的列鎖同一種），不擋其他交易寫入指向這一列的外鍵，例如建機 worker
    寫資源列。

    主人那一列不在了也算放掉：沒有人會再用、也沒有人會再刪這筆預留。預留鍵看不出
    主人是誰時無從判斷，照舊還原。這兩種情況都不該出現，記 ERROR。
    """
    from app.models import QuickPracticeSession, TeachingClass, TeachingClassStatus

    if alloc.teaching_class_id is not None:
        owner = session.exec(
            select(TeachingClass.status, TeachingClass.locked_at)
            .where(TeachingClass.id == alloc.teaching_class_id)
            .with_for_update(key_share=True)
        ).first()
        if owner is None:
            logger.error(
                "IP %s 的預留 %s 找不到它的班級 %s，不還原成預留",
                alloc.ip_address,
                alloc.reservation_key,
                alloc.teaching_class_id,
            )
            return True
        status, locked_at = owner
        return status == TeachingClassStatus.archived or (
            status == TeachingClassStatus.planning and locked_at is None
        )

    key = alloc.reservation_key or ""
    practice_id: uuid.UUID | None = None
    if key.startswith(_QUICK_PRACTICE_KEY_PREFIX):
        practice_raw = key[len(_QUICK_PRACTICE_KEY_PREFIX) :].split(":", 1)[0]
        try:
            practice_id = uuid.UUID(practice_raw)
        except ValueError:
            practice_id = None
    if practice_id is None:
        logger.error(
            "IP %s 的預留鍵 %s 看不出屬於哪個班級或哪次快速練習，照舊還原成預留",
            alloc.ip_address,
            key,
        )
        return False
    practice = session.exec(
        select(QuickPracticeSession.id, QuickPracticeSession.reclaimed_at)
        .where(QuickPracticeSession.id == practice_id)
        .with_for_update(key_share=True)
    ).first()
    if practice is None:
        logger.error(
            "IP %s 的預留 %s 找不到它的快速練習 %s，不還原成預留",
            alloc.ip_address,
            key,
            practice_id,
        )
        return True
    return practice[1] is not None


def _hold_released_ip(alloc: IpAllocation) -> None:
    """機器已經不用這個 IP，但先把它留在表裡，不讓 ``allocate_ip`` 重新配發。

    平台的機器對機器連線在對方身上寫的是來源／目的 IP。那些規則還在的時候就把
    IP 配給別人，新機器會直接繼承原本機器的存取權。與班級的關聯也一併解除，
    這一列才不會跟著班級刪除或預留回收被提早放掉。
    """
    alloc.description = (
        f"VMID {alloc.vmid} 已釋放，等指向這個 IP 的防火牆規則清完才重新配發"
    )
    alloc.purpose = RELEASED_PURPOSE
    alloc.vmid = None
    alloc.resource_vmid = None
    alloc.reservation_key = None
    alloc.teaching_class_id = None
    # 保留列的 allocated_at 是「從什麼時候開始保留」
    alloc.allocated_at = get_datetime_utc()


def list_released_ips(session: Session, *, before: datetime) -> list[IpAllocation]:
    """``before`` 之前就已釋放、還沒放行重新配發的 IP。"""
    return list(
        session.exec(
            select(IpAllocation).where(
                IpAllocation.purpose == RELEASED_PURPOSE,
                IpAllocation.allocated_at <= before,
            )
        ).all()
    )


def free_released_ips(session: Session, allocation_ids: Iterable[uuid.UUID]) -> int:
    """指向這些 IP 的規則已經清完，刪掉保留列讓 ``allocate_ip`` 可以重新配發。"""
    rows = session.exec(
        select(IpAllocation).where(
            IpAllocation.id.in_(list(allocation_ids)),  # type: ignore[attr-defined]
            IpAllocation.purpose == RELEASED_PURPOSE,
        )
    ).all()
    for row in rows:
        session.delete(row)
    session.flush()
    return len(rows)


def _reclaim_stale_class_reservation(
    session: Session, reserved: IpAllocation
) -> bool:
    """回收一次已被錯誤 VMID 綁定、但沒有對應資源的課程預留列。

    早期批次回滾只以 VMID 查詢，可能把 A 任務的預留列留在 B 的 VMID
    上。這裡只在能證明該 VMID 已屬於同班同學生、但**不同邏輯節點**的
    已登記資源時自動修復；查不到完整關係就維持原本的衝突保護，避免把
    仍在使用的 IP 誤釋放。舊 VMID 完全沒有資源列、租約也沒擋著時，
    視為建機行程中斷留下的孤兒預留，一併還原。
    """
    if (
        not reserved.reservation_key
        or reserved.teaching_class_id is None
        or reserved.resource_vmid is not None
        or reserved.vmid is None
    ):
        return False

    class_raw, separator, remainder = reserved.reservation_key.partition(":")
    node_key, user_separator, user_raw = remainder.rpartition(":")
    if not separator or not user_separator or not node_key:
        return False
    try:
        class_id = uuid.UUID(class_raw)
        user_id = uuid.UUID(user_raw)
    except ValueError:
        return False
    if class_id != reserved.teaching_class_id:
        return False

    resource = session.get(Resource, reserved.vmid)
    if resource is None:
        # 舊的建機工作在 clone 之前就把預留綁上 VMID 並 commit，行程被
        # 強制終止時沒有例外處理可還原，預留就一直綁在不存在的機器上。
        # 沒有任何資源列（回收桶裡的也算有）、租約也沒擋著時，這筆預留
        # 屬於已經死掉的工作，可以還原給這次重試用；租約還擋著（PVE 任務
        # 未結算）就維持衝突，等租約放開再重試。
        if _resource_exists_including_trashed(session, reserved.vmid):
            return False
        if _lease_blocks_vmid(session, reserved.vmid):
            return False
        # _restore_reservation 會把 vmid 設成 None，先記下原本綁定的 VMID 供日誌使用
        orphaned_vmid = reserved.vmid
        _restore_reservation(reserved)
        session.add(reserved)
        session.flush()
        logger.warning(
            "Reclaimed orphaned class IP reservation key=%s bound to VMID=%s "
            "with no resource",
            reserved.reservation_key,
            orphaned_vmid,
        )
        return True
    if (
        resource.teaching_class_id != reserved.teaching_class_id
        or resource.user_id != user_id
        or resource.batch_job_id is None
    ):
        return False

    # Local imports keep this low-level network service independent from the
    # batch service's module import order.
    from app.models import BatchProvisionJob
    from app.services.teaching.student_machine_mapping import machine_node_for_job

    job = session.get(BatchProvisionJob, resource.batch_job_id)
    if job is None or job.teaching_class_id != reserved.teaching_class_id:
        return False
    node = machine_node_for_job(session, job)
    if node is None or node.node_key == node_key:
        # 查不到節點（重試後舊工作已被新工作取代）不代表是另一個節點；
        # 能證明屬於同一個邏輯節點時一樣不是過期預留。兩種情況都維持衝突。
        return False

    _restore_reservation(reserved)
    session.add(reserved)
    session.flush()
    logger.warning(
        "Reclaimed stale class IP reservation key=%s bound to unrelated VMID=%s",
        reserved.reservation_key,
        resource.vmid,
    )
    return True


def link_ip_to_resource(
    session: Session,
    vmid: int,
    *,
    reservation_key: str | None = None,
) -> bool:
    """將成功建立的資源寫回 allocation 的正式 FK。"""
    conditions = [IpAllocation.vmid == vmid]
    if reservation_key is not None:
        conditions.append(IpAllocation.reservation_key == reservation_key)
    allocation = session.exec(select(IpAllocation).where(*conditions)).first()
    if allocation is None:
        return False
    allocation.resource_vmid = vmid
    session.add(allocation)
    session.flush()
    return True


def release_ip(
    session: Session,
    vmid: int,
    *,
    restore_reservation: bool = False,
    reservation_key: str | None = None,
) -> str | None:
    """釋放指定 VMID 的 IP 分配，回傳被釋放的 IP 或 None。

    釋放後不會馬上重新配發，見 ``_hold_released_ip``；還原成原本預留的例外，
    預留只會配給同一個學生（或同一次練習）的同一台機器。預留的主人已經放掉預留
    （練習已回收、班級已封存或退回規劃中）時不還原，照一般的釋放處理，見
    ``_owner_gave_up_reservation``。

    批次課程會讓多個候選任務短暫使用同一個 VMID。回滾時若只用
    ``vmid`` 查詢，可能釋放到另一個任務的預留列；有穩定預留鍵時必須
    同時比對鍵與 VMID，讓失敗任務只能回收自己成功寫入的那一列。
    """
    conditions = [IpAllocation.vmid == vmid]
    if reservation_key is not None:
        conditions.append(IpAllocation.reservation_key == reservation_key)
    alloc = session.exec(select(IpAllocation).where(*conditions)).first()
    if alloc is None:
        logger.debug("VMID %s 無 IP 分配記錄，跳過釋放", vmid)
        return None

    ip = alloc.ip_address
    if (
        restore_reservation
        and alloc.reservation_key
        and not _owner_gave_up_reservation(session, alloc)
    ):
        _restore_reservation(alloc)
    else:
        _hold_released_ip(alloc)
    session.add(alloc)
    session.flush()
    _forget_ssh_host_key(ip)
    logger.info("已釋放 VMID %s 的 IP %s", vmid, ip)
    return ip


def _forget_ssh_host_key(ip: str) -> None:
    """IP 回收後清除 pinned SSH host key，避免新主機因 key 不符被拒連。"""
    try:
        from app.infrastructure.ssh import forget_host_key

        forget_host_key(ip)
    except Exception:
        logger.warning("清除 IP %s 的 SSH host key 失敗（非致命）", ip, exc_info=True)


# ─── 查詢 ──────────────────────────────────────────────────────────────────


def get_all_allocations(session: Session) -> list[IpAllocation]:
    """取得所有 IP 分配記錄"""
    allocs = list(session.exec(select(IpAllocation)).all())
    # 依 IP 數值排序（而非字串排序）
    allocs.sort(key=lambda a: ipaddress.IPv4Address(a.ip_address))
    return allocs


def get_allocation_by_ip(session: Session, ip_address: str) -> IpAllocation | None:
    """這個位址的配發／預留紀錄（ip_address 唯一，最多一筆）。

    沒有 ``exec`` 的 session（測試替身）視為沒有紀錄，與
    ``resource_repo.get_allocated_ip_address`` 一致。
    """
    if not hasattr(session, "exec"):
        return None
    rows = session.exec(
        select(IpAllocation).where(IpAllocation.ip_address == ip_address)
    ).all()
    return rows[0] if rows else None


def get_ip_stats(session: Session) -> dict[str, int]:
    """回傳 IP 統計: total, used, available"""
    config = get_subnet_config(session)
    if config is None:
        return {"total": 0, "used": 0, "available": 0}

    network = ipaddress.IPv4Network(config.cidr, strict=False)
    total = network.num_addresses - 2  # 去除 network 和 broadcast
    if total < 0:
        total = 0

    used = session.exec(select(func.count()).select_from(IpAllocation)).one()
    return {"total": total, "used": used, "available": max(0, total - used)}


# ─── 防護 ──────────────────────────────────────────────────────────────────


def ensure_subnet_configured(session: Session) -> SubnetConfig:
    """斷言子網已設定。若未設定則 raise BadRequestError。

    同時回傳 config 方便呼叫者使用。
    """
    config = get_subnet_config(session)
    if config is None:
        raise BadRequestError(t("ipManagement.subnetNotConfigured"))
    return config


def get_network_config_for_vm(session: Session) -> dict:
    """取得 VM/LXC 建立時所需的網路配置資訊。

    回傳 dict 含: bridge_name, vlan_tag, prefix_len, gateway, gateway_vm_ip，
    有設定 DNS 時另含 dns_servers（組 net0 字串用 nic_config.qemu_net0／lxc_net0）
    """
    config = ensure_subnet_configured(session)
    network = ipaddress.IPv4Network(config.cidr, strict=False)
    result = {
        "bridge_name": config.bridge_name,
        "vlan_tag": config.vlan_tag,
        "prefix_len": network.prefixlen,
        "gateway": config.gateway,
        "gateway_vm_ip": config.gateway_vm_ip,
    }
    dns_servers = get_dns_servers(config)
    if dns_servers:
        result["dns_servers"] = dns_servers
    return result
