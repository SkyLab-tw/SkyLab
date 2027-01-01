"""app.infrastructure.proxmox.operations 的分支覆蓋：VMID 鎖、節點／儲存挑選、資源操作與 ticket。

全部以假的 proxmoxer client（MagicMock）與假的 DB session 進行，不連任何外部系統。
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import sqlmodel

import app.core.db as core_db
from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.infrastructure.proxmox import operations as ops
from app.infrastructure.proxmox.settings import ProxmoxSettings

# conftest 會在單元測試裡把這兩個要連 DB 的函式換掉；測它們本身時用模組載入
# 當下的原函式，並傳入隔離的 engine
_real_clone_source_lock = ops.clone_source_lock
_real_platform_template_vmids = ops.platform_template_vmids
_real_platform_template_nodes = ops._platform_template_nodes


def _settings(**overrides: Any) -> ProxmoxSettings:
    values: dict[str, Any] = {
        "host": "10.0.0.1",
        "user": "root@pam",
        "password": "pw",
        "verify_ssl": False,
        "iso_storage": "iso-store",
        "api_timeout": 20,
        "task_check_interval": 1,
        "pool_name": "SkyLab",
        "port": 8006,
    }
    values.update(overrides)
    return ProxmoxSettings(**values)


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """節點路由到同一個假的 proxmoxer client；任務等待直接成功。"""
    fake = MagicMock(name="proxmox")
    monkeypatch.setattr(ops, "get_proxmox_api_for_node", lambda _node: fake)
    return fake


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any, dict]]:
    calls: list[tuple[str, Any, dict]] = []
    monkeypatch.setattr(
        ops,
        "basic_blocking_task_status",
        lambda node, task, **kw: calls.append((node, task, kw)),
    )
    return calls


@pytest.fixture
def invalidations(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(
        ops, "invalidate_cluster_resources_cache", lambda: calls.append(1)
    )
    return calls


# ---------------------------------------------------------------------------
# vmid_allocation_lock
# ---------------------------------------------------------------------------


class _Conn:
    def __init__(self, rollback_error: Exception | None = None) -> None:
        self.executed: list[tuple[str, dict]] = []
        self.rollbacks = 0
        self.rollback_error = rollback_error
        self.dialect = SimpleNamespace(name="postgresql")

    def execute(self, statement: Any, params: dict) -> None:
        self.executed.append((str(statement), params))

    def rollback(self) -> None:
        self.rollbacks += 1
        if self.rollback_error is not None:
            raise self.rollback_error


class _Engine:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn
        self.dialect = SimpleNamespace(name="postgresql")

    @contextmanager
    def connect(self) -> Any:
        yield self.conn


def test_lock_resolves_application_engine_and_skips_non_postgres(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        core_db, "engine", SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))
    )
    with ops.vmid_allocation_lock():
        pass


def test_lock_takes_xact_advisory_lock_and_rolls_back() -> None:
    conn = _Conn()
    with ops.vmid_allocation_lock(db_engine=_Engine(conn)):
        assert conn.rollbacks == 0
    assert "pg_advisory_xact_lock" in conn.executed[0][0]
    assert conn.executed[0][1] == {"lock_key": ops._VMID_ALLOCATION_LOCK_KEY}
    assert conn.rollbacks == 1


def test_lock_accepts_connection_without_connect_and_survives_rollback_error() -> None:
    conn = _Conn(rollback_error=RuntimeError("connection closed"))

    def fail_inside_lock() -> None:
        with ops.vmid_allocation_lock(db_engine=conn):
            raise ValueError("provisioning failed")

    with pytest.raises(ValueError, match="provisioning failed"):
        fail_inside_lock()

    assert conn.rollbacks == 1


# ---------------------------------------------------------------------------
# connection keys / cluster listing helpers
# ---------------------------------------------------------------------------


def test_connection_keys_use_enabled_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "list_enabled_connection_ids", lambda: [3, 1])
    assert ops._connection_keys() == [3, 1]


def test_connection_keys_all_disabled_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有連線資料但全部停用時不可退回 [None]（預設連線可能是已停用的那條）。"""
    monkeypatch.setattr(ops, "list_enabled_connection_ids", list)
    monkeypatch.setattr(ops, "_registered_connection_ids", lambda: [1, 2])
    assert ops._connection_keys() == []
    # list_connection_keys 對外部呼叫端維持 [None] 哨兵
    assert ops.list_connection_keys() == [None]


def test_connection_keys_no_registered_connections_returns_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "list_enabled_connection_ids", list)
    monkeypatch.setattr(ops, "_registered_connection_ids", list)
    assert ops._connection_keys() == [None]


def test_connection_keys_registered_check_failure_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """讀不到註冊清單不可退回預設連線（可能是已停用的那條）。"""

    def _database_down() -> list[int]:
        raise RuntimeError("database is down")

    monkeypatch.setattr(ops, "list_enabled_connection_ids", list)
    monkeypatch.setattr(ops, "_registered_connection_ids", _database_down)
    with pytest.raises(RuntimeError, match="database is down"):
        ops._connection_keys()


def test_gather_per_connection_no_enabled_connections_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "_connection_keys", list)
    with pytest.raises(ProxmoxError):
        ops._gather_per_connection(lambda _client: [], what="resources")


def test_gather_per_connection_all_fail_message_hides_underlying_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _down(_key: int) -> Any:
        raise RuntimeError(
            "TCP connection failed for pve1 (192.168.10.11), pve2 (192.168.10.12)"
        )

    monkeypatch.setattr(ops, "_connection_keys", lambda: [1, 2])
    monkeypatch.setattr(ops, "get_proxmox_api", _down)
    with pytest.raises(ProxmoxError) as exc_info:
        ops._gather_per_connection(lambda _client: [], what="resources")
    assert "192.168.10.11" not in exc_info.value.message
    assert "pve1" not in exc_info.value.message


def test_gather_per_connection_partial_failure_raises_when_strict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _api(key: int) -> Any:
        if key == 2:
            raise RuntimeError("connection refused at 192.168.10.12")
        return SimpleNamespace(cluster=SimpleNamespace(resources=SimpleNamespace()))

    monkeypatch.setattr(ops, "_connection_keys", lambda: [1, 2])
    monkeypatch.setattr(ops, "get_proxmox_api", _api)
    # 寬鬆模式：只回答得上來的連線
    assert ops._gather_per_connection(
        lambda _client: [{"vmid": 100}], what="resources"
    ) == [(1, [{"vmid": 100}])]
    # 嚴格模式：部分失敗不可看起來像完整結果，且訊息不洩漏細節
    with pytest.raises(ProxmoxError) as exc_info:
        ops._gather_per_connection(
            lambda _client: [{"vmid": 100}], what="resources", raise_on_partial=True
        )
    assert "192.168.10.12" not in exc_info.value.message


def test_remember_listed_vmids_skips_unparseable_entries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops._LastSeenVmids, "by_connection", {})

    ops._remember_listed_vmids(
        [(1, [{"vmid": 100}, {"vmid": "101"}, {"vmid": "x"}, {}, {"vmid": None}])]
    )

    assert ops._LastSeenVmids.by_connection == {1: frozenset({100, 101})}


def test_list_all_resources_by_vmid_skips_missing_vmid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ops,
        "list_all_resources",
        lambda **_kw: [{"vmid": "100", "node": "a"}, {"node": "b"}, {"vmid": 7}],
    )
    assert ops.list_all_resources_by_vmid() == {
        100: {"vmid": "100", "node": "a"},
        7: {"vmid": 7},
    }


