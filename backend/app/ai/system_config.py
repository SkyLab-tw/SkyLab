from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.infrastructure.ai import model_capabilities
from app.infrastructure.ai.model_adapter import RequestRoute
from app.infrastructure.ai.vllm_client import VLLMRequestProfile

logger = logging.getLogger(__name__)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_ROOT.parent
ENV_FILE = PROJECT_ROOT / ".env"
CONFIG_FILE = BACKEND_ROOT / "config" / "system-ai.json"

ThinkingLevel = Literal["none", "low", "medium", "high"]
# auto：照模型能力判斷結果走思考或非思考路由；custom：先照 auto 算，再蓋上自訂值
RouteMode = Literal["auto", "custom"]
# thinking：關不掉推理的模型；non_thinking：能關推理或沒有推理的模型
Route = Literal["thinking", "non_thinking"]


class SystemAIEnvSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    vllm_base_url: str = "http://localhost:8000/v1"
    vllm_api_key: str = "vllm-secret-key-change-me"
    vllm_model_name: str = ""


class SystemAIVLLMConfig(BaseModel):
    enable_thinking: bool = False
    timeout: int = Field(default=30, ge=1, le=300)
    temperature: float = 0.6
    chat_temperature: float | None = None
    top_p: float = 0.95
    top_k: int = 20
    min_p: float = 0.0
    max_tokens: int = Field(default=1600, ge=1, le=8192)
    chat_max_tokens: int | None = Field(default=None, ge=1, le=8192)
    chat_max_tool_rounds: int | None = Field(default=None, ge=1, le=6)
    presence_penalty: float | None = None
    repetition_penalty: float = 1.0
    # 這條路由要求的推理等級；實際怎麼送由模型能力判斷決定
    thinking: ThinkingLevel = "none"
    # 推理開著時加在送出的 max_tokens 上（推理也算在上限裡），各功能預算仍只代表輸出
    reasoning_reserve_tokens: int = Field(default=0, ge=0, le=8192)
    # 送出的 max_tokens（輸出預算加推理預留）不超過這個值；null 表示不限
    max_request_tokens: int | None = Field(default=None, ge=1, le=32768)
    # 個別請求專用的取樣、上限與逾時，只寫在 vllm、vllm_thinking 不覆寫，兩條路由
    # 送出相同的值。null 時沿用功能一般的值：*_temperature 用 temperature
    # （tool_temperature 用 chat_temperature）、extraction_max_tokens 用 max_tokens、
    # summary_max_tokens 用 chat_max_tokens、planner_timeout 用 timeout
    extraction_temperature: float | None = None
    extraction_max_tokens: int | None = Field(default=None, ge=1, le=8192)
    summary_temperature: float | None = None
    summary_max_tokens: int | None = Field(default=None, ge=1, le=8192)
    tool_temperature: float | None = None
    # 規劃逾時就改用規則配置；上限要比前端等待的時間短，使用者才拿得到備援結果
    planner_timeout: float | None = Field(default=None, gt=0, le=300)


# 思考路由只寫要覆寫的欄位；取樣跟內建助手一樣用 1.0／1.0、不限 top_k
# （對話流程讀 chat_temperature，也要一起蓋掉，否則仍是功能原本的低溫）
DEFAULT_VLLM_THINKING: dict[str, Any] = {
    "thinking": "low",
    "temperature": 1.0,
    "chat_temperature": 1.0,
    "top_p": 1.0,
    "top_k": -1,
    "reasoning_reserve_tokens": 8192,
}


def _check_override(
    model: type[BaseModel], base: dict[str, Any], name: str, override: dict[str, Any]
) -> None:
    unknown = sorted(set(override) - set(model.model_fields))
    if unknown:
        raise ValueError(f"{name} has unknown fields: {', '.join(unknown)}")
    model.model_validate({**base, **override})


class RoutedSectionConfig(BaseModel):
    """有 vLLM 參數的功能區段：``vllm`` 是非思考路由，``vllm_thinking`` 是思考路由。

    ``section.vllm`` 是依目前模型路由（與 ``route_mode``）合併後的有效值，各功能
    照舊讀它即可。路由還沒判斷出來時是非思考路由的值；這種情況轉譯層不會送出
    跟判斷結果不符的請求。
    """

    model_config = ConfigDict(populate_by_name=True)

    vllm_non_thinking: SystemAIVLLMConfig = Field(
        default_factory=SystemAIVLLMConfig, alias="vllm"
    )
    vllm_thinking: dict[str, Any] = Field(
        default_factory=lambda: dict(DEFAULT_VLLM_THINKING)
    )
    vllm_custom: dict[str, Any] = Field(default_factory=dict)
    _route_mode: RouteMode = PrivateAttr(default="auto")

    @model_validator(mode="after")
    def validate_overrides(self) -> RoutedSectionConfig:
        base = self.vllm_non_thinking.model_dump()
        _check_override(SystemAIVLLMConfig, base, "vllm_thinking", self.vllm_thinking)
        thinking = {**base, **self.vllm_thinking}
        for route_values in (base, thinking):
            _check_override(
                SystemAIVLLMConfig, route_values, "vllm_custom", self.vllm_custom
            )
        return self

    def vllm_for(
        self, route: Route | None, *, custom: bool = True
    ) -> SystemAIVLLMConfig:
        values = self.vllm_non_thinking.model_dump()
        if route == "thinking":
            values.update(self.vllm_thinking)
        if custom and route is not None and self._route_mode == "custom":
            values.update(self.vllm_custom)
        return SystemAIVLLMConfig.model_validate(values)

    def thinking_source(self, route: Route) -> str:
        """有效的 thinking 值是哪個區段給的（錯誤訊息用）。"""
        if self._route_mode == "custom" and "thinking" in self.vllm_custom:
            return "vllm_custom"
        if route == "thinking" and "thinking" in self.vllm_thinking:
            return "vllm_thinking"
        return "vllm"

    @property
    def vllm(self) -> SystemAIVLLMConfig:
        return self.vllm_for(current_route())


