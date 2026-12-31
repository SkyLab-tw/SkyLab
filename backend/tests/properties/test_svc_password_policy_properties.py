"""兩套密碼規則的不變量。

- ``services/user/password_policy``：登入 SkyLab 的本地帳號密碼複雜度。
- ``services/template/password_policy``：開出來的機器用哪一組登入密碼、怎麼保存。
"""

from __future__ import annotations

import string
from types import SimpleNamespace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.security import decrypt_value
from app.exceptions import BadRequestError
from app.services.template import password_policy as machine_policy
from app.services.user import password_policy as account_policy
from app.utils import login_password as lp

ISSUE_ORDER = ["length", "uppercase", "lowercase", "digit", "symbol"]

any_text = st.text(max_size=140)
mixed = st.text(
    alphabet=st.sampled_from(list(string.ascii_letters + string.digits + " !_-學Éé１\t")),
    max_size=140,
)
passwords = any_text | mixed


# ── 平台帳號密碼 ──────────────────────────────────────────────────────────


@given(password=passwords)
def test_issue_codes_are_known_and_in_fixed_order(password: str) -> None:
    """回傳的代號只會是那五個，且照固定順序排列、不重複。"""
    issues = account_policy.password_issues(password)
    assert issues == [code for code in ISSUE_ORDER if code in issues]


@given(password=passwords)
def test_each_issue_matches_its_rule(password: str) -> None:
    """每個代號只看自己那一條規則：長度、ASCII 大寫、小寫、數字、其他非空白字元。"""
    issues = set(account_policy.password_issues(password))
    length_ok = (
        account_policy.PASSWORD_MIN_LENGTH
        <= len(password)
        <= account_policy.PASSWORD_MAX_LENGTH
    )
    assert ("length" in issues) == (not length_ok)
    assert ("uppercase" in issues) == (not set(password) & set(string.ascii_uppercase))
    assert ("lowercase" in issues) == (not set(password) & set(string.ascii_lowercase))
    assert ("digit" in issues) == (not set(password) & set(string.digits))
    # 全形數字、é 這類非 ASCII 字元算符號，不算數字或字母；空白什麼都不算
    has_symbol = any(
        not ch.isspace() and ch not in string.ascii_letters + string.digits
        for ch in password
    )
    assert ("symbol" in issues) == (not has_symbol)


@given(password=passwords, extra=passwords)
def test_adding_characters_only_risks_the_length_rule(
    password: str, extra: str
) -> None:
    """密碼後面再加字，字元類別的缺項只會變少；唯一可能新增的問題是太長。"""
    before = set(account_policy.password_issues(password))
    after = set(account_policy.password_issues(password + extra))
    assert after - {"length"} <= before - {"length"}


@given(password=passwords)
def test_ensure_raises_exactly_when_there_are_issues(password: str) -> None:
    """``ensure_password_complexity`` 擋下的與 ``password_issues`` 非空完全一致。"""
    issues = account_policy.password_issues(password)
    if issues:
        with pytest.raises(BadRequestError):
            account_policy.ensure_password_complexity(password)
    else:
        account_policy.ensure_password_complexity(password)


@given(
    upper=st.sampled_from(string.ascii_uppercase),
    lower=st.sampled_from(string.ascii_lowercase),
    digit=st.sampled_from(string.digits),
    symbol=st.sampled_from("!@#$%^&*()_+-=[]{};:,.<>/?~學é"),
    filler=st.text(alphabet=string.ascii_letters, min_size=4, max_size=120),
    data=st.data(),
)
def test_any_arrangement_of_the_four_classes_passes(
    upper: str, lower: str, digit: str, symbol: str, filler: str, data: st.DataObject
) -> None:
    """四類各有一個、長度在範圍內，不論字元怎麼排都通過。"""
    chars = data.draw(st.permutations(list(upper + lower + digit + symbol + filler)))
    password = "".join(chars)[: account_policy.PASSWORD_MAX_LENGTH]
    if all(c in password for c in (upper, lower, digit, symbol)):
        assert account_policy.password_issues(password) == []


# ── 機器登入密碼：用哪一組 ────────────────────────────────────────────────

templates = st.one_of(
    st.none(), st.builds(SimpleNamespace, password_settable=st.booleans())
)
customs = st.one_of(st.none(), st.just(""), st.text(min_size=1, max_size=20))


