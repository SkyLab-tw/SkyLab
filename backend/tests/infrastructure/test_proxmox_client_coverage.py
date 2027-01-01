"""app.infrastructure.proxmox.client 的分支覆蓋：節點映射、HA 探測、client 快取等待與任務輪詢。"""

from __future__ import annotations

import logging
import threading
from types import SimpleNamespace
from typing import Any

import pytest
import requests

from app.exceptions import ProxmoxError
from app.infrastructure.proxmox import client
from app.infrastructure.proxmox.settings import ProxmoxSettings
from app.repositories import proxmox_node as node_repo


@pytest.fixture(autouse=True)
def _fresh_client_state() -> Any:
    client.invalidate_proxmox_client()
    yield
    client.invalidate_proxmox_client()


def _settings(**overrides: Any) -> ProxmoxSettings:
    values: dict[str, Any] = {
        "host": "10.0.0.1",
        "user": "root@pam",
        "password": "pw",
        "verify_ssl": False,
        "iso_storage": "local",
        "api_timeout": 20,
        "task_check_interval": 7,
        "pool_name": "SkyLab",
        "connection_id": 1,
        "connection_name": "lab",
    }
    values.update(overrides)
    return ProxmoxSettings(**values)


def _db_nodes(monkeypatch: pytest.MonkeyPatch, nodes: list[Any]) -> list[int]:
    calls: list[int] = []

    def _get_all_nodes(_session: Any, **_kwargs: Any) -> list[Any]:
        calls.append(1)
        return nodes

    monkeypatch.setattr(node_repo, "get_all_nodes", _get_all_nodes)
    return calls


_NODES = [
    SimpleNamespace(name="pve1", connection_id=1, host="10.0.0.11"),
    SimpleNamespace(name="pve2", connection_id=1, host="10.0.0.12"),
    SimpleNamespace(name="pve9", connection_id=2, host="10.0.9.1"),
]


# ---------------------------------------------------------------------------
# node → connection map
# ---------------------------------------------------------------------------


def test_node_map_refreshes_once_then_serves_from_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _db_nodes(monkeypatch, _NODES)

    assert client.get_connection_id_for_node("pve9") == 2
    assert client.get_node_host("pve1") == "10.0.0.11"
    assert client.get_connection_id_for_node("pve2") == 1
    assert len(calls) == 1


def test_get_nodes_for_connection_refreshes_stale_map_then_uses_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _db_nodes(monkeypatch, _NODES)

    assert client.get_nodes_for_connection(1) == {"pve1", "pve2"}
    assert client.get_nodes_for_connection(2) == {"pve9"}
    assert len(calls) == 1


def test_node_map_refresh_failure_without_entry_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(_session: Any, **_kwargs: Any) -> list[Any]:
        raise RuntimeError("PgBouncer exhausted")

    monkeypatch.setattr(node_repo, "get_all_nodes", _boom)

    # 映射是空的、刷新失敗：不能默默回 None 退回預設連線
    with pytest.raises(ProxmoxError):
        client.get_connection_id_for_node("pve9")
    with pytest.raises(ProxmoxError):
        client.get_nodes_for_connection(2)


def test_node_map_refresh_failure_keeps_stale_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db_nodes(monkeypatch, _NODES)
    assert client.get_connection_id_for_node("pve9") == 2

    def _boom(_session: Any, **_kwargs: Any) -> list[Any]:
        raise RuntimeError("PgBouncer exhausted")

    monkeypatch.setattr(node_repo, "get_all_nodes", _boom)
    # 讓快取過期，強制重新整理；失敗時有舊資料就沿用舊值
    client._node_connection_map_at = 0.0
    assert client.get_connection_id_for_node("pve9") == 2


def test_node_map_refresh_success_without_record_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db_nodes(monkeypatch, _NODES)
    # 讀到資料庫但節點真的沒有紀錄：才回 None 使用預設連線
    assert client.get_connection_id_for_node("unknown-node") is None
    assert client.get_node_host("unknown-node") is None


def test_get_host_and_active_host_fall_back_to_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _db_nodes(monkeypatch, _NODES)
    monkeypatch.setattr(
        client, "get_proxmox_settings", lambda cid=None: _settings(host=f"entry-{cid}")
    )

    assert client.get_active_host(5) == "entry-5"
    assert client.get_host_for_node("pve9") == "entry-2"

    client._get_state(2).active_host = "10.0.9.1"
    assert client.get_host_for_node("pve9") == "10.0.9.1"


