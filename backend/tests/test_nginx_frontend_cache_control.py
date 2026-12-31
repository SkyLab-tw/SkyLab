"""前端 nginx 的 Cache-Control：長快取只給成功的 /assets/ 回應。

部署 B 版後還開著 A 版頁面的使用者，請求舊 hash 的 chunk 會拿到 404；
若 404 也帶一年的 immutable，瀏覽器與 CDN 就把 404 快取一年，回滾到 A
版後檔案雖然回來了，快取的 404 還擋著。錯誤回應一律要 no-store。
"""

import re
from pathlib import Path

import pytest

_CONFIG = (Path(__file__).parents[2] / "frontend" / "nginx.conf").read_text(
    encoding="utf-8"
)

_IMMUTABLE = "public, max-age=31536000, immutable"
_NO_CACHE = "no-cache, max-age=0, must-revalidate"


def _parse_map(config: str) -> tuple[str, list[tuple[str, str]], str]:
    """解析 ``map <來源> $skylab_cache_control { ... }``。

    回傳 (來源表達式, [(pattern, value), ...], default 值)。pattern 以 ``~``
    開頭的是 nginx 的 regex（未錨定的搜尋），其餘是精確字串比對；nginx 依
    檔案順序比對 regex，第一個命中就停。
    """
    header = re.search(
        r"^map\s+(\S+)\s+\$skylab_cache_control\s*\{", config, re.MULTILINE
    )
    assert header is not None, "找不到 map $skylab_cache_control"
    body = config[header.end() :].split("}", 1)[0]
    entries: list[tuple[str, str]] = []
    default = ""
    for raw_line in body.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("default"):
            default = line.split(None, 1)[1].strip().strip('";')
            continue
        match = re.match(r'(\S+)\s+"([^"]*)"\s*;', line)
        assert match is not None, f"無法解析 map 規則：{line!r}"
        entries.append((match.group(1), match.group(2)))
    return header.group(1).strip(), entries, default


def _evaluate(status: int, uri: str) -> str:
    source, entries, default = _parse_map(_CONFIG)
    if source == "$uri":
        key = uri
    elif source == '"$status:$uri"':
        key = f"{status}:{uri}"
    else:
        pytest.fail(f"不認識的 map 來源表達式：{source!r}")

    for pattern, value in entries:
        if pattern.startswith("~"):
            if re.search(pattern[1:], key):
                return value
        elif pattern == key:
            return value
    return default


@pytest.mark.parametrize("status", [200, 206, 304])
def test_successful_assets_get_long_immutable_cache(status: int) -> None:
    assert _evaluate(status, "/assets/index-abc123.js") == _IMMUTABLE


@pytest.mark.parametrize("status", [404, 403, 500])
def test_failed_asset_requests_are_never_immutable(status: int) -> None:
    assert _evaluate(status, "/assets/index-abc123.js") == "no-store"


def test_asset_404_does_not_get_immutable() -> None:
    # 觸發情境的核心：部署期間請求舊 hash 的 chunk 得到的 404 不能被快取一年。
    assert _evaluate(404, "/assets/X-oldhash.js") != _IMMUTABLE


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("/index.html", _NO_CACHE),
        ("/sw.js", _NO_CACHE),
    ],
)
def test_shell_and_service_worker_stay_no_cache(uri: str, expected: str) -> None:
    assert _evaluate(200, uri) == expected


def test_unrelated_paths_get_no_cache_control_header() -> None:
    assert _evaluate(200, "/some/spa/route") == ""
    assert _evaluate(404, "/some/spa/route") == ""
    # /assets 前綴要完整，不可誤中 /assets2 等路徑。
    assert _evaluate(200, "/assets2/file.js") == ""


def test_cache_control_uses_status_not_just_uri() -> None:
    source, _, _ = _parse_map(_CONFIG)
    assert "$status" in source and "$uri" in source


def test_single_server_level_cache_control_header() -> None:
    # 維持 server 層單一個 add_header：location 內再加會讓安全標頭不再繼承。
    assert _CONFIG.count("add_header Cache-Control") == 1
    assert "add_header Cache-Control $skylab_cache_control always;" in _CONFIG
    # 安全標頭不能被拿掉。
    assert "add_header Content-Security-Policy" in _CONFIG
    assert "add_header X-Frame-Options" in _CONFIG
