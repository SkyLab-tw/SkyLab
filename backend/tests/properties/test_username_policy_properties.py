"""Linux 登入帳號（cloud-init ciuser）命名政策的不變量。

規則唯一來源是 ``backend/config/username_policy.yaml``；這裡檢查 yaml 內各項
規則彼此一致、驗證函式對任何輸入都不拋例外、不做靜默正規化，以及給前端的
``rules()`` 與後端判斷結果一致。
"""

import re
import string
import tempfile
from pathlib import Path

import pytest
import yaml
from hypothesis import example, given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

from app.core.i18n import SUPPORTED_LANGUAGES, _catalog
from app.domain import username_policy as up

POLICY = up.POLICY
CODES = {"LNX_FORMAT", "LNX_RESERVED", "LNX_RESERVED_PREFIX", "PLATFORM_RESERVED", "LNX_DEFAULT_USER"}
FIRST_CHARS = string.ascii_lowercase
REST_CHARS = string.ascii_lowercase + string.digits + "_-"


class _Form(BaseModel):
    username: up.LinuxUsername


def _codes(name: str, policy: up.UsernamePolicy = POLICY) -> list[str]:
    return [v.code for v in up.validate_username(name, policy)]


well_formed = st.builds(
    lambda head, tail: head + tail,
    st.sampled_from(FIRST_CHARS),
    st.text(alphabet=REST_CHARS, max_size=POLICY.max_length - 1),
)
any_names = st.text(max_size=40) | well_formed
listed = st.sampled_from(
    sorted(POLICY.reserved | POLICY.default_user_warn | set(POLICY.platform_reserved))
)


def _mixed_case(draw: st.DrawFn, word: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(word), max_size=len(word)))
    return "".join(c.upper() if f else c for c, f in zip(word, flips, strict=True))


@given(name=any_names | listed)
def test_validation_is_total_and_reports_known_codes(name: str) -> None:
    """任何字串都不拋例外；違規代碼都在已知清單裡，只有預設帳號是警告。"""
    violations = up.validate_username(name)
    codes = [v.code for v in violations]
    assert set(codes) <= CODES
    assert len(codes) == len(set(codes))
    for v in violations:
        assert v.severity == ("warning" if v.code == "LNX_DEFAULT_USER" else "error")
        assert v.message
        assert v.message != f"username_policy.{v.code}"
        assert v.to_dict() == {"code": v.code, "message": v.message, "severity": v.severity}


