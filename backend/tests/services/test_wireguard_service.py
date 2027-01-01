from __future__ import annotations

import base64
import re
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError
from app.models.user import User
from app.models.wireguard_peer import WireGuardPeer, WireGuardPeerEndpoint
from app.schemas import ResourcePublic
from app.services.network import wireguard_service

# autouse fixture 會把 _owner_unusable_for_wireguard 換成永遠可用的替身；
# 模組載入時先存一份真的，專門驗證擁有者判斷本身
_real_owner_unusable = wireguard_service._owner_unusable_for_wireguard
_real_ensure_pve_listing_available = wireguard_service._ensure_pve_listing_available


@pytest.fixture(autouse=True)
def _default_wireguard_vm_subnet(monkeypatch) -> None:
    monkeypatch.setattr(
        wireguard_service.ip_management_service,
        "get_subnet_config",
        lambda _session: None,
    )


@pytest.fixture(autouse=True)
def _default_wireguard_endpoint_settings(monkeypatch) -> None:
    # 端點主機／連接埠與網段都可由 .env 覆寫；固定成預設值，
    # 寫死預期的連線測試才不會因開發者本機設定而假失敗
    monkeypatch.setattr(wireguard_service.settings, "WIREGUARD_ENDPOINT_HOST", "")
    monkeypatch.setattr(wireguard_service.settings, "WIREGUARD_ENDPOINT_PORT", 51821)
    monkeypatch.setattr(
        wireguard_service.settings, "WIREGUARD_CLIENT_SUBNET", "10.250.0.0/16"
    )
    monkeypatch.setattr(
        wireguard_service.settings, "WIREGUARD_VM_SUBNET", "10.10.0.0/16"
    )


@pytest.fixture(autouse=True)
def _default_wireguard_db_helpers(monkeypatch) -> None:
    # 預設放行未配發 IP 檢查、沒有孤兒 peer、擁有者可用、名下沒有 peer；
    # 個別測試要用真實行為時再 monkeypatch 覆寫
    monkeypatch.setattr(
        wireguard_service, "assert_publishable_vm_ip", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        wireguard_service, "_list_never_activated_peers", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service,
        "_owner_unusable_for_wireguard",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(wireguard_service, "_list_peers_by_user", lambda **_: [])
    monkeypatch.setattr(
        wireguard_service, "_ensure_pve_listing_available", lambda: None
    )


def _public_key(seed: int = 1) -> str:
    return base64.b64encode(bytes([seed]) * 32).decode("ascii")


class _RefreshSession:
    """只支援 _refresh_peer_locked 需要的 refresh（重讀時保持物件不變）。"""

    def refresh(self, *args, **kwargs) -> None:
        return None


def test_validate_public_key_rejects_malformed_values() -> None:
    invalid_key = re.escape(t("wireguard.invalidPublicKey"))
    with pytest.raises(BadRequestError, match=invalid_key):
        wireguard_service._validate_public_key("not-a-key")
    with pytest.raises(BadRequestError, match=invalid_key):
        wireguard_service._validate_public_key(base64.b64encode(bytes(32)).decode())


def test_allocate_tunnel_ip_reserves_gateway_and_existing_peer(monkeypatch) -> None:
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "list_tunnel_ips",
        lambda **_: {"10.250.0.2"},
    )

    assert wireguard_service._allocate_tunnel_ip(object()) == "10.250.0.3"


def test_resource_targets_are_running_authorized_and_inside_vm_subnet(
    monkeypatch,
) -> None:
    resources = [
        ResourcePublic(
            vmid=101,
            name="linux",
            status="running",
            node="pve1",
            type="lxc",
            ip_address="10.10.1.10",
        ),
        ResourcePublic(
            vmid=102,
            name="windows",
            status="running",
            node="pve1",
            type="qemu",
            ip_address="10.10.1.11",
        ),
        ResourcePublic(
            vmid=103,
            name="stopped",
            status="stopped",
            node="pve1",
            type="qemu",
            ip_address="10.10.1.12",
        ),
        ResourcePublic(
            vmid=104,
            name="outside",
            status="running",
            node="pve1",
            type="qemu",
            ip_address="192.168.1.10",
        ),
        ResourcePublic(
            vmid=105,
            name="ended-window",
            status="running",
            node="pve1",
            type="lxc",
            ip_address="10.10.1.13",
            start_blocked_reason="window_ended",
        ),
        ResourcePublic(
            vmid=106,
            name="expired-ttl",
            status="running",
            node="pve1",
            type="lxc",
            ip_address="10.10.1.14",
            expiry_date=(datetime.now(UTC) - timedelta(days=1)).date(),
        ),
    ]
    monkeypatch.setattr(
        wireguard_service.resource_service,
        "list_by_user",
        lambda **_: resources,
    )

    targets = wireguard_service._resource_targets(
        session=object(), user_id=uuid.uuid4()
    )

    assert [(item.vmid, item.service, item.port) for item in targets] == [
        (101, "ssh", 22),
        (102, "ssh", 22),
        (102, "rdp", 3389),
    ]


def test_resource_targets_use_configured_platform_subnet(monkeypatch) -> None:
    resource = ResourcePublic(
        vmid=205,
        name="course-lxc",
        status="running",
        node="pve1",
        type="lxc",
        ip_address="192.168.60.105",
    )
    monkeypatch.setattr(
        wireguard_service.ip_management_service,
        "get_subnet_config",
        lambda _session: SimpleNamespace(cidr="192.168.60.0/24"),
    )
    monkeypatch.setattr(
        wireguard_service.resource_service,
        "list_by_user",
        lambda **_: [resource],
    )

    targets = wireguard_service._resource_targets(
        session=object(), user_id=uuid.uuid4()
    )

    assert [(item.vmid, item.host, item.port) for item in targets] == [
        (205, "192.168.60.105", 22)
    ]


def test_resource_targets_prefer_allocated_ip_over_guest_reported_ip(
    monkeypatch,
) -> None:
    """guest agent 回報的 IP 可被 VM 擁有者改成同學的位址；有配發紀錄就以它為準。

    沒有配發紀錄時回報值不可直接信任：必須先通過發布檢查
    （不是配給別台或預留的位址），通過後才沿用回報值。
    """
    resources = [
        ResourcePublic(
            vmid=301,
            name="spoofed",
            status="running",
            node="pve1",
            type="lxc",
            # 擁有者在機器裡把位址改成同學那台
            ip_address="10.10.1.57",
        ),
        ResourcePublic(
            vmid=302,
            name="manual",
            status="running",
            node="pve1",
            type="lxc",
            ip_address="10.10.1.80",
        ),
    ]
    monkeypatch.setattr(
        wireguard_service.resource_service,
        "list_by_user",
        lambda **_: resources,
    )
    allocations = {301: "10.10.1.21"}
    monkeypatch.setattr(
        wireguard_service.resource_repo,
        "get_allocated_ip_address",
        lambda *, session, vmid: allocations.get(vmid),
    )
    checked: list[tuple[str, int]] = []

    def _publishable(_session, ip_address, *, vmid):
        checked.append((ip_address, vmid))

    monkeypatch.setattr(wireguard_service, "assert_publishable_vm_ip", _publishable)

    targets = wireguard_service._resource_targets(
        session=object(), user_id=uuid.uuid4()
    )

    assert [(item.vmid, item.host) for item in targets] == [
        (301, "10.10.1.21"),
        # 沒有配發紀錄（手動建的機器）且通過發布檢查才沿用回報值
        (302, "10.10.1.80"),
    ]
    # 有配發紀錄的 301 不需檢查；只有 302 的回報值要先被檢查過
    assert checked == [("10.10.1.80", 302)]