class TemplateRecommendationConfig(RoutedSectionConfig):
    @model_validator(mode="before")
    @classmethod
    def _drop_legacy_backend_node_gpu_map(cls, data: Any) -> Any:
        # 舊設定檔還留著已停用的 backend_node_gpu_map：忽略它，不要讓啟動失敗。
        if isinstance(data, dict) and "backend_node_gpu_map" in data:
            logger.warning(
                "Ignoring legacy template_recommendation.backend_node_gpu_map "
                "setting; GPU counts are read from live node data"
            )
            return {
                key: value
                for key, value in data.items()
                if key != "backend_node_gpu_map"
            }
        return data


class PVELogConfig(RoutedSectionConfig):
    pass


class TeacherJudgeConfig(RoutedSectionConfig):
    max_upload_size_mb: int = 10
    request_timeout_seconds: int = Field(default=570, ge=1, le=570)


class AdherenceRouteConfig(BaseModel):
    """回答檢查器一條路由的參數；取樣欄位沒寫（null）就不送。"""

    model_config = ConfigDict(extra="forbid")

    thinking: ThinkingLevel = "none"
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    min_p: float | None = None
    timeout: float = Field(default=20.0, gt=0, le=300)
    reasoning_reserve_tokens: int = Field(default=0, ge=0, le=8192)
    # 輸出上限（推理的 token 也算在裡面，推理預留另外加）
    max_tokens: int = Field(default=256, ge=1, le=8192)


class AdherenceCheckConfig(BaseModel):
    """回答檢查器。"""

    model_config = ConfigDict(extra="forbid")

    non_thinking: AdherenceRouteConfig = Field(
        default_factory=lambda: AdherenceRouteConfig(
            temperature=0.2, top_p=0.95, top_k=64, timeout=20.0
        )
    )
    # 關不掉推理的模型要先推理才寫結果，逾時與預留都要放寬。預留 2048、4096 時實測
    # 仍會截斷（2026-12-21），改 8192；逾時 60 秒
    thinking: AdherenceRouteConfig = Field(
        default_factory=lambda: AdherenceRouteConfig(
            thinking="low",
            temperature=1.0,
            top_p=1.0,
            min_p=0.005,
            timeout=60.0,
            reasoning_reserve_tokens=8192,
        )
    )
    custom: dict[str, Any] = Field(default_factory=dict)
    _route_mode: RouteMode = PrivateAttr(default="auto")

    @model_validator(mode="after")
    def validate_custom(self) -> AdherenceCheckConfig:
        for route in (self.non_thinking, self.thinking):
            _check_override(
                AdherenceRouteConfig, route.model_dump(), "custom", self.custom
            )
        return self

    def for_route(
        self, route: Route | None, *, custom: bool = True
    ) -> AdherenceRouteConfig:
        selected = self.thinking if route == "thinking" else self.non_thinking
        if not custom or route is None or self._route_mode != "custom":
            return selected
        if not self.custom:
            return selected
        return AdherenceRouteConfig.model_validate(
            {**selected.model_dump(), **self.custom}
        )

    def thinking_source(self, route: Route) -> str:
        if self._route_mode == "custom" and "thinking" in self.custom:
            return "custom"
        return route

    @property
    def effective(self) -> AdherenceRouteConfig:
        return self.for_route(current_route())


class AssistantConfig(BaseModel):
    """內建助手（右下角的對話面板）。

    ``thinking`` 是這個功能每次呼叫模型要求的推理強度，覆寫模型設定檔的全模型
    預設；只有開／關的模型把 low／medium／high 都當成「開」。預設用 low：
    關不掉推理的模型（例如 gpt-oss）收到 ``none`` 會在送出前就失敗，
    預設值不能要求關閉推理。
    """

    thinking: Literal["none", "low", "medium", "high"] = "low"
    # 一次回答最多呼叫幾次模型（含讀說明的那幾輪）
    max_rounds: int = Field(default=4, ge=2, le=6)
    timeout: int = Field(default=60, ge=1, le=300)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    top_p: float = Field(default=0.95, gt=0.0, le=1.0)
    # 推理的 token 也算在這個上限裡，設太小回答會被截斷
    max_tokens: int = Field(default=4096, ge=256, le=8192)