def test_list_all_resources_by_vmid_excludes_duplicate_vmids(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """跨連線同號時不可任選一台：重複 VMID 排除並記 ERROR。"""
    monkeypatch.setattr(
        ops,
        "list_all_resources",
        lambda **_kw: [
            {"vmid": 120, "node": "pve-a"},
            {"vmid": 120, "node": "pve-b"},
            {"vmid": 121, "node": "pve-a"},
        ],
    )
    with caplog.at_level("ERROR", logger=ops.logger.name):
        result = ops.list_all_resources_by_vmid()
    assert result == {121: {"vmid": 121, "node": "pve-a"}}
    assert "120" in caplog.text


def test_list_all_resources_raises_on_partial_connection_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一條連線斷線時預設寬鬆只回其餘連線；require_complete=True 才拋錯。"""
    from tests.utils.pve_cluster import FakeClusterApi

    ops.invalidate_cluster_resources_cache()
    try:
        monkeypatch.setattr(ops, "_connection_keys", lambda: [1, 2])
        monkeypatch.setattr(
            ops,
            "get_proxmox_api",
            lambda key: FakeClusterApi(
                [{"vmid": 100, "node": "pve-a", "type": "qemu", "pool": "SkyLab"}]
            )
            if key == 1
            else (_ for _ in ()).throw(
                RuntimeError("down at 192.168.10.12")
            ),
        )
        monkeypatch.setattr(
            ops,
            "get_proxmox_settings",
            lambda _key: _settings(pool_name="SkyLab"),
        )
        # 寬鬆（預設）：仍回 A 的機器，並帶出沒答上的連線
        assert [r["vmid"] for r in ops.list_all_resources()] == [100]
        resources, unreachable = ops.list_all_resources_with_unreachable()
        assert [r["vmid"] for r in resources] == [100]
        assert unreachable == [2]
        # 嚴格：部分失敗不可看起來像完整結果，且訊息不洩漏細節
        with pytest.raises(ProxmoxError) as exc_info:
            ops.list_all_resources(require_complete=True)
        assert "192.168.10.12" not in exc_info.value.message
        # 寬鬆的 _pool_vms 仍只回答得上來的連線
        assert [r["vmid"] for r in ops._pool_vms(fresh=True)] == [100]
    finally:
        ops.invalidate_cluster_resources_cache()


def test_list_all_resources_by_vmid_with_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """by-vmid 版本同樣帶出沒答上的連線，供 TTL 區分斷線與真的不存在。"""
    from tests.utils.pve_cluster import FakeClusterApi

    ops.invalidate_cluster_resources_cache()
    try:
        monkeypatch.setattr(ops, "_connection_keys", lambda: [1, 2])
        monkeypatch.setattr(
            ops,
            "get_proxmox_api",
            lambda key: FakeClusterApi(
                [{"vmid": 100, "node": "pve-a", "type": "qemu", "pool": "SkyLab"}]
            )
            if key == 1
            else (_ for _ in ()).throw(RuntimeError("down")),
        )
        monkeypatch.setattr(
            ops, "get_proxmox_settings", lambda _key: _settings(pool_name="SkyLab")
        )
        by_vmid, unreachable = ops.list_all_resources_by_vmid_with_unreachable()
        assert set(by_vmid) == {100}
        assert unreachable == [2]
        # 預設寬鬆不拋錯；嚴格才拋
        assert set(ops.list_all_resources_by_vmid()) == {100}
        with pytest.raises(ProxmoxError):
            ops.list_all_resources_by_vmid(require_complete=True)
    finally:
        ops.invalidate_cluster_resources_cache()


def test_find_vm_template(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ops,
        "_raw_vms_by_connection",
        lambda **_: [
            (
                None,
                [
                    {"vmid": 9000, "template": 0, "pool": "SkyLab"},
                    {"vmid": 9001, "template": 1, "pool": "SkyLab"},
                ],
            )
        ],
    )
    monkeypatch.setattr(ops, "get_proxmox_settings", lambda _key: _settings())

    assert ops.find_vm_template(9001)["vmid"] == 9001
    with pytest.raises(NotFoundError):
        ops.find_vm_template(9000)


def test_find_vm_template_uses_node_for_platform_templates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """登錄節點查不到歸屬連線時，平台範本仍以節點名稱認出另一條連線的母機。"""
    monkeypatch.setattr(
        ops,
        "_raw_vms_by_connection",
        lambda **_: [
            (
                1,
                [
                    {
                        "vmid": 105,
                        "node": "pve-a",
                        "template": 0,
                        "name": "someone-else",
                        "pool": "SkyLab",
                    }
                ],
            ),
            (
                2,
                [
                    {
                        "vmid": 105,
                        "node": "pve-b",
                        "template": 0,
                        "name": "platform-template",
                        "pool": "SkyLab",
                    }
                ],
            ),
        ],
    )
    monkeypatch.setattr(ops, "get_proxmox_settings", lambda _key: _settings())
    monkeypatch.setattr(ops, "_platform_template_nodes", lambda **_: {105: {"pve-b"}})
    monkeypatch.setattr(ops, "list_enabled_connection_ids", lambda: [1, 2])
    # 登錄節點查不到歸屬連線：平台範本的連線集合只有 None，退回節點名稱比對
    monkeypatch.setattr(ops, "get_connection_id_for_node", lambda _node: None)

    found = ops.find_vm_template(105)
    assert found["node"] == "pve-b"
    assert found["name"] == "platform-template"


def test_find_vm_template_recognizes_template_moved_within_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """平台範本登錄在 pve1，母機已搬到同一條連線的 pve2，仍要認得。"""
    monkeypatch.setattr(
        ops,
        "_raw_vms_by_connection",
        lambda **_: [
            (
                1,
                [
                    {
                        "vmid": 105,
                        "node": "pve2",
                        "template": 0,
                        "name": "platform-template",
                        "pool": "SkyLab",
                    }
                ],
            )
        ],
    )
    monkeypatch.setattr(ops, "get_proxmox_settings", lambda _key: _settings())
    monkeypatch.setattr(ops, "_platform_template_nodes", lambda **_: {105: {"pve1"}})
    monkeypatch.setattr(
        ops, "get_connection_id_for_node", lambda node: {"pve1": 1, "pve2": 1}[node]
    )

    found = ops.find_vm_template(105)
    assert found["node"] == "pve2"
    assert found["name"] == "platform-template"


def test_get_vm_templates_lists_template_moved_within_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """母機搬到同一條連線的另一台節點後，範本清單仍要列得出來。"""
    monkeypatch.setattr(
        ops,
        "_raw_vms_by_connection",
        lambda **_: [
            (
                1,
                [
                    {
                        "vmid": 105,
                        "node": "pve2",
                        "template": 0,
                        "name": "platform-template",
                        "pool": "SkyLab",
                    }
                ],
            )
        ],
    )
    monkeypatch.setattr(ops, "get_proxmox_settings", lambda _key: _settings())
    monkeypatch.setattr(ops, "_platform_template_nodes", lambda **_: {105: {"pve1"}})
    monkeypatch.setattr(
        ops, "get_connection_id_for_node", lambda node: {"pve1": 1, "pve2": 1}[node]
    )

    templates = ops.get_vm_templates()
    assert [(vm["vmid"], vm["node"]) for vm in templates] == [(105, "pve2")]


def test_platform_template_same_vmid_on_other_connection_is_not_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """另一條連線上同號的一般 VM 不是範本，範本清單與查找只認範本那條連線。"""
    monkeypatch.setattr(
        ops,
        "_raw_vms_by_connection",
        lambda **_: [
            (
                1,
                [
                    {
                        "vmid": 105,
                        "node": "pve1",
                        "template": 0,
                        "name": "platform-template",
                        "pool": "SkyLab",
                    }
                ],
            ),
            (
                2,
                [
                    {
                        "vmid": 105,
                        "node": "pve3",
                        "template": 0,
                        "name": "someone-else",
                        "pool": "SkyLab",
                    }
                ],
            ),
        ],
    )
    monkeypatch.setattr(ops, "get_proxmox_settings", lambda _key: _settings())
    monkeypatch.setattr(ops, "_platform_template_nodes", lambda **_: {105: {"pve1"}})
    monkeypatch.setattr(
        ops, "get_connection_id_for_node", lambda node: {"pve1": 1, "pve3": 2}[node]
    )

    found = ops.find_vm_template(105)
    assert found["node"] == "pve1"
    assert found["name"] == "platform-template"

    templates = ops.get_vm_templates()
    assert [(vm["vmid"], vm["node"]) for vm in templates] == [(105, "pve1")]


@pytest.mark.parametrize("enabled_ids", [[1, 2], [1]])
def test_platform_template_on_unreachable_other_connection_is_not_template(
    monkeypatch: pytest.MonkeyPatch, enabled_ids: list[int]
) -> None:
    """範本登錄在連線 2 的 b1，但連線 2 答不上來或已停用時，連線 1 上
    同號的一般 VM 不是範本：歸屬連線已知且不符時，不可用單連線退路放行。"""
    from tests.utils.pve_cluster import FakeClusterApi

    monkeypatch.setattr(
        ops, "list_enabled_connection_ids", lambda: list(enabled_ids)
    )
    monkeypatch.setattr(ops, "_platform_template_nodes", lambda **_: {105: {"b1"}})
    monkeypatch.setattr(
        ops,
        "get_connection_id_for_node",
        lambda node: {"a1": 1, "b1": 2}[node],
    )
    monkeypatch.setattr(ops, "get_proxmox_settings", lambda _key: _settings())

    def _api(key: int) -> FakeClusterApi:
        if key == 1:
            return FakeClusterApi(
                [
                    {
                        "vmid": 105,
                        "node": "a1",
                        "template": 0,
                        "name": "someone-else",
                        "pool": "SkyLab",
                    }
                ]
            )
        raise RuntimeError("connection refused")

    monkeypatch.setattr(ops, "get_proxmox_api", _api)

    ops.invalidate_cluster_resources_cache()
    try:
        with pytest.raises(NotFoundError):
            ops.find_vm_template(105)
        ops.invalidate_cluster_resources_cache()
        assert ops.get_vm_templates() == []
    finally:
        ops.invalidate_cluster_resources_cache()


def test_find_vm_template_single_connection_fallback_when_owner_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只有一條連線、登錄節點查不到歸屬時，節點名稱不同仍視為相符。"""
    monkeypatch.setattr(
        ops,
        "_raw_vms_by_connection",
        lambda **_: [
            (
                1,
                [
                    {
                        "vmid": 105,
                        "node": "pve-moved",
                        "template": 0,
                        "name": "platform-template",
                        "pool": "SkyLab",
                    }
                ],
            )
        ],
    )
    monkeypatch.setattr(ops, "get_proxmox_settings", lambda _key: _settings())
    monkeypatch.setattr(
        ops, "_platform_template_nodes", lambda **_: {105: {"pve-registered"}}
    )
    monkeypatch.setattr(ops, "list_enabled_connection_ids", lambda: [1])
    monkeypatch.setattr(ops, "get_connection_id_for_node", lambda _node: None)

    found = ops.find_vm_template(105)
    assert found["node"] == "pve-moved"
    assert found["name"] == "platform-template"


def test_find_vm_template_refuses_duplicate_template_vmids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ops,
        "_raw_vms_by_connection",
        lambda **_: [
            (1, [{"vmid": 105, "node": "pve-a", "template": 1, "pool": "SkyLab"}]),
            (2, [{"vmid": 105, "node": "pve-b", "template": 1, "pool": "SkyLab"}]),
        ],
    )
    monkeypatch.setattr(ops, "get_proxmox_settings", lambda _key: _settings())

    with pytest.raises(ProxmoxError):
        ops.find_vm_template(105)