def test_gateway_acl_uses_configured_subnet_and_removes_stale_targets(
    monkeypatch,
) -> None:
    class FakeClient:
        closed = False

        def close(self) -> None:
            self.closed = True

    session = object()
    client = FakeClient()
    scripts: list[str] = []
    monkeypatch.setattr(
        wireguard_service.ip_management_service,
        "get_subnet_config",
        lambda current_session: (
            SimpleNamespace(cidr="192.168.60.0/24")
            if current_session is session
            else None
        ),
    )
    monkeypatch.setattr(
        wireguard_service,
        "_gateway_client",
        lambda current_session: (None, client),
    )
    monkeypatch.setattr(
        wireguard_service,
        "_run_locked",
        lambda _client, script, _message: scripts.append(script) or _public_key(9),
    )
    monkeypatch.setattr(
        wireguard_service.settings, "WIREGUARD_SESSION_TTL_SECONDS", 28800
    )

    public_key = wireguard_service._sync_gateway_peer(
        session=session,
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        old_public_key=_public_key(1),
        old_endpoints=[
            {"vmid": 101, "service": "ssh", "host": "10.10.1.10", "port": 22}
        ],
        new_endpoints=[
            {
                "vmid": 205,
                "service": "ssh",
                "host": "192.168.60.105",
                "port": 22,
            }
        ],
        old_peer_active=True,
    )

    assert public_key == _public_key(9)
    assert client.closed is True

    # 逐行檢查主指令：trap 的 cleanup 是同一行裡的引號字串，
    # 只做子字串檢查會把 cleanup 裡的 delete／add 誤認成主指令。
    lines = scripts[0].splitlines()
    delete_lines = [line for line in lines if line.startswith("nft delete element")]
    add_lines = [line for line in lines if line.startswith("nft add element")]
    old_tuple = "10.250.0.8 . 10.10.1.10 . 22"
    new_tuple = "10.250.0.8 . 192.168.60.105 . 22"

    # 舊端點只刪不加；新端點先刪舊殘留再以租約期限加回
    assert [line for line in delete_lines if old_tuple in line] != []
    assert not any(old_tuple in line for line in add_lines)
    assert [line for line in delete_lines if new_tuple in line] != []
    new_add_lines = [line for line in add_lines if new_tuple in line]
    assert len(new_add_lines) == 1
    assert "timeout 28800s" in new_add_lines[0]

    def _line_index(startswith: str, needle: str) -> int:
        return next(
            index
            for index, line in enumerate(lines)
            if line.startswith(startswith) and needle in line
        )

    # 新端點的 add 排在它自己的 delete 之後、trap - EXIT 之前，
    # 否則先加後刪會把新放行刪掉
    assert _line_index("nft delete element", new_tuple) < _line_index(
        "nft add element", new_tuple
    )
    assert _line_index("nft add element", new_tuple) < lines.index("trap - EXIT")

    # 失敗時 cleanup 要還原舊 ACL（加回舊端點、刪掉只屬於新清單的端點）
    trap_lines = [line for line in lines if line.startswith("trap '")]
    assert len(trap_lines) == 1
    trap_segments = trap_lines[0].split("; ")
    assert any(
        "nft add element" in segment and old_tuple in segment
        for segment in trap_segments
    )
    assert any(
        "nft delete element" in segment and new_tuple in segment
        for segment in trap_segments
    )
    assert not any(
        "nft add element" in segment and new_tuple in segment
        for segment in trap_segments
    )


def test_gateway_acl_rejects_new_target_outside_configured_subnet(
    monkeypatch,
) -> None:
    session = object()
    monkeypatch.setattr(
        wireguard_service.ip_management_service,
        "get_subnet_config",
        lambda _session: SimpleNamespace(cidr="192.168.60.0/24"),
    )

    with pytest.raises(
        BadRequestError, match=re.escape(t("wireguard.storedAclEndpointInvalid"))
    ):
        wireguard_service._sync_gateway_peer(
            session=session,
            public_key=_public_key(1),
            tunnel_ip="10.250.0.8",
            old_public_key=_public_key(1),
            old_endpoints=[],
            new_endpoints=[
                {"vmid": 205, "service": "ssh", "host": "10.10.1.10", "port": 22}
            ],
            old_peer_active=True,
        )


def test_connect_reuses_device_address_and_activates_only_after_gateway_sync(
    monkeypatch,
) -> None:
    user_id = uuid.uuid4()
    peer = WireGuardPeer(
        user_id=user_id,
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=False,
    )
    saved_active_states: list[bool] = []
    # sync 與 save 寫進同一個事件清單：同步當下 peer 還不應啟用、
    # 公鑰還應是舊的；只有同步成功之後才改欄位並存檔
    events: list[tuple[str, bool, str]] = []

    def _fake_save(**kwargs):
        saved_active_states.append(kwargs["peer"].active)
        events.append(("save", kwargs["peer"].active, kwargs["peer"].public_key))
        return kwargs["peer"]

    def _fake_sync(**_kwargs):
        events.append(("sync", peer.active, peer.public_key))
        return _public_key(9)

    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_user_device",
        lambda **_: peer,
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_public_key",
        lambda **_: None,
    )
    monkeypatch.setattr(wireguard_service.peer_repo, "save", _fake_save)
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(wireguard_service, "_sync_gateway_peer", _fake_sync)
    monkeypatch.setattr(
        wireguard_service.gateway_config_repo,
        "get_gateway_config",
        lambda _: SimpleNamespace(host="192.168.100.143"),
    )

    response = wireguard_service.connect(
        session=_RefreshSession(),
        user_id=user_id,
        device_id="device-1234",
        public_key=_public_key(2),
    )

    assert response.interface_address == "10.250.0.8/32"
    assert response.endpoint == "192.168.100.143:51821"
    assert response.allowed_ips == ["10.10.0.0/16"]
    assert peer.public_key == _public_key(2)
    assert peer.active is True
    assert saved_active_states == [True]
    assert events == [
        ("sync", False, _public_key(1)),
        ("save", True, _public_key(2)),
    ]


def test_connect_rejects_public_key_owned_by_another_device(monkeypatch) -> None:
    user_id = uuid.uuid4()
    conflict = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="other-device",
        public_key=_public_key(3),
        tunnel_ip="10.250.0.9",
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_public_key",
        lambda **_: conflict,
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_user_device",
        lambda **_: None,
    )

    with pytest.raises(ConflictError):
        wireguard_service.connect(
            session=object(),
            user_id=user_id,
            device_id="device-1234",
            public_key=_public_key(3),
        )


def test_local_mode_can_transfer_inactive_peer_on_same_device(monkeypatch) -> None:
    old_user_id = uuid.uuid4()
    new_user_id = uuid.uuid4()
    peer = WireGuardPeer(
        user_id=old_user_id,
        device_id="device-1234",
        public_key=_public_key(3),
        tunnel_ip="10.250.0.9",
        active=False,
    )
    monkeypatch.setattr(
        wireguard_service.settings,
        "WIREGUARD_ALLOW_INACTIVE_PEER_TRANSFER",
        True,
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_public_key",
        lambda **_: peer,
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_user_device",
        lambda **_: None,
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: kwargs["peer"],
    )

    transferred = wireguard_service._get_or_create_peer(
        session=object(),
        user_id=new_user_id,
        device_id="device-1234",
        public_key=_public_key(3),
    )

    assert transferred.id == peer.id
    assert transferred.user_id == new_user_id


def test_connect_revokes_gateway_access_when_database_save_fails(monkeypatch) -> None:
    user_id = uuid.uuid4()
    peer = WireGuardPeer(
        user_id=user_id,
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=False,
    )

    class FakeSession:
        rolled_back = False

        def refresh(self, *args, **kwargs) -> None:
            return None

        def rollback(self) -> None:
            self.rolled_back = True

    session = FakeSession()
    cleanup_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_user_device",
        lambda **_: peer,
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_public_key",
        lambda **_: None,
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **_: (_ for _ in ()).throw(RuntimeError("database unavailable")),
    )
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **_: _public_key(9),
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_access",
        lambda **kwargs: cleanup_calls.append(kwargs),
    )
    monkeypatch.setattr(
        wireguard_service.gateway_config_repo,
        "get_gateway_config",
        lambda _: SimpleNamespace(host="192.168.100.143"),
    )

    with pytest.raises(RuntimeError, match="database unavailable"):
        wireguard_service.connect(
            session=session,
            user_id=user_id,
            device_id="device-1234",
            public_key=_public_key(2),
        )

    assert session.rolled_back is True
    assert len(cleanup_calls) == 1
    assert cleanup_calls[0]["public_key"] == _public_key(2)
    assert cleanup_calls[0]["tunnel_ip"] == "10.250.0.8"