class SystemAIConfig(BaseModel):
    route_mode: RouteMode = "auto"
    template_recommendation: TemplateRecommendationConfig = Field(
        default_factory=TemplateRecommendationConfig
    )
    pve_log: PVELogConfig = Field(default_factory=PVELogConfig)
    teacher_judge: TeacherJudgeConfig = Field(default_factory=TeacherJudgeConfig)
    adherence_check: AdherenceCheckConfig = Field(default_factory=AdherenceCheckConfig)
    assistant: AssistantConfig = Field(default_factory=AssistantConfig)

    @model_validator(mode="after")
    def propagate_route_mode(self) -> SystemAIConfig:
        for section in self.routed_sections().values():
            section._route_mode = self.route_mode
        self.adherence_check._route_mode = self.route_mode
        return self

    def routed_sections(self) -> dict[str, RoutedSectionConfig]:
        return {
            "template_recommendation": self.template_recommendation,
            "pve_log": self.pve_log,
            "teacher_judge": self.teacher_judge,
        }

    def route_conflicts(
        self, route: Route, *, can_disable_reasoning: bool
    ) -> list[str]:
        """路由參數（含 custom）跟模型能力衝突的地方，每項寫明區段與欄位。"""
        if can_disable_reasoning:
            return []
        problems = [
            f"{name}.{section.thinking_source(route)}.thinking='none'"
            for name, section in self.routed_sections().items()
            if section.vllm_for(route).thinking == "none"
        ]
        if self.adherence_check.for_route(route).thinking == "none":
            problems.append(
                f"adherence_check.{self.adherence_check.thinking_source(route)}"
                ".thinking='none'"
            )
        if self.assistant.thinking == "none":
            problems.append("assistant.thinking='none'")
        return [f"{problem}: model cannot disable reasoning" for problem in problems]


def current_route() -> Route | None:
    """目前模型（VLLM_MODEL_NAME）被判斷出來的路由；還沒判斷出來回 None。"""
    capabilities = model_capabilities.get(system_ai_env.vllm_model_name.strip())
    return capabilities.route if capabilities is not None else None


def request_route(
    section: RoutedSectionConfig | None,
    profile: VLLMRequestProfile,
    capabilities: model_capabilities.ModelCapabilities,
) -> RequestRoute:
    """一個請求要的推理等級與推理預留：檢查器照 adherence_check，其餘照所屬功能。

    ``section`` 為 None 是內建助手：等級由每次呼叫自己帶，預留跟著路由走。
    """
    route = capabilities.route
    if profile is VLLMRequestProfile.ADHERENCE_CHECK:
        checker = system_ai_config.adherence_check.for_route(route)
        return RequestRoute(checker.thinking, checker.reasoning_reserve_tokens)
    if section is None:
        reserve = DEFAULT_VLLM_THINKING["reasoning_reserve_tokens"]
        return RequestRoute(None, reserve if route == "thinking" else 0)
    vllm = section.vllm_for(route)
    return RequestRoute(
        vllm.thinking, vllm.reasoning_reserve_tokens, vllm.max_request_tokens
    )


def probe_spec() -> model_capabilities.ProbeSpec:
    """probe 用的路由取樣：各功能與檢查器自動路由的值（不含 custom）與所有鍵。"""
    sampling: dict[Route, dict[str, Any]] = {"non_thinking": {}, "thinking": {}}
    for route, values in sampling.items():
        sources: list[BaseModel] = [
            section.vllm_for(route, custom=False)
            for section in system_ai_config.routed_sections().values()
        ]
        sources.append(system_ai_config.adherence_check.for_route(route, custom=False))
        for source in sources:
            for key in model_capabilities.SAMPLING_KEYS:
                value = getattr(source, key, None)
                if value is not None:
                    values.setdefault(key, value)
    return model_capabilities.ProbeSpec(
        non_thinking=sampling["non_thinking"], thinking=sampling["thinking"]
    )


def _check_capabilities(capabilities: model_capabilities.ModelCapabilities) -> None:
    problems = system_ai_config.route_conflicts(
        capabilities.route,
        can_disable_reasoning=capabilities.can_disable_reasoning,
    )
    if problems:
        raise model_capabilities.ModelCapabilityError("; ".join(problems))


def _unresolved_payload_ok(route: Route) -> bool:
    """路由判斷出來之前組好的請求（非思考路由的值）照判斷結果還對不對。"""
    return route == "non_thinking" and system_ai_config.route_mode == "auto"


def load_system_ai_config() -> SystemAIConfig:
    if not CONFIG_FILE.exists():
        return SystemAIConfig()

    payload = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("system-ai.json must be a JSON object")

    return SystemAIConfig.model_validate(payload)


system_ai_env = SystemAIEnvSettings()
system_ai_config = load_system_ai_config()
model_capabilities.configure(
    spec=probe_spec,
    check=_check_capabilities,
    unresolved_ok=_unresolved_payload_ok,
)
