"""WireGuard without the desktop app: a config the user imports into their own client.

The desktop app's own endpoints live in ``desktop_client.py``.
"""

from fastapi import APIRouter

from app.api.deps import CurrentUser, SessionDep
from app.schemas.wireguard import (
    WireGuardManualConfigRequest,
    WireGuardManualConfigResponse,
    WireGuardManualConfigStatus,
)
from app.services.network import wireguard_manual_config_service

router = APIRouter(prefix="/wireguard", tags=["wireguard"])


@router.get("/manual-config", response_model=WireGuardManualConfigStatus)
def get_manual_config(
    session: SessionDep, current_user: CurrentUser
) -> WireGuardManualConfigStatus:
    """Whether the user has a manually imported config and if it is active now."""
    return wireguard_manual_config_service.get_status(
        session=session, user_id=current_user.id
    )


@router.put("/manual-config", response_model=WireGuardManualConfigResponse)
def register_manual_config(
    body: WireGuardManualConfigRequest,
    session: SessionDep,
    current_user: CurrentUser,
) -> WireGuardManualConfigResponse:
    """Register (or replace) the user's public key and activate the config.

    The response carries everything a ``.conf`` file needs except the private
    key, which never leaves the user's machine.
    """
    return wireguard_manual_config_service.register(
        session=session, user_id=current_user.id, public_key=body.public_key
    )


@router.post("/manual-config/activate", response_model=WireGuardManualConfigResponse)
def activate_manual_config(
    session: SessionDep, current_user: CurrentUser
) -> WireGuardManualConfigResponse:
    """Open or extend the lease for the stored key; the file stays the same."""
    return wireguard_manual_config_service.activate(
        session=session, user_id=current_user.id
    )


@router.post("/manual-config/deactivate", response_model=WireGuardManualConfigStatus)
def deactivate_manual_config(
    session: SessionDep, current_user: CurrentUser
) -> WireGuardManualConfigStatus:
    """End the lease now; the config can be activated again later."""
    return wireguard_manual_config_service.deactivate(
        session=session, user_id=current_user.id
    )


@router.delete("/manual-config", response_model=WireGuardManualConfigStatus)
def remove_manual_config(
    session: SessionDep, current_user: CurrentUser
) -> WireGuardManualConfigStatus:
    """Revoke the config for good; the downloaded file stops working."""
    return wireguard_manual_config_service.remove(
        session=session, user_id=current_user.id
    )