def test_get_vm_templates_uses_node_and_excludes_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ops,
        "_raw_vms_by_connection",
        lambda **_: [
            (
                1,
                [
                    {"vmid": 105, "node": "pve-a", "template": 0, "pool": "SkyLab"},
                    {"vmid": 106, "node": "pve-a", "template": 1, "pool": "SkyLab"},
                    {"vmid": 107, "node": "pve-a", "template": 1, "pool": "SkyLab"},
                ],
            ),
            (
                2,
                [
                    {"vmid": 105, "node": "pve-b", "template": 0, "pool": "SkyLab"},
                    {"vmid": 106, "node": "pve-b", "template": 1, "pool": "SkyLab"},
                ],
            ),
        ],
    )
    monkeypatch.setattr(ops, "get_proxmox_settings", lambda _key: _settings())
    monkeypatch.setattr(ops, "_platform_template_nodes", lambda **_: {105: {"pve-b"}})
    monkeypatch.setattr(ops, "list_enabled_connection_ids", lambda: [1, 2])
    # 登錄節點查不到歸屬連線：105 以節點名稱認出 pve-b 那筆
    monkeypatch.setattr(ops, "get_connection_id_for_node", lambda _node: None)

    templates = ops.get_vm_templates()
    # 105 的一般 VM 不算範本；106 出現兩個範本母機，無法分辨所以排除
    assert [(vm["vmid"], vm["node"]) for vm in templates] == [
        (107, "pve-a"),
        (105, "pve-b"),
    ]


def test_platform_template_vmids_reads_ready_and_updating_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # conftest 預設把 _platform_template_nodes 換成空的；測本身時換回原函式
    monkeypatch.setattr(ops, "_platform_template_nodes", _real_platform_template_nodes)
    from sqlalchemy.pool import StaticPool

    from app.models import VMTemplate, VMTemplateStatus

    engine = sqlmodel.create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    sqlmodel.SQLModel.metadata.create_all(engine)
    with sqlmodel.Session(engine) as session:
        for vmid, status in [
            (901, VMTemplateStatus.ready),
            (902, VMTemplateStatus.updating),
            (903, VMTemplateStatus.creating),
            (904, VMTemplateStatus.failed),
            (905, VMTemplateStatus.deleted),
        ]:
            session.add(
                VMTemplate(
                    pve_vmid=vmid,
                    name=f"tpl-{vmid}",
                    node="pve1",
                    resource_type="lxc",
                    status=status,
                )
            )
        session.commit()

    # creating 的母機還是使用者的機器、failed／deleted 已不是範本
    assert _real_platform_template_vmids(db_engine=engine) == {901, 902}
    assert _real_platform_template_nodes(db_engine=engine) == {
        901: {"pve1"},
        902: {"pve1"},
    }


# ---------------------------------------------------------------------------
# node picking
# ---------------------------------------------------------------------------


def test_get_available_nodes_falls_back_to_all_when_none_online(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "admin_disabled_node_names", set)
    monkeypatch.setattr(
        ops, "list_nodes", lambda: [{"name": "pve1"}, {"node": "pve2", "status": "?"}]
    )
    assert len(ops.get_available_nodes()) == 2


def test_default_node_candidates_dedupe_and_skip_broken_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    defaults: dict[int, Any] = {1: "pve1", 3: "pve1", 4: None, 5: "pve5"}

    def _settings_for(key: int) -> ProxmoxSettings:
        if key == 2:
            raise RuntimeError("password decrypt failed")
        return _settings(default_node=defaults[key])

    monkeypatch.setattr(ops, "_connection_keys", lambda: [1, 2, 3, 4, 5])
    monkeypatch.setattr(ops, "get_proxmox_settings", _settings_for)

    assert ops._default_node_candidates() == ["pve1", "pve5"]


def test_pick_target_node_without_nodes_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops, "get_available_nodes", list)
    with pytest.raises(ProxmoxError, match="No Proxmox nodes"):
        ops.pick_target_node()


def test_pick_target_node_uses_default_then_first_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ops, "get_available_nodes", lambda: [{"node": "pve1"}, {"node": "pve2"}]
    )
    monkeypatch.setattr(ops, "_default_node_candidates", lambda: ["pve2"])
    assert ops.pick_target_node() == "pve2"

    monkeypatch.setattr(ops, "_default_node_candidates", lambda: ["gone"])
    assert ops.pick_target_node() == "pve1"

    monkeypatch.setattr(ops, "_default_node_candidates", list)
    assert ops.pick_target_node() == "pve1"


def test_pick_target_node_rejects_nameless_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "get_available_nodes", lambda: [{"status": "online"}])
    monkeypatch.setattr(ops, "_default_node_candidates", list)
    with pytest.raises(ProxmoxError, match="No usable Proxmox node name"):
        ops.pick_target_node()


# ---------------------------------------------------------------------------
# storage selection
# ---------------------------------------------------------------------------


def test_list_node_storages(api: MagicMock) -> None:
    api.nodes.return_value.storage.get.return_value = [{"storage": "local"}]
    assert ops.list_node_storages("pve1") == [{"storage": "local"}]
    api.nodes.assert_called_with("pve1")


def test_storage_flag_helpers() -> None:
    assert ops._storage_is_enabled({"enabled": 1}) is True
    assert ops._storage_is_enabled({"enabled": "0"}) is False
    assert ops._storage_is_enabled({"disable": 1}) is False
    assert ops._storage_is_enabled({}) is True
    assert ops._storage_is_active({"active": 0}) is False
    assert ops._storage_is_active({"status": "disabled"}) is False
    assert ops._storage_is_active({"status": "available"}) is True
    assert ops._storage_supports_content({}, "images") is True
    assert ops._storage_supports_content({"content": "iso, images"}, "images") is True
    assert ops._storage_supports_content({"content": "rootdir"}, "images") is False


_STORAGES = [
    {"storage": "local", "content": "iso,vztmpl", "enabled": 1, "active": 1},
    {"storage": "ssd", "content": "images,rootdir", "enabled": 1, "active": 1},
    {"storage": "nas", "content": "images", "enabled": 0, "active": 1},
]


def test_resolve_target_storage_keeps_requested_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "list_node_storages", lambda _n: _STORAGES)
    assert ops.resolve_target_storage("pve1", "ssd", required_content="images") == "ssd"


def test_resolve_target_storage_falls_back_to_first_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "list_node_storages", lambda _n: _STORAGES)
    # 沒有受管儲存紀錄（未受管部署）：退回 PVE 清單第一個相容的
    monkeypatch.setattr(ops, "_managed_enabled_storage_names", lambda _n: None)
    assert (
        ops.resolve_target_storage("pve1", "nas", required_content="rootdir") == "ssd"
    )
    assert ops.resolve_target_storage("pve1", None, required_content="images") == "ssd"


def test_resolve_target_storage_without_usable_storage_reports_what_was_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "list_node_storages", lambda _n: [{"content": "images"}])
    with pytest.raises(
        BadRequestError, match="Requested storage: None.*Node storages: none"
    ):
        ops.resolve_target_storage("pve1", None, required_content="images")
    with pytest.raises(BadRequestError, match="Requested storage: 'missing'"):
        ops.resolve_target_storage("pve1", "missing", required_content="images")


_MANAGED_STORAGES = [
    # PVE 自己的 enabled/active 都好，但受管紀錄停用 local-lvm
    {"storage": "local-lvm", "content": "images,rootdir", "enabled": 1, "active": 1},
    {"storage": "ceph-vm", "content": "images,rootdir", "enabled": 1, "active": 1},
    {"storage": "ssd", "content": "images,rootdir", "enabled": 1, "active": 1},
]


def test_resolve_target_storage_fallback_skips_managed_disabled_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """指定儲存區離線時退回不可用 PVE 清單第一個（受管停用的 local-lvm）。"""
    monkeypatch.setattr(ops, "list_node_storages", lambda _n: _MANAGED_STORAGES)
    monkeypatch.setattr(
        ops, "_managed_enabled_storage_names", lambda _n: {"ceph-vm", "ssd"}
    )
    # ceph-vm 在 PVE 清單裡是可用的，但指定的是離線的 other；退回要跳過 local-lvm
    assert (
        ops.resolve_target_storage("pve1", "other", required_content="images")
        == "ceph-vm"
    )


def test_resolve_target_storage_fails_when_only_managed_disabled_storage_fits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "list_node_storages", lambda _n: _MANAGED_STORAGES)
    # 受管紀錄存在但沒有任何啟用的儲存區：不可退回 local-lvm
    monkeypatch.setattr(ops, "_managed_enabled_storage_names", lambda _n: set())
    with pytest.raises(BadRequestError):
        ops.resolve_target_storage("pve1", "other", required_content="images")


