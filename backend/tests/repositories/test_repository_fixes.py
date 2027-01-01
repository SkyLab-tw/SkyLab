"""回歸：使用者降級、LDAP 群組 DN 清空、殭屍任務訊息。"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import pytest

from app.models import LdapConfig, User, UserRole
from app.repositories import ldap_config as ldap_config_repo
from app.repositories import user as user_repo
from app.schemas import UserUpdate


def _noop_context():
    yield


class _FlushSession:
    def __init__(self) -> None:
        self.executed: list[Any] = []

    def add(self, _obj: Any) -> None:
        """測試替身。"""

    def flush(self) -> None:
        """測試替身。"""

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> None:
        self.executed.append(statement)

    @property
    def no_autoflush(self):
        return contextmanager(_noop_context)()


def _admin() -> User:
    return User(
        email="admin@example.com",
        hashed_password="x",
        role=UserRole.admin,
        token_version=3,
    )


# ─── 管理員可以被降級 ────────────────────────────────────────────────


@pytest.mark.parametrize("new_role", [UserRole.teacher, UserRole.student])
def test_update_user_role_only_demotes_admin(new_role: UserRole) -> None:
    user = _admin()

    user_repo.update_user(
        session=_FlushSession(),  # type: ignore[arg-type]
        db_user=user,
        user_in=UserUpdate(role=new_role),
    )

    assert user.role == new_role
    assert user.is_superuser is False
    assert user.token_version == 4


def test_update_user_without_role_keeps_admin() -> None:
    user = _admin()

    user_repo.update_user(
        session=_FlushSession(),  # type: ignore[arg-type]
        db_user=user,
        user_in=UserUpdate(full_name="x"),
    )

    assert user.role == UserRole.admin
    assert user.is_superuser is True
    assert user.token_version == 3
    assert user.full_name == "x"


def test_update_user_explicit_null_role_keeps_admin() -> None:
    user = _admin()

    user_repo.update_user(
        session=_FlushSession(),  # type: ignore[arg-type]
        db_user=user,
        user_in=UserUpdate(role=None),
    )

    assert user.role == UserRole.admin
    assert user.is_superuser is True
    assert user.token_version == 3


def test_update_user_explicit_null_non_nullable_fields_are_ignored() -> None:
    # 明確送 null：password 以前會進 get_password_hash(None) 變 500，
    # is_active／email／totp_required 會撞 NOT NULL；full_name 可為 null 照常清空。
    user = _admin()
    user.full_name = "Old"

    user_repo.update_user(
        session=_FlushSession(),  # type: ignore[arg-type]
        db_user=user,
        user_in=UserUpdate.model_validate(
            {
                "email": None,
                "password": None,
                "is_active": None,
                "totp_required": None,
                "full_name": None,
            }
        ),
    )

    assert user.email == "admin@example.com"
    assert user.hashed_password == "x"
    assert user.is_active is True
    assert user.totp_required is False
    assert user.full_name is None
    assert user.token_version == 3


def test_update_user_promote_to_admin_sets_superuser() -> None:
    user = User(
        email="t@example.com", hashed_password="x", role=UserRole.teacher,
        token_version=0,
    )

    user_repo.update_user(
        session=_FlushSession(),  # type: ignore[arg-type]
        db_user=user,
        user_in=UserUpdate(role=UserRole.admin),
    )

    assert user.role == UserRole.admin
    assert user.is_superuser is True
    assert user.token_version == 0


# ─── LDAP 群組 DN 可以清空 ───────────────────────────────────────────


class _LdapSession:
    def __init__(self, config: LdapConfig) -> None:
        self.config = config

    def get(self, _model: Any, _pk: Any) -> LdapConfig:
        return self.config

    def add(self, _obj: Any) -> None:
        """測試替身。"""

    def commit(self) -> None:
        """測試替身。"""

    def refresh(self, _obj: Any) -> None:
        """測試替身。"""


def _ldap_config() -> LdapConfig:
    return LdapConfig(
        id=1,
        enabled=True,
        server_uri="ldaps://ldap.example.com",
        teacher_group_dn="cn=teachers,dc=example,dc=com",
        admin_group_dn="cn=admins,dc=example,dc=com",
    )


@pytest.mark.parametrize("cleared", [None, ""])
def test_update_ldap_config_clears_group_dn(cleared: str | None) -> None:
    config = _ldap_config()

    ldap_config_repo.update_ldap_config(
        session=_LdapSession(config),  # type: ignore[arg-type]
        data={"admin_group_dn": cleared},
    )

    assert config.admin_group_dn is None
    # 沒送的欄位維持原值
    assert config.teacher_group_dn == "cn=teachers,dc=example,dc=com"


def test_update_ldap_config_none_still_means_unchanged_for_other_fields() -> None:
    config = _ldap_config()

    ldap_config_repo.update_ldap_config(
        session=_LdapSession(config),  # type: ignore[arg-type]
        data={"server_uri": None, "teacher_group_dn": "cn=staff,dc=example,dc=com"},
    )

    assert config.server_uri == "ldaps://ldap.example.com"
    assert config.teacher_group_dn == "cn=staff,dc=example,dc=com"
