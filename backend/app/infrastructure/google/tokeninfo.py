"""Google OAuth tokeninfo 端點：驗證 ID token 並取回其宣告內容。

只負責對外 HTTP 呼叫；aud／email_verified／帳號等登入政策由
``services/user/auth_service`` 判斷。
"""

from typing import Any

import httpx

TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
_TIMEOUT_SECONDS = 5.0


class GoogleTokenInfoError(Exception):
    """tokeninfo 驗證失敗的共同基底。"""


class GoogleTokenInfoNetworkError(GoogleTokenInfoError):
    """連不到 Google、Google 暫時不可用（429／5xx）或回傳無法解析的內容。"""


class GoogleTokenInfoRejected(GoogleTokenInfoError):
    """ID token 無效或已過期：Google 回非 200（429／5xx 除外），
    或 token 過長使查詢字串無法組成。"""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"tokeninfo returned HTTP {status_code}")
        self.status_code = status_code


async def fetch_id_token_info(id_token: str) -> dict[str, Any]:
    """向 Google tokeninfo 驗證 ID token，回傳其 JSON 內容。

    Raises:
        GoogleTokenInfoNetworkError: 網路錯誤、Google 回 429／5xx，
            或 200 的內容不是 JSON 物件。
        GoogleTokenInfoRejected: Google 回其他非 200，或 id_token 過長使
            查詢字串無法組成（``httpx.InvalidURL``）。
    """
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            r = await client.get(TOKENINFO_URL, params={"id_token": id_token})
    except httpx.InvalidURL as exc:
        # 查詢字串超過上限時 httpx 在送出請求前就拋出，問題出在送進來的
        # token 本身而非 Google；當成無效 token 讓呼叫端寫登入失敗稽核，
        # 而不是讓未捕捉的例外變成 500。
        raise GoogleTokenInfoRejected(400) from exc
    except httpx.RequestError as exc:
        raise GoogleTokenInfoNetworkError(str(exc)) from exc
    if r.status_code == 429 or r.status_code >= 500:
        # Google 暫時不可用或限流，不是 token 無效。
        raise GoogleTokenInfoNetworkError(
            f"tokeninfo returned HTTP {r.status_code}"
        )
    if r.status_code != 200:
        raise GoogleTokenInfoRejected(r.status_code)
    try:
        data: dict[str, Any] = r.json()
    except ValueError as exc:
        raise GoogleTokenInfoNetworkError(
            "tokeninfo returned a non-JSON response"
        ) from exc
    if not isinstance(data, dict):
        raise GoogleTokenInfoNetworkError(
            "tokeninfo returned a non-object JSON response"
        )
    return data
