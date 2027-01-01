"""Coverage tests for app.services.system.setup_service (and its package)."""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.exceptions import BadRequestError, ConflictError, PermissionDeniedError
from app.services import system as system_pkg
from app.services.system import setup_service as svc


class _FakeSession:
    def __init__(self, get_result=None):
        self.get_result = get_result
        self.rolled_back = False

    def add(self, obj):
        pass

    def commit(self):
        pass

    def refresh(self, obj):
        pass

    def rollback(self):
        self.rolled_back = True

    def get(self, model, key):
        return self.get_result


@pytest.fixture
def audits(monkeypatch):
    calls: list = []
    monkeypatch.setattr(svc.audit_service, "log_action", lambda **kw: calls.append(kw))
    return calls


@pytest.fixture
def open_state(monkeypatch):
    # 管理員尚未建立：後續步驟在沒有身分的情況下也能走（ensure_setup_actor
    # 會先呼叫被替換的 ensure_setup_open，看到 admin_user_id 為 None 就放行）
    state = SimpleNamespace(completed=False, admin_user_id=None)
    monkeypatch.setattr(svc, "ensure_setup_open", lambda *, session: state)
    return state


def test_package_getattr():
    assert system_pkg.setup_service is svc
    with pytest.raises(AttributeError):
        _ = system_pkg.does_not_exist


def test_takeover_keeps_new_full_name_and_skips_missing_default_admin(
    monkeypatch, audits, open_state
):
    # 接管是第一步：管理員還沒設定過。open_state 帶 admin_user_id 是給
    # proxmox／complete 測試用的，這裡改回未設定。
    monkeypatch.setattr(
        svc,
        "ensure_setup_open",
        lambda *, session: SimpleNamespace(completed=False, admin_user_id=None),
    )
    monkeypatch.setattr(svc, "ensure_password_complexity", lambda _p: None)
    existing = SimpleNamespace(
        id=uuid.uuid4(),
        email="boss@example.com",
        full_name="Old",
        is_superuser=True,
    )

    def by_email(*, session, email):
        return existing if email == existing.email else None

    monkeypatch.setattr(svc.user_repo, "get_user_by_email", by_email)
    updates: list = []

    def update_user(*, session, db_user, user_in):
        updates.append(user_in)
        db_user.full_name = user_in.full_name
        return db_user

    monkeypatch.setattr(svc.user_repo, "update_user", update_user)
    admins: list = []
    monkeypatch.setattr(
        svc.system_setup_repo,
        "set_admin_user",
        lambda *, session, user_id: admins.append(user_id),
    )
    assert existing.email != settings.FIRST_SUPERUSER

    result = svc.configure_admin(
        session=_FakeSession(),  # type: ignore[arg-type]
        data=svc.SetupAdminCreate(
            email="boss@example.com",
            full_name="New Name",
            password="Str0ng!Passw0rd",
        ),
    )
    assert result.created is False
    assert result.full_name == "New Name"
    assert result.default_admin_disabled is False
    assert updates[0].full_name == "New Name"
    assert admins == [existing.id]
    assert "took over" in audits[0]["details"]