def test_refresh_rebuilds_targets_and_renews_active_lease(monkeypatch) -> None:
    user_id = uuid.uuid4()
    old_expiry = datetime.now(UTC) + timedelta(minutes=10)
    peer = WireGuardPeer(
        user_id=user_id,
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=True,
        expires_at=old_expiry,
    )
    target = wireguard_service.WireGuardConnectionTarget(
        vmid=101,
        name="linux",
        service="ssh",
        host="10.10.1.10",
        port=22,
    )
    sync_calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_user_device",
        lambda **_: peer,
    )
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [target])
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **kwargs: sync_calls.append(kwargs) or _public_key(9),
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: kwargs["peer"],
    )
    monkeypatch.setattr(
        wireguard_service.gateway_config_repo,
        "get_gateway_config",
        lambda _: SimpleNamespace(host="192.168.100.143"),
    )

    response = wireguard_service.refresh(
        session=_RefreshSession(), user_id=user_id, device_id="device-1234"
    )

    assert response.connections == [target]
    assert response.interface_address == "10.250.0.8/32"
    assert peer.expires_at is not None and peer.expires_at > old_expiry
    assert sync_calls[0]["new_endpoints"][0]["host"] == "10.10.1.10"


def test_refresh_rejects_expired_peer(monkeypatch) -> None:
    user_id = uuid.uuid4()
    peer = WireGuardPeer(
        user_id=user_id,
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=True,
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "get_by_user_device",
        lambda **_: peer,
    )

    with pytest.raises(
        ConflictError, match=re.escape(t("wireguard.sessionInactiveOrExpired"))
    ):
        wireguard_service.refresh(
            session=object(), user_id=user_id, device_id="device-1234"
        )


def test_reconcile_marks_peer_inactive_when_gateway_replay_fails(
    monkeypatch,
) -> None:
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def refresh(self, *args, **kwargs) -> None:
            return None

    saved: list[WireGuardPeer] = []
    monkeypatch.setattr(wireguard_service, "Session", lambda _: FakeSession())
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "list_active_unexpired",
        lambda **_: [peer],
    )
    monkeypatch.setattr(wireguard_service, "_gateway_state_id", lambda _: "boot-2")
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(wireguard_service, "_remove_gateway_peer", lambda **_: None)
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **_: (_ for _ in ()).throw(BadRequestError("replay rejected")),
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: saved.append(kwargs["peer"]) or kwargs["peer"],
    )
    monkeypatch.setattr(
        wireguard_service._reconcile_state, "last_gateway_state_id", "boot-1"
    )

    wireguard_service.reconcile_once()

    assert saved == [peer]
    assert peer.active is False
    assert peer.allowed_endpoints == []
    assert peer.revoked_at is not None


def test_reconcile_updates_acl_without_gateway_restart(monkeypatch) -> None:
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    peer.allowed_endpoints = [
        {"vmid": 100, "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def refresh(self, *args, **kwargs) -> None:
            return None

    sync_calls: list[dict] = []
    saved: list[WireGuardPeer] = []
    monkeypatch.setattr(wireguard_service, "Session", lambda _: FakeSession())
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "list_active_unexpired",
        lambda **_: [peer],
    )
    monkeypatch.setattr(wireguard_service, "_gateway_state_id", lambda _: "boot-1")
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **kwargs: sync_calls.append(kwargs) or _public_key(9),
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: saved.append(kwargs["peer"]) or kwargs["peer"],
    )
    monkeypatch.setattr(
        wireguard_service._reconcile_state, "last_gateway_state_id", "boot-1"
    )

    wireguard_service.reconcile_once()

    assert len(sync_calls) == 1
    assert sync_calls[0]["old_endpoints"] != []
    assert sync_calls[0]["new_endpoints"] == []
    assert peer.allowed_endpoints == []
    assert saved == [peer]


# ── 每人裝置上限與啟用失敗的孤兒列 ──────────────────────────────


def test_get_or_create_peer_rejects_when_user_at_device_limit(monkeypatch) -> None:
    # 全部都是啟用中的裝置，沒有已撤銷列可回收，才回上限
    user_id = uuid.uuid4()
    peers = [
        WireGuardPeer(
            user_id=user_id,
            device_id=f"device-{index:04d}",
            public_key=_public_key(index + 1),
            tunnel_ip=f"10.250.0.{index + 2}",
            active=True,
        )
        for index in range(wireguard_service._MAX_PEERS_PER_USER)
    ]
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_user_device", lambda **_: None
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_public_key", lambda **_: None
    )
    monkeypatch.setattr(
        wireguard_service, "_list_peers_by_user", lambda **_: list(peers)
    )

    with pytest.raises(
        ConflictError,
        match=re.escape(
            t("wireguard.tooManyDevices", limit=wireguard_service._MAX_PEERS_PER_USER)
        ),
    ):
        wireguard_service._get_or_create_peer(
            session=object(),
            user_id=user_id,
            device_id="device-9999",
            public_key=_public_key(99),
        )


class _EvictionSession:
    """記錄刪除與提交，並在 delete 時真的從清單拿掉那筆。"""

    def __init__(self, peers: list[WireGuardPeer]) -> None:
        self.peers = peers
        self.deleted: list[WireGuardPeer] = []
        self.commits = 0

    def refresh(self, *args, **kwargs) -> None:
        return None

    def delete(self, peer: WireGuardPeer) -> None:
        self.deleted.append(peer)
        self.peers.remove(peer)

    def commit(self) -> None:
        self.commits += 1


def test_get_or_create_peer_evicts_oldest_revoked_peer_when_at_limit(
    monkeypatch,
) -> None:
    user_id = uuid.uuid4()
    now = datetime.now(UTC)
    oldest_revoked = WireGuardPeer(
        user_id=user_id,
        device_id="device-oldest",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.2",
        active=False,
        revoked_at=now - timedelta(days=5),
    )
    newer_revoked = WireGuardPeer(
        user_id=user_id,
        device_id="device-newer",
        public_key=_public_key(2),
        tunnel_ip="10.250.0.3",
        active=False,
        revoked_at=now - timedelta(days=1),
    )
    active_peers = [
        WireGuardPeer(
            user_id=user_id,
            device_id=f"device-active-{index}",
            public_key=_public_key(10 + index),
            tunnel_ip=f"10.250.0.{10 + index}",
            active=True,
        )
        for index in range(wireguard_service._MAX_PEERS_PER_USER - 2)
    ]
    peers = [newer_revoked, *active_peers, oldest_revoked]
    session = _EvictionSession(peers)
    removed: list[WireGuardPeer] = []
    saved: list[WireGuardPeer] = []
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_user_device", lambda **_: None
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_public_key", lambda **_: None
    )
    monkeypatch.setattr(
        wireguard_service, "_list_peers_by_user", lambda **_: list(peers)
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_tunnel_ips", lambda **_: set()
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **kwargs: removed.append(kwargs["peer"]),
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: saved.append(kwargs["peer"]) or kwargs["peer"],
    )

    created = wireguard_service._get_or_create_peer(
        session=session,
        user_id=user_id,
        device_id="device-9999",
        public_key=_public_key(99),
    )

    # 先清最舊的那筆 Gateway 再刪列，刪完重新計數才建立新裝置
    assert removed == [oldest_revoked]
    assert session.deleted == [oldest_revoked]
    assert session.commits == 1
    assert created.device_id == "device-9999"
    assert created.tunnel_ip == "10.250.0.2"
    assert saved == [created]
    assert newer_revoked in peers


