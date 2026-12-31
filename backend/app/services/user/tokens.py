"""登入成功後發正式 access + refresh token 對的唯一實作。

密碼／Google（auth_service）、LDAP（ldap_auth_service）與兩步驟驗證第二階段
（totp_service）共用；獨立成葉模組，避免 auth_service ⇄ totp_service 循環 import。

refresh token 屬於一條登入工作階段（family）：新登入產生新的 family id 與
絕對到期時間，輪替時沿用同一組。每次輪替都會重新給一張效期
``REFRESH_TOKEN_EXPIRE_DAYS`` 的 refresh token，若沒有絕對到期，偷到 token
的人只要每幾天換一次就能無限保有存取權；絕對到期把這條鏈綁死在登入當下
算好的時間點，輪替時新 token 的效期不得超過它。
"""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.core import security
from app.core.config import settings
from app.models import User
from app.schemas import Token

#: 一條登入工作階段的絕對存活上限（天）：從登入當下算起，超過就必須重新
#: 登入，不能靠輪替把 refresh token 一直往後延。
REFRESH_FAMILY_ABSOLUTE_DAYS = 30


def create_token_pair(
    user: User, *, family_id: str | None = None, family_exp: int | None = None
) -> Token:
    """Create access + refresh token pair bound to the user's token_version.

    沒帶 family 時是新登入：產生新的 family id 與絕對到期時間。帶了
    family 時是輪替：沿用同一組，refresh token 的效期壓在絕對到期之內。
    """
    access_token = security.create_access_token(
        user.id,
        expires_delta=timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
        token_version=user.token_version,
    )
    now = int(datetime.now(timezone.utc).timestamp())
    if family_id is None:
        family_id = uuid4().hex
        family_exp = now + REFRESH_FAMILY_ABSOLUTE_DAYS * 24 * 3600
    elif family_exp is None:
        # 只帶 id 不帶絕對到期（舊版簽發的 token 輪替時）：給一個新的絕對
        # 到期時間，不要讓這條鏈失去上限；id 沿用，仍是同一條鏈。
        family_exp = now + REFRESH_FAMILY_ABSOLUTE_DAYS * 24 * 3600
    refresh_delta = timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    remaining = family_exp - now
    if remaining <= 0:
        raise ValueError("refresh token family has already expired")
    refresh_delta = min(refresh_delta, timedelta(seconds=remaining))
    refresh_token = security.create_refresh_token(
        user.id,
        expires_delta=refresh_delta,
        token_version=user.token_version,
        family_id=family_id,
        family_exp=family_exp,
    )
    return Token(access_token=access_token, refresh_token=refresh_token)
