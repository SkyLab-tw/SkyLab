"""手動匯入的 WireGuard 設定檔：註冊、啟用、中斷、移除。

資料庫用記憶體 SQLite、repository 與 wireguard_service 走真的；只有連到 Gateway 的
那一層（同步 peer、撤銷、查使用者的機器）換成替身。
"""

from __future__ import annotations

import base64
import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlmodel import Session, SQLModel, create_engine

from app.core.i18n import t, translate
from app.exceptions import ConflictError, NotFoundError
from app.models.wireguard_peer import MANUAL_CONFIG_DEVICE_ID, WireGuardPeer
from app.repositories import wireguard_peer as peer_repo
from app.schemas.wireguard import WireGuardConnectionTarget, WireGuardConnectRequest
from app.services.network import wireguard_manual_config_service as manual
from app.services.network import wireguard_service

GATEWAY_KEY = base64.b64encode(bytes([9]) * 32).decode("ascii")
TARGET = WireGuardConnectionTarget(
    vmid=101, name="linux", service="ssh", host="10.10.1.10", port=22
)


def _public_key(seed: int = 1) -> str:
    return base64.b64encode(bytes([seed]) * 32).decode("ascii")


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture()
def gateway(monkeypatch) -> SimpleNamespace:
    """Gateway 那一層的替身：記下同步與撤銷的呼叫。"""
    calls = SimpleNamespace(
        sync=[],
        remove=[],
        fail_sync=False,
        fail_remove=False,
        targets=[TARGET],
        gateway_key=GATEWAY_KEY,
    )
    monkeypatch.setattr(
        wireguard_service.ip_management_service,
        "get_subnet_config",
        lambda _session: None,
    )
    monkeypatch.setattr(
        wireguard_service.gateway_config_repo,
        "get_gateway_config",
        lambda _session: SimpleNamespace(host="vpn.example.edu"),
    )
    monkeypatch.setattr(wireguard_service.settings, "WIREGUARD_ENDPOINT_HOST", "")
    monkeypatch.setattr(
        wireguard_service, "_resource_targets", lambda **_: list(calls.targets)
    )

    def sync(**kwargs) -> str:
        calls.sync.append(kwargs)
        if calls.fail_sync:
            raise RuntimeError("gateway sync failed")
        return calls.gateway_key

    def remove(**kwargs) -> None:
        if calls.fail_remove:
            raise RuntimeError("gateway down")
        calls.remove.append(kwargs)

    monkeypatch.setattr(wireguard_service, "_sync_gateway_peer", sync)
    monkeypatch.setattr(wireguard_service, "_remove_gateway_access", remove)
    return calls


def _stored_peer(session: Session, user_id: uuid.UUID) -> WireGuardPeer | None:
    return peer_repo.get_by_user_device(
        session=session, user_id=user_id, device_id=MANUAL_CONFIG_DEVICE_ID
    )


def test_status_is_unconfigured_until_a_key_is_registered(session, gateway) -> None:
    status = manual.get_status(session=session, user_id=uuid.uuid4())

    assert status.configured is False
    assert status.active is False
    assert status.interface_address is None
    assert status.connections == []
    assert status.session_ttl_seconds == wireguard_service._session_ttl()


def test_register_activates_and_returns_what_the_conf_file_needs(
    session, gateway
) -> None:
    user_id = uuid.uuid4()

    response = manual.register(
        session=session, user_id=user_id, public_key=_public_key(1)
    )

    assert response.interface_address == "10.250.0.2/32"
    assert response.gateway_public_key == GATEWAY_KEY
    assert response.endpoint == "vpn.example.edu:51821"
    assert response.allowed_ips == ["10.10.0.0/16"]
    assert response.connections == [TARGET]
    assert response.expires_at > datetime.now(UTC)
    assert gateway.sync[0]["public_key"] == _public_key(1)
    assert gateway.sync[0]["tunnel_ip"] == "10.250.0.2"


def test_status_after_registering_shows_the_lease_and_reachable_machines(
    session, gateway
) -> None:
    user_id = uuid.uuid4()
    registered = manual.register(
        session=session, user_id=user_id, public_key=_public_key(1)
    )

    status = manual.get_status(session=session, user_id=user_id)

    assert status.configured is True
    assert status.active is True
    assert status.interface_address == "10.250.0.2/32"
    assert status.expires_at == registered.expires_at
    assert status.connections == [TARGET]


