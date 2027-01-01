"""Sentry 錯誤追蹤初始化（backend 與 arq worker 共用）。

``SENTRY_DSN`` 留空時完全不啟用。FastAPI／Starlette 整合由 sentry-sdk 依已安裝
套件自動掛上；worker 端沒有 HTTP，但未處理例外與 ERROR 日誌一樣會送出。

個資與憑證防護：後端不送請求內文與堆疊區域變數（``max_request_body_size``
與 ``include_local_variables``），並以遞迴遮罩與 ``before_send`` 雙重擋下
鍵名含 password／secret／token 等的欄位與 WebSocket 網址裡的 access token，
避免明文密碼與 ``?token=`` 隨事件外流。
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

import sentry_sdk
from sentry_sdk.scrubber import DEFAULT_DENYLIST, EventScrubber

from app.core.config import settings

_state = {"initialized": False}

_FILTERED = "[Filtered]"

# 鍵名含這些片段就遮掉（小寫比對）：涵蓋 current_password、new_password、
# plain_password、login_password、bind_password、access_token 等專案用名，
# 預設 scrubber 只比對完全相同的鍵名，擋不住這些。
_SENSITIVE_KEY_MARKERS = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "privatekey",
    "credential",
    "plain_text",
)

_PROJECT_DENYLIST = [
    "current_password",
    "new_password",
    "plain_password",
    "plain_text",
    "login_password",
    "bind_password",
    "vnc_ticket",
    "access_token",
    "refresh_token",
]

_SENSITIVE_EXACT = {key.lower() for key in [*DEFAULT_DENYLIST, *_PROJECT_DENYLIST]}

# query string 裡即使鍵名不含上面片段，也要遮掉的參數（/ws/* 的 token 與
# vnc_ticket、OAuth 的 code）。
_QUERY_SENSITIVE_KEYS = frozenset(
    {"code", "ticket", "vnc_ticket", "key", "session", "sessionid"}
)


def _is_sensitive_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    if lowered in _SENSITIVE_EXACT:
        return True
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def _is_sensitive_query_key(key: str) -> bool:
    lowered = key.lower()
    return (
        lowered in _QUERY_SENSITIVE_KEYS
        or "ticket" in lowered
        or _is_sensitive_key(key)
    )


def _redact_query_string(query_string: str) -> str | None:
    kept = [
        (key, value)
        for key, value in parse_qsl(query_string, keep_blank_values=True)
        if not _is_sensitive_query_key(key)
    ]
    return urlencode(kept) if kept else None


def _scrub_value(value: Any) -> None:
    """遞迴遮罩 dict／list 裡敏感鍵的值，並清掉所有 frame 的區域變數。"""
    if isinstance(value, dict):
        for key in list(value):
            if key == "vars":
                # include_local_variables=False 已預設關閉；這裡再清一次，
                # 避免任何路徑把含密碼 repr 的區域變數送出去。
                del value[key]
            elif _is_sensitive_key(key):
                value[key] = _FILTERED
            else:
                _scrub_value(value[key])
    elif isinstance(value, list):
        for item in value:
            _scrub_value(item)


def _is_ws_request(request: dict[str, Any]) -> bool:
    """請求網址是否指向 /ws/：WebSocket 握手的 query string 帶 access token
    與 VNC ticket，整段都不能外流，不只敏感鍵名。"""
    url = request.get("url")
    if not isinstance(url, str):
        return False
    path = urlsplit(url).path
    return path == "/ws" or path.startswith("/ws/")


def _scrub_event(event: dict[str, Any]) -> dict[str, Any]:
    request = event.get("request")
    if isinstance(request, dict):
        if _is_ws_request(request):
            # /ws/ 的 query string 整段移除；網址若帶了查詢字串也一併截掉。
            request.pop("query_string", None)
            url = request.get("url")
            if isinstance(url, str) and "?" in url:
                request["url"] = url.split("?", 1)[0]
        elif isinstance(request.get("query_string"), str):
            redacted = _redact_query_string(request["query_string"])
            if redacted is None:
                request.pop("query_string", None)
            else:
                request["query_string"] = redacted
    _scrub_value(event)
    return event


def _before_send(
    event: dict[str, Any],
    hint: dict[str, Any] | None = None,  # noqa: ARG001
) -> dict[str, Any] | None:
    return _scrub_event(event)


def _before_send_transaction(
    event: dict[str, Any],
    hint: dict[str, Any] | None = None,  # noqa: ARG001
) -> dict[str, Any] | None:
    return _scrub_event(event)


def init_sentry(component: str) -> bool:
    """啟用 Sentry；回傳是否真的有初始化（DSN 未設定時回 False）。"""
    if _state["initialized"] or not settings.SENTRY_DSN:
        return _state["initialized"]
    sentry_sdk.init(
        dsn=str(settings.SENTRY_DSN),
        environment=settings.ENVIRONMENT,
        release=settings.SENTRY_RELEASE or None,
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        send_default_pii=False,
        max_request_body_size="never",
        include_local_variables=False,
        event_scrubber=EventScrubber(
            denylist=[*DEFAULT_DENYLIST, *_PROJECT_DENYLIST],
            recursive=True,
            send_default_pii=False,
        ),
        before_send=_before_send,
        before_send_transaction=_before_send_transaction,
    )
    sentry_sdk.set_tag("component", component)
    _state["initialized"] = True
    return True


__all__ = ["init_sentry"]