def test_managed_enabled_storage_names_reads_db_records() -> None:
    import sqlmodel
    from sqlalchemy.pool import StaticPool

    from app.models import ProxmoxStorage

    engine = sqlmodel.create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    sqlmodel.SQLModel.metadata.create_all(engine)
    with sqlmodel.Session(engine) as session:
        session.add_all(
            [
                ProxmoxStorage(
                    node_name="pve1",
                    storage="ceph-vm",
                    enabled=True,
                    active=True,
                ),
                ProxmoxStorage(
                    node_name="pve1",
                    storage="local-lvm",
                    enabled=False,
                    active=True,
                ),
                ProxmoxStorage(
                    node_name="pve1",
                    storage="old",
                    enabled=True,
                    active=False,
                ),
            ]
        )
        session.commit()

    assert ops._managed_enabled_storage_names("pve1", db_engine=engine) == {
        "ceph-vm"
    }
    assert ops._managed_enabled_storage_names("pve2", db_engine=engine) is None


# ---------------------------------------------------------------------------
# config / storage content / simple resource calls
# ---------------------------------------------------------------------------


def test_get_config_pending_and_current(api: MagicMock) -> None:
    config = api.nodes.return_value.qemu.return_value.config
    config.get.side_effect = lambda **kw: {"current": kw.get("current")}

    assert ops.get_config("pve1", 100, "qemu") == {"current": None}
    assert ops.get_config("pve1", 100, "qemu", current=True) == {"current": 1}


def test_list_storage_content_with_and_without_filter(api: MagicMock) -> None:
    content = api.nodes.return_value.storage.return_value.content
    content.get.side_effect = lambda **kw: [kw] if kw else None

    assert ops.list_storage_content("pve1", "local", "iso") == [{"content": "iso"}]
    assert ops.list_storage_content("pve1", "local") == []


def test_list_iso_images(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ops, "get_proxmox_settings_for_node", lambda _n: _settings(iso_storage="")
    )
    assert ops.list_iso_images("pve1") == []

    monkeypatch.setattr(
        ops, "get_proxmox_settings_for_node", lambda _n: _settings(iso_storage="iso")
    )
    monkeypatch.setattr(
        ops,
        "list_storage_content",
        lambda node, storage, content: [
            {"volid": "iso:iso/a.iso", "content": "iso"},
            {"volid": "iso:iso/b.iso"},
            {"volid": "iso:vztmpl/c.tar", "content": "vztmpl"},
        ],
    )
    assert [i["volid"] for i in ops.list_iso_images("pve1")] == [
        "iso:iso/a.iso",
        "iso:iso/b.iso",
    ]


def test_resize_snapshots_rrd_and_tickets(api: MagicMock, waits: list) -> None:
    node = api.nodes.return_value
    qemu = node.qemu.return_value
    qemu.resize.put.return_value = "UPID:resize"
    qemu.snapshot.get.return_value = [{"name": "s1"}]
    qemu.rrddata.get.return_value = [{"cpu": 0.1}]
    node.rrddata.get.return_value = [{"loadavg": 1}]
    node.lxc.return_value.termproxy.post.return_value = {"port": 5900}

    ops.resize_disk("pve1", 100, "qemu", "scsi0", "+5G")
    qemu.resize.put.assert_called_once_with(disk="scsi0", size="+5G")
    assert waits == [("pve1", "UPID:resize", {})]
    assert ops.list_snapshots("pve1", 100, "qemu") == [{"name": "s1"}]
    assert ops.get_rrd_data("pve1", 100, "qemu", "hour") == [{"cpu": 0.1}]
    assert ops.get_node_rrd_data("pve1", "day") == [{"loadavg": 1}]
    node.rrddata.get.assert_called_with(timeframe="day")
    assert ops.get_terminal_ticket("pve1", 101) == {"port": 5900}


def test_delete_resource_waits_and_invalidates(
    api: MagicMock, waits: list, invalidations: list
) -> None:
    api.nodes.return_value.lxc.return_value.delete.return_value = "UPID:del"

    assert ops.delete_resource("pve1", 101, "lxc", purge=1) == "UPID:del"
    api.nodes.return_value.lxc.return_value.delete.assert_called_once_with(purge=1)
    assert waits == [("pve1", "UPID:del", {})]
    assert invalidations == [1]


# ---------------------------------------------------------------------------
# get_ip_address
# ---------------------------------------------------------------------------


def test_get_ip_address_lxc_skips_unusable_interfaces(api: MagicMock) -> None:
    api.nodes.return_value.lxc.return_value.interfaces.get.return_value = [
        {"name": "lo", "inet": "127.0.0.1/8"},
        {"name": "eth9"},
        {"name": "eth1", "inet": "169.254.0.5/16"},
        {"name": "eth0", "inet": "10.0.0.5/24"},
    ]
    assert ops.get_ip_address("pve1", 101, "lxc") == "10.0.0.5"


def _agent_get(api: MagicMock) -> MagicMock:
    return api.nodes.return_value.qemu.return_value.return_value.return_value.get


def test_get_ip_address_qemu_reads_guest_agent(api: MagicMock) -> None:
    _agent_get(api).return_value = {
        "result": [
            {"name": "lo", "ip-addresses": [{"ip-address-type": "ipv4"}]},
            {"name": "eth1"},
            {
                "name": "eth0",
                "ip-addresses": [
                    {"ip-address-type": "ipv6", "ip-address": "fe80::1"},
                    {"ip-address-type": "ipv4", "ip-address": "169.254.3.3"},
                    {"ip-address-type": "ipv4", "ip-address": "192.168.1.20"},
                ],
            },
        ]
    }
    assert ops.get_ip_address("pve1", 100, "qemu") == "192.168.1.20"
    api.nodes.return_value.qemu.return_value.assert_called_with("agent")


def test_get_ip_address_qemu_without_result_or_on_error(api: MagicMock) -> None:
    from proxmoxer.core import ResourceException

    _agent_get(api).return_value = {}
    assert ops.get_ip_address("pve1", 100, "qemu") is None

    # PVE 以錯誤回應表示 agent 沒在跑，proxmoxer 包成 ResourceException，
    # 不是泛用的 RuntimeError；這種情況才回 None。
    _agent_get(api).side_effect = ResourceException(
        500, "Internal Server Error", "QEMU guest agent is not running"
    )
    assert ops.get_ip_address("pve1", 100, "qemu") is None

    # 沒啟用 guest agent：PVE 回 500「No QEMU guest agent configured」，
    # 這種 VM 每次查 IP 都不該記 ERROR 並拋錯，重試也不會好。
    _agent_get(api).side_effect = ResourceException(
        500, "No QEMU guest agent configured", ""
    )
    assert ops.get_ip_address("pve1", 100, "qemu") is None


