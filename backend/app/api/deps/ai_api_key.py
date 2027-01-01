"""
AI API Key 认证依赖
"""

import logging
import secrets
from typing import Annotated

from fastapi import Depends, Header, HTTPException, status
from sqlmodel import Session, col, select

from app.api.ai_capacity import run_ai_db
from app.api.deps.database import SessionDep
from app.core.db import end_read_transaction, engine
from app.core.i18n import t
from app.core.security import decrypt_value
from app.models import (
    API_KEY_PREFIX_LENGTH,
    LEGACY_API_KEY_PREFIX_LENGTH,
    AIAPICredential,
    User,
    get_datetime_utc,
)
from app.services.llm_gateway.auth_cache import (
    AIAPICredentialSnapshot,
    AIAPIUserSnapshot,
    AuthResult,
    ai_auth_cache,
    snapshot_identity,
)

logger = logging.getLogger(__name__)


class AIAPIKeyRejected(HTTPException):
    """認證失敗（401）；``reason`` 是 ``ai_api_key.*`` 的訊息代碼，供快取記住原因。"""

    def __init__(self, reason: str) -> None:
        super().__init__(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=t(f"ai_api_key.{reason}"),
        )
        self.reason = reason


def _bearer_api_key(authorization: str) -> str:
    if not authorization.startswith("Bearer "):
        raise AIAPIKeyRejected("invalid_auth_format")
    # removeprefix 只切掉開頭那一個 "Bearer "；replace 會把金鑰內部同樣的
    # 字串也一併刪掉，讓合法金鑰驗不過
    api_key = authorization.removeprefix("Bearer ").strip()
    if not api_key:
        raise AIAPIKeyRejected("api_key_required")
    # 平台核發的金鑰都是 token_urlsafe 的 ASCII 字元；標頭以 latin-1 解碼，
    # 尾端夾了非 ASCII 字元的金鑰不可能對得上任何有效金鑰，先擋掉，
    # 不要讓它走到 secrets.compare_digest 拋 TypeError 變成 500。
    if not api_key.isascii():
        raise AIAPIKeyRejected("invalid_or_revoked")
    return api_key


def get_current_user_by_ai_api_key(
    session: SessionDep,
    authorization: str = Header(..., description="Bearer ccai_xxx"),
) -> tuple[User, AIAPICredential]:
    """
    通过 AI API Key (ccai_xxx) 验证用户身份

    Returns:
        tuple[User, AIAPICredential]: 用户对象和凭证对象

    Raises:
        HTTPException: 401 如果认证失败
    """
    # 1. 提取 token
    api_key = _bearer_api_key(authorization)

    # 2. 用 prefix 縮小查詢範圍。新金鑰存 16 字元前綴，2026-09 之前核發的只有
    #    8 字元，兩種長度都要查，舊金鑰才不會在換算法後突然驗不過。
    prefix_candidates = {
        api_key[: min(API_KEY_PREFIX_LENGTH, len(api_key))],
        api_key[: min(LEGACY_API_KEY_PREFIX_LENGTH, len(api_key))],
    }

    candidates = session.exec(
        select(AIAPICredential)
        .where(col(AIAPICredential.api_key_prefix).in_(prefix_candidates))
        .where(col(AIAPICredential.revoked_at).is_(None))
    ).all()

    # 3. 逐一解密比對，找到真正匹配的憑證（用 compare_digest 避免時序側通道）
    credential = None
    for cand in candidates:
        try:
            decrypted_key = decrypt_value(cand.api_key_encrypted)
        except Exception:
            # 解不開代表加密金鑰換過或資料損毀，不是金鑰打錯；不留紀錄的話，
            # 呼叫端只會看到「金鑰無效」而無從查起
            logger.error(
                "Failed to decrypt AI API credential %s", cand.id, exc_info=True
            )
            continue
        # 以 bytes 比較：str 版只接受 ASCII，非 ASCII 字元會拋 TypeError
        if secrets.compare_digest(decrypted_key.encode(), api_key.encode()):
            credential = cand
            break

    if not credential:
        raise AIAPIKeyRejected("invalid_or_revoked")

    # 4. 检查过期
    if credential.expires_at and credential.expires_at < get_datetime_utc():
        raise AIAPIKeyRejected("api_key_expired")

    # 5. 获取用户并检查状态
    user = session.get(User, credential.user_id)
    if not user:
        raise AIAPIKeyRejected("user_not_found")

    if not user.is_active:
        raise AIAPIKeyRejected("user_inactive")

    # 認證只需要讀取資料；不要讓這個 transaction 跟著後續 Redis、
    # LiteLLM／vLLM I/O 一直持有 DB connection。
    end_read_transaction(session)
    return user, credential


def _authenticate(authorization: str) -> AuthResult:
    """查 DB 認證；成功回傳快照，失敗回傳原因代碼（由快取決定是否記住）。"""
    with Session(engine) as session:
        try:
            user, credential = get_current_user_by_ai_api_key(
                session=session, authorization=authorization
            )
        except AIAPIKeyRejected as exc:
            return exc.reason
        return snapshot_identity(user, credential)


async def authenticate_ai_api_key(
    authorization: str = Header(..., description="Bearer ccai_xxx"),
) -> tuple[AIAPIUserSnapshot, AIAPICredentialSnapshot]:
    api_key = _bearer_api_key(authorization)
    result = await ai_auth_cache.get(
        api_key, lambda: run_ai_db(_authenticate, authorization)
    )
    if isinstance(result, str):
        raise AIAPIKeyRejected(result)
    return result


# 类型标注（用于依赖注入）
AIAPIUserDep = Annotated[
    tuple[AIAPIUserSnapshot, AIAPICredentialSnapshot],
    Depends(authenticate_ai_api_key),
]


__all__ = ["get_current_user_by_ai_api_key", "AIAPIUserDep"]