def test_registering_again_replaces_the_key_and_keeps_the_address(
    session, gateway
) -> None:
    user_id = uuid.uuid4()
    first = manual.register(session=session, user_id=user_id, public_key=_public_key(1))

    second = manual.register(
        session=session, user_id=user_id, public_key=_public_key(2)
    )

    assert second.interface_address == first.interface_address
    # 舊金鑰要從 Gateway 拿掉，否則舊設定檔還連得上
    assert gateway.sync[1]["old_public_key"] == _public_key(1)
    assert gateway.sync[1]["public_key"] == _public_key(2)
    assert peer_repo.list_tunnel_ips(session=session) == {"10.250.0.2"}


def test_each_user_gets_their_own_config(session, gateway) -> None:
    first = manual.register(
        session=session, user_id=uuid.uuid4(), public_key=_public_key(1)
    )
    second = manual.register(
        session=session, user_id=uuid.uuid4(), public_key=_public_key(2)
    )

    assert first.interface_address == "10.250.0.2/32"
    assert second.interface_address == "10.250.0.3/32"


def test_register_rejects_a_key_that_belongs_to_another_device(
    session, gateway
) -> None:
    peer_repo.save(
        session=session,
        peer=WireGuardPeer(
            user_id=uuid.uuid4(),
            device_id="desktop-app-1",
            public_key=_public_key(3),
            tunnel_ip="10.250.0.9",
        ),
    )

    with pytest.raises(ConflictError):
        manual.register(
            session=session, user_id=uuid.uuid4(), public_key=_public_key(3)
        )
    assert gateway.sync == []


def test_activate_reopens_a_lapsed_lease_with_the_stored_key(session, gateway) -> None:
    user_id = uuid.uuid4()
    first = manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    # 排程每分鐘做的事：過了時間就標成停用
    peer = _stored_peer(session, user_id)
    wireguard_service._mark_peer_inactive(session, peer, datetime.now(UTC))
    assert manual.get_status(session=session, user_id=user_id).active is False

    response = manual.activate(session=session, user_id=user_id)

    assert gateway.sync[-1]["public_key"] == _public_key(1)
    assert response.interface_address == first.interface_address
    assert response.expires_at > datetime.now(UTC)
    assert manual.get_status(session=session, user_id=user_id).active is True


def test_activate_without_a_registered_key_is_not_found(session, gateway) -> None:
    with pytest.raises(
        NotFoundError, match=re.escape(t("wireguard.manualConfigNotFound"))
    ):
        manual.activate(session=session, user_id=uuid.uuid4())
    assert gateway.sync == []


@pytest.mark.parametrize("lang", ["zh-TW", "en", "ja"])
def test_not_found_message_is_translated(lang: str) -> None:
    key = "wireguard.manualConfigNotFound"

    assert translate(key, lang) != key


def test_status_stops_reporting_a_lease_whose_time_has_passed(session, gateway) -> None:
    """排程一分鐘才收一次；中間這段資料庫還寫著啟用中，但 Gateway 的 ACL 已經逾時。"""
    user_id = uuid.uuid4()
    manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    peer = _stored_peer(session, user_id)
    peer.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    peer_repo.save(session=session, peer=peer)

    status = manual.get_status(session=session, user_id=user_id)

    assert status.configured is True
    assert status.active is False
    assert status.connections == []


def test_deactivate_revokes_gateway_access_but_keeps_the_config(
    session, gateway
) -> None:
    user_id = uuid.uuid4()
    manual.register(session=session, user_id=user_id, public_key=_public_key(1))

    status = manual.deactivate(session=session, user_id=user_id)

    assert gateway.remove[0]["public_key"] == _public_key(1)
    assert status.configured is True
    assert status.active is False
    assert status.interface_address == "10.250.0.2/32"


def test_activate_works_again_after_the_user_disconnected(session, gateway) -> None:
    """按了「中斷連線」不是把設定檔作廢：同一份檔案之後還能再啟用。"""
    user_id = uuid.uuid4()
    first = manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    manual.deactivate(session=session, user_id=user_id)

    response = manual.activate(session=session, user_id=user_id)

    assert gateway.sync[-1]["public_key"] == _public_key(1)
    assert response.interface_address == first.interface_address
    assert manual.get_status(session=session, user_id=user_id).active is True


def test_remove_deletes_the_config_after_gateway_cleanup(session, gateway) -> None:
    user_id = uuid.uuid4()
    manual.register(session=session, user_id=user_id, public_key=_public_key(1))

    status = manual.remove(session=session, user_id=user_id)

    assert gateway.remove[0]["public_key"] == _public_key(1)
    assert status.configured is False
    assert _stored_peer(session, user_id) is None