def test_get_or_create_peer_keeps_revoked_peer_when_gateway_cleanup_fails(
    monkeypatch,
) -> None:
    user_id = uuid.uuid4()
    revoked = WireGuardPeer(
        user_id=user_id,
        device_id="device-revoked",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.2",
        active=False,
        revoked_at=datetime.now(UTC) - timedelta(days=1),
    )
    peers = [
        WireGuardPeer(
            user_id=user_id,
            device_id=f"device-active-{index}",
            public_key=_public_key(10 + index),
            tunnel_ip=f"10.250.0.{10 + index}",
            active=True,
        )
        for index in range(wireguard_service._MAX_PEERS_PER_USER - 1)
    ]
    peers.append(revoked)
    session = _EvictionSession(peers)
    saved: list[WireGuardPeer] = []
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_user_device", lambda **_: None
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_public_key", lambda **_: None
    )
    monkeypatch.setattr(
        wireguard_service, "_list_peers_by_user", lambda **_: list(peers)
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **_: (_ for _ in ()).throw(RuntimeError("gateway down")),
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: saved.append(kwargs["peer"]) or kwargs["peer"],
    )

    with pytest.raises(RuntimeError, match="gateway down"):
        wireguard_service._get_or_create_peer(
            session=session,
            user_id=user_id,
            device_id="device-9999",
            public_key=_public_key(99),
        )

    # Gateway 清不掉就不能刪列，也不能建立新裝置
    assert session.deleted == []
    assert saved == []
    assert revoked in peers


def test_get_or_create_peer_does_not_evict_current_manual_config(monkeypatch) -> None:
    from app.models.wireguard_peer import MANUAL_CONFIG_DEVICE_ID

    user_id = uuid.uuid4()
    manual = WireGuardPeer(
        user_id=user_id,
        device_id=MANUAL_CONFIG_DEVICE_ID,
        public_key=_public_key(1),
        tunnel_ip="10.250.0.2",
        active=False,
        revoked_at=datetime.now(UTC) - timedelta(days=1),
    )
    peers = [
        WireGuardPeer(
            user_id=user_id,
            device_id=f"device-active-{index}",
            public_key=_public_key(10 + index),
            tunnel_ip=f"10.250.0.{10 + index}",
            active=True,
        )
        for index in range(wireguard_service._MAX_PEERS_PER_USER - 1)
    ]
    peers.append(manual)
    removed: list[WireGuardPeer] = []
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_user_device", lambda **_: None
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_public_key", lambda **_: None
    )
    monkeypatch.setattr(
        wireguard_service, "_list_peers_by_user", lambda **_: list(peers)
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **kwargs: removed.append(kwargs["peer"]),
    )

    with pytest.raises(
        ConflictError,
        match=re.escape(
            t("wireguard.tooManyDevices", limit=wireguard_service._MAX_PEERS_PER_USER)
        ),
    ):
        wireguard_service._get_or_create_peer(
            session=object(),
            user_id=user_id,
            device_id="device-9999",
            public_key=_public_key(99),
        )

    assert removed == []


def test_activate_peer_marks_never_activated_peer_revoked_on_sync_failure(
    monkeypatch,
) -> None:
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=False,
    )
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(
        wireguard_service, "_endpoint_host", lambda _: "192.168.100.143"
    )
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **_: (_ for _ in ()).throw(RuntimeError("gateway down")),
    )
    saved: list[WireGuardPeer] = []
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: saved.append(kwargs["peer"]) or kwargs["peer"],
    )

    with pytest.raises(RuntimeError, match="gateway down"):
        wireguard_service._activate_peer(
            session=_RefreshSession(),
            peer=peer,
            public_key=_public_key(1),
            update_last_connected=True,
        )

    assert peer.active is False
    assert peer.revoked_at is not None
    assert peer.expires_at is not None
    assert saved == [peer]


def test_activate_peer_keeps_previously_activated_peer_on_sync_failure(
    monkeypatch,
) -> None:
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        last_connected_at=datetime.now(UTC),
    )
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(
        wireguard_service, "_endpoint_host", lambda _: "192.168.100.143"
    )
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **_: (_ for _ in ()).throw(RuntimeError("gateway down")),
    )
    saved: list[WireGuardPeer] = []
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: saved.append(kwargs["peer"]) or kwargs["peer"],
    )

    with pytest.raises(RuntimeError, match="gateway down"):
        wireguard_service._activate_peer(
            session=_RefreshSession(),
            peer=peer,
            public_key=_public_key(1),
            update_last_connected=True,
        )

    assert peer.active is True
    assert peer.revoked_at is None
    assert saved == []


# ── 既有 peer 不應把配址鎖握到 SSH ──────────────────────────────


def test_get_or_create_peer_ends_transaction_when_lock_held(monkeypatch) -> None:
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=False,
    )

    class PgSession:
        def get_bind(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, *_args, **_kwargs):
            return None

    ended: list[object] = []
    monkeypatch.setattr(
        wireguard_service, "end_read_transaction", lambda session: ended.append(session)
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_user_device", lambda **_: peer
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_public_key", lambda **_: None
    )

    session = PgSession()
    assert (
        wireguard_service._get_or_create_peer(
            session=session,
            user_id=peer.user_id,
            device_id="device-1234",
            public_key=_public_key(1),
        )
        is peer
    )
    assert ended == [session]


# ── 擁有者停用後 reconciler 撤銷 ────────────────────────────────


def test_reconcile_revokes_peer_of_unusable_owner(monkeypatch) -> None:
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def refresh(self, *args, **kwargs) -> None:
            return None

    removed: list[WireGuardPeer] = []
    saved: list[WireGuardPeer] = []
    monkeypatch.setattr(wireguard_service, "Session", lambda _: FakeSession())
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_active_unexpired", lambda **_: [peer]
    )
    monkeypatch.setattr(wireguard_service, "_gateway_state_id", lambda _: "boot-1")
    monkeypatch.setattr(
        wireguard_service,
        "_owner_unusable_for_wireguard",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        wireguard_service,
        "_resource_targets",
        lambda **_: (_ for _ in ()).throw(AssertionError("should not recompute")),
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **kwargs: removed.append(kwargs["peer"]),
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: saved.append(kwargs["peer"]) or kwargs["peer"],
    )

    wireguard_service.reconcile_once()

    assert removed == [peer]
    assert saved == [peer]
    assert peer.active is False
    assert peer.revoked_at is not None


def test_reconcile_purges_never_activated_orphan(monkeypatch) -> None:
    orphan = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=False,
        created_at=datetime.now(UTC) - timedelta(hours=2),
    )

    class FakeSession:
        def __init__(self) -> None:
            self.deleted: list[object] = []
            self.commits = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def refresh(self, *args, **kwargs) -> None:
            return None

        def delete(self, obj) -> None:
            self.deleted.append(obj)

        def commit(self) -> None:
            self.commits += 1

    session = FakeSession()
    monkeypatch.setattr(wireguard_service, "Session", lambda _: session)
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_active_unexpired", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service, "_list_never_activated_peers", lambda **_: [orphan]
    )
    monkeypatch.setattr(wireguard_service, "_remove_gateway_peer", lambda **_: None)

    wireguard_service.reconcile_once()

    assert session.deleted == [orphan]
    assert session.commits == 1


# ── 班級機器不受個人到期日影響 ──────────────────────────────────


def test_resource_targets_keep_teaching_class_machine_after_end_date(
    monkeypatch,
) -> None:
    resource = ResourcePublic(
        vmid=401,
        name="class-machine",
        status="running",
        node="pve1",
        type="lxc",
        ip_address="10.10.1.40",
        teaching_class_id=uuid.uuid4(),
        allocation_scope="teaching_class",
        # 結束日當天 00:00 UTC 就已過，但班級當天還要上課
        expiry_date=(datetime.now(UTC) - timedelta(days=1)).date(),
    )
    monkeypatch.setattr(
        wireguard_service.resource_service, "list_by_user", lambda **_: [resource]
    )

    targets = wireguard_service._resource_targets(
        session=object(), user_id=uuid.uuid4()
    )

    assert [(item.vmid, item.host) for item in targets] == [(401, "10.10.1.40")]


