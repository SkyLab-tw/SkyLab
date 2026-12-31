import base64
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any
from uuid import uuid4

import jwt
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from pwdlib import PasswordHash
from pwdlib.hashers.argon2 import Argon2Hasher
from pwdlib.hashers.bcrypt import BcryptHasher

from app.core.config import settings

password_hash = PasswordHash(
    (
        Argon2Hasher(),
        BcryptHasher(),
    )
)


_FERNET_SALT = b"SkyLab-fernet-v1"
_FERNET_ITERATIONS = 480_000

# The salt the re-encryption migration originally shipped with (2026-04-06).
# It was changed to _FERNET_SALT in 2026-05-22, but databases that had
# already run the migration kept ciphertext derived with this salt, so
# decryption must still accept it. New writes always use _FERNET_SALT;
# scripts/rotate_secret_key.py rewrites legacy-salt ciphertext in place.
_LEGACY_FERNET_SALT = b"campus-cloud-fernet-v1"


def derive_fernet(secret_key: str, *, salt: bytes = _FERNET_SALT) -> Fernet:
    """Derive the at-rest Fernet key from a SECRET_KEY using PBKDF2.

    scripts/rotate_secret_key.py derives its old and new keys through this
    too, so the salt and iteration count live only here.
    """
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_FERNET_ITERATIONS,
    )
    return Fernet(base64.urlsafe_b64encode(kdf.derive(secret_key.encode())))


@lru_cache(maxsize=1)
def _get_fernet() -> Fernet:
    """The Fernet derived from the configured SECRET_KEY (cached)."""
    return derive_fernet(settings.SECRET_KEY)


@lru_cache(maxsize=1)
def _get_legacy_fernet() -> Fernet:
    """The Fernet derived with the pre-rename salt (cached)."""
    return derive_fernet(settings.SECRET_KEY, salt=_LEGACY_FERNET_SALT)


def encrypt_value(plain_text: str) -> str:
    """Encrypt a string value using Fernet symmetric encryption."""
    return _get_fernet().encrypt(plain_text.encode()).decode()


def decrypt_value(encrypted_text: str) -> str:
    """Decrypt a Fernet-encrypted string value.

    Values encrypted before the salt rename still decrypt with the legacy
    salt; anything neither salt can open raises as before.
    """
    try:
        return _get_fernet().decrypt(encrypted_text.encode()).decode()
    except (InvalidToken, ValueError) as exc:
        try:
            return _get_legacy_fernet().decrypt(encrypted_text.encode()).decode()
        except (InvalidToken, ValueError):
            raise exc


ALGORITHM = "HS256"


def _create_token(
    subject: str | Any,
    expires_delta: timedelta,
    token_version: int,
    token_type: str,
    *,
    family_id: str | None = None,
    family_exp: int | None = None,
) -> str:
    expire = datetime.now(timezone.utc) + expires_delta
    to_encode = {
        "exp": expire,
        "sub": str(subject),
        "type": token_type,
        "ver": token_version,
        "jti": uuid4().hex,
    }
    # 登入工作階段（family）：同一條 refresh 輪替鏈共用同一個 id 與絕對到期
    # 時間，讓輪替不能無限往後延。只放在 refresh token 上，access token
    # 效期短、換發時也不需要帶。
    if family_id is not None:
        to_encode["fam"] = family_id
    if family_exp is not None:
        to_encode["fam_exp"] = family_exp
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=ALGORITHM)


def create_access_token(
    subject: str | Any,
    expires_delta: timedelta,
    token_version: int = 0,
) -> str:
    return _create_token(subject, expires_delta, token_version, "access")


def create_refresh_token(
    subject: str | Any,
    expires_delta: timedelta,
    token_version: int = 0,
    *,
    family_id: str | None = None,
    family_exp: int | None = None,
) -> str:
    return _create_token(
        subject,
        expires_delta,
        token_version,
        "refresh",
        family_id=family_id,
        family_exp=family_exp,
    )


# bcrypt 只能處理前 72 位元組；舊版 bcrypt 會自動截斷，bcrypt 5.x 則直接
# 拋 ValueError。相容路徑沿用截斷語意比對，成功後用完整密碼重新雜湊成 Argon2。
_BCRYPT_MAX_BYTES = 72


def verify_password(
    plain_password: str, hashed_password: str
) -> tuple[bool, str | None]:
    if BcryptHasher.identify(hashed_password):
        encoded = plain_password.encode("utf-8")
        if len(encoded) > _BCRYPT_MAX_BYTES:
            if not BcryptHasher().verify(
                encoded[:_BCRYPT_MAX_BYTES], hashed_password
            ):
                return False, None
            return True, password_hash.hash(plain_password)
    return password_hash.verify_and_update(plain_password, hashed_password)


def get_password_hash(password: str) -> str:
    return password_hash.hash(password)
