"""AI 呼叫的 Prometheus 指標（``skylab_ai_*``）。

使用者 API 金鑰（``source=api_key``）與內建 AI 功能（``source=platform``）的每次
呼叫在寫用量紀錄時一併更新指標；Grafana「SkyLab AI」儀表板用這些指標看 Campus
這一側的請求量、錯誤、延遲與 token，vLLM 引擎本身的佇列／KV cache 則直接抓 vLLM。

``model`` 是呼叫端填的字串，不能直接當 label：只有 LiteLLM 成功服務過、或 AI
健康探測從 LiteLLM 查到的模型名稱才保留，其餘歸成 ``other``（上限
``MAX_MODEL_LABELS``），時間序列數量才有上限。
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterable

from app.core import metrics

logger = logging.getLogger(__name__)

MAX_MODEL_LABELS = 100
OTHER_MODEL = "other"
UNKNOWN_MODEL = "unknown"
REQUEST_TYPES = frozenset({
    "chat_completion", "completion", "response", "embedding", "decision",
    "ai_assistant", "ai_assistant_adherence",
    # 2026-11 之前的導覽與畫面說明；歷史紀錄仍用這幾個類型
    "ai_nav", "ai_help", "contextual_help_adherence",
    "pve_chat", "pve_chat_adherence",
    "chat", "chat_adherence", "recommend", "recommend_adherence",
    "teacher_judge_chat",
})

_lock = threading.Lock()
_known_models: set[str] = set()


def _clean(model: str | None) -> str:
    return (model or "").strip()[:100]


def remember_models(names: Iterable[str]) -> None:
    """AI 健康探測查到的模型：之後即使呼叫失敗也用真名當 label。"""
    with _lock:
        for name in names:
            cleaned = _clean(name)
            if cleaned and len(_known_models) < MAX_MODEL_LABELS:
                _known_models.add(cleaned)


def model_label(model: str | None, *, served: bool) -> str:
    """呼叫端的 model → 指標 label。``served``：LiteLLM 成功回應（alias 一定有效）。"""
    name = _clean(model)
    if not name:
        return UNKNOWN_MODEL
    with _lock:
        if name in _known_models:
            return name
        if served and len(_known_models) < MAX_MODEL_LABELS:
            _known_models.add(name)
            return name
    return OTHER_MODEL


def reset_known_models() -> None:
    """測試用。"""
    with _lock:
        _known_models.clear()


def update_proxy_admission(*, active: int, waiting: int) -> None:
    """Update bounded proxy admission queue gauges without affecting requests."""
    try:
        metrics.AI_PROXY_INFLIGHT.set(max(active, 0))
        metrics.AI_PROXY_WAITING.set(max(waiting, 0))
    except Exception:
        logger.debug("Updating AI proxy admission gauges failed", exc_info=True)


def observe_proxy_queue_wait(seconds: float, *, model: str | None = None) -> None:
    try:
        metrics.AI_PROXY_QUEUE_WAIT.labels(model=model_label(model, served=False)).observe(max(seconds, 0.0))
    except Exception:
        logger.debug("Updating AI proxy queue wait metric failed", exc_info=True)


def record_proxy_admission_rejection(reason: str) -> None:
    try:
        metrics.AI_PROXY_ADMISSION_REJECTIONS.labels(reason=reason).inc()
    except Exception:
        logger.debug("Updating AI proxy admission rejection failed", exc_info=True)


def update_proxy_model_admission(model: str, *, active: int, waiting: int) -> None:
    try:
        label = model_label(model, served=False)
        metrics.AI_PROXY_MODEL_INFLIGHT.labels(model=label).set(max(active, 0))
        metrics.AI_PROXY_MODEL_WAITING.labels(model=label).set(max(waiting, 0))
    except Exception:
        logger.debug("Updating AI proxy model gauges failed", exc_info=True)


def record_proxy_event(model: str, event: str) -> None:
    try:
        metrics.AI_PROXY_EVENTS.labels(
            model=model_label(model, served=False), event=event
        ).inc()
    except Exception:
        logger.debug("Updating AI proxy scheduler event failed", exc_info=True)


def observe_proxy_cooldown(model: str, seconds: float) -> None:
    try:
        metrics.AI_PROXY_COOLDOWN.labels(
            model=model_label(model, served=False)
        ).observe(seconds)
    except Exception:
        logger.debug("Updating AI proxy cooldown failed", exc_info=True)


def record_proxy_final_status(model: str, status: int) -> None:
    try:
        metrics.AI_PROXY_FINAL_STATUS.labels(
            model=model_label(model, served=False), status=str(status)
        ).inc()
    except Exception:
        logger.debug("Updating AI proxy terminal status failed", exc_info=True)


# httpx ``raise_for_status()`` 的字串形狀，例如
# ``Client error '429 Too Many Requests' for url '...'``。
_HTTP_STATUS_TEXT_RE = re.compile(
    r"^(?:Client error|Server error|Redirect response|"
    r"Informational response|Invalid status code) '(\d{3})\b"
)

# 內建功能多半以 ``str(exc)`` 記錯誤，連線類例外沒有固定代碼；
# 只認得底層傳輸層實際會產生的字串，避免把其他失敗誤算成連不到上游。
_UNAVAILABLE_MARKERS = (
    "all connection attempts failed",
    "connection refused",
    "connection reset",
    "connection aborted",
    "connection error",
    "connection failed",
    "failed to establish a connection",
    "failed to connect",
    "could not connect",
    "cannot connect",
    "unable to connect",
    "connect failed",
    "network is unreachable",
    "no route to host",
    "name or service not known",
    "temporary failure in name resolution",
    "nodename nor servname provided",
    "getaddrinfo failed",
    "server disconnected",
    "unreachable",
)


def _outcome_for_http_status(code: str) -> str | None:
    if code == "429":
        return "rate_limited"
    if code.startswith("4"):
        return "client_error"
    if code.startswith("5"):
        return "upstream_error"
    return None


def outcome(record_status: str | None, error_message: str | None) -> str:
    """用量紀錄的 status／error_message → 少數幾種結果類別。

    除 relay 與少數呼叫端組的固定代碼（``upstream_http_*`` 等）外，
    內建功能多半把例外原樣以 ``str(exc)`` 記下來：``httpx`` 的
    ``HTTPStatusError``、連線失敗與串流中斷也要從字串辨認，
    否則 429／4xx 會被算進平台錯誤率、連不到上游也不會出現在
    ``unavailable``。辨認不到的失敗仍歸 ``error``（例如
    ``invalid_response``、``model_timeout``），這是刻意的兜底類別。
    """
    if record_status == "success":
        return "success"
    if record_status == "cancelled":
        return "cancelled"
    message = error_message or ""
    if message == "upstream_unavailable":
        return "unavailable"
    if message == "upstream_stream_error":
        return "stream_error"
    if message.startswith("upstream_http_"):
        result = _outcome_for_http_status(message.removeprefix("upstream_http_"))
        if result is not None:
            return result
    status_match = _HTTP_STATUS_TEXT_RE.match(message)
    if status_match is not None:
        result = _outcome_for_http_status(status_match.group(1))
        if result is not None:
            return result
    lowered = message.lower()
    if lowered.startswith("vllm stream"):
        # ``VLLMClient`` 串流組裝失敗的訊息一律以 ``vLLM stream`` 開頭。
        return "stream_error"
    if lowered.startswith("[errno") or any(
        marker in lowered for marker in _UNAVAILABLE_MARKERS
    ):
        return "unavailable"
    return "error"


def observe_call(
    *,
    source: str,
    model: str | None,
    request_type: str,
    record_status: str | None,
    error_message: str | None = None,
    duration_ms: int | None = None,
    first_token_ms: int | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    stream: bool = False,
) -> None:
    """一次 AI 呼叫結束時更新指標；指標出錯絕不影響呼叫本身。"""
    try:
        result = outcome(record_status, error_message)
        label = model_label(model, served=result == "success")
        call_type = request_type if request_type in REQUEST_TYPES else "other"
        metrics.AI_REQUESTS.labels(
            source=source, model=label, request_type=call_type, outcome=result
        ).inc()
        if duration_ms is not None and result != "cancelled":
            metrics.AI_REQUEST_DURATION.labels(
                source=source, model=label, stream="true" if stream else "false",
                request_type=call_type, outcome=result,
            ).observe(max(duration_ms, 0) / 1000)
        if first_token_ms is not None:
            metrics.AI_TIME_TO_FIRST_TOKEN.labels(source=source, model=label).observe(
                max(first_token_ms, 0) / 1000
            )
        if input_tokens > 0:
            metrics.AI_TOKENS.labels(source=source, model=label, direction="input").inc(
                input_tokens
            )
        if output_tokens > 0:
            metrics.AI_TOKENS.labels(source=source, model=label, direction="output").inc(
                output_tokens
            )
    except Exception:
        logger.debug("Updating AI call metrics failed", exc_info=True)


__all__ = [
    "MAX_MODEL_LABELS",
    "OTHER_MODEL",
    "model_label",
    "observe_call",
    "outcome",
    "observe_proxy_queue_wait",
    "observe_proxy_cooldown",
    "record_proxy_event",
    "record_proxy_final_status",
    "record_proxy_admission_rejection",
    "remember_models",
    "reset_known_models",
    "update_proxy_admission",
    "update_proxy_model_admission",
]