@given(template=templates, custom=customs, require_custom=st.booleans())
def test_resolve_login_password_follows_the_table(
    template: SimpleNamespace | None, custom: str | None, require_custom: bool
) -> None:
    """範本設不了密碼一律沿用範本（None）；否則用自訂的，沒給就發隨機或要求必填。"""
    keeps = template is not None and not template.password_settable
    assert machine_policy.keeps_template_credentials(template) == keeps
    if keeps:
        assert (
            machine_policy.resolve_login_password(
                template=template, custom=custom, require_custom=require_custom
            )
            is None
        )
        return
    if custom:
        assert (
            machine_policy.resolve_login_password(
                template=template, custom=custom, require_custom=require_custom
            )
            == custom
        )
    elif require_custom:
        with pytest.raises(BadRequestError):
            machine_policy.resolve_login_password(
                template=template, custom=custom, require_custom=require_custom
            )
    else:
        generated = machine_policy.resolve_login_password(
            template=template, custom=custom, require_custom=require_custom
        )
        assert generated is not None
        # 系統代發的密碼不論最後裝進哪種機器，都要直接過 Windows 複雜度
        assert lp.windows_password_issues(generated) == []


# ── 機器登入密碼：怎麼保存 ────────────────────────────────────────────────

# crypt 不收 NUL；surrogate 編不成 UTF-8
machine_passwords = st.text(
    alphabet=st.characters(exclude_categories=("Cs",), exclude_characters="\x00"),
    max_size=24,
)
# 大多數隨機字串湊不滿三類；另外組一批多半過得了 Windows 複雜度的密碼
likely_windows_ok = st.builds(
    lambda a, b, c, rest: a + b + c + rest,
    st.sampled_from(string.ascii_uppercase),
    st.sampled_from(string.ascii_lowercase),
    st.sampled_from(string.digits + "!#_"),
    st.text(alphabet=string.ascii_letters + "Admin學", max_size=10),
)


@settings(max_examples=80)
@given(password=machine_passwords | likely_windows_ok)
def test_windows_passwords_are_sealed_only_when_windows_accepts_them(
    password: str,
) -> None:
    """要寫進 Windows 的自訂密碼：過得了 Windows 複雜度才落 DB（加密、可解回），否則 400。

    Regression: 7684c4c8 自訂密碼原本不檢查就交給 cloudbase-init，被 Windows 拒絕後
    機器開得起來卻登不進去；現在申請與克隆都經過 seal_custom_password 檢查。
    """
    if not password:
        assert machine_policy.seal_custom_password(password, windows=True) == (
            machine_policy.SealedPassword()
        )
        return
    if lp.windows_password_issues(password):
        with pytest.raises(BadRequestError):
            machine_policy.seal_custom_password(password, windows=True)
        return
    sealed = machine_policy.seal_custom_password(password, windows=True)
    assert sealed.crypt_hash is None
    # 密文是每次 IV 都不同的 Fernet token：只斷言它不是明文本身、且能解回來。
    # 拿「密文不含密碼子字串」當斷言的話，三個字的密碼會偶爾剛好出現在
    # 隨機的 base64 密文裡，跑起來是無法重現的偶發失敗。
    assert sealed.encrypted is not None and sealed.encrypted != password
    assert decrypt_value(sealed.encrypted) == password


@settings(max_examples=30)
@given(password=machine_passwords)
def test_linux_passwords_keep_only_a_hash(password: str) -> None:
    """其他機器的自訂密碼只留 SHA-512 crypt 雜湊，不留可解回的明文；兩欄至多一個有值。"""
    sealed = machine_policy.seal_custom_password(password, windows=False)
    if not password:
        assert sealed == machine_policy.SealedPassword()
        return
    assert sealed.encrypted is None
    assert lp.is_login_password_hash(sealed.crypt_hash)


@given(password=machine_passwords)
def test_require_windows_password_agrees_with_the_issue_list(password: str) -> None:
    """``require_windows_password`` 擋下的，與 ``windows_password_issues`` 非空完全一致。"""
    if lp.windows_password_issues(password):
        with pytest.raises(BadRequestError):
            machine_policy.require_windows_password(password)
    else:
        machine_policy.require_windows_password(password)