# ---------------------------------------------------------------------------
# _connect_proxmox
# ---------------------------------------------------------------------------


class _FakeProxmoxClient:
    def __init__(self) -> None:
        self._store = {"session": requests.Session()}


def test_connect_fails_over_after_api_error_then_reports_last_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha_nodes = [
        SimpleNamespace(id=1, name="pve1", host="10.0.0.11", port=8006),
        SimpleNamespace(id=2, name="pve2", host="10.0.0.12", port=8006),
    ]
    online: list[tuple[int, bool]] = []
    monkeypatch.setattr(client, "get_proxmox_settings", lambda _cid=None: _settings())
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: ha_nodes)
    monkeypatch.setattr(client, "_tcp_ping", lambda _h, _p: True)
    monkeypatch.setattr(
        client, "update_node_online", lambda nid, ok: online.append((nid, ok))
    )

    def _connect(host: str, _cfg: Any) -> Any:
        raise RuntimeError(f"401 auth failed on {host}")

    monkeypatch.setattr(client, "try_connect", _connect)

    with pytest.raises(ProxmoxError) as exc_info:
        client._connect_proxmox(1)
    # 對外訊息不含節點 host 與底層例外全文（細節只寫日誌）
    assert "10.0.0.12" not in str(exc_info.value)
    assert "401 auth failed" not in str(exc_info.value)
    assert online == [(1, False), (2, False)]


def test_connect_falls_back_to_configured_host_when_all_nodes_unreachable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ha_nodes = [
        SimpleNamespace(id=1, name="pve1", host="10.0.0.11", port=8006),
        SimpleNamespace(id=2, name="pve2", host="10.0.0.12", port=8006),
    ]
    pings: list[tuple[str, int]] = []
    connects: list[str] = []
    online: list[tuple[int, bool]] = []
    fake = _FakeProxmoxClient()
    original_request = fake._store["session"].request
    monkeypatch.setattr(client, "get_proxmox_settings", lambda _cid=None: _settings())
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: ha_nodes)

    def _ping(host: str, port: int) -> bool:
        pings.append((host, port))
        return host == "10.0.0.1"

    def _connect(host: str, _cfg: Any) -> Any:
        connects.append(host)
        return fake

    monkeypatch.setattr(client, "_tcp_ping", _ping)
    monkeypatch.setattr(client, "try_connect", _connect)
    monkeypatch.setattr(
        client, "update_node_online", lambda nid, ok: online.append((nid, ok))
    )

    with caplog.at_level(logging.WARNING, logger="app.infrastructure.proxmox.client"):
        result, host = client._connect_proxmox(1)

    assert (result, host) == (fake, "10.0.0.1")
    assert pings == [("10.0.0.11", 8006), ("10.0.0.12", 8006), ("10.0.0.1", 8006)]
    assert connects == ["10.0.0.1"]
    assert online == [(1, False), (2, False)]
    assert fake._store["session"].request != original_request
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ]
    fallback_warnings = [
        message for message in warnings if "falling back to configured host" in message
    ]
    assert len(fallback_warnings) == 1
    assert "No Proxmox node address is available" in fallback_warnings[0]
    assert "pve1 (10.0.0.11)" in fallback_warnings[0]
    assert "pve2 (10.0.0.12)" in fallback_warnings[0]
    assert "10.0.0.1" in fallback_warnings[0]


def test_connect_fallback_warning_reports_last_error_when_nodes_reachable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # 節點 TCP 連得到、但登入失敗時，改走連線主機的警告不可說節點
    # 位址連不到；要把最後一個錯誤記進去，管理員才分得清是登入或
    # TLS 問題。
    ha_nodes = [
        SimpleNamespace(id=1, name="pve1", host="10.0.0.11", port=8006),
        SimpleNamespace(id=2, name="pve2", host="10.0.0.12", port=8006),
    ]
    fake = _FakeProxmoxClient()
    monkeypatch.setattr(client, "get_proxmox_settings", lambda _cid=None: _settings())
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: ha_nodes)
    monkeypatch.setattr(client, "_tcp_ping", lambda _h, _p: True)

    def _connect(host: str, _cfg: Any) -> Any:
        if host == "10.0.0.1":
            return fake
        raise RuntimeError(f"401 auth failed on {host}")

    monkeypatch.setattr(client, "try_connect", _connect)
    monkeypatch.setattr(client, "update_node_online", lambda _nid, _ok: None)

    with caplog.at_level(logging.WARNING, logger="app.infrastructure.proxmox.client"):
        result, host = client._connect_proxmox(1)

    assert (result, host) == (fake, "10.0.0.1")
    fallback_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
        and "falling back to configured host" in record.getMessage()
    ]
    assert len(fallback_warnings) == 1
    assert "No Proxmox node address is available" in fallback_warnings[0]
    assert "401 auth failed on 10.0.0.12" in fallback_warnings[0]
    assert "unreachable" not in fallback_warnings[0]


