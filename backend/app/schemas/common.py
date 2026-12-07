"""通用 schemas：Token、Message 等"""

from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from app.core.i18n import t


def require_known_timezone(value: str | None) -> str | None:
    """時區必須是 IANA 名稱（``field_validator`` 用；None 表示沒帶）。

    存進或拿來計算一個 "Taipei" 或 "UTC+8" 這種值，排程器每一輪對每個班級做的
    ``ZoneInfo(...)``、或依操作者當地日期算的到期都會跟著出錯，所以一律在
    schema 擋下（422），不默默改用 UTC。
    """
    if value is None:
        return value
    try:
        ZoneInfo(value)
    except (KeyError, ValueError, OSError) as exc:
        # ZoneInfoNotFoundError 是 KeyError；空字串、路徑字元是 ValueError；
        # 部分平台對目錄名稱（例如 "America"）會丟 OSError
        raise ValueError(t("availability.invalid_timezone")) from exc
    return value


class Message(BaseModel):
    """通用訊息回應"""

    message: str


class Token(BaseModel):
    """JWT 存取權杖回應"""

    access_token: str
    refresh_token: str | None = None
    token_type: str = "bearer"


class TokenPayload(BaseModel):
    """JWT Token payload"""

    sub: str | None = None
    type: str | None = None
    ver: int = 0
    jti: str | None = None
    exp: int | None = None
    # 只有 type="totp" 的挑戰 token 會帶：第一階段用的登入方式（password|google|ldap）
    method: str | None = None


class TotpChallenge(BaseModel):
    """第一階段（密碼／Google／LDAP）通過但帳號已綁定兩步驟驗證：

    不發正式 token，改回短效挑戰 token，前端拿驗證碼呼叫 ``/login/totp`` 換取。
    """

    totp_required: bool = True
    totp_token: str


class TotpLoginRequest(BaseModel):
    """第二階段：挑戰 token + Authenticator 驗證碼"""

    totp_token: str
    code: str = Field(min_length=6, max_length=16)


class NewPassword(BaseModel):
    """重設密碼請求"""

    token: str
    new_password: str = Field(min_length=8, max_length=128)
