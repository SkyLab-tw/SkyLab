"""LDAP 登入業務邏輯測試（mock 目錄層與 DB 存取，不連真實 LDAP）。"""

import uuid
from types import SimpleNamespace

import pytest

from app.exceptions import (
    AuthenticationError,
    BadRequestError,
    UpstreamServiceError,
)
from app.infrastructure.ldap import LdapUserInfo
from app.models import UserRole
from app.services.user import ldap_auth_service, user_service
from app.services.user.ldap_auth_service import _role_from_groups

TEACHER_DN = "CN=Teachers,OU=Groups,DC=campus,DC=edu"
ADMIN_DN = "CN=Admins,OU=Groups,DC=campus,DC=edu"


def _config(**overrides: object) -> SimpleNamespace:
    values: dict = {
        "enabled": True,
        "auto_create_users": True,
        "teacher_group_dn": TEACHER_DN,
        "admin_group_dn": ADMIN_DN,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _info(**overrides: object) -> LdapUserInfo:
    values: dict = {
        "dn": "uid=stu1,ou=people,dc=campus,dc=edu",
        "email": "stu1@campus.edu",
        "full_name": "學生一",
        "groups": [],
    }
    values.update(overrides)
    return LdapUserInfo(**values)  # type: ignore[arg-type]


class _ExecResult:
    def __init__(self, value: int) -> None:
        self._value = value

    def one(self) -> int:
        return self._value


class _FakeSession:
    """login_ldap 只用 session 傳遞給被 mock 掉的函式，本身不需行為。"""

    def __init__(self, other_active_admins: int = 1) -> None:
        self.other_active_admins = other_active_admins

    def add(self, obj: object) -> None:
        self.added = obj

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def refresh(self, obj: object) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()  # type: ignore[attr-defined]

    def exec(self, _statement: object) -> _ExecResult:
        return _ExecResult(self.other_active_admins)


@pytest.fixture()
def patched(monkeypatch: pytest.MonkeyPatch) -> dict:
    """預設樁：enabled 設定、無本地帳號、audit 記到 list。"""
    calls: dict = {"audit": []}
    def _fake_get_ldap_config(*, session):
        return _config()

    monkeypatch.setattr(ldap_auth_service, "get_ldap_config", _fake_get_ldap_config)
    monkeypatch.setattr(
        ldap_auth_service.user_repo,
        "get_user_by_email",
        lambda *, session, email: None,
    )
    monkeypatch.setattr(
        ldap_auth_service.audit_service,
        "log_action",
        lambda **kwargs: calls["audit"].append(kwargs),
    )
    monkeypatch.setattr(
        ldap_auth_service,
        "create_token_pair",
        lambda user: SimpleNamespace(access_token="a", refresh_token="r"),
    )
    return calls


def test_disabled_config_rejects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ldap_auth_service,
        "get_ldap_config",
        lambda *, session: _config(enabled=False),
    )
    with pytest.raises(BadRequestError):
        ldap_auth_service.login_ldap(
            session=_FakeSession(), username="stu1", password="pw"  # type: ignore[arg-type]
        )


def test_auto_create_student(
    monkeypatch: pytest.MonkeyPatch, patched: dict
) -> None:
    monkeypatch.setattr(
        ldap_auth_service.ldap_client,
        "authenticate_user",
        lambda config, username, password: _info(),
    )
    session = _FakeSession()
    token = ldap_auth_service.login_ldap(
        session=session, username="stu1", password="pw"  # type: ignore[arg-type]
    )
    assert token.access_token == "a"
    created = session.added
    assert created.email == "stu1@campus.edu"
    assert created.role == UserRole.student
    actions = [c["action"] for c in patched["audit"]]
    assert any("success" in str(a) for a in actions)


def test_admin_group_maps_role(
    monkeypatch: pytest.MonkeyPatch, patched: dict
) -> None:
    monkeypatch.setattr(
        ldap_auth_service.ldap_client,
        "authenticate_user",
        lambda config, username, password: _info(groups=[ADMIN_DN.lower()]),
    )
    session = _FakeSession()
    ldap_auth_service.login_ldap(
        session=session, username="boss", password="pw"  # type: ignore[arg-type]
    )
    assert session.added.role == UserRole.admin


def test_no_auto_create_rejects(
    monkeypatch: pytest.MonkeyPatch, patched: dict
) -> None:
    monkeypatch.setattr(
        ldap_auth_service,
        "get_ldap_config",
        lambda *, session: _config(auto_create_users=False),
    )
    monkeypatch.setattr(
        ldap_auth_service.ldap_client,
        "authenticate_user",
        lambda config, username, password: _info(),
    )
    with pytest.raises(BadRequestError):
        ldap_auth_service.login_ldap(
            session=_FakeSession(), username="stu1", password="pw"  # type: ignore[arg-type]
        )
    actions = [c["action"] for c in patched["audit"]]
    assert any("failed" in str(a) for a in actions)


