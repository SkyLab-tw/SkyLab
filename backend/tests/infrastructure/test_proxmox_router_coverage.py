"""app.infrastructure.proxmox.router 的分支覆蓋：HA 節點讀取、節點狀態更新與叢集節點探測。"""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import Any

import pytest

from app.infrastructure.proxmox import router
from app.repositories import proxmox_node as node_repo


def test_get_nodes_for_ha_raises_when_db_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom(_session: Any, *, connection_id: int | None = None) -> list:
        raise RuntimeError("db down")

    monkeypatch.setattr(node_repo, "get_all_nodes", _boom)

    with caplog.at_level(
        logging.ERROR, logger="app.infrastructure.proxmox.router"
    ):
        with pytest.raises(RuntimeError, match="db down"):
            router.get_nodes_for_ha()

    assert any(
        record.levelno == logging.ERROR
        and "Unable to read Proxmox HA nodes" in record.getMessage()
        for record in caplog.records
    )


def test_get_nodes_for_ha_returns_nodes_and_forwards_connection_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int | None] = []
    expected = [{"id": 1, "name": "pve1"}, {"id": 2, "name": "pve2"}]

    def _fake(
        _session: Any, *, connection_id: int | None = None
    ) -> list[dict[str, Any]]:
        calls.append(connection_id)
        return expected

    monkeypatch.setattr(node_repo, "get_all_nodes", _fake)

    assert router.get_nodes_for_ha() is expected
    assert router.get_nodes_for_ha(7) is expected
    assert calls == [None, 7]


def test_update_node_online_writes_status(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[int, bool]] = []

    def _fake(_session: Any, node_id: int, is_online: bool) -> None:
        calls.append((node_id, is_online))

    monkeypatch.setattr(node_repo, "update_node_status", _fake)

    assert router.update_node_online(5, False) is None
    assert router.update_node_online(6, True) is None
    assert calls == [(5, False), (6, True)]


def test_update_node_online_swallows_errors_but_logs_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _boom(_session: Any, _node_id: int, _is_online: bool) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(node_repo, "update_node_status", _boom)

    with caplog.at_level(
        logging.ERROR, logger="app.infrastructure.proxmox.router"
    ):
        assert router.update_node_online(5, False) is None

    assert any(
        record.levelno == logging.ERROR
        and "Failed to update online status of Proxmox node 5" in record.getMessage()
        for record in caplog.records
    )


class _FakeClient:
    def __init__(self, status: Any) -> None:
        self._status = status
        self.cluster = SimpleNamespace(status=SimpleNamespace(get=self._get_status))
        self.version = SimpleNamespace(get=lambda: {"version": "8"})

    def _get_status(self) -> list[dict]:
        if isinstance(self._status, Exception):
            raise self._status
        return self._status

    def nodes(self, node: str) -> Any:
        return SimpleNamespace(
            storage=SimpleNamespace(get=lambda: [{"storage": f"{node}-local"}])
        )


def _patch_client(monkeypatch: pytest.MonkeyPatch, status: Any) -> list[dict]:
    calls: list[dict] = []

    def _open(host: str, **kwargs: Any) -> _FakeClient:
        calls.append({"host": host, **kwargs})
        return _FakeClient(status)

    monkeypatch.setattr(router, "open_client", _open)
    return calls


def test_fetch_cluster_nodes_without_node_items_raises_when_nodes_unavailable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # /cluster/status 成功卻沒有 node 項目，且 /nodes 讀取失敗時，
    # 不可回以入口 host 當名稱的假節點：同步會把清單當完整清單，
    # 刪掉既有節點與儲存設定。/nodes 失敗的原因也要以 ERROR 記錄。
    monkeypatch.setattr(
        router,
        "open_client",
        lambda host, **kwargs: _NoNodeItemsClient(RuntimeError("nodes down")),
    )

    with caplog.at_level(
        logging.ERROR, logger="app.infrastructure.proxmox.router"
    ):
        with pytest.raises(
            RuntimeError, match="did not list exactly one node"
        ):
            router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10)

    assert any(
        record.levelno == logging.ERROR
        and record.exc_info is not None
        and "Failed to read /nodes" in record.getMessage()
        and "nodes down" in record.getMessage()
        for record in caplog.records
    )


def test_fetch_cluster_nodes_without_node_items_raises_when_nodes_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # /nodes 讀成功但回空清單同樣拿不到剛好一個節點，不可回假節點。
    monkeypatch.setattr(
        router,
        "open_client",
        lambda host, **kwargs: _NoNodeItemsClient([]),
    )

    with pytest.raises(RuntimeError, match="did not list exactly one node"):
        router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10)


def test_fetch_cluster_nodes_marks_first_primary_when_none_local(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_client(
        monkeypatch,
        [
            {"type": "cluster", "name": "lab"},
            {"type": "node", "name": "pve1", "ip": "10.0.0.11"},
            {"type": "node", "name": "pve2"},
        ],
    )

    nodes = router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10)

    assert nodes == [
        {
            "name": "pve1",
            "host": "10.0.0.11",
            "port": 8006,
            "is_primary": True,
            "online": True,
        },
        {
            "name": "pve2",
            "host": "pve2",
            "port": 8006,
            "is_primary": False,
            "online": True,
        },
    ]


