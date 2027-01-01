"""PVE CA bundle：requests 要改用不開 X509 strict 的 context（PVE root CA 沒有 keyUsage）。"""

from __future__ import annotations

import socket
import ssl
from pathlib import Path
from typing import Any

import certifi
import pytest
import requests
from requests.adapters import HTTPAdapter

from app.exceptions import ProxmoxError
from app.infrastructure.proxmox import tls
from app.infrastructure.proxmox.settings import ProxmoxSettings


@pytest.fixture
def bundle_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(tls, "_CA_BUNDLE_DIR", tmp_path)
    monkeypatch.setattr(tls, "_CA_BUNDLE_CONTEXTS", {})
    return tmp_path


def _ca_pem() -> str:
    return Path(certifi.where()).read_text(encoding="utf-8")


def _pool_kwargs(verify: object) -> dict:
    request = requests.Request("GET", "https://pve.example:8006/api2/json").prepare()
    _host, pool_kwargs = HTTPAdapter().build_connection_pool_key_attributes(
        request, verify
    )
    return pool_kwargs


def test_ca_bundle_uses_non_strict_context(bundle_dir: Path) -> None:
    path = tls.ca_bundle_path(_ca_pem())

    assert Path(path).parent == bundle_dir
    ctx = _pool_kwargs(path).get("ssl_context")
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    if hasattr(ssl, "VERIFY_X509_STRICT"):
        assert not ctx.verify_flags & ssl.VERIFY_X509_STRICT


def test_other_verify_values_keep_default_context(bundle_dir: Path) -> None:
    tls.ca_bundle_path(_ca_pem())

    assert "ssl_context" not in _pool_kwargs(True)
    assert "ssl_context" not in _pool_kwargs(False)
    assert "ssl_context" not in _pool_kwargs(certifi.where())


def test_hook_installed_once(bundle_dir: Path) -> None:
    tls.ca_bundle_path(_ca_pem())
    hook = HTTPAdapter.build_connection_pool_key_attributes
    tls.ca_bundle_path(_ca_pem() + "\n")

    assert HTTPAdapter.build_connection_pool_key_attributes is hook
    assert len(tls._CA_BUNDLE_CONTEXTS) == 2


def test_concurrent_first_write_of_same_ca_does_not_fail(
    bundle_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """兩個執行緒同時首次落地同一把 CA：不能因共用暫存檔而 FileNotFoundError。"""
    import threading

    # 本測試只驗證「首次落地」的暫存檔競態：落地後建立 SSLContext 會讀
    # 剛寫好的 bundle，在 Windows 上第二個執行緒的 os.replace 若撞上第一個
    # 執行緒正在讀檔就會 WinError 5，那是平台檔案鎖的差異，不是暫存檔競態。
    # 換成不開檔的 context 替身，讓兩個 replace 都能完成；真實 context 的
    # 行為由上面的測試覆蓋。
    def _dummy_context(*, cafile=None, cadata=None):
        return ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)

    monkeypatch.setattr(tls, "_pve_ca_ssl_context", _dummy_context)
    barrier = threading.Barrier(2)
    real_replace = tls.os.replace

    def replace_after_both_wrote(src: object, dst: object) -> None:
        # 讓兩個寫入者都寫完暫存檔後才 replace，重現共用 .tmp 的競態
        barrier.wait(timeout=5)
        real_replace(src, dst)

    monkeypatch.setattr(tls.os, "replace", replace_after_both_wrote)
    pem = _ca_pem()
    errors: list[Exception] = []
    paths: list[str] = []

    def write() -> None:
        try:
            paths.append(tls.ca_bundle_path(pem))
        except Exception as exc:  # pragma: no cover - 失敗時才會進來
            errors.append(exc)

    threads = [threading.Thread(target=write) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert errors == []
    assert len(set(paths)) == 1
    assert Path(paths[0]).read_text(encoding="utf-8") == pem
    assert sorted(p.name for p in bundle_dir.iterdir()) == [Path(paths[0]).name]


def _cfg(*, ca_cert: str | None = None, verify_ssl: bool = False) -> ProxmoxSettings:
    return ProxmoxSettings(
        host="pve.example",
        user="root@pam",
        password="pw",
        verify_ssl=verify_ssl,
        iso_storage="local",
        api_timeout=10,
        task_check_interval=1,
        pool_name="SkyLab",
        ca_cert=ca_cert,
    )


class _Sock:
    def __enter__(self) -> _Sock:
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None


def test_tcp_ping_true_when_port_open(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def _connect(address: tuple[str, int], timeout: float) -> _Sock:
        seen["address"], seen["timeout"] = address, timeout
        return _Sock()

    monkeypatch.setattr(socket, "create_connection", _connect)

    assert tls._tcp_ping("10.0.0.1", 8006, timeout=0.5) is True
    assert seen == {"address": ("10.0.0.1", 8006), "timeout": 0.5}


@pytest.mark.parametrize(
    "error", [TimeoutError("t"), ConnectionRefusedError("r"), OSError("o")]
)
def test_tcp_ping_false_on_connect_errors(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def _connect(*_a: Any, **_k: Any) -> _Sock:
        raise error

    monkeypatch.setattr(socket, "create_connection", _connect)

    assert tls._tcp_ping("10.0.0.1") is False


class _Ctx:
    def __init__(self, error: Exception | None) -> None:
        self.error = error
        self.server_hostname: str | None = None

    def wrap_socket(self, _sock: Any, *, server_hostname: str) -> _Sock:
        self.server_hostname = server_hostname
        if self.error is not None:
            raise self.error
        return _Sock()


def _patch_preflight(
    monkeypatch: pytest.MonkeyPatch, ctx: _Ctx, connect_error: Exception | None = None
) -> None:
    monkeypatch.setattr(tls, "_pve_ca_ssl_context", lambda **_k: ctx)

    def _connect(*_a: Any, **_k: Any) -> _Sock:
        if connect_error is not None:
            raise connect_error
        return _Sock()

    monkeypatch.setattr(socket, "create_connection", _connect)


def test_verify_server_with_ca_passes_on_successful_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _Ctx(None)
    _patch_preflight(monkeypatch, ctx)

    tls._verify_server_with_ca("pve.example", "PEM", port=443)

    assert ctx.server_hostname == "pve.example"


def test_verify_server_with_ca_reports_certificate_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_preflight(monkeypatch, _Ctx(ssl.SSLCertVerificationError("bad chain")))

    with pytest.raises(ProxmoxError, match="CA certificate verification failed"):
        tls._verify_server_with_ca("pve.example", "PEM")


def test_verify_server_with_ca_reports_connect_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_preflight(monkeypatch, _Ctx(None), connect_error=ConnectionRefusedError())

    with pytest.raises(ProxmoxError, match="Unable to connect to Proxmox host"):
        tls._verify_server_with_ca("pve.example", "PEM", port=8006)


def test_build_ws_ssl_context_verify_ssl_uses_default_certs() -> None:
    ctx = tls.build_ws_ssl_context(_cfg(verify_ssl=True))

    assert ctx.check_hostname is True
    assert ctx.verify_mode == ssl.CERT_REQUIRED


def test_build_ws_ssl_context_without_verification() -> None:
    ctx = tls.build_ws_ssl_context(_cfg(verify_ssl=False))

    assert ctx.check_hostname is False
    assert ctx.verify_mode == ssl.CERT_NONE