def test_invalid_credentials_propagates(
    monkeypatch: pytest.MonkeyPatch, patched: dict
) -> None:
    def _raise(config, username, password):
        raise AuthenticationError("帳號或密碼錯誤")

    monkeypatch.setattr(
        ldap_auth_service.ldap_client, "authenticate_user", _raise
    )
    with pytest.raises(AuthenticationError):
        ldap_auth_service.login_ldap(
            session=_FakeSession(), username="stu1", password="bad"  # type: ignore[arg-type]
        )
    actions = [c["action"] for c in patched["audit"]]
    assert any("failed" in str(a) for a in actions)


def test_server_error_propagates(
    monkeypatch: pytest.MonkeyPatch, patched: dict
) -> None:
    def _raise(config, username, password):
        raise UpstreamServiceError("無法連線 LDAP 伺服器")

    monkeypatch.setattr(
        ldap_auth_service.ldap_client, "authenticate_user", _raise
    )
    with pytest.raises(UpstreamServiceError):
        ldap_auth_service.login_ldap(
            session=_FakeSession(), username="stu1", password="pw"  # type: ignore[arg-type]
        )


def test_inactive_existing_user_rejected(
    monkeypatch: pytest.MonkeyPatch, patched: dict
) -> None:
    existing = SimpleNamespace(
        id=uuid.uuid4(), email="stu1@campus.edu", is_active=False,
        auth_source="ldap", registration_status="approved", deleted_at=None,
    )
    monkeypatch.setattr(
        ldap_auth_service.user_repo,
        "get_user_by_email",
        lambda *, session, email: existing,
    )
    monkeypatch.setattr(
        ldap_auth_service.ldap_client,
        "authenticate_user",
        lambda config, username, password: _info(),
    )
    with pytest.raises(BadRequestError):
        ldap_auth_service.login_ldap(
            session=_FakeSession(), username="stu1", password="pw"  # type: ignore[arg-type]
        )


def test_role_from_groups_case_insensitive() -> None:
    assert (
        _role_from_groups(
            [TEACHER_DN.upper()],
            teacher_group_dn=TEACHER_DN,
            admin_group_dn=ADMIN_DN,
        )
        == UserRole.teacher
    )
    assert (
        _role_from_groups([], teacher_group_dn=TEACHER_DN, admin_group_dn=ADMIN_DN)
        == UserRole.student
    )


def _ldap_user(role: UserRole) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        email="u@campus.edu",
        auth_source="ldap",
        role=role,
        is_active=True,
    )


def _sync(
    monkeypatch: pytest.MonkeyPatch, user, *, groups, config, other_active_admins=1
):
    audit: list = []

    def _update(*, session, db_user, user_in):
        db_user.role = user_in.role
        return db_user

    monkeypatch.setattr(ldap_auth_service.user_repo, "update_user", _update)
    monkeypatch.setattr(
        ldap_auth_service.audit_service,
        "log_action",
        lambda **kwargs: audit.append(kwargs),
    )
    ldap_auth_service._sync_role_from_directory(
        session=_FakeSession(other_active_admins=other_active_admins),
        user=user,
        config=config,
        info=_info(groups=groups),
    )
    return audit


def test_admin_removed_from_admin_group_is_demoted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有設定 admin 群組時角色以目錄為準：移出群組就撤權。"""
    user = _ldap_user(UserRole.admin)
    _sync(monkeypatch, user, groups=[TEACHER_DN], config=_config())
    assert user.role == UserRole.teacher


def test_admin_kept_when_no_admin_group_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """沒有 admin 群組時目錄無法表達管理員，手動指定的 admin 不被降級。"""
    user = _ldap_user(UserRole.admin)
    _sync(monkeypatch, user, groups=[], config=_config(admin_group_dn=None))
    assert user.role == UserRole.admin


def test_last_active_admin_kept_and_audited(monkeypatch: pytest.MonkeyPatch) -> None:
    """最後一位啟用中的管理員移出 admin 群組時不降級，並寫稽核。"""
    user = _ldap_user(UserRole.admin)
    audit = _sync(
        monkeypatch, user, groups=[], config=_config(), other_active_admins=0
    )
    assert user.role == UserRole.admin
    assert audit
    assert audit[0]["action"].value == "user_update"
    assert "last active admin" in audit[0]["details"]


def test_last_admin_check_locks_before_counting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """最後管理員檢查要先搶 advisory lock 再計數，避免兩位管理員同時被降級。"""
    calls: list[str] = []

    def _lock(session: object) -> None:
        calls.append("lock")

    def _count(session: object, *, exclude_user_id: object) -> int:
        calls.append("count")
        return 0

    monkeypatch.setattr(user_service, "_lock_last_admin_check", _lock)
    monkeypatch.setattr(user_service, "_other_active_admin_count", _count)
    user = _ldap_user(UserRole.admin)
    _sync(monkeypatch, user, groups=[], config=_config())
    assert calls == ["lock", "count"]
    assert user.role == UserRole.admin


def test_role_change_writes_audit(monkeypatch: pytest.MonkeyPatch) -> None:
    """角色異動（非最後管理員）要寫稽核，記錄前後角色。"""
    user = _ldap_user(UserRole.admin)
    audit = _sync(
        monkeypatch, user, groups=[TEACHER_DN], config=_config(), other_active_admins=1
    )
    assert user.role == UserRole.teacher
    assert audit
    assert audit[0]["action"].value == "user_update"
    assert "admin -> teacher" in audit[0]["details"]


def test_teacher_kept_when_no_teacher_group_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """沒設定 teacher 群組時目錄無法表達教師，手動指定的 teacher 不被降級。"""
    user = _ldap_user(UserRole.teacher)
    _sync(monkeypatch, user, groups=[], config=_config(teacher_group_dn=None))
    assert user.role == UserRole.teacher


def test_teacher_promoted_to_admin_without_teacher_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """沒設定 teacher 群組時，仍可依管理員群組把老師升級為管理員。"""
    user = _ldap_user(UserRole.teacher)
    _sync(
        monkeypatch,
        user,
        groups=[ADMIN_DN],
        config=_config(teacher_group_dn=None),
    )
    assert user.role == UserRole.admin


def test_teacher_demoted_when_teacher_group_configured_but_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有設定 teacher 群組時，不在群組裡的老師照舊降回學生。"""
    user = _ldap_user(UserRole.teacher)
    _sync(monkeypatch, user, groups=[], config=_config())
    assert user.role == UserRole.student