class _StatusDownClient:
    """``/cluster/status`` 失敗，``/nodes`` 的回應由測試指定。"""

    def __init__(self, nodes_result: Any) -> None:
        self.cluster = SimpleNamespace(
            status=SimpleNamespace(get=self._get_status)
        )
        self.nodes = SimpleNamespace(get=self._get_nodes)
        self._nodes_result = nodes_result

    def _get_status(self) -> list[dict]:
        raise RuntimeError("cluster status timeout")

    def _get_nodes(self) -> list[dict]:
        if isinstance(self._nodes_result, Exception):
            raise self._nodes_result
        return self._nodes_result


def test_fetch_cluster_nodes_status_failure_raises_when_nodes_lists_multiple(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # /nodes 沒有位址欄位：回兩個節點時不可拿節點名稱當 host，
    # 必須拋出 /cluster/status 的原本例外，讓同步回報失敗。
    monkeypatch.setattr(
        router,
        "open_client",
        lambda host, **kwargs: _StatusDownClient(
            [{"node": "pve1", "status": "online"}, {"node": "pve2", "status": "online"}]
        ),
    )

    with pytest.raises(RuntimeError, match="cluster status timeout"):
        router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10, port=9443)


def test_fetch_cluster_nodes_status_failure_single_node_uses_entry_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 單機退路：節點名稱取自 /nodes，host 必須是連線入口 host，
    # 不可用節點名稱（/nodes 沒有位址欄位）。
    monkeypatch.setattr(
        router,
        "open_client",
        lambda host, **kwargs: _StatusDownClient(
            [{"node": "pve1", "status": "offline"}]
        ),
    )

    nodes = router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10, port=9443)

    assert nodes == [
        {
            "name": "pve1",
            "host": "10.0.0.1",
            "port": 9443,
            "is_primary": True,
            "online": False,
        }
    ]


def test_fetch_cluster_nodes_raises_when_status_and_nodes_both_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        router,
        "open_client",
        lambda host, **kwargs: _StatusDownClient(RuntimeError("nodes down")),
    )

    with pytest.raises(RuntimeError, match="cluster status timeout"):
        router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10)


def test_fetch_cluster_nodes_carries_online_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_client(
        monkeypatch,
        [
            {"type": "cluster", "name": "lab"},
            {"type": "node", "name": "pve1", "ip": "10.0.0.11", "online": 1},
            {"type": "node", "name": "pve2", "ip": "10.0.0.12", "online": 0},
            {"type": "node", "name": "pve3", "ip": "10.0.0.13"},
        ],
    )

    nodes = router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10)

    assert [(n["name"], n["online"]) for n in nodes] == [
        ("pve1", True),
        ("pve2", False),
        ("pve3", True),
    ]


def test_fetch_cluster_nodes_nodes_fallback_uses_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 單機退路仍要帶 /nodes 的 status：offline 視為不線上，
    # 缺欄位視為在線；host 一律是入口 host。
    monkeypatch.setattr(
        router,
        "open_client",
        lambda host, **kwargs: _StatusDownClient(
            [{"node": "pve1", "status": "offline"}]
        ),
    )

    nodes = router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10)

    assert nodes == [
        {
            "name": "pve1",
            "host": "10.0.0.1",
            "port": 8006,
            "is_primary": True,
            "online": False,
        }
    ]


class _NoNodeItemsClient:
    """``/cluster/status`` 成功但沒有 node 項目，``/nodes`` 回應由測試指定。"""

    def __init__(self, nodes_result: Any) -> None:
        self.cluster = SimpleNamespace(
            status=SimpleNamespace(get=lambda: [{"type": "cluster", "name": "lab"}])
        )
        self.nodes = SimpleNamespace(get=self._get_nodes)
        self._nodes_result = nodes_result

    def _get_nodes(self) -> list[dict]:
        if isinstance(self._nodes_result, Exception):
            raise self._nodes_result
        return self._nodes_result


def test_fetch_cluster_nodes_no_node_items_single_node_uses_entry_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        router,
        "open_client",
        lambda host, **kwargs: _NoNodeItemsClient(
            [{"node": "pve1", "status": "online"}]
        ),
    )

    nodes = router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10, port=9443)

    assert nodes == [
        {
            "name": "pve1",
            "host": "10.0.0.1",
            "port": 9443,
            "is_primary": True,
            "online": True,
        }
    ]


def test_fetch_cluster_nodes_no_node_items_multiple_nodes_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # /cluster/status 沒有 node 項目但 /nodes 有多台：沒有各節點位址，
    # 不可回單機假節點讓同步刪掉既有節點。
    monkeypatch.setattr(
        router,
        "open_client",
        lambda host, **kwargs: _NoNodeItemsClient(
            [{"node": "pve1"}, {"node": "pve2"}]
        ),
    )

    with pytest.raises(RuntimeError, match="lists 2 nodes"):
        router.fetch_cluster_nodes("10.0.0.1", "u", "p", False, 10)