# ── 沒有配發紀錄時回報 IP 要通過發布檢查 ─────────────────────────


def test_resource_targets_skip_unallocated_ip_held_by_other_vm(monkeypatch) -> None:
    resources = [
        ResourcePublic(
            vmid=501,
            name="spoofed",
            status="running",
            node="pve1",
            type="lxc",
            ip_address="10.10.1.57",
        ),
        ResourcePublic(
            vmid=502,
            name="manual",
            status="running",
            node="pve1",
            type="lxc",
            ip_address="10.10.1.80",
        ),
    ]
    monkeypatch.setattr(
        wireguard_service.resource_service, "list_by_user", lambda **_: resources
    )
    monkeypatch.setattr(
        wireguard_service.resource_repo,
        "get_allocated_ip_address",
        lambda *, session, vmid: None,
    )

    def assert_publishable(session, ip, *, vmid):
        if vmid == 501:
            raise BadRequestError("held by another vm")

    monkeypatch.setattr(
        wireguard_service, "assert_publishable_vm_ip", assert_publishable
    )

    targets = wireguard_service._resource_targets(
        session=object(), user_id=uuid.uuid4()
    )

    assert [(item.vmid, item.host) for item in targets] == [(502, "10.10.1.80")]


# ── reconcile 處理前要重讀最新狀態 ──────────────────────────


def test_owner_unusable_for_wireguard_covers_inactive_deleted_and_missing() -> None:
    """停用、刪除或不存在的擁有者，reconciler 都要撤銷其 peer。"""

    class _Session:
        def __init__(self, owner):
            self._owner = owner

        def get(self, _model, _pk):
            return self._owner

    def _user(**overrides) -> User:
        values = {
            "email": "user@example.edu",
            "hashed_password": "x",
            "is_active": True,
        }
        values.update(overrides)
        return User(**values)

    assert _real_owner_unusable(_Session(None), uuid.uuid4()) is True
    assert _real_owner_unusable(_Session(_user(is_active=False)), uuid.uuid4()) is True
    assert (
        _real_owner_unusable(
            _Session(_user(deleted_at=datetime.now(UTC))), uuid.uuid4()
        )
        is True
    )
    assert _real_owner_unusable(_Session(_user()), uuid.uuid4()) is False


def _sqlite_wireguard_engine():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    WireGuardPeer.__table__.create(engine)
    WireGuardPeerEndpoint.__table__.create(engine)
    return engine


def _seed_sqlite_peer(engine, *, active=True, expires_at=None, endpoints=None):
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=active,
        expires_at=expires_at,
    )
    if endpoints is not None:
        peer.allowed_endpoints = endpoints
    with Session(engine) as session:
        session.add(peer)
        session.commit()
        peer_id = peer.id
    return peer_id


def _seed_sqlite_peer_distinct(
    engine,
    *,
    index: int,
    active=True,
    expires_at=None,
    endpoints=None,
    revoked_at=None,
):
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id=f"device-{index}",
        public_key=_public_key(index),
        tunnel_ip=f"10.250.0.{10 + index}",
        active=active,
        expires_at=expires_at,
        revoked_at=revoked_at,
    )
    if endpoints is not None:
        peer.allowed_endpoints = endpoints
    with Session(engine) as session:
        session.add(peer)
        session.commit()
        return peer.id


def _delete_sqlite_peer(engine, peer_id) -> None:
    with Session(engine) as session:
        peer = session.get(WireGuardPeer, peer_id)
        assert peer is not None
        session.delete(peer)
        session.commit()


def _mutate_sqlite_peer(engine, peer_id, **changes) -> None:
    with Session(engine) as session:
        peer = session.get(WireGuardPeer, peer_id)
        assert peer is not None
        for name, value in changes.items():
            setattr(peer, name, value)
        session.add(peer)
        session.commit()


def _as_aware(value):
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def test_refresh_peer_locked_reloads_all_fields_from_second_session() -> None:
    """A 讀出後 B 改了 active／expires_at／public_key／端點，A 鎖住重讀
    後四者都要是 B 寫的新值（只重載 endpoint_rows 時前三者還是舊的）。"""
    engine = _sqlite_wireguard_engine()
    old_endpoints = [
        {"vmid": 101, "name": "old", "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]
    new_expiry = datetime.now(UTC) + timedelta(hours=8)
    new_endpoints = [
        {"vmid": 102, "name": "new", "service": "ssh", "host": "10.10.1.11", "port": 22}
    ]
    peer_id = _seed_sqlite_peer(
        engine,
        active=True,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        endpoints=old_endpoints,
    )
    with Session(engine) as session_a:
        peer = session_a.get(WireGuardPeer, peer_id)
        assert peer is not None
        assert peer.active is True
        assert peer.public_key == _public_key(1)
        assert peer.allowed_endpoints == old_endpoints
        _mutate_sqlite_peer(
            engine,
            peer_id,
            active=False,
            expires_at=new_expiry,
            public_key=_public_key(2),
            allowed_endpoints=new_endpoints,
        )
        wireguard_service._refresh_peer_locked(session_a, peer)
        assert peer.active is False
        assert _as_aware(peer.expires_at) == new_expiry
        assert peer.public_key == _public_key(2)
        assert peer.allowed_endpoints == new_endpoints


def test_reconcile_expired_loop_skips_peer_renewed_before_its_turn(
    monkeypatch,
) -> None:
    """清單讀出後使用者已重新連線拿到新租約：不能照舊清單移除並標 inactive。"""
    engine = _sqlite_wireguard_engine()
    peer_id = _seed_sqlite_peer(
        engine,
        active=True,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        endpoints=[
            {
                "vmid": 101,
                "name": "",
                "service": "ssh",
                "host": "10.10.1.10",
                "port": 22,
            }
        ],
    )
    real_list_expired = wireguard_service.peer_repo.list_expired_active

    def renewing_list_expired(*, session, now):
        peers = real_list_expired(session=session, now=now)
        assert len(peers) == 1
        _mutate_sqlite_peer(
            engine,
            peers[0].id,
            expires_at=datetime.now(UTC) + timedelta(hours=8),
        )
        return peers

    removed: list[WireGuardPeer] = []
    monkeypatch.setattr(wireguard_service, "Session", lambda _engine: Session(engine))
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", renewing_list_expired
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_active_unexpired", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **kwargs: removed.append(kwargs["peer"]),
    )

    wireguard_service.reconcile_once()

    assert removed == []
    with Session(engine) as session:
        peer = session.get(WireGuardPeer, peer_id)
        assert peer is not None
        assert peer.active is True
        assert _as_aware(peer.expires_at) > datetime.now(UTC)


def test_reconcile_active_loop_skips_peer_disconnected_before_its_turn(
    monkeypatch,
) -> None:
    """查 Gateway 狀態期間使用者已中斷連線：不能依舊清單把 peer 加回。"""
    engine = _sqlite_wireguard_engine()
    peer_id = _seed_sqlite_peer(
        engine,
        active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        endpoints=[
            {
                "vmid": 101,
                "name": "",
                "service": "ssh",
                "host": "10.10.1.10",
                "port": 22,
            }
        ],
    )

    def state_id(session):
        wireguard_service.end_read_transaction(session)
        _mutate_sqlite_peer(
            engine,
            peer_id,
            active=False,
            expires_at=datetime.now(UTC),
            revoked_at=datetime.now(UTC),
        )
        return "boot-2"

    sync_calls: list[dict] = []
    removed: list[WireGuardPeer] = []
    monkeypatch.setattr(wireguard_service, "Session", lambda _engine: Session(engine))
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(wireguard_service, "_gateway_state_id", state_id)
    monkeypatch.setattr(
        wireguard_service._reconcile_state, "last_gateway_state_id", "boot-1"
    )
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **kwargs: sync_calls.append(kwargs) or _public_key(9),
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **kwargs: removed.append(kwargs["peer"]),
    )

    wireguard_service.reconcile_once()

    assert sync_calls == []
    assert removed == []