def test_get_ip_address_propagates_connection_errors_and_logs_error(
    api: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    """連不上 PVE 不可當成「機器沒有 IP」：要記 ERROR 並往上拋。"""
    import requests

    _agent_get(api).side_effect = requests.exceptions.ConnectionError(
        "HTTPSConnectionPool(host='pve1'): Max retries exceeded"
    )
    with caplog.at_level("ERROR", logger=ops.logger.name):
        with pytest.raises(requests.exceptions.ConnectionError):
            ops.get_ip_address("pve1", 100, "qemu")
    assert "Failed to get IP for VMID 100 on pve1" in caplog.text


def test_get_ip_address_propagates_upstream_errors(api: MagicMock) -> None:
    """權限不足、PVE 錯誤與回傳格式異常不可被當成「沒有 IP」吞掉。"""
    from proxmoxer.core import ResourceException

    _agent_get(api).side_effect = ResourceException(
        403, "Forbidden", "Permission denied"
    )
    with pytest.raises(ResourceException):
        ops.get_ip_address("pve1", 100, "qemu")

    _agent_get(api).side_effect = ResourceException(
        500, "Internal Server Error", "backend exploded"
    )
    with pytest.raises(ResourceException):
        ops.get_ip_address("pve1", 100, "qemu")

    _agent_get(api).side_effect = None
    _agent_get(api).return_value = {"result": ["not-a-dict"]}
    with pytest.raises(AttributeError):
        ops.get_ip_address("pve1", 100, "qemu")

    _agent_get(api).return_value = {
        "result": [
            {"name": "eth0", "ip-addresses": [{"ip-address-type": "ipv4"}]}
        ]
    }
    # ip-address 缺預設值時取 ""，_is_usable_ipv4 回 False，不可誤報錯誤
    assert ops.get_ip_address("pve1", 100, "qemu") is None


# ---------------------------------------------------------------------------
# get_current_specs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("resource_type", "config", "expected"),
    [
        (
            "qemu",
            {"cores": 4, "memory": 4096, "scsi0": "local-lvm:vm-100-disk-0,size=32G"},
            {"cpu": 4, "memory": 4096, "disk": 32},
        ),
        (
            "qemu",
            {"cores": 2, "memory": 2048, "scsi0": "local:vm-100-disk-0,size=512M"},
            {"cpu": 2, "memory": 2048, "disk": 1},
        ),
        # M 進位成 GB、T 乘 1024：PVE 以能整除的最大單位輸出 size
        (
            "qemu",
            {"cores": 2, "memory": 2048, "scsi0": "local:vm-100-disk-0,size=3584M"},
            {"cpu": 2, "memory": 2048, "disk": 4},
        ),
        (
            "qemu",
            {"cores": 2, "memory": 2048, "scsi0": "local:vm-100-disk-0,size=1T"},
            {"cpu": 2, "memory": 2048, "disk": 1024},
        ),
        (
            "qemu",
            {"cores": 2, "memory": 2048, "scsi0": "local:vm-100-disk-0,size=2T"},
            {"cpu": 2, "memory": 2048, "disk": 2048},
        ),
        (
            "qemu",
            {"cores": 2, "memory": 2048, "scsi0": "local:vm-100-disk-0,size=abc"},
            {"cpu": 2, "memory": 2048, "disk": None},
        ),
        # 帶小數的容量一樣要換算並進位成整數 GB
        (
            "qemu",
            {"cores": 2, "memory": 2048, "scsi0": "local:vm-100-disk-0,size=1.5G"},
            {"cpu": 2, "memory": 2048, "disk": 2},
        ),
        (
            "qemu",
            {"cores": 2, "memory": 2048, "scsi0": "local:vm-100-disk-0,size=1536M"},
            {"cpu": 2, "memory": 2048, "disk": 2},
        ),
        # QEMU 的 cores 是每個 socket 的核心數，總數要乘上 sockets
        (
            "qemu",
            {
                "cores": 2,
                "sockets": 2,
                "memory": 4096,
                "scsi0": "local-lvm:vm-100-disk-0,size=32G",
            },
            {"cpu": 4, "memory": 4096, "disk": 32},
        ),
        (
            "qemu",
            {"cores": "3", "sockets": "2", "memory": 4096},
            {"cpu": 6, "memory": 4096, "disk": None},
        ),
        ("qemu", {"cores": 1}, {"cpu": 1, "memory": None, "disk": None}),
        # 開機磁碟不是 scsi0：Windows 沒裝 VirtIO 驅動時常見 sata0／ide0
        (
            "qemu",
            {
                "cores": 2,
                "memory": 4096,
                "sata0": "local-lvm:vm-100-disk-0,size=60G",
                "ide2": "local:iso/virtio-win.iso,media=cdrom",
            },
            {"cpu": 2, "memory": 4096, "disk": 60},
        ),
        # bootdisk 指到別顆時以它為準，不是看到 scsi0 就拿
        (
            "qemu",
            {
                "cores": 2,
                "memory": 4096,
                "bootdisk": "virtio0",
                "scsi0": "local-lvm:vm-100-disk-1,size=100G",
                "virtio0": "local-lvm:vm-100-disk-0,size=40G",
            },
            {"cpu": 2, "memory": 4096, "disk": 40},
        ),
        # LXC 設定用 cores 表示核心數（cpus 只出現在狀態輸出），真實形狀
        # 還帶 memory、swap 與 rootfs。
        (
            "lxc",
            {
                "cores": 2,
                "memory": 1024,
                "swap": 512,
                "rootfs": "local-lvm:subvol-101,size=8G",
            },
            {"cpu": 2, "memory": 1024, "disk": 8},
        ),
        (
            "lxc",
            {"cores": 1, "rootfs": "local-lvm:subvol-101,size=900M"},
            {"cpu": 1, "memory": None, "disk": 1},
        ),
        (
            "lxc",
            {"cores": 1, "rootfs": "local-lvm:subvol-101,size=2252M"},
            {"cpu": 1, "memory": None, "disk": 3},
        ),
        (
            "lxc",
            {"cores": 1, "rootfs": "local-lvm:subvol-101,size=1.5T"},
            {"cpu": 1, "memory": None, "disk": 1536},
        ),
        # 真實容器設定沒有 cpus；這裡只確認舊資料帶 cpus 時仍讀得到。
        (
            "lxc",
            {"cpus": 3, "rootfs": "local-lvm:subvol-101,size=8G"},
            {"cpu": 3, "memory": None, "disk": 8},
        ),
        ("lxc", {}, {"cpu": None, "memory": None, "disk": None}),
    ],
)
def test_get_current_specs_reads_effective_config(
    monkeypatch: pytest.MonkeyPatch,
    resource_type: str,
    config: dict,
    expected: dict,
) -> None:
    seen: dict[str, Any] = {}

    def _get_config(node: str, vmid: int, rtype: str, *, current: bool) -> dict:
        seen["current"] = current
        return config

    monkeypatch.setattr(ops, "get_config", _get_config)

    assert ops.get_current_specs("pve1", 100, resource_type) == expected  # type: ignore[arg-type]
    assert seen["current"] is True


# ---------------------------------------------------------------------------
# main disk（平台管理大小的那顆磁碟）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("resource_type", "config", "expected"),
    [
        (
            "qemu",
            {"scsi0": "local-lvm:vm-100-disk-0,size=32G"},
            ("scsi0", "local-lvm:vm-100-disk-0,size=32G"),
        ),
        (
            "qemu",
            {
                "ide0": "local-lvm:vm-100-disk-0,size=60G",
                "ide2": "local:iso/virtio-win.iso,media=cdrom",
            },
            ("ide0", "local-lvm:vm-100-disk-0,size=60G"),
        ),
        (
            "qemu",
            {
                "bootdisk": "sata1",
                "scsi0": "local-lvm:vm-100-disk-1,size=100G",
                "sata1": "ceph-vm:vm-100-disk-0,size=40G",
            },
            ("sata1", "ceph-vm:vm-100-disk-0,size=40G"),
        ),
        ("qemu", {"cores": 2, "net0": "virtio=AA:BB"}, None),
        (
            "lxc",
            {"rootfs": "local-lvm:subvol-101,size=8G"},
            ("rootfs", "local-lvm:subvol-101,size=8G"),
        ),
        ("lxc", {"cores": 1}, None),
    ],
)
def test_main_disk_is_the_boot_disk_for_vm_and_rootfs_for_container(
    resource_type: str, config: dict, expected: tuple[str, str] | None
) -> None:
    assert ops.main_disk(config, resource_type) == expected  # type: ignore[arg-type]


def test_qemu_boot_disk_prefers_boot_order_over_fixed_order() -> None:
    """boot: order=sata0 時開機碟是 sata0，不可因 scsi0 排在固定順序前面就誤認。"""
    config = {
        "boot": "order=sata0;scsi0;net0",
        "scsi0": "local-lvm:vm-100-disk-1,size=100G",
        "sata0": "local-lvm:vm-100-disk-0,size=60G",
    }
    assert ops.qemu_boot_disk(config) == (
        "sata0",
        "local-lvm:vm-100-disk-0,size=60G",
    )
    assert ops.main_disk(config, "qemu") == ops.qemu_boot_disk(config)


def test_qemu_boot_disk_skips_cdrom_and_cloudinit_in_boot_order() -> None:
    config = {
        "boot": "order=ide2;net0;ide1;sata0",
        "ide2": "local:iso/win.iso,media=cdrom",
        "ide1": "local:cloudinit:vm-100-userdata,format=raw",
        "sata0": "local-lvm:vm-100-disk-0,size=60G",
        "scsi0": "local-lvm:vm-100-disk-1,size=100G",
    }
    assert ops.qemu_boot_disk(config)[0] == "sata0"


def test_qemu_boot_disk_falls_back_to_bootdisk_then_fixed_order() -> None:
    assert ops.qemu_boot_disk(
        {
            "bootdisk": "virtio0",
            "scsi0": "local-lvm:vm-100-disk-1,size=100G",
            "virtio0": "local-lvm:vm-100-disk-0,size=40G",
        }
    )[0] == "virtio0"
    # 沒有 boot 與 bootdisk 時，固定順序要略過光碟槽
    assert ops.qemu_boot_disk(
        {
            "scsi0": "local:iso/win.iso,media=cdrom",
            "virtio0": "local-lvm:vm-100-disk-0,size=40G",
        }
    )[0] == "virtio0"
    assert ops.qemu_boot_disk({"scsi0": "local:iso/win.iso,media=cdrom"}) is None


def test_main_disk_key_reads_the_effective_vm_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def _get_config(node: str, vmid: int, rtype: str, *, current: bool) -> dict:
        seen.update(node=node, vmid=vmid, rtype=rtype, current=current)
        return {
            "sata0": "local-lvm:vm-100-disk-0,size=60G",
            "ide2": "local:iso/virtio-win.iso,media=cdrom",
        }

    monkeypatch.setattr(ops, "get_config", _get_config)

    assert ops.main_disk_key("pve1", 100, "qemu") == "sata0"
    assert seen == {"node": "pve1", "vmid": 100, "rtype": "qemu", "current": True}


def test_main_disk_key_is_none_when_vm_has_no_boot_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "get_config", lambda *_a, **_k: {"cores": 2})

    assert ops.main_disk_key("pve1", 100, "qemu") is None


def test_main_disk_key_for_container_is_rootfs_without_asking_pve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _must_not_be_called(*_a: Any, **_k: Any) -> dict:
        raise AssertionError("container main disk is always rootfs")

    monkeypatch.setattr(ops, "get_config", _must_not_be_called)

    assert ops.main_disk_key("pve1", 101, "lxc") == "rootfs"


def test_update_config_normalizes_sockets_when_setting_qemu_cores(
    api: MagicMock,
) -> None:
    """平台的 cores 是總數，寫 QEMU 時要把 sockets 固定成 1。"""
    ops.update_config("pve1", 100, "qemu", cores=4, memory=4096)
    config_put = api.nodes.return_value.qemu.return_value.config.put
    config_put.assert_called_once_with(cores=4, memory=4096, sockets=1)