def test_first_login_race_uses_existing_account(
    monkeypatch: pytest.MonkeyPatch, patched: dict
) -> None:
    """兩個首次登入同時建帳：後到的撞唯一索引後重查既有帳號並登入成功。"""
    from sqlalchemy.exc import IntegrityError

    existing = SimpleNamespace(
        id=uuid.uuid4(),
        email="stu1@campus.edu",
        is_active=True,
        auth_source="ldap",
        registration_status="approved",
        deleted_at=None,
        role=UserRole.student,
        totp_enabled=False,
    )
    lookups = {"count": 0}

    def _lookup(*, session, email):
        lookups["count"] += 1
        return None if lookups["count"] == 1 else existing

    class _RaceSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.commits = 0

        def commit(self) -> None:
            self.commits += 1
            if self.commits == 1:
                raise IntegrityError("INSERT", {}, Exception("duplicate key"))

    monkeypatch.setattr(ldap_auth_service.user_repo, "get_user_by_email", _lookup)
    monkeypatch.setattr(
        ldap_auth_service.ldap_client,
        "authenticate_user",
        lambda config, username, password: _info(),
    )
    token = ldap_auth_service.login_ldap(
        session=_RaceSession(), username="stu1", password="pw"  # type: ignore[arg-type]
    )
    assert token.access_token == "a"
    assert lookups["count"] == 2


def _real_session():
    from sqlmodel import Session, create_engine

    return Session(create_engine("sqlite://"))


def test_login_releases_read_transaction_before_authenticate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等目錄期間先歸還讀取交易，再呼叫 authenticate_user。"""
    order: list[str] = []
    existing = SimpleNamespace(
        id=uuid.uuid4(),
        email="stu1@campus.edu",
        is_active=True,
        auth_source="ldap",
        registration_status="approved",
        deleted_at=None,
        role=UserRole.student,
        totp_enabled=False,
    )
    monkeypatch.setattr(
        ldap_auth_service, "get_ldap_config", lambda *, session: _config()
    )
    monkeypatch.setattr(
        ldap_auth_service, "_release_read_transaction", lambda session: order.append("release")
    )
    monkeypatch.setattr(
        ldap_auth_service.user_repo,
        "get_user_by_email",
        lambda *, session, email: existing,
    )
    monkeypatch.setattr(
        ldap_auth_service.ldap_client,
        "authenticate_user",
        lambda config, username, password: order.append("authenticate") or _info(),
    )
    monkeypatch.setattr(
        ldap_auth_service.audit_service,
        "log_action",
        lambda **kwargs: None,
    )
    monkeypatch.setattr(
        ldap_auth_service,
        "create_token_pair",
        lambda user: SimpleNamespace(access_token="a", refresh_token="r"),
    )
    ldap_auth_service.login_ldap(
        session=_real_session(), username="stu1", password="pw"  # type: ignore[arg-type]
    )
    assert order == ["release", "authenticate"]


def test_test_config_releases_read_transaction_before_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """test_config 測 service bind 前也先歸還讀取交易。"""
    order: list[str] = []
    monkeypatch.setattr(
        ldap_auth_service, "get_ldap_config", lambda *, session: _config()
    )
    monkeypatch.setattr(
        ldap_auth_service, "_release_read_transaction", lambda session: order.append("release")
    )
    monkeypatch.setattr(
        ldap_auth_service.ldap_client,
        "test_bind",
        lambda config: order.append("bind"),
    )
    result = ldap_auth_service.test_config(_real_session())  # type: ignore[arg-type]
    assert result.ok is True
    assert order == ["release", "bind"]
