import time
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.routes import desktop_client
from app.core.config import settings
from app.schemas.desktop_client import DeviceApproveRequest


@pytest.fixture
def device_codes(monkeypatch):
    class Codes(dict):
        def set(self, code, value, ttl_seconds=None):
            self[code] = value
            self.last_ttl = ttl_seconds

        def get(self, code):
            # 讀取回傳副本：核准／拒絕用讀到的那份去比對，存起來的紀錄
            # 不可被呼叫端順手改掉，否則比對永遠通過
            value = super().get(code)
            return dict(value) if value is not None else None

        def delete(self, code):
            self.pop(code, None)

        def compare_and_set(self, code, expected, value, ttl_seconds=None):
            # 只在目前值等於讀到的那份時才寫入；已被別人改掉或已消失就
            # 回 False 讓呼叫端重新讀取，不可永遠成功
            current = super().get(code)
            if current is None or current != expected:
                return False
            self[code] = dict(value)
            self.last_ttl = ttl_seconds
            return True

        def pop_approved(self, code):
            # 只取走已核准（token 不是 None）的紀錄；待核准與已拒絕的
            # 要保留，讓桌面端能繼續輪詢
            entry = super().get(code)
            if entry is None or entry.get("token") is None:
                return None
            self.pop(code, None)
            return dict(entry)

    codes = Codes()
    codes["pending"] = {"token": None, "created_at": time.time() - 30}
    monkeypatch.setattr(desktop_client, "_device_codes", codes)
    return codes


def test_denied_device_is_reported_without_tokens_and_cannot_be_approved(device_codes):
    body = DeviceApproveRequest(device_code="pending")
    assert desktop_client.deny_device_code(body, None) == {"status": "denied"}
    assert 0 < device_codes.last_ttl <= desktop_client._DEVICE_CODE_TTL - 30
    for _ in range(2):
        result = desktop_client.poll_device_code("pending")
        assert result.status == "denied"
        assert result.access_token is None
        assert result.refresh_token is None
    with pytest.raises(HTTPException) as error:
        desktop_client.approve_device_code(body, None)
    assert error.value.status_code == 410


def test_denial_is_idempotent_and_does_not_extend_expiry(device_codes):
    body = DeviceApproveRequest(device_code="pending")
    desktop_client.deny_device_code(body, None)
    first_ttl = device_codes.last_ttl
    desktop_client.deny_device_code(body, None)
    assert device_codes.last_ttl <= first_ttl


def test_denial_cannot_overwrite_an_approved_device(device_codes):
    device_codes["pending"]["token"] = "approved-token"
    with pytest.raises(HTTPException) as error:
        desktop_client.deny_device_code(
            DeviceApproveRequest(device_code="pending"), None
        )
    assert error.value.status_code == 409
    assert desktop_client.poll_device_code("pending").access_token == "approved-token"


def test_deny_unknown_or_expired_device(device_codes):
    with pytest.raises(HTTPException) as error:
        desktop_client.deny_device_code(
            DeviceApproveRequest(device_code="unknown"), None
        )
    assert error.value.status_code == 404
    device_codes["pending"]["created_at"] = time.time() - 301
    with pytest.raises(HTTPException) as error:
        desktop_client.deny_device_code(
            DeviceApproveRequest(device_code="pending"), None
        )
    assert error.value.status_code == 410
    assert "pending" not in device_codes


def test_deny_loses_the_race_when_another_request_approves_first(device_codes, monkeypatch):
    """核准與拒絕共用同一組 code 時，拒絕用讀到的那份做條件更新；
    中間被別人核准，條件更新比對失敗、拒絕不能寫入，重新讀取後回 409。"""
    real_compare_and_set = device_codes.compare_and_set
    races = []

    def approve_first(code, expected, value, ttl_seconds=None):
        if not races:
            races.append(code)
            # 另一個請求先核准：存起來的紀錄已不是拒絕讀到的那份
            device_codes[code]["token"] = "approved-token"
        return real_compare_and_set(code, expected, value, ttl_seconds=ttl_seconds)

    monkeypatch.setattr(device_codes, "compare_and_set", approve_first)
    with pytest.raises(HTTPException) as error:
        desktop_client.deny_device_code(
            DeviceApproveRequest(device_code="pending"), None
        )
    assert error.value.status_code == 409
    assert device_codes["pending"]["token"] == "approved-token"
    assert "denied" not in device_codes["pending"]


def test_pop_approved_only_takes_approved_entries(device_codes):
    """只取走已核准的紀錄；待核准與已拒絕的要保留，讓桌面端能繼續輪詢。"""
    assert device_codes.pop_approved("pending") is None
    assert "pending" in device_codes

    device_codes["pending"]["denied"] = True
    assert device_codes.pop_approved("pending") is None
    assert "pending" in device_codes

    device_codes["pending"].pop("denied")
    device_codes["pending"]["token"] = "approved-token"
    taken = device_codes.pop_approved("pending")
    assert taken["token"] == "approved-token"
    assert "pending" not in device_codes
    assert device_codes.pop_approved("pending") is None


def _write(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"test")
    return path


