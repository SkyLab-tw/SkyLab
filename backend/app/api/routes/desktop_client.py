"""Desktop client download & device auth endpoints.

The desktop client authenticates via a "device auth" flow:
1. Client calls POST /auth/device-code  -> gets a device_code
2. Client opens browser to {frontend}/login?device_code={code}
3. User logs in on the web and explicitly approves or denies the request
4. Client polls GET /auth/poll?code={code} -> gets an access/refresh token pair
"""

import logging
import mimetypes
import secrets
import time
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, RedirectResponse

from app.api.deps import CurrentUser, SessionDep
from app.api.deps.rate_limit import rate_limit_by_ip, rate_limit_by_user
from app.core.config import settings
from app.core.i18n import t
from app.infrastructure.redis.sync_kv import ExpiringKV, SyncKVUnavailableError
from app.schemas.desktop_client import (
    DeviceApproveRequest,
    DeviceCodeResponse,
    DevicePollResponse,
)
from app.schemas.wireguard import (
    WireGuardConnectRequest,
    WireGuardConnectResponse,
    WireGuardDisconnectRequest,
    WireGuardDisconnectResponse,
    WireGuardRefreshRequest,
)
from app.services.network import wireguard_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/desktop-client", tags=["desktop-client"])

_STATIC_DIR = Path(__file__).resolve().parent.parent.parent / "static" / "downloads"
_DOWNLOAD_PATTERNS = (
    "SkyLab-Connect-Setup.exe",
    "SkyLab-Connect-Portable.exe",
    "campus-cloud-connect.zip",
    "Campus Cloud Connect Setup *.exe",
    "Campus Cloud Connect *.exe",
    "*.msi",
    "*.dmg",
    "*.AppImage",
    "*.zip",
)

# ─── Device auth in-memory store ─────────────────────────────────────────────

_DEVICE_CODE_TTL = 300  # 5 minutes
# 未認證端點會往記憶體寫入；限制同時存在的待核准碼數量，避免被灌爆
_DEVICE_CODE_MAX_PENDING = 1000
# code -> {token, created_at}；放 Redis（多副本時發碼與核准可能落在不同行程），
# REDIS_ENABLED=false 或 Redis 暫時不可用時退回行程內記憶體。核准／拒絕的
# 檢查與寫入用 ExpiringKV 的原子條件更新、輪詢用原子取走已核准的紀錄，
# 兩個核准／拒絕不能都讀到未決定後互相覆寫，poll 刪掉之後較晚的核准
# 也不能把已用過的 code 寫回來
_device_codes = ExpiringKV("device_code", ttl_seconds=_DEVICE_CODE_TTL)
_DEVICE_CODE_RATE_LIMIT = Depends(
    rate_limit_by_ip(scope="device-code", limit=10, window_seconds=60)
)
# 連線與續租都由用戶端自填裝置識別：依使用者節流，避免用隨機裝置
# 反覆連線把共用的通道位址池與 reconciler 工作灌爆
_WIREGUARD_CONNECT_RATE_LIMIT = Depends(
    rate_limit_by_user(scope="wireguard-connect", limit=20, window_seconds=60)
)
_WIREGUARD_REFRESH_RATE_LIMIT = Depends(
    rate_limit_by_user(scope="wireguard-refresh", limit=20, window_seconds=60)
)


# ─── Device auth endpoints ───────────────────────────────────────────────────


def _device_code_unavailable() -> HTTPException:
    """Redis 暫時讀寫失敗時回可重試的 503，不可誤報為不存在或已核准。"""
    return HTTPException(
        status_code=503, detail=t("desktop.device_code_unavailable")
    )


@router.post("/auth/device-code", dependencies=[_DEVICE_CODE_RATE_LIMIT])
def create_device_code() -> DeviceCodeResponse:
    """Generate a new device code for desktop client login."""
    if _device_codes.count(limit=_DEVICE_CODE_MAX_PENDING) >= _DEVICE_CODE_MAX_PENDING:
        raise HTTPException(status_code=429, detail=t("desktop.device_code_too_many"))
    code = secrets.token_urlsafe(32)
    _device_codes.set(code, {"token": None, "created_at": time.time()})
    frontend_url = str(settings.FRONTEND_HOST).rstrip("/")
    login_url = f"{frontend_url}/login?device_code={code}"
    return DeviceCodeResponse(
        device_code=code, login_url=login_url, expires_in=_DEVICE_CODE_TTL
    )