@given(name=well_formed, length=st.integers(0, POLICY.max_length + 5))
def test_pattern_length_matches_the_configured_limits(name: str, length: int) -> None:
    """格式規則接受的長度剛好是 min_length～max_length（pattern 與兩個數字一致）。"""
    candidate = (name * (length // max(len(name), 1) + 1))[:length]
    ok = "LNX_FORMAT" not in _codes(candidate)
    assert ok == (POLICY.min_length <= len(candidate) <= POLICY.max_length)


@given(name=well_formed, data=st.data())
def test_no_silent_normalisation(name: str, data: st.DataObject) -> None:
    """大寫、前後空白、全形字元一律算格式違規，不會被自動轉換成合法名稱。"""
    variants = [
        " " + name,
        name + " ",
        name + "\n",
        "\t" + name,
        name.upper() if name.upper() != name else name + "A",
        "".join(chr(ord(c) + 0xFEE0) if c.isalnum() else c for c in name),  # 全形
    ]
    index = data.draw(st.integers(0, len(name) - 1))
    variants.append(name[:index] + name[index].upper() + name[index + 1 :] + "X")
    for variant in variants:
        assert "LNX_FORMAT" in _codes(variant), variant


@given(name=st.sampled_from(sorted(POLICY.reserved)))
def test_every_reserved_name_is_rejected(name: str) -> None:
    """保留清單裡的每個名稱都被擋下（error）。"""
    assert "LNX_RESERVED" in _codes(name)
    with pytest.raises(ValidationError):
        _Form(username=name)


@given(prefix=st.sampled_from(POLICY.reserved_prefixes), tail=st.text(alphabet=REST_CHARS, max_size=10))
def test_reserved_prefixes_block_every_extension(prefix: str, tail: str) -> None:
    """保留前綴後面接什麼都擋，且同一個名稱只回報一次前綴違規。"""
    codes = _codes(prefix + tail)
    assert codes.count("LNX_RESERVED_PREFIX") == 1


@given(data=st.data(), name=st.sampled_from(sorted(POLICY.platform_reserved)))
def test_platform_names_are_reserved_in_any_case(data: st.DataObject, name: str) -> None:
    """平台保留字不分大小寫都擋。"""
    variant = _mixed_case(data.draw, name)
    assert "PLATFORM_RESERVED" in _codes(variant)


@given(name=st.sampled_from(sorted(POLICY.default_user_warn)))
def test_cloud_image_default_users_are_allowed_with_a_warning(name: str) -> None:
    """發行版預設帳號可以用（沒有 error），但一定有一個警告。"""
    violations = up.validate_username(name)
    assert up.errors_of(violations) == []
    assert [v.code for v in violations] == ["LNX_DEFAULT_USER"]
    assert _Form(username=name).username == name


@given(name=any_names | listed)
def test_field_validator_accepts_exactly_the_names_without_errors(name: str) -> None:
    """Pydantic 欄位只在有 error 時擋下，訊息列出所有 error；warning 不擋。"""
    errors = up.errors_of(up.validate_username(name))
    if errors:
        with pytest.raises(ValueError) as info:
            up.validate_username_field(name)
        for error in errors:
            assert error.message in str(info.value)
        with pytest.raises(ValidationError):
            _Form(username=name)
    else:
        assert up.validate_username_field(name) == name
        assert _Form(username=name).username == name
    assert up.validate_username_field(None) is None


@given(name=any_names | listed)
def test_frontend_rules_reproduce_the_backend_verdict(name: str) -> None:
    """用 ``rules()``（前端拿到的規則）重建政策，判斷結果與後端完全相同。"""
    rules = up.rules()
    rebuilt = up.UsernamePolicy(
        pattern=re.compile(rules["pattern"]),
        min_length=rules["min_length"],
        max_length=rules["max_length"],
        reserved=frozenset(rules["reserved"]),
        reserved_prefixes=tuple(rules["reserved_prefixes"]),
        default_user_warn=frozenset(rules["default_user_warn"]),
        platform_reserved=frozenset(rules["platform_reserved"]),
    )
    assert _codes(name, rebuilt) == _codes(name)
    # 清單是排序過的，前端顯示與快照比對才穩定
    for key in ("reserved", "platform_reserved", "default_user_warn"):
        assert rules[key] == sorted(rules[key])


def test_every_violation_code_is_translated_in_every_language() -> None:
    """每個違規代碼在三個語系都有翻譯。"""
    for lang in SUPPORTED_LANGUAGES:
        catalog = _catalog(lang)
        for code in CODES:
            assert f"username_policy.{code}" in catalog, (lang, code)


# ── yaml 載入 ─────────────────────────────────────────────────────────────

_valid_lists = st.lists(well_formed, min_size=1, max_size=4, unique=True)


def _load_text(text: str) -> up.UsernamePolicy:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "username_policy.yaml"
        path.write_text(text, encoding="utf-8")
        return up.load_policy(path)


@settings(max_examples=30)
@given(
    reserved=_valid_lists,
    prefixes=st.lists(st.sampled_from(["sys-", "x", "svc"]), max_size=5),
)
def test_loaded_lists_are_deduplicated_and_complete(reserved: list[str], prefixes: list[str]) -> None:
    """載入時清單去重但不遺漏；前綴保留原本的順序。"""
    payload = {
        "platform_reserved": ["Skylab", "skylab"],
        "linux": {
            "pattern": POLICY.pattern.pattern,
            "min_length": POLICY.min_length,
            "max_length": POLICY.max_length,
            "reserved_prefixes": prefixes,
            "reserved": reserved + reserved,
            "default_user_warn": [],
        },
    }
    policy = _load_text(yaml.safe_dump(payload))
    assert policy.reserved == frozenset(reserved)
    assert policy.reserved_prefixes == tuple(dict.fromkeys(prefixes))
    assert policy.platform_reserved == frozenset({"skylab"})


@example(first=["admin"], second=["root"])
@settings(max_examples=20)
@given(first=_valid_lists, second=_valid_lists)
def test_duplicate_keys_in_the_policy_file_fail_loading(first: list[str], second: list[str]) -> None:
    """政策檔同一層出現兩次同名的鍵要載入失敗，不能默默只留後面那份。

    ``username_policy.yaml`` 開頭寫：「An invalid file fails startup instead of
    silently loosening rules.」但 ``load_policy`` 用 ``yaml.safe_load``，
    ``reserved:`` 不小心寫兩次時前一份清單整個消失（例如 ``admin`` 變成可用），
    啟動照常。repo 裡已有給人手維護 YAML 用的 ``app.utils.strict_yaml``
    （「重複的鍵直接報錯，不默默用後面的蓋掉前面的」），這支沒有用它。
    """
    text = "\n".join(
        [
            "platform_reserved: [skylab]",
            "linux:",
            f'  pattern: "{POLICY.pattern.pattern}"',
            "  min_length: 1",
            "  max_length: 32",
            "  reserved_prefixes: []",
            "  default_user_warn: []",
            f"  reserved: [{', '.join(first)}]",
            f"  reserved: [{', '.join(second)}]",
            "",
        ]
    )
    with pytest.raises(ValueError):
        _load_text(text)
