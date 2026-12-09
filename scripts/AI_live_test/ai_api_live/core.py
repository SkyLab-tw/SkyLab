"""共用常數、例外與資料型別。"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_ENV_FILE = REPO_ROOT / ".env.ai-api-load.local"
DEFAULT_REPORT_FILE = REPO_ROOT / "test-results" / "ai-api-load" / "latest.json"
DEFAULT_PROMPT = "Reply with OK."
CCAI_KEY_NAME_RE = re.compile(r"^CCAI_API_KEY_(\d+)$")
CCAI_KEY_VALUE_RE = re.compile(r"^ccai_[A-Za-z0-9_-]+$")
ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SCENARIOS = ("default", "burst", "fairness", "overflow", "retry-storm")
# fairness 情境 key 01 同時送的數量
FAIRNESS_FIRST_KEY = 3
# 同時進行數無限（管理員或設成無限的帳號）時，每把 key 同時送這麼多個
ADMIN_PER_KEY = 3
# 每把 key 最多同時送幾個（連線池依此配置）；帳號同時進行數設得更高時也只送這麼多
MAX_IN_PROGRESS_CAP = 50
# 壓測後等待每把 key 的同時進行數歸 0
POSTFLIGHT_WAIT_SECONDS = 5.0
POSTFLIGHT_POLL_SECONDS = 0.5
RETRY_STATUSES = frozenset({429, 503})


class LoadConfigurationError(ValueError):
    """A local load-test configuration is missing or unsafe to use."""


class RemoteAPIError(RuntimeError):
    """The remote public API failed its preflight contract."""


@dataclass(frozen=True)
class Credential:
    """An in-memory credential reference; the value never enters a report."""

    index: int
    value: str


@dataclass(frozen=True)
class LoadCase:
    sequence: int
    model: str
    stream: bool
    credential: Credential


@dataclass(frozen=True)
class RequestResult:
    sequence: int
    model: str
    stream: bool
    key_index: int
    status_code: int | None
    ok: bool
    error: str | None
    error_detail: str | None
    duration_ms: int | None
    ttft_ms: int | None
    prompt_tokens: int | None
    completion_tokens: int | None
    total_tokens: int | None
    request_id: str | None
    scheduled_ms: int | None = None
    sent_ms: int | None = None
    finish_reason: str | None = None
    truncated: bool = False
    # 被拒時的重試提示：503 的 Retry-After、429 的 detail.scope
    retry_after: int | None = None
    rejection_scope: str | None = None


class RequestCancelled(asyncio.CancelledError):
    """Propagate cancellation while retaining partial request evidence."""

    def __init__(self, result: RequestResult) -> None:
        super().__init__()
        self.result = result
