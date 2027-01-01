"""WireGuard control plane for authenticated desktop devices.

The desktop owns its private key. This service persists only public peer
identity, allocates a unique tunnel address, derives resource ACLs from the
existing resource authorization path, and applies fail-closed Gateway rules.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import logging
import shlex
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.core.config import settings
from app.core.db import end_read_transaction, engine
from app.core.i18n import t
from app.exceptions import (
    BadRequestError,
    ConflictError,
    ProxmoxError,
    UpstreamServiceError,
)
from app.models.user import User
from app.models.wireguard_peer import (
    MANUAL_CONFIG_DEVICE_ID,
    MANUAL_CONFIG_REMOVED_PREFIX,
    WireGuardPeer,
)
from app.repositories import gateway_config as gateway_config_repo
from app.repositories import resource as resource_repo
from app.repositories import wireguard_peer as peer_repo
from app.schemas.wireguard import (
    WireGuardConnectionTarget,
    WireGuardConnectResponse,
)
from app.services.governance.lifecycle_policy import expiry_datetime
from app.services.network import gateway_service, ip_management_service
from app.services.network.publish_target_policy import assert_publishable_vm_ip
from app.services.proxmox import proxmox_service
from app.services.resource import resource_service

_SSH_PORT = 22
_RDP_PORT = 3389
_NFT_FAMILY = "inet"
_NFT_TABLE = "${SKYLAB_WG_TABLE}"
_NFT_SET = "allowed_tcp"
_GATEWAY_LOCK = "/run/lock/skylab-wg.lock"
_LEGACY_GATEWAY_LOCK = "/run/lock/campus-cloud-wg.lock"
_IP_ALLOCATION_LOCK_ID = 0x534B594C41425747
_ALLOCATION_RETRIES = 3
# 每位使用者最多幾列 peer（含已撤銷、等保留期滿才清的）：擋住用隨機
# device_id 反覆連線把全站共用的通道位址池與 reconciler 工作灌爆
_MAX_PEERS_PER_USER = 10
# 從未啟用成功的 peer 保留多久才由 reconciler 當孤兒清掉：給首次啟用
# 失敗的裝置留重新連線的時間，超過就不再佔住通道位址
_NEVER_ACTIVATED_GRACE = timedelta(hours=1)

logger = logging.getLogger(__name__)


def _gateway_runtime_script() -> str:
    # Prefer the renamed policy; keep existing Gateways usable until their
    # installer migrates them. Never create a second table from the backend.
    return """if systemctl is-active --quiet skylab-wg-firewall.service; then
    SKYLAB_WG_TABLE=skylab_wg
    SKYLAB_WG_FIREWALL_UNIT=skylab-wg-firewall.service
else
    SKYLAB_WG_TABLE=campus_cloud_wg
    SKYLAB_WG_FIREWALL_UNIT=campus-cloud-wg-firewall.service