def test_connect_fallback_warning_reports_unreachable_and_last_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # 一台連不到、一台連得到但登入失敗時，警告要同時帶上連不到的
    # 清單與最後一個錯誤。
    ha_nodes = [
        SimpleNamespace(id=1, name="pve1", host="10.0.0.11", port=8006),
        SimpleNamespace(id=2, name="pve2", host="10.0.0.12", port=8006),
    ]
    fake = _FakeProxmoxClient()
    monkeypatch.setattr(client, "get_proxmox_settings", lambda _cid=None: _settings())
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: ha_nodes)
    monkeypatch.setattr(client, "_tcp_ping", lambda host, _p: host != "10.0.0.11")

    def _connect(host: str, _cfg: Any) -> Any:
        if host == "10.0.0.1":
            return fake
        raise RuntimeError(f"TLS verification failed on {host}")

    monkeypatch.setattr(client, "try_connect", _connect)
    monkeypatch.setattr(client, "update_node_online", lambda _nid, _ok: None)

    with caplog.at_level(logging.WARNING, logger="app.infrastructure.proxmox.client"):
        result, host = client._connect_proxmox(1)

    assert (result, host) == (fake, "10.0.0.1")
    fallback_warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
        and "falling back to configured host" in record.getMessage()
    ]
    assert len(fallback_warnings) == 1
    assert "pve1 (10.0.0.11)" in fallback_warnings[0]
    assert "TLS verification failed on 10.0.0.12" in fallback_warnings[0]


def test_connect_does_not_retry_configured_host_already_tried_as_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha_nodes = [
        SimpleNamespace(id=1, name="pve1", host="10.0.0.1", port=8006),
    ]
    pings: list[tuple[str, int]] = []
    connects: list[str] = []
    monkeypatch.setattr(client, "get_proxmox_settings", lambda _cid=None: _settings())
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: ha_nodes)
    monkeypatch.setattr(
        client,
        "_tcp_ping",
        lambda host, port: pings.append((host, port)) or True,
    )

    def _connect(host: str, _cfg: Any) -> Any:
        connects.append(host)
        raise RuntimeError(f"auth failed on {host}")

    monkeypatch.setattr(client, "try_connect", _connect)
    monkeypatch.setattr(client, "update_node_online", lambda _nid, _ok: None)

    with pytest.raises(ProxmoxError):
        client._connect_proxmox(1)

    assert pings == [("10.0.0.1", 8006)]
    assert connects == ["10.0.0.1"]


def test_connect_fallback_ping_failure_reports_configured_host(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ha_nodes = [
        SimpleNamespace(id=1, name="pve1", host="10.0.0.11", port=8006),
    ]
    connects: list[str] = []
    monkeypatch.setattr(
        client,
        "get_proxmox_settings",
        lambda _cid=None: _settings(host="pve-entry.example"),
    )
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: ha_nodes)
    monkeypatch.setattr(client, "_tcp_ping", lambda _h, _p: False)

    def _connect(host: str, _cfg: Any) -> Any:
        connects.append(host)
        return _FakeProxmoxClient()

    monkeypatch.setattr(client, "try_connect", _connect)
    monkeypatch.setattr(client, "update_node_online", lambda _nid, _ok: None)

    with (
        caplog.at_level(logging.ERROR, logger="app.infrastructure.proxmox.client"),
        pytest.raises(ProxmoxError),
    ):
        client._connect_proxmox(1)

    assert connects == []
    errors = [
        record.getMessage() for record in caplog.records if record.levelname == "ERROR"
    ]
    assert any("pve-entry.example" in message for message in errors)


