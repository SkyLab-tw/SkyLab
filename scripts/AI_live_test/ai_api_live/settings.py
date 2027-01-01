"""一次健檢的選項，以及 AI_API_CAPACITY／AI_API_SEATS 的解析。"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from .core import LoadConfigurationError

CAPACITY_ENV = "AI_API_CAPACITY"
SEATS_ENV = "AI_API_SEATS"
# 對應 backend relay_service.py 的 AI_PROXY_KEEPALIVE_AFTER_SECONDS／INTERVAL_SECONDS
KEEPALIVE_AFTER_SECONDS = 30.0
KEEPALIVE_INTERVAL_SECONDS = 15.0
# 佇列上限 Q = floor(1.65 * C)
QUEUE_FACTOR = 1.65
# 保活檢查 max_tokens 的預設上限：要涵蓋 full 的 330 秒生成
# （以每秒 30 個 token 估算約 12870 個），低於此值時檢查會全部 SKIP
DEFAULT_LONG_TOKENS_CAP = 16384


def parse_model_numbers(text: str, *, label: str) -> dict[str, int]:
    """``model-a=60,model-b=30`` → {"model-a": 60, "model-b": 30}（模型名稱轉小寫）。

    格式錯誤、值不是正整數、同一模型重複都丟 LoadConfigurationError；訊息不含金鑰。
    """
    result: dict[str, int] = {}
    for part in text.split(","):
        item = part.strip()
        if not item:
            continue
        model, separator, raw = item.partition("=")
        model = model.strip().lower()
        raw = raw.strip()
        if not separator or not model or not raw:
            raise LoadConfigurationError(
                f"{label}: expected MODEL=NUMBER, got {item!r}"
            )
        if not raw.isascii() or not raw.isdigit() or int(raw) < 1:
            raise LoadConfigurationError(
                f"{label}: {model} needs a positive integer, got {raw!r}"
            )
        if model in result:
            raise LoadConfigurationError(f"{label}: duplicate model {model}")
        result[model] = int(raw)
    return result


def merge_model_numbers(
    file_text: str | None, overrides: Iterable[str], *, env_name: str, flag: str
) -> dict[str, int]:
    """CLI 覆寫（可重複）優先於 .env 檔；兩邊各自驗證。"""
    merged = parse_model_numbers(file_text or "", label=env_name)
    for item in overrides:
        merged.update(parse_model_numbers(item, label=flag))
    return merged


def queue_limit(capacity: int) -> int:
    return math.floor(QUEUE_FACTOR * capacity)


@dataclass(frozen=True)
class HealthOptions:
    """旗標與設定檔解析後的結果；檢查只讀這個，不碰 argparse。"""

    profile: str = "quick"
    model: str | None = None
    long_model: str | None = None
    queue_model: str | None = None
    # 平台不限速的模型（models.json 的 litellm.rpm 為 false），只有明確指定才測；
    # status 的每人上限為不限（limit 為 None）不代表平台不限速，不可自動挑選。
    unlimited_model: str | None = None
    capacity: Mapping[str, int] = field(default_factory=dict)
    seats: Mapping[str, int] = field(default_factory=dict)
    long_seconds: float = 45.0
    long_tokens_cap: int = DEFAULT_LONG_TOKENS_CAP
    prompt_tokens: int | None = None
    keepalive_after: float = KEEPALIVE_AFTER_SECONDS
    keepalive_interval: float = KEEPALIVE_INTERVAL_SECONDS
    # 保活時間點的容許值：headers 可早 2 秒、晚 8 秒；間隔可晚 8 秒
    headers_early: float = 2.0
    keepalive_slack: float = 8.0
    max_calls: int = 120
    allow_admin: bool = False
    per_key: int | None = None
    yes: bool = False
    duration: float = 60.0
    queue_slack: float = 30.0
    queue_max_tokens: int = 16
    # 前置：等每個帳號的點數視窗歸零的上限；0 表示不等
    window_wait: float = 65.0
    window_poll: float = 2.0
    dry_run: bool = False
