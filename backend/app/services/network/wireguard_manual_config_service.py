"""A WireGuard config the user imports into their own client, without the desktop app.

Each user has at most one. The key pair is generated on the user's side and
only the public key is stored, exactly as for a desktop device. The Gateway
lease is the same short-lived one too: nothing renews it in the background, so
the user comes back to the web page and activates it again. The tunnel address,
Gateway key and endpoint do not change between activations, which is why the
file is downloaded once and stays valid.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import NotFoundError
from app.models.wireguard_peer import MANUAL_CONFIG_DEVICE_ID, WireGuardPeer
from app.repositories import wireguard_peer as peer_repo
from app.schemas.wireguard import (
    WireGuardConnectionTarget,
    WireGuardManualConfigResponse,
    WireGuardManualConfigStatus,
)
from app.services.network import wireguard_service


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _get_peer(session: Session, user_id: uuid.UUID) -> WireGuardPeer | None:
    return peer_repo.get_by_user_device(
        session=session, user_id=user_id, device_id=MANUAL_CONFIG_DEVICE_ID
    )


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
    session: Session, peer: WireGuardPeer, public_key: str
) -> WireGuardManualConfigResponse:
    response = wireguard_service._activate_peer(
        session=session,
        peer=peer,
        public_key=public_key,
        update_last_connected=True,
    )
    if peer.expires_at is None:
        raise RuntimeError("WireGuard peer was activated without an expiry")
    return WireGuardManualConfigResponse(
        **response.model_dump(), expires_at=_as_utc(peer.expires_at)
    )


def get_status(*, session: Session, user_id: uuid.UUID) -> WireGuardManualConfigStatus:
    return _status(_get_peer(session, user_id))


def register(
    *, session: Session, user_id: uuid.UUID, public_key: str
) -> WireGuardManualConfigResponse:
    """Store the user's public key (replacing any earlier one) and open a lease."""
    public_key = wireguard_service._validate_public_key(public_key)
    peer = wireguard_service._get_or_create_peer(
        session=session,
        user_id=user_id,
        device_id=MANUAL_CONFIG_DEVICE_ID,
        public_key=public_key,
    )
    return _activate(session, peer, public_key)


def activate(*, session: Session, user_id: uuid.UUID) -> WireGuardManualConfigResponse:
    """Open (or extend) a lease for the key that is already stored."""
    peer = _get_peer(session, user_id)
    if peer is None:
        raise NotFoundError(t("wireguard.manualConfigNotFound"))
    return _activate(session, peer, peer.public_key)


def deactivate(*, session: Session, user_id: uuid.UUID) -> WireGuardManualConfigStatus:
    wireguard_service.disconnect(
        session=session, user_id=user_id, device_id=MANUAL_CONFIG_DEVICE_ID
    )
    return _status(_get_peer(session, user_id))


def remove(*, session: Session, user_id: uuid.UUID) -> WireGuardManualConfigStatus:
    peer = _get_peer(session, user_id)
    if peer is not None:
        # Gateway first: a peer left there after its record is gone would never
        # be cleaned up, so a failed removal keeps the record.
        wireguard_service._remove_gateway_peer(session=session, peer=peer)
        peer_repo.delete(session=session, peer=peer)
    return _status(None)


__all__ = ["activate", "deactivate", "get_status", "register", "remove"]