def test_remove_keeps_the_config_when_gateway_cleanup_fails(session, gateway) -> None:
    """Gateway 上的 peer 拿不掉就不能刪紀錄，否則那個 peer 再也沒有人會去收。"""
    user_id = uuid.uuid4()
    manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    gateway.fail_remove = True

    with pytest.raises(RuntimeError, match="gateway down"):
        manual.remove(session=session, user_id=user_id)

    assert _stored_peer(session, user_id) is not None


def test_remove_without_a_config_does_nothing(session, gateway) -> None:
    status = manual.remove(session=session, user_id=uuid.uuid4())

    assert status.configured is False
    assert gateway.remove == []


def test_desktop_app_cannot_claim_the_manual_config_slot() -> None:
    """桌面端送來的 device_id 不能剛好是手動設定檔那一筆，否則會互相蓋掉金鑰。"""
    with pytest.raises(ValidationError):
        WireGuardConnectRequest(
            device_id=MANUAL_CONFIG_DEVICE_ID, public_key=_public_key(1)
        )


# ── 移除後的通道位址：比照桌面端，保留期滿、再清一次 Gateway 才放出來 ──────────


def _removed_peer(session: Session, public_key: str) -> WireGuardPeer | None:
    return peer_repo.get_by_public_key(session=session, public_key=public_key)


def test_removed_config_keeps_its_tunnel_address_away_from_the_next_user(
    session, gateway
) -> None:
    """Gateway 上的放行規則以通道位址為鍵；沒清乾淨的規則不能被下一個拿到位址的人繼承。"""
    owner = uuid.uuid4()
    manual.register(session=session, user_id=owner, public_key=_public_key(1))
    manual.remove(session=session, user_id=owner)

    other = manual.register(
        session=session, user_id=uuid.uuid4(), public_key=_public_key(2)
    )

    assert other.interface_address == "10.250.0.3/32"


def test_removed_config_is_kept_as_a_revoked_record(session, gateway) -> None:
    owner = uuid.uuid4()
    manual.register(session=session, user_id=owner, public_key=_public_key(1))

    manual.remove(session=session, user_id=owner)

    removed = _removed_peer(session, _public_key(1))
    assert removed is not None
    assert removed.user_id == owner
    assert removed.active is False
    assert removed.revoked_at is not None
    assert removed.allowed_endpoints == []
    assert removed.tunnel_ip == "10.250.0.2"
    # 不再佔用「每人一份」那一格，也不會被當成桌面端的裝置
    assert removed.device_id != MANUAL_CONFIG_DEVICE_ID
    assert len(removed.device_id) <= 128
    with pytest.raises(ValidationError):
        WireGuardConnectRequest(device_id=removed.device_id, public_key=_public_key(1))


def test_user_can_generate_a_new_config_right_after_removing_one(
    session, gateway
) -> None:
    owner = uuid.uuid4()
    manual.register(session=session, user_id=owner, public_key=_public_key(1))
    assert manual.remove(session=session, user_id=owner).configured is False

    response = manual.register(
        session=session, user_id=owner, public_key=_public_key(2)
    )

    # 新的一份、新的位址；舊位址還在保留期
    assert response.interface_address == "10.250.0.3/32"
    status = manual.get_status(session=session, user_id=owner)
    assert status.configured is True
    assert status.interface_address == "10.250.0.3/32"


def test_removed_config_address_is_released_after_retention_and_gateway_cleanup(
    session, gateway, monkeypatch
) -> None:
    owner = uuid.uuid4()
    manual.register(session=session, user_id=owner, public_key=_public_key(1))
    manual.remove(session=session, user_id=owner)
    monkeypatch.setattr(wireguard_service, "engine", session.get_bind())
    removals = len(gateway.remove)

    wireguard_service.reconcile_once()

    session.expire_all()
    assert peer_repo.list_tunnel_ips(session=session) == {"10.250.0.2"}
    assert len(gateway.remove) == removals

    removed = _removed_peer(session, _public_key(1))
    retention = wireguard_service.settings.WIREGUARD_REVOKED_RETENTION_DAYS
    removed.revoked_at = datetime.now(UTC) - timedelta(days=retention + 1)
    peer_repo.save(session=session, peer=removed)

    wireguard_service.reconcile_once()

    session.expire_all()
    # 放出位址前再清一次 Gateway，跟桌面端撤銷的裝置走同一條路
    assert gateway.remove[-1]["public_key"] == _public_key(1)
    assert gateway.remove[-1]["tunnel_ip"] == "10.250.0.2"
    assert peer_repo.list_tunnel_ips(session=session) == set()


