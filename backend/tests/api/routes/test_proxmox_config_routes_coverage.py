"""Coverage tests for app/api/routes/proxmox_config.py route branches."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, create_engine

from app.api.routes import proxmox_config as routes
from app.exceptions import BadRequestError, ConflictError
from app.models import Resource, VMTemplate, VMTemplateStatus
from app.models.proxmox_connection import ProxmoxConnection
from app.repositories import proxmox_connection as conn_repo
from app.schemas.proxmox_config import (
    ProxmoxConfigPublic,
    ProxmoxConfigUpdate,
    ProxmoxConnectionCreate,
    ProxmoxConnectionUpdateIn,
    ProxmoxNodeUpdate,
    ProxmoxStorageUpdate,
)

ADMIN = SimpleNamespace(id=uuid.uuid4(), is_superuser=True)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)


class _FakeSession:
    """Minimal session whose ``exec`` returns queued result rows."""

    def __init__(self, *results):
        self._results = list(results)
        self.rollbacks = 0

    def exec(self, statement):
        return _Result(self._results.pop(0))

    def rollback(self):
        self.rollbacks += 1


SESSION = _FakeSession()


@pytest.fixture()
def db_session() -> Iterator[Session]:
    """只建 Resource／VMTemplate 兩張表的記憶體 SQLite。"""
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(
        engine, tables=[Resource.__table__, VMTemplate.__table__]
    )
    with Session(engine) as session:
        yield session


def _add_resource(session: Session, vmid: int, *, connection_id: int | None) -> None:
    session.add(
        Resource(
            vmid=vmid,
            user_id=uuid.uuid4(),
            environment_type="vm",
            created_at=datetime.now(timezone.utc),
            connection_id=connection_id,
        )
    )
    session.commit()


def _add_template(
    session: Session,
    pve_vmid: int,
    *,
    node: str = "pve1",
    status: VMTemplateStatus = VMTemplateStatus.ready,
    trashed: bool = False,
) -> None:
    template = VMTemplate(
        pve_vmid=pve_vmid,
        name=f"tpl-{pve_vmid}",
        node=node,
        status=status,
        trashed_at=datetime.now(timezone.utc) if trashed else None,
    )
    session.add(template)
    session.commit()


def _raise(exc: BaseException):
    def raiser(*args, **kwargs):
        raise exc

    return raiser


@pytest.fixture
def audits(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        routes.audit_service, "log_action", lambda **kwargs: calls.append(kwargs)
    )
    invalidations: list[bool] = []
    monkeypatch.setattr(
        routes, "invalidate_proxmox_client", lambda: invalidations.append(True)
    )
    calls_with_invalidations = SimpleNamespace(audit=calls, invalidated=invalidations)
    return calls_with_invalidations


def _config(**overrides):
    values = ProxmoxConfigPublic(is_configured=True).model_dump()
    values.pop("is_configured")
    values.update(overrides)
    return SimpleNamespace(**values)


def _node(name: str = "pve1", node_id: int = 1):
    # no ``enabled`` attribute: _node_to_public must default it to True
    return SimpleNamespace(
        id=node_id,
        name=name,
        host="10.0.0.1",
        port=8006,
        is_primary=True,
        is_online=True,
        last_checked=None,
        priority=5,
    )


def _storage(storage_id: int = 7, node_name: str = "pve1"):
    return SimpleNamespace(
        id=storage_id,
        node_name=node_name,
        storage="ceph",
        storage_type="rbd",
        total_gb=100.0,
        used_gb=10.0,
        avail_gb=90.0,
        can_vm=True,
        can_lxc=True,
        can_iso=False,
        can_backup=False,
        is_shared=True,
        active=True,
        enabled=True,
        speed_tier="ssd",
        user_priority=5,
    )


def _conn(conn_id: int = 1, *, is_default: bool = False, name: str = "lab"):
    return SimpleNamespace(
        id=conn_id,
        name=name,
        host="pve.example.com",
        port=8006,
        user="root@pam",
        verify_ssl=False,
        ca_cert=None,
        api_timeout=30,
        is_default=is_default,
        encrypted_password="enc-secret",
    )


def _existing_conn(
    conn_id: int = 1,
    *,
    name: str = "lab",
    host: str = "pve.example.com",
    port: int = 8006,
    user: str = "root@pam",
    verify_ssl: bool = True,
    ca_cert: str | None = "PEM",
    is_default: bool = False,
    encrypted_password: str | None = "enc-secret",
):
    """可被 _connection_to_public 完整轉出的連線物件。"""
    return SimpleNamespace(
        id=conn_id,
        name=name,
        host=host,
        port=port,
        user=user,
        verify_ssl=verify_ssl,
        ca_cert=ca_cert,
        api_timeout=30,
        pool_name="SkyLab",
        iso_storage="local",
        backup_storage=None,
        task_check_interval=2,
        gateway_ip=None,
        default_node=None,
        enabled=True,
        is_default=is_default,
        encrypted_password=encrypted_password,
        updated_at=None,
    )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def test_resource_vmids_fall_back_to_recorded_when_pve_unreachable(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        routes,
        "_resource_vmids_on_pve",
        _raise(routes._ResourceCheckUnavailable("unreachable")),
    )

    # 每次 exec 各取一筆：recorded、範本母機（PVE 查詢已被換成拋錯）
    assert routes._resource_vmids_on_connection(
        _FakeSession([105, 101], []), 1, {"pve1"}
    ) == [101, 105]

    with pytest.raises(routes._ResourceCheckUnavailable):
        routes._resource_vmids_on_connection(_FakeSession([], []), 1, {"pve1"})


def test_resource_vmids_on_pve_without_nodes_is_empty() -> None:
    assert routes._resource_vmids_on_pve(SESSION, 1, set()) == []


def test_resource_vmids_on_pve_ignores_malformed_entries(monkeypatch) -> None:
    monkeypatch.setattr(
        routes,
        "list_connection_vms",
        lambda connection_id: [{"name": "no-vmid"}, {"vmid": None}, {"vmid": "x"}],
    )

    assert routes._resource_vmids_on_pve(SESSION, 1, {"pve1"}) == []


def test_template_vmids_include_trashed_and_exclude_deleted_and_other_nodes(
    db_session: Session,
) -> None:
    _add_template(db_session, 9001)
    _add_template(db_session, 9002, status=VMTemplateStatus.deleted)
    _add_template(db_session, 9003, node="pve-other")
    _add_template(db_session, 9004, trashed=True)

    assert routes._template_vmids_on_connection(db_session, {"pve1"}) == [9001, 9004]
    assert routes._template_vmids_on_connection(db_session, set()) == []


def test_resource_vmids_on_connection_includes_templates_when_pve_unreachable(
    db_session: Session, monkeypatch
) -> None:
    _add_template(db_session, 9001)

    def _unreachable(connection_id: int) -> list:
        raise RuntimeError("connection refused")

    monkeypatch.setattr(routes, "list_connection_vms", _unreachable)

    # PVE 問不到時，DB 裡確認到的範本母機仍要擋下，不能丟 503 讓 force 略過
    assert routes._resource_vmids_on_connection(db_session, 2, {"pve1"}) == [9001]


def test_resource_vmids_on_pve_excludes_other_connections_same_vmid(
    db_session: Session, monkeypatch
) -> None:
    _add_resource(db_session, 100, connection_id=1)  # 屬於另一條連線
    _add_resource(db_session, 101, connection_id=None)  # 舊資料
    _add_resource(db_session, 102, connection_id=2)  # 這條連線的
    monkeypatch.setattr(
        routes,
        "list_connection_vms",
        lambda connection_id: [
            {"vmid": 100},
            {"vmid": 101},
            {"vmid": 102},
            {"vmid": 103},
        ],
    )

    assert routes._resource_vmids_on_pve(db_session, 2, {"pve1"}) == [101, 102]


def test_delete_connection_force_still_blocked_by_template(
    db_session: Session, monkeypatch, audits
) -> None:
    _add_template(db_session, 9001)
    conn = _conn(1)
    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_connection=lambda session, cid: conn,
            get_all_connections=lambda session: [conn],
        ),
    )
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(
            get_all_nodes=lambda session, **_kw: [SimpleNamespace(name="pve1")]
        ),
    )

    def _unreachable(connection_id: int) -> list:
        raise RuntimeError("connection refused")

    monkeypatch.setattr(routes, "list_connection_vms", _unreachable)

    with pytest.raises(BadRequestError):
        routes.delete_connection(1, db_session, ADMIN, force=True)


@pytest.mark.parametrize(
    "kwargs",
    [
        {
            "loadavg_warn": 1.5,
            "loadavg_max": 1.5,
            "disk_warn": 0.5,
            "disk_high": 0.9,
            "cpu_peak_warn": 0.7,
            "cpu_peak_high": 1.2,
            "memory_peak_warn": 0.8,
            "memory_peak_high": 0.85,
        },
        {
            "loadavg_warn": 0.5,
            "loadavg_max": 1.5,
            "disk_warn": 0.9,
            "disk_high": 0.8,
            "cpu_peak_warn": 0.7,
            "cpu_peak_high": 1.2,
            "memory_peak_warn": 0.8,
            "memory_peak_high": 0.85,
        },
        {
            "loadavg_warn": 0.5,
            "loadavg_max": 1.5,
            "disk_warn": 0.5,
            "disk_high": 0.9,
            "cpu_peak_warn": 1.2,
            "cpu_peak_high": 1.2,
            "memory_peak_warn": 0.8,
            "memory_peak_high": 0.85,
        },
        {
            "loadavg_warn": 0.5,
            "loadavg_max": 1.5,
            "disk_warn": 0.5,
            "disk_high": 0.9,
            "cpu_peak_warn": 0.7,
            "cpu_peak_high": 1.2,
            "memory_peak_warn": 0.95,
            "memory_peak_high": 0.85,
        },
    ],
)
def test_threshold_ordering_rejects_inverted_pairs(kwargs) -> None:
    with pytest.raises(BadRequestError):
        routes._validate_threshold_ordering(**kwargs)


_VALID_THRESHOLDS = {
    "loadavg_warn": 0.5,
    "loadavg_max": 1.5,
    "disk_warn": 0.5,
    "disk_high": 0.9,
    "cpu_peak_warn": 0.7,
    "cpu_peak_high": 1.2,
    "memory_peak_warn": 0.8,
    "memory_peak_high": 0.85,
}


@pytest.mark.parametrize(
    ("override", "expected"),
    [
        ({"loadavg_max": 0.5}, "LoadAvg 上限 / 核必須大於警戒閾值"),
        ({"disk_high": 0.5}, "磁碟爭用上限占比必須大於警戒閾值"),
        ({"cpu_peak_high": 0.7}, "CPU 峰值高位占比必須大於警戒閾值"),
        ({"memory_peak_high": 0.8}, "RAM 峰值高位占比必須大於警戒閾值"),
    ],
)
def test_threshold_ordering_messages_are_translated(override, expected) -> None:
    """四則閾值順序錯誤都要走語系（預設 zh-TW），不可再回寫死的英文。"""
    with pytest.raises(BadRequestError) as excinfo:
        routes._validate_threshold_ordering(**{**_VALID_THRESHOLDS, **override})
    assert excinfo.value.message == expected


# ---------------------------------------------------------------------------
# placement config
# ---------------------------------------------------------------------------


def test_get_proxmox_config(monkeypatch) -> None:
    monkeypatch.setattr(
        routes,
        "proxmox_config_repo",
        SimpleNamespace(get_proxmox_config=lambda session: None),
    )
    assert routes.get_proxmox_config(SESSION, ADMIN).is_configured is False

    monkeypatch.setattr(
        routes,
        "proxmox_config_repo",
        SimpleNamespace(
            get_proxmox_config=lambda session: _config(cpu_overcommit_ratio=3.0)
        ),
    )
    result = routes.get_proxmox_config(SESSION, ADMIN)
    assert result.is_configured is True
    assert result.cpu_overcommit_ratio == 3.0


def _config_repo(monkeypatch, existing):
    upserts: list[dict] = []

    def upsert(session, **fields):
        upserts.append(fields)
        return _config(**fields)

    monkeypatch.setattr(
        routes,
        "proxmox_config_repo",
        SimpleNamespace(
            get_proxmox_config=lambda session: existing,
            upsert_proxmox_config=upsert,
        ),
    )
    return upserts


def test_update_config_creates_with_defaults(monkeypatch, audits) -> None:
    upserts = _config_repo(monkeypatch, None)

    result = routes.update_proxmox_config(
        SESSION, ADMIN, ProxmoxConfigUpdate(placement_loadavg_warn_per_core=0.5)
    )

    assert result.placement_loadavg_warn_per_core == 0.5
    assert upserts == [{"placement_loadavg_warn_per_core": 0.5}]
    assert "placement_loadavg_warn_per_core" in audits.audit[0]["details"]


def test_update_config_merges_existing_values(monkeypatch, audits) -> None:
    upserts = _config_repo(monkeypatch, _config(placement_loadavg_max_per_core=1.0))

    # warn 1.2 is valid on its own but not against the stored max of 1.0
    with pytest.raises(BadRequestError):
        routes.update_proxmox_config(
            SESSION, ADMIN, ProxmoxConfigUpdate(placement_loadavg_warn_per_core=1.2)
        )

    result = routes.update_proxmox_config(SESSION, ADMIN, ProxmoxConfigUpdate())
    assert result.is_configured is True
    assert upserts == [{}]
    assert audits.audit[0]["details"].endswith("(none)")


def test_update_config_rejects_memory_peak_inverted_against_stored_high(
    monkeypatch, audits
) -> None:
    # 只送警戒值；要和 DB 現值（high=0.85）合併後才看得出顛倒
    _config_repo(monkeypatch, _config(placement_memory_peak_high_share=0.85))

    with pytest.raises(BadRequestError):
        routes.update_proxmox_config(
            SESSION,
            ADMIN,
            ProxmoxConfigUpdate(placement_memory_peak_warn_share=0.95),
        )


# ---------------------------------------------------------------------------
# nodes and storages
# ---------------------------------------------------------------------------


def test_get_nodes(monkeypatch) -> None:
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(get_all_nodes=lambda session: [_node("a"), _node("b", 2)]),
    )

    result = routes.get_nodes(SESSION, ADMIN)

    assert [node.name for node in result] == ["a", "b"]
    assert result[0].enabled is True


def test_update_node(monkeypatch, audits) -> None:
    updated: list[dict] = []

    def update_node(session, **kwargs):
        updated.append(kwargs)
        return _node() if kwargs["node_id"] == 1 else None

    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(
            update_node=update_node,
            get_all_nodes=lambda session: [_node()],
        ),
    )
    # 位址與現值相同：只改 priority／enabled
    body = ProxmoxNodeUpdate(host="10.0.0.1", priority=3, enabled=False)

    result = routes.update_node(1, SESSION, ADMIN, body)
    assert result.name == "pve1"
    assert updated[0]["enabled"] is False
    assert "priority=3" in audits.audit[0]["details"]
    # host/port 改了要清掉節點位址快取，否則還會連舊主機
    assert audits.invalidated == [True]

    with pytest.raises(HTTPException) as exc:
        routes.update_node(99, SESSION, ADMIN, body)
    assert exc.value.status_code == 404
    assert audits.invalidated == [True]


def test_update_node_changing_host_is_rejected(monkeypatch) -> None:
    updated: list[dict] = []

    def update_node(session, **kwargs):
        updated.append(kwargs)
        return _node()

    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(
            update_node=update_node,
            get_all_nodes=lambda session: [_node()],  # host 10.0.0.1
        ),
    )

    with pytest.raises(BadRequestError):
        routes.update_node(
            1, SESSION, ADMIN, ProxmoxNodeUpdate(host="attacker.example")
        )
    assert updated == []


def test_update_node_partial_update_preserves_unsent_fields(
    monkeypatch, audits
) -> None:
    """只送 priority 時，沒帶的 enabled／host／port 維持現值，不被預設值蓋掉。"""
    existing = SimpleNamespace(
        id=1,
        name="pve1",
        host="10.0.0.1",
        port=8006,
        is_primary=True,
        is_online=True,
        last_checked=None,
        priority=5,
        enabled=False,
    )
    updated: list[dict] = []

    def update_node(session, **kwargs):
        updated.append(kwargs)
        return SimpleNamespace(**{**vars(existing), **kwargs})

    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(
            update_node=update_node,
            get_all_nodes=lambda session: [existing],
        ),
    )

    result = routes.update_node(1, SESSION, ADMIN, ProxmoxNodeUpdate(priority=3))

    assert result.priority == 3
    assert result.enabled is False
    assert updated[0]["host"] == "10.0.0.1"
    assert updated[0]["port"] == 8006
    assert updated[0]["enabled"] is False
    assert "priority=3" in audits.audit[0]["details"]
    assert "enabled=" not in audits.audit[0]["details"]


def test_update_node_explicit_null_priority_keeps_current_value(
    monkeypatch, audits
) -> None:
    """明確送 priority: null 時沿用現值，不把 None 寫入非空欄位。"""
    existing = SimpleNamespace(
        id=1,
        name="pve1",
        host="10.0.0.1",
        port=8006,
        is_primary=True,
        is_online=True,
        last_checked=None,
        priority=7,
        enabled=False,
    )
    updated: list[dict] = []

    def update_node(session, **kwargs):
        updated.append(kwargs)
        return SimpleNamespace(**{**vars(existing), **kwargs})

    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(
            update_node=update_node,
            get_all_nodes=lambda session: [existing],
        ),
    )

    result = routes.update_node(1, SESSION, ADMIN, ProxmoxNodeUpdate(priority=None))

    assert result.priority == 7
    assert result.enabled is False
    assert updated[0]["priority"] == 7
    assert updated[0]["host"] == "10.0.0.1"
    assert updated[0]["port"] == 8006
    assert "priority=None" not in audits.audit[0]["details"]


def test_reset_node_host_key(monkeypatch, audits) -> None:
    forgotten: list[str] = []
    monkeypatch.setattr(routes, "forget_host_key", forgotten.append)
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(get_all_nodes=lambda session: [_node()]),
    )

    result = routes.reset_node_host_key(1, SESSION, ADMIN)

    assert forgotten == ["10.0.0.1"]
    assert "10.0.0.1" in result.message
    assert audits.audit[0]["action"] == "proxmox_node_update"
    assert "pve1" in audits.audit[0]["details"]


def test_reset_node_host_key_missing_is_404(monkeypatch) -> None:
    forgotten: list[str] = []
    monkeypatch.setattr(routes, "forget_host_key", forgotten.append)
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(get_all_nodes=lambda session: []),
    )

    with pytest.raises(HTTPException) as exc:
        routes.reset_node_host_key(99, SESSION, ADMIN)
    assert exc.value.status_code == 404
    assert forgotten == []


def test_get_storages_dedupes(monkeypatch) -> None:
    monkeypatch.setattr(
        routes,
        "proxmox_storage_repo",
        SimpleNamespace(
            get_all_storages=lambda session: [_storage(1, "pve1"), _storage(2, "pve2")]
        ),
    )
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(
            get_node_connection_map=lambda session: {
                "pve1": (1, "lab"),
                "pve2": (1, "lab"),
            }
        ),
    )

    result = routes.get_storages(SESSION, ADMIN)

    assert len(result) == 1
    assert result[0].node_names == ["pve1", "pve2"]


def _storage_repos(monkeypatch, *, target, update_result):
    calls: list[dict] = []

    def update_settings(session, **kwargs):
        calls.append(kwargs)
        return update_result

    monkeypatch.setattr(
        routes,
        "proxmox_storage_repo",
        SimpleNamespace(
            get_storage=lambda session, storage_id: target,
            update_storage_settings=update_settings,
        ),
    )
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(
            get_node_connection_map=lambda session: {
                "pve1": (1, "lab"),
                "pve2": (1, "lab"),
                "other": (2, "other"),
            }
        ),
    )
    return calls


STORAGE_BODY = ProxmoxStorageUpdate(enabled=False, speed_tier="nvme", user_priority=2)


def test_update_storage_missing_target_is_404(monkeypatch) -> None:
    _storage_repos(monkeypatch, target=None, update_result=None)

    with pytest.raises(HTTPException) as exc:
        routes.update_storage(7, SESSION, ADMIN, STORAGE_BODY)
    assert exc.value.status_code == 404


def test_update_storage_vanished_during_update_is_404(monkeypatch) -> None:
    _storage_repos(monkeypatch, target=_storage(), update_result=None)

    with pytest.raises(HTTPException) as exc:
        routes.update_storage(7, SESSION, ADMIN, STORAGE_BODY)
    assert exc.value.status_code == 404


def test_update_storage_applies_to_cluster_peers(monkeypatch, audits) -> None:
    calls = _storage_repos(
        monkeypatch,
        target=_storage(),
        update_result=(_storage(), ["pve1", "pve2"]),
    )

    result = routes.update_storage(7, SESSION, ADMIN, STORAGE_BODY)

    assert calls[0]["peer_node_names"] == {"pve1", "pve2"}
    assert result.node_names == ["pve1", "pve2"]
    assert result.connection_name == "lab"
    assert "2 node(s)" in audits.audit[0]["details"]


def test_update_storage_partial_update_only_overwrites_sent_fields(
    monkeypatch, audits
) -> None:
    """只送 enabled 時，speed_tier／user_priority 傳 None 給 repository，
    沒帶的欄位維持現值，不用整份三欄回送蓋掉別人剛改好的設定。"""
    calls = _storage_repos(
        monkeypatch,
        target=_storage(),
        update_result=(_storage(), ["pve1"]),
    )

    routes.update_storage(7, SESSION, ADMIN, ProxmoxStorageUpdate(enabled=False))

    assert calls[0]["enabled"] is False
    assert calls[0]["speed_tier"] is None
    assert calls[0]["user_priority"] is None
    assert "enabled=False" in audits.audit[0]["details"]
    assert "speed_tier" not in audits.audit[0]["details"]
    assert "user_priority" not in audits.audit[0]["details"]


# ---------------------------------------------------------------------------
# connections
# ---------------------------------------------------------------------------


def test_update_connection_missing_is_404(monkeypatch) -> None:
    monkeypatch.setattr(routes, "validate_ca_cert_pem", lambda pem: None)
    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_connection=lambda session, cid: None,
            update_connection=lambda session, cid, *, updates: None,
        ),
    )

    with pytest.raises(HTTPException) as exc:
        routes.update_connection(
            5, SESSION, ADMIN, ProxmoxConnectionUpdateIn(name="renamed")
        )
    assert exc.value.status_code == 404


def test_update_connection_forgets_old_host_key_when_host_changes(
    monkeypatch, audits
) -> None:
    """入口主機換了就清除舊主機釘選的 SSH host key，讓下次連線重新記錄。"""
    existing = _existing_conn(host="old.example.com")
    forgotten: list[str] = []
    monkeypatch.setattr(routes, "forget_host_key", forgotten.append)

    def _apply_in_place(session, cid, *, updates):
        # 真實的 repository 就地修改既有列並回傳同一個物件：
        # 更新後 existing.host 已是新值，route 必須在呼叫前存好舊值
        for field, value in updates.items():
            if field != "password":
                setattr(existing, field, value)
        return existing

    _update_repo(monkeypatch, existing, [existing], update_impl=_apply_in_place)

    routes.update_connection(
        1,
        SESSION,
        ADMIN,
        ProxmoxConnectionUpdateIn(host="new.example.com", password="secret"),
    )

    assert forgotten == ["old.example.com"]


def test_update_connection_forgets_old_host_key_with_real_repository(
    monkeypatch, audits
) -> None:
    """真實 repository 經 session.get 就地改寫同一列時，仍要清除舊主機的 key。

    替身版的測試無法驗證 identity map 的行為：repository 內部再次
    ``session.get`` 拿到的是同一個 ORM 物件，更新後 ``existing.host``
    已是新值，route 必須在呼叫 repository 之前存好舊值。
    """
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine, tables=[ProxmoxConnection.__table__])
    with Session(engine) as session:
        conn = conn_repo.create_connection(
            session,
            name="lab",
            host="old.example.com",
            port=8006,
            user="root@pam",
            password="secret",
            verify_ssl=False,
            ca_cert=None,
            api_timeout=30,
            pool_name="SkyLab",
            iso_storage="local",
            task_check_interval=2,
            enabled=True,
            is_default=True,
        )
        assert conn.id is not None

        forgotten: list[str] = []
        monkeypatch.setattr(routes, "validate_ca_cert_pem", lambda pem: None)
        monkeypatch.setattr(routes, "forget_host_key", forgotten.append)
        monkeypatch.setattr(
            routes,
            "proxmox_node_repo",
            SimpleNamespace(get_all_nodes=lambda session, **_kw: []),
        )

        result = routes.update_connection(
            conn.id,
            session,
            ADMIN,
            ProxmoxConnectionUpdateIn(host="new.example.com", password="secret"),
        )

        assert forgotten == ["old.example.com"]
        assert result.host == "new.example.com"
        assert conn_repo.get_connection(session, conn.id).host == "new.example.com"


def test_update_connection_keeps_host_key_when_host_unchanged(
    monkeypatch, audits
) -> None:
    existing = _existing_conn(host="pve.example.com")
    forgotten: list[str] = []
    monkeypatch.setattr(routes, "forget_host_key", forgotten.append)
    _update_repo(monkeypatch, existing, [existing])

    routes.update_connection(
        1, SESSION, ADMIN, ProxmoxConnectionUpdateIn(name="renamed")
    )

    assert forgotten == []


def test_delete_connection_missing_is_404(monkeypatch) -> None:
    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(get_connection=lambda session, cid: None),
    )

    with pytest.raises(HTTPException) as exc:
        routes.delete_connection(5, SESSION, ADMIN)
    assert exc.value.status_code == 404


def test_delete_default_connection_with_others_is_rejected(monkeypatch) -> None:
    default = _conn(1, is_default=True)
    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_connection=lambda session, cid: default,
            get_all_connections=lambda session: [default, _conn(2)],
        ),
    )

    with pytest.raises(BadRequestError):
        routes.delete_connection(1, SESSION, ADMIN)


def test_delete_connection_forgets_node_host_keys(monkeypatch, audits) -> None:
    """刪連線時清除各節點與入口主機釘選的 SSH host key，避免之後同位址
    的新節點因舊 key 不符被拒連。"""
    conn = _conn(1)
    forgotten: list[str] = []
    deleted: list[int] = []
    monkeypatch.setattr(routes, "forget_host_key", forgotten.append)
    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_connection=lambda session, cid: conn,
            get_all_connections=lambda session: [conn],
            delete_connection=lambda session, cid: deleted.append(cid),
        ),
    )
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(
            get_all_nodes=lambda session, **_kw: [
                SimpleNamespace(name="pve1", host="10.0.0.1"),
                SimpleNamespace(name="pve2", host="10.0.0.2"),
            ]
        ),
    )
    monkeypatch.setattr(routes, "_resource_vmids_on_connection", lambda *a, **k: [])
    monkeypatch.setattr(
        routes,
        "proxmox_storage_repo",
        SimpleNamespace(upsert_storages=lambda *a, **k: []),
    )

    result = routes.delete_connection(1, SESSION, ADMIN)

    assert result["success"] is True
    assert deleted == [1]
    assert forgotten == ["10.0.0.1", "10.0.0.2", "pve.example.com"]


def _connection_repo(monkeypatch, conn, *, password=None):
    def decrypt(c):
        if password is None:
            raise RuntimeError("cannot decrypt")
        return password

    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_connection=lambda session, cid: conn,
            get_decrypted_password=decrypt,
        ),
    )


def test_test_connection_missing_is_404(monkeypatch) -> None:
    _connection_repo(monkeypatch, None)

    with pytest.raises(HTTPException) as exc:
        routes.test_connection_by_id(5, SESSION, ADMIN)
    assert exc.value.status_code == 404


def test_test_connection_failure_is_reported(monkeypatch) -> None:
    _connection_repo(monkeypatch, _conn())

    result = routes.test_connection_by_id(1, SESSION, ADMIN)

    assert result.success is False
    assert "cannot decrypt" not in result.message


def test_sync_connection_missing_is_404(monkeypatch) -> None:
    _connection_repo(monkeypatch, None)

    with pytest.raises(HTTPException) as exc:
        routes.sync_connection(5, SESSION, ADMIN)
    assert exc.value.status_code == 404


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValueError("no nodes reported"), "no nodes reported"),
        (RuntimeError("tls handshake failed"), None),
    ],
)
def test_sync_connection_errors(monkeypatch, audits, error, expected) -> None:
    _connection_repo(monkeypatch, _conn())
    monkeypatch.setattr(
        routes.connection_sync_service, "sync_connection_inventory", _raise(error)
    )

    result = routes.sync_connection(1, SESSION, ADMIN)

    assert result.success is False
    assert result.nodes == []
    if expected:
        assert result.error == expected
    else:
        assert "tls" not in result.error
    assert audits.audit == []


def test_sync_connection_success(monkeypatch, audits) -> None:
    _connection_repo(monkeypatch, _conn())
    monkeypatch.setattr(
        routes.connection_sync_service,
        "sync_connection_inventory",
        lambda session, conn: ([_node("a"), _node("b", 2)], 4),
    )

    result = routes.sync_connection(1, SESSION, ADMIN)

    assert result.success is True
    assert [node.name for node in result.nodes] == ["a", "b"]
    assert result.storage_count == 4
    assert audits.invalidated == [True]
    assert "2 nodes, 4 storages" in audits.audit[0]["details"]


def test_sync_connection_reports_failed_nodes_as_warnings(monkeypatch, audits) -> None:
    """主同步成功但個別節點讀不到 Storage 時，回應要帶 warnings、稽核
    要記失敗節點，不可只回 success=True 讓管理員誤以為全部同步完成。"""
    from app.services.proxmox.connection_sync_service import SyncInventoryResult

    _connection_repo(monkeypatch, _conn())
    monkeypatch.setattr(
        routes.connection_sync_service,
        "sync_connection_inventory",
        lambda session, conn: SyncInventoryResult(
            [_node("a"), _node("b", 2)],
            3,
            failed_nodes={"pve2": "595 No route to host"},
        ),
    )

    result = routes.sync_connection(1, SESSION, ADMIN)

    assert result.success is True
    assert result.storage_count == 3
    assert len(result.warnings) == 1
    assert "pve2" in result.warnings[0]
    assert "595 No route to host" in result.warnings[0]
    assert "1 node(s) with storage errors: pve2" in audits.audit[0]["details"]


def test_sync_connection_reports_changed_hosts_as_warnings(monkeypatch, audits) -> None:
    """節點位址變動要進 warnings 並在稽核另外寫一段，不可混進 Storage
    錯誤的計數裡；位址變動依節點名稱排序。"""
    from app.services.proxmox.connection_sync_service import SyncInventoryResult

    _connection_repo(monkeypatch, _conn())
    monkeypatch.setattr(
        routes.connection_sync_service,
        "sync_connection_inventory",
        lambda session, conn: SyncInventoryResult(
            [_node("a"), _node("b", 2)],
            3,
            failed_nodes={"pve2": "595 No route to host"},
            changed_hosts={
                "pve2": ("10.0.0.2", "10.0.0.22"),
                "pve1": ("10.0.0.1", "10.0.0.11"),
            },
        ),
    )

    result = routes.sync_connection(1, SESSION, ADMIN)

    assert result.success is True
    assert len(result.warnings) == 3
    assert "pve2" in result.warnings[0] and "595 No route to host" in result.warnings[0]
    assert "pve1" in result.warnings[1] and "10.0.0.1" in result.warnings[1]
    assert "10.0.0.11" in result.warnings[1]
    assert "pve2" in result.warnings[2] and "10.0.0.22" in result.warnings[2]
    details = audits.audit[0]["details"]
    assert "1 node(s) with storage errors: pve2" in details
    assert "2 node(s) with storage errors" not in details
    assert "address changes" in details
    assert "pve1" in details and "pve2" in details


# ---------------------------------------------------------------------------
# connection create/update guards
# ---------------------------------------------------------------------------


def _connection_create(**overrides):
    values = {
        "name": "lab",
        "host": "pve.example.com",
        "user": "root@pam",
        "password": "secret",
    }
    values.update(overrides)
    return ProxmoxConnectionCreate(**values)


def _update_repo(monkeypatch, existing, all_conns, *, update_impl=None):
    calls: list[dict] = []

    def update_connection(session, cid, *, updates):
        calls.append({"cid": cid, "updates": updates})
        if update_impl is not None:
            return update_impl(session, cid, updates=updates)
        return existing

    monkeypatch.setattr(routes, "validate_ca_cert_pem", lambda pem: None)
    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_connection=lambda session, cid: existing,
            get_all_connections=lambda session: all_conns,
            update_connection=update_connection,
        ),
    )
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(get_all_nodes=lambda session, **_kw: []),
    )
    return calls


def test_create_connection_duplicate_name_is_conflict(monkeypatch, audits) -> None:
    created: list[dict] = []

    def create_connection(session, **kwargs):
        created.append(kwargs)
        return _existing_conn(name=kwargs["name"])

    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_all_connections=lambda session: [_existing_conn(name="機房A")],
            create_connection=create_connection,
        ),
    )
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(get_all_nodes=lambda session, **_kw: []),
    )

    with pytest.raises(ConflictError) as exc:
        routes.create_connection(SESSION, ADMIN, _connection_create(name="機房A"))
    assert exc.value.status_code == 409
    assert created == []


def test_create_connection_integrity_error_rolls_back(monkeypatch) -> None:
    session = _FakeSession()

    def create_connection(session, **_kwargs):
        raise IntegrityError("INSERT", {}, Exception("duplicate key"))

    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_all_connections=lambda session: [],
            create_connection=create_connection,
        ),
    )

    with pytest.raises(ConflictError):
        routes.create_connection(session, ADMIN, _connection_create())
    assert session.rollbacks == 1


def test_create_connection_success(monkeypatch, audits) -> None:
    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_all_connections=lambda session: [],
            create_connection=lambda session, **kwargs: _existing_conn(
                name=kwargs["name"], is_default=kwargs["is_default"]
            ),
        ),
    )
    monkeypatch.setattr(
        routes,
        "proxmox_node_repo",
        SimpleNamespace(get_all_nodes=lambda session, **_kw: []),
    )

    result = routes.create_connection(SESSION, ADMIN, _connection_create())

    assert result.name == "lab"
    assert result.is_default is True  # 第一筆自動成為預設
    assert audits.invalidated == [True]


def test_update_connection_duplicate_name_is_conflict(monkeypatch) -> None:
    existing = _existing_conn(1, name="lab")
    calls = _update_repo(
        monkeypatch, existing, [existing, _existing_conn(2, name="機房A")]
    )

    with pytest.raises(ConflictError) as exc:
        routes.update_connection(
            1, SESSION, ADMIN, ProxmoxConnectionUpdateIn(name="機房A")
        )
    assert exc.value.status_code == 409
    assert calls == []


def test_update_connection_integrity_error_rolls_back(monkeypatch) -> None:
    session = _FakeSession()
    existing = _existing_conn(1, name="lab")

    def _raise(_session, _cid, *, updates):
        raise IntegrityError("UPDATE", {}, Exception("duplicate key"))

    _update_repo(monkeypatch, existing, [existing], update_impl=_raise)

    with pytest.raises(ConflictError):
        routes.update_connection(
            1, session, ADMIN, ProxmoxConnectionUpdateIn(name="renamed")
        )
    assert session.rollbacks == 1


def test_update_connection_renaming_to_free_name_succeeds(monkeypatch, audits) -> None:
    existing = _existing_conn(1, name="lab")
    _update_repo(monkeypatch, existing, [existing])

    result = routes.update_connection(
        1, SESSION, ADMIN, ProxmoxConnectionUpdateIn(name="renamed")
    )

    assert result.name == "lab"  # mock 回傳現有物件，重點是沒被擋下
    assert audits.invalidated == [True]


def test_update_connection_unsetting_default_is_rejected(monkeypatch) -> None:
    existing = _existing_conn(1, is_default=True)
    calls = _update_repo(monkeypatch, existing, [existing])

    with pytest.raises(BadRequestError):
        routes.update_connection(
            1, SESSION, ADMIN, ProxmoxConnectionUpdateIn(is_default=False)
        )
    assert calls == []


def test_update_connection_unsetting_non_default_succeeds(monkeypatch, audits) -> None:
    existing = _existing_conn(1, is_default=False)
    _update_repo(monkeypatch, existing, [existing])

    result = routes.update_connection(
        1, SESSION, ADMIN, ProxmoxConnectionUpdateIn(is_default=False)
    )

    assert result.id == 1


@pytest.mark.parametrize(
    ("updates", "should_block"),
    [
        ({"host": "attacker.example"}, True),
        ({"host": "pve.example.com"}, False),
        ({"port": 8443}, True),
        ({"user": "admin@pam"}, True),
        ({"verify_ssl": False}, True),  # 現值 True：弱化 TLS 驗證
        ({"ca_cert": ""}, True),  # 清掉現有的 CA 憑證
        ({"verify_ssl": True}, False),  # 沒改變
        ({"host": "attacker.example", "password": "new-secret"}, False),
        ({"enabled": False}, False),
    ],
)
def test_reuses_stored_password_elsewhere(updates, should_block) -> None:
    existing = _existing_conn(verify_ssl=True, ca_cert="PEM")
    assert routes._reuses_stored_password_elsewhere(existing, updates) is should_block


def test_reuses_stored_password_allows_when_nothing_stored() -> None:
    existing = _existing_conn(encrypted_password=None)
    assert (
        routes._reuses_stored_password_elsewhere(existing, {"host": "attacker.example"})
        is False
    )


def test_update_connection_changing_host_without_password_is_rejected(
    monkeypatch,
) -> None:
    existing = _existing_conn()
    calls = _update_repo(monkeypatch, existing, [existing])

    with pytest.raises(BadRequestError):
        routes.update_connection(
            1, SESSION, ADMIN, ProxmoxConnectionUpdateIn(host="attacker.example")
        )
    assert calls == []


def test_update_connection_changing_host_with_password_succeeds(
    monkeypatch, audits
) -> None:
    existing = _existing_conn()
    _update_repo(monkeypatch, existing, [existing])

    result = routes.update_connection(
        1,
        SESSION,
        ADMIN,
        ProxmoxConnectionUpdateIn(host="attacker.example", password="new-secret"),
    )

    assert result.id == 1


# ---------------------------------------------------------------------------
# sync-now
# ---------------------------------------------------------------------------


def _all_connections(monkeypatch, connections):
    by_id = {c.id: c for c in connections}
    monkeypatch.setattr(
        routes,
        "proxmox_connection_repo",
        SimpleNamespace(
            get_all_connections=lambda session, *, enabled_only: connections,
            get_connection=lambda session, cid: by_id.get(cid),
        ),
    )


def test_sync_now_without_connections(monkeypatch) -> None:
    _all_connections(monkeypatch, [])

    result = routes.sync_now(SESSION, ADMIN)

    assert result.success is False
    assert result.error


def test_sync_now_collects_partial_errors(monkeypatch, audits) -> None:
    connections = [_conn(1, name="ok"), _conn(2, name="bad"), _conn(3, name="down")]
    _all_connections(monkeypatch, connections)

    def inventory(session, conn):
        if conn.name == "bad":
            raise ValueError("bad config")
        if conn.name == "down":
            raise RuntimeError("timeout")
        return [_node("a")], 3

    monkeypatch.setattr(
        routes.connection_sync_service, "sync_connection_inventory", inventory
    )

    result = routes.sync_now(SESSION, ADMIN)

    assert result.success is True
    assert [node.name for node in result.nodes] == ["a"]
    assert result.storage_count == 3
    assert result.error.startswith("bad config；")
    assert "down" in result.error
    assert "2 errors" in audits.audit[0]["details"]


def test_sync_now_reports_failed_nodes_as_warnings(monkeypatch, audits) -> None:
    """部分節點讀不到 Storage 時，sync-now 的 warnings 要帶失敗節點，
    主同步仍算成功（節點保留舊資料），稽核也要記。"""
    from app.services.proxmox.connection_sync_service import SyncInventoryResult

    _all_connections(monkeypatch, [_conn(1, name="ok")])
    monkeypatch.setattr(
        routes.connection_sync_service,
        "sync_connection_inventory",
        lambda session, conn: SyncInventoryResult(
            [_node("a")],
            3,
            failed_nodes={"pve2": "timeout"},
        ),
    )

    result = routes.sync_now(SESSION, ADMIN)

    assert result.success is True
    assert result.storage_count == 3
    assert result.error is None
    assert len(result.warnings) == 1
    assert "pve2" in result.warnings[0]
    assert "timeout" in result.warnings[0]
    assert "1 node(s) with storage errors" in audits.audit[0]["details"]


def test_sync_now_reports_changed_hosts_as_warnings(monkeypatch, audits) -> None:
    """sync-now 的位址變動也要進 warnings，稽核的 storage 錯誤計數
    不可把位址變動算進去。"""
    from app.services.proxmox.connection_sync_service import SyncInventoryResult

    _all_connections(monkeypatch, [_conn(1, name="ok")])
    monkeypatch.setattr(
        routes.connection_sync_service,
        "sync_connection_inventory",
        lambda session, conn: SyncInventoryResult(
            [_node("a")],
            3,
            failed_nodes={"pve2": "timeout"},
            changed_hosts={"pve1": ("10.0.0.1", "10.0.0.11")},
        ),
    )

    result = routes.sync_now(SESSION, ADMIN)

    assert result.success is True
    assert len(result.warnings) == 2
    assert "pve2" in result.warnings[0] and "timeout" in result.warnings[0]
    assert "pve1" in result.warnings[1] and "10.0.0.11" in result.warnings[1]
    details = audits.audit[0]["details"]
    assert "1 node(s) with storage errors" in details
    assert "2 node(s) with storage errors" not in details
    assert "address changes" in details


def test_sync_now_all_failed(monkeypatch, audits) -> None:
    _all_connections(monkeypatch, [_conn(1, name="bad")])
    monkeypatch.setattr(
        routes.connection_sync_service,
        "sync_connection_inventory",
        _raise(ValueError("bad config")),
    )

    result = routes.sync_now(SESSION, ADMIN)

    assert result.success is False
    assert result.error == "bad config"
    assert audits.invalidated == [True]


def test_sync_now_rolls_back_after_db_error_and_continues(monkeypatch, audits) -> None:
    # 第一條撞到資料庫錯誤（flush 失敗後 session 必須 rollback 才能再用），
    # 第二條仍要同步成功，而且錯誤訊息要用進迴圈前記下的名稱。
    session = _FakeSession()
    _all_connections(monkeypatch, [_conn(1, name="bad"), _conn(2, name="ok")])

    def inventory(_session, conn):
        if conn.id == 1:
            raise IntegrityError("INSERT", {}, Exception("duplicate node name"))
        return [_node("a")], 3

    monkeypatch.setattr(
        routes.connection_sync_service, "sync_connection_inventory", inventory
    )

    result = routes.sync_now(session, ADMIN)

    assert result.success is True
    assert [node.name for node in result.nodes] == ["a"]
    assert result.storage_count == 3
    assert "bad" in result.error
    assert session.rollbacks == 1
    assert "1 errors" in audits.audit[0]["details"]


def test_sync_now_rolls_back_after_value_error_and_continues(
    monkeypatch, audits
) -> None:
    session = _FakeSession()
    _all_connections(monkeypatch, [_conn(1, name="bad"), _conn(2, name="ok")])

    def inventory(_session, conn):
        if conn.id == 1:
            raise ValueError("bad config")
        return [_node("a")], 3

    monkeypatch.setattr(
        routes.connection_sync_service, "sync_connection_inventory", inventory
    )

    result = routes.sync_now(session, ADMIN)

    assert result.success is True
    assert [node.name for node in result.nodes] == ["a"]
    assert result.error == "bad config"
    assert session.rollbacks == 1
