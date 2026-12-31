"""回歸：LDAP 登入重算角色。

沒設定 admin 群組時，目錄無法表達管理員，手動指定的管理員不被降級；有設定
admin 群組時角色完全以目錄為準。
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from app.infrastructure.ldap import LdapUserInfo
from app.models import User, UserRole
from app.services.user import ldap_auth_service

TEACHER_DN = "CN=Teachers,OU=Groups,DC=campus,DC=edu"
ADMIN_DN = "CN=Admins,OU=Groups,DC=campus,DC=edu"


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


def _noop_context():
    yield


class _ExecResult:
    def one(self) -> int:
        # 預設還有另一位啟用中的管理員：降級測試照目錄決定。
        return 1


class _FakeSession:
    def add(self, _obj: Any) -> None:
        """測試替身。"""

    def flush(self) -> None:
        """測試替身。"""

    def commit(self) -> None:
        """測試替身。"""

    def refresh(self, _obj: Any) -> None:
        """測試替身。"""

    def exec(self, _statement: Any) -> _ExecResult:
        """測試替身：最後管理員計數。"""
        return _ExecResult()

    def execute(self, _statement: Any, *args: Any, **kwargs: Any) -> None:
        """測試替身：刪推播訂閱。"""

    @property
    def no_autoflush(self):
        return contextmanager(_noop_context)()


def _config(
    admin_group_dn: str | None = ADMIN_DN,
    teacher_group_dn: str | None = TEACHER_DN,
) -> SimpleNamespace:
    return SimpleNamespace(
        teacher_group_dn=teacher_group_dn, admin_group_dn=admin_group_dn
    )


def _info(groups: list[str]) -> LdapUserInfo:
    return LdapUserInfo(
        dn="uid=boss,ou=people,dc=campus,dc=edu",
        email="boss@campus.edu",
        full_name="Boss",
        groups=groups,
    )


def _ldap_user(role: UserRole) -> User:
    return User(
        email="boss@campus.edu",
        hashed_password="x",
        role=role,
        auth_source="ldap",
        token_version=5,
    )


@pytest.mark.parametrize("groups", [[], [TEACHER_DN]])
def test_manual_admin_kept_without_admin_group(groups: list[str]) -> None:
    user = _ldap_user(UserRole.admin)

    ldap_auth_service._sync_role_from_directory(
        session=_FakeSession(),  # type: ignore[arg-type]
        user=user,
        config=_config(None),
        info=_info(groups),
    )

    assert user.role == UserRole.admin
    assert user.is_superuser is True
    assert user.token_version == 5


@pytest.mark.parametrize(
    ("groups", "expected"),
    [([], UserRole.student), ([TEACHER_DN], UserRole.teacher)],
)
def test_admin_group_configured_directory_decides(
    groups: list[str], expected: UserRole
) -> None:
    user = _ldap_user(UserRole.admin)

    ldap_auth_service._sync_role_from_directory(
        session=_FakeSession(),  # type: ignore[arg-type]
        user=user,
        config=_config(ADMIN_DN),
        info=_info(groups),
    )

    assert user.role == expected
    assert user.is_superuser is False


def test_non_superuser_still_follows_directory() -> None:
    user = _ldap_user(UserRole.teacher)

    ldap_auth_service._sync_role_from_directory(
        session=_FakeSession(),  # type: ignore[arg-type]
        user=user,
        config=_config(),
        info=_info([]),
    )

    assert user.role == UserRole.student
    assert user.is_superuser is False


def test_directory_admin_group_promotes() -> None:
    user = _ldap_user(UserRole.student)

    ldap_auth_service._sync_role_from_directory(
        session=_FakeSession(),  # type: ignore[arg-type]
        user=user,
        config=_config(),
        info=_info([ADMIN_DN]),
    )

    assert user.role == UserRole.admin
    assert user.is_superuser is True


def test_manual_teacher_kept_without_teacher_group() -> None:
    """沒設定 teacher 群組時目錄無法表達教師，手動指定的老師不被降級。"""
    user = _ldap_user(UserRole.teacher)

    ldap_auth_service._sync_role_from_directory(
        session=_FakeSession(),  # type: ignore[arg-type]
        user=user,
        config=_config(teacher_group_dn=None),
        info=_info([]),
    )

    assert user.role == UserRole.teacher