@pytest.mark.parametrize("allow_transfer", [False, True])
def test_a_removed_key_cannot_be_registered_again(
    session, gateway, monkeypatch, allow_transfer
) -> None:
    """移除常是因為私鑰外洩；同一把公鑰再送來要明確拒絕，不能拿回或轉走那筆紀錄。"""
    monkeypatch.setattr(
        wireguard_service.settings,
        "WIREGUARD_ALLOW_INACTIVE_PEER_TRANSFER",
        allow_transfer,
    )
    owner = uuid.uuid4()
    manual.register(session=session, user_id=owner, public_key=_public_key(1))
    manual.remove(session=session, user_id=owner)
    syncs = len(gateway.sync)

    for user_id in (owner, uuid.uuid4()):
        with pytest.raises(
            ConflictError, match=re.escape(t("wireguard.publicKeyRetired"))
        ):
            manual.register(session=session, user_id=user_id, public_key=_public_key(1))
        assert manual.get_status(session=session, user_id=user_id).configured is False

    assert len(gateway.sync) == syncs
    assert _removed_peer(session, _public_key(1)).user_id == owner


def test_desktop_app_cannot_reuse_the_key_of_a_removed_config(session, gateway) -> None:
    owner = uuid.uuid4()
    manual.register(session=session, user_id=owner, public_key=_public_key(1))
    manual.remove(session=session, user_id=owner)

    with pytest.raises(ConflictError, match=re.escape(t("wireguard.publicKeyRetired"))):
        wireguard_service.connect(
            session=session,
            user_id=owner,
            device_id="desktop-app-1",
            public_key=_public_key(1),
        )


@pytest.mark.parametrize("lang", ["zh-TW", "en", "ja"])
def test_retired_key_message_is_translated(lang: str) -> None:
    key = "wireguard.publicKeyRetired"

    assert translate(key, lang) != key


# ── 第一次產生就同步失敗：用這把公鑰成功開過租約，才算有設定檔 ──────────────


def test_a_first_registration_that_fails_on_the_gateway_is_not_a_config(
    session, gateway
) -> None:
    """前端在失敗時丟掉了私鑰；這時候顯示「已設定」，使用者會去啟用一份手上沒有的檔案。"""
    user_id = uuid.uuid4()
    gateway.fail_sync = True

    with pytest.raises(RuntimeError, match="gateway sync failed"):
        manual.register(session=session, user_id=user_id, public_key=_public_key(1))

    status = manual.get_status(session=session, user_id=user_id)
    assert status.configured is False
    assert status.interface_address is None
    with pytest.raises(
        NotFoundError, match=re.escape(t("wireguard.manualConfigNotFound"))
    ):
        manual.activate(session=session, user_id=user_id)


def test_generating_again_after_a_failed_first_registration_works(
    session, gateway
) -> None:
    user_id = uuid.uuid4()
    gateway.fail_sync = True
    with pytest.raises(RuntimeError):
        manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    gateway.fail_sync = False

    response = manual.register(
        session=session, user_id=user_id, public_key=_public_key(2)
    )

    assert response.interface_address == "10.250.0.2/32"
    # 失敗那把金鑰若已經上了 Gateway，換新的時候一併拿掉
    assert gateway.sync[-1]["old_public_key"] == _public_key(1)
    assert gateway.sync[-1]["public_key"] == _public_key(2)
    status = manual.get_status(session=session, user_id=user_id)
    assert status.configured is True
    assert status.active is True


def test_a_failed_regeneration_keeps_the_previous_config_usable(
    session, gateway
) -> None:
    """換新金鑰失敗時資料庫還是舊公鑰：舊檔案仍是那一份，再按啟用就能用。"""
    user_id = uuid.uuid4()
    manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    gateway.fail_sync = True

    with pytest.raises(RuntimeError):
        manual.register(session=session, user_id=user_id, public_key=_public_key(2))

    assert manual.get_status(session=session, user_id=user_id).configured is True
    gateway.fail_sync = False
    manual.activate(session=session, user_id=user_id)
    assert gateway.sync[-1]["public_key"] == _public_key(1)


# ── 設定檔內容的指紋：管理員改了連線設定，舊檔案就要重新下載 ────────────────


def test_register_records_the_fingerprint_of_the_config_file(session, gateway) -> None:
    user_id = uuid.uuid4()

    response = manual.register(
        session=session, user_id=user_id, public_key=_public_key(1)
    )

    assert response.config_outdated is False
    fingerprint = _stored_peer(session, user_id).config_fingerprint
    assert fingerprint is not None
    assert re.fullmatch(r"[0-9a-f]{64}", fingerprint)


