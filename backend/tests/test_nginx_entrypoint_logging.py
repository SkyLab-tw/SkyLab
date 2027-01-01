"""對外 nginx 入口的日誌遮蔽、50x 錯誤頁與轉址相關設定。

50x 頁由 error_page 內部轉向產生，瀏覽器網址列仍是使用者原本的路徑；
access log 的請求行與 Referer 帶有重設密碼、換信箱與 WebSocket 握手的
token；/ws/ 的 error log 訊息也會附上完整請求行。這些都要在 nginx 這層
擋住，不能靠上游容器自己處理。
"""

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).parents[2]
_CONFIG = (_ROOT / "nginx" / "default.conf.template").read_text(encoding="utf-8")
_ERROR_PAGE = (_ROOT / "nginx" / "50x.html").read_text(encoding="utf-8")


def _parse_map(config: str, source: str, target: str) -> list[tuple[str, str]]:
    """解析 ``map <來源> $<目標> { ... }``，回傳 (pattern, 替換值) 依檔案順序。"""
    header = re.search(
        r"^map\s+" + re.escape(source) + r"\s+\$" + re.escape(target) + r"\s*\{",
        config,
        re.MULTILINE,
    )
    assert header is not None, f"找不到 map {source} ${target}"
    body = config[header.end() :].split("}", 1)[0]
    entries: list[tuple[str, str]] = []
    for raw_line in body.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.match(r"^(\S+)\s+(.+?);\s*$", line)
        assert match is not None, f"無法解析 map 規則：{line!r}"
        entries.append((match.group(1), match.group(2)))
    return entries


def _apply_map(entries: list[tuple[str, str]], value: str, source: str) -> str:
    """照 nginx map 的順序套用：regex 第一筆命中就停，否則用 default。"""
    default: str | None = None
    for pattern, replacement in entries:
        if pattern == "default":
            default = replacement
            continue
        if pattern.startswith("~"):
            match = re.search(pattern[1:], value)
            if match is None:
                continue
            result = replacement
            for index in range(1, 10):
                group = match.group(index) if index <= len(match.groups()) else None
                result = result.replace(f"${index}", group or "")
            return result
        if pattern.strip("'\"") == value:
            return replacement
    assert default is not None, "map 沒有 default"
    # default 回傳來源變數本身時，代表原值照常通過
    return value if default == source else default


_REQUEST_MAPS = (
    _parse_map(_CONFIG, "$request", "skylab_request_no_token"),
    _parse_map(_CONFIG, "$skylab_request_no_token", "skylab_logged_request"),
)
_REFERER_MAPS = (
    _parse_map(_CONFIG, "$http_referer", "skylab_referer_no_token"),
    _parse_map(_CONFIG, "$skylab_referer_no_token", "skylab_logged_referer"),
)
_HOST_MAP = _parse_map(_CONFIG, "$http_host", "skylab_proxy_host")


def _redact_request(value: str) -> str:
    return _apply_map(
        _REQUEST_MAPS[1],
        _apply_map(_REQUEST_MAPS[0], value, "$request"),
        "$skylab_request_no_token",
    )


def _redact_referer(value: str) -> str:
    return _apply_map(
        _REFERER_MAPS[1],
        _apply_map(_REFERER_MAPS[0], value, "$http_referer"),
        "$skylab_referer_no_token",
    )


def test_error_page_retry_reloads_current_url() -> None:
    # 空 href 解析後只留路徑與查詢字串，會丟掉 # 片段，而重設密碼與
    # 註冊驗證的 token 就放在 # 後面；所以用 location.reload() 保留
    # 完整網址（含 # 與 ?tab= 等查詢字串），href="" 只留給停用
    # JavaScript 的情況。固定指向首頁會把這些全部丟掉。
    assert (
        '<a class="retry" href="" onclick="location.reload(); return false;">重新整理</a>'
        in _ERROR_PAGE
    )
    assert 'onclick="location.reload(); return false;"' in _ERROR_PAGE
    assert 'href="/"' not in _ERROR_PAGE
    assert "<script" not in _ERROR_PAGE.lower()


def test_access_log_does_not_use_raw_request_or_referer() -> None:
    assert '"$skylab_logged_request"' in _CONFIG
    assert '"$skylab_logged_referer"' in _CONFIG
    assert '"$request"' not in _CONFIG
    assert '"$http_referer"' not in _CONFIG


@pytest.mark.parametrize(
    ("request_line", "logged"),
    [
        (
            "GET /reset-password?token=secret123 HTTP/1.1",
            "GET /reset-password?token=<redacted> HTTP/1.1",
        ),
        (
            "GET /verify-email-change?lang=zh-TW&token=abc.def HTTP/1.1",
            "GET /verify-email-change?lang=zh-TW&token=<redacted> HTTP/1.1",
        ),
        (
            "GET /ws/vnc/100?token=abc&vnc_ticket=ticket123&lang=en HTTP/1.1",
            "GET /ws/vnc/100?token=<redacted>&vnc_ticket=<redacted>&lang=en HTTP/1.1",
        ),
        (
            "GET /api/v1/ai-proxy/models?model=gpt HTTP/1.1",
            "GET /api/v1/ai-proxy/models?model=gpt HTTP/1.1",
        ),
        ("POST /api/v1/login HTTP/1.1", "POST /api/v1/login HTTP/1.1"),
    ],
)
def test_logged_request_redacts_token_values(request_line: str, logged: str) -> None:
    assert _redact_request(request_line) == logged


