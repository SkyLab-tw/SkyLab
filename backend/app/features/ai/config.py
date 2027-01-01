from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.config import settings as core_settings

PROJECT_ROOT = Path(__file__).resolve().parents[4]
ENV_FILE = PROJECT_ROOT / ".env"


class AIAPIEnvSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    ai_api_base_url: str = "http://litellm:4000"
    ai_api_api_key: str = "ai-api-secret-key-change-me"
    # 放得下一張一般手機照片的 base64（約為檔案的 4/3）。要低於 request_body_limit 給
    # /ai-proxy 的 16 MiB：在那之前擋下，用戶端才會收到 OpenAI 格式的 413
    ai_api_max_request_body_bytes: int = 8 * 1024 * 1024

    # Admin-only runtime observation uses the same restricted Campus service
    # identity. Leave the key unset to disable the snapshot endpoint.
    litellm_runtime_base_url: str = "http://litellm:4000"
    litellm_runtime_api_key: str | None = None

    # 使用者看見的 AI API 對外根網址，必須在 .env 明確設定。預設留空：
    # 核准申請時會因空值而失敗，而不是把沒有任何服務使用的位址寫進憑證。
    ai_api_public_base_url: str = ""

    # Redis 的開關與連線字串一律以 core settings 為準（見 core/config.py）。
    # 這裡若再讀一次 .env，兩份設定就可能不一致：限流以為關著、arq 以為開著。
    @property
    def redis_enabled(self) -> bool:
        return core_settings.REDIS_ENABLED

    @property
    def redis_url(self) -> str:
        return core_settings.REDIS_URL

    @property
    def resolved_public_base_url(self) -> str:
        return self.ai_api_public_base_url.strip()

    @property
    def resolved_upstream_base_url(self) -> str:
        """AI proxy 的上游位址（預設是 LiteLLM gateway，不是直連 vLLM）。"""
        return self.ai_api_base_url.strip()


settings = AIAPIEnvSettings()