def test_update_config_keeps_explicit_sockets_and_skips_lxc(
    api: MagicMock,
) -> None:
    ops.update_config("pve1", 100, "qemu", cores=2, sockets=2)
    api.nodes.return_value.qemu.return_value.config.put.assert_called_once_with(
        cores=2, sockets=2
    )

    ops.update_config("pve1", 101, "lxc", cores=2)
    api.nodes.return_value.lxc.return_value.config.put.assert_called_once_with(
        cores=2
    )


# ---------------------------------------------------------------------------
# create / clone / template
# ---------------------------------------------------------------------------


def test_create_lxc_waits_and_invalidates(
    api: MagicMock, waits: list, invalidations: list
) -> None:
    api.nodes.return_value.lxc.create.return_value = "UPID:create"

    assert ops.create_lxc("pve1", vmid=101, hostname="c1") == "UPID:create"
    api.nodes.return_value.lxc.create.assert_called_once_with(vmid=101, hostname="c1")
    assert waits == [("pve1", "UPID:create", {})]
    assert invalidations == [1]


def test_clone_source_lock_without_postgres_uses_process_lock() -> None:
    engine = sqlmodel.create_engine("sqlite://")
    with _real_clone_source_lock(213, db_engine=engine):
        assert ops._clone_source_thread_lock.locked()
    assert not ops._clone_source_thread_lock.locked()


def test_clone_source_lock_frees_its_connection_between_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排隊可能要好幾個小時，不能一直佔著資料庫連線（也就不能在資料庫裡等鎖）。"""
    open_connections: list[object] = []
    statements: list[str] = []
    answers = iter([False, False, True])

    class _Connection:
        def __enter__(self) -> _Connection:
            open_connections.append(self)
            return self

        def __exit__(self, *_exc: object) -> None:
            open_connections.remove(self)

        def execute(self, statement: object, params: dict) -> SimpleNamespace:
            statements.append(str(statement))
            assert params == {"namespace": ops._CLONE_SOURCE_LOCK_NAMESPACE, "vmid": 213}
            answer = next(answers)
            return SimpleNamespace(scalar=lambda: answer)

        def rollback(self) -> None:
            pass

    held_while_waiting: list[int] = []
    monkeypatch.setattr(
        ops.time, "sleep", lambda _s: held_while_waiting.append(len(open_connections))
    )
    engine = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"), connect=_Connection
    )
    with _real_clone_source_lock(213, db_engine=engine):
        # 複製期間鎖要一直在：它跟著這條連線的交易
        assert len(open_connections) == 1
    assert held_while_waiting == [0, 0]
    assert open_connections == []
    assert all("pg_try_advisory_xact_lock" in statement for statement in statements)


def test_clone_source_lock_takes_xact_advisory_lock_and_rolls_back_after_exit() -> None:
    """PostgreSQL 上要取交易層級的 advisory lock，離開時才 rollback 釋放。"""

    class _LockConnection:
        def __init__(self) -> None:
            self.executed: list[tuple[str, dict]] = []
            self.rollbacks = 0

        def __enter__(self) -> _LockConnection:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def execute(self, statement: Any, params: dict) -> SimpleNamespace:
            self.executed.append((str(statement), params))
            return SimpleNamespace(scalar=lambda: True)

        def rollback(self) -> None:
            self.rollbacks += 1

    connection = _LockConnection()
    engine = SimpleNamespace(
        dialect=SimpleNamespace(name="postgresql"), connect=lambda: connection
    )

    with _real_clone_source_lock(213, db_engine=engine):
        # 鎖跟著這條連線的交易，複製期間不可提前 rollback
        assert connection.rollbacks == 0

    assert len(connection.executed) == 1
    sql, params = connection.executed[0]
    assert "pg_try_advisory_xact_lock" in sql
    assert "SELECT pg_advisory_lock" not in sql
    assert params == {"namespace": ops._CLONE_SOURCE_LOCK_NAMESPACE, "vmid": 213}
    assert connection.rollbacks == 1


def test_clone_source_lock_release_failure_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection = MagicMock()
    connection.rollback.side_effect = RuntimeError("connection gone")
    engine = MagicMock()
    engine.dialect.name = "postgresql"
    engine.connect.return_value.__enter__.return_value = connection

    with caplog.at_level("WARNING", logger=ops.logger.name):
        with _real_clone_source_lock(213, db_engine=engine):
            pass
    assert "clone source lock" in caplog.text
    # 釋放失敗也要先取到正確的交易層級鎖、離開時嘗試 rollback 才算完整
    assert connection.execute.call_count == 1
    sql, params = connection.execute.call_args.args
    assert "pg_try_advisory_xact_lock" in str(sql)
    assert params == {"namespace": ops._CLONE_SOURCE_LOCK_NAMESPACE, "vmid": 213}
    assert connection.rollback.call_count == 1


@pytest.mark.parametrize(
    ("existing", "expected"),
    [
        (None, ops.TEMPLATE_GUEST_NOTE),
        ("學生用 Ubuntu 22.04", f"{ops.TEMPLATE_GUEST_NOTE}\n\n學生用 Ubuntu 22.04"),
        # 重試轉換不重複加標記
        (
            f"{ops.TEMPLATE_GUEST_NOTE}\n\n學生用 Ubuntu 22.04",
            f"{ops.TEMPLATE_GUEST_NOTE}\n\n學生用 Ubuntu 22.04",
        ),
    ],
)
@pytest.mark.parametrize("resource_type", ["qemu", "lxc"])
def test_protect_and_unprotect_template_guest(
    monkeypatch: pytest.MonkeyPatch,
    resource_type: str,
    existing: str | None,
    expected: str,
) -> None:
    updates: list[tuple] = []
    monkeypatch.setattr(
        ops,
        "get_config",
        lambda node, vmid, rt: {} if existing is None else {"description": existing},
    )
    monkeypatch.setattr(
        ops, "update_config", lambda *a, **kw: updates.append((*a, kw))
    )

    ops.protect_template_guest("pve1", 213, resource_type)
    ops.unprotect_template_guest("pve1", 213, resource_type)

    assert updates == [
        (
            "pve1",
            213,
            resource_type,
            {"protection": 1, "onboot": 0, "description": expected},
        ),
        ("pve1", 213, resource_type, {"protection": 0}),
    ]


@pytest.mark.parametrize(
    ("inherited", "expected"),
    [
        # PVE 複製會原樣抄來源的 protection 與備註
        (
            {"protection": 1, "description": ops.TEMPLATE_GUEST_NOTE},
            {"delete": "protection,description"},
        ),
        (
            {"protection": "1", "description": f"{ops.TEMPLATE_GUEST_NOTE}\n\n備註"},
            {"description": "備註", "delete": "protection"},
        ),
        # 舊的 PVE 範本沒有這些標記：什麼都不改
        ({"description": "自己的備註"}, None),
        ({}, None),
    ],
)
def test_clone_vm_clears_inherited_template_marks_on_target_node(
    api: MagicMock,
    waits: list,
    invalidations: list,
    monkeypatch: pytest.MonkeyPatch,
    inherited: dict[str, Any],
    expected: dict[str, Any] | None,
) -> None:
    api.nodes.return_value.qemu.return_value.clone.post.return_value = "UPID:c"
    asked: list[tuple] = []
    updates: list[tuple] = []

    def get_config(node: str, vmid: int, rt: str) -> dict[str, Any]:
        asked.append((node, vmid, rt))
        return inherited

    monkeypatch.setattr(ops, "get_config", get_config)
    monkeypatch.setattr(
        ops, "update_config", lambda *a, **kw: updates.append((*a, kw))
    )

    ops.clone_vm("pve1", 9001, newid=150, full=1, target="pve2")

    # 跨節點複製：新機器在 target 節點上
    assert asked == [("pve2", 150, "qemu")]
    assert updates == ([] if expected is None else [("pve2", 150, "qemu", expected)])
    assert invalidations == [1]


def test_clone_lxc_clears_inherited_protection(
    api: MagicMock, waits: list, invalidations: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    api.nodes.return_value.lxc.return_value.clone.post.return_value = "UPID:c"
    updates: list[tuple] = []
    monkeypatch.setattr(
        ops,
        "get_config",
        lambda node, vmid, rt: {"protection": 1, "description": ops.TEMPLATE_GUEST_NOTE},
    )
    monkeypatch.setattr(
        ops, "update_config", lambda *a, **kw: updates.append((*a, kw))
    )

    ops.clone_lxc("pve1", 213, newid=151, hostname="stu", full=1)

    assert updates == [
        ("pve1", 151, "lxc", {"delete": "protection,description"})
    ]


def test_clone_lxc_holds_source_lock_until_task_finishes(
    api: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同來源複製的鎖要包住送出、等任務與收尾，任務結束前不可放開。"""
    events: list[tuple] = []

    @contextmanager
    def _recording_lock(vmid: int, **_kwargs: Any):
        events.append(("lock-enter", vmid))
        try:
            yield
        finally:
            events.append(("lock-exit", vmid))

    def _clone_post(**clone_config: Any) -> str:
        events.append(("clone", clone_config))
        return "UPID:c"

    api.nodes.return_value.lxc.return_value.clone.post.side_effect = _clone_post
    monkeypatch.setattr(ops, "clone_source_lock", _recording_lock)
    monkeypatch.setattr(
        ops,
        "_wait_for_task",
        lambda node, task, **_kw: events.append(("wait", node, task)),
    )
    monkeypatch.setattr(
        ops,
        "_finish_clone",
        lambda node, task, _creates, _config: events.append(("finish", node, task)),
    )
    monkeypatch.setattr(
        ops,
        "invalidate_cluster_resources_cache",
        lambda: events.append(("invalidate",)),
    )

    assert ops.clone_lxc("pve1", 213, newid=151, hostname="stu", full=1) == "UPID:c"
    assert events == [
        ("lock-enter", 213),
        ("clone", {"newid": 151, "hostname": "stu", "full": 1}),
        ("wait", "pve1", "UPID:c"),
        ("finish", "pve1", "UPID:c"),
        ("invalidate",),
        ("lock-exit", 213),
    ]


