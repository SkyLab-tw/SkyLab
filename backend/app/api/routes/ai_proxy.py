"""Campus-owned, OpenAI-compatible AI API relay.

The relay deliberately exposes a small data-plane allowlist.  It validates a
Campus ``ccai_*`` credential, applies the Campus account quota, then replaces the
client's Authorization header with the restricted LiteLLM service key.  It is
not a generic proxy to the LiteLLM administration or health APIs.

路由只做驗證、額度與 body 檢查；轉送、串流與用量入帳在
``app.services.llm_gateway.relay_service``。

生成請求依序檢查（額度以帳號為單位，管理員點數與同時進行數無限、不受模型下線限制）：
1. 解析 body、取得 model；不支援串流的端點帶 stream → 400（不扣點）
2. 模型每人上限為 0（下線）→ 403 model_not_allowed（不扣點）
3. 帳號每分鐘點數（60 秒加權滑動視窗）：呼叫一次扣 20 ÷ N 點，N 是該模型的每人每分鐘
   次數（沒設定 20、不限則不扣點）→ 429 scope=account。帳號點數無限或扣點為 0 時不碰 Redis
4. 同時進行數（排隊＋處理中）→ 429 scope=in_progress
"""

from __future__ import annotations

import json
import logging
import math
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse, Response
from sqlmodel import Session

from app.api.ai_capacity import run_ai_db
from app.api.deps import AIAPIUserDep
from app.api.request_body import read_limited_body
from app.core.db import engine
from app.core.i18n import t
from app.core.permissions import is_admin
from app.features.ai.config import settings as ai_api_settings
from app.infrastructure.redis import (
    AI_PROXY_SCOPE,
    ai_points_rate_limit_key,
    check_rate_limit_by_key,
    check_weighted_rate_limit_by_key,
    get_redis,
    peek_weighted_rate_limit_by_key,
)
from app.schemas.ai_proxy import (
    ModelLimitStatus,
    RateLimitStatusResponse,
    UsageStatsResponse,
)
from app.services.llm_gateway import ai_gateway_service, relay_service
from app.services.llm_gateway.model_capacity import model_capacity
from app.services.resource import quota_service
from app.services.resource.quota_policy import (
    AI_POINT_SCALE,
    AIAccountQuota,
    ai_call_cost,
    resolve_ai_account_quota,
    resolve_ai_model_limit,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ai-proxy", tags=["ai_proxy"])


def _reject_non_finite_json_number(value: str) -> None:
    raise ValueError(f"non-finite JSON number: {value}")


def _parse_finite_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"JSON number exceeds finite float range: {value}")
    return parsed


AI_QUOTA_WINDOW_SECONDS = 60
# 上游只回單一 JSON；帶 stream 會被 relay 當成 SSE 轉送，用量也記不到。
NON_STREAMING_ENDPOINTS = frozenset({"embeddings", "decisions"})


async def _account_quota(user: Any) -> AIAccountQuota:
    """帳號生效的額度：角色預設／個人覆寫來自認證結果，角色預設值來自設定快取。"""
    config = await quota_service.ai_quota_config_cache.get(run_ai_db)
    return resolve_ai_account_quota(
        role=user.role,
        admin=is_admin(user),
        override=user.ai_rpm_override,
        config=config,
        in_progress_override=user.ai_max_in_progress_override,
    )


async def _model_limits() -> dict[str, int | None] | None:
    """模型每人上限；從未載入成功時為 None（每個模型都用預設 20）。"""
    return await quota_service.ai_model_limits_cache.get(run_ai_db)


def _quota_exceeded(
    *,
    scope: str,
    limit: int,
    current: int,
    retry_after: int,
    message: str,
) -> HTTPException:
    detail: dict[str, Any] = {
        "error": "rate_limit_exceeded",
        "message": message,
        "scope": scope,
        "limit": limit,
        "current": current,
        "reset_at": datetime.fromtimestamp(
            time.time() + retry_after, tz=timezone.utc
        ).isoformat(),
    }
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        headers={"Retry-After": str(retry_after)},
        detail=detail,
    )


async def _consume_points(*, user_key: str, points: int, cost: int) -> None:
    """帳號每分鐘點數：扣 ``cost``（千分之一點）；超過 ``points`` 點回 429 scope=account。"""
    redis = await get_redis()
    allowed, rate_info = await check_weighted_rate_limit_by_key(
        redis,
        key=ai_points_rate_limit_key(user_key),
        budget=points * AI_POINT_SCALE,
        cost=cost,
        window_seconds=AI_QUOTA_WINDOW_SECONDS,
        scope=AI_PROXY_SCOPE,
    )
    if allowed:
        return
    raise _quota_exceeded(
        scope="account",
        limit=points,
        current=rate_info["current"] // AI_POINT_SCALE,
        retry_after=AI_QUOTA_WINDOW_SECONDS,
        message=t(
            "aiProxy.rateLimitExceeded",
            limit=points,
            window_seconds=AI_QUOTA_WINDOW_SECONDS,
        ),
    )


