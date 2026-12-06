"""/wireguard/manual-config 路由：只負責把登入的使用者交給 service。"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_current_user, get_db
from app.api.routes import wireguard
from app.schemas.wireguard import (
    WireGuardManualConfigResponse,
    WireGuardManualConfigStatus,
)

USER = SimpleNamespace(id=uuid.uuid4())
PUBLIC_KEY = base64.b64encode(bytes([1]) * 32).decode("ascii")
EXPIRES_AT = datetime.now(UTC) + timedelta(hours=8)


def _status(**overrides) -> WireGuardManualConfigStatus:
    values = {"configured": True, "active": False, "session_ttl_seconds": 28800}
    values.update(overrides)
    return WireGuardManualConfigStatus(**values)


def _config() -> WireGuardManualConfigResponse:
    return WireGuardManualConfigResponse(
        interface_name="SkyLab",
        interface_address="10.250.0.2/32",
        gateway_public_key=PUBLIC_KEY,
        endpoint="vpn.example.edu:51821",
        allowed_ips=["10.10.0.0/16"],
        persistent_keepalive=25,
        expires_in=28800,
        connections=[],
        expires_at=EXPIRES_AT,
    )


@pytest.fixture()
def calls(monkeypatch) -> list[tuple[str, dict]]:
    recorded: list[tuple[str, dict]] = []

    def record(name, result):
        def call(**kwargs):
            kwargs.pop("session")
            recorded.append((name, kwargs))
            return result

        return call

    service = wireguard.wireguard_manual_config_service
    monkeypatch.setattr(service, "get_status", record("get_status", _status()))
    monkeypatch.setattr(service, "register", record("register", _config()))
    monkeypatch.setattr(service, "activate", record("activate", _config()))
    monkeypatch.setattr(service, "deactivate", record("deactivate", _status()))
    monkeypatch.setattr(service, "remove", record("remove", _status(configured=False)))
    return recorded


@pytest.fixture()
def client() -> TestClient:
    app = FastAPI()
    app.include_router(wireguard.router)
    app.dependency_overrides[get_current_user] = lambda: USER
    app.dependency_overrides[get_db] = lambda: object()
    return TestClient(app)


def test_status_is_read_for_the_signed_in_user(client, calls) -> None:
    response = client.get("/wireguard/manual-config")

    assert response.status_code == 200
    assert response.json()["configured"] is True
    assert calls == [("get_status", {"user_id": USER.id})]


def test_register_passes_only_the_public_key(client, calls) -> None:
    response = client.put("/wireguard/manual-config", json={"public_key": PUBLIC_KEY})

    assert response.status_code == 200
    assert response.json()["interface_address"] == "10.250.0.2/32"
    assert calls == [("register", {"user_id": USER.id, "public_key": PUBLIC_KEY})]


def test_register_rejects_a_key_of_the_wrong_length(client, calls) -> None:
    response = client.put("/wireguard/manual-config", json={"public_key": "short"})

    assert response.status_code == 422
    assert calls == []


def test_activate_and_deactivate_act_on_the_signed_in_user(client, calls) -> None:
    assert client.post("/wireguard/manual-config/activate").status_code == 200
    assert client.post("/wireguard/manual-config/deactivate").status_code == 200

    assert calls == [
        ("activate", {"user_id": USER.id}),
        ("deactivate", {"user_id": USER.id}),
    ]


def test_remove_reports_the_config_as_gone(client, calls) -> None:
    response = client.delete("/wireguard/manual-config")

    assert response.status_code == 200
    assert response.json()["configured"] is False
    assert calls == [("remove", {"user_id": USER.id})]


def test_manual_config_is_on_the_api_and_requires_sign_in() -> None:
    """掛在整個 API 上（沒掛會是 404），而且沒登入進不來。"""
    from app.api.main import api_router

    app = FastAPI()
    app.include_router(api_router, prefix="/api/v1")
    with TestClient(app) as anonymous:
        status = anonymous.get("/api/v1/wireguard/manual-config")
        activate = anonymous.post("/api/v1/wireguard/manual-config/activate")

    assert status.status_code == 401
    assert activate.status_code == 401
