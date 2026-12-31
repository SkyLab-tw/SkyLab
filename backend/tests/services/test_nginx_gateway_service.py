"""nginx_gateway_service 的純函式：設定檔產生、憑證檢查、快照解析、遠端寫入指令。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import pytest

from app.exceptions import ProxmoxError
from app.services.network import nginx_gateway_service as nginx

_CERT = nginx.CertificatePaths(
    certificate="/etc/ssl/skylab/fullchain.pem", key="/etc/ssl/skylab/privkey.pem"
)

# ─── build_stream_config ─────────────────────────────────────────────────────


@dataclass
class _NatRule:
    vmid: int
    external_port: int
    internal_port: int
    protocol: str
    vm_ip: str


def test_build_stream_config_without_rules_is_header_only() -> None:
    out = nginx.build_stream_config([])
    assert "server {" not in out
    assert out.startswith("# SkyLab")


def test_build_stream_config_tcp_rule_listens_and_proxies() -> None:
    rule = _NatRule(vmid=101, external_port=30022, internal_port=22, protocol="tcp", vm_ip="10.10.0.5")
    out = nginx.build_stream_config([rule])
    assert "# cc-101-30022-tcp" in out
    assert "    listen 30022 so_keepalive=on;" in out
    assert "    proxy_pass 10.10.0.5:22;" in out
    # 閒置的 SSH／資料庫連線不能在一分鐘就被切斷，TCP 用較長的逾時與 keepalive
    assert "    proxy_timeout 1h;" in out
    assert "    proxy_socket_keepalive on;" in out


def test_build_stream_config_udp_rule_uses_udp_listen() -> None:
    """haproxy 做不到的 UDP 轉發，nginx stream 用 listen ... udp 就好。"""
    rule = _NatRule(vmid=7, external_port=30053, internal_port=53, protocol="udp", vm_ip="10.10.0.9")
    out = nginx.build_stream_config([rule])
    assert "# cc-7-30053-udp" in out
    # 多 worker 各自保存工作階段，同一個用戶端的封包要落在同一個 worker
    assert "    listen 30053 udp reuseport;" in out
    assert "    proxy_timeout 1m;" in out
    assert "proxy_socket_keepalive" not in out


def test_build_stream_config_same_port_tcp_and_udp_get_separate_servers() -> None:
    rules = [
        _NatRule(vmid=1, external_port=30500, internal_port=500, protocol="tcp", vm_ip="10.10.0.1"),
        _NatRule(vmid=1, external_port=30500, internal_port=500, protocol="udp", vm_ip="10.10.0.1"),
    ]
    out = nginx.build_stream_config(rules)
    assert out.count("server {") == 2
    assert "listen 30500 so_keepalive=on;" in out
    assert "listen 30500 udp reuseport;" in out


# ─── build_http_config ───────────────────────────────────────────────────────


@dataclass
class _ProxyRule:
    vmid: int
    domain: str
    vm_ip: str
    internal_port: int
    enable_https: bool
    allow_indexing: bool = False


_NOINDEX = '        add_header X-Robots-Tag "noindex, nofollow" always;'


def test_build_http_config_https_rule_redirects_80_and_uses_admin_certificate() -> None:
    rule = _ProxyRule(vmid=150, domain="web.example.com", vm_ip="10.10.0.5", internal_port=8080, enable_https=True)
    out = nginx.build_http_config([rule], _CERT)

    assert "map $http_upgrade $connection_upgrade" in out
    assert "# cc-150-web-example-com\nserver {\n    listen 80;\n    server_name web.example.com;\n    return 301 https://$host$request_uri;" in out
    assert "# cc-150-web-example-com (https)" in out
    assert "    listen 443 ssl;" in out
    assert "    ssl_certificate /etc/ssl/skylab/fullchain.pem;" in out
    assert "    ssl_certificate_key /etc/ssl/skylab/privkey.pem;" in out
    assert "        proxy_pass http://10.10.0.5:8080;" in out
    assert "proxy_set_header Upgrade $http_upgrade;" in out
    assert "letsencrypt" not in out


def test_build_http_config_falls_back_to_self_signed_when_no_certificate() -> None:
    rule = _ProxyRule(vmid=150, domain="web.example.com", vm_ip="10.10.0.5", internal_port=80, enable_https=True)
    out = nginx.build_http_config([rule], None)

    assert f"    ssl_certificate {nginx.NGINX_FALLBACK_CERT_PATH};" in out
    assert f"    ssl_certificate_key {nginx.NGINX_FALLBACK_KEY_PATH};" in out
    assert "尚未設定 HTTPS 憑證" in out


def test_build_http_config_all_https_sites_share_one_certificate() -> None:
    rules = [
        _ProxyRule(vmid=1, domain="a.example.com", vm_ip="10.10.0.1", internal_port=80, enable_https=True),
        _ProxyRule(vmid=2, domain="b.other.org", vm_ip="10.10.0.2", internal_port=80, enable_https=True),
    ]
    out = nginx.build_http_config(rules, _CERT, platform=_platform())

    assert out.count("    ssl_certificate /etc/ssl/skylab/fullchain.pem;") == 3


def test_build_http_config_http_only_rule_proxies_on_80() -> None:
    rule = _ProxyRule(vmid=3, domain="plain.example.com", vm_ip="10.10.0.3", internal_port=3000, enable_https=False)
    out = nginx.build_http_config([rule], _CERT)

    assert out.count("server {") == 1
    assert "listen 443" not in out
    assert "return 301" not in out
    assert "ssl_certificate" not in out
    assert "        proxy_pass http://10.10.0.3:3000;" in out


@pytest.mark.parametrize("enable_https", [True, False])
def test_build_http_config_vm_sites_ask_search_engines_not_to_index_by_default(
    enable_https: bool,
) -> None:
    """機器的網站預設不讓搜尋引擎收錄：proxy 的回應一律帶 noindex（含機器自己沒送的情況）。"""
    rule = _ProxyRule(vmid=3, domain="lab.example.com", vm_ip="10.10.0.3", internal_port=80, enable_https=enable_https)
    out = nginx.build_http_config([rule], _CERT)

    assert out.count(_NOINDEX) == 1
    location = out[out.index("    location / {"):]
    assert location.index(_NOINDEX) < location.index("    }")


def test_build_http_config_vm_site_can_allow_indexing() -> None:
    rules = [
        _ProxyRule(vmid=3, domain="me.example.com", vm_ip="10.10.0.3", internal_port=80, enable_https=True, allow_indexing=True),
        _ProxyRule(vmid=4, domain="lab.example.com", vm_ip="10.10.0.4", internal_port=80, enable_https=True),
    ]
    out = nginx.build_http_config(rules, _CERT, platform=_platform())

    own = out[out.index("# cc-3-me-example-com (https)"):out.index("# cc-4-lab-example-com")]
    other = out[out.index("# cc-4-lab-example-com (https)"):]
    assert "X-Robots-Tag" not in own
    assert _NOINDEX in other
    # 平台入口的 noindex 由平台自己的 nginx 送，Gateway 這層不重複加
    assert out.count("X-Robots-Tag") == 1


# ─── server_names_hash ───────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("longest", "expected"),
    [
        (0, 128),
        (46, 128),  # nginx 預設 64 的桶放得下的上限，仍一律至少 128
        (47, 128),  # 2026-10-17 課程發布的學生網域就是從這裡開始讓 nginx -t 失敗
        (110, 128),  # 128 的桶放得下的上限：8 + align8(110+2) + 8 = 128
        (111, 192),
        (255, 320),  # build_full_domain 允許的最長網域
    ],
)
def test_server_names_hash_bucket_size_fits_longest_domain(
    longest: int, expected: int
) -> None:
    domains = ["a.example.com", "x" * longest] if longest else []
    assert nginx.server_names_hash_bucket_size(domains) == expected


def test_build_http_config_sets_hash_sizes_before_any_server_block() -> None:
    """nginx.conf 沒設桶大小時預設跟 CPU cache line 一樣（通常 64），長網域會讓 nginx -t 失敗。"""
    long_domain = "s1a2b3c4d5e-vmware-lab-2026-fall-a.skylab.example.edu.tw"
    rules = [
        _ProxyRule(vmid=215, domain=long_domain, vm_ip="10.10.0.5", internal_port=80, enable_https=True),
        _ProxyRule(vmid=3, domain="plain.example.com", vm_ip="10.10.0.3", internal_port=3000, enable_https=False),
    ]
    out = nginx.build_http_config(rules, _CERT, platform=_platform())

    assert "server_names_hash_bucket_size 128;" in out
    assert f"server_names_hash_max_size {nginx.SERVER_NAMES_HASH_MAX_SIZE};" in out
    assert out.index("server_names_hash_bucket_size") < out.index("server {")
    assert out.count("server_names_hash_bucket_size") == 1


def test_build_http_config_hash_bucket_grows_with_platform_domain() -> None:
    platform = nginx.PlatformEntry(
        domain="p" * 120 + ".example.com",
        upstream_host="192.168.100.20",
        upstream_port=8082,
        enable_https=False,
        cloudflare_proxy=False,
    )
    out = nginx.build_http_config([], None, platform=platform)
    assert "server_names_hash_bucket_size 192;" in out


# ─── 平台入口 ────────────────────────────────────────────────────────────────


def _platform(enable_https: bool = True, cloudflare_proxy: bool = False) -> nginx.PlatformEntry:
    return nginx.PlatformEntry(
        domain="skylab.example.com",
        upstream_host="192.168.100.20",
        upstream_port=8082,
        enable_https=enable_https,
        cloudflare_proxy=cloudflare_proxy,
    )


def test_build_http_config_without_platform_has_no_platform_section() -> None:
    out = nginx.build_http_config([], None)
    assert nginx.PLATFORM_BEGIN_MARKER not in out
    assert nginx.parse_platform_entry(out) is None


def test_build_http_config_platform_https_block() -> None:
    out = nginx.build_http_config([], _CERT, platform=_platform())

    assert "upstream skylab_platform {\n    server 192.168.100.20:8082;\n    keepalive 32;" in out
    assert "    server_name skylab.example.com;\n    return 301 https://$host$request_uri;" in out
    assert "    ssl_certificate /etc/ssl/skylab/fullchain.pem;" in out
    assert "        proxy_pass http://skylab_platform;" in out
    # VNC／終端機的 WebSocket 是長連線，不能沿用 VM 網域的 5 分鐘逾時
    assert "        proxy_read_timeout 3600s;" in out
    # 上傳與串流都不在 Gateway 緩衝
    assert "    proxy_request_buffering off;" in out
    assert "    proxy_buffering off;" in out
    # 主系統 nginx 要拿這個標頭還原使用者 IP，所以不沿用客戶端自帶的值
    assert "        proxy_set_header X-Forwarded-For $remote_addr;" in out
    assert "$proxy_add_x_forwarded_for" not in out.split(nginx.PLATFORM_END_MARKER)[0]
    # 沒經 Cloudflare 代理就不採信 CF-Connecting-IP
    assert "real_ip_header" not in out
    assert out.count("{") == out.count("}")


def test_build_http_config_platform_websocket_location_disables_access_log() -> None:
    """WebSocket 網址帶 access token（VNC 還帶 vnc_ticket），Gateway 這層也要關 access log。"""
    out = nginx.build_http_config([], _CERT, platform=_platform())
    section = out.split(nginx.PLATFORM_END_MARKER)[0]

    assert section.count("    location /ws/ {") == 1
    assert section.count("        access_log off;") == 1
    websocket = section[section.index("    location /ws/ {") :]
    assert "        access_log off;" in websocket
    # /ws/ 代理設定與 location / 相同，含長連線的逾時
    assert "        proxy_pass http://skylab_platform;" in websocket
    assert "        proxy_read_timeout 3600s;" in websocket
    assert "        proxy_set_header X-Forwarded-For $remote_addr;" in websocket
    assert "    location / {" in section
    assert out.count("{") == out.count("}")


def test_build_http_config_platform_http_only_websocket_location_disables_access_log() -> None:
    out = nginx.build_http_config([], _CERT, platform=_platform(enable_https=False))

    assert "    location /ws/ {" in out
    assert "        access_log off;" in out
    assert out.count("{") == out.count("}")


def test_build_http_config_platform_behind_cloudflare_restores_client_ip() -> None:
    out = nginx.build_http_config([], _CERT, platform=_platform(cloudflare_proxy=True))
    section = out.split(nginx.PLATFORM_END_MARKER)[0]

    # 80（轉址）與 443 兩個 server 都要換回使用者 IP，只採信 Cloudflare 的網段
    assert section.count("    real_ip_header CF-Connecting-IP;") == 2
    for cidr in nginx.CLOUDFLARE_IP_RANGES:
        assert section.count(f"    set_real_ip_from {cidr};") == 2
    assert "set_real_ip_from 0.0.0.0/0" not in section
    # realip 改的是 $remote_addr，送給主系統的仍是這一個值
    assert "        proxy_set_header X-Forwarded-For $remote_addr;" in section
    assert out.count("{") == out.count("}")

    parsed = nginx.parse_platform_entry(out)
    assert parsed is not None
    assert parsed["cloudflare_proxy"] is True


def test_build_http_config_platform_http_only_proxies_on_80() -> None:
    out = nginx.build_http_config([], _CERT, platform=_platform(enable_https=False))

    assert "listen 443" not in out
    assert "return 301" not in out
    assert "        proxy_pass http://skylab_platform;" in out
    assert out.count("{") == out.count("}")


def test_build_http_config_platform_falls_back_to_self_signed() -> None:
    out = nginx.build_http_config([], None, platform=_platform())

    assert f"    ssl_certificate {nginx.NGINX_FALLBACK_CERT_PATH};" in out
    parsed = nginx.parse_platform_entry(out)
    assert parsed is not None
    assert parsed["fallback"] is True
    assert parsed["certificate"] is None


def test_parse_platform_entry_round_trips_and_leaves_vm_rules_alone() -> None:
    rule = _ProxyRule(vmid=150, domain="web.example.com", vm_ip="10.10.0.5", internal_port=8080, enable_https=True)
    out = nginx.build_http_config([rule], _CERT, platform=_platform())

    assert nginx.parse_platform_entry(out) == {
        "domain": "skylab.example.com",
        "upstream": "192.168.100.20:8082",
        "https": True,
        "certificate": "/etc/ssl/skylab/fullchain.pem",
        "certificate_key": "/etc/ssl/skylab/privkey.pem",
        "fallback": False,
        "cloudflare_proxy": False,
    }
    # 平台入口不是 VM 規則，不能混進網域管理頁的執行期快照
    assert [item["name"] for item in nginx.parse_http_servers(out)] == ["cc-150-web-example-com"]


# ─── 憑證涵蓋範圍 ────────────────────────────────────────────────────────────


def test_certificate_covers_exact_and_single_level_wildcard() -> None:
    names = ("example.com", "*.example.com")
    assert nginx.certificate_covers("example.com", names)
    assert nginx.certificate_covers("Web.Example.com.", names)
    # 萬用字元只涵蓋一層子網域
    assert not nginx.certificate_covers("a.b.example.com", names)
    # notexample.com 不是 example.com 底下的子網域
    assert not nginx.certificate_covers("notexample.com", names)
    assert not nginx.certificate_covers("example.com", ())


# ─── 憑證檢查 ────────────────────────────────────────────────────────────────


def test_certificate_inspect_command_quotes_paths_and_lists_san() -> None:
    command = nginx.build_certificate_inspect_command(
        "/etc/ssl/skylab/fullchain.pem", "/etc/ssl/skylab/priv key.pem"
    )
    assert "c=/etc/ssl/skylab/fullchain.pem;" in command
    assert "k='/etc/ssl/skylab/priv key.pem';" in command
    assert "openssl x509 -noout -enddate" in command
    assert "Subject Alternative Name" in command
    assert "certbot" not in command


def test_parse_certificate_inspection_good_certificate() -> None:
    output = "\n".join(
        [
            "cert_readable=1",
            "key_readable=1",
            "cert_valid=1",
            "cert_end=Jan  5 12:00:00 2027 GMT",
            "key_valid=1",
            "key_match=1",
            "san=example.com",
            "san=*.Example.com",
            "san=example.com",
        ]
    )
    result = nginx.parse_certificate_inspection(output)

    assert result.usable
    assert result.key_matches is True
    assert result.expires_at == datetime(2027, 1, 5, 12, 0, 0, tzinfo=timezone.utc)
    assert result.dns_names == ("example.com", "*.example.com")


def test_parse_certificate_inspection_does_not_trust_key_match_when_parsing_failed() -> None:
    # 兩邊都解析失敗時，空輸入的雜湊相同，key_match 會印 1，不能採信
    output = "cert_readable=1\nkey_readable=1\ncert_valid=0\nkey_valid=0\nkey_match=1\n"
    result = nginx.parse_certificate_inspection(output)

    assert not result.usable
    assert result.key_matches is None
    assert result.expires_at is None
    assert result.dns_names == ()


def test_parse_certificate_inspection_key_mismatch() -> None:
    output = "cert_readable=1\nkey_readable=1\ncert_valid=1\ncert_end=Jan  5 12:00:00 2027 GMT\nkey_valid=1\nkey_match=0\n"
    result = nginx.parse_certificate_inspection(output)

    assert result.key_matches is False
    assert not result.usable


# ─── 快照解析 ────────────────────────────────────────────────────────────────


def test_parse_http_servers_round_trips_generated_config() -> None:
    rules = [
        _ProxyRule(vmid=150, domain="web.example.com", vm_ip="10.10.0.5", internal_port=8080, enable_https=True),
        _ProxyRule(vmid=3, domain="plain.example.com", vm_ip="10.10.0.3", internal_port=3000, enable_https=False),
    ]
    content = nginx.build_http_config(rules, _CERT)

    servers = {item["name"]: item for item in nginx.parse_http_servers(content)}

    assert servers["cc-150-web-example-com"] == {
        "name": "cc-150-web-example-com",
        "vmid": 150,
        "domain": "web.example.com",
        "upstream": "http://10.10.0.5:8080",
        "https": True,
        "certificate": "/etc/ssl/skylab/fullchain.pem",
        "certificate_ready": True,
    }
    assert servers["cc-3-plain-example-com"] == {
        "name": "cc-3-plain-example-com",
        "vmid": 3,
        "domain": "plain.example.com",
        "upstream": "http://10.10.0.3:3000",
        "https": False,
        "certificate": None,
        "certificate_ready": None,
    }


def test_parse_http_servers_marks_self_signed_fallback_not_ready() -> None:
    rule = _ProxyRule(vmid=151, domain="pending.example.com", vm_ip="10.10.0.6", internal_port=80, enable_https=True)
    servers = nginx.parse_http_servers(nginx.build_http_config([rule], None))

    assert servers[0]["certificate_ready"] is False
    assert servers[0]["certificate"] is None


def test_parse_stream_servers_round_trips_generated_config() -> None:
    content = nginx.build_stream_config(
        [
            _NatRule(vmid=101, external_port=30022, internal_port=22, protocol="tcp", vm_ip="10.10.0.5"),
            _NatRule(vmid=7, external_port=30053, internal_port=53, protocol="udp", vm_ip="10.10.0.9"),
        ]
    )

    assert nginx.parse_stream_servers(content) == [
        {"name": "cc-101-30022-tcp", "vmid": 101, "listen": 30022, "protocol": "tcp", "upstream": "10.10.0.5:22"},
        {"name": "cc-7-30053-udp", "vmid": 7, "listen": 30053, "protocol": "udp", "upstream": "10.10.0.9:53"},
    ]


def test_parse_certificate_listing_and_version() -> None:
    listing = "/etc/ssl/skylab/fullchain.pem\tJan  5 12:00:00 2027 GMT\n/etc/ssl/broken.pem\t\n"
    items = nginx.parse_certificate_listing(listing)

    assert items[0] == {
        "name": "/etc/ssl/skylab/fullchain.pem",
        "expires_at": datetime(2027, 1, 5, 12, 0, 0, tzinfo=timezone.utc),
    }
    assert items[1] == {"name": "/etc/ssl/broken.pem", "expires_at": None}
    assert nginx.parse_version("nginx version: nginx/1.26.3") == "1.26.3"
    assert nginx.parse_version("bash: nginx: command not found") is None


def test_health_command_lists_certificates_referenced_by_http_conf() -> None:
    command = nginx.build_health_command("wg-quick@wg0")
    assert nginx.NGINX_HTTP_CONF_PATH in command
    # 自簽備援憑證不列入到期提醒
    assert nginx.NGINX_FALLBACK_CERT_PATH in command
    assert "letsencrypt" not in command


# ─── 遠端寫入 ────────────────────────────────────────────────────────────────


class _FakeSftpFile:
    def __init__(self, store: dict[str, bytes], path: str) -> None:
        self._store = store
        self._path = path

    def __enter__(self) -> _FakeSftpFile:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def write(self, data: bytes) -> None:
        self._store[self._path] = data


class _FakeChannel:
    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def settimeout(self, seconds: float) -> None:
        self.timeouts.append(seconds)


class _FakeSftp:
    def __init__(self, store: dict[str, bytes]) -> None:
        self._store = store
        self.channel = _FakeChannel()

    def get_channel(self) -> _FakeChannel:
        return self.channel

    def open(self, path: str, mode: str) -> _FakeSftpFile:
        return _FakeSftpFile(self._store, path)

    def close(self) -> None:
        return None


class _FakeClient:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.commands: list[str] = []
        self.channels: list[_FakeChannel] = []

    def open_sftp(self) -> _FakeSftp:
        sftp = _FakeSftp(self.files)
        self.channels.append(sftp.channel)
        return sftp


def _patch_exec(monkeypatch: pytest.MonkeyPatch, results: list[tuple[int, str, str]], client: _FakeClient) -> None:
    def fake_exec(_client: Any, command: str, *, timeout: Any = None) -> tuple[int, str, str]:
        client.commands.append(command)
        return results.pop(0)

    monkeypatch.setattr(nginx, "_exec", fake_exec)


def _fixed_token(monkeypatch: pytest.MonkeyPatch, token: str = "abc123") -> None:
    class _Uuid:
        hex = token

    monkeypatch.setattr(nginx.uuid, "uuid4", lambda: _Uuid())


def test_sftp_write_sets_channel_timeout() -> None:
    client = _FakeClient()

    nginx._sftp_write(client, "/etc/nginx/skylab/stream.conf", "server {}\n")

    assert client.channels[0].timeouts == [nginx._SFTP_WRITE_TIMEOUT_SECONDS]
    assert client.files == {"/etc/nginx/skylab/stream.conf": b"server {}\n"}


def test_sftp_write_timeout_raises_proxmox_error_and_closes() -> None:
    class _HangingFile:
        def __enter__(self) -> _HangingFile:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def write(self, data: bytes) -> None:
            raise TimeoutError("timed out")

    class _HangingSftp:
        def __init__(self) -> None:
            self.channel = _FakeChannel()
            self.closed = False

        def get_channel(self) -> _FakeChannel:
            return self.channel

        def open(self, path: str, mode: str) -> _HangingFile:
            return _HangingFile()

        def close(self) -> None:
            self.closed = True

    from types import SimpleNamespace

    sftp = _HangingSftp()
    client = SimpleNamespace(open_sftp=lambda: sftp)

    with pytest.raises(ProxmoxError, match="逾時"):
        nginx._sftp_write(client, "/etc/nginx/skylab/stream.conf", "server {}\n")

    assert sftp.channel.timeouts == [nginx._SFTP_WRITE_TIMEOUT_SECONDS]
    assert sftp.closed is True


def test_write_validated_config_validates_then_reloads(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    _patch_exec(monkeypatch, [(0, "syntax is ok", "")], client)
    _fixed_token(monkeypatch)

    nginx.write_validated_config(client, nginx.NGINX_STREAM_CONF_PATH, "server {}\n")

    assert client.files == {
        f"{nginx.NGINX_STREAM_CONF_PATH}.SkyLab.abc123.tmp": b"server {}\n"
    }
    command = client.commands[0]
    assert "nginx -t" in command
    assert "systemctl reload nginx" in command
    # 先備份、驗證失敗才還原：兩條路徑都要在同一條指令裡
    prev = f"{nginx.NGINX_STREAM_CONF_PATH}.SkyLab.abc123.prev"
    assert f"cp -a {nginx.NGINX_STREAM_CONF_PATH} {prev}" in command
    assert f"mv -f {prev} {nginx.NGINX_STREAM_CONF_PATH}" in command
    # reload 成功才刪備份，失敗時把備份放回並以不同結束碼離開
    assert f"systemctl reload nginx 2>&1; then rm -f {prev}" in command
    assert f"else if [ -f {prev} ]; then mv -f {prev} {nginx.NGINX_STREAM_CONF_PATH}" in command
    assert f"exit {nginx._NGINX_RELOAD_FAILED_EXIT}" in command
    assert f"exit {nginx._NGINX_VALIDATION_FAILED_EXIT}" in command


def test_write_validated_config_without_reload_skips_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    _patch_exec(monkeypatch, [(0, "", "")], client)

    nginx.write_validated_config(client, nginx.NGINX_CONF_PATH, "events {}\n", reload=False)

    assert "systemctl reload nginx" not in client.commands[0]


def test_write_validated_config_raises_with_nginx_output_on_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    _patch_exec(
        monkeypatch,
        [(nginx._NGINX_VALIDATION_FAILED_EXIT, "nginx: [emerg] unknown directive", ""), (0, "", "")],
        client,
    )

    with pytest.raises(ProxmoxError, match="unknown directive"):
        nginx.write_validated_config(client, nginx.NGINX_HTTP_CONF_PATH, "bogus\n")

    # 失敗後清掉暫存與備份，清理指令也要提權，否則非 root 刪不掉
    assert "rm -f" in client.commands[-1]
    assert "sudo -n" in client.commands[-1]


def test_write_validated_config_reload_failure_reports_reload_not_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    _patch_exec(
        monkeypatch,
        [(nginx._NGINX_RELOAD_FAILED_EXIT, "Unit nginx.service is not active", ""), (0, "", "")],
        client,
    )

    with pytest.raises(ProxmoxError, match="Unit nginx.service is not active") as exc_info:
        nginx.write_validated_config(client, nginx.NGINX_HTTP_CONF_PATH, "server {}\n")

    assert "reload 失敗" in str(exc_info.value)
    assert "已通過 nginx -t" in str(exc_info.value)
    assert "rm -f" in client.commands[-1]
    assert "sudo -n" in client.commands[-1]


def test_write_validated_config_generic_failure_reports_apply_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    _patch_exec(monkeypatch, [(1, "flock: timeout", ""), (0, "", "")], client)

    with pytest.raises(ProxmoxError, match="flock: timeout"):
        nginx.write_validated_config(client, nginx.NGINX_HTTP_CONF_PATH, "server {}\n")


def test_listen_ports_parses_tcp_udp_and_deduplicates() -> None:
    content = (
        "server {\n    listen 80;\n}\n"
        "server {\n    listen 30001 udp reuseport;\n}\n"
        "server {\n    listen 127.0.0.1:9180;\n}\n"
        "server {\n    listen 30001 udp reuseport;\n}\n"
    )
    assert nginx._listen_ports(content) == [
        (80, "tcp"),
        (30001, "udp"),
        (9180, "tcp"),
    ]
    assert nginx._listen_ports("server {}\n") == []


def test_write_validated_config_checks_listen_ports_with_ss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    _patch_exec(monkeypatch, [(0, "", "")], client)
    _fixed_token(monkeypatch)

    nginx.write_validated_config(
        client,
        nginx.NGINX_STREAM_CONF_PATH,
        "server {\n    listen 51820 udp reuseport;\n}\n",
    )

    command = client.commands[0]
    # 套用前與 reload 後都要用 ss 確認佔用者是 nginx；沒有 -l 只列已建立
    # 的連線，列不出監聽中的 socket
    assert "_nginx_port_free" in command
    assert "_nginx_port_owned" in command
    assert "51820:udp" in command
    assert "ss -H -lunp" in command
    assert "ss -H -ltnp" in command
    assert "users:((\"nginx\"," in command
    assert f"exit {nginx._NGINX_PORT_OCCUPIED_EXIT}" in command
    # reload 後的新監聽可能晚一點才出現：owned 檢查要重試，失敗才還原
    assert "while" in command and "sleep 0.5" in command


def test_write_validated_config_port_occupied_reports_occupied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    _patch_exec(
        monkeypatch,
        [(nginx._NGINX_PORT_OCCUPIED_EXIT, "port 51820/udp occupied", ""), (0, "", "")],
        client,
    )

    with pytest.raises(ProxmoxError, match="已被 nginx 以外") as exc_info:
        nginx.write_validated_config(
            client,
            nginx.NGINX_STREAM_CONF_PATH,
            "server {\n    listen 51820 udp;\n}\n",
        )

    assert "已還原" in str(exc_info.value)


def test_write_validated_config_stages_via_home_when_target_not_writable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 非 root 帳號寫不進 /etc/nginx/skylab：上傳到家目錄再由提權指令搬過去
    store: dict[str, bytes] = {}

    class _HomeOnlySftp(_FakeSftp):
        def open(self, path: str, mode: str) -> _FakeSftpFile:
            if path.startswith("/"):
                raise PermissionError("Permission denied")
            return super().open(path, mode)

    class _HomeOnlyClient:
        def __init__(self) -> None:
            self.commands: list[str] = []

        def open_sftp(self) -> _HomeOnlySftp:
            return _HomeOnlySftp(store)

    client = _HomeOnlyClient()
    _patch_exec(monkeypatch, [(0, "", "")], client)
    _fixed_token(monkeypatch)

    nginx.write_validated_config(
        client, nginx.NGINX_STREAM_CONF_PATH, "server {}\n"
    )

    upload = ".skylab-nginx-abc123.tmp"
    assert store == {upload: b"server {}\n"}
    command = client.commands[0]
    assert f"mv -f {upload} {nginx.NGINX_STREAM_CONF_PATH}.SkyLab.abc123.tmp" in command
    assert "sudo -n" in command


def test_port_check_functions_are_valid_bash() -> None:
    import shutil
    import subprocess

    if shutil.which("bash") is None:
        pytest.skip("bash not available")
    script = (
        nginx._port_check_function([(51820, "udp"), (30001, "tcp")], require_owned=False)
        + nginx._port_check_function([(51820, "udp"), (30001, "tcp")], require_owned=True)
    )
    result = subprocess.run(
        ["bash", "-n", "-c", script], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_privileged_command_runs_via_sudo_for_non_root() -> None:
    command = nginx._privileged_command("systemctl reload nginx")
    assert 'if [ "$(id -u)" = 0 ]' in command
    assert "sudo -n" in command
    assert "bash -c" in command
    assert "systemctl reload nginx" in command
    # sudo 預設把 HOME 改成 /root，相對家目錄的路徑要繼續指到登入帳號
    assert 'HOME="$HOME"' in command


def test_probe_health_uses_privileged_command_and_keeps_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    seen: list[tuple[str, Any]] = []

    def fake_exec(_client: Any, command: str, *, timeout: Any = None) -> tuple[int, str, str]:
        seen.append((command, timeout))
        return (0, "nginx=active\nwireguard=active\nconfig=ok\n", "")

    monkeypatch.setattr(nginx, "_exec", fake_exec)

    result = nginx.probe_health(client, wireguard_unit="wg-quick@wg0", timeout=7)

    assert result["config_valid"] is True
    assert len(seen) == 1
    assert "sudo -n" in seen[0][0]
    assert "nginx -t" in seen[0][0]
    assert seen[0][1] == 7


def test_collect_runtime_uses_privileged_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    _patch_exec(
        monkeypatch,
        [
            (0, "nginx version: nginx/1.26.3\n", ""),
            (0, "active\n", ""),
            (0, "", ""),
            (0, "", ""),
            (0, "", ""),
            (0, "", ""),
        ],
        client,
    )

    result = nginx.collect_runtime(client)

    assert result["version"] == "1.26.3"
    assert result["active"] is True
    assert result["config_valid"] is True
    assert len(client.commands) == 6
    assert all("sudo -n" in command for command in client.commands)
    assert any("nginx -t" in command for command in client.commands)
    assert any(nginx.NGINX_HTTP_CONF_PATH in command for command in client.commands)
    assert any(nginx.NGINX_STREAM_CONF_PATH in command for command in client.commands)


def test_inspect_certificate_uses_privileged_command_and_keeps_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeClient()
    seen: list[tuple[str, Any]] = []

    def fake_exec(_client: Any, command: str, *, timeout: Any = None) -> tuple[int, str, str]:
        seen.append((command, timeout))
        return (0, "cert_readable=1\nkey_readable=1\ncert_valid=1\ncert_end=Jan  5 12:00:00 2027 GMT\nkey_valid=1\nkey_match=1\n", "")

    monkeypatch.setattr(nginx, "_exec", fake_exec)

    result = nginx.inspect_certificate(
        client, "/etc/ssl/skylab/fullchain.pem", "/etc/ssl/skylab/privkey.pem"
    )

    assert result.usable
    assert len(seen) == 1
    assert "sudo -n" in seen[0][0]
    assert "/etc/ssl/skylab/privkey.pem" in seen[0][0]
    assert seen[0][1] == nginx._INSPECT_TIMEOUT_SECONDS


def test_list_certificates_uses_privileged_command(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    _patch_exec(monkeypatch, [(0, "", "")], client)

    assert nginx.list_certificates(client) == []
    assert "sudo -n" in client.commands[0]
    assert nginx.NGINX_HTTP_CONF_PATH in client.commands[0]


def test_read_http_config_uses_privileged_command(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient()
    _patch_exec(monkeypatch, [(0, "server {}\n", "")], client)

    assert nginx.read_http_config(client) == "server {}\n"
    assert "sudo -n" in client.commands[0]
    assert nginx.NGINX_HTTP_CONF_PATH in client.commands[0]


def test_write_validated_config_cleanup_for_staged_upload_is_privileged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store: dict[str, bytes] = {}

    class _HomeOnlySftp(_FakeSftp):
        def open(self, path: str, mode: str) -> _FakeSftpFile:
            if path.startswith("/"):
                raise PermissionError("Permission denied")
            return super().open(path, mode)

    class _HomeOnlyClient:
        def __init__(self) -> None:
            self.commands: list[str] = []

        def open_sftp(self) -> _HomeOnlySftp:
            return _HomeOnlySftp(store)

    client = _HomeOnlyClient()
    _patch_exec(monkeypatch, [(1, "boom", ""), (0, "", "")], client)
    _fixed_token(monkeypatch)

    with pytest.raises(ProxmoxError, match="boom"):
        nginx.write_validated_config(
            client, nginx.NGINX_STREAM_CONF_PATH, "server {}\n"
        )

    cleanup = client.commands[-1]
    assert "sudo -n" in cleanup
    assert "rm -f" in cleanup
    assert ".skylab-nginx-abc123.tmp" in cleanup
    assert 'HOME="$HOME"' in cleanup


def test_port_check_functions_with_fake_ss(tmp_path: Any) -> None:
    import os
    import subprocess

    bash = _bash_executable()
    if bash is None:
        pytest.skip("bash not available")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_ss = (
        "#!/usr/bin/env bash\n"
        "has_l=0\n"
        'for arg in "$@"; do case "$arg" in *-l*) has_l=1 ;; esac; done\n'
        '[ "$has_l" = 1 ] || exit 0\n'
        'case "$SS_SCENARIO" in\n'
        "  nginx) printf 'LISTEN 0 511 0.0.0.0:30010 0.0.0.0:* users:((\"nginx\",pid=1,fd=4))\\n' ;;\n"
        "  other) printf 'LISTEN 0 511 0.0.0.0:30010 0.0.0.0:* users:((\"netbird\",pid=2,fd=4))\\n' ;;\n"
        "  none) ;;\n"
        "  delayed)\n"
        '    count=0; [ -f "$SS_COUNTER" ] && count=$(cat "$SS_COUNTER")\n'
        "    count=$((count + 1)); printf '%s' \"$count\" > \"$SS_COUNTER\"\n"
        "    if [ \"$count\" -ge 2 ]; then printf 'LISTEN 0 511 0.0.0.0:30010 0.0.0.0:* users:((\"nginx\",pid=1,fd=4))\\n'; fi\n"
        "    ;;\n"
        "esac\n"
        "exit 0\n"
    )
    (bin_dir / "ss").write_text(fake_ss, encoding="utf-8")
    for name in ("nginx", "systemctl"):
        (bin_dir / name).write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    for path in bin_dir.iterdir():
        os.chmod(path, 0o755)
    counter = tmp_path / "counter"
    base = nginx._port_check_function([(30010, "tcp")], require_owned=False) + nginx._port_check_function(
        [(30010, "tcp")], require_owned=True
    )

    def run_check(scenario: str, function_name: str) -> subprocess.CompletedProcess[str]:
        counter.write_text("0", encoding="utf-8")
        script_path = tmp_path / f"check-{scenario}-{function_name.strip('_')}.sh"
        script_path.write_text(base + f"\n{function_name}\n", encoding="utf-8")
        env = dict(os.environ)
        env["PATH"] = bin_dir.as_posix() + ":" + env.get("PATH", "")
        env["SS_SCENARIO"] = scenario
        env["SS_COUNTER"] = counter.as_posix()
        return subprocess.run(
            [bash, script_path.as_posix()],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )

    assert run_check("nginx", "_nginx_port_free").returncode == 0
    assert run_check("nginx", "_nginx_port_owned").returncode == 0
    assert run_check("other", "_nginx_port_free").returncode == 1
    assert run_check("other", "_nginx_port_owned").returncode == 1
    # 失敗時要印出是哪個 port／協定、ss 看到的占用者，管理員才找得到撞到誰
    occupied = run_check("other", "_nginx_port_free")
    assert "30010/tcp" in occupied.stdout + occupied.stderr
    assert "netbird" in occupied.stdout + occupied.stderr
    not_owned = run_check("other", "_nginx_port_owned")
    assert "30010/tcp" in not_owned.stdout + not_owned.stderr
    assert "netbird" in not_owned.stdout + not_owned.stderr
    assert run_check("none", "_nginx_port_free").returncode == 0
    assert run_check("none", "_nginx_port_owned").returncode == 1
    # reload 後第一次還沒開始監聽，第二次出現時重試要抓得到
    assert run_check("delayed", "_nginx_port_owned").returncode == 0


def _bash_executable() -> str | None:
    import os
    import shutil

    # Windows 的 System32\bash.EXE 是 WSL 啟動器，會破壞 -c 裡的 $ 展開，
    # 實際執行腳本時優先用 Git Bash；找不到才退回 PATH 上的 bash
    if os.name == "nt":
        for candidate in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files\Git\usr\bin\bash.exe",
            r"C:\Program Files (x86)\Git\bin\bash.exe",
        ):
            if os.path.exists(candidate):
                return candidate
    return shutil.which("bash")


def test_port_owned_passes_when_ss_missing(tmp_path: Any) -> None:
    import os
    import subprocess

    bash = _bash_executable()
    if bash is None:
        pytest.skip("bash not available")
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    script_path = tmp_path / "check-owned.sh"
    script_path.write_text(
        nginx._port_check_function([(30010, "tcp")], require_owned=True)
        + "\n_nginx_port_owned\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env["PATH"] = empty_dir.as_posix()
    result = subprocess.run(
        [bash, script_path.as_posix()],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    assert result.returncode == 0
    assert "ss not found" in result.stdout + result.stderr
