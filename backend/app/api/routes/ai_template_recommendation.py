from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from time import perf_counter
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlmodel import Session

from app.ai.adherence_check import check_adherence
from app.ai.monitoring import (
    new_ai_request_id,
    record_ai_template_call,
    usage_metrics,
)
from app.ai.role_contracts import (
    AdherenceReason,
    AdherenceResult,
    AdherenceVerdict,
)
from app.ai.template_recommendation import options_service
from app.ai.template_recommendation.chat_service import (
    chat_form_snapshot,
    latest_user_request,
    template_adherence_facts,
)
from app.ai.template_recommendation.config import settings
from app.ai.template_recommendation.recommendation_service import (
    TEMPLATE_RECOMMENDATION_CONTRACT,
    ensure_recommendation_form_context_within_limits,
    generate_ai_plan,
    infer_intent_from_chat,
    normalize_ai_result,
    parse_duration_days,
    rule_based_ai_result,
)
from app.ai.template_recommendation.schemas import (
    ChatRequest,
    RecommendationRequest,
)
from app.ai.utils import ensure_conversation_within_limits
from app.api.deps import CurrentUser, SessionDep
from app.api.deps.rate_limit import rate_limit_by_user
from app.core.db import engine
from app.core.i18n import t
from app.exceptions import AppError
from app.infrastructure.ai.template_recommendation import client
from app.infrastructure.ai.vllm_client import VLLMProfileError
from app.services.llm_gateway import ai_gateway_service

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/ai/template-recommendation",
    tags=["ai-template-recommendation"],
)

# 這支會實際打模型：一個帳號沒有節流就能把 GPU 佔滿並累積 token 費用
_MODEL_CALL_RATE_LIMIT = Depends(
    rate_limit_by_user(scope="ai-template", limit=30, window_seconds=60)
)


def _raise_guard_failure(result: AdherenceResult, *, request_id: str) -> None:
    """Expose checker availability/context failures instead of pretending scope refusal."""

    if result.reason_code is AdherenceReason.CHECK_FAILED:
        raise HTTPException(
            status_code=503,
            detail=t("aiTemplateRecommendation.guardUnavailable"),
            headers={"X-AI-Request-ID": request_id},
        )
    if result.verdict is AdherenceVerdict.INSUFFICIENT_CONTEXT:
        raise HTTPException(
            status_code=422,
            detail=t("aiTemplateRecommendation.guardInsufficientContext"),
            headers={"X-AI-Request-ID": request_id},
        )


async def _record_adherence_call(
    *,
    session: Session,
    user_id: Any,
    call_type: str,
    model_name: str,
    request_id: str,
    result: AdherenceResult,
) -> None:
    if not result.allowed:
        logger.warning(
            "Template AI adherence rejected: request_id=%s call_type=%s verdict=%s reason=%s",
            request_id,
            call_type,
            result.verdict.value,
            result.reason_code.value,
        )
    await _record_template_call(
        session=session,
        user_id=user_id,
        call_type=call_type,
        model_name=model_name,
        metrics={
            "request_id": request_id,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "total_tokens": result.total_tokens,
            "elapsed_seconds": result.elapsed_seconds,
            "usage_reported": result.usage_reported,
            "response_model": result.response_model,
        },
        # 檢查器正常判定不通過是模型呼叫成功，不是平台錯誤；只有檢查
        # 本身失敗（CHECK_FAILED）才記 error。阻擋原因由上面的日誌記錄。
        status=(
            "error" if result.reason_code is AdherenceReason.CHECK_FAILED else "success"
        ),
        error_message=(
            result.reason_code.value
            if result.reason_code is AdherenceReason.CHECK_FAILED
            else None
        ),
    )


async def _record_template_call(**kwargs: Any) -> None:
    """Submit scalar usage to the bounded writer without using the request Session."""
    record_ai_template_call(**kwargs)