def test_configure_admin_rejects_second_call_once_admin_is_set(monkeypatch):
    # 第一步已建好管理員後，再呼叫 /setup/admin（新信箱建帳號或接管改密碼）
    # 都要被擋下，且不能查到任何帳號。
    monkeypatch.setattr(
        svc,
        "ensure_setup_open",
        lambda *, session: SimpleNamespace(completed=False, admin_user_id=uuid.uuid4()),
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("admin 已設定時不該再查帳號")

    monkeypatch.setattr(svc.user_repo, "get_user_by_email", forbidden)
    monkeypatch.setattr(svc.user_repo, "create_user", forbidden)
    monkeypatch.setattr(svc.user_repo, "update_user", forbidden)
    with pytest.raises(PermissionDeniedError):
        svc.configure_admin(
            session=_FakeSession(),  # type: ignore[arg-type]
            data=svc.SetupAdminCreate(
                email="attacker@example.com",
                password="Str0ng!Passw0rd",
            ),
        )


def test_ensure_setup_actor_requires_the_setup_admin(monkeypatch):
    admin_id = uuid.uuid4()
    monkeypatch.setattr(
        svc,
        "ensure_setup_open",
        lambda *, session: SimpleNamespace(completed=False, admin_user_id=admin_id),
    )
    # 管理員已建立後：匿名、其他帳號、非超級使用者都擋下
    with pytest.raises(PermissionDeniedError):
        svc.ensure_setup_actor(session=_FakeSession(), actor=None)
    with pytest.raises(PermissionDeniedError):
        svc.ensure_setup_actor(
            session=_FakeSession(),
            actor=SimpleNamespace(id=uuid.uuid4(), is_superuser=True, is_active=True),
        )
    with pytest.raises(PermissionDeniedError):
        svc.ensure_setup_actor(
            session=_FakeSession(),
            actor=SimpleNamespace(id=admin_id, is_superuser=False, is_active=True),
        )
    state = svc.ensure_setup_actor(
        session=_FakeSession(),
        actor=SimpleNamespace(id=admin_id, is_superuser=True, is_active=True),
    )
    assert state.admin_user_id == admin_id


def test_ensure_setup_actor_allows_anonymous_before_admin_exists(monkeypatch):
    monkeypatch.setattr(
        svc,
        "ensure_setup_open",
        lambda *, session: SimpleNamespace(completed=False, admin_user_id=None),
    )
    state = svc.ensure_setup_actor(session=_FakeSession(), actor=None)
    assert state.admin_user_id is None


def test_configure_proxmox_requires_setup_admin_actor(monkeypatch, open_state):
    admin_id = uuid.uuid4()
    monkeypatch.setattr(
        svc,
        "ensure_setup_open",
        lambda *, session: SimpleNamespace(completed=False, admin_user_id=admin_id),
    )
    with pytest.raises(PermissionDeniedError):
        svc.configure_proxmox(
            session=_FakeSession(),  # type: ignore[arg-type]
            data=_proxmox_data(),  # type: ignore[arg-type]
        )


def test_collect_storages_skips_unreachable_node(monkeypatch):
    def storages(_client, node_name):
        if node_name == "down":
            raise RuntimeError("timeout")
        return [{"storage": "local"}]

    monkeypatch.setattr(svc, "list_node_storages", storages)
    monkeypatch.setattr(
        svc.connection_sync_service, "is_usable_storage", lambda st: True
    )
    monkeypatch.setattr(
        svc.connection_sync_service,
        "storage_row_from_pve",
        lambda node, st: {
            "storage": st["storage"],
            "storage_type": "dir",
            "can_iso": True,
            "can_vm": True,
            "can_lxc": True,
            "is_shared": False,
            "avail_gb": 10.0,
        },
    )
    result, failed = svc._collect_storages(object(), ["down", "up"])
    assert [(s.storage, s.nodes) for s in result] == [("local", ["up"])]
    assert failed == ["down"]


def test_collect_storages_reports_all_nodes_failed(monkeypatch):
    def boom(_client, _node_name):
        raise RuntimeError("timeout")

    monkeypatch.setattr(svc, "list_node_storages", boom)
    result, failed = svc._collect_storages(object(), ["pve1", "pve2"])
    assert result == []
    assert failed == ["pve1", "pve2"]


def _proxmox_data():
    return SimpleNamespace(
        is_default=True,
        name="lab",
        host="pve.example.com",
        port=8006,
        user="root@pam",
        password="pw",
        verify_ssl=False,
        ca_cert=None,
        api_timeout=30,
        pool_name=None,
        iso_storage=None,
        backup_storage=None,
        task_check_interval=2,
        gateway_ip=None,
        default_node=None,
        enabled=True,
    )


@pytest.fixture
def proxmox_repo(monkeypatch):
    monkeypatch.setattr(svc, "validate_ca_cert_pem", lambda _pem: None)
    monkeypatch.setattr(
        svc.proxmox_connection_repo, "get_all_connections", lambda _s: []
    )
    monkeypatch.setattr(
        svc.proxmox_connection_repo,
        "create_connection",
        lambda _s, **kw: SimpleNamespace(id=1, name=kw["name"], host=kw["host"]),
    )
    invalidations: list = []
    monkeypatch.setattr(
        svc, "invalidate_proxmox_client", lambda: invalidations.append(1)
    )
    return invalidations


def test_configure_proxmox_rejects_duplicate_name(monkeypatch, audits, open_state):
    monkeypatch.setattr(svc, "validate_ca_cert_pem", lambda _pem: None)
    monkeypatch.setattr(
        svc.proxmox_connection_repo,
        "get_all_connections",
        lambda _s: [SimpleNamespace(id=1, name="lab", host="pve.example.com")],
    )

    def forbidden(*args, **kwargs):
        raise AssertionError("同名連線存在時不該再建立")

    monkeypatch.setattr(svc.proxmox_connection_repo, "create_connection", forbidden)
    with pytest.raises(ConflictError):
        svc.configure_proxmox(
            session=_FakeSession(),  # type: ignore[arg-type]
            data=_proxmox_data(),  # type: ignore[arg-type]
        )
    assert audits == []


def test_configure_proxmox_converts_integrity_error_to_conflict(
    monkeypatch, audits, open_state
):
    monkeypatch.setattr(svc, "validate_ca_cert_pem", lambda _pem: None)
    monkeypatch.setattr(
        svc.proxmox_connection_repo, "get_all_connections", lambda _s: []
    )

    def race(*args, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("duplicate name"))

    monkeypatch.setattr(svc.proxmox_connection_repo, "create_connection", race)
    session = _FakeSession()
    with pytest.raises(ConflictError):
        svc.configure_proxmox(
            session=session,  # type: ignore[arg-type]
            data=_proxmox_data(),  # type: ignore[arg-type]
        )
    assert session.rolled_back is True


def test_configure_proxmox_accepts_setup_admin_actor(monkeypatch, audits, proxmox_repo):
    admin_id = uuid.uuid4()
    monkeypatch.setattr(
        svc,
        "ensure_setup_open",
        lambda *, session: SimpleNamespace(completed=False, admin_user_id=admin_id),
    )
    monkeypatch.setattr(
        svc.connection_sync_service, "sync_connection_inventory", lambda _s, _c: ([], 0)
    )
    result = svc.configure_proxmox(
        session=_FakeSession(),  # type: ignore[arg-type]
        data=_proxmox_data(),  # type: ignore[arg-type]
        actor=SimpleNamespace(id=admin_id, is_superuser=True, is_active=True),
    )
    assert result.name == "lab"
    assert result.sync_error is None


def test_configure_proxmox_reports_generic_sync_failure(
    monkeypatch, audits, open_state, proxmox_repo
):
    def boom(_s, _conn):
        raise RuntimeError("network")

    monkeypatch.setattr(svc.connection_sync_service, "sync_connection_inventory", boom)
    result = svc.configure_proxmox(
        session=_FakeSession(),  # type: ignore[arg-type]
        data=_proxmox_data(),  # type: ignore[arg-type]
    )
    assert result.nodes == []
    assert result.sync_error
    assert proxmox_repo == [1]
    assert "sync error" in audits[0]["details"]


def test_configure_proxmox_refreshes_client_after_sync(
    monkeypatch, audits, open_state, proxmox_repo
):
    node = SimpleNamespace(
        id=3,
        name="pve1",
        host="10.0.0.1",
        port=8006,
        is_primary=True,
        is_online=True,
        last_checked=datetime(2026, 1, 1, tzinfo=timezone.utc),
        priority=1,
        enabled=True,
    )
    monkeypatch.setattr(
        svc.connection_sync_service,
        "sync_connection_inventory",
        lambda _s, _conn: ([node], 2),
    )
    result = svc.configure_proxmox(
        session=_FakeSession(),  # type: ignore[arg-type]
        data=_proxmox_data(),  # type: ignore[arg-type]
    )
    assert [n.name for n in result.nodes] == ["pve1"]
    assert result.storage_count == 2
    assert result.sync_error is None
    assert proxmox_repo == [1, 1]


def test_configure_proxmox_reports_failed_nodes_in_sync_error(
    monkeypatch, audits, open_state, proxmox_repo
):
    """主同步成功但個別節點讀不到 Storage 時，sync_error 要帶上失敗節點，
    否則精靈會讓管理員誤以為所有節點的 Storage 都已同步好。"""
    from app.services.proxmox.connection_sync_service import SyncInventoryResult

    node = SimpleNamespace(
        id=3,
        name="pve1",
        host="10.0.0.1",
        port=8006,
        is_primary=True,
        is_online=True,
        last_checked=datetime(2026, 1, 1, tzinfo=timezone.utc),
        priority=1,
        enabled=True,
    )
    monkeypatch.setattr(
        svc.connection_sync_service,
        "sync_connection_inventory",
        lambda _s, _conn: SyncInventoryResult(
            [node], 2, failed_nodes={"pve2": "timeout"}
        ),
    )
    result = svc.configure_proxmox(
        session=_FakeSession(),  # type: ignore[arg-type]
        data=_proxmox_data(),  # type: ignore[arg-type]
    )
    assert [n.name for n in result.nodes] == ["pve1"]
    assert result.storage_count == 2
    assert result.sync_error
    assert "pve2" in result.sync_error
    assert "timeout" in result.sync_error
    assert "sync error" in audits[0]["details"]


def test_configure_proxmox_first_connection_is_default_even_when_request_says_no(
    monkeypatch, audits, open_state
):
    """沒有既有連線時，第一筆即使請求寫 is_default=False 也要成為預設連線。"""
    data = _proxmox_data()
    data.is_default = False
    created: list = []

    def create_connection(_session, **kwargs):
        created.append(kwargs)
        return SimpleNamespace(id=1, name=kwargs["name"], host=kwargs["host"])

    monkeypatch.setattr(svc, "validate_ca_cert_pem", lambda _pem: None)
    monkeypatch.setattr(
        svc.proxmox_connection_repo, "get_all_connections", lambda _s: []
    )
    monkeypatch.setattr(
        svc.proxmox_connection_repo, "create_connection", create_connection
    )
    monkeypatch.setattr(svc, "invalidate_proxmox_client", lambda: None)
    monkeypatch.setattr(
        svc.connection_sync_service, "sync_connection_inventory", lambda _s, _c: ([], 0)
    )

    svc.configure_proxmox(session=_FakeSession(), data=data)  # type: ignore[arg-type]

    assert len(created) == 1
    assert created[0]["is_default"] is True


def test_configure_proxmox_later_connection_keeps_requested_non_default(
    monkeypatch, audits, open_state
):
    """已有連線時，請求寫 is_default=False 就照請求存，不能一律設為預設。"""
    data = _proxmox_data()
    data.is_default = False
    created: list = []

    def create_connection(_session, **kwargs):
        created.append(kwargs)
        return SimpleNamespace(id=2, name=kwargs["name"], host=kwargs["host"])

    monkeypatch.setattr(svc, "validate_ca_cert_pem", lambda _pem: None)
    monkeypatch.setattr(
        svc.proxmox_connection_repo,
        "get_all_connections",
        lambda _s: [SimpleNamespace(id=1, name="existing", host="pve.example.com")],
    )
    monkeypatch.setattr(
        svc.proxmox_connection_repo, "create_connection", create_connection
    )
    monkeypatch.setattr(svc, "invalidate_proxmox_client", lambda: None)
    monkeypatch.setattr(
        svc.connection_sync_service, "sync_connection_inventory", lambda _s, _c: ([], 0)
    )

    svc.configure_proxmox(session=_FakeSession(), data=data)  # type: ignore[arg-type]

    assert len(created) == 1
    assert created[0]["is_default"] is False


@pytest.mark.parametrize(
    "admin",
    [
        None,
        SimpleNamespace(is_active=False, is_superuser=True),
        SimpleNamespace(is_active=True, is_superuser=False),
    ],
)
def test_complete_rejects_unusable_admin(monkeypatch, admin):
    admin_id = uuid.uuid4()
    monkeypatch.setattr(
        svc,
        "ensure_setup_actor",
        lambda *, session, actor=None: SimpleNamespace(
            completed=False, admin_user_id=admin_id
        ),
    )
    actor = SimpleNamespace(id=admin_id, is_superuser=True, is_active=True)
    with pytest.raises(BadRequestError):
        svc.complete(session=_FakeSession(admin), actor=actor)  # type: ignore[arg-type]