async def _enforce_models_rate_limit(*, credential: Any) -> None:
    """列模型清單的防濫用限制（每把金鑰的申請每分鐘 30 次），不消耗生成額度。"""
    redis = await get_redis()
    allowed, rate_info = await check_rate_limit_by_key(
        redis,
        key=f"ai-models:{credential.request_id}",
        limit=30,
        window_seconds=60,
        scope="ai-proxy-models",
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(rate_info["window_seconds"])},
            detail={
                "error": "rate_limit_exceeded",
                "message": t(
                    "aiProxy.rateLimitExceeded",
                    limit=rate_info["limit"],
                    window_seconds=rate_info["window_seconds"],
                ),
                "limit": rate_info["limit"],
                "current": rate_info["current"],
                "reset_at": rate_info["reset_at"].isoformat(),
            },
        )


async def _json_payload(request: Request) -> dict[str, Any] | JSONResponse:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if not (
        media_type == "application/json"
        or (media_type.startswith("application/") and media_type.endswith("+json"))
    ):
        return relay_service.openai_error(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            "Content-Type must be application/json.",
            error_type="invalid_request_error",
            code="unsupported_media_type",
        )

    try:
        body = await read_limited_body(
            request, max_bytes=ai_api_settings.ai_api_max_request_body_bytes
        )
    except HTTPException as exc:
        return relay_service.openai_error(
            exc.status_code,
            "Request body exceeds the configured AI API limit."
            if exc.status_code == 413
            else "Request body upload timed out.",
            error_type="invalid_request_error",
            code="request_too_large" if exc.status_code == 413 else "request_timeout",
        )
    try:
        payload = json.loads(
            body,
            parse_constant=_reject_non_finite_json_number,
            parse_float=_parse_finite_json_float,
        )
    # JSONDecodeError 之外，非 UTF-8（UnicodeDecodeError）、超長整數（ValueError）
    # 與過深巢狀（RecursionError）也都是格式錯誤，一律回 invalid_json 400。
    except (ValueError, RecursionError):
        return relay_service.openai_error(
            status.HTTP_400_BAD_REQUEST,
            "Request body must be valid JSON.",
            error_type="invalid_request_error",
            code="invalid_json",
        )
    if not isinstance(payload, dict):
        return relay_service.openai_error(
            status.HTTP_400_BAD_REQUEST,
            "Request body must be a JSON object.",
            error_type="invalid_request_error",
            code="invalid_request",
        )
    return payload


def _request_model(payload: dict[str, Any]) -> str | JSONResponse:
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        return relay_service.openai_error(
            status.HTTP_400_BAD_REQUEST,
            "model is required and must be a non-empty string.",
            error_type="invalid_request_error",
            code="invalid_model",
        )
    return model.strip()


async def _relay_generation(
    *,
    endpoint: str,
    request: Request,
    user_and_credential: tuple[Any, Any],
) -> Response:
    user, credential = user_and_credential
    quota = await _account_quota(user)
    user_key = str(user.id)

    payload = await _json_payload(request)
    if isinstance(payload, JSONResponse):
        return payload
    model_name = _request_model(payload)
    if isinstance(model_name, JSONResponse):
        return model_name
    if endpoint in NON_STREAMING_ENDPOINTS and payload.get("stream") not in (None, False):
        return relay_service.openai_error(
            status.HTTP_400_BAD_REQUEST,
            "This endpoint does not support streaming.",
            error_type="invalid_request_error",
            code="stream_not_supported",
        )

    if not quota.exempt:
        model_limit = resolve_ai_model_limit(model_name, await _model_limits())
        if model_limit == 0:
            return relay_service.openai_error(
                status.HTTP_403_FORBIDDEN,
                "This model is not available.",
                error_type="invalid_request_error",
                code="model_not_allowed",
            )
        cost = ai_call_cost(model_limit)
        if quota.rpm is not None and cost > 0:
            await _consume_points(user_key=user_key, points=quota.rpm, cost=cost)

    try:
        release = relay_service.in_progress.acquire(user_key, quota.max_in_progress)
    except relay_service.InProgressLimitExceeded as exc:
        raise _quota_exceeded(
            scope="in_progress",
            limit=exc.limit,
            current=exc.current,
            retry_after=1,
            message=t("aiProxy.inProgressExceeded", limit=exc.limit),
        ) from None
    try:
        return await relay_service.relay_generation(
            endpoint=endpoint,
            request=request,
            payload=payload,
            model_name=model_name,
            user=user,
            credential=credential,
            release_in_progress=release,
        )
    except BaseException:
        # relay 結束時本來就會歸還；這裡涵蓋它還沒接手名額就失敗的情況（重複呼叫無害）
        release()
        raise


@router.post(
    "/chat/completions",
    summary="Chat completions",
    description="Relay an OpenAI-compatible chat completion to LiteLLM.",
)
async def chat_completions(
    request: Request,
    user_and_credential: AIAPIUserDep,
) -> Response:
    return await _relay_generation(
        endpoint="chat/completions",
        request=request,
        user_and_credential=user_and_credential,
    )


@router.post(
    "/completions",
    summary="Completions",
    description="Relay an OpenAI-compatible completion to LiteLLM.",
)
async def completions(
    request: Request,
    user_and_credential: AIAPIUserDep,
) -> Response:
    return await _relay_generation(
        endpoint="completions",
        request=request,
        user_and_credential=user_and_credential,
    )