fi
"""


class _ReconcileState:
    """上次看到的 Gateway 狀態 id（集中在物件上，避免 global 重新指派）。"""

    last_gateway_state_id: str | None = None


_reconcile_state = _ReconcileState()


def _now() -> datetime:
    return datetime.now(UTC)


def _aware_datetime(value: datetime) -> datetime:
    # 部分驅動（SQLite）回傳不帶時區的時間；存入時一律是 UTC，
    # 比較前先補上 UTC，避免與 _now() 相減／比較時拋例外。
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _session_ttl() -> int:
    """一次連線授權的有效秒數（設定值夾在 1 分鐘到 1 天之間）。"""
    return max(60, min(settings.WIREGUARD_SESSION_TTL_SECONDS, 86400))


def _validate_public_key(value: str) -> str:
    value = value.strip()
    try:
        decoded = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise BadRequestError(t("wireguard.invalidPublicKey")) from exc
    if len(decoded) != 32 or decoded == bytes(32):
        raise BadRequestError(t("wireguard.invalidPublicKey"))
    return value


def _client_network() -> ipaddress.IPv4Network:
    try:
        network = ipaddress.ip_network(settings.WIREGUARD_CLIENT_SUBNET, strict=False)
    except ValueError as exc:
        raise BadRequestError(t("wireguard.clientSubnetInvalid")) from exc
    if not isinstance(network, ipaddress.IPv4Network) or network.prefixlen > 30:
        raise BadRequestError(t("wireguard.clientSubnetNotIpv4"))
    return network


def _vm_network(session: Session | None = None) -> ipaddress.IPv4Network:
    configured_subnet = (
        ip_management_service.get_subnet_config(session) if session is not None else None
    )
    raw_subnet = (
        configured_subnet.cidr
        if configured_subnet
        else settings.WIREGUARD_VM_SUBNET
    )
    try:
        network = ipaddress.ip_network(raw_subnet, strict=False)
    except ValueError as exc:
        raise BadRequestError(t("wireguard.vmSubnetInvalid")) from exc
    if not isinstance(network, ipaddress.IPv4Network):
        raise BadRequestError(t("wireguard.vmSubnetNotIpv4"))
    return network


def _allocate_tunnel_ip(session: Session) -> str:
    network = _client_network()
    used = peer_repo.list_tunnel_ips(session=session)
    # The first host belongs to the Gateway (10.250.0.1 by default).
    hosts = network.hosts()
    next(hosts, None)
    for candidate in hosts:
        value = str(candidate)
        if value not in used:
            return value
    raise ConflictError(t("wireguard.addressPoolExhausted"))


def _lock_ip_allocation(session: Session) -> bool:
    """Serialize address selection on PostgreSQL until the transaction commits.

    回傳是否真的取到交易層級的 advisory lock：呼叫端在不需要配址時要
    明確結束交易放鎖，不能把鎖一路握到後面的 Gateway SSH。
    """
    get_bind = getattr(session, "get_bind", None)
    if get_bind is None:
        return False
    bind = get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": _IP_ALLOCATION_LOCK_ID},
        )
        return True
    return False


def _list_peers_by_user(
    *, session: Session, user_id: uuid.UUID
) -> list[WireGuardPeer]:
    return list(
        session.exec(
            select(WireGuardPeer).where(WireGuardPeer.user_id == user_id)
        ).all()
    )


def _list_never_activated_peers(
    *, session: Session, cutoff: datetime
) -> list[WireGuardPeer]:
    """從未啟用成功的 peer：沒租約、沒連線紀錄、也沒被撤銷過。

    這種列只可能來自「建列 commit 後啟用失敗」且事後標記也失敗的情況；
    正常失敗路徑會在 _activate_peer 裡直接標成撤銷，這裡是備援回收。
    """
    return list(
        session.exec(
            select(WireGuardPeer).where(
                WireGuardPeer.active.is_(False),
                WireGuardPeer.revoked_at.is_(None),
                WireGuardPeer.last_connected_at.is_(None),
                WireGuardPeer.expires_at.is_(None),
                WireGuardPeer.created_at < cutoff,
            )
        ).all()
    )


def _is_never_activated(peer: WireGuardPeer) -> bool:
    return (
        not peer.active
        and peer.last_connected_at is None
        and peer.expires_at is None
        and peer.revoked_at is None
        and not peer.allowed_endpoints
    )


def _revoke_never_activated_peer(session: Session, peer: WireGuardPeer) -> None:
    """啟用失敗時把新建列標成撤銷，讓保留期回收撈得到；標記失敗只記 ERROR。

    原始的啟用例外仍要往外拋，reconciler 的孤兒回收是第二道防線。
    """
    peer_id = peer.id
    try:
        _mark_peer_inactive(session, peer, _now())
    except Exception:
        logger.exception(
            "Unable to mark never-activated WireGuard peer %s revoked", peer_id
        )


def _owner_unusable_for_wireguard(session: Session, user_id: uuid.UUID) -> bool:
    """擁有者停用、刪除或不存在時，通道不再可用。"""
    owner = session.get(User, user_id)
    return owner is None or not owner.is_active or owner.deleted_at is not None


def _is_revoked_peer(peer: WireGuardPeer) -> bool:
    # 目前還在用的手動設定檔（device_id 固定值）即使已中斷也不能回收：
    # 使用者手上的設定檔還指著它，刪掉就沒辦法再啟用。
    return (
        not peer.active
        and peer.revoked_at is not None
        and peer.device_id != MANUAL_CONFIG_DEVICE_ID
    )


def _oldest_revoked_peer(peers: list[WireGuardPeer]) -> WireGuardPeer | None:
    candidates = [peer for peer in peers if _is_revoked_peer(peer)]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda peer: (
            _aware_datetime(peer.revoked_at),  # type: ignore[arg-type]
            _aware_datetime(peer.created_at),
        ),
    )


def _evict_oldest_revoked_peer(
    *, session: Session, peers: list[WireGuardPeer], locked: bool
) -> bool:
    """達到裝置上限時回收一筆最舊的已撤銷列，讓新裝置有位子。

    先鎖住重讀並確認仍是已撤銷，再清 Gateway、最後才刪列：清不掉就
    保留列並讓例外往外拋，不可刪了列卻留下 Gateway 上的 peer 與 ACL。
    回傳是否真的刪掉一筆，呼叫端刪掉後要重新計數再配址。
    """
    candidate = _oldest_revoked_peer(peers)
    if candidate is None:
        return False
    candidate_id = candidate.id
    if locked:
        # 清 Gateway 之前先放掉配址鎖，鎖只留給後面的列鎖
        end_read_transaction(session)
    try:
        _refresh_peer_locked(session, candidate)
    except Exception:
        logger.exception(
            "Unable to reload revoked WireGuard peer %s for eviction; keeping it",
            candidate_id,
        )
        return False
    if not _is_revoked_peer(candidate):
        return False
    _remove_gateway_peer(session=session, peer=candidate)
    session.delete(candidate)
    session.commit()
    return True


def _get_or_create_peer(
    *, session: Session, user_id: uuid.UUID, device_id: str, public_key: str
) -> WireGuardPeer:
    for attempt in range(_ALLOCATION_RETRIES):
        try:
            locked = _lock_ip_allocation(session)
            peer = peer_repo.get_by_user_device(
                session=session, user_id=user_id, device_id=device_id
            )
            conflict = peer_repo.get_by_public_key(
                session=session, public_key=public_key
            )
            if conflict is not None and (peer is None or conflict.id != peer.id):
                if conflict.device_id.startswith(MANUAL_CONFIG_REMOVED_PREFIX):
                    # The user removed that config, often because the key leaked;
                    # the key stays unusable until the record is released.
                    raise ConflictError(t("wireguard.publicKeyRetired"))
                can_transfer = (
                    settings.WIREGUARD_ALLOW_INACTIVE_PEER_TRANSFER
                    and peer is None
                    and not conflict.active
                    and conflict.device_id == device_id
                    # The transfer is for one computer whose app signs in with
                    # another account. Every manual config shares one device_id,
                    # so a match there says nothing about the computer.
                    and device_id != MANUAL_CONFIG_DEVICE_ID
                )
                if not can_transfer:
                    raise ConflictError(
                        t("wireguard.publicKeyBelongsToAnotherDevice")
                    )
                conflict.user_id = user_id
                conflict.updated_at = _now()
                return peer_repo.save(session=session, peer=conflict)
            if peer is not None:
                # 既有裝置不需要配址：先結束交易放掉全域配址鎖，再去做
                # Gateway SSH，不能把鎖握到 _activate_peer 完成
                if locked:
                    end_read_transaction(session)
                return peer
            peers = _list_peers_by_user(session=session, user_id=user_id)
            if len(peers) >= _MAX_PEERS_PER_USER:
                # 沒有移除裝置的入口，達上限時先回收最舊的已撤銷列
                # （中斷過的桌面裝置、移除過的手動設定檔）：清完 Gateway
                # 才刪列，刪掉一筆就重新計數配址；沒有可回收的列才回上限。
                if _evict_oldest_revoked_peer(
                    session=session, peers=peers, locked=locked
                ):
                    continue
                raise ConflictError(
                    t("wireguard.tooManyDevices", limit=_MAX_PEERS_PER_USER)
                )
            peer = WireGuardPeer(
                user_id=user_id,
                device_id=device_id,
                public_key=public_key,
                tunnel_ip=_allocate_tunnel_ip(session),
                active=False,
            )
            return peer_repo.save(session=session, peer=peer)
        except IntegrityError:
            session.rollback()
            if attempt + 1 >= _ALLOCATION_RETRIES:
                raise ConflictError(
                    t("wireguard.uniqueAddressAllocationFailed")
                ) from None
    raise ConflictError(t("wireguard.addressAllocationFailed"))


def _ensure_pve_listing_available() -> None:
    """嚴格列舉一次 PVE：任何一條連線列不出機器就拋錯。

    ``resource_service.list_by_user`` 在 PVE 連不上時會吞掉例外，改回
    ``status="unknown"`` 的佔位或直接漏掉那條連線的機器；那份清單看起來
    像「真的沒有權限」，reconciler 拿它同步會把使用中的 ACL 刪掉。
    這裡先用 ``require_complete=True`` 的列舉確認這一輪各連線都答得上來，
    讀不到就拋 ``ProxmoxError``，由呼叫端保留租約等下一輪重試。
    """
    try:
        proxmox_service.list_all_resources(require_complete=True)
    except Exception as exc:
        raise ProxmoxError(t("proxmox.unavailable")) from exc


def _resource_targets(
    *,
    session: Session,
    user_id: uuid.UUID,
    vm_network: ipaddress.IPv4Network | None = None,
    existing_endpoints: list[dict[str, object]] | None = None,
) -> list[WireGuardConnectionTarget]:
    _ensure_pve_listing_available()
    vm_network = vm_network or _vm_network(session)
    resources = resource_service.list_by_user(session=session, user_id=user_id)
    targets: list[WireGuardConnectionTarget] = []
    for resource in resources:
        # 班級機器的 expiry_date 是班級結束日當天 00:00 UTC，真正的結束點
        # 是結束日當天最晚的下課時間；班級是否 active 已由 can_control
        # 反映（resource_service._build_resource_public），這裡不再用
        # 個人到期判斷擋掉班級機器，和主控台存取的例外一致
        is_teaching_class = (
            getattr(resource, "teaching_class_id", None) is not None
            or getattr(resource, "allocation_scope", None) == "teaching_class"
        )
        if resource.status == "unknown":
            # PVE 正常時也會出現 unknown：節點離線、或列舉成功但沒列到
            # （不在 pool、PVE 上已不存在的孤兒紀錄）時，list_by_user 會把
            # 資料庫端仍有的機器補成 unknown 列。單台 unknown 不代表整份
            # 清單不可信，connect／refresh 直接略過，其他機器照常放行。
            # reconcile 則保留舊端點：機器還在清單中表示擁有／分享／任教
            # 的資料庫端權限仍成立，保留舊的位址與服務，等下一輪狀態
            # 明確下來再決定要不要收回；不在清單中的機器照常不保留。
            if (
                existing_endpoints
                and resource.vmid is not None
                and not getattr(resource, "is_placeholder", False)
                and getattr(resource, "start_blocked_reason", None) is None
                and not (
                    not is_teaching_class
                    and getattr(resource, "expiry_date", None) is not None
                    and _now() >= expiry_datetime(resource.expiry_date)
                )
            ):
                for endpoint in existing_endpoints:
                    try:
                        endpoint_vmid = int(str(endpoint.get("vmid", "")))
                    except (TypeError, ValueError):
                        continue
                    if endpoint_vmid != resource.vmid:
                        continue
                    try:
                        service, host, port = _validated_endpoint_tuple(
                            endpoint,
                            vm_network=vm_network,
                        )
                    except BadRequestError:
                        continue
                    if any(
                        target.vmid == endpoint_vmid
                        and target.service == service
                        and target.host == host
                        and target.port == port
                        for target in targets
                    ):
                        continue
                    targets.append(
                        WireGuardConnectionTarget(
                            vmid=endpoint_vmid,
                            name=str(endpoint.get("name") or ""),
                            service=service,  # type: ignore[arg-type]
                            host=host,
                            port=port,
                        )
                    )
            continue
        if (
            resource.vmid is None
            or resource.is_placeholder
            or resource.status != "running"
            or not resource.can_control
            or not resource.ip_address
            or resource.start_blocked_reason is not None
            or (
                not is_teaching_class
                and resource.expiry_date is not None
                and _now() >= expiry_datetime(resource.expiry_date)
            )
        ):
            continue
        # resource.ip_address 優先取 guest agent 即時回報的值，VM 擁有者可以在機器裡
        # 改成同學的位址；平台配發給這台的 IP 才是權威，否則 ACL 會放行到別人的機器
        allocated_ip = resource_repo.get_allocated_ip_address(
            session=session, vmid=resource.vmid
        )
        if allocated_ip is None:
            # 沒有配發紀錄時回報值不可直接信任：必須不是配給別台或被
            # 預留的位址，也不可能是基礎設施位址；不通過就略過這台。
            # 設定查詢失敗時 assert_publishable_vm_ip 會往外拋（fail-closed），
            # 不能把查詢失敗當成略過一台繼續放行其他目標。
            try:
                assert_publishable_vm_ip(
                    session, resource.ip_address, vmid=resource.vmid
                )
            except BadRequestError:
                logger.warning(
                    "Skipping WireGuard target for VMID %s: reported IP %s "
                    "is not publishable",
                    resource.vmid,
                    resource.ip_address,
                )
                continue
        try:
            address = ipaddress.ip_address(allocated_ip or resource.ip_address)
        except ValueError:
            continue
        if not isinstance(address, ipaddress.IPv4Address) or address not in vm_network:
            continue
        host = str(address)
        targets.append(
            WireGuardConnectionTarget(
                vmid=resource.vmid,
                name=resource.name,
                service="ssh",
                host=host,
                port=_SSH_PORT,
            )
        )
        if resource.type == "qemu":
            targets.append(
                WireGuardConnectionTarget(
                    vmid=resource.vmid,
                    name=resource.name,
                    service="rdp",
                    host=host,
                    port=_RDP_PORT,
                )
            )
    return targets


def _endpoint_dicts(
    targets: list[WireGuardConnectionTarget],
) -> list[dict[str, object]]:
    return [target.model_dump() for target in targets]


def _validated_endpoint_tuple(
    endpoint: dict[str, object],
    *,
    vm_network: ipaddress.IPv4Network,
    allow_stale_host: bool = False,
) -> tuple[str, str, int]:
    service = str(endpoint.get("service", ""))
    expected_port = (
        _SSH_PORT if service == "ssh" else _RDP_PORT if service == "rdp" else 0
    )
    try:
        vmid = int(endpoint.get("vmid", 0))
        host = ipaddress.ip_address(str(endpoint.get("host", "")))
        port = int(endpoint.get("port", 0))
    except (TypeError, ValueError) as exc:
        raise BadRequestError(t("wireguard.storedAclEndpointInvalid")) from exc
    if (
        vmid <= 0
        or not isinstance(host, ipaddress.IPv4Address)
        or (not allow_stale_host and host not in vm_network)
        or port != expected_port
    ):
        raise BadRequestError(t("wireguard.storedAclEndpointInvalid"))
    return service, str(host), port


def _gateway_client(session: Session):
    config = gateway_config_repo.get_gateway_config(session)
    if config is None or not config.host or not config.encrypted_private_key:
        raise BadRequestError(t("wireguard.gatewayNotConfigured"))
    private_key = gateway_config_repo.get_decrypted_private_key(config)
    try:
        client = gateway_service.make_client(
            config.host,
            config.ssh_port,
            config.ssh_user,
            private_key,
        )
    except Exception as exc:
        # 連不上 Gateway（逾時、認證失敗、host key 不符）也要回 502，
        # 不能讓 paramiko／socket 的原始例外落到全域 handler 變 500
        raise UpstreamServiceError(
            t("wireguard.gatewayConnectFailed", error=exc)
        ) from exc
    return config, client


def _run_locked(client, script: str, error_message: str) -> str:
    command = (
        f"flock -w 15 {shlex.quote(_LEGACY_GATEWAY_LOCK)} "
        f"flock -w 15 {shlex.quote(_GATEWAY_LOCK)} "
        f"sh -eu -c {shlex.quote(_gateway_runtime_script() + script)}"
    )
    return gateway_service.exec_checked(
        client, gateway_service.privileged_command(command), error_message
    )


def _nft_tuple(
    address: str,
    endpoint: dict[str, object],
    *,
    vm_network: ipaddress.IPv4Network,
    allow_stale_host: bool = False,
) -> str:
    _, host, port = _validated_endpoint_tuple(
        endpoint,
        vm_network=vm_network,
        allow_stale_host=allow_stale_host,
    )
    return f"{address} . {host} . {port}"


def _sync_gateway_peer(
    *,
    session: Session,
    public_key: str,
    tunnel_ip: str,
    old_public_key: str | None,
    old_endpoints: list[dict[str, object]],
    new_endpoints: list[dict[str, object]],
    old_peer_active: bool,
) -> str:
    address = str(ipaddress.ip_address(tunnel_ip))
    vm_network = _vm_network(session)
    public_key = _validate_public_key(public_key)
    if old_public_key:
        old_public_key = _validate_public_key(old_public_key)

    # Stored endpoints can belong to the previously configured VM subnet. They
    # are only used to delete stale ACL elements, while every newly granted
    # endpoint must be inside the current configured subnet.
    delete_tuples = {
        _nft_tuple(
            address,
            endpoint,
            vm_network=vm_network,
            allow_stale_host=True,
        )
        for endpoint in old_endpoints
    }
    delete_tuples.update(
        _nft_tuple(address, endpoint, vm_network=vm_network)
        for endpoint in new_endpoints
    )
    delete_lines = [
        (
            f"nft delete element {_NFT_FAMILY} {_NFT_TABLE} {_NFT_SET} "
            f"{{ {value} }} 2>/dev/null || true"
        )
        for value in sorted(delete_tuples)
    ]
    ttl = _session_ttl()
    add_lines = [
        (
            f"nft add element {_NFT_FAMILY} {_NFT_TABLE} {_NFT_SET} "
            f"{{ {_nft_tuple(address, endpoint, vm_network=vm_network)} timeout {ttl}s }}"
        )
        for endpoint in new_endpoints
    ]
    # 失敗時的 cleanup 依舊 peer 是否原本啟用而定：原本啟用中才把
    # Gateway 還原成舊狀態（拿掉新 peer、把舊 peer 與舊 ACL 加回）；
    # 原本就停用（全新、已中斷或已過期）時沒有舊設定可還原，
    # cleanup 要移除新舊兩把金鑰與新 ACL，否則啟用失敗會把沒有
    # 租約的 peer 留在 Gateway，違反 fail-closed。舊 peer 在新 peer
    # 與 ACL 都成功之後才拿掉，所以中途失敗時舊設定仍可用。
    old_tuples = {
        _nft_tuple(
            address,
            endpoint,
            vm_network=vm_network,
            allow_stale_host=True,
        )
        for endpoint in old_endpoints
    }
    new_tuples = {
        _nft_tuple(address, endpoint, vm_network=vm_network)
        for endpoint in new_endpoints
    }
    cleanup_lines: list[str] = []
    if not old_peer_active or not old_public_key or old_public_key != public_key:
        cleanup_lines.append(
            f"wg set {shlex.quote(settings.WIREGUARD_INTERFACE)} peer {shlex.quote(public_key)} remove 2>/dev/null || true"
        )
    if old_peer_active and old_public_key:
        cleanup_lines.append(
            f"wg set {shlex.quote(settings.WIREGUARD_INTERFACE)} peer {shlex.quote(old_public_key)} allowed-ips {address}/32 2>/dev/null || true"
        )
        cleanup_lines.extend(
            (
                f"nft delete element {_NFT_FAMILY} {_NFT_TABLE} {_NFT_SET} "
                f"{{ {value} }} 2>/dev/null || true"
            )
            for value in sorted(new_tuples - old_tuples)
        )
        cleanup_lines.extend(
            (
                f"nft add element {_NFT_FAMILY} {_NFT_TABLE} {_NFT_SET} "
                f"{{ {value} timeout {ttl}s }} 2>/dev/null || true"
            )
            for value in sorted(old_tuples)
        )
    else:
        if old_public_key and old_public_key != public_key:
            cleanup_lines.append(
                f"wg set {shlex.quote(settings.WIREGUARD_INTERFACE)} peer {shlex.quote(old_public_key)} remove 2>/dev/null || true"
            )
        cleanup_lines.extend(
            (
                f"nft delete element {_NFT_FAMILY} {_NFT_TABLE} {_NFT_SET} "
                f"{{ {value} }} 2>/dev/null || true"
            )
            for value in sorted(new_tuples)
        )
    cleanup = "; ".join(cleanup_lines)
    lines = [
        "set -eu",
        f"systemctl is-active --quiet wg-quick@{shlex.quote(settings.WIREGUARD_INTERFACE)}",
        'systemctl is-active --quiet "$SKYLAB_WG_FIREWALL_UNIT"',
        f"trap {shlex.quote(cleanup)} EXIT",
        f"wg set {shlex.quote(settings.WIREGUARD_INTERFACE)} peer {shlex.quote(public_key)} allowed-ips {address}/32",
        *delete_lines,
        *add_lines,
    ]
    if old_public_key and old_public_key != public_key:
        # 新 peer 與 ACL 都成功才拿掉舊 peer；這一步失敗時 trap 會把
        # 新 peer 拿掉並把舊 peer 加回，不會兩把金鑰都不在
        lines.append(
            f"wg set {shlex.quote(settings.WIREGUARD_INTERFACE)} peer {shlex.quote(old_public_key)} remove"
        )
    lines.extend(
        [
            # cat 也放在 trap 裡：讀不到 server_public.key 時一樣還原舊狀態
            "cat /etc/wireguard/server_public.key",
            "trap - EXIT",
        ]
    )

    _, client = _gateway_client(session)
    try:
        gateway_public_key = _run_locked(
            client,
            "\n".join(lines),
            t("wireguard.syncPeerFailed"),
        ).strip()
    finally:
        client.close()
    return _validate_public_key(gateway_public_key)


def _remove_gateway_access(
    *,
    session: Session,
    public_key: str,
    tunnel_ip: str,
    endpoints: list[dict[str, object]],
) -> None:
    address = str(ipaddress.ip_address(tunnel_ip))
    vm_network = _vm_network(session)
    public_key = _validate_public_key(public_key)
    lines = [
        "set -eu",
        f"wg set {shlex.quote(settings.WIREGUARD_INTERFACE)} peer {shlex.quote(public_key)} remove 2>/dev/null || true",
    ]
    for endpoint in endpoints:
        lines.append(
            f"nft delete element {_NFT_FAMILY} {_NFT_TABLE} {_NFT_SET} "
            f"{{ {_nft_tuple(address, endpoint, vm_network=vm_network, allow_stale_host=True)} }} 2>/dev/null || true"
        )
    _, client = _gateway_client(session)
    try:
        _run_locked(
            client,
            "\n".join(lines),
            t("wireguard.revokePeerFailed"),
        )
    finally:
        client.close()


def _remove_gateway_peer(*, session: Session, peer: WireGuardPeer) -> None:
    _remove_gateway_access(
        session=session,
        public_key=peer.public_key,
        tunnel_ip=peer.tunnel_ip,
        endpoints=list(peer.allowed_endpoints or []),
    )


def _endpoint_host(session: Session) -> str:
    config = gateway_config_repo.get_gateway_config(session)
    host = gateway_service.wireguard_endpoint_host(config)
    if not host:
        raise BadRequestError(t("wireguard.endpointHostNotConfigured"))
    return host


def _connect_response(
    *,
    peer: WireGuardPeer,
    gateway_public_key: str,
    endpoint_host: str,
    targets: list[WireGuardConnectionTarget],
    vm_network: ipaddress.IPv4Network,
    ttl: int,
) -> WireGuardConnectResponse:
    return WireGuardConnectResponse(
        interface_name="SkyLab",
        interface_address=f"{peer.tunnel_ip}/32",
        gateway_public_key=gateway_public_key,
        endpoint=gateway_service.format_endpoint(
            endpoint_host, settings.WIREGUARD_ENDPOINT_PORT
        ),
        allowed_ips=[str(vm_network)],
        persistent_keepalive=settings.WIREGUARD_KEEPALIVE_SECONDS,
        expires_in=ttl,
        connections=targets,
    )


def _refresh_peer_locked(session: Session, peer: WireGuardPeer) -> WireGuardPeer:
    """鎖住 peer 那一列並重讀最新值，鎖持有到交易結束（SSH 期間不放）。

    用 refresh 而不是重新查詢：identity map 裡的物件直接更新，呼叫端
    拿到的還是同一份物件。不帶屬性名稱，欄位與 selectin 關聯都要
    重載：只列 endpoint_rows 時 active、expires_at、public_key、
    revoked_at 還是清單讀出時的舊值，後面的有效性檢查等於沒重讀。
    reconciler 與啟用／中斷都走這裡，兩邊才不會在對方 SSH 期間
    改同一列、把對方剛寫好的狀態蓋掉或誤刪。
    """
    session.refresh(peer, with_for_update=True)
    return peer


def _activate_peer(
    *,
    session: Session,
    peer: WireGuardPeer,
    public_key: str,
    update_last_connected: bool,
    before_commit: Callable[[WireGuardConnectResponse], None] | None = None,
    require_active: bool = False,
) -> WireGuardConnectResponse:
    """Sync the peer to the Gateway, then record the lease.

    ``before_commit`` sees the response just before the lease is committed, so
    the caller can store what it derives from it in the same commit.

    目標清單與端點主機先在取鎖前算好：``_resource_targets`` 經
    ``resource_service.list_by_user`` 會結束讀取交易，先取鎖再算
    等於在查 PVE 之前就放掉列鎖，reconciler 或中斷就能在 SSH 前
    改掉這列。鎖到之後才讀舊金鑰與舊端點、做 SSH、存檔，中間
    不可再呼叫會 commit 的函式。``require_active`` 給 refresh 用：
    鎖到之後若 peer 已中斷或到期就拒絕，不可把剛中斷的連線
    重新開通。
    """
    vm_network = _vm_network(session)
    targets = _resource_targets(
        session=session,
        user_id=peer.user_id,
        vm_network=vm_network,
    )
    new_endpoints = _endpoint_dicts(targets)
    _refresh_peer_locked(session, peer)
    if require_active and (
        not peer.active
        or peer.expires_at is None
        or _aware_datetime(peer.expires_at) <= _now()
    ):
        raise ConflictError(t("wireguard.sessionInactiveOrExpired"))
    old_public_key = peer.public_key
    old_was_active = peer.active
    old_endpoints = list(peer.allowed_endpoints or [])
    try:
        endpoint_host = _endpoint_host(session)
        gateway_public_key = _sync_gateway_peer(
            session=session,
            public_key=public_key,
            tunnel_ip=peer.tunnel_ip,
            old_public_key=old_public_key,
            old_endpoints=old_endpoints,
            new_endpoints=new_endpoints,
            old_peer_active=old_was_active,
        )
    except Exception:
        # _get_or_create_peer 已經 commit 這列（active=False、revoked_at 為
        # NULL）；啟用失敗時不標記的話，它既不是過期的有效 peer、也不符合
        # 撤銷保留期的回收條件，會永久佔住通道位址
        if _is_never_activated(peer):
            _revoke_never_activated_peer(session, peer)
        raise

    now = _now()
    ttl = _session_ttl()
    peer.public_key = public_key
    peer.allowed_endpoints = new_endpoints
    peer.active = True
    peer.updated_at = now
    if update_last_connected or peer.last_connected_at is None:
        peer.last_connected_at = now
    peer.expires_at = now + timedelta(seconds=ttl)
    peer.revoked_at = None
    try:
        response = _connect_response(
            peer=peer,
            gateway_public_key=gateway_public_key,
            endpoint_host=endpoint_host,
            targets=targets,
            vm_network=vm_network,
            ttl=ttl,
        )
        if before_commit is not None:
            before_commit(response)
        peer_repo.save(session=session, peer=peer)
    except Exception:
        # Do not leave a usable Gateway ACL when persistence fails after the
        # remote synchronization succeeded. The nft timeout remains a final
        # fail-closed fallback if the compensating SSH operation also fails.
        session.rollback()
        try:
            _remove_gateway_access(
                session=session,
                public_key=public_key,
                tunnel_ip=peer.tunnel_ip,
                endpoints=new_endpoints,
            )
        except Exception:
            logger.exception(
                "Unable to compensate Gateway WireGuard access after DB failure"
            )
        raise

    return response


def connect(
    *,
    session: Session,
    user_id: uuid.UUID,
    device_id: str,
    public_key: str,
) -> WireGuardConnectResponse:
    public_key = _validate_public_key(public_key)
    peer = _get_or_create_peer(
        session=session,
        user_id=user_id,
        device_id=device_id,
        public_key=public_key,
    )
    return _activate_peer(
        session=session,
        peer=peer,
        public_key=public_key,
        update_last_connected=True,
    )


def refresh(
    *, session: Session, user_id: uuid.UUID, device_id: str
) -> WireGuardConnectResponse:
    peer = peer_repo.get_by_user_device(
        session=session, user_id=user_id, device_id=device_id
    )
    now = _now()
    if (
        peer is None
        or not peer.active
        or peer.expires_at is None
        or _aware_datetime(peer.expires_at) <= now
    ):
        raise ConflictError(t("wireguard.sessionInactiveOrExpired"))
    return _activate_peer(
        session=session,
        peer=peer,
        public_key=peer.public_key,
        update_last_connected=False,
        require_active=True,
    )


def disconnect(*, session: Session, user_id: uuid.UUID, device_id: str) -> bool:
    peer = peer_repo.get_by_user_device(
        session=session, user_id=user_id, device_id=device_id
    )
    if peer is None:
        return True
    _refresh_peer_locked(session, peer)
    if not peer.active:
        return True
    _remove_gateway_peer(session=session, peer=peer)
    _mark_peer_inactive(session, peer, _now())
    return True


def _gateway_state_id(session: Session) -> str:
    """Return a token that changes when the Gateway, wg0, or ACL service restarts.

    Reloading the firewall unit destroys and recreates the nft table but does
    not update ActiveEnterTimestampMonotonic, so the token also includes the
    table's handle and the nft file's mtime/size: a reinstall that reloads
    the (now empty) table must look like a state change, otherwise the
    reconciler would skip every peer and the dynamic ACLs would stay gone.
    """
    _, client = _gateway_client(session)
    command = "\n".join(
        [
            # 先確認兩個單元真的 active：systemctl show 對還沒啟動的
            # 單元照樣回 0，boot_id 又一定有值，只讀這些會拿到看似
            # 正常的 token，接著同步卻因服務未啟動而逐一撤銷 peer。
            # is-active 失敗時 set -eu 讓整支指令失敗，reconciler
            # 保留租約等下一輪，而不是把狀態 id 記成已重播。
            "set -eu",
            f"systemctl is-active --quiet wg-quick@{shlex.quote(settings.WIREGUARD_INTERFACE)}",
            'systemctl is-active --quiet "$SKYLAB_WG_FIREWALL_UNIT"',
            "cat /proc/sys/kernel/random/boot_id",
            (
                "systemctl show -p ActiveEnterTimestampMonotonic --value "
                f"wg-quick@{shlex.quote(settings.WIREGUARD_INTERFACE)}"
            ),
            (
                "systemctl show -p ActiveEnterTimestampMonotonic --value "
                '"$SKYLAB_WG_FIREWALL_UNIT"'
            ),
            (
                'nft -a list table inet "$SKYLAB_WG_TABLE" 2>/dev/null '
                "| sed -n 's/.*# handle \\([0-9][0-9]*\\).*/\\1/p' "
                "| head -n 1 || true"
            ),
            "stat -c '%Y %s' /etc/nftables.d/skylab-wg.nft 2>/dev/null "
            "|| stat -c '%Y %s' /etc/nftables.d/campus-cloud-wg.nft 2>/dev/null "
            "|| echo nft-file-missing",
        ]
    )
    try:
        state_id = gateway_service.exec_checked(
            client,
            gateway_service.privileged_command(_gateway_runtime_script() + command),
            t("wireguard.inspectStateFailed"),
        ).strip()
    finally:
        client.close()
    if not state_id:
        raise RuntimeError("Gateway VM returned an empty WireGuard state token")
    return state_id


def _mark_peer_inactive(session: Session, peer: WireGuardPeer, now: datetime) -> None:
    peer.active = False
    peer.allowed_endpoints = []
    peer.updated_at = now
    peer.expires_at = now
    peer.revoked_at = now
    peer_repo.save(session=session, peer=peer)


def reconcile_once() -> None:
    """Expire stale leases, refresh ACLs, and replay peers after Gateway restarts.

    Active desktop tunnels can outlive the desktop process because WireGuard runs
    as a Windows service.  Recompute every peer's resource targets here so a
    revoked share or expired usage window is removed even when the client is no
    longer refreshing its lease.
    """
    now = _now()
    with Session(engine) as session:
        # 進迴圈前先把 id 存成純值：列在清單讀出後可能已被別的 session
        # 刪除，重載失敗後再讀 peer.id 會再拋 ObjectDeletedError，
        # 跳出逐筆隔離讓這一輪剩下的 peer 都不處理。
        expired = [
            (peer.id, peer)
            for peer in peer_repo.list_expired_active(session=session, now=now)
        ]
        for peer_id, peer in expired:
            # 清單是開頭讀的：處理到這筆之前使用者可能已重新連線拿到新
            # 租約。鎖住重讀後確認仍是過期的才移除，否則會把剛連上的
            # peer 踢掉。鎖持有到 _mark_peer_inactive 的 commit 為止。
            try:
                _refresh_peer_locked(session, peer)
            except Exception:
                logger.exception(
                    "Unable to reload expired WireGuard peer %s; skipping it",
                    peer_id,
                )
                continue
            if not peer.active or (
                peer.expires_at is not None and _aware_datetime(peer.expires_at) > now
            ):
                continue
            try:
                _remove_gateway_peer(session=session, peer=peer)
            except Exception:
                # Gateway 清不掉就保留 active 與端點紀錄：下一輪
                # list_expired_active 還會撈到這筆重試移除。標成停用
                # 並清掉端點後就再也沒人重試，Gateway 上的 peer 與
                # nft 元素只能等逾時。
                logger.exception(
                    "Keeping expired WireGuard peer %s because Gateway "
                    "cleanup failed",
                    peer_id,
                )
                continue
            _mark_peer_inactive(session, peer, now)

        # 從未啟用成功的列不會被上面的兩種回收撈到：先清掉超過寬限期的
        # 孤兒，Gateway 清不掉就保留等下一輪（和撤銷保留期同一套做法）。
        # 清單讀出之後裝置可能已重新連線成功，移除前鎖住重讀並確認
        # 仍符合孤兒條件，才不會刪掉剛啟用的列。
        never_activated_cutoff = now - _NEVER_ACTIVATED_GRACE
        never_activated = [
            (peer.id, peer)
            for peer in _list_never_activated_peers(
                session=session, cutoff=never_activated_cutoff
            )
        ]
        for peer_id, peer in never_activated:
            try:
                _refresh_peer_locked(session, peer)
            except Exception:
                logger.exception(
                    "Unable to reload never-activated WireGuard peer %s; skipping it",
                    peer_id,
                )
                continue
            if (
                not _is_never_activated(peer)
                or _aware_datetime(peer.created_at) >= never_activated_cutoff
            ):
                continue
            try:
                _remove_gateway_peer(session=session, peer=peer)
            except Exception:
                logger.exception(
                    "Keeping never-activated WireGuard peer %s because Gateway "
                    "cleanup failed",
                    peer_id,
                )
                continue
            session.delete(peer)
            session.commit()

        retention_days = max(1, settings.WIREGUARD_REVOKED_RETENTION_DAYS)
        cutoff = now - timedelta(days=retention_days)
        revoked = [
            (peer.id, peer.user_id, peer)
            for peer in peer_repo.list_revoked_before(session=session, cutoff=cutoff)
        ]
        for peer_id, peer_user_id, peer in revoked:
            # 移除前鎖住重讀並確認仍是已撤銷且超過保留期：清單讀出
            # 之後使用者可能已重新連線，列已被啟用、撤銷時間被清掉，
            # 照舊清單刪列會把剛連上的裝置清掉。
            try:
                _refresh_peer_locked(session, peer)
            except Exception:
                logger.exception(
                    "Unable to reload revoked WireGuard peer %s; skipping it",
                    peer_id,
                )
                continue
            if (
                peer.active
                or peer.revoked_at is None
                or _aware_datetime(peer.revoked_at) >= cutoff
            ):
                continue
            if peer.device_id == MANUAL_CONFIG_DEVICE_ID:
                # 手動設定檔只在帳號已永久刪除（不在回收桶）時才放行，
                # 帳號在清單讀出之後被還原時不能刪。
                owner = session.get(User, peer_user_id)
                if owner is None or owner.deleted_at is None or owner.trashed_at is not None:
                    continue
            try:
                # Retry remote cleanup before freeing the unique tunnel address.
                _remove_gateway_peer(session=session, peer=peer)
            except Exception:
                logger.exception(
                    "Keeping revoked WireGuard peer %s because Gateway cleanup failed",
                    peer_id,
                )
                continue
            session.delete(peer)
            session.commit()

        peers = [
            (peer.id, peer.user_id, peer)
            for peer in peer_repo.list_active_unexpired(session=session, now=now)
        ]
        if not peers:
            return
        try:
            state_id = _gateway_state_id(session)
        except Exception:
            # An unreachable Gateway is different from a rejected peer replay.
            # Keep leases intact so a transient outage can recover next minute.
            logger.exception("Unable to inspect Gateway WireGuard state")
            return
        gateway_state_changed = state_id != _reconcile_state.last_gateway_state_id
        if gateway_state_changed:
            logger.info(
                "Gateway WireGuard state changed; replaying %d active peer(s)",
                len(peers),
            )
        # 有任何一筆因暫時性失敗保留租約時，不要把狀態 id 記成已
        # 處理過：下一輪仍要重播，避免 Gateway 重啟後的 ACL 漏補。
        deferred = False
        for peer_id, peer_user_id, peer in peers:
            # 擁有者檢查與目標清單先在取鎖前算好：_resource_targets 經
            # resource_service.list_by_user 會結束讀取交易，先取鎖再算
            # 等於在查 PVE 之前就放掉列鎖，使用者在那幾秒內中斷連線
            # 後，SSH 仍會把 peer 加回去。鎖到之後才重讀並確認仍啟
            # 用且未到期、擁有者仍可用，再讀舊端點、比對、做 SSH 與
            # 存檔，中間不可再呼叫會 commit 的函式。
            # 取鎖前的讀取用清單讀出時存下的純值 id／user_id，並包進
            # try：列在清單讀出後被別的 session 刪除時，讀已過期物件
            # 會拋 ObjectDeletedError，要跳過這一筆而不是中斷整輪。
            try:
                owner_unusable = _owner_unusable_for_wireguard(
                    session, peer_user_id
                )
                snapshot_endpoints = (
                    [] if owner_unusable else list(peer.allowed_endpoints or [])
                )
            except Exception:
                logger.exception(
                    "Unable to load WireGuard peer %s; skipping it", peer_id
                )
                continue
            if owner_unusable:
                # 帳號停用或刪除後租約不能繼續用：鎖住重讀並再確認
                # 擁有者仍不可用，才移除 Gateway peer 並標成停用，
                # 否則每輪算出的 ACL 都不變，通道最長還能再用到租約
                # 結束
                try:
                    _refresh_peer_locked(session, peer)
                except Exception:
                    logger.exception(
                        "Unable to reload WireGuard peer %s; skipping it",
                        peer_id,
                    )
                    continue
                if (
                    not peer.active
                    or peer.expires_at is None
                    or _aware_datetime(peer.expires_at) <= _now()
                ):
                    continue
                if not _owner_unusable_for_wireguard(session, peer_user_id):
                    continue
                try:
                    _remove_gateway_peer(session=session, peer=peer)
                except Exception:
                    # 移除失敗就保留 active 與端點紀錄，下一輪繼續重試；
                    # 標停用清掉端點後，Gateway 上殘留的通道與 ACL
                    # 再也沒有人會清。
                    logger.exception(
                        "Keeping WireGuard peer %s for unusable owner because "
                        "Gateway cleanup failed",
                        peer_id,
                    )
                    continue
                _mark_peer_inactive(session, peer, now)
                continue
            try:
                targets = _resource_targets(
                    session=session,
                    user_id=peer_user_id,
                    existing_endpoints=snapshot_endpoints,
                )
                new_endpoints = _endpoint_dicts(targets)
            except Exception:
                # PVE 讀不到（或清單不完整）時算不出可信的 ACL：保留
                # 租約與舊端點，不要把缺漏當成權限被收回而刪掉 Gateway
                # 上的 nft 元素；下一輪 PVE 恢復後再重算。
                logger.exception(
                    "Unable to compute WireGuard targets for peer %s; "
                    "keeping its lease",
                    peer_id,
                )
                deferred = True
                continue
            try:
                _refresh_peer_locked(session, peer)
            except Exception:
                logger.exception(
                    "Unable to reload WireGuard peer %s; skipping it",
                    peer_id,
                )
                continue
            if (
                not peer.active
                or peer.expires_at is None
                or _aware_datetime(peer.expires_at) <= _now()
            ):
                continue
            if _owner_unusable_for_wireguard(session, peer_user_id):
                # 查 PVE 的期間帳號被停用或刪除：鎖已持有，現在移除
                # 並標停用，不要再把通道加回 Gateway。
                try:
                    _remove_gateway_peer(session=session, peer=peer)
                except Exception:
                    logger.exception(
                        "Keeping WireGuard peer %s for unusable owner because "
                        "Gateway cleanup failed",
                        peer_id,
                    )
                    continue
                _mark_peer_inactive(session, peer, now)
                continue
            old_endpoints = list(peer.allowed_endpoints or [])
            if not gateway_state_changed and new_endpoints == old_endpoints:
                continue
            try:
                _sync_gateway_peer(
                    session=session,
                    public_key=peer.public_key,
                    tunnel_ip=peer.tunnel_ip,
                    old_public_key=peer.public_key,
                    old_endpoints=old_endpoints,
                    new_endpoints=new_endpoints,
                    old_peer_active=True,
                )
            except BadRequestError:
                # 驗證明確拒絕（金鑰或儲存的端點不合法）才是真的要撤銷：
                # 移除成功才標停用；移除也失敗時保留 active 與端點，
                # 下一輪繼續移除，成功後才標停用，否則舊 ACL 刪不掉。
                logger.exception(
                    "WireGuard peer %s ACL reconciliation rejected; revoking it",
                    peer_id,
                )
                try:
                    _remove_gateway_peer(session=session, peer=peer)
                except Exception:
                    logger.exception(
                        "Keeping WireGuard peer %s because Gateway cleanup "
                        "after rejection failed",
                        peer_id,
                    )
                    deferred = True
                    continue
                _mark_peer_inactive(session, peer, now)
                continue
            except Exception:
                # SSH 斷線、逾時、鎖等待或服務尚未啟動等暫時性失敗：
                # 同步的 trap 會還原舊狀態，租約與舊端點都要保留，
                # 下一輪再試，不要一律撤銷。
                logger.exception(
                    "WireGuard peer %s ACL reconciliation failed transiently; "
                    "keeping its lease",
                    peer_id,
                )
                deferred = True
                continue
            if new_endpoints != old_endpoints:
                peer.allowed_endpoints = new_endpoints
                peer.updated_at = now
                try:
                    peer_repo.save(session=session, peer=peer)
                except Exception:
                    # Gateway 已同步新 ACL、DB 寫不進去時，保留舊紀錄
                    # 等下一輪重算重播，不要因寫入失敗就撤銷租約。
                    logger.exception(
                        "Unable to persist WireGuard peer %s endpoints after "
                        "Gateway sync; keeping its lease",
                        peer_id,
                    )
                    deferred = True
        if not deferred:
            _reconcile_state.last_gateway_state_id = state_id


def reconcile_tick() -> bool:
    """一輪 reconcile：先搶 leader 鎖，拿到才跑。回傳本輪是否為 leader。

    多副本時 replay／標記 inactive 只能由一個行程做，否則會對 Gateway 重複
    下 peer 指令；``_reconcile_state`` 是行程內狀態，非 leader 不更新它，
    換手後新 leader 會整批 replay 一次，屬可接受的收斂成本。
    """
    from app.services.scheduling.leader import (
        WIREGUARD_RECONCILER_LEADER_LOCK_KEY,
        scheduler_leader_lock,
    )

    with scheduler_leader_lock(WIREGUARD_RECONCILER_LEADER_LOCK_KEY) as is_leader:
        if is_leader:
            reconcile_once()
        return is_leader


async def run_reconciler(stop_event: asyncio.Event) -> None:
    from app.services.monitoring.heartbeat_service import HeartbeatObserver

    interval = max(10, settings.WIREGUARD_RECONCILE_INTERVAL_SECONDS)
    # reconcile_tick 自己處理 leader 鎖，拿不到鎖時回 False；心跳只在真的
    # 跑了 reconcile 的那台記一次任務結果
    observer = HeartbeatObserver("wireguard", interval_seconds=interval)
    await observer.on_start(["reconcile"])
    was_leader: bool | None = None
    while not stop_event.is_set():
        started = time.perf_counter()
        try:
            is_leader = await asyncio.to_thread(reconcile_tick)
            if is_leader != was_leader:
                logger.info(
                    "WireGuard reconciler leadership: %s",
                    "acquired" if is_leader else "held by another worker",
                )
                was_leader = is_leader
            await observer.on_tick(is_leader=bool(is_leader))
            if is_leader:
                await observer.on_task(
                    "reconcile",
                    ok=True,
                    duration_seconds=time.perf_counter() - started,
                    error=None,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("WireGuard reconciliation tick failed")
            try:
                await observer.on_tick(is_leader=True)
                await observer.on_task(
                    "reconcile",
                    ok=False,
                    duration_seconds=time.perf_counter() - started,
                    error=exc,
                )
            except Exception:
                logger.warning("WireGuard heartbeat update failed", exc_info=True)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except TimeoutError:
            # 逾時代表這一輪等待結束、進入下一個 reconcile tick
            pass


__all__ = [
    "connect",
    "disconnect",
    "reconcile_once",
    "reconcile_tick",
    "refresh",
    "run_reconciler",
]