# ---------------------------------------------------------------------------
# DB-claimed VMIDs (fake sqlmodel Session)
# ---------------------------------------------------------------------------


class _FakeSession:
    results: list[list[Any]] = []

    def __init__(self, _engine: Any) -> None:
        self.statements: list[Any] = []

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def exec(self, statement: Any) -> Any:
        self.statements.append(statement)
        rows = _FakeSession.results.pop(0)
        return SimpleNamespace(all=lambda: rows)


def test_db_claimed_vmids_merges_resources_ip_reservations_and_leases(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sqlmodel, "Session", _FakeSession)
    # 資源列、IP 預留、操作租約、未結案挖礦事件各一支查詢
    _FakeSession.results = [[100, 101], [101, None, "205"], [101, 137], [300, 137]]

    assert ops._db_claimed_vmids() == {100, 101, 137, 205, 300}


def test_db_template_vmids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sqlmodel, "Session", _FakeSession)
    _FakeSession.results = [[9000, "9001"]]

    assert ops._db_template_vmids() == {9000, 9001}


def _isolated_engine():
    from sqlalchemy.pool import StaticPool

    engine = sqlmodel.create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    sqlmodel.SQLModel.metadata.create_all(engine)
    return engine


def test_db_claimed_vmids_reads_real_queries_including_trashed_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真實查詢要把回收桶裡的機器算進去，挖礦與租約只看未結案／未過期者。"""
    import uuid
    from datetime import UTC, datetime, timedelta

    from app.models import (
        IpAllocation,
        MiningIncident,
        MiningIncidentStatus,
        Resource,
        ResourceOperationLease,
    )

    engine = _isolated_engine()
    monkeypatch.setattr(core_db, "engine", engine)
    now = datetime.now(UTC)
    owner_id = uuid.uuid4()
    with sqlmodel.Session(engine) as session:
        session.add_all(
            [
                Resource(
                    vmid=100,
                    user_id=owner_id,
                    environment_type="qemu",
                    created_at=now,
                ),
                # 回收桶裡的機器仍在 PVE 上，VMID 不可再配給別人
                Resource(
                    vmid=101,
                    user_id=owner_id,
                    environment_type="qemu",
                    created_at=now,
                    trashed_at=now,
                ),
                IpAllocation(ip_address="10.0.0.205", purpose="vm", vmid=205),
                IpAllocation(ip_address="10.0.0.206", purpose="vm", vmid=None),
            ]
        )
        for vmid, status in [
            (300, MiningIncidentStatus.detected),
            (301, MiningIncidentStatus.suspended),
            (302, MiningIncidentStatus.dismissed),
            (303, MiningIncidentStatus.banned),
        ]:
            session.add(
                MiningIncident(
                    vmid=vmid,
                    user_id=owner_id,
                    node="pve1",
                    resource_type="qemu",
                    avg_cpu=99.0,
                    window_hours=1,
                    status=status,
                    detected_at=now,
                )
            )
        session.add_all(
            [
                ResourceOperationLease(
                    vmid=137,
                    operation="provision",
                    owner="a",
                    expires_at=now + timedelta(minutes=5),
                    pending_tasks="[]",
                ),
                ResourceOperationLease(
                    vmid=138,
                    operation="provision",
                    owner="a",
                    expires_at=now - timedelta(minutes=5),
                    pending_tasks="[]",
                ),
                ResourceOperationLease(
                    vmid=139,
                    operation="provision",
                    owner="a",
                    expires_at=now - timedelta(minutes=5),
                    pending_tasks='["UPID:1"]',
                ),
            ]
        )
        session.commit()

    assert ops._db_claimed_vmids() == {100, 101, 205, 300, 301, 137, 139}


def test_db_template_vmids_reads_real_queries_excluding_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """真實查詢要排除 deleted 範本，回收桶裡的範本仍占著 VMID。"""
    from datetime import UTC, datetime

    from app.models import VMTemplate, VMTemplateStatus

    engine = _isolated_engine()
    monkeypatch.setattr(core_db, "engine", engine)
    now = datetime.now(UTC)
    with sqlmodel.Session(engine) as session:
        for vmid, status, trashed in [
            (9000, VMTemplateStatus.ready, False),
            (9001, VMTemplateStatus.updating, False),
            (9002, VMTemplateStatus.creating, False),
            (9003, VMTemplateStatus.failed, False),
            (9004, VMTemplateStatus.deleted, False),
            (9005, VMTemplateStatus.ready, True),
        ]:
            session.add(
                VMTemplate(
                    pve_vmid=vmid,
                    name=f"tpl-{vmid}",
                    node="pve1",
                    resource_type="lxc",
                    status=status,
                    trashed_at=now if trashed else None,
                )
            )
        session.commit()

    assert ops._db_template_vmids() == {9000, 9001, 9002, 9003, 9005}


# ---------------------------------------------------------------------------
# LXC templates
# ---------------------------------------------------------------------------


def test_get_lxc_templates_reads_iso_storage(
    api: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ops, "get_proxmox_settings_for_node", lambda _n: _settings(iso_storage="iso")
    )
    content = api.nodes.return_value.storage.return_value.content
    content.get.return_value = [{"volid": "iso:vztmpl/debian.tar.zst"}]

    assert ops.get_lxc_templates("pve1") == [{"volid": "iso:vztmpl/debian.tar.zst"}]
    api.nodes.return_value.storage.assert_called_with("iso")


def test_lxc_template_contents_skips_nameless_nodes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "_lxc_template_cache", ops._LxcTemplateCache())
    monkeypatch.setattr(ops, "get_available_nodes", lambda: [{}, {"node": "pve1"}])
    queried: list[str] = []

    def _templates(node: str) -> list[dict]:
        queried.append(node)
        return [{"volid": "iso:vztmpl/a", "content": "vztmpl"}]

    monkeypatch.setattr(ops, "get_lxc_templates", _templates)

    assert ops.list_lxc_templates() == [{"volid": "iso:vztmpl/a", "content": "vztmpl"}]
    assert queried == ["pve1"]


def test_lxc_template_contents_keeps_registered_node_missing_this_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第二輪 get_available_nodes 少一個仍登記的節點時，上一輪結果要保留
    並改用短 TTL，下一輪重抓。"""
    monkeypatch.setattr(ops, "_lxc_template_cache", ops._LxcTemplateCache())
    nodes: list[dict] = [{"node": "pve1"}, {"node": "pve2"}]
    monkeypatch.setattr(ops, "get_available_nodes", lambda: list(nodes))
    monkeypatch.setattr(
        ops, "_registered_enabled_node_names", lambda: {"pve1", "pve2"}
    )

    def _templates(node: str) -> list[dict]:
        return [{"volid": f"iso:vztmpl/{node}", "content": "vztmpl"}]

    monkeypatch.setattr(ops, "get_lxc_templates", _templates)

    first = ops._lxc_template_contents()
    assert set(first) == {"pve1", "pve2"}

    # pve2 暫時斷線：這輪節點清單沒有它
    nodes[:] = [{"node": "pve1"}]
    # monotonic() counts from boot, so 0.0 is not expired yet on a fresh CI runner
    ops._lxc_template_cache.refreshed_at = float("-inf")

    second = ops._lxc_template_contents()
    assert second["pve2"] == [{"volid": "iso:vztmpl/pve2", "content": "vztmpl"}]
    assert ops._lxc_template_cache.ttl_seconds == ops._LXC_TEMPLATE_RETRY_TTL_SECONDS


def test_lxc_template_contents_drops_node_no_longer_registered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ops, "_lxc_template_cache", ops._LxcTemplateCache())
    nodes: list[dict] = [{"node": "pve1"}, {"node": "pve2"}]
    monkeypatch.setattr(ops, "get_available_nodes", lambda: list(nodes))
    monkeypatch.setattr(ops, "_registered_enabled_node_names", lambda: {"pve1"})
    monkeypatch.setattr(
        ops,
        "get_lxc_templates",
        lambda node: [{"volid": f"iso:vztmpl/{node}", "content": "vztmpl"}],
    )

    assert set(ops._lxc_template_contents()) == {"pve1", "pve2"}

    nodes[:] = [{"node": "pve1"}]
    # monotonic() counts from boot, so 0.0 is not expired yet on a fresh CI runner
    ops._lxc_template_cache.refreshed_at = float("-inf")

    assert set(ops._lxc_template_contents()) == {"pve1"}


