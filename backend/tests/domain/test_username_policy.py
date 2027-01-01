"""Linux VM 登入帳號（cloud-init ciuser）命名政策的純函式測試。"""

from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

from app.domain import username_policy
from app.domain.username_policy import (
    LinuxUsername,
    errors_of,
    load_policy,
    validate_username,
)


def _codes(name: str) -> list[str]:
    return [v.code for v in validate_username(name)]


@pytest.mark.parametrize(
    ("name", "expected_errors", "expected_warnings"),
    [
        ("jerry", [], []),
        ("student01", [], []),
        ("lab_user-2", [], []),
        ("a" * 32, [], []),
        ("admin", ["LNX_RESERVED"], []),
        ("root", ["LNX_RESERVED"], []),
        ("docker", ["LNX_RESERVED"], []),
        ("Admin", ["LNX_FORMAT"], []),
        ("1user", ["LNX_FORMAT"], []),
        ("user.name", ["LNX_FORMAT"], []),
        ("user$", ["LNX_FORMAT"], []),
        ("a" * 33, ["LNX_FORMAT"], []),
        ("", ["LNX_FORMAT"], []),
        (" jerry", ["LNX_FORMAT"], []),
        ("jerry ", ["LNX_FORMAT"], []),
        ("ｊｅｒｒｙ", ["LNX_FORMAT"], []),
        ("學生", ["LNX_FORMAT"], []),
        ("systemd-foo", ["LNX_RESERVED_PREFIX"], []),
        ("libvirtd", ["LNX_RESERVED_PREFIX"], []),
        ("cloud-init-x", ["LNX_RESERVED_PREFIX"], []),
        ("skylab", ["PLATFORM_RESERVED"], []),
        ("ansible", ["PLATFORM_RESERVED"], []),
        ("ubuntu", [], ["LNX_DEFAULT_USER"]),
        ("ec2-user", [], ["LNX_DEFAULT_USER"]),
        # 一次回傳所有違規，不在第一個就停
        ("systemd-journal", ["LNX_RESERVED", "LNX_RESERVED_PREFIX"], []),
        ("Skylab", ["LNX_FORMAT", "PLATFORM_RESERVED"], []),
    ],
)
def test_validate_username(
    name: str, expected_errors: list[str], expected_warnings: list[str]
) -> None:
    violations = validate_username(name)
    assert [v.code for v in violations if v.severity == "error"] == expected_errors
    assert [v.code for v in violations if v.severity == "warning"] == expected_warnings


def test_violation_carries_localized_message() -> None:
    (violation,) = validate_username("admin")
    assert violation.code == "LNX_RESERVED"
    assert violation.severity == "error"
    assert "admin" in violation.message
    assert violation.message != "username_policy.LNX_RESERVED"


def test_no_silent_normalization() -> None:
    """大寫與前後空白直接回報，不會被轉成合法名稱後放行。"""
    assert "LNX_FORMAT" in _codes("JERRY")
    assert "LNX_FORMAT" in _codes("\tjerry")


def test_policy_loaded_from_yaml_as_frozensets() -> None:
    policy = username_policy.POLICY
    assert isinstance(policy.reserved, frozenset)
    assert {"admin", "sudo", "wheel", "root"} <= policy.reserved
    assert policy.platform_reserved == frozenset({"skylab", "ansible", "provision"})
    assert policy.max_length == 32


