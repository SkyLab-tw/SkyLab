"""WireGuard peers issued to authenticated desktop devices."""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlmodel import Column, DateTime, Field, Relationship, SQLModel

from .base import get_datetime_utc

# 使用者匯入自己 WireGuard 的那份設定檔，每人一筆，佔用這個固定的 device_id：
# (user_id, device_id) 的唯一約束因此保證一人只有一份。桌面端自己送來的
# device_id 至少 8 個字（schemas/wireguard.py），所以撞不到這個值。
MANUAL_CONFIG_DEVICE_ID = "manual"
# 使用者移除的設定檔不馬上刪：device_id 換成這個前綴加隨機字串，讓出「每人一份」
# 那一格，紀錄則跟桌面端撤銷的裝置一樣留到保留期滿，reconciler 再清一次 Gateway
# 才刪掉、放出通道位址。桌面端的 device_id 不能含「/」，所以撞不到。
MANUAL_CONFIG_REMOVED_PREFIX = "manual/removed/"


class WireGuardPeerEndpoint(SQLModel, table=True):
    """One VM endpoint (ssh/rdp) currently allowed through a peer's Gateway ACL."""

    __tablename__ = "wireguard_peer_endpoints"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    peer_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("wireguard_peers.id", ondelete="CASCADE"),
            nullable=False,
            index=True,
        )
    )
    position: int = Field(default=0)
    vmid: int
    name: str = Field(default="", max_length=255)
    service: str = Field(max_length=8)
    host: str = Field(max_length=45)
    port: int


class WireGuardPeer(SQLModel, table=True):
    __tablename__ = "wireguard_peers"
    __table_args__ = (
        sa.UniqueConstraint(
            "user_id",
            "device_id",
            name="uq_wireguard_peers_user_device",
        ),
        sa.UniqueConstraint("public_key", name="uq_wireguard_peers_public_key"),
        sa.UniqueConstraint("tunnel_ip", name="uq_wireguard_peers_tunnel_ip"),
        sa.Index("ix_wireguard_peers_user_id", "user_id"),
        sa.Index("ix_wireguard_peers_active_expires", "active", "expires_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_id: uuid.UUID = Field(
        sa_column=Column(
            sa.Uuid,
            sa.ForeignKey("user.id", ondelete="CASCADE"),
            nullable=False,
        )
    )
    device_id: str = Field(max_length=128)
    public_key: str = Field(max_length=64)
    tunnel_ip: str = Field(max_length=45)
    active: bool = Field(default=False)
    created_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=get_datetime_utc,
        sa_column=Column(DateTime(timezone=True), nullable=False, onupdate=get_datetime_utc),
    )
    last_connected_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    expires_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    revoked_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )
    # 只有手動設定檔用：發檔當下寫進 .conf 的那些參數（Gateway 公鑰、端點、網段…）
    # 的 SHA-256。之後啟用時算出來不一樣，就是管理員改過設定、舊檔連不上了。
    # 空值＝升版前發的檔，不知道當時寫了什麼。
    config_fingerprint: str | None = Field(default=None, max_length=64)

    endpoint_rows: list[WireGuardPeerEndpoint] = Relationship(
        sa_relationship_kwargs={
            "order_by": "WireGuardPeerEndpoint.position",
            "cascade": "all, delete-orphan",
            "lazy": "selectin",
        }
    )

    @property
    def allowed_endpoints(self) -> list[dict[str, object]]:
        """The ACL endpoints in the dict shape the Gateway sync code compares."""
        return [
            {
                "vmid": row.vmid,
                "name": row.name,
                "service": row.service,
                "host": row.host,
                "port": row.port,
            }
            for row in self.endpoint_rows
        ]

    @allowed_endpoints.setter
    def allowed_endpoints(self, endpoints: list[dict[str, object]]) -> None:
        # 整批換掉；舊列成為 orphan 由 delete-orphan 刪除（主鍵是 uuid，不會撞鍵）
        self.endpoint_rows = [
            WireGuardPeerEndpoint(
                position=index,
                vmid=int(str(endpoint["vmid"])),
                name=str(endpoint.get("name") or ""),
                service=str(endpoint["service"]),
                host=str(endpoint["host"]),
                port=int(str(endpoint["port"])),
            )
            for index, endpoint in enumerate(endpoints)
        ]


__all__ = [
    "MANUAL_CONFIG_DEVICE_ID",
    "MANUAL_CONFIG_REMOVED_PREFIX",
    "WireGuardPeer",
    "WireGuardPeerEndpoint",
]
