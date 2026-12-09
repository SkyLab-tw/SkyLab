"""配額計算與執法 I/O 層（純函式在 quota_policy）。

用量來源：DB resources 表中的個人資源決定 vmid 與台數；班級持有的
教學資源不計入學生個人配額。specs 取自 PVE cluster/resources
（maxcpu / maxmem / maxdisk，單次呼叫）。
PVE 不可用時 fail-open（記 warning、放行），不阻斷 provisioning。
管理員沒有配額：有效配額一律無限制，所有執法點直接放行，也不能替管理員設個人配額。
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, Generic, TypeVar

from sqlalchemy import or_
from sqlmodel import Session, col, select

from app.core import metrics
from app.core.db import engine
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import AppError, ConflictError, NotFoundError
from app.models import (
    AIModelLimit,
    AuditAction,
    QuotaConfig,
    Resource,
    ResourceQuota,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    User,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.models.base import get_datetime_utc
from app.models.trash import with_trashed
from app.schemas import ResourceQuotaCreate, ResourceQuotaUpdate
from app.services.proxmox import proxmox_service
from app.services.resource.quota_policy import (
    NO_QUOTA,
    AIQuotaConfig,
    EffectiveQuota,
    QuotaUsage,
    check_quota_delta,
    is_unlimited,
    resolve_ai_model_limit,
    resolve_effective_quota,
)
from app.services.user import audit_service

logger = logging.getLogger(__name__)

_MIB = 1024**2
_GIB = 1024**3
_QUOTA_CONFIG_ID = 1


def _global_quota_row(session: Session) -> QuotaConfig | None:
    """純讀取全域預設配額 singleton。

    刻意不 lazy-create：這條路徑會被 check_quota 在 provisioning 途中呼叫，
    一旦在此 commit 就會把呼叫端未完成的交易一起提交。列不存在時由
    quota_policy 退回內建預設。
    """
    return session.get(QuotaConfig, _QUOTA_CONFIG_ID)


def get_global_quota(session: Session) -> QuotaConfig:
    """管理 API 用：取得 singleton，不存在則以內建預設建立。"""
    config = _global_quota_row(session)
    if config is None:
        config = QuotaConfig(id=_QUOTA_CONFIG_ID)
        session.add(config)
        session.commit()
        session.refresh(config)
    return config


def update_global_quota(session: Session, data: dict[str, Any]) -> QuotaConfig:
    """partial 更新全域預設配額；None 與未知欄位一律忽略。"""
    config = get_global_quota(session)
    for key, value in data.items():
        if value is not None and hasattr(config, key):
            setattr(config, key, value)
    now = get_datetime_utc()
    # Windows 的系統時鐘可能讓連續兩次 datetime.now() 取得相同值；API 的
    # updated_at 必須保持單調遞增，否則快取與前端變更偵測會漏掉這次更新。
    if config.updated_at is not None and now <= config.updated_at:
        now = config.updated_at + timedelta(microseconds=1)
    config.updated_at = now
    session.add(config)
    session.commit()
    session.refresh(config)
    return config


def _quota_for_user(session: Session, user_id: uuid.UUID) -> ResourceQuota | None:
    return session.exec(
        select(ResourceQuota).where(ResourceQuota.user_id == user_id)
    ).first()


def list_user_quotas(session: Session) -> list[ResourceQuota]:
    """管理 API：列出所有個人配額。"""
    return list(session.exec(select(ResourceQuota)).all())


def create_user_quota(
    session: Session, body: ResourceQuotaCreate, *, actor_id: uuid.UUID
) -> ResourceQuota:
    """建立個人配額；使用者不存在 404，已有配額 409。配額與稽核同一筆交易。"""
    target = session.get(User, body.user_id)
    if target is None:
        raise NotFoundError("User not found")
    if is_admin(target):
        raise ConflictError(t("quotas.adminUnlimited"))
    if _quota_for_user(session, body.user_id) is not None:
        raise ConflictError(t("quotas.alreadyExists"))

    quota = ResourceQuota(
        user_id=body.user_id,
        max_cpu_cores=body.max_cpu_cores,
        max_memory_mb=body.max_memory_mb,
        max_disk_gb=body.max_disk_gb,
        max_instances=body.max_instances,
    )
    session.add(quota)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        action=AuditAction.config_update,
        details=f"Created user quota for {body.user_id}",
        commit=False,
    )
    session.commit()
    session.refresh(quota)
    return quota


def _get_user_quota_or_404(session: Session, quota_id: uuid.UUID) -> ResourceQuota:
    quota = session.get(ResourceQuota, quota_id)
    if quota is None:
        raise NotFoundError("Quota not found")
    return quota


def update_user_quota(
    session: Session,
    quota_id: uuid.UUID,
    body: ResourceQuotaUpdate,
    *,
    actor_id: uuid.UUID,
) -> ResourceQuota:
    """partial 更新個人配額。

    exclude_none 必須保留：欄位送 null 時不可把 NOT NULL 欄位寫成 None
    （否則 commit 時 IntegrityError → 500）。
    """
    quota = _get_user_quota_or_404(session, quota_id)
    for field, value in body.model_dump(exclude_unset=True, exclude_none=True).items():
        setattr(quota, field, value)
    session.add(quota)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        action=AuditAction.config_update,
        details=f"Updated quota {quota_id}",
        commit=False,
    )
    session.commit()
    session.refresh(quota)
    return quota


def delete_user_quota(
    session: Session, quota_id: uuid.UUID, *, actor_id: uuid.UUID
) -> None:
    """刪除個人配額（之後回退全域預設）。"""
    quota = _get_user_quota_or_404(session, quota_id)
    session.delete(quota)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        action=AuditAction.config_update,
        details=f"Deleted quota {quota_id}",
        commit=False,
    )
    session.commit()


def _owned_vmids(session: Session, user_id: uuid.UUID) -> list[int]:
    """算進配額的機器。資源回收桶裡的也算：磁碟還佔在 PVE 上，永久刪除才釋放。"""
    return [
        int(v)
        for v in session.exec(
            with_trashed(
                select(Resource.vmid).where(
                    Resource.user_id == user_id,
                    Resource.allocation_scope == "personal",
                )
            )
        ).all()
    ]


def _is_admin_user(session: Session, user_id: uuid.UUID) -> bool:
    user = session.get(User, user_id)
    return user is not None and is_admin(user)


def get_effective_quota(session: Session, user_id: uuid.UUID) -> EffectiveQuota:
    """管理員一律無限制（就算資料表裡留著舊的個人配額也不套用）。"""
    if _is_admin_user(session, user_id):
        return NO_QUOTA
    return resolve_effective_quota(
        _quota_for_user(session, user_id), _global_quota_row(session)
    )


# provisioning 預設值（與 provisioning_service 的 `or 8` / `or 20` 一致）
_DEFAULT_LXC_DISK_GB = 8
_DEFAULT_VM_DISK_GB = 20
# 快速練習申請單的 request_kind（vm_request_service.create_quick_practice_request）
_QUICK_PRACTICE_REQUEST_KIND = "quick_template"


def request_specs(request: Any) -> tuple[int, int, int]:
    """申請單會佔用的 (cores, memory_mb, disk_gb)。"""
    if str(getattr(request, "resource_type", "") or "") == "lxc":
        disk_gb = int(getattr(request, "rootfs_size", None) or _DEFAULT_LXC_DISK_GB)
    else:
        disk_gb = int(getattr(request, "disk_size", None) or _DEFAULT_VM_DISK_GB)
    return (
        int(getattr(request, "cores", 0) or 0),
        int(getattr(request, "memory", 0) or 0),
        disk_gb,
    )


def _reserved_by_requests(
    session: Session,
    user_id: uuid.UUID,
    *,
    exclude_request_id: uuid.UUID | None = None,
) -> tuple[int, int, int, int]:
    """尚未佈建的申請單已預約的資源，回傳 (cores, memory_mb, disk_gb, 張數)。

    待審核／已核准但還沒拿到 vmid 的申請單，在 PVE 上還看不到，但核准之後
    一定會變成機器。不計入的話，使用者可以一次送十張單把配額整個繞過去；
    台數（max_instances）同理，每張單都預約一台，並行克隆中的單彼此也要互相計入。

    使用時段內一直佔著；時段結束還沒開出機器就不再建立（排程只在時段內
    佈建，``vm_request_expiry_service`` 會把它標成 expired），所以不再計入。
    clone 已經在跑（provisioning running）的仍計入，機器隨時會出現。沒有結束
    時間的申請（immediate 模式）沒有時段可結束，保守地一直計入。
    """
    now = get_datetime_utc()
    statement = select(VMRequest).where(
        VMRequest.user_id == user_id,
        col(VMRequest.status).in_(
            [VMRequestStatus.pending, VMRequestStatus.approved]
        ),
        col(VMRequest.vmid).is_(None),
        or_(
            col(VMRequest.end_at).is_(None),
            col(VMRequest.end_at) > now,
            col(VMRequest.provisioning_status) == VMProvisioningStatus.running,
        ),
    )
    if exclude_request_id is not None:
        statement = statement.where(VMRequest.id != exclude_request_id)
    cores = memory_mb = disk_gb = count = 0
    for request in session.exec(statement).all():
        # 快速練習是整組固定配置的環境機器，建好後 allocation_scope 不是 personal、
        # 不計入個人配額；建立中的這幾張申請單同樣不能先被算成個人預約。
        if getattr(request, "request_kind", None) == _QUICK_PRACTICE_REQUEST_KIND:
            continue
        req_cores, req_memory, req_disk = request_specs(request)
        cores += req_cores
        memory_mb += req_memory
        disk_gb += req_disk
        count += 1
    return cores, memory_mb, disk_gb, count


def spec_change_delta(request: Any) -> tuple[int, int, int]:
    """規格調整申請會多佔用的 (cores, memory_mb, disk_gb)；調小或沒動的欄位算 0。"""

    def grow(requested: Any, current: Any) -> int:
        if requested is None:
            return 0
        return max(0, int(requested) - int(current or 0))

    return (
        grow(getattr(request, "requested_cpu", None), getattr(request, "current_cpu", None)),
        grow(
            getattr(request, "requested_memory", None),
            getattr(request, "current_memory", None),
        ),
        grow(getattr(request, "requested_disk", None), getattr(request, "current_disk", None)),
    )


def _reserved_by_spec_changes(
    session: Session,
    user_id: uuid.UUID,
    *,
    exclude_spec_request_id: uuid.UUID | None = None,
) -> tuple[int, int, int]:
    """尚未套用的規格調整申請預約的增量，回傳 (cores, memory_mb, disk_gb)。

    待審核／已核准但還沒套用成功的申請，PVE 上的規格還是舊的。不計入的話，
    每台機器各送一張調大的單，單張看都沒超過，核准後加起來就超過配額。
    套用成功（applied_at 有值）後 PVE 已是新規格，不再重複計算。
    """
    statement = select(SpecChangeRequest).where(
        SpecChangeRequest.user_id == user_id,
        col(SpecChangeRequest.status).in_(
            [SpecChangeRequestStatus.pending, SpecChangeRequestStatus.approved]
        ),
        col(SpecChangeRequest.applied_at).is_(None),
        col(SpecChangeRequest.resource_vmid).is_not(None),
        SpecChangeRequest.change_type != SpecChangeType.expiry,
    )
    if exclude_spec_request_id is not None:
        statement = statement.where(SpecChangeRequest.id != exclude_spec_request_id)
    cores = memory_mb = disk_gb = 0
    for request in session.exec(statement).all():
        req_cores, req_memory, req_disk = spec_change_delta(request)
        cores += req_cores
        memory_mb += req_memory
        disk_gb += req_disk
    return cores, memory_mb, disk_gb


def get_usage(
    session: Session,
    user_id: uuid.UUID,
    *,
    cluster_resources: list[dict[str, Any]] | None = None,
    exclude_request_id: uuid.UUID | None = None,
    exclude_spec_request_id: uuid.UUID | None = None,
) -> QuotaUsage:
    """已佈建機器（PVE 實況）＋ 尚未佈建的申請單 ＋ 尚未套用的規格調整（DB 預約）。

    ``exclude_request_id``／``exclude_spec_request_id`` 給「正要處理這張單」的
    呼叫端把自己扣掉，否則同一張單會被算兩次（一次預約、一次增量）。
    """
    vmids = set(_owned_vmids(session, user_id))
    listing = (
        cluster_resources
        if cluster_resources is not None
        else proxmox_service.list_all_resources()
    )
    cores = memory_mb = disk_gb = 0
    for item in listing:
        if int(item.get("vmid") or 0) not in vmids:
            continue
        cores += int(item.get("maxcpu") or 0)
        memory_mb += int(item.get("maxmem") or 0) // _MIB
        disk_gb += int(item.get("maxdisk") or 0) // _GIB
    reserved_cores, reserved_memory, reserved_disk, reserved_count = (
        _reserved_by_requests(session, user_id, exclude_request_id=exclude_request_id)
    )
    spec_cores, spec_memory, spec_disk = _reserved_by_spec_changes(
        session, user_id, exclude_spec_request_id=exclude_spec_request_id
    )
    return QuotaUsage(
        cpu_cores=cores + reserved_cores + spec_cores,
        memory_mb=memory_mb + reserved_memory + spec_memory,
        disk_gb=disk_gb + reserved_disk + spec_disk,
        instances=len(vmids) + reserved_count,
    )


def check_quota(
    session: Session,
    user_id: uuid.UUID,
    *,
    delta_cores: int = 0,
    delta_memory_mb: int = 0,
    delta_disk_gb: int = 0,
    delta_instances: int = 0,
    exclude_spec_request_id: uuid.UUID | None = None,
) -> None:
    """執法點呼叫；超限 raise ConflictError(409)。PVE 失敗 fail-open。"""
    quota = get_effective_quota(session, user_id)
    if is_unlimited(quota):
        return
    try:
        usage = get_usage(
            session, user_id, exclude_spec_request_id=exclude_spec_request_id
        )
    except Exception:
        logger.warning(
            "Quota usage lookup failed for user %s; skipping enforcement",
            user_id,
            exc_info=True,
        )
        return
    violations = check_quota_delta(
        usage,
        quota,
        delta_cores=delta_cores,
        delta_memory_mb=delta_memory_mb,
        delta_disk_gb=delta_disk_gb,
        delta_instances=delta_instances,
    )
    if violations:
        raise ConflictError(t("quota.exceeded", violations="；".join(violations)))


def check_quota_for_existing_resource(
    session: Session, user_id: uuid.UUID, resource_info: dict[str, Any]
) -> None:
    """把一台已存在的機器算到 ``user_id`` 名下前的配額檢查（例如轉移擁有權）。

    ``resource_info`` 是 PVE cluster/resources 的單筆（maxcpu / maxmem /
    maxdisk 為 bytes）；缺值時規格增量當 0，但台數仍會 +1。
    """
    check_quota(
        session,
        user_id,
        delta_cores=int(resource_info.get("maxcpu") or 0),
        delta_memory_mb=int(resource_info.get("maxmem") or 0) // _MIB,
        delta_disk_gb=int(resource_info.get("maxdisk") or 0) // _GIB,
        delta_instances=1,
    )


def check_quota_for_provision(session: Session, request: Any) -> None:
    """真正要開機器前的配額檢查（排程器 provisioning 路徑用）。

    這張申請單自己已經算在 ``get_usage`` 的「預約」裡，所以先把它排除，
    再用它的實際規格當增量；否則同一張單會被重複計算而永遠過不了。
    與 ``check_quota`` 一樣，PVE 查詢失敗時 fail-open（不阻斷佈建）。
    """
    try:
        quota = get_effective_quota(session, request.user_id)
        if is_unlimited(quota):
            return
        usage = get_usage(session, request.user_id, exclude_request_id=request.id)
    except Exception:
        logger.warning(
            "Quota usage lookup failed for user %s; skipping enforcement",
            request.user_id,
            exc_info=True,
        )
        return
    delta_cores, delta_memory_mb, delta_disk_gb = request_specs(request)
    violations = check_quota_delta(
        usage,
        quota,
        delta_cores=delta_cores,
        delta_memory_mb=delta_memory_mb,
        delta_disk_gb=delta_disk_gb,
        delta_instances=1,
    )
    if violations:
        raise ConflictError(t("quota.exceeded", violations="；".join(violations)))


__all__ = [
    "check_quota",
    "check_quota_for_existing_resource",
    "check_quota_for_provision",
    "spec_change_delta",
    "create_user_quota",
    "delete_user_quota",
    "get_effective_quota",
    "get_global_quota",
    "get_usage",
    "list_user_quotas",
    "request_specs",
    "update_global_quota",
    "update_user_quota",
]


# ── AI API 額度設定快取 ─────────────────────────────────────────────────────
#
# 生成請求的熱路徑不查 DB：quota_config 的 AI 欄位與 ai_model_limits 在程序內
# 快取 30 秒。到期時先用舊值、背景重新載入（single-flight，同時只有一次載入）；
# 管理員修改後 invalidate，下一個請求等待重新載入，直接套用新值。
# 載入失敗沿用舊值；從未載入成功時回 None，由呼叫端決定後備
# （quota_config → 內建預設；ai_model_limits → 不套模型上限）。

AI_SETTINGS_TTL_SECONDS = 30.0
# 載入失敗後多久再試；避免 DB 掛掉時每個請求都去打一次 DB。
AI_SETTINGS_RETRY_SECONDS = 5.0

_T = TypeVar("_T")
AIDBRunner = Callable[[Callable[[], Any]], Awaitable[Any]]


def load_ai_quota_config(session: Session) -> AIQuotaConfig | None:
    """讀 quota_config 的 AI 欄位；列不存在回 None（呼叫端用內建預設）。"""
    row = _global_quota_row(session)
    if row is None:
        return None
    return AIQuotaConfig(
        ai_rpm_student=int(row.ai_rpm_student),
        ai_rpm_teacher=int(row.ai_rpm_teacher),
        ai_max_in_progress=int(row.ai_max_in_progress),
    )


def load_ai_model_limits(session: Session) -> dict[str, int | None]:
    """讀全部模型每人上限，key 為小寫 alias；值為 None = 不限。"""
    rows = session.exec(select(AIModelLimit)).all()
    return {
        row.model.lower(): None if row.user_rpm is None else int(row.user_rpm)
        for row in rows
    }


class AISettingsCache(Generic[_T]):
    """程序內、single-flight 的設定快取（只在建立 task 的事件迴圈內重用）。"""

    def __init__(
        self,
        name: str,
        loader: Callable[[Session], _T],
        *,
        ttl_seconds: float = AI_SETTINGS_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.loader = loader
        self.ttl_seconds = ttl_seconds
        self.clock = clock
        self.value: _T | None = None
        self.loaded = False
        self.valid = False
        self.until = 0.0
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._generation = 0

    def invalidate(self) -> None:
        """管理員修改後呼叫：下一個 get() 等待重新載入（失敗時仍沿用舊值）。

        修改前就開始的那次載入可能讀到舊資料，所以換一個世代、不再採用它的結果。
        """
        self._generation += 1
        self._task = None
        self.valid = False
        self.until = 0.0

    def reset(self) -> None:
        """測試用：回到從未載入的狀態。"""
        self.value = None
        self.loaded = False
        self.invalidate()
        self._task = None
        self._loop = None

    def _load_in_session(self) -> _T:
        with Session(engine) as session:
            return self.loader(session)

    async def _load(self, runner: AIDBRunner) -> None:
        generation = self._generation
        try:
            value = await runner(self._load_in_session)
        except Exception:
            if generation != self._generation:
                return
            metrics.AI_QUOTA_SETTINGS_LOAD_FAILURES.labels(setting=self.name).inc()
            if self.loaded:
                logger.warning(
                    "Reloading AI quota setting %s failed; keeping the last value",
                    self.name,
                    exc_info=True,
                )
            else:
                logger.warning(
                    "Loading AI quota setting %s failed and it was never loaded; "
                    "using the backend fallback",
                    self.name,
                    exc_info=True,
                )
            self.valid = True
            self.until = self.clock() + AI_SETTINGS_RETRY_SECONDS
            return
        if generation != self._generation:
            return
        self.value = value
        self.loaded = True
        self.valid = True
        self.until = self.clock() + self.ttl_seconds

    async def get(self, runner: AIDBRunner) -> _T | None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._task = None
            self._loop = loop
        if self.valid and self.clock() < self.until:
            return self.value
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._load(runner))
        if self.valid and self.loaded:
            # 一般到期：先用舊值，背景那一次載入完成後就換新。
            return self.value
        task = self._task
        await asyncio.shield(task)
        if not self.valid:
            # 等待中又被 invalidate：再等一次新世代的載入。
            return await self.get(runner)
        return self.value


ai_quota_config_cache: AISettingsCache[AIQuotaConfig | None] = AISettingsCache(
    "quota_config", load_ai_quota_config
)
ai_model_limits_cache: AISettingsCache[dict[str, int | None]] = AISettingsCache(
    "model_limits", load_ai_model_limits
)


# ── AI 模型每人上限（後台設定） ───────────────────────────────────────────────


def replace_ai_model_limits(
    session: Session, items: list[tuple[str, int | None]], *, actor_id: uuid.UUID
) -> tuple[dict[str, int | None], dict[str, int | None]]:
    """整批取代模型每人上限（alias 存小寫，沒列出的刪除＝回到預設）；回傳 (舊值, 新值)。

    user_rpm 為 None 存成 NULL（不限）。alias 不分大小寫不得重複（422）；
    呼叫端負責寫 audit 與清快取。
    """
    new: dict[str, int | None] = {}
    for model, user_rpm in items:
        key = model.strip().lower()
        if key in new:
            raise AppError(t("quotas.aiModelLimitDuplicate", model=model), 422)
        new[key] = user_rpm
    rows = {row.model: row for row in session.exec(select(AIModelLimit)).all()}
    old = {model: row.user_rpm for model, row in rows.items()}
    now = get_datetime_utc()
    for model, row in rows.items():
        if model not in new:
            session.delete(row)
    for model, user_rpm in new.items():
        existing = rows.get(model)
        if existing is None:
            session.add(
                AIModelLimit(
                    model=model, user_rpm=user_rpm, updated_at=now, updated_by=actor_id
                )
            )
        elif existing.user_rpm != user_rpm:
            existing.user_rpm = user_rpm
            existing.updated_at = now
            existing.updated_by = actor_id
            session.add(existing)
    return old, new


def merge_ai_model_limits(
    limits: dict[str, int | None], capacities: dict[str, int | None]
) -> list[dict[str, Any]]:
    """設定頁清單：以 LiteLLM 的模型為主合併 DB 設定；DB 有、LiteLLM 沒有的標下線。

    ``user_rpm`` 是生效值：沒有列 → 預設 20，NULL → None（不限），預設值只由
    ``resolve_ai_model_limit`` 決定。
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for alias, capacity in sorted(capacities.items()):
        key = alias.lower()
        seen.add(key)
        rows.append(
            {
                "model": alias,
                "user_rpm": resolve_ai_model_limit(alias, limits),
                "capacity_rpm": capacity,
                "online": True,
            }
        )
    for model, user_rpm in sorted(limits.items()):
        if model not in seen:
            rows.append(
                {
                    "model": model,
                    "user_rpm": user_rpm,
                    "capacity_rpm": None,
                    "online": False,
                }
            )
    return rows
