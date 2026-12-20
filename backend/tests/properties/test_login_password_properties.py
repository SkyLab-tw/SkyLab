"""機器登入密碼的不變量：代發密碼產生器、Windows 複雜度檢查、SHA-512 crypt。"""

import string

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.utils import login_password as lp
from app.utils import sha512_crypt as sc

# crypt 不收 NUL；surrogate 編不成 UTF-8
passwords = st.text(
    alphabet=st.characters(exclude_categories=("Cs",), exclude_characters="\x00"),
    max_size=40,
)
any_text = st.text(max_size=40)
salts = st.text(alphabet=sc._ITOA64, min_size=1, max_size=24)
ascii_usernames = st.text(alphabet=string.ascii_letters + string.digits, max_size=12)


def _mixed_case(draw: st.DrawFn, word: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(word), max_size=len(word)))
    return "".join(
        ch.upper() if flip else ch.lower() for ch, flip in zip(word, flips, strict=True)
    )


# ── 代發密碼 ──────────────────────────────────────────────────────────────


def test_generated_passwords_always_meet_windows_complexity() -> None:
    """系統代發的密碼每一組都過 Windows 複雜度，且只用不易混淆的字元。

    Regression: 7684c4c8 代發密碼原本約 15% 沒有數字、只剩兩類，
    cloudbase-init 設密碼被拒，機器登不進去。
    """
    for _ in range(3000):
        password = lp.generate_login_password()
        assert len(password) == lp.PASSWORD_LENGTH
        assert set(password) <= set(lp.PASSWORD_ALPHABET)
        assert any(ch.islower() for ch in password)
        assert any(ch.isupper() for ch in password)
        assert any(ch.isdigit() for ch in password)
        assert lp.windows_password_issues(password) == []
        # 代發的是明文，不能被誤認成已經雜湊過的密碼
        assert not lp.is_login_password_hash(password)


def test_password_alphabet_excludes_lookalike_characters() -> None:
    """字元集不含 0O1lI，三組之間不重疊。"""
    assert not set("0O1lI") & set(lp.PASSWORD_ALPHABET)
    assert len(set(lp.PASSWORD_ALPHABET)) == len(lp.PASSWORD_ALPHABET)


# ── Windows 複雜度 ────────────────────────────────────────────────────────


# 前端 `frontend/src/utils/windowsPassword.test.js` 有同一張表；改一邊要改另一邊。
# 後半是兩邊曾經分到不同類、或 Windows 根本不計的字元。
CATEGORY_SAMPLES: list[tuple[str, str | None]] = [
    ("A", "upper"), ("É", "upper"), ("Ω", "upper"), ("Я", "upper"), ("ϒ", "upper"),
    ("a", "lower"), ("ß", "lower"), ("é", "lower"), ("ω", "lower"), ("я", "lower"),
    ("0", "digit"), ("5", "digit"), ("9", "digit"),
    ("!", "symbol"), ("#", "symbol"), ("_", "symbol"), ("~", "symbol"), ("`", "symbol"),
    ("學", "letter"), ("あ", "letter"), ("한", "letter"), ("ª", "letter"), ("ǅ", "letter"),
    (" ", None), ("\\", None), ("€", None), ("£", None), ("²", None), ("１", None),
    ("٣", None), ("🄰", None), ("😀", None), ("\t", None),
]  # fmt: skip


@pytest.mark.parametrize(("ch", "expected"), CATEGORY_SAMPLES)
def test_character_categories_match_the_shared_table(
    ch: str, expected: str | None
) -> None:
    """字元分類照 Windows 的五類；不屬於任何一類的字元不計。

    Regression: 原本用 ``str.isupper()``／``isdigit()``，前端用
    ``toLowerCase()`` 比較，整個 Unicode 有 10,790 個字元兩邊分到不同類
    （``ª``、``²``、``ǅ``…），而且清單以外的符號（``€``、空白）也被算成一類，
    Windows 實際上不計。
    """
    assert lp._char_category(ch) == expected


def test_every_documented_special_character_counts_as_a_symbol() -> None:
    """微軟列出的 31 個特殊字元全部算符號，0–9 全部算數字。"""
    documented = "'-!\"#$%&()*,./:;?@[]^_`{|}~+<=>"
    assert len(set(documented)) == 31
    assert {lp._char_category(ch) for ch in documented} == {"symbol"}
    assert {lp._char_category(ch) for ch in "0123456789"} == {"digit"}


@pytest.mark.parametrize(
    "password", ["abcdefg1€", "abcdefg1 ", "ABCDEFG1\\", "abcdefg１!", "abcdefg²!"]
)
def test_characters_windows_ignores_do_not_count_as_a_category(password: str) -> None:
    """只靠 Windows 不計的字元湊第三類的密碼要被擋下。"""
    assert lp.windows_password_issues(password) == ["categories"]


def test_category_is_total_over_unicode() -> None:
    """每一個字元都分得出類別（或明確不計），不會拋例外。"""
    seen: set[str | None] = set()
    for cp in range(0x110000):
        seen.add(lp._char_category(chr(cp)))
    assert seen == {"upper", "lower", "digit", "letter", "symbol", None}


