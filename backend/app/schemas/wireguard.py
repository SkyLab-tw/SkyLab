"""Desktop WireGuard control-plane schemas."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class WireGuardConnectRequest(BaseModel):
    device_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    public_key: str = Field(min_length=44, max_length=44)


class WireGuardDisconnectRequest(BaseModel):
    device_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


class WireGuardRefreshRequest(BaseModel):
    device_id: str = Field(min_length=8, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")


class WireGuardConnectionTarget(BaseModel):
    vmid: int
    name: str
    service: Literal["ssh", "rdp"]
    host: str
    port: int


class WireGuardConnectResponse(BaseModel):
    mode: Literal["wireguard"] = "wireguard"
    interface_name: str
    interface_address: str
    gateway_public_key: str
    endpoint: str
    allowed_ips: list[str]
    persistent_keepalive: int
    expires_in: int
    connections: list[WireGuardConnectionTarget]


class WireGuardDisconnectResponse(BaseModel):
    disconnected: bool


class WireGuardManualConfigRequest(BaseModel):
    """The key pair is generated on the user's side; only the public key is sent."""

    public_key: str = Field(min_length=44, max_length=44)


class WireGuardManualConfigStatus(BaseModel):
    """The user's manually imported config: whether it exists and is usable now."""

    configured: bool
    active: bool = False
    interface_address: str | None = None
    expires_at: datetime | None = None
    last_connected_at: datetime | None = None
    # How long one activation lasts, so the page can say it before the user asks.
    session_ttl_seconds: int
    connections: list[WireGuardConnectionTarget] = Field(default_factory=list)


class WireGuardManualConfigResponse(WireGuardConnectResponse):
    """Everything a ``.conf`` file needs except the private key."""

    expires_at: datetime
    # True when what the file holds (Gateway key, endpoint, routes, address)
    # differs from the settings now, so the downloaded file no longer connects.
    # Only an activation can tell: the Gateway key is read from the Gateway.
    config_outdated: bool = False


__all__ = [
    "WireGuardConnectRequest",
    "WireGuardConnectResponse",
    "WireGuardConnectionTarget",
    "WireGuardDisconnectRequest",
    "WireGuardDisconnectResponse",
    "WireGuardManualConfigRequest",
    "WireGuardManualConfigResponse",
    "WireGuardManualConfigStatus",
    "WireGuardRefreshRequest",
]