def test_reconcile_active_loop_skips_peer_disconnected_during_targets(
    monkeypatch,
) -> None:
    """算目標期間使用者已中斷連線：_resource_targets 會結束讀取交易
    放掉列鎖，鎖到重讀後仍要抓得到停用，不能把 peer 加回去。"""
    engine = _sqlite_wireguard_engine()
    peer_id = _seed_sqlite_peer(
        engine,
        active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        endpoints=[
            {
                "vmid": 101,
                "name": "",
                "service": "ssh",
                "host": "10.10.1.10",
                "port": 22,
            }
        ],
    )

    def targets(*, session, user_id, existing_endpoints=None, **_kwargs):
        wireguard_service.end_read_transaction(session)
        _mutate_sqlite_peer(
            engine,
            peer_id,
            active=False,
            expires_at=datetime.now(UTC),
            revoked_at=datetime.now(UTC),
        )
        return []

    sync_calls: list[dict] = []
    removed: list[WireGuardPeer] = []
    monkeypatch.setattr(wireguard_service, "Session", lambda _engine: Session(engine))
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(wireguard_service, "_gateway_state_id", lambda _: "boot-2")
    monkeypatch.setattr(
        wireguard_service._reconcile_state, "last_gateway_state_id", "boot-1"
    )
    monkeypatch.setattr(wireguard_service, "_resource_targets", targets)
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **kwargs: sync_calls.append(kwargs) or _public_key(9),
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **kwargs: removed.append(kwargs["peer"]),
    )

    wireguard_service.reconcile_once()

    assert sync_calls == []
    assert removed == []


def test_reconcile_expired_loop_continues_after_peer_deleted_before_its_turn(
    monkeypatch,
) -> None:
    """清單讀出後第一筆已由另一個 session 刪除：重載失敗要跳過那筆，
    後面的過期 peer 仍要移除並標成停用，不能整輪中斷。"""
    engine = _sqlite_wireguard_engine()
    endpoints = [
        {"vmid": 101, "name": "", "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]
    _seed_sqlite_peer_distinct(
        engine,
        index=1,
        active=True,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        endpoints=endpoints,
    )
    _seed_sqlite_peer_distinct(
        engine,
        index=2,
        active=True,
        expires_at=datetime.now(UTC) - timedelta(minutes=1),
        endpoints=endpoints,
    )
    real_list_expired = wireguard_service.peer_repo.list_expired_active
    deleted_ids: list = []

    def deleting_list_expired(*, session, now):
        peers = real_list_expired(session=session, now=now)
        assert len(peers) == 2
        peer_ids = [peer.id for peer in peers]
        _delete_sqlite_peer(engine, peer_ids[0])
        deleted_ids.append(peer_ids[0])
        return peers

    removed: list = []
    monkeypatch.setattr(wireguard_service, "Session", lambda _engine: Session(engine))
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", deleting_list_expired
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_active_unexpired", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **kwargs: removed.append(kwargs["peer"].id),
    )

    wireguard_service.reconcile_once()

    assert len(removed) == 1
    assert removed[0] not in deleted_ids
    with Session(engine) as session:
        assert session.get(WireGuardPeer, deleted_ids[0]) is None
        peer = session.get(WireGuardPeer, removed[0])
        assert peer is not None
        assert peer.active is False
        assert peer.revoked_at is not None
        assert peer.allowed_endpoints == []


def test_reconcile_active_loop_continues_after_peer_deleted_before_its_turn(
    monkeypatch,
) -> None:
    """有效清單讀出後第一筆已由另一個 session 刪除：重載失敗要跳過
    那筆，後面的 peer 仍要重播，不能整輪中斷。"""
    engine = _sqlite_wireguard_engine()
    endpoints = [
        {"vmid": 101, "name": "", "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]
    _seed_sqlite_peer_distinct(
        engine,
        index=1,
        active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        endpoints=endpoints,
    )
    _seed_sqlite_peer_distinct(
        engine,
        index=2,
        active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        endpoints=endpoints,
    )
    real_list_active = wireguard_service.peer_repo.list_active_unexpired
    deleted_ids: list = []

    def deleting_list_active(*, session, now):
        peers = real_list_active(session=session, now=now)
        assert len(peers) == 2
        peer_ids = [peer.id for peer in peers]
        _delete_sqlite_peer(engine, peer_ids[0])
        deleted_ids.append(peer_ids[0])
        return peers

    sync_calls: list[dict] = []
    monkeypatch.setattr(wireguard_service, "Session", lambda _engine: Session(engine))
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_active_unexpired", deleting_list_active
    )
    monkeypatch.setattr(wireguard_service, "_gateway_state_id", lambda _: "boot-2")
    monkeypatch.setattr(
        wireguard_service._reconcile_state, "last_gateway_state_id", "boot-1"
    )
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **kwargs: sync_calls.append(kwargs) or _public_key(9),
    )
    monkeypatch.setattr(wireguard_service, "_remove_gateway_peer", lambda **_: None)

    wireguard_service.reconcile_once()

    assert len(sync_calls) == 1
    with Session(engine) as session:
        assert session.get(WireGuardPeer, deleted_ids[0]) is None
        remaining = [
            peer
            for peer in session.exec(select(WireGuardPeer)).all()
            if peer.id not in deleted_ids
        ]
        assert len(remaining) == 1
        assert remaining[0].public_key == sync_calls[0]["public_key"]
        assert remaining[0].allowed_endpoints == []


def test_evict_oldest_revoked_peer_returns_false_when_candidate_deleted() -> None:
    """候選列在重載前已被另一個 session 刪除：重載失敗要回 False
    並保留，不可再讀已過期的候選物件拋錯。"""
    engine = _sqlite_wireguard_engine()
    peer_id = _seed_sqlite_peer_distinct(
        engine,
        index=1,
        active=False,
        expires_at=datetime.now(UTC) - timedelta(days=1),
        revoked_at=datetime.now(UTC) - timedelta(days=1),
    )
    with Session(engine) as session:
        peer = session.get(WireGuardPeer, peer_id)
        assert peer is not None
        _delete_sqlite_peer(engine, peer_id)
        assert (
            wireguard_service._evict_oldest_revoked_peer(
                session=session, peers=[peer], locked=False
            )
            is False
        )


def test_activate_peer_computes_targets_before_lock_and_holds_lock_until_save(
    monkeypatch,
) -> None:
    """_resource_targets 要在 refresh(with_for_update=True) 之前，
    refresh 到 save 之間不可有 commit。"""
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=False,
    )
    events: list[str] = []

    class OrderingSession:
        def __init__(self) -> None:
            self.refresh_calls: list[tuple] = []
            self.commits = 0

        def refresh(self, instance, *args, **kwargs) -> None:
            self.refresh_calls.append((args, kwargs))
            events.append("refresh")

        def commit(self) -> None:
            self.commits += 1

    session = OrderingSession()
    monkeypatch.setattr(
        wireguard_service,
        "_resource_targets",
        lambda **_: events.append("targets") or [],
    )
    monkeypatch.setattr(
        wireguard_service, "_endpoint_host", lambda _: "192.168.100.143"
    )

    def fake_sync(**_kwargs):
        assert session.commits == 0
        events.append("sync")
        return _public_key(9)

    def fake_save(**kwargs):
        assert session.commits == 0
        events.append("save")
        return kwargs["peer"]

    monkeypatch.setattr(wireguard_service, "_sync_gateway_peer", fake_sync)
    monkeypatch.setattr(wireguard_service.peer_repo, "save", fake_save)

    response = wireguard_service._activate_peer(
        session=session,
        peer=peer,
        public_key=_public_key(2),
        update_last_connected=True,
    )

    assert events == ["targets", "refresh", "sync", "save"]
    assert session.refresh_calls == [((), {"with_for_update": True})]
    assert session.commits == 0
    assert peer.active is True
    assert response.interface_address == "10.250.0.8/32"


