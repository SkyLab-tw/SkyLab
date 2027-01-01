"""AI API 請求 body 裡不可由呼叫端指定的 LiteLLM 專用欄位。

SkyLab 的模型下線、扣點、佇列與用量紀錄都只看 body 的 ``model``。LiteLLM 會把 body
裡自己的控制參數當真，呼叫端帶了就能換成另一個模型、讓失敗的生成重跑，或改掉憑證與
上游位址，所以在扣點之前就回 400，不默默移除（移除會讓人以為參數有生效）。

用拒絕清單而不是允許清單：OpenAI 與 vLLM 的參數（tools、response_format、guided_*、
chat_template_kwargs…）會一直增加，不認得的欄位照樣轉送。清單對照 LiteLLM 公開原始碼
v1.81.0-stable、v1.100.0 與 main（1.117.0）：

- ``litellm/proxy/route_llm_request.py``：``fastest_response``、``user_config``、
  ``router_settings_override`` 與 ``_PER_REQUEST_ROUTER_SETTINGS``（fallbacks 三種、
  num_retries、timeout、routing_strategy、enable_tag_filtering…）
- ``litellm/router.py``：從請求 kwargs 取用的 ``fallbacks``、``num_retries``、
  ``specific_deployment``、``mock_testing_*``、``timeout`` 等；請求的 kwargs 會蓋過
  部署的 ``litellm_params``
- ``litellm/main.py``：``deployment_id`` 會直接取代 model；``context_window_fallback_dict``、
  ``custom_llm_provider``、``base_url``、``extra_headers``、``organization``、``prompt_id``
- ``litellm/proxy/auth/auth_utils.py`` 的 ``_BANNED_REQUEST_BODY_PARAMS``：憑證與上游位址
- ``litellm/types/litellm_params.py``：LiteLLM 自己的參數總表，底線開頭的是內部狀態

LiteLLM 升級後新增同類參數時要補進來。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, NamedTuple

_CONTROL_PARAMS = frozenset(
    {
        # 換成另一個模型，或多跑一個模型
        "base_model",
        "context_window_fallback_dict",
        "deployment_id",
        "fastest_response",
        "model_alias_map",
        "model_info",
        "models",
        "prompt_id",
        "silent_model",
        "specific_deployment",
        # 路由與重試。設定檔刻意把重試設成 0、逾時設成比 relay 的生成時限長；逾時（408）
        # 還會被 LiteLLM 算成部署失敗，有多個部署的模型可能因此進入冷卻
        "allowed_model_region",
        "cooldown_time",
        "custom_llm_provider",
        "enable_tag_filtering",
        "fallback_depth",
        "force_timeout",
        "max_retries",
        "model_group_retry_policy",
        "model_list",
        "num_retries",
        "provider_affinity_header",
        "region_name",
        "request_timeout",
        "retry_policy",
        "retry_strategy",
        "router_settings",
        "router_settings_override",
        "routing_strategy",
        "routing_strategy_args",
        "stream_timeout",
        "stream_ttft_timeout",
        "tags",
        "timeout",
        "use_litellm_proxy",
        "user_config",
        # 上游位址與送往上游的標頭
        "api_base",
        "api_version",
        "azure",
        "base_url",
        "deployment_url",
        "extra_headers",
        "extra_query",
        "headers",
        "provider_specific_header",
        "ssl_verify",
        # 憑證與 LiteLLM 認證後才寫入的狀態
        "api_key",
        "client_id",
        "client_secret",
        "configurable_clientside_auth_params",
        "organization",
        "proxy_server_request",
        "secret_fields",
        "tenant_id",
    }
)
_CONTROL_PREFIXES = (
    "_",
    "litellm_",
    # 不呼叫模型就回假結果，或故意讓主模型失敗去觸發 fallback
    "mock_",
    "user_api_key",
    # 各供應商的憑證與端點參數
    "aws_",
    "azure_",
    "github_copilot_",
    "oauth_",
    "s3_",
    "sagemaker_",
    "token_exchange_",
    "vertex_",
)
# fallbacks、context_window_fallbacks、content_policy_fallbacks、default_fallbacks、
# disable_fallbacks、max_fallbacks。vLLM 的 guided_decoding_disable_fallback 不在此列。
_CONTROL_SUFFIX = "fallbacks"
# metadata 是 OpenAI 的正式欄位，內容由呼叫端自訂；只擋 LiteLLM 認證後寫進去的身分
_IDENTITY_PREFIX = "user_api_key"
_MAX_REPORTED_LENGTH = 200


class ParameterError(NamedTuple):
    param: str
    message: str


def _is_control_param(name: str) -> bool:
    return (
        name in _CONTROL_PARAMS
        or name.startswith(_CONTROL_PREFIXES)
        or name.endswith(_CONTROL_SUFFIX)
    )


def _printable(path: str) -> str:
    """欄位名稱由呼叫端決定：截短，落單的 surrogate 不能讓錯誤回應編碼失敗。"""
    return path[:_MAX_REPORTED_LENGTH].encode("ascii", "backslashreplace").decode()


def _unsupported(path: str) -> ParameterError:
    param = _printable(path)
    return ParameterError(param, f"Parameter '{param}' is not supported by this API.")


def _not_an_object(path: str) -> ParameterError:
    param = _printable(path)
    return ParameterError(param, f"Parameter '{param}' must be a JSON object.")


def find_control_parameter(payload: Mapping[str, Any]) -> ParameterError | None:
    """找出 body 頂層與 ``extra_body`` 裡第一個不可由呼叫端指定的欄位。

    LiteLLM 會把 ``extra_body`` 攤平併進送往上游的 body（後者優先），所以裡面同名的欄位
    一樣要擋，``extra_body.model`` 也是：它會蓋掉已經檢查過的模型。帶了就擋，不看值。
    """
    path = ""
    body: Mapping[str, Any] = payload
    while True:
        for name in body:
            if _is_control_param(name) or (path and name == "model"):
                return _unsupported(f"{path}{name}")
        metadata = body.get("metadata")
        # LiteLLM 會把字串形式的 metadata 解析成物件；不是物件就檢查不到裡面，一律拒絕
        if metadata is not None and not isinstance(metadata, dict):
            return _not_an_object(f"{path}metadata")
        for name in metadata or ():
            if name.startswith(_IDENTITY_PREFIX):
                return _unsupported(f"{path}metadata.{name}")
        extra_body = body.get("extra_body")
        if extra_body is None:
            return None
        path = f"{path}extra_body"
        if not isinstance(extra_body, dict):
            return _not_an_object(path)
        path = f"{path}."
        body = extra_body
