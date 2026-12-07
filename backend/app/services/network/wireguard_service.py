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
from sqlmodel import Session

from app.core.config import settings
from app.core.db import engine
from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError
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


def _lock_ip_allocation(session: Session) -> None:
    """Serialize address selection on PostgreSQL until the transaction commits."""
    get_bind = getattr(session, "get_bind", None)
    if get_bind is None:
        return
    bind = get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_id)"),
            {"lock_id": _IP_ALLOCATION_LOCK_ID},
        )


def _get_or_create_peer(
    *, session: Session, user_id: uuid.UUID, device_id: str, public_key: str
) -> WireGuardPeer:
    for attempt in range(_ALLOCATION_RETRIES):
        try:
            _lock_ip_allocation(session)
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
                return peer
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


def _resource_targets(
    *,
    session: Session,
    user_id: uuid.UUID,
    vm_network: ipaddress.IPv4Network | None = None,
) -> list[WireGuardConnectionTarget]:
    vm_network = vm_network or _vm_network(session)
    targets: list[WireGuardConnectionTarget] = []
    for resource in resource_service.list_by_user(session=session, user_id=user_id):
        if (
            resource.vmid is None
            or resource.is_placeholder
            or resource.status != "running"
            or not resource.can_control
            or not resource.ip_address
            or resource.start_blocked_reason is not None
            or (
                resource.expiry_date is not None
                and _now() >= expiry_datetime(resource.expiry_date)
            )
        ):
            continue
        # resource.ip_address 優先取 guest agent 即時回報的值，VM 擁有者可以在機器裡
        # 改成同學的位址；平台配發給這台的 IP 才是權威，否則 ACL 會放行到別人的機器
        allocated_ip = resource_repo.get_allocated_ip_address(
            session=session, vmid=resource.vmid
        )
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
    client = gateway_service.make_client(
        config.host,
        config.ssh_port,
        config.ssh_user,
        private_key,
    )
    return config, client


