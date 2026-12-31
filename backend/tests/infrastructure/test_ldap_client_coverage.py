"""app.infrastructure.ldap.client 的分支覆蓋：設定缺漏、解密失敗、測試連線與搜尋失敗路徑。"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from ldap3.core.exceptions import LDAPSocketReceiveError

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import AuthenticationError, BadRequestError, UpstreamServiceError
from app.infrastructure.ldap import client as ldap_client
from app.models import LdapConfig


class _Strategy:
    def close(self) -> None:
        pass


class _Entry:
    entry_dn = "uid=alice,dc=example,dc=org"

    def __init__(self, attrs: dict[str, list[str]]) -> None:
        self.entry_attributes_as_dict = attrs


class _FakeConnection:
    """可設定搜尋結果的假 ldap3 Connection。"""

    instances: list[_FakeConnection] = []
    search_result: bool = True
    search_error: Exception | None = None
    search_result_info: dict[str, Any] | None = None
    entries_attrs: list[dict[str, list[str]]] = []

    def __init__(self, _server: Any, *, user: str, **_kwargs: Any) -> None:
        self.user = user
        self.kwargs = _kwargs
        self.unbind_calls = 0
        self.result: dict[str, Any] | None = None
        self.search_kwargs: dict[str, Any] = {}
        self.strategy = _Strategy()
        self.entries = [_Entry(a) for a in _FakeConnection.entries_attrs]
        _FakeConnection.instances.append(self)

    def start_tls(self) -> bool:
        return True

    def bind(self) -> bool:
        return True

    def search(self, **_kwargs: Any) -> bool:
        self.search_kwargs = _kwargs
        self.result = _FakeConnection.search_result_info
        if _FakeConnection.search_error is not None:
            raise _FakeConnection.search_error
        return _FakeConnection.search_result

    def unbind(self) -> None:
        self.unbind_calls += 1


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LDAP_CA_CERT_FILE", None)
    monkeypatch.setattr(ldap_client, "decrypt_value", lambda _v: "svc-pw")
    monkeypatch.setattr(ldap_client, "Connection", _FakeConnection)
    _FakeConnection.instances = []
    _FakeConnection.search_result = True
    _FakeConnection.search_error = None
    _FakeConnection.search_result_info = None
    _FakeConnection.entries_attrs = [
        {"mail": ["alice@example.org"], "displayName": ["Alice"]}
    ]


def _config(**overrides: Any) -> LdapConfig:
    values: dict[str, Any] = {
        "server_uri": "ldap://ldap.example.org",
        "bind_dn": "cn=svc,dc=example,dc=org",
        "encrypted_bind_password": "enc",
        "user_search_base": "dc=example,dc=org",
        "user_filter_template": "(uid={username})",
        "email_attribute": "mail",
        "name_attribute": "displayName",
        "use_starttls": False,
        "connect_timeout_seconds": 5,
    }
    values.update(overrides)
    return LdapConfig(**values)


def test_build_server_requires_server_uri() -> None:
    with pytest.raises(BadRequestError):
        ldap_client._build_server(_config(server_uri=""))


def test_service_connection_decrypt_failure_is_bad_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(_v: str) -> str:
        raise ValueError("bad token")

    monkeypatch.setattr(ldap_client, "decrypt_value", _boom)
    with pytest.raises(BadRequestError):
        ldap_client.test_bind(_config())


def test_test_bind_success_unbinds_service_connection() -> None:
    ldap_client.test_bind(_config())
    assert len(_FakeConnection.instances) == 1
    assert _FakeConnection.instances[0].unbind_calls == 1


def test_authenticate_user_rejects_empty_credentials() -> None:
    with pytest.raises(AuthenticationError):
        ldap_client.authenticate_user(_config(), "", "pw")
    with pytest.raises(AuthenticationError):
        ldap_client.authenticate_user(_config(), "alice", "")
    assert _FakeConnection.instances == []


def test_authenticate_user_search_error_is_upstream_error() -> None:
    _FakeConnection.search_error = LDAPSocketReceiveError("socket gone")
    with pytest.raises(UpstreamServiceError):
        ldap_client.authenticate_user(_config(), "alice", "pw")
    assert _FakeConnection.instances[0].unbind_calls == 1


def test_authenticate_user_found_but_no_entries_is_invalid_credentials() -> None:
    _FakeConnection.entries_attrs = []
    with pytest.raises(AuthenticationError):
        ldap_client.authenticate_user(_config(), "alice", "pw")


def test_authenticate_user_without_email_attribute_is_invalid_credentials() -> None:
    _FakeConnection.entries_attrs = [{"displayName": ["Alice"]}]
    with pytest.raises(AuthenticationError):
        ldap_client.authenticate_user(_config(), "alice", "pw")
    # 只有 service 連線，沒走到使用者 rebind
    assert len(_FakeConnection.instances) == 1


def test_build_server_does_not_allow_referral_hosts() -> None:
    server = ldap_client._build_server(_config())
    assert server.allowed_referral_hosts == []


def test_connections_do_not_follow_referrals() -> None:
    ldap_client.test_bind(_config())
    assert _FakeConnection.instances[0].kwargs["auto_referrals"] is False

    _FakeConnection.instances = []
    ldap_client.authenticate_user(_config(), "alice", "pw")
    assert [c.kwargs["auto_referrals"] for c in _FakeConnection.instances] == [
        False,
        False,
    ]


@pytest.mark.parametrize(
    "template",
    [
        "(sAMAccountName={user})",
        "(uid={})",
        "(uid=alice)",
        "",
        "(uid={username} {other})",
        "(uid={{username}})",
    ],
)
def test_authenticate_user_rejects_bad_filter_template(template: str) -> None:
    with pytest.raises(BadRequestError) as exc_info:
        ldap_client.authenticate_user(
            _config(user_filter_template=template), "alice", "pw"
        )
    assert exc_info.value.message == t(
        "ldap.userFilterTemplateInvalid", placeholder="{username}"
    )
    assert "{username}" in exc_info.value.message
    # 範本不合法時不該先連目錄
    assert _FakeConnection.instances == []


def test_authenticate_user_escapes_username_and_limits_search_size() -> None:
    ldap_client.authenticate_user(_config(), "al*ce", "pw")
    service_conn = _FakeConnection.instances[0]
    assert service_conn.search_kwargs["search_filter"] == r"(uid=al\2ace)"
    assert service_conn.search_kwargs["size_limit"] == 2


@pytest.mark.parametrize(
    ("code", "description"),
    [
        (32, "noSuchObject"),
        (50, "insufficientAccessRights"),
        (51, "busy"),
        (52, "unavailable"),
        (1, "operationsError"),
    ],
)
def test_authenticate_user_search_rejected_result_is_upstream_error(
    code: int, description: str, caplog: pytest.LogCaptureFixture
) -> None:
    _FakeConnection.search_result = False
    _FakeConnection.search_result_info = {"result": code, "description": description}
    with caplog.at_level(
        logging.WARNING, logger="app.infrastructure.ldap.client"
    ):
        with pytest.raises(UpstreamServiceError) as exc_info:
            ldap_client.authenticate_user(_config(), "alice", "pw")
    assert exc_info.value.message == t("ldap.serverUnavailable")
    assert f"result code {code}" in caplog.text
    assert len(_FakeConnection.instances) == 1
    assert _FakeConnection.instances[0].unbind_calls == 1


def test_authenticate_user_search_referral_is_upstream_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _FakeConnection.search_result = False
    _FakeConnection.search_result_info = {"result": 10, "description": "referral"}
    with caplog.at_level(logging.WARNING, logger="app.infrastructure.ldap.client"):
        with pytest.raises(UpstreamServiceError):
            ldap_client.authenticate_user(_config(), "alice", "pw")
    assert "referral" in caplog.text.lower()


def test_authenticate_user_search_success_without_entries_is_invalid_credentials() -> None:
    _FakeConnection.search_result = False
    _FakeConnection.search_result_info = {"result": 0, "description": "success"}
    _FakeConnection.entries_attrs = []
    with pytest.raises(AuthenticationError):
        ldap_client.authenticate_user(_config(), "alice", "pw")


def test_authenticate_user_multiple_entries_is_upstream_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _FakeConnection.entries_attrs = [
        {"mail": ["alice@example.org"], "displayName": ["Alice"]},
        {"mail": ["alice2@example.org"], "displayName": ["Alice Two"]},
    ]
    with caplog.at_level(logging.WARNING, logger="app.infrastructure.ldap.client"):
        with pytest.raises(UpstreamServiceError) as exc_info:
            ldap_client.authenticate_user(_config(), "alice", "pw")
    assert exc_info.value.message == t("ldap.serverUnavailable")
    assert "matched 2 entries" in caplog.text
    # 多筆時不該拿第一筆去 bind
    assert len(_FakeConnection.instances) == 1


def test_authenticate_user_size_limit_exceeded_is_upstream_error() -> None:
    _FakeConnection.search_result_info = {
        "result": 4,
        "description": "sizeLimitExceeded",
    }
    _FakeConnection.entries_attrs = [
        {"mail": ["alice@example.org"], "displayName": ["Alice"]},
        {"mail": ["alice2@example.org"], "displayName": ["Alice Two"]},
    ]
    with pytest.raises(UpstreamServiceError):
        ldap_client.authenticate_user(_config(), "alice", "pw")


def test_authenticate_user_attribute_names_are_case_insensitive() -> None:
    # 伺服器回傳的鍵寫法與設定不同時，LDAP 屬性名稱仍應查得到
    # （含 memberOf）。
    _FakeConnection.entries_attrs = [
        {
            "mail": ["alice@example.org"],
            "DISPLAYNAME": ["Alice"],
            "MEMBEROF": ["cn=staff,dc=example,dc=org"],
        }
    ]
    info = ldap_client.authenticate_user(
        _config(email_attribute="Mail", name_attribute="displayName"),
        "alice",
        "pw",
    )
    assert info.email == "alice@example.org"
    assert info.full_name == "Alice"
    assert info.groups == ["cn=staff,dc=example,dc=org"]


def test_bind_passwords_are_sent_as_utf8_bytes() -> None:
    # 含 Tab 與全形字元的密碼：以 str 交給 ldap3 會先經過 SASLprep，
    # 被拒絕或改寫；應以 UTF-8 bytes 原樣送出。
    password = "pａss\tword"
    ldap_client.authenticate_user(_config(), "alice", password)
    service_conn, user_conn = _FakeConnection.instances
    assert service_conn.kwargs["password"] == b"svc-pw"
    assert user_conn.kwargs["password"] == password.encode("utf-8")