@given(password=any_text)
def test_category_issue_matches_distinct_category_count(password: str) -> None:
    """「categories」出現與否，只看密碼用了幾類字元（少於三類才算）。"""
    categories = {lp._char_category(ch) for ch in password} - {None}
    assert categories <= {"upper", "lower", "digit", "letter", "symbol"}
    issues = lp.windows_password_issues(password)
    assert ("categories" in issues) == (len(categories) < 3)
    assert set(issues) <= {"categories", "username"}


@given(password=any_text, extra=any_text)
def test_appending_characters_never_breaks_the_category_rule(
    password: str, extra: str
) -> None:
    """已經湊滿三類的密碼，後面再加任何字元仍然湊滿三類。"""
    if "categories" not in lp.windows_password_issues(password):
        assert "categories" not in lp.windows_password_issues(password + extra)


@given(prefix=any_text, suffix=any_text, data=st.data())
def test_password_containing_the_account_name_is_always_flagged(
    prefix: str, suffix: str, data: st.DataObject
) -> None:
    """密碼裡有帳號名稱（Admin，大小寫不拘）一定被擋。"""
    variant = _mixed_case(data.draw, lp.WINDOWS_LOGIN_USERNAME)
    issues = lp.windows_password_issues(prefix + variant + suffix)
    assert "username" in issues


@given(username=ascii_usernames, prefix=any_text, suffix=any_text, data=st.data())
def test_account_name_rule_only_applies_to_names_of_three_or_more(
    username: str, prefix: str, suffix: str, data: st.DataObject
) -> None:
    """帳號名稱 3 字以上才檢查；檢查時不分大小寫。"""
    variant = _mixed_case(data.draw, username)
    issues = lp.windows_password_issues(
        prefix + variant + suffix, username=username
    )
    if len(username) >= 3:
        assert "username" in issues
    else:
        assert "username" not in issues


# ── SHA-512 crypt ─────────────────────────────────────────────────────────


@settings(max_examples=40)
@given(password=passwords, salt=salts)
def test_hash_has_the_shape_pve_recognises(password: str, salt: str) -> None:
    """輸出一律是 ``$6$<salt 前 16 字>$<86 字>``，PVE 才會當成已雜湊的密碼。"""
    hashed = sc.sha512_crypt(password, salt)
    assert hashed.startswith(f"$6${salt[:16]}$")
    assert lp.is_login_password_hash(hashed)
    assert "rounds=" not in hashed
    # 同一組密碼與 salt 永遠得到同一個結果；salt 只看前 16 字
    assert sc.sha512_crypt(password, salt) == hashed
    assert sc.sha512_crypt(password, salt + "extra") == sc.sha512_crypt(
        password, (salt + "extra")[:16]
    )


@settings(max_examples=40)
@given(password=passwords, salt=salts)
def test_both_backends_agree(password: str, salt: str) -> None:
    """系統 libcrypt 與 hashlib 實作對任何密碼、salt 都算出相同結果。

    Regression: 73025635 Linux 改呼叫 libcrypt 的 crypt_r；兩個後端只要有一個
    輸入不一致，同一組密碼在開發機與正式環境就會得到不同的雜湊。
    """
    salt = salt[:16]
    expected = sc.sha512_crypt_hashlib(password.encode("utf-8"), salt)
    assert sc.sha512_crypt(password, salt) == expected
    if sc.sha512_crypt_libcrypt is not None:
        assert sc.sha512_crypt_libcrypt(password.encode("utf-8"), salt) == expected


@settings(max_examples=25)
@given(first=passwords, second=passwords, salt=salts)
def test_different_passwords_never_share_a_hash(
    first: str, second: str, salt: str
) -> None:
    """不同的密碼在同一個 salt 下得到不同的雜湊。"""
    if first != second:
        assert sc.sha512_crypt(first, salt) != sc.sha512_crypt(second, salt)


@given(prefix=passwords, suffix=passwords, salt=salts)
def test_password_with_nul_is_rejected(prefix: str, suffix: str, salt: str) -> None:
    """密碼含 NUL 一律拒絕（crypt_r 會在 NUL 截斷，兩個後端結果會不同）。"""
    with pytest.raises(ValueError):
        sc.sha512_crypt(prefix + "\x00" + suffix, salt)


@given(
    password=passwords,
    salt=st.text(max_size=16).filter(
        lambda value: not value or not set(value) <= set(sc._ITOA64)
    ),
)
def test_salt_outside_the_crypt_alphabet_is_rejected(password: str, salt: str) -> None:
    """salt 只收 ``[./0-9A-Za-z]``；空字串或含其他字元（包含 ``$``）都拒絕。"""
    with pytest.raises(ValueError):
        sc.sha512_crypt(password, salt)


def test_generated_salts_are_valid() -> None:
    """隨機產生的 salt 一定是 16 個合法字元。"""
    for _ in range(500):
        salt = sc.generate_salt()
        assert len(salt) == 16
        assert set(salt) <= set(sc._ITOA64)
