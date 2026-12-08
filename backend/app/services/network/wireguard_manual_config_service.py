"""A WireGuard config the user imports into their own client, without the desktop app.

Each user has at most one. The key pair is generated on the user's side and
only the public key is stored, exactly as for a desktop device. The Gateway
lease is the same short-lived one too: nothing renews it in the background, so
the user comes back to the web page and activates it again. The tunnel address,
Gateway key and endpoint do not change between activations, which is why the
file is downloaded once and stays valid. When an administrator does change one
of them, the fingerprint stored when the file was issued no longer matches and
the activation says so.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime

from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import NotFoundError
from app.models.wireguard_peer import (
    MANUAL_CONFIG_DEVICE_ID,
    MANUAL_CONFIG_REMOVED_PREFIX,
    WireGuardPeer,
)
from app.repositories import wireguard_peer as peer_repo
from app.schemas.wireguard import (
    WireGuardConnectionTarget,
    WireGuardConnectResponse,
    WireGuardManualConfigResponse,
    WireGuardManualConfigStatus,
)
from app.services.network import wireguard_service


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _get_peer(session: Session, user_id: uuid.UUID) -> WireGuardPeer | None:
    """The user's config record, provided a lease was ever opened with its key.

    The browser keeps the private key only when registering succeeds, so a key
    whose first lease failed has no file behind it and is not a config yet.
    ``last_connected_at`` tells: the lease writes it in the same commit that
    stores a new key, and a failed one leaves the previous key and time alone.
    """
    peer = peer_repo.get_by_user_device(
        session=session, user_id=user_id, device_id=MANUAL_CONFIG_DEVICE_ID
    )
    if peer is None or peer.last_connected_at is None:
        return None
    return peer


def _config_fingerprint(config: WireGuardConnectResponse) -> str:
    """SHA-256 of what the ``.conf`` file holds besides the user's own key.

    Only what is written into the file counts (``buildWireGuardConfig`` in
    ``frontend/src/utils/wireguardConfig.js``). The lease length and the
    reachable machines change on every activation and are not in it.
    """
    document = {
        "address": config.interface_address,
        "gateway_public_key": config.gateway_public_key,
        "endpoint": config.endpoint,
        "allowed_ips": config.allowed_ips,
        "persistent_keepalive": config.persistent_keepalive,
    }
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _status(peer: WireGuardPeer | None) -> WireGuardManualConfigStatus:
    ttl = wireguard_service._session_ttl()
    if peer is None:
        return WireGuardManualConfigStatus(configured=False, session_ttl_seconds=ttl)
    expires_at = _as_utc(peer.expires_at) if peer.expires_at else None
    # The reconciler only marks a lapsed lease inactive once a minute, but the
    # Gateway ACL has already timed out by then.
    active = bool(
        peer.active and expires_at is not None and expires_at > datetime.now(UTC)
    )
    return WireGuardManualConfigStatus(
        configured=True,
        active=active,
        interface_address=f"{peer.tunnel_ip}/32",
        expires_at=expires_at,
        last_connected_at=(
            _as_utc(peer.last_connected_at) if peer.last_connected_at else None
        ),
        session_ttl_seconds=ttl,
        connections=(
            [
                WireGuardConnectionTarget.model_validate(endpoint)
                for endpoint in peer.allowed_endpoints
            ]
            if active
            else []
        ),
    )


def _activate(
    session: Session, peer: WireGuardPeer, public_key: str, *, issuing: bool
) -> WireGuardManualConfigResponse:
    """Open a lease; ``issuing`` means the response becomes a new file."""
    issued_fingerprint = None if issuing else peer.config_fingerprint

    def record_issued_file(config: WireGuardConnectResponse) -> None:
        # The browser builds the file from this very response. Stored in the
        # lease's commit so a key never counts as configured without it.
        peer.config_fingerprint = _config_fingerprint(config)

    response = wireguard_service._activate_peer(
        session=session,
        peer=peer,
        public_key=public_key,
        update_last_connected=True,
        before_commit=record_issued_file if issuing else None,
    )
    if peer.expires_at is None:
        raise RuntimeError("WireGuard peer was activated without an expiry")
    return WireGuardManualConfigResponse(
        **response.model_dump(),
        expires_at=_as_utc(peer.expires_at),
        # A file issued before fingerprints were kept is unknown, not outdated.
        config_outdated=(
            issued_fingerprint is not None
            and issued_fingerprint != _config_fingerprint(response)
        ),
    )


def get_status(*, session: Session, user_id: uuid.UUID) -> WireGuardManualConfigStatus:
    return _status(_get_peer(session, user_id))


def register(
    *, session: Session, user_id: uuid.UUID, public_key: str
) -> WireGuardManualConfigResponse:
    """Store the user's public key (replacing any earlier one) and open a lease.

    When the lease fails the earlier key, if any, is still the user's config: the
    new key is only written together with the lease.
    """
    public_key = wireguard_service._validate_public_key(public_key)
    peer = wireguard_service._get_or_create_peer(
        session=session,
        user_id=user_id,
        device_id=MANUAL_CONFIG_DEVICE_ID,
        public_key=public_key,
    )
    return _activate(session, peer, public_key, issuing=True)


def activate(*, session: Session, user_id: uuid.UUID) -> WireGuardManualConfigResponse:
    """Open (or extend) a lease for the key that is already stored."""
    peer = _get_peer(session, user_id)
    if peer is None:
        raise NotFoundError(t("wireguard.manualConfigNotFound"))
    return _activate(session, peer, peer.public_key, issuing=False)


def deactivate(*, session: Session, user_id: uuid.UUID) -> WireGuardManualConfigStatus:
    wireguard_service.disconnect(
        session=session, user_id=user_id, device_id=MANUAL_CONFIG_DEVICE_ID
    )
    return _status(_get_peer(session, user_id))


def remove(*, session: Session, user_id: uuid.UUID) -> WireGuardManualConfigStatus:
    # Includes a record whose first lease failed: its key may have reached the
    # Gateway before the failure.
    peer = peer_repo.get_by_user_device(
        session=session, user_id=user_id, device_id=MANUAL_CONFIG_DEVICE_ID
    )
    if peer is not None:
        # Gateway first: the user may be removing a leaked key and must hear
        # when it is still there, so a failed removal keeps the record as is.
        wireguard_service._remove_gateway_peer(session=session, peer=peer)
        # Then retire the record instead of deleting it. Gateway ACLs are keyed
        # by the tunnel address, so the address is held for the retention period
        # of a revoked desktop device and released by the reconciler, which
        # cleans the Gateway once more first. The new device_id frees the
        # one-per-user slot, so a new config can be generated right away.
        peer.device_id = f"{MANUAL_CONFIG_REMOVED_PREFIX}{uuid.uuid4().hex}"
        wireguard_service._mark_peer_inactive(session, peer, wireguard_service._now())
    return _status(None)


__all__ = ["activate", "deactivate", "get_status", "register", "remove"]