def test_activate_keeps_a_file_current_when_only_the_lease_and_machines_change(
    session, gateway, monkeypatch
) -> None:
    """租約長度與能連的機器每次都會變，但不在檔案裡。"""
    user_id = uuid.uuid4()
    manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    fingerprint = _stored_peer(session, user_id).config_fingerprint
    gateway.targets = []
    monkeypatch.setattr(
        wireguard_service.settings, "WIREGUARD_SESSION_TTL_SECONDS", 3600
    )

    response = manual.activate(session=session, user_id=user_id)

    assert response.config_outdated is False
    assert _stored_peer(session, user_id).config_fingerprint == fingerprint


@pytest.mark.parametrize(
    "change",
    ["endpoint_host", "endpoint_port", "gateway_key", "vm_subnet", "keepalive"],
)
def test_activate_flags_a_file_written_with_older_connection_settings(
    session, gateway, monkeypatch, change
) -> None:
    user_id = uuid.uuid4()
    manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    fingerprint = _stored_peer(session, user_id).config_fingerprint
    settings = wireguard_service.settings
    if change == "endpoint_host":
        monkeypatch.setattr(settings, "WIREGUARD_ENDPOINT_HOST", "vpn2.example.edu")
    elif change == "endpoint_port":
        monkeypatch.setattr(settings, "WIREGUARD_ENDPOINT_PORT", 51900)
    elif change == "gateway_key":
        gateway.gateway_key = _public_key(10)
    elif change == "vm_subnet":
        monkeypatch.setattr(
            wireguard_service.ip_management_service,
            "get_subnet_config",
            lambda _session: SimpleNamespace(cidr="10.20.0.0/16"),
        )
    else:
        monkeypatch.setattr(settings, "WIREGUARD_KEEPALIVE_SECONDS", 15)

    response = manual.activate(session=session, user_id=user_id)

    assert response.config_outdated is True
    # 提示而已，照樣啟用；記下的仍是使用者手上那份檔案的指紋
    assert manual.get_status(session=session, user_id=user_id).active is True
    assert _stored_peer(session, user_id).config_fingerprint == fingerprint


def test_regenerating_clears_the_outdated_flag(session, gateway, monkeypatch) -> None:
    user_id = uuid.uuid4()
    manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    monkeypatch.setattr(
        wireguard_service.settings, "WIREGUARD_ENDPOINT_HOST", "vpn2.example.edu"
    )
    assert manual.activate(session=session, user_id=user_id).config_outdated is True

    manual.register(session=session, user_id=user_id, public_key=_public_key(2))

    assert manual.activate(session=session, user_id=user_id).config_outdated is False


def test_activate_does_not_flag_a_config_issued_before_fingerprints_were_kept(
    session, gateway, monkeypatch
) -> None:
    """升版前發的設定檔沒有指紋，不知道當時寫了什麼，就不提示。"""
    user_id = uuid.uuid4()
    manual.register(session=session, user_id=user_id, public_key=_public_key(1))
    peer = _stored_peer(session, user_id)
    peer.config_fingerprint = None
    peer_repo.save(session=session, peer=peer)
    monkeypatch.setattr(
        wireguard_service.settings, "WIREGUARD_ENDPOINT_HOST", "vpn2.example.edu"
    )

    assert manual.activate(session=session, user_id=user_id).config_outdated is False


# ── 別人送上同一把公鑰：手動設定檔不適用「同一台電腦換帳號」的轉移 ──────────


def test_another_user_cannot_take_over_an_inactive_manual_config_by_its_key(
    session, gateway, monkeypatch
) -> None:
    """轉移是給桌面端同一台電腦換帳號用的；手動設定檔大家共用 device_id，相同不代表同一台。"""
    monkeypatch.setattr(
        wireguard_service.settings, "WIREGUARD_ALLOW_INACTIVE_PEER_TRANSFER", True
    )
    owner = uuid.uuid4()
    manual.register(session=session, user_id=owner, public_key=_public_key(1))
    manual.deactivate(session=session, user_id=owner)
    syncs = len(gateway.sync)
    intruder = uuid.uuid4()

    with pytest.raises(
        ConflictError, match=re.escape(t("wireguard.publicKeyBelongsToAnotherDevice"))
    ):
        manual.register(session=session, user_id=intruder, public_key=_public_key(1))

    session.expire_all()
    peer = _stored_peer(session, owner)
    assert peer is not None
    assert peer.user_id == owner
    assert manual.get_status(session=session, user_id=intruder).configured is False
    assert len(gateway.sync) == syncs