@router.post(
    "/responses",
    summary="Responses",
    description="Relay an OpenAI-compatible Responses API request to LiteLLM.",
)
async def responses(
    request: Request,
    user_and_credential: AIAPIUserDep,
) -> Response:
    return await _relay_generation(
        endpoint="responses",
        request=request,
        user_and_credential=user_and_credential,
    )


@router.post(
    "/embeddings",
    summary="Embeddings",
    description="Relay an OpenAI-compatible embeddings request to LiteLLM.",
)
async def embeddings(
    request: Request,
    user_and_credential: AIAPIUserDep,
) -> Response:
    return await _relay_generation(
        endpoint="embeddings",
        request=request,
        user_and_credential=user_and_credential,
    )


@router.post(
    "/decisions",
    summary="Decisions",
    description="Relay an OpenAI-compatible Decisions API request to LiteLLM.",
)
async def decisions(
    request: Request,
    user_and_credential: AIAPIUserDep,
) -> Response:
    return await _relay_generation(
        endpoint="decisions",
        request=request,
        user_and_credential=user_and_credential,
    )


@router.get(
    "/models",
    summary="List available models",
    description="List the models available through the restricted LiteLLM identity.",
)
async def list_models(request: Request, user_and_credential: AIAPIUserDep) -> Response:
    user, credential = user_and_credential
    await _enforce_models_rate_limit(credential=credential)
    return await relay_service.list_models(request, user=user)


@router.get(
    "/usage/my",
    response_model=UsageStatsResponse,
    summary="View my usage statistics",
)
async def get_my_usage_stats(
    user_and_credential: AIAPIUserDep,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
) -> dict[str, Any]:
    user, _credential = user_and_credential
    start_date, end_date = ai_gateway_service.default_usage_window(start_date, end_date)

    def load_stats() -> dict[str, Any]:
        with Session(engine) as session:
            return ai_gateway_service.get_user_usage_stats(
                session=session,
                user_id=user.id,
                start_date=start_date,
                end_date=end_date,
            )

    stats = await run_ai_db(load_stats)
    logger.info("AI API usage requested by user=%s", user.id)
    return stats


@router.get(
    "/rate-limit/status",
    response_model=RateLimitStatusResponse,
    summary="View rate limit status",
)
async def get_rate_limit_status(
    user_and_credential: AIAPIUserDep,
) -> RateLimitStatusResponse:
    """帳號額度、各模型每人上限與同時進行數；查詢本身不消耗額度。

    帳號的 ``limit_per_minute``、``current_usage``、``remaining`` 是點數（等於預設
    N=20 模型的次數）；模型的 ``current``、``remaining`` 換算成該模型的次數。
    """
    user, _credential = user_and_credential
    quota = await _account_quota(user)
    user_key = str(user.id)
    reset_at = datetime.fromtimestamp(
        time.time() + AI_QUOTA_WINDOW_SECONDS, tz=timezone.utc
    )
    budget = None if quota.rpm is None else quota.rpm * AI_POINT_SCALE
    used: int | None = 0
    redis = await get_redis()
    if redis is not None:
        used = await peek_weighted_rate_limit_by_key(
            redis,
            key=ai_points_rate_limit_key(user_key),
            window_seconds=AI_QUOTA_WINDOW_SECONDS,
        )
    unavailable = used is None
    used = used or 0
    model_limits = (
        [] if quota.exempt else _model_limit_statuses(await _model_limits(), budget, used)
    )
    return RateLimitStatusResponse(
        limit_per_minute=quota.rpm,
        source=quota.source,
        max_in_progress=quota.max_in_progress,
        in_progress=relay_service.in_progress.count(user_key),
        reset_at=reset_at,
        current_usage=used // AI_POINT_SCALE,
        remaining=None if budget is None else max(0, budget - used) // AI_POINT_SCALE,
        model_limits=model_limits,
        disabled=redis is None,
        error="rate_limit_status_unavailable" if unavailable else None,
    )


def _model_limit_statuses(
    limits: dict[str, int | None] | None, budget: int | None, used: int
) -> list[ModelLimitStatus]:
    """LiteLLM 上線的模型（從沒讀到時沒有）加上 DB 有設定但不上線的，換算成次數。"""
    names: dict[str, str] = {}
    for alias in model_capacity.models():
        names.setdefault(alias.lower(), alias)
    for model in limits or {}:
        names.setdefault(model, model)
    statuses: list[ModelLimitStatus] = []
    for model in sorted(names.values(), key=str.lower):
        limit = resolve_ai_model_limit(model, limits)
        if limit == 0:
            statuses.append(ModelLimitStatus(model=model, limit=0, current=0, remaining=0))
            continue
        cost = ai_call_cost(limit)
        statuses.append(
            ModelLimitStatus(
                model=model,
                limit=limit,
                current=used // cost if cost else 0,
                remaining=(
                    None
                    if budget is None or not cost
                    else max(0, budget - used) // cost
                ),
            )
        )
    return statuses