@router.post("/auth/approve")
def approve_device_code(
    body: DeviceApproveRequest,
    current_user: CurrentUser,
) -> dict:
    """Approve a device code (called by the frontend after the user explicitly
    confirms the "authorize this device" prompt).

    A fresh rotating token pair is associated with the device code so the
    desktop session can renew without keeping a long-lived access token.
    """
    from app.services.user.tokens import create_token_pair

    # 檢查與寫入用原子條件更新：一組 code 只能被核准一次，兩個核准不能都
    # 讀到 token=None 後互相覆寫；條件更新失敗就重新讀取再判斷
    try:
        for _attempt in range(3):
            entry = _device_codes.get(body.device_code)
            if entry is None:
                raise HTTPException(
                    status_code=404, detail=t("desktop.device_code_not_found")
                )

            remaining = _DEVICE_CODE_TTL - int(time.time() - entry["created_at"])
            if remaining <= 0:
                _device_codes.delete(body.device_code)
                raise HTTPException(
                    status_code=410, detail=t("desktop.device_code_expired")
                )

            if entry.get("denied"):
                raise HTTPException(
                    status_code=410, detail=t("desktop.device_code_expired")
                )

            if entry["token"] is not None:
                # 一組 code 只能被核准一次，避免第二個人（或釣魚頁）覆寫成自己的身份
                raise HTTPException(
                    status_code=409, detail=t("desktop.device_code_already_approved")
                )

            # Use the normal rotating refresh-token flow. A desktop app can remain open
            # for days, so a standalone long-lived access token would leave it stuck
            # after expiry and broaden the impact of a stolen token.
            token = create_token_pair(current_user)
            # 保留原本的到期時間：核准不延長 code 的壽命
            if _device_codes.compare_and_set(
                body.device_code,
                entry,
                {
                    **entry,
                    "token": token.access_token,
                    "refresh_token": token.refresh_token,
                },
                ttl_seconds=remaining,
            ):
                return {"status": "approved"}
    except SyncKVUnavailableError:
        raise _device_code_unavailable() from None
    raise HTTPException(
        status_code=409, detail=t("desktop.device_code_already_approved")
    )


@router.post("/auth/deny")
def deny_device_code(body: DeviceApproveRequest, _current_user: CurrentUser) -> dict:
    """Keep a terminal result until the desktop client observes cancellation."""
    # 與核准共用同一套原子條件更新：拒絕不能蓋掉已經核准成功的結果
    try:
        for _attempt in range(3):
            entry = _device_codes.get(body.device_code)
            if entry is None:
                raise HTTPException(
                    status_code=404, detail=t("desktop.device_code_not_found")
                )
            remaining = _DEVICE_CODE_TTL - int(time.time() - entry["created_at"])
            if remaining <= 0:
                _device_codes.delete(body.device_code)
                raise HTTPException(
                    status_code=410, detail=t("desktop.device_code_expired")
                )
            if entry["token"] is not None:
                raise HTTPException(
                    status_code=409, detail=t("desktop.device_code_already_approved")
                )
            if _device_codes.compare_and_set(
                body.device_code,
                entry,
                {**entry, "denied": True},
                ttl_seconds=remaining,
            ):
                return {"status": "denied"}
    except SyncKVUnavailableError:
        raise _device_code_unavailable() from None
    raise HTTPException(
        status_code=409, detail=t("desktop.device_code_already_approved")
    )


@router.get("/auth/poll")
def poll_device_code(code: str) -> DevicePollResponse:
    """Poll for device code approval (called by the desktop client)."""
    # 取 token 與刪除要原子：只取走已核准的紀錄（pop_approved），待核准與
    # 已拒絕的紀錄保留；poll 刪掉之後，較晚的核准不能再把已用過的 code
    # 寫回來
    try:
        for _attempt in range(2):
            entry = _device_codes.get(code)
            if entry is None:
                raise HTTPException(
                    status_code=404, detail=t("desktop.device_code_not_found")
                )

            if entry.get("denied"):
                return DevicePollResponse(status="denied")

            if entry["token"] is None:
                return DevicePollResponse(status="pending")

            taken = _device_codes.pop_approved(code)
            if taken is not None:
                return DevicePollResponse(
                    status="approved",
                    access_token=taken["token"],
                    refresh_token=taken.get("refresh_token"),
                )
            # 另一支 poll 已取走；重新讀取確認是否已不存在
    except SyncKVUnavailableError:
        raise _device_code_unavailable() from None
    raise HTTPException(
        status_code=404, detail=t("desktop.device_code_not_found")
    )


