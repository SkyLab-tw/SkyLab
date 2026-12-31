from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.exceptions import ProxmoxError
from app.infrastructure.proxmox import client as proxmox_client


@pytest.fixture(autouse=True)
def _reset_client_state():
    proxmox_client.invalidate_proxmox_client()
    yield
    proxmox_client.invalidate_proxmox_client()


class _FakeTaskLog:
    """模擬 PVE：不帶 start／limit 時預設從第 0 行取 50 行。"""

    def __init__(self, entries):
        self._entries = entries

    def get(self, start=0, limit=50):
        if limit is None:
            return self._entries[start:]
        return self._entries[start : start + limit]


class _FakeTaskStatus:
    def __init__(self, payload):
        self._payload = payload

    def get(self):
        return self._payload


class _FakeTask:
    def __init__(self, payload, log_entries):
        self.status = _FakeTaskStatus(payload)
        self.log = _FakeTaskLog(log_entries)


class _FakeTasks:
    def __init__(self, payload, log_entries):
        self._payload = payload
        self._log_entries = log_entries

    def __call__(self, _task_id):
        return _FakeTask(self._payload, self._log_entries)


class _FakeNode:
    def __init__(self, payload, log_entries):
        self.tasks = _FakeTasks(payload, log_entries)


class _FakeNodes:
    def __init__(self, payload, log_entries):
        self._payload = payload
        self._log_entries = log_entries

    def __call__(self, _node_name):
        return _FakeNode(self._payload, self._log_entries)


class _FakeProxmox:
    def __init__(self, payload, log_entries):
        self.nodes = _FakeNodes(payload, log_entries)


def test_basic_blocking_task_status_includes_task_log_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_api_for_node",
        lambda _node: _FakeProxmox(
            {"status": "stopped", "exitstatus": "terminated"},
            [
                {"t": "migration start"},
                {"t": "ERROR: migration aborted by remote task"},
            ],
        ),
    )

    with pytest.raises(ProxmoxError) as exc_info:
        proxmox_client.basic_blocking_task_status(
            "pve-a",
            "UPID:test",
            check_interval=0,
        )

    message = str(exc_info.value)
    assert "terminated" in message
    assert "migration aborted by remote task" in message


def test_failed_probe_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    nodes = [
        SimpleNamespace(id=1, name="pve-a", host="10.0.0.1", port=8006),
        SimpleNamespace(id=2, name="pve-b", host="10.0.0.2", port=8006),
    ]
    pinged: list[str] = []
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_settings",
        lambda _connection_id=None: SimpleNamespace(
            connection_id=None, connection_name=None, host="10.0.0.1", port=8006
        ),
    )
    monkeypatch.setattr(proxmox_client, "get_nodes_for_ha", lambda _cid=None: nodes)
    monkeypatch.setattr(
        proxmox_client,
        "_tcp_ping",
        lambda host, _port: pinged.append(host) or False,
    )
    monkeypatch.setattr(proxmox_client, "update_node_online", lambda *_args: None)

    with pytest.raises(ProxmoxError) as exc_info:
        proxmox_client.get_proxmox_api()
    # 對外訊息不含節點名稱與內網 IP（細節只寫日誌）
    assert "10.0.0.1" not in str(exc_info.value)
    assert "10.0.0.2" not in str(exc_info.value)
    with pytest.raises(ProxmoxError) as retry_exc:
        proxmox_client.get_proxmox_api()
    assert "10.0.0.1" not in str(retry_exc.value)
    assert "10.0.0.2" not in str(retry_exc.value)

    assert pinged == ["10.0.0.1", "10.0.0.2"]


