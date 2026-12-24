from __future__ import annotations

from app.ai.system_config import request_route, system_ai_config, system_ai_env
from app.infrastructure.ai.vllm_client import VLLMClient

client = VLLMClient(
    base_url=system_ai_env.vllm_base_url,
    api_key=system_ai_env.vllm_api_key,
    default_timeout=float(system_ai_config.assistant.timeout),
    route=lambda profile, found: request_route(None, profile, found),
)