def test_refresh_rejects_peer_disconnected_before_lock(monkeypatch) -> None:
    """refresh 進來時預檢通過、鎖到重讀發現已中斷：要拒絕，不可重新開通。"""
    peer = WireGuardPeer(
        user_id=uuid.uuid4(),
        device_id="device-1234",
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        active=True,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )

    class DisconnectingRefreshSession:
        def refresh(self, instance, *args, **kwargs) -> None:
            instance.active = False

    sync_calls: list[dict] = []
    monkeypatch.setattr(
        wireguard_service.peer_repo, "get_by_user_device", lambda **_: peer
    )
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(
        wireguard_service, "_endpoint_host", lambda _: "192.168.100.143"
    )
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **kwargs: sync_calls.append(kwargs) or _public_key(9),
    )

    with pytest.raises(
        ConflictError, match=re.escape(t("wireguard.sessionInactiveOrExpired"))
    ):
        wireguard_service.refresh(
            session=DisconnectingRefreshSession(),
            user_id=peer.user_id,
            device_id="device-1234",
        )

    assert sync_calls == []


def test_sync_gateway_peer_inactive_same_key_cleanup_removes_peer(
    monkeypatch,
) -> None:
    """停用的 peer 啟用失敗時，cleanup 不能把金鑰加回去：要移除 peer
    並刪掉新 ACL，否則沒有租約的 peer 會留在 Gateway。"""

    class FakeClient:
        def close(self) -> None:
            return None

    scripts: list[str] = []
    monkeypatch.setattr(
        wireguard_service, "_gateway_client", lambda _session: (None, FakeClient())
    )
    monkeypatch.setattr(
        wireguard_service,
        "_run_locked",
        lambda _client, script, _message: scripts.append(script) or _public_key(9),
    )

    wireguard_service._sync_gateway_peer(
        session=object(),
        public_key=_public_key(1),
        tunnel_ip="10.250.0.8",
        old_public_key=_public_key(1),
        old_endpoints=[
            {"vmid": 101, "service": "ssh", "host": "10.10.1.10", "port": 22}
        ],
        new_endpoints=[
            {"vmid": 102, "service": "ssh", "host": "10.10.1.11", "port": 22}
        ],
        old_peer_active=False,
    )

    trap_line = next(
        line for line in scripts[0].splitlines() if line.startswith("trap ")
    )
    assert f"peer {_public_key(1)} remove" in trap_line
    assert "allowed-ips" not in trap_line
    assert "10.250.0.8 . 10.10.1.11 . 22" in trap_line


# ── 暫時性失敗不能撤銷使用中的 peer ──────────────────


def _reconcile_peer(**overrides) -> WireGuardPeer:
    values = {
        "user_id": uuid.uuid4(),
        "device_id": "device-1234",
        "public_key": _public_key(1),
        "tunnel_ip": "10.250.0.8",
        "active": True,
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    values.update(overrides)
    return WireGuardPeer(**values)


class _ReconcileSession:
    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def refresh(self, *args, **kwargs) -> None:
        return None


def _patch_active_reconcile(monkeypatch, peer):
    monkeypatch.setattr(wireguard_service, "Session", lambda _: _ReconcileSession())
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_expired_active", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_revoked_before", lambda **_: []
    )
    monkeypatch.setattr(
        wireguard_service.peer_repo, "list_active_unexpired", lambda **_: [peer]
    )
    monkeypatch.setattr(wireguard_service, "_gateway_state_id", lambda _: "boot-2")
    monkeypatch.setattr(
        wireguard_service._reconcile_state, "last_gateway_state_id", "boot-1"
    )


def test_gateway_state_id_checks_units_are_active(monkeypatch) -> None:
    """systemctl show 對未啟動的單元也回 0，狀態檢查要先確認 is-active。"""

    class FakeClient:
        def close(self) -> None:
            return None

    commands: list[str] = []
    monkeypatch.setattr(
        wireguard_service, "_gateway_client", lambda _: (None, FakeClient())
    )
    monkeypatch.setattr(
        wireguard_service.gateway_service,
        "exec_checked",
        lambda _c, command, _m: commands.append(command) or "boot\n1\n2",
    )

    assert wireguard_service._gateway_state_id(object()) == "boot\n1\n2"
    script = commands[0]
    wg_check = script.index("systemctl is-active --quiet wg-quick@")
    firewall_check = script.index(
        'systemctl is-active --quiet "$SKYLAB_WG_FIREWALL_UNIT"'
    )
    assert (
        wg_check < firewall_check < script.index("cat /proc/sys/kernel/random/boot_id")
    )
    assert "set -eu" in script[:wg_check]


def test_ensure_pve_listing_available_raises_when_a_connection_fails(
    monkeypatch,
) -> None:
    def unavailable(**_kw):
        raise RuntimeError("one PVE connection down")

    monkeypatch.setattr(
        wireguard_service.proxmox_service, "list_all_resources", unavailable
    )
    monkeypatch.setattr(
        wireguard_service,
        "_ensure_pve_listing_available",
        _real_ensure_pve_listing_available,
    )
    with pytest.raises(wireguard_service.ProxmoxError):
        wireguard_service._ensure_pve_listing_available()


def test_resource_targets_skips_unknown_status_placeholder(monkeypatch) -> None:
    """單台 unknown 不代表整份清單不可信：沒有舊端點可保留時直接略過。"""
    resource = ResourcePublic(
        vmid=101,
        name="unknown",
        status="unknown",
        node="",
        type="lxc",
        can_control=False,
    )
    monkeypatch.setattr(
        wireguard_service.resource_service, "list_by_user", lambda **_: [resource]
    )
    assert (
        wireguard_service._resource_targets(session=object(), user_id=uuid.uuid4())
        == []
    )


def test_resource_targets_skips_unknown_but_keeps_running(monkeypatch) -> None:
    """connect／refresh 時一台 running 加一台 unknown：只放行 running 那台。"""
    resources = [
        ResourcePublic(
            vmid=101,
            name="running",
            status="running",
            node="pve1",
            type="lxc",
            ip_address="10.10.1.10",
        ),
        ResourcePublic(
            vmid=102,
            name="unknown",
            status="unknown",
            node="",
            type="lxc",
            can_control=False,
        ),
    ]
    monkeypatch.setattr(
        wireguard_service.resource_service, "list_by_user", lambda **_: resources
    )

    targets = wireguard_service._resource_targets(
        session=object(), user_id=uuid.uuid4()
    )

    assert [(item.vmid, item.service, item.port) for item in targets] == [
        (101, "ssh", 22)
    ]


def test_resource_targets_preserves_unknown_from_existing_endpoints(
    monkeypatch,
) -> None:
    """reconcile 傳入舊端點時，仍在清單中的 unknown 機器保留舊端點。"""
    resources = [
        ResourcePublic(
            vmid=102,
            name="unknown",
            status="unknown",
            node="",
            type="qemu",
            can_control=False,
        ),
        ResourcePublic(
            vmid=101,
            name="running",
            status="running",
            node="pve1",
            type="lxc",
            ip_address="10.10.1.10",
        ),
    ]
    monkeypatch.setattr(
        wireguard_service.resource_service, "list_by_user", lambda **_: resources
    )

    targets = wireguard_service._resource_targets(
        session=object(),
        user_id=uuid.uuid4(),
        existing_endpoints=[
            {
                "vmid": 102,
                "name": "unknown",
                "service": "ssh",
                "host": "10.10.1.11",
                "port": 22,
            },
            {
                "vmid": 102,
                "name": "unknown",
                "service": "rdp",
                "host": "10.10.1.11",
                "port": 3389,
            },
            {
                "vmid": 999,
                "name": "gone",
                "service": "ssh",
                "host": "10.10.1.99",
                "port": 22,
            },
        ],
    )

    assert [(item.vmid, item.service, item.host, item.port) for item in targets] == [
        (102, "ssh", "10.10.1.11", 22),
        (102, "rdp", "10.10.1.11", 3389),
        (101, "ssh", "10.10.1.10", 22),
    ]