def test_concurrent_callers_share_one_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_client = object()
    probes = 0
    probe_started = threading.Event()
    release_probe = threading.Event()

    def connect(_connection_id=None):
        nonlocal probes
        probes += 1
        probe_started.set()
        # 停在探測中，讓第二個呼叫端真的必須等待第一個探測完成；
        # 若 connect 立刻回傳，第二個呼叫端只會命中已寫入的快取，
        # 根本走不到 connecting／connection_event 的等待分支。
        assert release_probe.wait(timeout=10)
        return fake_client, "pve-a"

    monkeypatch.setattr(proxmox_client, "_connect_proxmox", connect)
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_settings",
        lambda _connection_id=None: SimpleNamespace(
            host="pve-a",
            port=8006,
            user="root@pam",
            password="pw1",
            verify_ssl=False,
            ca_cert=None,
            api_timeout=30,
            connection_id=None,
            connection_name=None,
        ),
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(proxmox_client.get_proxmox_api)
        assert probe_started.wait(timeout=5)
        second = executor.submit(proxmox_client.get_proxmox_api)
        try:
            # 給第二個呼叫端時間進入等待：探測還在進行中，兩個呼叫端
            # 都不該完成，且只允許一次探測。
            time.sleep(0.3)
            assert not first.done()
            assert not second.done()
            assert probes == 1
        finally:
            release_probe.set()
        results = [first.result(timeout=5), second.result(timeout=5)]

    assert results == [fake_client, fake_client]
    assert probes == 1


def test_cached_client_is_rebuilt_when_settings_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = SimpleNamespace(
        host="10.0.0.1",
        port=8006,
        user="root@pam",
        password="pw1",
        verify_ssl=False,
        ca_cert=None,
        api_timeout=30,
        connection_id=1,
        connection_name="lab",
    )
    probes: list[str] = []

    def connect(_connection_id=None):
        probes.append(current.host)
        return object(), current.host

    monkeypatch.setattr(
        proxmox_client, "get_proxmox_settings", lambda _cid=None: current
    )
    monkeypatch.setattr(proxmox_client, "_connect_proxmox", connect)

    first = proxmox_client.get_proxmox_api()
    assert proxmox_client.get_proxmox_api() is first

    # 管理員把連線改到另一台主機：即使還在 ticket TTL 內也要重建
    current.host = "10.0.0.2"
    second = proxmox_client.get_proxmox_api()
    assert second is not first
    assert probes == ["10.0.0.1", "10.0.0.2"]


def test_cached_client_is_rebuilt_when_password_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = SimpleNamespace(
        host="10.0.0.1",
        port=8006,
        user="root@pam",
        password="pw1",
        verify_ssl=False,
        ca_cert=None,
        api_timeout=30,
        connection_id=1,
        connection_name="lab",
    )
    probes = 0

    def connect(_connection_id=None):
        nonlocal probes
        probes += 1
        return object(), current.host

    monkeypatch.setattr(
        proxmox_client, "get_proxmox_settings", lambda _cid=None: current
    )
    monkeypatch.setattr(proxmox_client, "_connect_proxmox", connect)

    first = proxmox_client.get_proxmox_api()
    current.password = "pw2"
    assert proxmox_client.get_proxmox_api() is not first
    assert probes == 2


def test_client_rebuilt_when_settings_change_during_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """探測期間設定被換掉時，指紋記的是探測前的值，下次呼叫要重建。"""
    holder: dict[str, SimpleNamespace] = {
        "current": SimpleNamespace(
            host="A",
            port=8006,
            user="root@pam",
            password="pw1",
            verify_ssl=False,
            ca_cert=None,
            api_timeout=30,
            connection_id=1,
            connection_name="lab",
        )
    }

    def make_settings(host: str) -> SimpleNamespace:
        return SimpleNamespace(
            host=host,
            port=8006,
            user="root@pam",
            password="pw1",
            verify_ssl=False,
            ca_cert=None,
            api_timeout=30,
            connection_id=1,
            connection_name="lab",
        )

    probes: list[str] = []

    def connect(_connection_id=None):
        host_used = holder["current"].host
        probes.append(host_used)
        client = object()
        # 探測途中管理員把連線換到另一台主機：以新物件取代目前設定
        holder["current"] = make_settings("B")
        return client, host_used

    monkeypatch.setattr(
        proxmox_client, "get_proxmox_settings", lambda _cid=None: holder["current"]
    )
    monkeypatch.setattr(proxmox_client, "_connect_proxmox", connect)

    first = proxmox_client.get_proxmox_api(1)
    second = proxmox_client.get_proxmox_api(1)
    assert second is not first
    assert probes == ["A", "B"]
    # 第二次探測後指紋與目前設定相符，不該再重建
    assert proxmox_client.get_proxmox_api(1) is second
    assert probes == ["A", "B"]