def test_find_local_download_asset_prefers_official_setup(
    tmp_path, monkeypatch
) -> None:
    static_dir = tmp_path / "static" / "downloads"
    installer = _write(static_dir / "SkyLab-Connect-Setup.exe")
    _write(static_dir / "SkyLab-Connect-Portable.exe")
    _write(static_dir / "campus-cloud-connect.zip")
    monkeypatch.setattr(desktop_client, "_STATIC_DIR", static_dir)

    assert desktop_client._find_local_download_asset() == installer


@pytest.mark.parametrize(
    "name",
    [
        "SkyLab-Connect-Portable.exe",
        "Campus Cloud Connect Setup 0.1.0.exe",
        "campus-cloud-connect.zip",
    ],
)
def test_find_local_download_asset_supports_standalone_and_legacy_assets(
    tmp_path, monkeypatch, name
) -> None:
    static_dir = tmp_path / "static" / "downloads"
    asset = _write(static_dir / name)
    monkeypatch.setattr(desktop_client, "_STATIC_DIR", static_dir)

    assert desktop_client._find_local_download_asset() == asset


def test_find_local_download_asset_ignores_blockmap_files(
    tmp_path, monkeypatch
) -> None:
    static_dir = tmp_path / "static" / "downloads"
    _write(static_dir / "SkyLab-Connect-Setup.exe.blockmap")
    monkeypatch.setattr(desktop_client, "_STATIC_DIR", static_dir)

    assert desktop_client._find_local_download_asset() is None


def test_download_redirects_to_configured_public_release(monkeypatch) -> None:
    release_url = "https://github.com/SkyLab-tw/SkyLab-Connect/releases/latest/download/SkyLab-Connect-Setup.exe"
    monkeypatch.setattr(settings, "DESKTOP_CLIENT_DOWNLOAD_URL", release_url)

    def unexpected_lookup():
        raise AssertionError("A configured URL must not depend on local client sources")

    monkeypatch.setattr(desktop_client, "_find_local_download_asset", unexpected_lookup)
    response = desktop_client.download_desktop_client()
    assert response.status_code == 302
    assert response.headers["location"] == release_url


def test_download_serves_static_installer_without_client_checkout(
    tmp_path, monkeypatch
) -> None:
    static_dir = tmp_path / "static" / "downloads"
    installer = _write(static_dir / "SkyLab-Connect-Setup.exe")
    monkeypatch.setattr(settings, "DESKTOP_CLIENT_DOWNLOAD_URL", "")
    monkeypatch.setattr(desktop_client, "_STATIC_DIR", static_dir)

    response = desktop_client.download_desktop_client()
    assert response.path == installer
    assert response.filename == installer.name


def test_download_without_url_or_installer_returns_not_found(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(settings, "DESKTOP_CLIENT_DOWNLOAD_URL", "")
    monkeypatch.setattr(desktop_client, "_STATIC_DIR", tmp_path / "missing")
    with pytest.raises(HTTPException) as error:
        desktop_client.download_desktop_client()
    assert error.value.status_code == 404


@pytest.mark.parametrize(
    "platform,setting,url",
    [
        ("windows", "DESKTOP_CLIENT_DOWNLOAD_URL", "https://downloads.example.org/client.exe"),
        ("macos", "DESKTOP_CLIENT_MAC_DOWNLOAD_URL", "https://downloads.example.org/client.dmg"),
    ],
)
def test_platform_download_redirects_to_matching_installer(monkeypatch, platform, setting, url):
    monkeypatch.setattr(settings, setting, url)
    app = FastAPI()
    app.include_router(desktop_client.router)
    with TestClient(app) as client:
        response = client.get(
            "/desktop-client/download", params={"platform": platform}, follow_redirects=False
        )
    assert response.status_code == 302
    assert response.headers["location"] == url


@pytest.mark.parametrize(
    "platform,setting,filename",
    [
        ("windows", "DESKTOP_CLIENT_DOWNLOAD_URL", "SkyLab-Connect-Setup.exe"),
        ("macos", "DESKTOP_CLIENT_MAC_DOWNLOAD_URL", "SkyLab-Connect-mac-universal.dmg"),
    ],
)
def test_local_download_selects_matching_platform(tmp_path, monkeypatch, platform, setting, filename):
    _write(tmp_path / "SkyLab-Connect-Setup.exe")
    _write(tmp_path / "SkyLab-Connect-mac-universal.dmg")
    monkeypatch.setattr(desktop_client, "_STATIC_DIR", tmp_path)
    monkeypatch.setattr(settings, setting, "")
    response = desktop_client.download_desktop_client(platform)
    assert response.filename == filename


@pytest.mark.parametrize(
    "platform,setting,wrong_installer",
    [
        ("windows", "DESKTOP_CLIENT_DOWNLOAD_URL", "SkyLab-Connect-mac-universal.dmg"),
        ("macos", "DESKTOP_CLIENT_MAC_DOWNLOAD_URL", "SkyLab-Connect-Setup.exe"),
    ],
)
def test_platform_download_does_not_serve_other_platform(tmp_path, monkeypatch, platform, setting, wrong_installer):
    _write(tmp_path / wrong_installer)
    monkeypatch.setattr(desktop_client, "_STATIC_DIR", tmp_path)
    monkeypatch.setattr(settings, setting, "")
    with pytest.raises(HTTPException) as error:
        desktop_client.download_desktop_client(platform)
    assert error.value.status_code == 404
