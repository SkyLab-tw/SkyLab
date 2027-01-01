"""LDAP 設定更新 schema：儲存時就擋下缺少 {username} 的篩選範本。

驗證規則與登入路徑（``infrastructure/ldap/client.py`` 的
``_build_search_filter``）一致；讀取既有設定走 ``LdapConfigPublic``，
不經這裡，所以舊的不合法設定仍能讀回來給管理員修正。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from app.core.i18n import translate
from app.core.request_context import RequestContext, set_request_context
from app.schemas.ldap import LdapConfigPublic, LdapConfigUpdate

LANGUAGES = ("zh-TW", "en", "ja")


@pytest.mark.parametrize("lang", LANGUAGES)
def test_new_key_exists_in_all_languages(lang: str) -> None:
    key = "ldap.userFilterTemplateMustUseUsernamePlaceholder"
    assert translate(key, lang) != key


@pytest.mark.parametrize(
    "template",
    [
        "(uid=alice)",
        "",
        "(uid={user})",
        "(uid={username} {other})",
        "(uid={{username}})",
        "(uid={username}})",
    ],
)
@pytest.mark.parametrize("lang", LANGUAGES)
def test_update_rejects_filter_template_without_username_placeholder(
    lang: str, template: str
) -> None:
    set_request_context(RequestContext(language=lang))
    try:
        with pytest.raises(ValidationError) as excinfo:
            LdapConfigUpdate(user_filter_template=template)
        expected = translate(
            "ldap.userFilterTemplateMustUseUsernamePlaceholder",
            lang,
            placeholder="{username}",
        )
        assert expected != "ldap.userFilterTemplateMustUseUsernamePlaceholder"
        assert expected in str(excinfo.value)
        assert "{username}" in str(excinfo.value)
    finally:
        set_request_context(RequestContext())


@pytest.mark.parametrize(
    "template",
    [
        "(uid={username})",
        "(sAMAccountName={username})",
        "(|(uid={username})(mail={username}))",
    ],
)
def test_update_accepts_filter_template_with_username_placeholder(
    template: str,
) -> None:
    assert LdapConfigUpdate(user_filter_template=template).user_filter_template == (
        template
    )


def test_update_without_filter_template_is_unset() -> None:
    # partial 更新沒帶這個欄位時，不可誤判成不合法
    assert LdapConfigUpdate().user_filter_template is None


def test_public_read_accepts_legacy_invalid_filter_template() -> None:
    # 既有設定若是舊版存進的不合法範本，讀取不可因此失敗
    public = LdapConfigPublic(
        enabled=True,
        server_uri="ldap://ldap.example.org",
        use_starttls=False,
        bind_dn="cn=svc,dc=example,dc=org",
        bind_password_set=True,
        user_search_base="dc=example,dc=org",
        user_filter_template="(uid=alice)",
        email_attribute="mail",
        name_attribute="displayName",
        auto_create_users=True,
        connect_timeout_seconds=5,
        updated_at=datetime.now(timezone.utc),
    )
    assert public.user_filter_template == "(uid=alice)"