async def _record_failed_template_call(
    session: Session,
    *,
    user_id: Any,
    call_type: str,
    model_name: str,
    request_id: str,
    started_at: float,
    started_at_utc: datetime,
    exc: Exception,
) -> None:
    """記錄失敗的 template 呼叫（chat／recommend 共用）。"""
    await _record_template_call(
        session=session,
        user_id=user_id,
        call_type=call_type,
        model_name=model_name,
        metrics=usage_metrics(
            {},
            perf_counter() - started_at,
            request_id=request_id,
            started_at=started_at_utc,
        ),
        status="error",
        error_message=str(exc),
    )


def _raise_if_upstream_error(exc: Exception) -> None:
    """模型上游（vLLM）的錯誤一律轉成 502；其他例外交回呼叫端原樣拋出。

    ``VLLMProfileError``（含被截斷、空白或形狀不符的回應）是 ``ValueError`` 的
    子類別，不是 ``httpx.HTTPError``；不處理的話會落到未處理例外的通用 500。
    """
    if isinstance(exc, (httpx.HTTPError, VLLMProfileError)):
        logger.error("vLLM upstream error: %s", exc)
        raise HTTPException(
            status_code=502,
            detail=t("aiTemplateRecommendation.upstreamError"),
        ) from exc


def _is_resource_options_lookup_failure(exc: Exception) -> bool:
    """清單讀取的降級只針對 PVE／DB／連線類失敗，程式錯誤照常往外拋。

    與 ``_is_planner_failure`` 同樣的區分：``KeyError``、``AttributeError`` 這類
    程式錯誤若被換成空清單，只會讓使用者看不到任何範本卻查不到原因。
    """
    if isinstance(exc, (httpx.HTTPError, OSError)):
        return True
    if isinstance(exc, AppError):
        return exc.status_code >= 500
    from sqlalchemy.exc import SQLAlchemyError

    return isinstance(exc, SQLAlchemyError)


def _is_planner_failure(exc: Exception) -> bool:
    """模型這一側的失敗（逾時、上游錯誤、輸出解析失敗）改用規則配置。

    客戶端錯誤（4xx）與程式錯誤照常往外拋，不能被備援配置蓋掉。
    """
    if isinstance(exc, httpx.HTTPError):
        return True
    return isinstance(exc, AppError) and exc.status_code >= 500