def test_load_policy_dedupes_and_rejects_bad_file(tmp_path: Path) -> None:
    good = tmp_path / "policy.yaml"
    good.write_text(
        "platform_reserved: [Skylab, skylab]\n"
        "linux:\n"
        "  pattern: '^[a-z]+$'\n"
        "  min_length: 1\n"
        "  max_length: 32\n"
        "  reserved_prefixes: [systemd-, systemd-]\n"
        "  reserved: [admin, admin]\n"
        "  default_user_warn: [ubuntu]\n",
        encoding="utf-8",
    )
    policy = load_policy(good)
    assert policy.reserved == frozenset({"admin"})
    assert policy.reserved_prefixes == ("systemd-",)
    assert policy.platform_reserved == frozenset({"skylab"})

    # 其餘欄位都補齊，只讓 reserved 是字串而非清單，確保失敗原因是清單型別
    # 檢查，而不是先因缺 pattern 等欄位而拋錯。
    bad = tmp_path / "bad.yaml"
    bad.write_text(
        "platform_reserved: [skylab]\n"
        "linux:\n"
        "  pattern: '^[a-z]+$'\n"
        "  min_length: 1\n"
        "  max_length: 32\n"
        "  reserved_prefixes: []\n"
        "  reserved: admin\n"
        "  default_user_warn: []\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="'reserved' must be a list of strings"):
        load_policy(bad)


class _Model(BaseModel):
    username: LinuxUsername | None = None


def test_schema_field_rejects_errors_but_allows_warnings() -> None:
    assert _Model(username="jerry").username == "jerry"
    assert _Model(username="ubuntu").username == "ubuntu"
    assert _Model().username is None
    with pytest.raises(ValidationError) as exc:
        _Model(username="Skylab")
    message = str(exc.value)
    # 兩條違規的訊息都要列出
    expected = errors_of(validate_username("Skylab"))
    assert len(expected) == 2
    for violation in expected:
        assert violation.message in message


def _write_policy(tmp_path: Path, *, min_length: int, max_length: int) -> Path:
    path = tmp_path / "policy.yaml"
    path.write_text(
        "platform_reserved: [skylab]\n"
        "linux:\n"
        "  pattern: '^[a-z][a-z0-9_-]{0,31}$'\n"
        f"  min_length: {min_length}\n"
        f"  max_length: {max_length}\n"
        "  reserved_prefixes: []\n"
        "  reserved: [admin]\n"
        "  default_user_warn: []\n",
        encoding="utf-8",
    )
    return path


def test_length_limits_are_enforced_not_just_displayed(tmp_path: Path) -> None:
    """只把 max_length 改小（pattern 仍允許 32 字）時，超長名稱也要被擋下。"""
    policy = load_policy(_write_policy(tmp_path, min_length=1, max_length=16))
    assert validate_username("a" * 16, policy) == []
    assert [v.code for v in validate_username("a" * 17, policy)] == ["LNX_FORMAT"]
    assert [v.code for v in validate_username("a" * 30, policy)] == ["LNX_FORMAT"]


def test_min_length_is_enforced(tmp_path: Path) -> None:
    policy = load_policy(_write_policy(tmp_path, min_length=3, max_length=32))
    assert [v.code for v in validate_username("ab", policy)] == ["LNX_FORMAT"]
    assert validate_username("abc", policy) == []


def test_load_policy_rejects_unreachable_max_length(tmp_path: Path) -> None:
    """max_length 超過 pattern 允許的長度（宣告可達、實際不可達）要在載入時報錯。"""
    with pytest.raises(ValueError, match="cannot match a name of length 40"):
        load_policy(_write_policy(tmp_path, min_length=1, max_length=40))


def _write_policy_with_pattern(
    tmp_path: Path, *, pattern: str, min_length: int, max_length: int
) -> Path:
    path = tmp_path / "policy.yaml"
    path.write_text(
        "platform_reserved: [skylab]\n"
        "linux:\n"
        f"  pattern: '{pattern}'\n"
        f"  min_length: {min_length}\n"
        f"  max_length: {max_length}\n"
        "  reserved_prefixes: []\n"
        "  reserved: [admin]\n"
        "  default_user_warn: []\n",
        encoding="utf-8",
    )
    return path


def test_load_policy_accepts_fixed_width_pattern(tmp_path: Path) -> None:
    """pattern 內部固定寬度的分段（2 個字母＋6 位數字）是合法設定，不可誤判。"""
    policy = load_policy(
        _write_policy_with_pattern(
            tmp_path,
            pattern="^[a-z]{2}[0-9]{6}$",
            min_length=8,
            max_length=8,
        )
    )
    assert validate_username("st123456", policy) == []


def test_load_policy_accepts_variable_width_pattern_at_its_minimum(
    tmp_path: Path,
) -> None:
    """變寬度的 pattern 在最小寬度（6 字）也要能載入，長度 6 的名稱要通過。"""
    policy = load_policy(
        _write_policy_with_pattern(
            tmp_path,
            pattern="^[a-z]{3}[0-9]{3,8}$",
            min_length=6,
            max_length=11,
        )
    )
    assert validate_username("abc123", policy) == []
    assert validate_username("abc12345678", policy) == []


def test_load_policy_rejects_min_length_below_pattern_minimum(tmp_path: Path) -> None:
    """min_length 小於 pattern 的最小寬度時要在載入時報錯。"""
    with pytest.raises(ValueError, match="cannot match a name of length 7"):
        load_policy(
            _write_policy_with_pattern(
                tmp_path,
                pattern="^[a-z]{2}[0-9]{6}$",
                min_length=7,
                max_length=8,
            )
        )


def test_load_policy_rejects_inverted_length_limits(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="min_length/max_length"):
        load_policy(_write_policy(tmp_path, min_length=10, max_length=4))


def test_rules_payload_matches_policy() -> None:
    rules = username_policy.rules()
    assert rules["pattern"] == "^[a-z][a-z0-9_-]{0,31}$"
    assert rules["max_length"] == 32
    assert "admin" in rules["reserved"]
    assert rules["reserved"] == sorted(rules["reserved"])
    assert "systemd-" in rules["reserved_prefixes"]
    assert "ubuntu" in rules["default_user_warn"]
    assert "skylab" in rules["platform_reserved"]