def test_probe_not_started_when_settings_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取不到設定就不能建立沒有指紋的快取 client：探測不應開始，失敗要快取。"""
    connect_calls: list[object] = []

    def connect(_connection_id=None):
        connect_calls.append(_connection_id)
        return object(), "A"

    def get_settings(_connection_id=None):
        raise RuntimeError("Proxmox 尚未設定")

    monkeypatch.setattr(proxmox_client, "get_proxmox_settings", get_settings)
    monkeypatch.setattr(proxmox_client, "_connect_proxmox", connect)

    with pytest.raises(RuntimeError):
        proxmox_client.get_proxmox_api(1)
    assert connect_calls == []

    with pytest.raises(ProxmoxError):
        proxmox_client.get_proxmox_api(1)
    assert connect_calls == []


def test_get_active_host_returns_current_host_when_settings_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current = SimpleNamespace(
        host="A",
        port=8006,
        user="root@pam",
        password="pw1",
        verify_ssl=False,
        ca_cert=None,
        api_timeout=30,
        connection_id=1,
        connection_name="lab",
    )

    def connect(_connection_id=None):
        # active_host 是探測到的節點，與設定裡的 host 不一定相同
        return object(), "10.0.0.1"

    monkeypatch.setattr(
        proxmox_client, "get_proxmox_settings", lambda _cid=None: current
    )
    monkeypatch.setattr(proxmox_client, "_connect_proxmox", connect)

    proxmox_client.get_proxmox_api(1)
    assert proxmox_client.get_active_host(1) == "10.0.0.1"

    current.host = "B"
    assert proxmox_client.get_active_host(1) == "B"


def test_fast_path_returns_local_client_when_cache_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """無鎖快速路徑只讀一次 state.client：中途被丟掉也不能回傳 None。"""
    fake = object()
    current = SimpleNamespace(
        host="10.0.0.1",
        port=8006,
        user="root@pam",
        password="pw1",
        verify_ssl=False,
        ca_cert=None,
        api_timeout=30,
        connection_id=1,
        connection_name="lab",
    )

    class _RacyState:
        def __init__(self) -> None:
            self._reads = 0
            self.created_at = proxmox_client.time.monotonic()
            self.settings_fingerprint = proxmox_client._settings_fingerprint(current)

        @property
        def client(self):  # type: ignore[no-untyped-def]
            self._reads += 1
            # 第一次讀到 client，之後模擬另一執行緒已把它丟掉
            return fake if self._reads == 1 else None

    monkeypatch.setattr(proxmox_client, "_get_state", lambda _key: _RacyState())
    monkeypatch.setattr(
        proxmox_client, "get_proxmox_settings", lambda _cid=None: current
    )
    assert proxmox_client.get_proxmox_api() is fake


def test_task_log_tail_returns_last_lines_beyond_first_page() -> None:
    entries = [{"t": f"line {i}"} for i in range(60)]
    api = _FakeProxmox({"status": "stopped", "exitstatus": "failed"}, entries)
    # 透過 _task_log_tail 直接驗證：60 行、要最後 8 行，不應拿到第 43-50 行
    assert proxmox_client._task_log_tail(
        api, node_name="pve-a", task_id="UPID:test", limit=8
    ) == [f"line {i}" for i in range(52, 60)]