def _run_locked(client, script: str, error_message: str) -> str:
    command = (
        f"flock -w 15 {shlex.quote(_LEGACY_GATEWAY_LOCK)} "
        f"flock -w 15 {shlex.quote(_GATEWAY_LOCK)} "
        f"sh -eu -c {shlex.quote(_gateway_runtime_script() + script)}"
    )
    return gateway_service.exec_checked(
        client, command, error_message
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
    cleanup_lines = [
        *[
            (
                f"nft delete element {_NFT_FAMILY} {_NFT_TABLE} {_NFT_SET} "
                f"{{ {_nft_tuple(address, endpoint, vm_network=vm_network)} }} 2>/dev/null || true"
            )
            for endpoint in new_endpoints
        ],
        f"wg set {shlex.quote(settings.WIREGUARD_INTERFACE)} peer {shlex.quote(public_key)} remove 2>/dev/null || true",
    ]
    cleanup = "; ".join(cleanup_lines)
    lines = [
        "set -eu",
        f"systemctl is-active --quiet wg-quick@{shlex.quote(settings.WIREGUARD_INTERFACE)}",
        'systemctl is-active --quiet "$SKYLAB_WG_FIREWALL_UNIT"',
        f"trap {shlex.quote(cleanup)} EXIT",
    ]
    if old_public_key and old_public_key != public_key:
        lines.append(
            f"wg set {shlex.quote(settings.WIREGUARD_INTERFACE)} peer {shlex.quote(old_public_key)} remove 2>/dev/null || true"
        )
    lines.extend(
        [
            f"wg set {shlex.quote(settings.WIREGUARD_INTERFACE)} peer {shlex.quote(public_key)} allowed-ips {address}/32",
            *delete_lines,
            *add_lines,
            "trap - EXIT",
            "cat /etc/wireguard/server_public.key",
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


def _activate_peer(
    *,
    session: Session,
    peer: WireGuardPeer,
    public_key: str,
    update_last_connected: bool,
    before_commit: Callable[[WireGuardConnectResponse], None] | None = None,
) -> WireGuardConnectResponse:
    """Sync the peer to the Gateway, then record the lease.

    ``before_commit`` sees the response just before the lease is committed, so
    the caller can store what it derives from it in the same commit.
    """
    old_public_key = peer.public_key
    old_endpoints = list(peer.allowed_endpoints or [])
    vm_network = _vm_network(session)
    targets = _resource_targets(
        session=session,
        user_id=peer.user_id,
        vm_network=vm_network,
    )
    new_endpoints = _endpoint_dicts(targets)
    endpoint_host = _endpoint_host(session)
    gateway_public_key = _sync_gateway_peer(
        session=session,
        public_key=public_key,
        tunnel_ip=peer.tunnel_ip,
        old_public_key=old_public_key,
        old_endpoints=old_endpoints,
        new_endpoints=new_endpoints,
    )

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
        or peer.expires_at <= now
    ):
        raise ConflictError(t("wireguard.sessionInactiveOrExpired"))
    return _activate_peer(
        session=session,
        peer=peer,
        public_key=peer.public_key,
        update_last_connected=False,
    )


def disconnect(*, session: Session, user_id: uuid.UUID, device_id: str) -> bool:
    peer = peer_repo.get_by_user_device(
        session=session, user_id=user_id, device_id=device_id
    )
    if peer is None or not peer.active:
        return True
    _remove_gateway_peer(session=session, peer=peer)
    _mark_peer_inactive(session, peer, _now())
    return True


def _gateway_state_id(session: Session) -> str:
    """Return a token that changes when the Gateway, wg0, or ACL service restarts."""
    _, client = _gateway_client(session)
    command = "\n".join(
        [
            "cat /proc/sys/kernel/random/boot_id",
            (
                "systemctl show -p ActiveEnterTimestampMonotonic --value "
                f"wg-quick@{shlex.quote(settings.WIREGUARD_INTERFACE)}"
            ),
            (
                "systemctl show -p ActiveEnterTimestampMonotonic --value "
                '"$SKYLAB_WG_FIREWALL_UNIT"'
            ),
        ]
    )
    try:
        state_id = gateway_service.exec_checked(
            client,
            _gateway_runtime_script() + command,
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
        expired = peer_repo.list_expired_active(session=session, now=now)
        for peer in expired:
            try:
                _remove_gateway_peer(session=session, peer=peer)
            except Exception:
                logger.exception(
                    "Unable to remove expired WireGuard peer %s from Gateway",
                    peer.id,
                )
            _mark_peer_inactive(session, peer, now)

        retention_days = max(1, settings.WIREGUARD_REVOKED_RETENTION_DAYS)
        cutoff = now - timedelta(days=retention_days)
        for peer in peer_repo.list_revoked_before(session=session, cutoff=cutoff):
            try:
                # Retry remote cleanup before freeing the unique tunnel address.
                _remove_gateway_peer(session=session, peer=peer)
            except Exception:
                logger.exception(
                    "Keeping revoked WireGuard peer %s because Gateway cleanup failed",
                    peer.id,
                )
                continue
            session.delete(peer)
            session.commit()

        peers = peer_repo.list_active_unexpired(session=session, now=now)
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
        for peer in peers:
            old_endpoints = list(peer.allowed_endpoints or [])
            try:
                targets = _resource_targets(session=session, user_id=peer.user_id)
                new_endpoints = _endpoint_dicts(targets)
                if not gateway_state_changed and new_endpoints == old_endpoints:
                    continue
                _sync_gateway_peer(
                    session=session,
                    public_key=peer.public_key,
                    tunnel_ip=peer.tunnel_ip,
                    old_public_key=peer.public_key,
                    old_endpoints=old_endpoints,
                    new_endpoints=new_endpoints,
                )
                if new_endpoints != old_endpoints:
                    peer.allowed_endpoints = new_endpoints
                    peer.updated_at = now
                    peer_repo.save(session=session, peer=peer)
            except Exception:
                logger.exception(
                    "WireGuard peer %s ACL reconciliation failed; revoking it",
                    peer.id,
                )
                try:
                    _remove_gateway_peer(session=session, peer=peer)
                except Exception:
                    logger.exception(
                        "Unable to remove WireGuard peer %s after reconciliation failure",
                        peer.id,
                    )
                _mark_peer_inactive(session, peer, now)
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