def test_connect_fallback_connect_failure_reports_configured_host(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ha_nodes = [
        SimpleNamespace(id=1, name="pve1", host="10.0.0.11", port=8006),
    ]
    connects: list[str] = []
    monkeypatch.setattr(client, "get_proxmox_settings", lambda _cid=None: _settings())
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: ha_nodes)
    monkeypatch.setattr(client, "_tcp_ping", lambda host, _p: host == "10.0.0.1")

    def _connect(host: str, _cfg: Any) -> Any:
        connects.append(host)
        raise RuntimeError(f"auth failed on {host}")

    monkeypatch.setattr(client, "try_connect", _connect)
    monkeypatch.setattr(client, "update_node_online", lambda _nid, _ok: None)

    with (
        caplog.at_level(logging.ERROR, logger="app.infrastructure.proxmox.client"),
        pytest.raises(ProxmoxError),
    ):
        client._connect_proxmox(1)

    assert connects == ["10.0.0.1"]
    errors = [
        record.getMessage() for record in caplog.records if record.levelname == "ERROR"
    ]
    assert any("10.0.0.1" in message for message in errors)


def test_connect_probes_connection_port_not_stale_node_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 連線的 port 已改成 8443、節點紀錄還留著同步時的舊 port 8006（尚未
    # 重新同步）。探測必須用連線的 port，否則舊 port 關閉時節點被略過、
    # try_connect 明明能連上卻整條連線不可用。
    ha_nodes = [
        SimpleNamespace(id=1, name="pve1", host="10.0.0.11", port=8006),
    ]
    pings: list[tuple[str, int]] = []
    monkeypatch.setattr(
        client, "get_proxmox_settings", lambda _cid=None: _settings(port=8443)
    )
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: ha_nodes)
    monkeypatch.setattr(
        client,
        "_tcp_ping",
        lambda host, port: pings.append((host, port)) or port == 8443,
    )
    monkeypatch.setattr(client, "update_node_online", lambda _nid, _ok: None)
    monkeypatch.setattr(client, "try_connect", lambda host, _cfg: _FakeProxmoxClient())

    result, host = client._connect_proxmox(1)

    assert host == "10.0.0.11"
    assert isinstance(result, _FakeProxmoxClient)
    assert pings == [("10.0.0.11", 8443)]


def test_connect_without_ha_nodes_uses_configured_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeProxmoxClient()
    seen: list[str] = []
    original_request = fake._store["session"].request
    monkeypatch.setattr(client, "get_proxmox_settings", lambda _cid=None: _settings())
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: [])

    def _connect(host: str, _cfg: Any) -> Any:
        seen.append(host)
        return fake

    monkeypatch.setattr(client, "try_connect", _connect)

    result, host = client._connect_proxmox(None)

    assert (result, host, seen) == (fake, "10.0.0.1", ["10.0.0.1"])
    # 單機路徑也要把 session.request 換成連線錯誤包裝；
    # bound method 每次取屬性都是新物件，is not 永遠成立，
    # 要用 ==（未包裝時仍相等）才能分辨
    assert fake._store["session"].request != original_request


