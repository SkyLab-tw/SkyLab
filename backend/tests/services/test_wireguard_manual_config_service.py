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
    calls = SimpleNamespace(sync=[], remove=[], fail_remove=False, targets=[TARGET])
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
        return GATEWAY_KEY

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