@router.post(
    "/recommend",
    response_model=dict[str, Any],
    dependencies=[_MODEL_CALL_RATE_LIMIT],
)
async def recommend(
    request: ChatRequest, current_user: CurrentUser, session: SessionDep
) -> dict[str, Any]:
    ensure_conversation_within_limits(request.messages)
    model_name = settings.VLLM_MODEL_NAME or "unknown"
    started_at = perf_counter()
    started_at_utc = datetime.now(timezone.utc)
    request_id = new_ai_request_id()

    # Keep recommendation to one model round-trip. The planner receives recent
    # conversation verbatim and resolves final intent there.
    # 角色只看登入者的實際角色，文字關鍵字不能把學生判成老師
    extracted_intent = infer_intent_from_chat(
        request, actor_role=getattr(current_user, "role", None)
    )
    form_context = request.form_context
    merged_request = RecommendationRequest(
        goal=extracted_intent.goal_summary,
        role=extracted_intent.role,
        course_context=extracted_intent.course_context,
        budget_mode=extracted_intent.budget_mode,
        needs_public_web=extracted_intent.needs_public_web,
        needs_database=extracted_intent.needs_database,
        requires_gpu=extracted_intent.requires_gpu,
        gpu_declined=extracted_intent.gpu_declined,
        purpose=request.intake_facts.purpose if request.intake_facts else None,
        needs_windows=extracted_intent.needs_windows,
        needs_desktop=extracted_intent.needs_desktop,
        device_nodes=request.device_nodes,
        form_context=form_context,
        duration_days=parse_duration_days(
            request.intake_facts.duration if request.intake_facts else None
        ),
    )
    # 表單快照過大屬於客戶端錯誤：在記錄用量的 try 之前就擋掉
    ensure_recommendation_form_context_within_limits(merged_request)

    # 同步 PVE／DB 呼叫丟到 worker thread：async 路由直接呼叫會凍住 event loop
    def load_options() -> dict[str, Any]:
        with Session(engine) as options_session:
            gpu_options = options_service.resolve_recommend_gpu_options(
                request,
                options_session,
                requires_gpu=merged_request.requires_gpu,
                gpu_declined=merged_request.gpu_declined,
            )
            try:
                return options_service.resolve_resource_options(
                    request,
                    gpu_options,
                    options_session,
                    current_user,
                )
            except Exception as exc:
                if not _is_resource_options_lookup_failure(exc):
                    # 程式錯誤（例如 KeyError）不能被換成空清單：那會讓每次推薦
                    # 都看不到任何範本，卻只留一行沒有堆疊的 WARNING
                    raise
                # PVE 讀不到映像清單時仍給一份規格配置（作業系統留給使用者在表單選），
                # 不要整個請求失敗、只剩一句「已保留你的需求」
                logger.exception(
                    "Unable to load resource options for AI recommendation"
                )
                return {
                    "lxc_os_images": [],
                    "vm_operating_systems": [],
                    "application_templates": [],
                    "gpu_options": gpu_options or [],
                    # GPU 清單與資源清單分開查：GPU 那邊回 None 才是查不到
                    "gpu_lookup_failed": gpu_options is None,
                    "resource_options_unavailable": True,
                }

    resource_options = await asyncio.to_thread(load_options)

    def recompute_gpu_options(
        start_at: datetime | None, end_at: datetime | None, open_ended: bool
    ) -> list[dict[str, Any]] | None:
        # 時段挑定後以實際時段重算 GPU 空位；失敗只記 ERROR 並回 None，
        # normalize 會保留載入時的清單，不能把重算失敗寫成「沒有 GPU」
        with Session(engine) as recompute_session:
            try:
                return options_service.window_adjusted_gpu_options_for_window(
                    recompute_session,
                    start_at=start_at,
                    end_at=end_at,
                    open_ended=open_ended,
                )
            except Exception:
                logger.exception(
                    "Unable to recompute GPU options for the picked schedule"
                )
                return None

    live_nodes_task = asyncio.create_task(
        options_service.get_live_device_nodes_safely()
    )

    try:
        ai_result: dict[str, Any] | None
        try:
            ai_result, ai_metrics = await generate_ai_plan(
                merged_request,
                request.messages,
                resource_options=resource_options,
                request_id=request_id,
            )
        except Exception as exc:
            if not _is_planner_failure(exc):
                raise
            # 模型逾時或上游錯誤：記成失敗，但仍依已收集的需求回一份規則配置，
            # 不要只留給使用者一句「已保留你的需求」
            await _record_failed_template_call(
                session,
                user_id=current_user.id,
                call_type="recommend",
                model_name=model_name,
                request_id=request_id,
                started_at=started_at,
                started_at_utc=started_at_utc,
                exc=exc,
            )
            logger.warning(
                "Template AI planner failed, using rule-based plan: request_id=%s error=%s",
                request_id,
                exc,
            )
            ai_result, ai_metrics = None, {}
        try:
            live_nodes = await asyncio.wait_for(
                asyncio.shield(live_nodes_task),
                timeout=0.25,
            )
        except TimeoutError:
            live_nodes = []
        if live_nodes:
            merged_request.device_nodes = live_nodes

        def build_result(*, fallback: bool) -> dict[str, Any]:
            plan_input = (
                rule_based_ai_result(merged_request, resource_options=resource_options)
                if fallback
                else ai_result or {}
            )
            result = normalize_ai_result(
                plan_input,
                merged_request,
                merged_request.device_nodes,
                resource_options=resource_options,
                fallback=fallback,
                gpu_window_adjuster=recompute_gpu_options,
            )
            result["live_device_nodes"] = [
                node.model_dump() for node in merged_request.device_nodes
            ]
            result["ai_metrics"] = ai_metrics
            # node_connections 只給 normalize 做連線比對，提示詞與前端
            # 回應都不需要，回傳時排除
            result["resource_options"] = {
                key: value
                for key, value in resource_options.items()
                if key != "node_connections"
            }
            return result

        if ai_result is None:
            # build_result 內的 normalize 可能依挑定時段重算 GPU（同步 DB 查詢），
            # 丟到 worker thread，別凍住 event loop
            return await asyncio.to_thread(build_result, fallback=True)
        result = await asyncio.to_thread(build_result, fallback=False)

        # 記錄 template recommend 呼叫（耗時為模型呼叫本身，由 generate_ai_plan 量測）
        await _record_template_call(
            session=session,
            user_id=current_user.id,
            call_type="recommend",
            model_name=model_name,
            preset=merged_request.preset,
            metrics=ai_metrics,
            status="success",
        )

        guard_request_id = f"{request_id}:adherence"
        guard_result = await check_adherence(
            client,
            TEMPLATE_RECOMMENDATION_CONTRACT,
            latest_user_request(request),
            {
                "summary": result.get("summary"),
                "rule_basis": result.get("rule_basis"),
                "recommended_path": result.get("recommended_path"),
                "final_plan": result.get("final_plan"),
            },
            template_adherence_facts(
                phase="propose",
                scope_ref="template_recommendation:recommend",
                allowed_actions=("propose_form_prefill",),
                evidence={
                    "conversation_history": [
                        {"role": str(item.role), "content": str(item.content)}
                        for item in request.messages[-12:]
                    ],
                    "goal": merged_request.goal,
                    "form_context": chat_form_snapshot(request),
                    "requires_gpu": merged_request.requires_gpu,
                    "needs_windows": merged_request.needs_windows,
                    "needs_desktop": merged_request.needs_desktop,
                    "application_templates": resource_options.get(
                        "application_templates", []
                    )[:20],
                    "available_lxc_images": [
                        item.get("value")
                        for item in resource_options.get("lxc_os_images", [])[:20]
                    ],
                    "available_vm_template_ids": [
                        item.get("template_id")
                        for item in resource_options.get("vm_operating_systems", [])[
                            :20
                        ]
                    ],
                    "available_gpus": [
                        {
                            "mapping_id": item.get("mapping_id"),
                            "model": item.get("model"),
                            "description": item.get("description"),
                            "available_count": item.get("available_count"),
                        }
                        for item in resource_options.get("gpu_options", [])[:20]
                    ],
                },
            ),
            guard_request_id,
            model_name=model_name,
            phase="propose",
        )
        await _record_adherence_call(
            session=session,
            user_id=current_user.id,
            call_type="recommend_adherence",
            model_name=model_name,
            request_id=guard_request_id,
            result=guard_result,
        )
        if not guard_result.allowed:
            # 不採用這次模型挑的欄位，改回不經模型的規則配置；檢查器失敗也一樣，
            # 回傳內容完全不含模型輸出，不需要再擋下整份配置。
            return await asyncio.to_thread(build_result, fallback=True)

        return result
    except HTTPException:
        raise
    except Exception as exc:
        await _record_failed_template_call(
            session,
            user_id=current_user.id,
            call_type="recommend",
            model_name=model_name,
            request_id=request_id,
            started_at=started_at,
            started_at_utc=started_at_utc,
            exc=exc,
        )
        _raise_if_upstream_error(exc)
        raise
    finally:
        live_nodes_task.cancel()
        await asyncio.gather(live_nodes_task, return_exceptions=True)


@router.get("/usage/my", summary="查看我的 Template 使用統計")
def get_my_template_usage(
    current_user: CurrentUser,
    session: SessionDep,
    start_date: datetime | None = None,
    end_date: datetime | None = None,
    tz: str | None = Query(default=None, max_length=64),
) -> dict[str, Any]:
    """查看當前使用者的 Template 呼叫統計（最近 30 天）"""
    start_date, end_date = ai_gateway_service.default_usage_window(start_date, end_date)
    return ai_gateway_service.get_user_template_usage_stats(
        session=session,
        user_id=current_user.id,
        start_date=start_date,
        end_date=end_date,
        tz=tz,
    )