@pytest.mark.parametrize(
    ("referer", "logged"),
    [
        (
            "https://example.edu/reset-password?token=secret",
            "https://example.edu/reset-password?token=<redacted>",
        ),
        (
            "https://example.edu/verify-email-change?token=abc&x=1",
            "https://example.edu/verify-email-change?token=<redacted>&x=1",
        ),
        (
            "https://example.edu/dashboard?tab=overview",
            "https://example.edu/dashboard?tab=overview",
        ),
        ("", ""),
    ],
)
def test_logged_referer_redacts_token_values(referer: str, logged: str) -> None:
    assert _redact_referer(referer) == logged


def test_proxy_host_keeps_client_port_and_falls_back_without_host_header() -> None:
    # $host 會去掉埠號，後端尾斜線轉址組出的 Location 就會少了 8082。
    assert _apply_map(_HOST_MAP, "example.edu:8082", "$http_host") == "example.edu:8082"
    assert _apply_map(_HOST_MAP, "example.edu", "$http_host") == "example.edu"
    # 沒帶 Host 標頭時退回 $host（不能送空標頭給上游）
    assert _apply_map(_HOST_MAP, "", "$http_host") == "$host"


def test_all_proxy_locations_send_preserved_host() -> None:
    assert "proxy_set_header Host $host;" not in _CONFIG
    assert _CONFIG.count("proxy_set_header Host $skylab_proxy_host;") == 6


def test_ws_location_suppresses_error_log_with_token() -> None:
    block = _CONFIG.split("location /ws/ {", 1)[1].split("}", 1)[0]
    assert "access_log off;" in block
    assert "error_log /dev/null crit;" in block


def _proxy_redirect_rule() -> tuple[str, str]:
    """解析範本裡唯一的 proxy_redirect 規則，回傳 (來源前綴, 替換前綴)。"""
    matches = re.findall(
        r"^\s*proxy_redirect\s+(\S+)\s+(\S+);\s*$", _CONFIG, re.MULTILINE
    )
    assert len(matches) == 1, f"應只有一條 proxy_redirect 規則，實際：{matches}"
    return matches[0]


def _apply_proxy_redirect(location: str, host: str, forwarded_proto: str) -> str:
    """照 nginx 的 proxy_redirect 語意套用：前綴相符才改寫，否則原樣保留。"""
    source, target = _proxy_redirect_rule()
    source = source.replace("$skylab_proxy_host", host)
    target = target.replace("$skylab_forwarded_proto", forwarded_proto).replace(
        "$skylab_proxy_host", host
    )
    if not location.startswith(source):
        return location
    return target + location[len(source) :]


def test_proxy_redirect_is_server_level_and_not_overridden() -> None:
    # 放在 server 層，所有 location 沒有自己的 proxy_redirect 時才會繼承；
    # proxy_pass 用 upstream 名稱時也不能寫 proxy_redirect default。
    source, target = _proxy_redirect_rule()
    assert source == "http://$skylab_proxy_host/"
    assert target == "$skylab_forwarded_proto://$skylab_proxy_host/"
    server_block = _CONFIG.split("server {", 1)[1]
    assert (
        f"proxy_redirect {source} {target};"
        in server_block.split("\n    location ", 1)[0]
    )
    assert "proxy_redirect default" not in _CONFIG


def test_proxy_redirect_restores_https_for_backend_redirects() -> None:
    # uvicorn 不信任 nginx 的 X-Forwarded-Proto，後端尾斜線轉址組出的
    # Location 永遠是 http://；經 Gateway 的 https 請求要改回 https，
    # 純 http 請求改寫後不變。
    host = "example.edu:8082"
    assert (
        _apply_proxy_redirect(
            "http://example.edu:8082/api/v1/ai-proxy/models", host, "https"
        )
        == "https://example.edu:8082/api/v1/ai-proxy/models"
    )
    assert (
        _apply_proxy_redirect(
            "http://example.edu:8082/api/v1/ai-proxy/models", host, "http"
        )
        == "http://example.edu:8082/api/v1/ai-proxy/models"
    )
    assert _apply_proxy_redirect("http://example.edu:8082/", host, "https") == (
        "https://example.edu:8082/"
    )
    assert (
        _apply_proxy_redirect("http://example.edu:8082/api/v1/x?y=1", host, "https")
        == "https://example.edu:8082/api/v1/x?y=1"
    )


@pytest.mark.parametrize(
    "location",
    [
        "https://github.com/SkyLab-tw/SkyLab/releases/download/v1.0/SkyLab-Connect.AppImage",
        "http://github.com/SkyLab-tw/SkyLab/releases/download/v1.0/SkyLab-Connect.AppImage",
        "http://other.example/api/v1/ai-proxy/models",
        "/api/v1/ai-proxy/models",
    ],
)
def test_proxy_redirect_leaves_other_redirects_untouched(location: str) -> None:
    # 後端轉址到外部網址（如桌面端下載的 GitHub）前綴不符，不可被改寫；
    # 相對路徑與別的主機也一樣。
    assert _apply_proxy_redirect(location, "example.edu:8082", "https") == location