def test_connect_without_ha_nodes_wraps_session_for_connection_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeProxmoxClient()
    session = fake._store["session"]
    calls: list[dict[str, Any]] = []
    sentinel = object()
    behavior = {"fail": False}

    def _send(*_args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        if behavior["fail"]:
            raise requests.exceptions.ConnectionError("down")
        return sentinel

    session.request = _send  # type: ignore[method-assign]

    state = client._get_state(None)
    state.client = fake  # type: ignore[assignment]
    monkeypatch.setattr(client, "get_proxmox_settings", lambda _cid=None: _settings())
    monkeypatch.setattr(client, "get_nodes_for_ha", lambda _cid=None: [])
    monkeypatch.setattr(client, "try_connect", lambda _host, _cfg: fake)

    result, host = client._connect_proxmox(None)

    assert (result, host) == (fake, "10.0.0.1")
    assert session.request is not _send

    # 沒帶 timeout 時包裝要補上 (連線逾時, api_timeout)，且回應原樣傳回
    assert session.request("GET", "https://10.0.0.1/api2/json/version") is sentinel
    assert calls[-1]["timeout"] == (client.PROXMOX_CONNECT_TIMEOUT, 20)

    # 呼叫端明確給的 timeout 不可被覆寫
    session.request("GET", "https://10.0.0.1/api2/json/version", timeout=(1, 2))
    assert calls[-1]["timeout"] == (1, 2)

    # 連線錯誤照常拋出，並把快取的 client 丟掉，下次重新探測
    behavior["fail"] = True
    with pytest.raises(requests.exceptions.ConnectionError):
        session.request("GET", "https://10.0.0.1/api2/json/version")
    assert state.client is None


# ---------------------------------------------------------------------------
# get_proxmox_api: waiting for another prober
# ---------------------------------------------------------------------------


def test_waiting_caller_returns_client_published_by_probe_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = object()
    state = client._get_state(3)
    settings_obj = _settings(connection_id=3)
    monkeypatch.setattr(client, "get_proxmox_settings", lambda _cid=None: settings_obj)

    class _Event(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            # 模擬另一個執行緒完成探測後發布 client：探測完成時指紋
            # 一併記下，醒來的等待者會拿目前設定算指紋比對，缺了指紋
            # 就不會回傳這支 client。
            state.client = fake  # type: ignore[assignment]
            state.created_at = client.time.monotonic()
            state.settings_fingerprint = client._settings_fingerprint(settings_obj)
            state.connecting = False
            return True

    state.connecting = True
    state.connection_event = _Event()

    def _never(_cid: Any) -> Any:
        raise AssertionError("waiting caller must not probe")

    monkeypatch.setattr(client, "_connect_proxmox", _never)

    assert client.get_proxmox_api(3) is fake


# ---------------------------------------------------------------------------
# _task_log_tail / basic_blocking_task_status
# ---------------------------------------------------------------------------


class _TaskApi:
    def __init__(self, statuses: list[Any], log: Any = None) -> None:
        self.statuses = list(statuses)
        self.log_result = log

    def nodes(self, _node: str) -> _TaskApi:
        return self

    def tasks(self, _task: str) -> _TaskApi:
        return self

    @property
    def status(self) -> Any:
        return SimpleNamespace(get=self._status)

    @property
    def log(self) -> Any:
        return SimpleNamespace(get=self._log)

    def _status(self) -> Any:
        result = self.statuses.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    def _log(self, start: int = 0, limit: int | None = None) -> Any:
        if isinstance(self.log_result, BaseException):
            raise self.log_result
        if isinstance(self.log_result, list):
            if limit is None:
                return self.log_result[start:]
            return self.log_result[start : start + limit]
        return self.log_result


def test_task_log_tail_returns_empty_when_log_unavailable() -> None:
    api = _TaskApi([], log=RuntimeError("403"))
    assert client._task_log_tail(api, node_name="pve1", task_id="UPID:x", limit=5) == []


def test_task_log_tail_accepts_plain_string_entries() -> None:
    api = _TaskApi([], log=["first", {"t": "second"}, "  ", {"n": 3}, None])
    assert client._task_log_tail(api, node_name="pve1", task_id="UPID:x", limit=5) == [
        "first",
        "second",
    ]


def test_task_log_tail_pages_past_first_50_lines() -> None:
    # 預設只回前 50 行；60 行時要分頁讀到最後 8 行，不是第 43-50 行
    api = _TaskApi([], log=[{"t": f"line {i}"} for i in range(60)])
    assert client._task_log_tail(api, node_name="pve1", task_id="UPID:x", limit=8) == [
        f"line {i}" for i in range(52, 60)
    ]


def test_task_status_uses_connection_interval_and_survives_bad_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _TaskApi(
        [{"status": "running"}, {"status": "stopped", "exitstatus": "WARNINGS: 1"}]
    )
    sleeps: list[float] = []
    monkeypatch.setattr(client.time, "sleep", sleeps.append)
    monkeypatch.setattr(client, "get_proxmox_api_for_node", lambda _n: api)
    monkeypatch.setattr(client, "get_connection_id_for_node", lambda _n: 4)
    monkeypatch.setattr(
        client,
        "get_proxmox_settings",
        lambda cid=None: _settings(task_check_interval=cid),
    )

    def _callback(_data: dict) -> None:
        raise ValueError("ui gone")

    result = client.basic_blocking_task_status(
        "pve1", "UPID:x", progress_callback=_callback
    )

    assert result["exitstatus"] == "WARNINGS: 1"
    assert sleeps == [4]


def test_task_status_keeps_retrying_when_reconnect_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _TaskApi([OSError("reset"), {"status": "stopped", "exitstatus": "OK"}])
    acquisitions: list[int] = []

    def _api_for_node(_node: str) -> Any:
        acquisitions.append(1)
        if len(acquisitions) > 1:
            raise ProxmoxError("temporarily unavailable")
        return api

    monkeypatch.setattr(client.time, "sleep", lambda _s: None)
    monkeypatch.setattr(client, "get_proxmox_api_for_node", _api_for_node)

    result = client.basic_blocking_task_status("pve1", "UPID:x", check_interval=1)

    assert result["exitstatus"] == "OK"
    assert len(acquisitions) == 2