def test_lxc_template_contents_first_round_query_failure_uses_retry_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一輪某節點查詢失敗、沒有上一輪可沿用時，缺了它的結果也要
    用短 TTL，免得恢復後仍用長快取把節點當成沒有範本。"""
    monkeypatch.setattr(ops, "_lxc_template_cache", ops._LxcTemplateCache())
    monkeypatch.setattr(
        ops, "get_available_nodes", lambda: [{"node": "pve1"}, {"node": "pve2"}]
    )
    monkeypatch.setattr(
        ops, "_registered_enabled_node_names", lambda: {"pve1", "pve2"}
    )

    def _templates(node: str) -> list[dict]:
        if node == "pve2":
            raise ConnectionError("connection refused")
        return [{"volid": f"iso:vztmpl/{node}", "content": "vztmpl"}]

    monkeypatch.setattr(ops, "get_lxc_templates", _templates)

    assert set(ops._lxc_template_contents()) == {"pve1"}
    assert ops._lxc_template_cache.ttl_seconds == ops._LXC_TEMPLATE_RETRY_TTL_SECONDS


def test_lxc_template_contents_first_round_missing_registered_node_uses_retry_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一輪 get_available_nodes 少一個仍登記且啟用的節點時，雖然沒有
    上一輪結果可沿用，也要改用短 TTL 下一輪重抓。"""
    monkeypatch.setattr(ops, "_lxc_template_cache", ops._LxcTemplateCache())
    monkeypatch.setattr(ops, "get_available_nodes", lambda: [{"node": "pve1"}])
    monkeypatch.setattr(
        ops, "_registered_enabled_node_names", lambda: {"pve1", "pve2"}
    )
    monkeypatch.setattr(
        ops,
        "get_lxc_templates",
        lambda node: [{"volid": f"iso:vztmpl/{node}", "content": "vztmpl"}],
    )

    assert set(ops._lxc_template_contents()) == {"pve1"}
    assert ops._lxc_template_cache.ttl_seconds == ops._LXC_TEMPLATE_RETRY_TTL_SECONDS


def test_lxc_template_contents_complete_first_round_uses_long_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """所有登記節點都列到且查詢成功時維持長 TTL，不因多查一次登記
    清單就誤用短 TTL。"""
    monkeypatch.setattr(ops, "_lxc_template_cache", ops._LxcTemplateCache())
    monkeypatch.setattr(
        ops, "get_available_nodes", lambda: [{"node": "pve1"}, {"node": "pve2"}]
    )
    monkeypatch.setattr(
        ops, "_registered_enabled_node_names", lambda: {"pve1", "pve2"}
    )
    monkeypatch.setattr(
        ops,
        "get_lxc_templates",
        lambda node: [{"volid": f"iso:vztmpl/{node}", "content": "vztmpl"}],
    )

    assert set(ops._lxc_template_contents()) == {"pve1", "pve2"}
    assert (
        ops._lxc_template_cache.ttl_seconds == ops._LXC_TEMPLATE_CACHE_TTL_SECONDS
    )


# ---------------------------------------------------------------------------
# session / VNC tickets (fake httpx)
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self, status_code: int, data: dict) -> None:
        self.status_code = status_code
        self._data = data

    def json(self) -> dict:
        return {"data": self._data}


class _AsyncClient:
    response: _Response = _Response(200, {})
    error: Exception | None = None
    instances: list[_AsyncClient] = []

    def __init__(self, *, verify: Any, timeout: Any = None) -> None:
        self.verify = verify
        self.timeout = timeout
        self.posts: list[tuple[str, dict]] = []
        _AsyncClient.instances.append(self)

    async def __aenter__(self) -> _AsyncClient:
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def post(self, url: str, **kwargs: Any) -> _Response:
        self.posts.append((url, kwargs))
        if _AsyncClient.error is not None:
            raise _AsyncClient.error
        return _AsyncClient.response


@pytest.fixture
def http(monkeypatch: pytest.MonkeyPatch) -> type[_AsyncClient]:
    _AsyncClient.instances = []
    _AsyncClient.error = None
    monkeypatch.setattr(ops.httpx, "AsyncClient", _AsyncClient)
    monkeypatch.setattr(ops, "get_connection_id_for_node", lambda _n: 2)
    monkeypatch.setattr(
        ops,
        "get_proxmox_settings",
        lambda cid=None: _settings(
            connection_id=cid, ca_cert="PEM" if cid == 2 else None, port=8443
        ),
    )
    monkeypatch.setattr(ops, "get_active_host", lambda cid=None: f"host-{cid}")
    monkeypatch.setattr(ops, "build_ws_ssl_context", lambda cfg: f"ctx-{cfg.ca_cert}")
    return _AsyncClient


async def test_session_ticket_default_connection_without_csrf(
    http: type[_AsyncClient],
) -> None:
    http.response = _Response(200, {"ticket": "PVE:t"})

    assert await ops.get_session_ticket() == ("PVE:t", "")
    assert http.instances[0].verify is False
    assert http.instances[0].posts[0][0].startswith("https://host-None:8443/")


async def test_session_ticket_for_node_uses_ca_context(
    http: type[_AsyncClient],
) -> None:
    """有 CA 的連線送帳密時要驗證憑證，不可用 verify=False 送出。"""
    http.response = _Response(200, {"ticket": "PVE:t", "CSRFPreventionToken": "csrf"})

    assert await ops.get_session_ticket("pve2") == ("PVE:t", "csrf")
    assert http.instances[0].verify == "ctx-PEM"
    url, kwargs = http.instances[0].posts[0]
    assert url == "https://host-2:8443/api2/json/access/ticket"
    assert kwargs["data"] == {"username": "root@pam", "password": "pw"}


async def test_session_ticket_http_error(http: type[_AsyncClient]) -> None:
    http.response = _Response(401, {})
    with pytest.raises(ProxmoxError, match="HTTP 401"):
        await ops.get_session_ticket("pve2")


async def test_vnc_ticket_sends_cookie_and_csrf(http: type[_AsyncClient]) -> None:
    http.response = _Response(200, {"port": "5900", "ticket": "vnc"})

    result = await ops.get_vnc_ticket_with_session("pve2", 100, "cookie", "csrf")

    assert result == {"port": "5900", "ticket": "vnc"}
    assert http.instances[0].verify == "ctx-PEM"
    url, kwargs = http.instances[0].posts[0]
    assert url == "https://host-2:8443/api2/json/nodes/pve2/qemu/100/vncproxy"
    assert kwargs["data"] == {"websocket": 1}
    assert kwargs["headers"] == {
        "Cookie": "PVEAuthCookie=cookie",
        "CSRFPreventionToken": "csrf",
    }


async def test_vnc_ticket_without_csrf_and_http_error(
    http: type[_AsyncClient],
) -> None:
    http.response = _Response(500, {})

    with pytest.raises(ProxmoxError, match="HTTP 500"):
        await ops.get_vnc_ticket_with_session("pve2", 100, "cookie", "")

    assert http.instances[0].verify == "ctx-PEM"
    assert http.instances[0].posts[0][1]["headers"] == {
        "Cookie": "PVEAuthCookie=cookie"
    }


async def test_session_ticket_uses_api_timeout_not_httpx_default(
    http: type[_AsyncClient],
) -> None:
    """_settings 的 api_timeout 是 20 秒：讀取逾時要跟著它走，不可用預設 5 秒。"""
    import httpx

    http.response = _Response(200, {"ticket": "PVE:t"})

    await ops.get_session_ticket("pve2")

    assert isinstance(http.instances[0].timeout, httpx.Timeout)
    assert http.instances[0].timeout.read == 20.0
    assert http.instances[0].timeout.connect == 5.0


async def test_session_ticket_httpx_error_becomes_proxmox_error(
    http: type[_AsyncClient],
) -> None:
    import httpx

    http.error = httpx.ReadTimeout("slow PVE")

    with pytest.raises(ProxmoxError):
        await ops.get_session_ticket("pve2")


async def test_vnc_ticket_httpx_error_becomes_proxmox_error(
    http: type[_AsyncClient],
) -> None:
    import httpx

    http.error = httpx.ConnectError("connection refused")

    with pytest.raises(ProxmoxError):
        await ops.get_vnc_ticket_with_session("pve2", 100, "cookie", "csrf")


# ---------------------------------------------------------------------------
# PCI mappings
# ---------------------------------------------------------------------------


def test_pci_mapping_helpers(api: MagicMock) -> None:
    proxmox = MagicMock(name="connection-client")

    ops.create_pci_mapping(
        proxmox, mapping_id="gpu", description="H200", map_entries=["node=pve1"]
    )
    proxmox.cluster.mapping.pci.post.assert_called_once_with(
        id="gpu", description="H200", map=["node=pve1"]
    )

    api.nodes.return_value.hardware.pci.return_value.mdev.get.return_value = [
        {"type": "nvidia-1"}
    ]
    assert ops.list_pci_mdev_types("pve1", "0000:01:00.0") == [{"type": "nvidia-1"}]
    api.nodes.return_value.hardware.pci.assert_called_with("0000:01:00.0")


# ---------------------------------------------------------------------------
# connection iteration / node listing / admin-disabled nodes
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# status / booting tasks
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# snapshots
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# backups
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# misc
# ---------------------------------------------------------------------------
