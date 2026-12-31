"""Tests for app.core.security crypto + password helpers (pure unit).

No DB / no Redis. Exercises:
- Fernet encrypt/decrypt round-trip (singleton key)
- Password hashing: argon2 by default + bcrypt verify+upgrade
- JWT helpers already covered in test_security_jwt.py
"""

from __future__ import annotations

import pytest

from app.core.security import (
    decrypt_value,
    encrypt_value,
    get_password_hash,
    verify_password,
)

# ─── Fernet encrypt / decrypt ────────────────────────────────────────────────


def test_encrypt_decrypt_round_trip_ascii() -> None:
    plain = "the quick brown fox jumps over the lazy dog"
    token = encrypt_value(plain)
    assert token != plain
    assert decrypt_value(token) == plain


def test_encrypt_decrypt_round_trip_unicode() -> None:
    plain = "校園雲端 — SkyLab — 你好 🚀"
    assert decrypt_value(encrypt_value(plain)) == plain


def test_encrypt_decrypt_empty_string() -> None:
    assert decrypt_value(encrypt_value("")) == ""


def test_encrypt_produces_different_tokens_each_call() -> None:
    """Fernet uses random IVs, so two encryptions of the same plaintext differ."""
    a = encrypt_value("same-value")
    b = encrypt_value("same-value")
    assert a != b
    assert decrypt_value(a) == decrypt_value(b) == "same-value"


def test_decrypt_invalid_token_raises() -> None:
    from cryptography.fernet import InvalidToken

    with pytest.raises(InvalidToken):
        decrypt_value("not-a-fernet-token")


def test_decrypt_value_accepts_legacy_salt() -> None:
    """密文在 salt 改名前（campus-cloud-fernet-v1）加密，仍要解得開。"""
    from app.core import security
    from app.core.config import settings

    security._get_fernet.cache_clear()
    security._get_legacy_fernet.cache_clear()
    legacy = security.derive_fernet(
        settings.SECRET_KEY, salt=b"campus-cloud-fernet-v1"
    )
    token = legacy.encrypt(b"legacy-salt-secret").decode()

    assert decrypt_value(token) == "legacy-salt-secret"


# ─── Password hashing ────────────────────────────────────────────────────────


def test_get_password_hash_uses_argon2_prefix() -> None:
    """pwdlib defaults to the first hasher (Argon2) for new hashes."""
    digest = get_password_hash("Sup3rSecret!")
    assert digest.startswith("$argon2")


def test_password_hash_is_unique_per_call_due_to_salt() -> None:
    a = get_password_hash("same-pw")
    b = get_password_hash("same-pw")
    assert a != b


def test_verify_password_correct_password_returns_true() -> None:
    digest = get_password_hash("CorrectHorseBatteryStaple")
    ok, updated = verify_password("CorrectHorseBatteryStaple", digest)
    assert ok is True
    # No upgrade needed for argon2 → updated should be None
    assert updated is None


def test_verify_password_wrong_password_returns_false() -> None:
    digest = get_password_hash("right-pw")
    ok, _updated = verify_password("wrong-pw", digest)
    assert ok is False


def test_verify_password_against_legacy_bcrypt_upgrades_to_argon2() -> None:
    """A legacy bcrypt hash should verify and signal upgrade to argon2."""
    from pwdlib.hashers.bcrypt import BcryptHasher

    legacy = BcryptHasher().hash("legacy-pw")
    assert legacy.startswith("$2")  # bcrypt prefix

    ok, upgraded = verify_password("legacy-pw", legacy)
    assert ok is True
    # Upgraded hash should be argon2 — pwdlib returns the new hash so caller can persist it
    assert upgraded is not None
    assert upgraded.startswith("$argon2")


def test_verify_password_legacy_bcrypt_truncates_over_72_bytes() -> None:
    """bcrypt 5.x 對超過 72 位元組的密碼拋 ValueError；舊雜湊是截斷後算的。

    以前 72 位元組的密碼算出的 bcrypt 雜湊，輸入 80 位元組（前 72 位元組
    相同）時應驗證通過，並以完整密碼升級成 Argon2；錯誤的長密碼應回失敗
    而不是拋例外。
    """
    from pwdlib.hashers.bcrypt import BcryptHasher

    legacy = BcryptHasher().hash("a" * 72)
    ok, upgraded = verify_password("a" * 80, legacy)
    assert ok is True
    assert upgraded is not None
    assert upgraded.startswith("$argon2")
    # 升級後的雜湊要用完整密碼驗證，而不是截斷後的 72 位元組
    ok_after_upgrade, _ = verify_password("a" * 80, upgraded)
    assert ok_after_upgrade is True

    ok_wrong, upgraded_wrong = verify_password("b" * 80, legacy)
    assert ok_wrong is False
    assert upgraded_wrong is None


def test_verify_password_legacy_bcrypt_truncates_by_bytes_not_characters() -> None:
    """截斷單位是 UTF-8 位元組：72 位元組 = 36 個 'é'，第 37 個起應被忽略。"""
    from pwdlib.hashers.bcrypt import BcryptHasher

    legacy = BcryptHasher().hash("é" * 36)
    ok, upgraded = verify_password("é" * 40, legacy)
    assert ok is True
    assert upgraded is not None
    assert upgraded.startswith("$argon2")


def test_verify_password_argon2_accepts_over_72_bytes() -> None:
    """Argon2 沒有 72 位元組上限，長密碼照常驗證。"""
    digest = get_password_hash("x" * 100)
    ok, _updated = verify_password("x" * 100, digest)
    assert ok is True