def test_reconcile_keeps_lease_when_targets_unavailable(monkeypatch) -> None:
    """PVE 短暫連不上時不刪 ACL、不撤銷，下一輪 PVE 恢復後再重算。"""
    peer = _reconcile_peer()
    peer.allowed_endpoints = [
        {"vmid": 100, "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]
    _patch_active_reconcile(monkeypatch, peer)
    monkeypatch.setattr(
        wireguard_service,
        "_resource_targets",
        lambda **_: (_ for _ in ()).throw(wireguard_service.ProxmoxError("pve down")),
    )
    sync_calls: list[dict] = []
    removed: list[WireGuardPeer] = []
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **kwargs: sync_calls.append(kwargs),
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **kwargs: removed.append(kwargs["peer"]),
    )

    wireguard_service.reconcile_once()

    assert sync_calls == []
    assert removed == []
    assert peer.active is True
    assert peer.allowed_endpoints == [
        {"vmid": 100, "name": "", "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]
    # 狀態 id 不更新，下一輪仍會重播
    assert wireguard_service._reconcile_state.last_gateway_state_id == "boot-1"


def test_reconcile_preserves_unknown_endpoint_and_removes_gone(monkeypatch) -> None:
    """reconcile 時仍在清單中的 unknown 機器保留舊端點，不在清單的照常收回。"""
    peer = _reconcile_peer()
    peer.allowed_endpoints = [
        {"vmid": 102, "service": "ssh", "host": "10.10.1.11", "port": 22},
        {"vmid": 999, "service": "ssh", "host": "10.10.1.99", "port": 22},
    ]
    _patch_active_reconcile(monkeypatch, peer)
    monkeypatch.setattr(
        wireguard_service.resource_service,
        "list_by_user",
        lambda **_: [
            ResourcePublic(
                vmid=101,
                name="running",
                status="running",
                node="pve1",
                type="lxc",
                ip_address="10.10.1.10",
            ),
            ResourcePublic(
                vmid=102,
                name="unknown",
                status="unknown",
                node="",
                type="lxc",
                can_control=False,
            ),
        ],
    )
    sync_calls: list[dict] = []
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **kwargs: sync_calls.append(kwargs),
    )
    monkeypatch.setattr(wireguard_service.peer_repo, "save", lambda **kw: kw["peer"])

    wireguard_service.reconcile_once()

    assert len(sync_calls) == 1
    assert sync_calls[0]["new_endpoints"] == [
        {
            "vmid": 101,
            "name": "running",
            "service": "ssh",
            "host": "10.10.1.10",
            "port": 22,
        },
        {"vmid": 102, "name": "", "service": "ssh", "host": "10.10.1.11", "port": 22},
    ]
    assert peer.allowed_endpoints == sync_calls[0]["new_endpoints"]
    assert peer.active is True
    assert wireguard_service._reconcile_state.last_gateway_state_id == "boot-2"


def test_reconcile_with_unknown_updates_gateway_state_id(monkeypatch) -> None:
    """只有 unknown 機器時保留舊端點且不 deferred，狀態 id 仍要更新。"""
    peer = _reconcile_peer()
    peer.allowed_endpoints = [
        {"vmid": 102, "service": "ssh", "host": "10.10.1.11", "port": 22}
    ]
    _patch_active_reconcile(monkeypatch, peer)
    monkeypatch.setattr(
        wireguard_service.resource_service,
        "list_by_user",
        lambda **_: [
            ResourcePublic(
                vmid=102,
                name="unknown",
                status="unknown",
                node="",
                type="lxc",
                can_control=False,
            )
        ],
    )
    sync_calls: list[dict] = []
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **kwargs: sync_calls.append(kwargs),
    )
    monkeypatch.setattr(wireguard_service.peer_repo, "save", lambda **kw: kw["peer"])

    wireguard_service.reconcile_once()

    assert len(sync_calls) == 1
    assert sync_calls[0]["new_endpoints"] == [
        {"vmid": 102, "name": "", "service": "ssh", "host": "10.10.1.11", "port": 22}
    ]
    assert peer.active is True
    assert wireguard_service._reconcile_state.last_gateway_state_id == "boot-2"


def test_reconcile_keeps_lease_on_transient_sync_failure(monkeypatch) -> None:
    """Gateway 重開機途中服務未啟動時，同步失敗不撤銷、不移除 peer。"""
    peer = _reconcile_peer()
    peer.allowed_endpoints = [
        {"vmid": 100, "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]
    _patch_active_reconcile(monkeypatch, peer)
    monkeypatch.setattr(wireguard_service, "_resource_targets", lambda **_: [])
    monkeypatch.setattr(
        wireguard_service,
        "_sync_gateway_peer",
        lambda **_: (_ for _ in ()).throw(RuntimeError("ssh disconnected")),
    )
    removed: list[WireGuardPeer] = []
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **kwargs: removed.append(kwargs["peer"]),
    )

    wireguard_service.reconcile_once()

    assert removed == []
    assert peer.active is True
    assert peer.allowed_endpoints == [
        {"vmid": 100, "name": "", "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]
    assert wireguard_service._reconcile_state.last_gateway_state_id == "boot-1"


def test_reconcile_keeps_peer_of_unusable_owner_when_cleanup_fails(
    monkeypatch,
) -> None:
    """擁有者停用但 Gateway 移除失敗時保留端點，下一輪繼續移除。"""
    peer = _reconcile_peer()
    peer.allowed_endpoints = [
        {"vmid": 100, "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]
    _patch_active_reconcile(monkeypatch, peer)
    monkeypatch.setattr(
        wireguard_service,
        "_owner_unusable_for_wireguard",
        lambda *args, **kwargs: True,
    )
    monkeypatch.setattr(
        wireguard_service,
        "_remove_gateway_peer",
        lambda **_: (_ for _ in ()).throw(RuntimeError("gateway down")),
    )
    saved: list[WireGuardPeer] = []
    monkeypatch.setattr(
        wireguard_service.peer_repo,
        "save",
        lambda **kwargs: saved.append(kwargs["peer"]) or kwargs["peer"],
    )

    wireguard_service.reconcile_once()

    assert saved == []
    assert peer.active is True
    assert peer.allowed_endpoints == [
        {"vmid": 100, "name": "", "service": "ssh", "host": "10.10.1.10", "port": 22}
    ]


def test_gateway_client_connection_failure_is_502_not_raw(monkeypatch) -> None:
    """Gateway 連不上時不能讓 paramiko／socket 的原始例外變成 500。"""
    from app.exceptions import UpstreamServiceError

    config = SimpleNamespace(
        host="gw", ssh_port=22, ssh_user="root", encrypted_private_key="enc"
    )
    monkeypatch.setattr(
        wireguard_service.gateway_config_repo,
        "get_gateway_config",
        lambda _s: config,
    )
    monkeypatch.setattr(
        wireguard_service.gateway_config_repo,
        "get_decrypted_private_key",
        lambda _c: "pem",
    )

    def connect_fail(*_a, **_k):
        raise OSError("Connection refused")

    monkeypatch.setattr(wireguard_service.gateway_service, "make_client", connect_fail)

    with pytest.raises(UpstreamServiceError) as exc_info:
        wireguard_service._gateway_client(object())
    assert exc_info.value.status_code == 502


def test_run_locked_uses_privileged_command(monkeypatch) -> None:
    """flock／wg／nft 只有 root 能做，非 root 帳號要經免密碼 sudo。"""
    commands: list[str] = []
    monkeypatch.setattr(
        wireguard_service.gateway_service,
        "exec_checked",
        lambda _c, command, _m: commands.append(command) or "ok",
    )

    assert wireguard_service._run_locked(object(), "wg show wg0", "failed") == "ok"
    assert "sudo -n" in commands[0]
    assert "flock -w 15" in commands[0]
    assert "wg show wg0" in commands[0]
