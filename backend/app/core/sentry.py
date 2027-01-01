"""Sentry 錯誤追蹤初始化（backend 與 arq worker 共用）。

``SENTRY_DSN`` 留空時完全不啟用。FastAPI／Starlette 整合由 sentry-sdk 依已安裝
套件自動掛上；worker 端沒有 HTTP，但未處理例外與 ERROR 日誌一樣會送出。sentry-sdk 3
起 logging 整合要自己加、也不再預設把 ERROR 日誌變成事件，所以在這裡明確開啟。

個資與憑證防護：sentry-sdk 3 預設會收使用者身分、請求內文、cookie 與堆疊區域變數，
``_DATA_COLLECTION`` 全部關掉；``before_send``／``before_send_span`` 再遮掉鍵名含
password／secret／token 等的欄位與網址裡的敏感參數，避免明文密碼與 ``?token=``
隨事件外流。兩層都要留：SDK 在 ``before_send_span`` 出錯時會送出原本的 span。
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import SplitResult, parse_qsl, urlencode, urlsplit, urlunsplit

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration

from app.core.config import settings

_state = {"initialized": False}

_FILTERED = "[Filtered]"

# 鍵名含這些片段就遮掉（小寫比對）：涵蓋 current_password、new_password、
# plain_password、login_password、bind_password、access_token 等專案用名。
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

# 鍵名完全相同才遮的（上面的片段蓋不到、但單獨出現時就是憑證或個資）
_SENSITIVE_EXACT = frozenset(
    {
        "auth",
        "authorization",
        "proxy-authorization",
        "cookie",
        "set_cookie",
        "set-cookie",
        "session",
        "sessionid",
        "_session",
        "user_session",
        "aiohttp_session",
        "phpsessid",
        "connect.sid",
        "symfony",
        "csrf",
        "_csrf",
        "_xsrf",
        "mysql_pwd",
        "vnc_ticket",
        "x_forwarded_for",
        "x-forwarded-for",
        "x_real_ip",
        "x-real-ip",
        "ip_address",
        "remote_addr",
    }
)

# query string 裡即使鍵名不含上面片段，也要遮掉的參數（/ws/* 的 token 與
# vnc_ticket、OAuth 的 code）。
_QUERY_SENSITIVE_KEYS = frozenset(
    {"code", "ticket", "vnc_ticket", "key", "session", "sessionid"}
)

# 事件（breadcrumb）與 span 裡放網址、查詢字串的欄位
_URL_KEYS = frozenset({"url", "url.full", "http.url"})
_QUERY_KEYS = frozenset({"url.query", "http.query"})
_URL_USERINFO = re.compile(r"//[^/?#]*@")

# 個資相關的標頭與參數：sentry-sdk 自己的清單只認得憑證類的名稱
_PERSONAL_TERMS = ["forwarded", "-ip", "remote-", "via", "-user"]

_DATA_COLLECTION: Any = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {
        "request": {"mode": "denylist", "terms": [*_PERSONAL_TERMS, "cookie"]}
    },
    "http_bodies": [],
    "url_query_params": {
        "mode": "denylist",
        "terms": [*_PERSONAL_TERMS, "ticket", "code"],
    },
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
}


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


def _split_url(url: str) -> SplitResult | None:
    """拿掉帳密後拆開網址；拆不開回 None。

    先拿掉帳密再拆：SDK 會把它換成 ``[Filtered]:[Filtered]``，方括號會讓
    urlsplit 當成 IPv6 而拋錯。這裡不能讓例外傳出去，SDK 會因此丟掉整個事件。
    """
    try:
        return urlsplit(_URL_USERINFO.sub("//", url, count=1))
    except ValueError:
        return None


def _is_ws_url(url: str) -> bool:
    """網址是否指向 /ws/：WebSocket 握手的 query string 帶 access token
    與 VNC ticket，整段都不能外流，不只敏感鍵名。"""
    parts = _split_url(url)
    return parts is not None and (
        parts.path == "/ws" or parts.path.startswith("/ws/")
    )


def _redact_url(url: str) -> str:
    """拿掉網址裡的帳密、敏感參數與片段；/ws/ 的查詢字串整段移除。"""
    parts = _split_url(url)
    if parts is None:
        return _FILTERED
    query = "" if _is_ws_url(url) else _redact_query_string(parts.query) or ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _scrub_value(value: Any) -> None:
    """遞迴遮罩 dict／list 裡敏感鍵的值，並清掉所有 frame 的區域變數。"""
    if isinstance(value, dict):
        for key in list(value):
            if key == "vars":
                # stack_frame_variables 已關閉；這裡再清一次，避免任何路徑把
                # 含密碼 repr 的區域變數送出去。
                del value[key]
            elif key in _URL_KEYS and isinstance(value[key], str):
                value[key] = _redact_url(value[key])
            elif key in _QUERY_KEYS and isinstance(value[key], str):
                value[key] = _redact_query_string(value[key]) or ""
            elif _is_sensitive_key(key):
                value[key] = _FILTERED
            else:
                _scrub_value(value[key])
    elif isinstance(value, list):
        for item in value:
            _scrub_value(item)


def _before_send(
    event: Any,
    hint: Any = None,  # noqa: ARG001
) -> Any:
    request = event.get("request")
    if isinstance(request, dict):
        url = request.get("url")
        if isinstance(url, str) and _is_ws_url(url):
            request.pop("query_string", None)
        elif isinstance(request.get("query_string"), str):
            redacted = _redact_query_string(request["query_string"])
            if redacted is None:
                request.pop("query_string", None)
            else:
                request["query_string"] = redacted
    _scrub_value(event)
    return event


def _before_send_span(
    span: Any,
    hint: Any = None,  # noqa: ARG001
) -> Any:
    """span 的屬性是攤平的（``http.request.header.authorization``），敏感鍵看最後一段。"""
    attributes = span.get("attributes")
    if not isinstance(attributes, dict):
        return span
    url = attributes.get("url.full")
    if isinstance(url, str) and _is_ws_url(url):
        attributes.pop("url.query", None)
    for key in list(attributes):
        if _is_sensitive_key(key.rpartition(".")[2]):
            attributes[key] = _FILTERED
    _scrub_value(attributes)
    return span


def init_sentry(component: str) -> bool:
    """啟用 Sentry；回傳是否真的有初始化（DSN 未設定時回 False）。"""
    if _state["initialized"] or not settings.SENTRY_DSN:
        return _state["initialized"]
    sentry_sdk.init(
        dsn=str(settings.SENTRY_DSN),
        environment=settings.ENVIRONMENT,
        release=settings.SENTRY_RELEASE or None,
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
        max_request_body_size="never",
        data_collection=_DATA_COLLECTION,
        # level=None：日誌只用來產生事件與 breadcrumb，不另外整批送到 Sentry Logs
        integrations=[LoggingIntegration(event_level=logging.ERROR, level=None)],
        before_send=_before_send,
        before_send_span=_before_send_span,
    )
    sentry_sdk.set_tag("component", component)
    _state["initialized"] = True
    return True


__all__ = ["init_sentry"]
