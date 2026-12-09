"""配額解析與執法純函式（無 I/O，可單測）。

解析順序：user 覆寫（整列全勝）→ 全域預設（quota_config singleton）→ 內建預設。
上限值 0 = 無限制（UNLIMITED），該欄位不做執法。
管理員不受配額限制，一律是 NO_QUOTA（由 quota_service 在解析前判斷身分）。

AI API 的帳號額度另有一組純函式（resolve_ai_account_quota／resolve_ai_model_limit／
ai_call_cost）：帳號每分鐘點數與同時進行數依角色／全域預設，可個人覆寫，0 = 無限；
呼叫模型依該模型的每人每分鐘次數 N 扣 ``20 ÷ N`` 點；管理員全部無限。
內部一律以 None 表示無限。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from app.core.i18n import t


@dataclass(frozen=True)
class EffectiveQuota:
    max_cpu_cores: int
    max_memory_mb: int
    max_disk_gb: int
    max_instances: int


@dataclass(frozen=True)
class QuotaUsage:
    cpu_cores: int
    memory_mb: int
    disk_gb: int
    instances: int


UNLIMITED = 0

DEFAULT_QUOTA = EffectiveQuota(
    max_cpu_cores=8, max_memory_mb=16384, max_disk_gb=100, max_instances=5
)

NO_QUOTA = EffectiveQuota(
    max_cpu_cores=UNLIMITED,
    max_memory_mb=UNLIMITED,
    max_disk_gb=UNLIMITED,
    max_instances=UNLIMITED,
)


def is_unlimited(quota: EffectiveQuota) -> bool:
    """四個欄位都不設限：執法點連用量都不必查。"""
    return quota == NO_QUOTA


def resolve_effective_quota(
    user_quota: Any | None, global_quota: Any | None = None
) -> EffectiveQuota:
    """個人覆寫整列全勝；無覆寫時套用全域預設；全域列不存在才走內建預設。"""
    for source in (user_quota, global_quota):
        if source is not None:
            return EffectiveQuota(
                max_cpu_cores=int(source.max_cpu_cores),
                max_memory_mb=int(source.max_memory_mb),
                max_disk_gb=int(source.max_disk_gb),
                max_instances=int(source.max_instances),
            )
    return DEFAULT_QUOTA


def check_quota_delta(
    usage: QuotaUsage,
    quota: EffectiveQuota,
    *,
    delta_cores: int = 0,
    delta_memory_mb: int = 0,
    delta_disk_gb: int = 0,
    delta_instances: int = 0,
) -> list[str]:
    """回傳超限訊息清單；空 list 表示通過。負增量（縮減）永遠通過該欄位。

    上限為 UNLIMITED（0）的欄位不檢查。
    """
    violations: list[str] = []
    checks = [
        ("quota.violation.cpu", usage.cpu_cores, delta_cores, quota.max_cpu_cores),
        ("quota.violation.memory", usage.memory_mb, delta_memory_mb, quota.max_memory_mb),
        ("quota.violation.disk", usage.disk_gb, delta_disk_gb, quota.max_disk_gb),
        ("quota.violation.instances", usage.instances, delta_instances, quota.max_instances),
    ]
    for key, used, delta, limit in checks:
        if limit == UNLIMITED:
            continue
        if delta > 0 and used + delta > limit:
            violations.append(t(key, used=used, delta=delta, limit=limit))
    return violations


# ── AI API 帳號額度 ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class AIQuotaConfig:
    """quota_config 中 AI 額度欄位的快照（後端程序內快取用）；0 = 無限。"""

    ai_rpm_student: int
    ai_rpm_teacher: int
    ai_max_in_progress: int


DEFAULT_AI_QUOTA_CONFIG = AIQuotaConfig(
    ai_rpm_student=20, ai_rpm_teacher=50, ai_max_in_progress=3
)

# 模型每人每分鐘次數的預設值（沒有 ai_model_limits 列、或設定從未載入成功時）；唯一出處
AI_MODEL_DEFAULT_USER_RPM = 20
# 扣點基準：每個模型每分鐘最多用掉 20 點，每次扣 20 ÷ N 點
AI_BASE_POINTS = 20
# 點數以千分之一點的整數運算，避免浮點誤差
AI_POINT_SCALE = 1000

AIQuotaSource = Literal["role_default", "user_override", "admin"]


@dataclass(frozen=True)
class AIAccountQuota:
    """一個帳號生效的 AI 額度；rpm（每分鐘點數）／max_in_progress 為 None = 無限。

    「無限」不等於管理員：``exempt`` 只看 ``source == "admin"``，用來略過模型下線。
    """

    source: AIQuotaSource
    rpm: int | None
    max_in_progress: int | None

    @property
    def exempt(self) -> bool:
        return self.source == "admin"


def _limit_or_unlimited(value: int) -> int | None:
    return None if value == UNLIMITED else int(value)


def resolve_ai_account_quota(
    *,
    role: Any,
    admin: bool,
    override: int | None,
    config: AIQuotaConfig | None,
    in_progress_override: int | None = None,
) -> AIAccountQuota:
    """管理員全部無限；其他人：點數 = 個人覆寫 ?? 角色預設，同時進行數 = 個人覆寫 ?? 全域。

    ``role`` 是 UserRole 或其字串值；導師以外的角色都套學生預設。
    ``config`` 為 None（quota_config 從未載入成功）時用內建預設。各值 0 = 無限（None）。
    ``source`` 只反映點數的來源。
    """
    if admin:
        return AIAccountQuota(source="admin", rpm=None, max_in_progress=None)
    config = config or DEFAULT_AI_QUOTA_CONFIG
    role_value = getattr(role, "value", role)
    default_rpm = (
        config.ai_rpm_teacher if role_value == "teacher" else config.ai_rpm_student
    )
    max_in_progress = _limit_or_unlimited(
        config.ai_max_in_progress if in_progress_override is None else in_progress_override
    )
    return AIAccountQuota(
        source="role_default" if override is None else "user_override",
        rpm=_limit_or_unlimited(default_rpm if override is None else override),
        max_in_progress=max_in_progress,
    )


def resolve_ai_model_limit(
    model: str, limits: Mapping[str, int | None] | None
) -> int | None:
    """模型每人每分鐘次數（alias 不分大小寫）。

    沒有這筆、或 ``limits`` 為 None（從未載入成功）→ AI_MODEL_DEFAULT_USER_RPM；
    值為 None → None（不限）；0 → 對非管理員下線。``limits`` 的 key 必須已是小寫。
    """
    key = model.strip().lower()
    if not limits or key not in limits:
        return AI_MODEL_DEFAULT_USER_RPM
    return limits[key]


def ai_call_cost(model_limit: int | None) -> int:
    """呼叫一次模型扣幾點（千分之一點）；None（不限）扣 0。

    ``max(1, 20000 // N)`` 無條件捨去，保證 N 次剛好用得完 20 點。0（下線）不可呼叫。
    """
    if model_limit is None:
        return 0
    if model_limit <= 0:
        raise ValueError("offline model has no call cost")
    return max(1, AI_BASE_POINTS * AI_POINT_SCALE // model_limit)
