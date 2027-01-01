"""``services/user/tokens.create_token_pair`` 的 family（登入工作階段）行為。"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any

import jwt
import pytest

from app.core import security
from app.core.config import settings
from app.services.user import tokens


def _user(*, token_version: int = 0) -> SimpleNamespace:
    # create_token_pair 只讀 id 與 token_version
    return SimpleNamespace(id="user-1", token_version=token_version)


def _decode(token: str) -> dict[str, Any]:
    return jwt.decode(token, settings.SECRET_KEY, algorithms=[security.ALGORITHM])


def test_new_login_gets_fresh_family_with_absolute_expiry() -> None:
    pair = tokens.create_token_pair(_user())

    payload = _decode(pair.refresh_token)
    assert isinstance(payload["fam"], str) and len(payload["fam"]) == 32
    now = int(time.time())
    assert payload["fam_exp"] > now + settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 3600
    assert (
        payload["fam_exp"] <= now + tokens.REFRESH_FAMILY_ABSOLUTE_DAYS * 24 * 3600 + 60
    )
    # access token 不帶 family
    assert "fam" not in _decode(pair.access_token)


def test_rotation_preserves_family_and_caps_refresh_expiry() -> None:
    family_exp = int(time.time()) + 3600
    pair = tokens.create_token_pair(_user(), family_id="fam-1", family_exp=family_exp)

    payload = _decode(pair.refresh_token)
    assert payload["fam"] == "fam-1"
    assert payload["fam_exp"] == family_exp
    assert payload["exp"] <= family_exp
    assert payload["exp"] > int(time.time())


def test_expired_family_cannot_mint_new_refresh_token() -> None:
    with pytest.raises(ValueError):
        tokens.create_token_pair(
            _user(), family_id="fam-1", family_exp=int(time.time()) - 60
        )
