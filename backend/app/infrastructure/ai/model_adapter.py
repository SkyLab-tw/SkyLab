"""System AI 轉譯層：照模型能力判斷結果送推理參數，預算與業務資料不動。"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Literal

from app.infrastructure.ai import model_capabilities
from app.infrastructure.ai.model_capabilities import (
    ModelCapabilities,
    ModelCapabilityError,
)

logger = logging.getLogger(__name__)

# 單次請求可以指定的 thinking 等級；None 代表沿用路由的等級
ThinkingLevel = Literal["none", "low", "medium", "high"]
_THINKING_LEVELS = frozenset({"none", "low", "medium", "high"})
_LEGACY_THINKING = frozenset({"none", "off", "low", "medium", "high", "xhigh"})
_RESPONSE_FORMATS = frozenset({"json_object", "json_schema"})
_TOOL_CHOICE_MODES = frozenset({"auto", "none", "required", "named"})


class ModelAdapterError(ValueError):
    """Invalid configuration or an unsupported model request contract."""


@dataclass(frozen=True)
class RequestRoute:
    """一個請求依所屬功能（或檢查器）路由要的推理等級與推理預留。"""

    thinking: ThinkingLevel | None = None
    reasoning_reserve_tokens: int = 0
    max_request_tokens: int | None = None


@dataclass(frozen=True)
class ModelProfiles:
    """已判斷出能力的模型（沿用舊名稱，呼叫端不用改）。"""

    models: dict[str, ModelCapabilities]


def load_model_profiles() -> ModelProfiles:
    return ModelProfiles(models=model_capabilities.resolved())


def _route_level(capabilities: ModelCapabilities) -> ThinkingLevel:
    return "low" if capabilities.route == "thinking" else "none"


def adapt_chat_request(
    payload: dict[str, Any],
    *,
    thinking: ThinkingLevel | None = None,
    reasoning_reserve_tokens: int = 0,
    max_request_tokens: int | None = None,
) -> dict[str, Any]:
    """Copy and adapt only model-owned fields; leave budgets and business data alone.

    ``thinking`` 是呼叫端（功能或檢查器的路由、或內建助手）要求的等級，只能由後端
    程式傳入；payload 裡的 legacy 欄位一律被覆寫。沒給就用路由的等級（思考路由
    low、非思考路由 none）。推理參數的寫法與要刪掉的參數都照能力判斷結果；唯一
    動到預算的是 ``reasoning_reserve_tokens``：模型會推理時加在 ``max_tokens`` 上。
    """
    if thinking is not None and thinking not in _THINKING_LEVELS:
        raise ModelAdapterError(f"Invalid thinking level: {thinking!r}")
    model = payload.get("model")
    if not isinstance(model, str) or not model.strip():
        raise ModelAdapterError("A non-empty model is required")
    capabilities = model_capabilities.get(model)
    if capabilities is None:
        raise ModelAdapterError(f"Model capabilities for {model!r} are not resolved")

    template = payload.get("chat_template_kwargs")
    if template is not None and not isinstance(template, dict):
        raise ModelAdapterError("chat_template_kwargs must be an object")
    template_kwargs = dict(template or {})
    if (
        "enable_thinking" in template_kwargs
        and type(template_kwargs["enable_thinking"]) is not bool
    ):
        raise ModelAdapterError("Legacy enable_thinking must be a boolean")
    for source in (payload, template_kwargs):
        if "reasoning_effort" in source:
            effort = source["reasoning_effort"]
            if not isinstance(effort, str) or effort not in _LEGACY_THINKING:
                raise ModelAdapterError("Invalid legacy reasoning_effort")

    response_format = payload.get("response_format")
    if response_format is not None and (
        not capabilities.supports_json_schema
        or not isinstance(response_format, dict)
        or response_format.get("type") not in _RESPONSE_FORMATS
    ):
        raise ModelAdapterError(
            f"Model {model!r} does not support this response_format"
        )
    if payload.get("tools"):
        if not capabilities.supports_tools:
            raise ModelAdapterError(
                f"Model {model!r} does not support native tool calls"
            )
        choice = payload.get("tool_choice")
        mode = "named" if isinstance(choice, dict) else choice
        if mode not in _TOOL_CHOICE_MODES:
            raise ModelAdapterError(
                f"Model {model!r} does not support this tool_choice"
            )

    level: ThinkingLevel = (
        thinking if thinking is not None else _route_level(capabilities)
    )
    try:
        reasoning = capabilities.wire_for(level)
    except ModelCapabilityError as exc:
        raise ModelAdapterError(f"Model {model!r} {exc}") from exc
    wire = dict(payload)
    max_tokens = payload.get("max_tokens")
    if (
        reasoning_reserve_tokens
        and capabilities.reasons_at(level)
        and type(max_tokens) is int
    ):
        wire["max_tokens"] = max_tokens + reasoning_reserve_tokens
    if max_request_tokens is not None and type(wire.get("max_tokens")) is int:
        # 功能設定的送出總量上限（輸出預算加推理預留）
        wire["max_tokens"] = min(wire["max_tokens"], max_request_tokens)
    wire.pop("reasoning_effort", None)
    template_kwargs.pop("reasoning_effort", None)
    template_kwargs.pop("enable_thinking", None)
    if "reasoning_effort" in reasoning:
        wire["reasoning_effort"] = reasoning["reasoning_effort"]
    template_kwargs.update(reasoning.get("chat_template_kwargs") or {})
    if template_kwargs:
        wire["chat_template_kwargs"] = template_kwargs
    else:
        wire.pop("chat_template_kwargs", None)
    for key in capabilities.drop_params:
        wire.pop(key, None)
    logger.debug(
        "System AI model contract: model=%s route=%s thinking=%s",
        model,
        capabilities.route,
        level,
    )
    return wire