# ─── WireGuard tunnel lifecycle ─────────────────────────────────────────────


@router.post(
    "/wireguard/connect",
    response_model=WireGuardConnectResponse,
    dependencies=[_WIREGUARD_CONNECT_RATE_LIMIT],
)
def connect_wireguard(
    body: WireGuardConnectRequest,
    session: SessionDep,
    current_user: CurrentUser,
) -> WireGuardConnectResponse:
    """Authorize this desktop device and return its split-tunnel config.

    The client generates and retains the private key. Only the public key is
    sent to the control plane.
    """
    return wireguard_service.connect(
        session=session,
        user_id=current_user.id,
        device_id=body.device_id,
        public_key=body.public_key,
    )


@router.post(
    "/wireguard/refresh",
    response_model=WireGuardConnectResponse,
    dependencies=[_WIREGUARD_REFRESH_RATE_LIMIT],
)
def refresh_wireguard(
    body: WireGuardRefreshRequest,
    session: SessionDep,
    current_user: CurrentUser,
) -> WireGuardConnectResponse:
    """Renew this device lease and rebuild its current resource ACLs."""
    return wireguard_service.refresh(
        session=session,
        user_id=current_user.id,
        device_id=body.device_id,
    )


@router.post(
    "/wireguard/disconnect",
    response_model=WireGuardDisconnectResponse,
)
def disconnect_wireguard(
    body: WireGuardDisconnectRequest,
    session: SessionDep,
    current_user: CurrentUser,
) -> WireGuardDisconnectResponse:
    """Revoke this device's Gateway peer and all associated VM ACLs."""
    disconnected = wireguard_service.disconnect(
        session=session,
        user_id=current_user.id,
        device_id=body.device_id,
    )
    return WireGuardDisconnectResponse(disconnected=disconnected)


# ─── Download endpoint ───────────────────────────────────────────────────────


def _newest_matching_file(directory: Path, pattern: str) -> Path | None:
    if not directory.exists():
        return None

    matches = [
        path
        for path in directory.glob(pattern)
        if path.is_file() and not path.name.endswith(".blockmap")
    ]
    if not matches:
        return None
    return max(matches, key=lambda path: path.stat().st_mtime)


def _find_local_download_asset(platform: str | None = None) -> Path | None:
    patterns = _DOWNLOAD_PATTERNS
    if platform == "macos":
        patterns = ("SkyLab-Connect-mac-universal.dmg", "*.dmg")
    elif platform == "windows":
        patterns = tuple(p for p in patterns if p not in ("*.dmg", "*.AppImage"))
    for pattern in patterns:
        asset = _newest_matching_file(_STATIC_DIR, pattern)
        if asset:
            return asset

    return None


@router.get("/download")
def download_desktop_client(platform: Literal["windows", "macos"] | None = None):
    """Return the desktop client installer or archive.

    The installer is intentionally public so a normal browser download can
    follow the redirect without exposing an API access token.

    Select the configured Windows or macOS URL with the platform query parameter.
    Without a platform, retain the legacy URL and local asset selection.
    Set DESKTOP_CLIENT_DOWNLOAD_URL or DESKTOP_CLIENT_MAC_DOWNLOAD_URL to
    `local` to serve a matching file from static/downloads/. Leaving a
    value empty means unset and falls back to the default GitHub URL.
    Client source and build outputs live in the separate SkyLab-Connect repository.
    """
    download_url = (
        settings.DESKTOP_CLIENT_MAC_DOWNLOAD_URL
        if platform == "macos"
        else settings.DESKTOP_CLIENT_DOWNLOAD_URL
    )
    if download_url:
        return RedirectResponse(download_url, status_code=302)

    download_path = _find_local_download_asset(platform)
    if not download_path:
        logger.warning(
            "Desktop client download asset not found in %s",
            _STATIC_DIR,
        )
        raise HTTPException(
            status_code=404,
            detail=t("desktop.installer_not_found"),
        )

    media_type = (
        mimetypes.guess_type(download_path.name)[0] or "application/octet-stream"
    )

    return FileResponse(
        download_path,
        media_type=media_type,
        filename=download_path.name,
    )
