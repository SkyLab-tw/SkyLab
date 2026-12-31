"""PVE monitoring snapshot collector tests."""

from types import SimpleNamespace

import pytest

from app.exceptions import ProxmoxError
from app.infrastructure.proxmox import operations


class _Endpoint:
    def __init__(self, values):
        self.values = values
        self.calls = 0

    def get(self, **_kwargs):
        self.calls += 1
        return self.values


class _Client:
    def __init__(self, nodes, resources):
        self.nodes = _Endpoint(nodes)
        self.cluster = SimpleNamespace(resources=_Endpoint(resources))


def test_collect_monitoring_snapshot_fetches_each_connection_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client(
        [{"node": "pve1", "status": "online"}],
        [
            {"vmid": 100, "pool": "campus", "type": "qemu"},
            {"vmid": 101, "pool": "other", "type": "qemu"},
        ],
    )
    monkeypatch.setattr(operations, "_connection_keys", lambda: [1])
    monkeypatch.setattr(operations, "get_proxmox_api", lambda _key: client)
    monkeypatch.setattr(
        operations,
        "get_proxmox_settings",
        lambda _key: SimpleNamespace(pool_name="campus"),
    )

    snapshot = operations.collect_monitoring_snapshot()

    assert snapshot.nodes == [
        {"node": "pve1", "status": "online", "connection_id": 1}
    ]
    assert snapshot.resources == [
        {"vmid": 100, "pool": "campus", "type": "qemu", "connection_id": 1}
    ]
    assert snapshot.failed_connections == 0
    assert snapshot.total_connections == 1
    assert client.nodes.calls == 1
    assert client.cluster.resources.calls == 1


def test_collect_monitoring_snapshot_preserves_partial_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _Client([{"node": "pve1", "status": "online"}], [])
    monkeypatch.setattr(operations, "_connection_keys", lambda: [1, 2])

    def get_client(key):
        if key == 2:
            raise RuntimeError("connection unavailable")
        return client

    monkeypatch.setattr(operations, "get_proxmox_api", get_client)
    monkeypatch.setattr(
        operations,
        "get_proxmox_settings",
        lambda _key: SimpleNamespace(pool_name="campus"),
    )

    snapshot = operations.collect_monitoring_snapshot()

    assert snapshot.failed_connections == 1
    assert snapshot.total_connections == 2
    assert snapshot.nodes == [
        {"node": "pve1", "status": "online", "connection_id": 1}
    ]


def test_collect_monitoring_snapshot_tags_each_entry_with_source_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不同連線的同號 VMID 都要留下來，且各帶自己的連線 id。"""
    clients = {
        1: _Client(
            [{"node": "pve-a", "status": "online"}],
            [{"vmid": 101, "pool": "campus", "type": "qemu"}],
        ),
        2: _Client(
            [{"node": "pve-b", "status": "online"}],
            [{"vmid": 101, "pool": "campus", "type": "qemu"}],
        ),
    }
    monkeypatch.setattr(operations, "_connection_keys", lambda: [1, 2])
    monkeypatch.setattr(operations, "get_proxmox_api", lambda key: clients[key])
    monkeypatch.setattr(
        operations,
        "get_proxmox_settings",
        lambda _key: SimpleNamespace(pool_name="campus"),
    )

    snapshot = operations.collect_monitoring_snapshot()

    assert [(node["node"], node["connection_id"]) for node in snapshot.nodes] == [
        ("pve-a", 1),
        ("pve-b", 2),
    ]
    assert [(r["vmid"], r["connection_id"]) for r in snapshot.resources] == [
        (101, 1),
        (101, 2),
    ]
    # 標記寫在複製上，不可改到 PVE 回傳的原始 dict
    assert clients[1].nodes.values == [{"node": "pve-a", "status": "online"}]
    assert clients[2].cluster.resources.values == [
        {"vmid": 101, "pool": "campus", "type": "qemu"}
    ]


def test_collect_monitoring_snapshot_raises_when_all_connections_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(operations, "_connection_keys", lambda: [1, 2])
    monkeypatch.setattr(
        operations,
        "get_proxmox_api",
        lambda _key: (_ for _ in ()).throw(
            RuntimeError("TCP connection failed for pve1 (192.168.10.11)")
        ),
    )

    with pytest.raises(ProxmoxError) as exc_info:
        operations.collect_monitoring_snapshot()
    # 對外訊息不可把底層例外（節點名稱、內部 IP）帶出去
    assert "192.168.10.11" not in exc_info.value.message
    assert "pve1" not in exc_info.value.message
