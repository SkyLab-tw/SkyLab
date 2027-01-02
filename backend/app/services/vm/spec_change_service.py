"""規格調整申請：送單 → 管理員審核 → 申請人自行套用（關機 → 改規格 → 開機）。

核准不再直接寫 Proxmox。執行中的 QEMU 改 cores/memory 只會進 pending、
要重開機才生效，若在核准當下就寫入，系統會顯示「已套用」但機器紋風不動。
因此核准只做配額、節點容量檢查與狀態變更，由申請人挑時間按「套用」，背景
任務負責整個電源循環，完成後才寫 applied_at。

節點容量：機器不會搬家，調大的 CPU／RAM 一定落在它現在所在的節點、磁碟一定
長在它現在的儲存區。核准與套用都會檢查那裡放不放得下「增加的部分」，並先扣掉
其他帳本還沒反映在 PVE 上的量（見 ``pending_capacity``）。

顯卡調整（``change_type=gpu``）走同一條送單 → 核准 → 套用，但不查規格、配額與
節點容量，改由 ``gpu_change_planner.validate_gpu_change`` 檢查顯卡名額與要不要
搬到別的節點；套用時由 ``gpu_change_runner`` 拔卡／搬移／掛卡。管理員也可以不經
申請直接調整（``set_gpus_direct``：建一張已核准的單並馬上開始套用）。
"""

import logging
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from types import SimpleNamespace
from typing import Any, Literal, ParamSpec, TypeVar
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from app.core.authorizers import (
    can_bypass_resource_ownership,
    require_open_ended_vm_request_access,
    require_resource_access,
)
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import (
    AppError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
    PveTaskFailedError,
)
from app.infrastructure.proxmox.operations import PAUSED_QMP_STATES
from app.infrastructure.worker import background_tasks
from app.models import (
    AuditAction,
    Resource,
    SpecChangeGpuSide,
    SpecChangeRequestStatus,
    SpecChangeType,
    User,
)
from app.repositories import resource as resource_repo
from app.repositories import spec_change_request as spec_request_repo
from app.repositories.spec_change_request import GpuRow
from app.schemas import (
    GpuSelection,
    SpecChangeApplyAccepted,
    SpecChangeGpuPublic,
    SpecChangeRequestCreate,
    SpecChangeRequestPublic,
    SpecChangeRequestReview,
    SpecChangeRequestsPublic,
    VmGpuOptionsPublic,
    VmGpusPublic,
)
from app.schemas.spec_change_request import SpecChangeApplyStatus
from app.services.proxmox import gpu_assignment_service, gpu_service, proxmox_service
from app.services.proxmox.gpu_assignment_service import GpuSpec, VmGpu
from app.services.resource import (
    expiry_service,
    operation_lease_service,
    quota_service,
    reset_service,
    resource_service,
)
from app.services.resource.access import (
    ensure_not_in_recycle_bin,
    require_resource_management,
)
from app.services.security import mining_guard
from app.services.user import audit_service
from app.services.vm import (
    gpu_change_guard,
    gpu_change_planner,
    gpu_change_runner,
    gpu_move_check,
    pending_capacity,
    placement_service,
    placement_support,
)
from app.services.vm.gpu_change_planner import ValidatedGpuChange
from app.services.vm.gpu_change_runner import GpuApplyError, GpuApplyResult
from app.utils.timeutil import normalize_datetime

logger = logging.getLogger(__name__)

P = ParamSpec("P")
R = TypeVar("R")

# 優雅關機等待；逾時改強制斷電再等一段（比照 template_service._ensure_stopped）
SHUTDOWN_TIMEOUT_SECONDS = 90.0
STOP_TIMEOUT_SECONDS = 30.0
_POLL_INTERVAL_SECONDS = 2.0

# apply_started_at 在這段時間內視為「還在跑」：background_tasks.is_active 只認
# 本行程，服務重啟或多開 worker 時擋不住第二次套用，而磁碟 resize 是增量操作，
# 重複執行會把磁碟擴成兩倍。不搬移的顯卡調整也一樣，規則在 gpu_change_guard。
APPLY_LOCK_MINUTES = gpu_change_guard.APPLY_LOCK_MINUTES

# 管理員直接調整顯卡時，自動建立的申請單上的理由（英文，比照稽核）
DIRECT_GPU_REASON = "Direct GPU change by admin"

ResourceType = Literal["qemu", "lxc"]

GIB = 1024**3
MIB = 1024**2


class _PartialApplyError(Exception):
    """combined 申請的 CPU／記憶體已寫入、磁碟 resize 卻失敗。

    這種狀況不能只寫「套用失敗」：機器規格已經變了一半，申請單的「目前規格」
    快照若不跟著更新，重試時算出來的磁碟增量會以舊值為基準。
    """

    def __init__(
        self,
        cause: Exception,
        *,
        applied: list[str],
        actual_cpu: int | None,
        actual_memory: int | None,
        actual_disk: int | None,
    ) -> None:
        super().__init__(str(cause))
        self.cause = cause
        self.applied = applied
        self.actual_cpu = actual_cpu
        self.actual_memory = actual_memory
        self.actual_disk = actual_disk


# ---------------------------------------------------------------------------
# 狀態描述 / 序列化
# ---------------------------------------------------------------------------


def _apply_task_id(request_id: uuid.UUID) -> str:
    return f"spec-apply-{request_id}"


def _is_gpu(request: Any) -> bool:
    return getattr(request, "change_type", None) == SpecChangeType.gpu


def _apply_lock_minutes(request: Any) -> int:
    """這張申請的套用鎖定期：要整台搬移的顯卡調整跟著搬移上限，其他（含不搬移
    的顯卡調整）是 ``APPLY_LOCK_MINUTES``。``target_node`` 在開始套用時已重寫。"""
    if _is_gpu(request):
        return gpu_change_guard.apply_lock_minutes(getattr(request, "target_node", None))
    return APPLY_LOCK_MINUTES


def _apply_recently_started(request: Any) -> bool:
    """這張申請單是否有一次尚未結束、且還在鎖定期內的套用。"""
    if request.applied_at is not None or request.apply_error:
        return False
    # SQLite（測試）取回的時間沒有 tzinfo，一律補成 UTC 再比較
    started = normalize_datetime(getattr(request, "apply_started_at", None))
    if started is None:
        return False
    return datetime.now(timezone.utc) - started < timedelta(
        minutes=_apply_lock_minutes(request)
    )


def _apply_recently_started_message(request: Any) -> str:
    # 原本那句寫死 30 分鐘，要搬移的顯卡調整鎖得比較久，寫這張實際的分鐘數
    if _is_gpu(request):
        return t(
            "gpu_change.apply_recently_started", minutes=_apply_lock_minutes(request)
        )
    return t("spec_change.apply_recently_started")


def _rtype(resource_info: dict[str, Any]) -> ResourceType:
    return "lxc" if str(resource_info.get("type") or "") == "lxc" else "qemu"


def _apply_status(request: Any) -> SpecChangeApplyStatus | None:
    """已核准申請的套用進度；其他狀態回 None。

    「套用中」以背景執行器實際有這個任務為準：服務重啟後 apply_started_at
    還在但任務已不存在，回 interrupted 讓申請人可以重按套用。
    """
    if request.status != SpecChangeRequestStatus.approved:
        return None
    if request.applied_at is not None:
        return "applied"
    if request.apply_error:
        return "failed"
    if request.apply_started_at is not None:
        if background_tasks.is_active(_apply_task_id(request.id)):
            return "applying"
        # interrupted 只代表「本行程沒有這個任務」。鎖定期內重按仍會被
        # apply() 以 409 擋下（見 _apply_recently_started），訊息會告訴
        # 申請人要再等多久。
        return "interrupted"
    return "ready"


def _describe_status(request: Any) -> str:
    if request.status == SpecChangeRequestStatus.pending:
        return t("spec_change.status_pending")
    if request.status == SpecChangeRequestStatus.rejected:
        return t("spec_change.status_rejected")
    if request.status == SpecChangeRequestStatus.cancelled:
        return t("spec_change.status_cancelled")
    apply_status = _apply_status(request)
    if apply_status == "applied":
        return t("spec_change.status_applied")
    if apply_status == "applying":
        return t("spec_change.status_applying")
    return t("spec_change.status_awaiting_apply")


def _describe_changes(request: Any) -> list[str]:
    """稽核紀錄用的英文摘要（audit log 不做在地化）。"""
    changes: list[str] = []
    if request.requested_cpu is not None:
        changes.append(f"CPU: {request.current_cpu} -> {request.requested_cpu} cores")
    if request.requested_memory is not None:
        changes.append(
            f"Memory: {request.current_memory} -> {request.requested_memory}MB"
        )
    if request.requested_disk is not None:
        changes.append(f"Disk: {request.current_disk} -> {request.requested_disk}GB")
    requested_expiry = getattr(request, "requested_expiry_date", None)
    no_expiry = bool(getattr(request, "requested_no_expiry", False))
    if requested_expiry is not None or no_expiry:
        current_expiry = getattr(request, "current_expiry_date", None)
        changes.append(
            f"Expiry: {current_expiry.isoformat() if current_expiry else 'unlimited'} "
            f"-> {'unlimited' if no_expiry else requested_expiry.isoformat()}"
        )
    if _is_gpu(request):
        current = spec_request_repo.gpu_rows(request, SpecChangeGpuSide.current)
        requested = spec_request_repo.gpu_rows(request, SpecChangeGpuSide.requested)
        changes.append(f"GPU: [{_gpu_text(current)}] -> [{_gpu_text(requested)}]")
        if request.target_node:
            changes.append(f"Move to {request.target_node}")
    return changes


def _gpu_row_list(gpus: Iterable[GpuSpec | VmGpu]) -> list[GpuRow]:
    return [(gpu.mapping_id, gpu.mdev_profile or None) for gpu in gpus]


def _gpu_text(rows: Iterable[GpuRow]) -> str:
    """稽核用：``gpu0, gpu1 (nvidia-4)``。"""
    return ", ".join(
        f"{mapping_id} ({profile})" if profile else mapping_id
        for mapping_id, profile in rows
    )


# mapping id → （型號, vGPU 規格代碼 → 規格名稱）
GpuLabels = dict[str, tuple[str, dict[str, str]]]


def _gpu_labels(requests: Sequence[Any]) -> GpuLabels:
    """顯卡型號與 vGPU 規格名稱，給申請單顯示用；清單裡沒有顯卡調整就不查 PVE。

    查不到時記 ERROR、標籤退回 mapping id（列表不能因為 PVE 掛了就 500）。
    """
    if not any(_is_gpu(request) for request in requests):
        return {}
    try:
        mappings = gpu_service.list_gpu_mappings()
    except Exception:
        logger.error(
            "Failed to list GPU mappings for spec change labels; showing mapping ids",
            exc_info=True,
        )
        return {}
    return {
        mapping.id: (
            mapping.description or mapping.id,
            {profile.mdev_type: profile.name for profile in mapping.profiles},
        )
        for mapping in mappings
    }


def _gpu_public(
    request: Any, side: SpecChangeGpuSide, labels: GpuLabels
) -> list[SpecChangeGpuPublic]:
    items: list[SpecChangeGpuPublic] = []
    for mapping_id, profile in spec_request_repo.gpu_rows(request, side):
        model, profile_names = labels.get(mapping_id, (mapping_id, {}))
        label = model
        if profile:
            label += f" · {profile_names.get(profile) or profile}"
        items.append(
            SpecChangeGpuPublic(mapping_id=mapping_id, mdev_profile=profile, label=label)
        )
    return items


def _to_public(
    request: Any,
    *,
    session: Session | None = None,
    viewer_is_admin: bool = False,
    resource_name: str | None = None,
    current_node: str | None = None,
    gpu_labels: GpuLabels | None = None,
) -> SpecChangeRequestPublic:
    """``current_node`` 只用在顯卡調整（機器現在所在的節點，呼叫端查好帶進來）；
    ``gpu_labels`` 沒帶時，顯卡調整自己查一次。"""
    is_gpu = _is_gpu(request)
    if is_gpu and gpu_labels is None:
        gpu_labels = _gpu_labels([request])
    reviewer = getattr(request, "reviewer", None)
    cancelled_by = getattr(request, "cancelled_by", None)
    can_apply, can_cancel = _action_flags(
        request, session, viewer_is_admin=viewer_is_admin
    )
    return SpecChangeRequestPublic(
        id=request.id,
        vmid=request.vmid,
        resource_name=resource_name,
        resource_exists=request.resource_vmid is not None,
        user_id=request.user_id,
        user_email=request.user.email if request.user else None,
        user_full_name=request.user.full_name if request.user else None,
        change_type=request.change_type,
        reason=request.reason,
        current_cpu=request.current_cpu,
        current_memory=request.current_memory,
        current_disk=request.current_disk,
        requested_cpu=request.requested_cpu,
        requested_memory=request.requested_memory,
        requested_disk=request.requested_disk,
        current_expiry_date=getattr(request, "current_expiry_date", None),
        requested_expiry_date=getattr(request, "requested_expiry_date", None),
        requested_no_expiry=bool(getattr(request, "requested_no_expiry", False)),
        status=request.status,
        reviewer_id=request.reviewer_id,
        review_comment=request.review_comment,
        reviewed_at=request.reviewed_at,
        cancelled_by_id=getattr(request, "cancelled_by_id", None),
        cancelled_by_name=(
            (cancelled_by.full_name or cancelled_by.email) if cancelled_by else None
        ),
        cancelled_at=getattr(request, "cancelled_at", None),
        cancel_comment=getattr(request, "cancel_comment", None),
        can_apply=can_apply,
        can_cancel=can_cancel,
        applied_at=request.applied_at,
        apply_started_at=request.apply_started_at,
        apply_error=request.apply_error,
        apply_status=_apply_status(request),
        created_at=request.created_at,
        current_gpus=(
            _gpu_public(request, SpecChangeGpuSide.current, gpu_labels or {})
            if is_gpu
            else []
        ),
        requested_gpus=(
            _gpu_public(request, SpecChangeGpuSide.requested, gpu_labels or {})
            if is_gpu
            else []
        ),
        current_node=current_node if is_gpu else None,
        target_node=getattr(request, "target_node", None),
        direct=bool(getattr(request, "direct", False)),
        reviewer_name=(reviewer.full_name or reviewer.email) if reviewer else None,
    )


def _resource_index() -> dict[int, tuple[str, str | None]]:
    """vmid → （機器名稱, 所在節點），給列表顯示用。best-effort：Proxmox 掛了列表也不能 500。"""
    try:
        listing = proxmox_service.list_all_resources()
    except Exception:
        logger.warning("Failed to list resources for spec change names", exc_info=True)
        return {}
    index: dict[int, tuple[str, str | None]] = {}
    for item in listing:
        vmid = item.get("vmid")
        if vmid is None:
            continue
        node = item.get("node")
        index[int(vmid)] = (str(item.get("name") or ""), str(node) if node else None)
    return index


def _to_public_list(
    requests: list[Any],
    *,
    session: Session | None = None,
    viewer_is_admin: bool = False,
) -> list[SpecChangeRequestPublic]:
    index = _resource_index() if requests else {}
    labels = _gpu_labels(requests)
    public: list[SpecChangeRequestPublic] = []
    for request in requests:
        # 用 resource_vmid 查：機器刪除後 resource_vmid 是 NULL，vmid 會被新機器
        # 沿用，拿 vmid 查清單會把別人機器的名稱與節點填進舊申請。
        if getattr(request, "resource_vmid", None) is None:
            name, node = "", None
        else:
            name, node = index.get(request.resource_vmid, ("", None))
        public.append(
            _to_public(
                request,
                session=session,
                viewer_is_admin=viewer_is_admin,
                resource_name=name or None,
                current_node=node,
                gpu_labels=labels,
            )
        )
    return public


# ---------------------------------------------------------------------------
# 建立
# ---------------------------------------------------------------------------


def _check_ownership_and_get_info(
    *, session: Session, user: Any, vmid: int
) -> dict[str, Any]:
    """Check resource ownership and return Proxmox resource info."""
    if can_bypass_resource_ownership(user):
        # 管理員不看資源列就放行；資源回收桶裡的機器要先還原才能申請調整
        ensure_not_in_recycle_bin(session=session, vmid=vmid)
    else:
        require_resource_management(session=session, user=user, vmid=vmid)

    return proxmox_service.find_resource(vmid)


def _reject_fixed_spec_resource(*, session: Session, vmid: int) -> None:
    """課堂與快速練習的機器照課程環境版本建立，規格不接受個別調整。

    ``ResourcePublic.can_request_spec_change`` 一直有算這件事，但沒有任何地方
    讀它——所以旗標說不行、API 還是收單。守衛放在這裡才算數。
    """
    message = _fixed_spec_message(session=session, vmid=vmid)
    if message is not None:
        raise BadRequestError(message)


def _fixed_spec_message(*, session: Session, vmid: int) -> str | None:
    """規格固定的機器（課堂、快速練習）回擋下時的訊息，其他回 None。"""
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        return None
    if resource.allocation_scope == "teaching_class":
        return t("spec_change.class_machine_spec_fixed")
    if resource_service._is_practice_resource(session, resource, None):
        return t("spec_change.practice_machine_spec_fixed")
    return None


def is_fixed_spec_resource(*, session: Session, vmid: int) -> bool:
    """課堂與快速練習的機器：規格（含顯卡）不接受個別調整。"""
    return _fixed_spec_message(session=session, vmid=vmid) is not None


def _require_gpu_adjustable_resource(*, session: Session, vmid: int) -> Resource:
    """Shared GPU write/read policy for fixed-spec and unregistered machines."""
    _reject_fixed_spec_resource(session=session, vmid=vmid)
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise BadRequestError(t("gpu_change.not_registered"))
    return resource


def _require_registered_resource(*, session: Session, vmid: int) -> Resource:
    """一般規格／延期申請也只收有登記在平台的機器。

    管理員不經資料列就通過權限檢查，未登記的機器若放行，申請單的
    ``resource_vmid`` 會是 None、核准時只能回「機器已刪除」。
    """
    _reject_fixed_spec_resource(session=session, vmid=vmid)
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise BadRequestError(t("spec_change.not_registered"))
    return resource


def _validate_change_type_fields(request_in: SpecChangeRequestCreate) -> None:
    """單項類型只帶自己的欄位，延期不夾帶規格（schema 已擋，送單再驗一次）。"""
    if request_in.change_type == SpecChangeType.expiry and (
        request_in.requested_cpu is not None
        or request_in.requested_memory is not None
        or request_in.requested_disk is not None
    ):
        raise BadRequestError(t("spec_change.expiry_with_spec_fields"))
    if request_in.change_type == SpecChangeType.cpu and (
        request_in.requested_memory is not None
        or request_in.requested_disk is not None
    ):
        raise BadRequestError(t("spec_change.single_type_only"))
    if request_in.change_type == SpecChangeType.memory and (
        request_in.requested_cpu is not None or request_in.requested_disk is not None
    ):
        raise BadRequestError(t("spec_change.single_type_only"))
    if request_in.change_type == SpecChangeType.disk and (
        request_in.requested_cpu is not None
        or request_in.requested_memory is not None
    ):
        raise BadRequestError(t("spec_change.single_type_only"))


def _ensure_disk_current_known(
    *, requested_disk: int | None, current_disk: int | None, vmid: int
) -> None:
    """有申請磁碟但讀不到目前大小就擋下：增量算不出來，套用必定失敗。"""
    if requested_disk is not None and current_disk is None:
        raise BadRequestError(
            t("spec_change.disk_current_unknown_request", vmid=vmid)
        )


# 到期日最多一次延到一年後，超過的交給管理員直接改
EXPIRY_MAX_EXTENSION_DAYS = 366


def _validate_expiry_request(
    *, session: Session, vmid: int, request_in: SpecChangeRequestCreate
) -> date | None:
    """延期申請：延到某一天，或改成無期限。回傳目前到期。

    延到某一天：要有日期、要在今天之後、要比目前到期晚、不能超過上限。
    改成無期限：機器現在要有到期（已經無期限的不用申請）；誰可以申請由
    ``create`` 檢查。「目前到期」的算法見 ``expiry_service.effective_expiry``。
    """
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    window_request = expiry_service.window_request(session, vmid)
    current_expiry = expiry_service.effective_expiry(
        resource, window_request, request_in.timezone
    )
    # 顯卡預約送單時就檢查，規則和核准時（extend／remove）同一套，見
    # expiry_service.ensure_expiry_request_gpu_free；要排除的是這台自己的申請，
    # 不論它有沒有結束時間，所以傳 machine_request 而不是 window_request
    own_request = expiry_service.machine_request(session, vmid)
    expiry_date = resource.expiry_date if resource is not None else None

    if request_in.requested_no_expiry:
        if current_expiry is None:
            raise BadRequestError(t("spec_change.already_no_expiry"))
        expiry_service.ensure_expiry_request_gpu_free(
            session,
            vmid=vmid,
            request=own_request,
            expiry_date=expiry_date,
            requested=None,
            tz=request_in.timezone,
        )
        return current_expiry

    requested = request_in.requested_expiry_date
    if requested is None:
        raise BadRequestError(t("spec_change.expiry_value_required"))
    today = _today_in_tz(request_in.timezone)
    if requested <= today:
        raise BadRequestError(t("spec_change.expiry_must_be_future"))
    if current_expiry is not None and requested <= current_expiry:
        raise BadRequestError(
            t("spec_change.expiry_must_extend", current=current_expiry.isoformat())
        )
    if requested > today + timedelta(days=EXPIRY_MAX_EXTENSION_DAYS):
        raise BadRequestError(
            t("spec_change.expiry_too_far", days=EXPIRY_MAX_EXTENSION_DAYS)
        )
    expiry_service.ensure_expiry_request_gpu_free(
        session,
        vmid=vmid,
        request=own_request,
        expiry_date=expiry_date,
        requested=requested,
        tz=request_in.timezone,
    )
    return current_expiry


def _today_in_tz(tz: str | None) -> date:
    """操作者（送單的申請人或核准者）當地的今天；不帶時區以 UTC 計（比照 ``expiry_service._zone``）。"""
    if tz is None:
        return datetime.now(timezone.utc).date()
    try:
        zone = ZoneInfo(tz)
    except (KeyError, ValueError, OSError) as exc:
        raise BadRequestError(t("availability.invalid_timezone")) from exc
    return datetime.now(timezone.utc).astimezone(zone).date()


def _apply_expiry_extension(
    session: Session, db_request: Any, tz: str | None = None
) -> None:
    """核准即生效：把到期往後延到申請日期，或整個拿掉（改成無期限）。

    兩個時鐘怎麼動見 ``expiry_service.extend`` / ``expiry_service.remove``；``tz`` 是
    核准者的時區，申請的日期以他當地的那一天計。
    """
    if not getattr(db_request, "requested_no_expiry", False):
        requested = getattr(db_request, "requested_expiry_date", None)
        if requested is None:
            raise BadRequestError(t("spec_change.expiry_value_required"))
        # 送單到核准之間日期可能已過：核准時再以核准者當地的今天比一次，
        # 過期的延期不能寫成已套用（end_at／expiry_date 會被設成過去的時間）。
        if requested <= _today_in_tz(tz):
            raise BadRequestError(t("spec_change.expiry_must_be_future"))
    resource = session.get(Resource, db_request.resource_vmid)
    if resource is None:
        raise BadRequestError(t("spec_change.resource_gone_review"))
    if getattr(db_request, "requested_no_expiry", False):
        expiry_service.remove(session, resource, tz)
    else:
        expiry_service.extend(session, resource, db_request.requested_expiry_date, tz)

    db_request.applied_at = datetime.now(timezone.utc)
    db_request.apply_error = None
    session.add(db_request)


def create(
    *, session: Session, request_in: SpecChangeRequestCreate, user: Any
) -> SpecChangeRequestPublic:
    vmid = request_in.vmid
    # Serialize the open-request check and insert with every other allocation
    # writer.  The frontend busy flag is only a convenience, not a lock.
    pending_capacity.lock_allocation(session)
    resource_info = _check_ownership_and_get_info(
        session=session, user=user, vmid=vmid
    )
    if request_in.change_type == SpecChangeType.gpu:
        _require_gpu_adjustable_resource(session=session, vmid=vmid)
    else:
        _require_registered_resource(session=session, vmid=vmid)

    # 同一台機器同時只能有一張處理中的申請：磁碟增量以建立時的快照計算，
    # 兩張都核准會疊加（A 100→200 套用後，B 100→150 再 +50 變 250）。
    existing = spec_request_repo.get_open_spec_change_request_by_vmid(
        session=session, vmid=vmid
    )
    if existing is not None:
        raise ConflictError(
            t("spec_change.duplicate_open_request", status=_describe_status(existing))
        )
    if request_in.change_type == SpecChangeType.gpu:
        return _create_gpu_request(
            session=session, request_in=request_in, user=user, resource_info=resource_info
        )

    _validate_change_type_fields(request_in)
    node = resource_info["node"]
    specs = proxmox_service.get_current_specs(node, vmid, _rtype(resource_info))
    _ensure_disk_current_known(
        requested_disk=request_in.requested_disk,
        current_disk=specs.get("disk"),
        vmid=vmid,
    )

    # 延長到期日／改成無期限：不動 Proxmox，只驗申請內容；核准時才改機器的到期
    current_expiry: date | None = None
    no_expiry = False
    if request_in.change_type == SpecChangeType.expiry:
        no_expiry = request_in.requested_no_expiry
        if no_expiry:
            require_open_ended_vm_request_access(user)
        current_expiry = _validate_expiry_request(
            session=session, vmid=vmid, request_in=request_in
        )

    # Validate requested changes
    if (
        request_in.change_type == SpecChangeType.cpu
        and request_in.requested_cpu is None
    ):
        raise BadRequestError(t("spec_change.cpu_value_required"))
    if (
        request_in.change_type == SpecChangeType.memory
        and request_in.requested_memory is None
    ):
        raise BadRequestError(t("spec_change.memory_value_required"))
    if request_in.change_type == SpecChangeType.disk:
        if request_in.requested_disk is None:
            raise BadRequestError(t("spec_change.disk_value_required"))
    if request_in.change_type == SpecChangeType.combined:
        if not any(
            [
                request_in.requested_cpu,
                request_in.requested_memory,
                request_in.requested_disk,
            ]
        ):
            raise BadRequestError(t("spec_change.combined_requires_one"))
    # 磁碟只能增加，combined 帶磁碟時也要擋（以前只有 disk 類型檢查）
    if (
        request_in.requested_disk is not None
        and specs["disk"]
        and request_in.requested_disk <= specs["disk"]
    ):
        raise BadRequestError(
            t("spec_change.disk_increase_only", current=specs["disk"])
        )

    # 送單時就檢查剩餘配額（與申請新機器一致），不要等到管理員核准才擋；
    # 核准與套用時仍會用最新規格再檢查一次
    if request_in.change_type != SpecChangeType.expiry:
        delta_cores, delta_memory_mb, delta_disk_gb = quota_service.spec_change_delta(
            SimpleNamespace(
                requested_cpu=request_in.requested_cpu,
                requested_memory=request_in.requested_memory,
                requested_disk=request_in.requested_disk,
                current_cpu=specs["cpu"],
                current_memory=specs["memory"],
                current_disk=specs["disk"],
            )
        )
        quota_service.check_quota(
            session,
            user.id,
            delta_cores=delta_cores,
            delta_memory_mb=delta_memory_mb,
            delta_disk_gb=delta_disk_gb,
        )

    db_request = spec_request_repo.create_spec_change_request(
        session=session,
        user_id=user.id,
        vmid=vmid,
        change_type=request_in.change_type,
        reason=request_in.reason,
        current_cpu=specs["cpu"],
        current_memory=specs["memory"],
        current_disk=specs["disk"],
        requested_cpu=request_in.requested_cpu,
        requested_memory=request_in.requested_memory,
        requested_disk=request_in.requested_disk,
        current_expiry_date=current_expiry,
        requested_expiry_date=(
            request_in.requested_expiry_date
            if request_in.change_type == SpecChangeType.expiry and not no_expiry
            else None
        ),
        requested_no_expiry=no_expiry,
        commit=False,
    )

    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=vmid,
        action="spec_change_request",
        details=(
            f"Requested {request_in.change_type.value} change: "
            f"CPU={request_in.requested_cpu}, "
            f"Memory={request_in.requested_memory}MB, "
            f"Disk={request_in.requested_disk}GB, "
            f"Expiry={'unlimited' if no_expiry else request_in.requested_expiry_date}. "
            f"Reason: {request_in.reason}"
        ),
        commit=False,
    )
    session.commit()

    logger.info(
        f"User {user.email} created spec change request for VMID {vmid}"
    )
    return _to_public(
        db_request,
        session=session,
        viewer_is_admin=is_admin(user),
        resource_name=resource_info.get("name"),
    )


def _gpu_specs(selections: Iterable[GpuSelection]) -> list[GpuSpec]:
    return [GpuSpec(item.mapping_id, item.mdev_profile) for item in selections]


def _gpu_change_text(validated: ValidatedGpuChange) -> str:
    """稽核用：``[目前] -> [申請]; target_node=<節點或 none>``。"""
    current = _gpu_text(_gpu_row_list(validated.current))
    requested = _gpu_text(_gpu_row_list(validated.requested))
    return f"[{current}] -> [{requested}]; target_node={validated.target_node or 'none'}"


def _create_gpu_request(
    *,
    session: Session,
    request_in: SpecChangeRequestCreate,
    user: Any,
    resource_info: dict[str, Any],
) -> SpecChangeRequestPublic:
    """顯卡調整的送單：不查規格與配額，檢查顯卡名額與要不要搬（一般使用者只能一張）。"""
    vmid = request_in.vmid
    validated = gpu_change_planner.validate_gpu_change(
        session,
        vmid=vmid,
        resource_info=resource_info,
        requested=_gpu_specs(request_in.requested_gpus or []),
        enforce_single=not is_admin(user),
    )
    db_request = spec_request_repo.create_spec_change_request(
        session=session,
        user_id=user.id,
        vmid=vmid,
        change_type=SpecChangeType.gpu,
        reason=request_in.reason,
        target_node=validated.target_node,
        target_storage=getattr(validated, "target_storage", None),
        current_gpus=_gpu_row_list(validated.current),
        requested_gpus=_gpu_row_list(validated.requested),
        commit=False,
    )
    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=vmid,
        action="spec_change_request",
        details=f"Requested gpu change: {_gpu_change_text(validated)}",
        commit=False,
    )
    session.commit()
    logger.info("User %s created GPU change request for VMID %s", user.email, vmid)
    return _to_public(
        db_request,
        session=session,
        viewer_is_admin=is_admin(user),
        resource_name=resource_info.get("name"),
        current_node=str(resource_info["node"]),
    )


# ---------------------------------------------------------------------------
# 查詢
# ---------------------------------------------------------------------------


def list_by_user(
    *, session: Session, user_id: uuid.UUID, skip: int = 0, limit: int = 100
) -> SpecChangeRequestsPublic:
    requests, count = spec_request_repo.get_spec_change_requests_by_user(
        session=session, user_id=user_id, skip=skip, limit=limit
    )
    viewer = session.get(User, user_id)
    return SpecChangeRequestsPublic(
        data=_to_public_list(
            requests,
            session=session,
            viewer_is_admin=is_admin(viewer) if viewer is not None else False,
        ),
        count=count,
    )


def list_all(
    *,
    session: Session,
    skip: int = 0,
    limit: int = 100,
    status: SpecChangeRequestStatus | None = None,
    vmid: int | None = None,
) -> SpecChangeRequestsPublic:
    requests, count = spec_request_repo.get_all_spec_change_requests(
        session=session, skip=skip, limit=limit, status=status, vmid=vmid
    )
    # This service is called by the admin-only list route.
    return SpecChangeRequestsPublic(
        data=_to_public_list(requests, session=session, viewer_is_admin=True),
        count=count,
    )


# ---------------------------------------------------------------------------
# 審核
# ---------------------------------------------------------------------------


def _refresh_current_specs(
    session: Session,
    db_request: Any,
    *,
    resource_info: dict[str, Any] | None = None,
    strict: bool,
) -> Any:
    """用 Proxmox 實際生效的值覆寫「目前規格」快照。

    建立到審核／套用之間管理員可能直接改過規格，用舊快照算出來的配額增量
    與磁碟增量都會錯。``strict=False`` 時 Proxmox 暫時連不上就沿用快照
    （比照 quota fail-open）；找不到機器一律視為錯誤。
    """
    try:
        info = resource_info or proxmox_service.find_resource(db_request.vmid)
        specs = proxmox_service.get_current_specs(
            info["node"], db_request.vmid, _rtype(info)
        )
    except NotFoundError:
        raise BadRequestError(
            t("spec_change.resource_not_in_proxmox", vmid=db_request.vmid)
        )
    except Exception:
        if strict:
            raise
        logger.warning(
            "Failed to refresh current specs for VMID %s; keeping snapshot",
            db_request.vmid,
            exc_info=True,
        )
        return db_request
    return spec_request_repo.update_spec_change_current_specs(
        session=session,
        request_id=db_request.id,
        current_cpu=specs["cpu"],
        current_memory=specs["memory"],
        current_disk=specs["disk"],
        commit=False,
    )


def _check_quota_delta(session: Session, db_request: Any) -> None:
    # 這張單自己已經算在「尚未套用的規格調整」預約裡，先扣掉再用它的增量檢查，
    # 否則同一張單會被算兩次
    delta_cores, delta_memory_mb, delta_disk_gb = quota_service.spec_change_delta(
        db_request
    )
    quota_service.check_quota(
        session,
        db_request.user_id,
        delta_cores=delta_cores,
        delta_memory_mb=delta_memory_mb,
        delta_disk_gb=delta_disk_gb,
        exclude_spec_request_id=db_request.id,
    )


def _disk_storage(node: str, vmid: int, resource_type: ResourceType) -> str | None:
    """機器主磁碟所在的儲存區名稱（``local-lvm:vm-100-disk-0,size=32G`` → local-lvm）。

    resize 只會擴主磁碟（VM 的開機磁碟／LXC 的 rootfs，見
    ``_apply_spec_changes``），所以只看那一顆。
    """
    config = proxmox_service.get_config(node, vmid, resource_type, current=True)
    disk = proxmox_service.main_disk(config, resource_type)
    value = disk[1] if disk else ""
    storage = value.split(",", 1)[0].split(":", 1)[0].strip()
    return storage or None


def _node_capacity_issues(
    session: Session,
    db_request: Any,
    *,
    node: str,
    resource_type: ResourceType,
    cores: int,
    memory_mb: int,
    disk_gb: int,
) -> list[str]:
    """整段檢查包在 ``cluster_state_scope`` 裡：節點容量與帳本（
    ``approved_spec_change_machines``）各抓一次叢集快照時重用同一份，
    不跨檢查共用。
    """
    with placement_support.cluster_state_scope():
        return _node_capacity_issues_inner(
            session,
            db_request,
            node=node,
            resource_type=resource_type,
            cores=cores,
            memory_mb=memory_mb,
            disk_gb=disk_gb,
        )


def _node_capacity_issues_inner(
    session: Session,
    db_request: Any,
    *,
    node: str,
    resource_type: ResourceType,
    cores: int,
    memory_mb: int,
    disk_gb: int,
) -> list[str]:
    nodes, resources = placement_support.load_cluster_state()
    cpu_ratio, disk_ratio = placement_service.get_overcommit_ratios(session)
    capacities = placement_support.build_live_node_capacities(
        nodes=nodes,
        resources=resources,
        cpu_overcommit_ratio=cpu_ratio,
        disk_overcommit_ratio=disk_ratio,
        memory_overcommit_ratio=placement_service.get_memory_overcommit_ratio(session),
    )
    now = datetime.now(timezone.utc)
    # 調整後的規格會一直留在機器上，任何還沒到期的已核准申請都可能同時存在
    ledger = [
        *pending_capacity.class_reservation_machines(session, active_at=now),
        *pending_capacity.unbuilt_request_machines(session, now=now),
        *pending_capacity.approved_spec_change_machines(
            session, exclude_request_id=db_request.id
        ),
        *pending_capacity.approved_gpu_change_machines(
            session, exclude_request_id=db_request.id
        ),
    ]
    pending_capacity.subtract_from_capacities(capacities, ledger)
    capacity = next((item for item in capacities if item.node == node), None)
    if capacity is None or capacity.status != "online":
        return [t("spec_change.node_unavailable", node=node)]

    issues: list[str] = []
    if cores and capacity.allocatable_cpu_cores < cores:
        issues.append(
            t(
                "spec_change.node_cpu_insufficient",
                node=node,
                required=cores,
                available=f"{capacity.allocatable_cpu_cores:.1f}",
            )
        )
    if memory_mb and capacity.allocatable_memory_bytes < memory_mb * MIB:
        issues.append(
            t(
                "spec_change.node_ram_insufficient",
                node=node,
                required=f"{memory_mb * MIB / GIB:.1f}",
                available=f"{capacity.allocatable_memory_bytes / GIB:.1f}",
            )
        )
    if disk_gb:
        storage = _disk_storage(node, db_request.vmid, resource_type)
        room = (
            pending_capacity.storage_room_gb(
                session,
                node=node,
                storage=storage,
                machines=ledger,
                disk_overcommit_ratio=disk_ratio,
                tuning=placement_service.get_placement_tuning(session=session),
            )
            if storage
            else None
        )
        if room is not None and room + 1e-9 < disk_gb:
            issues.append(
                t(
                    "spec_change.node_storage_insufficient",
                    node=node,
                    storage=storage,
                    required=disk_gb,
                    available=f"{room:.1f}",
                )
            )
    return issues


def _check_node_capacity(
    session: Session,
    db_request: Any,
    *,
    resource_info: dict[str, Any] | None = None,
) -> None:
    """機器所在的節點放不放得下這次「增加的部分」；放不下就擋。

    只看增量（與配額同一套 ``spec_change_delta``）：機器現有的規格已經在 PVE 的
    已分配量裡。調小或只延期不需要檢查。PVE 查不到容量時擋下而不是放行
    —— 核准後才發現放不下，就是這個檢查要防的事；套用時也會再檢查一次。
    """
    cores, memory_mb, disk_gb = quota_service.spec_change_delta(db_request)
    if not (cores or memory_mb or disk_gb):
        return
    try:
        info = resource_info or proxmox_service.find_resource(db_request.vmid)
        issues = _node_capacity_issues(
            session,
            db_request,
            node=str(info["node"]),
            resource_type=_rtype(info),
            cores=cores,
            memory_mb=memory_mb,
            disk_gb=disk_gb,
        )
    except NotFoundError:
        raise BadRequestError(
            t("spec_change.resource_not_in_proxmox", vmid=db_request.vmid)
        )
    except Exception:
        logger.exception(
            "Failed to check node capacity for spec change request %s", db_request.id
        )
        raise BadRequestError(t("spec_change.capacity_check_failed")) from None
    if issues:
        raise BadRequestError("；".join(issues))


def review(
    *,
    session: Session,
    request_id: uuid.UUID,
    review_data: SpecChangeRequestReview,
    reviewer: Any,
) -> SpecChangeRequestPublic:
    if review_data.status == SpecChangeRequestStatus.approved:
        # 容量檢查到核准寫入之間不讓別的分配插隊；要在鎖申請單列之前拿
        # （見 pending_capacity.lock_allocation）
        pending_capacity.lock_allocation(session)
    db_request = spec_request_repo.get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise NotFoundError(t("spec_change.not_found"))
    if db_request.status != SpecChangeRequestStatus.pending:
        raise BadRequestError(
            t("spec_change.already_reviewed", status=_describe_status(db_request))
        )
    # schema 已擋非 approved/rejected，這裡是最後防線：以前送 pending 會走進
    # 駁回分支，狀態寫回待審卻蓋上審核人與「Rejected」稽核。
    if review_data.status not in (
        SpecChangeRequestStatus.approved,
        SpecChangeRequestStatus.rejected,
    ):
        raise BadRequestError(t("spec_change.decision_only"))

    # 顯卡調整核准時才有：稽核用的節點變更說明、機器現在所在的節點
    gpu_note: str | None = None
    current_node: str | None = None
    try:
        if review_data.status == SpecChangeRequestStatus.approved:
            # resource_vmid 隨資源刪除 SET NULL；VMID 會被新機器回收，
            # 不能拿 vmid 直接去 Proxmox 找（會改到別人的機器）。
            if db_request.resource_vmid is None:
                raise BadRequestError(t("spec_change.resource_gone_review"))
            # 機器在資源回收桶裡：申請留著（還原後照樣能審），但現在不能核准
            if resource_repo.is_resource_trashed(
                session=session, vmid=db_request.resource_vmid
            ):
                raise BadRequestError(t("spec_change.resource_in_recycle_bin"))
            # A class retry may have reassigned the VM after this request was
            # created.  Never approve an individual spec change for a VM whose
            # specification is now fixed by its class environment.
            _reject_fixed_spec_resource(
                session=session, vmid=db_request.resource_vmid
            )
            is_expiry = (
                getattr(db_request, "change_type", None) == SpecChangeType.expiry
            )
            if is_expiry and (
                db_request.requested_cpu is not None
                or db_request.requested_memory is not None
                or db_request.requested_disk is not None
            ):
                # 延期核准只改到期日、不寫規格；夾帶規格的舊單不能核准成「已套用」
                raise BadRequestError(t("spec_change.expiry_with_spec_fields"))
            if _is_gpu(db_request):
                gpu_note, current_node = _review_gpu_approval(session, db_request)
            elif not is_expiry:
                db_request = _refresh_current_specs(session, db_request, strict=False)
                _ensure_disk_current_known(
                    requested_disk=db_request.requested_disk,
                    current_disk=db_request.current_disk,
                    vmid=db_request.vmid,
                )
                _check_quota_delta(session, db_request)
                _check_node_capacity(session, db_request)
            db_request = spec_request_repo.update_spec_change_request_status(
                session=session,
                request_id=request_id,
                status=review_data.status,
                reviewer_id=reviewer.id,
                review_comment=review_data.review_comment,
                commit=False,
            )
            if is_expiry:
                # 延期不需要動機器，核准當下就寫回到期日
                _apply_expiry_extension(session, db_request, review_data.timezone)
            audit_service.log_action(
                session=session,
                user_id=reviewer.id,
                vmid=db_request.vmid,
                action="spec_change_request",
                details=(
                    f"Approved spec change request {request_id} "
                    f"({', '.join(_describe_changes(db_request))}); "
                    + ("applied immediately" if is_expiry else "awaiting requester to apply")
                    + (f"; {gpu_note}" if gpu_note else "")
                ),
                commit=False,
            )
            logger.info(
                "Admin %s approved spec change request %s (awaiting apply)",
                reviewer.email,
                request_id,
            )
        else:
            db_request = spec_request_repo.update_spec_change_request_status(
                session=session,
                request_id=request_id,
                status=review_data.status,
                reviewer_id=reviewer.id,
                review_comment=review_data.review_comment,
                commit=False,
            )
            audit_service.log_action(
                session=session,
                user_id=reviewer.id,
                vmid=db_request.vmid,
                action="spec_change_request",
                details=(
                    f"Rejected spec change request {request_id}: "
                    f"{review_data.review_comment or 'No comment'}"
                ),
                commit=False,
            )
            logger.info(
                f"Admin {reviewer.email} rejected spec change request {request_id}"
            )

        session.commit()
    except Exception:
        session.rollback()
        raise

    refreshed = spec_request_repo.get_spec_change_request_by_id(
        session=session, request_id=db_request.id
    )
    return _to_public(
        refreshed, session=session, viewer_is_admin=True, current_node=current_node
    )


def _requested_gpu_specs(request: Any) -> list[GpuSpec]:
    return [
        GpuSpec(mapping_id, profile)
        for mapping_id, profile in spec_request_repo.gpu_rows(
            request, SpecChangeGpuSide.requested
        )
    ]


def _store_gpu_validation(
    session: Session, request_id: uuid.UUID, validated: ValidatedGpuChange
) -> None:
    """把「目前」與要搬去的節點改成最新檢查的結果（不 commit；呼叫端已拿
    ``lock_allocation``，這兩個寫入會鎖申請單列）。"""
    spec_request_repo.replace_spec_change_gpus(
        session=session,
        request_id=request_id,
        side=SpecChangeGpuSide.current,
        gpus=_gpu_row_list(validated.current),
        commit=False,
    )
    spec_request_repo.set_spec_change_target_node(
        session=session,
        request_id=request_id,
        target_node=validated.target_node,
        commit=False,
    )
    spec_request_repo.set_spec_change_target_storage(
        session=session,
        request_id=request_id,
        target_storage=getattr(validated, "target_storage", None),
        commit=False,
    )


def _review_gpu_approval(session: Session, db_request: Any) -> tuple[str | None, str]:
    """核准顯卡調整：用機器現況再檢查一次（這張自己的預留不算），改寫「目前」
    與要搬去的節點。回傳（節點變了時給稽核的說明, 機器現在所在的節點）。"""
    try:
        resource_info = proxmox_service.find_resource(db_request.vmid)
        gpu_move_check.backfill_gpu_move_storage_requests(
            session, exclude_request_id=db_request.id
        )
    except NotFoundError:
        raise BadRequestError(
            t("spec_change.resource_not_in_proxmox", vmid=db_request.vmid)
        ) from None
    validated = gpu_change_planner.validate_gpu_change(
        session,
        vmid=db_request.vmid,
        resource_info=resource_info,
        requested=_requested_gpu_specs(db_request),
        enforce_single=False,
        exclude_request_id=db_request.id,
    )
    previous = db_request.target_node
    _store_gpu_validation(session, db_request.id, validated)
    note = None
    if previous != validated.target_node:
        note = (
            f"target node changed {previous or 'none'} -> "
            f"{validated.target_node or 'none'}"
        )
    return note, str(resource_info["node"])


# ---------------------------------------------------------------------------
# 撤銷
# ---------------------------------------------------------------------------


def _gpu_apply_in_flight(session: Session, request: Any) -> bool:
    """依資料庫判斷這張顯卡調整是否還在套用中（和 ``gpu_change_guard`` 用同一支
    查詢 ``gpu_change_guard.applying_request``，鎖定期同一套規則）。

    ``background_tasks.is_active`` 只看得到本行程；後端重啟或多副本時，PVE 上
    可能還在搬移。這時撤銷會讓 ``gpu_change_guard`` 的互斥提早失效，所以不准。
    失敗（``apply_error`` 有值）或超過鎖定時間的照舊可以撤銷；機器已刪除
    （``resource_vmid`` 是 NULL）的申請不算在任何機器頭上。
    """
    if not _is_gpu(request):
        return False
    applying = gpu_change_guard.applying_request(session, request.vmid)
    return applying is not None and applying.id == request.id


def _apply_in_flight(session: Session, request: Any) -> bool:
    """Whether any spec-change apply still owns the right to change the VM."""
    if _is_gpu(request):
        return _gpu_apply_in_flight(session, request)
    # CPU/memory/disk applies used to be cancellable based only on the local
    # background-task registry.  The database timestamp is the shared evidence
    # after a restart or in another worker, so use the same lock period here.
    return _apply_recently_started(request)


def _action_flags(
    request: Any, session: Session | None, *, viewer_is_admin: bool = False
) -> tuple[bool, bool]:
    """Return state eligibility for apply/cancel, including shared DB locks.

    ``interrupted`` only means that this process has no local task.  A database
    apply timestamp or GPU guard can still be valid in another worker, so the
    public response must not offer actions that the endpoints will reject.
    The direct-change admin-only rule is included; all other authorization is
    still enforced by the apply/cancel endpoints.  Without a session, an
    in-flight GPU request is treated as busy because its shared guard is unknown.
    """
    local_active = background_tasks.is_active(_apply_task_id(request.id))
    recently_started = _apply_recently_started(request)
    gpu_in_flight = False
    if (
        request.status == SpecChangeRequestStatus.approved
        and _is_gpu(request)
        and request.apply_started_at is not None
        and request.applied_at is None
        and not request.apply_error
    ):
        # Without a session we cannot inspect the shared GPU guard.  Treat an
        # in-flight request as busy rather than offering an unsafe retry.
        gpu_in_flight = session is None or _gpu_apply_in_flight(session, request)

    approved_unapplied = (
        request.status == SpecChangeRequestStatus.approved
        and request.applied_at is None
    )
    can_apply = approved_unapplied and not (
        local_active or recently_started or gpu_in_flight
    )
    cancel_in_flight = local_active or (
        gpu_in_flight if _is_gpu(request) else recently_started
    )
    can_cancel = request.status == SpecChangeRequestStatus.pending or (
        approved_unapplied and not cancel_in_flight
    )
    if getattr(request, "direct", False) and not viewer_is_admin:
        can_cancel = False
    return can_apply, can_cancel


def _leased_cancel(func: Callable[P, R]) -> Callable[P, R]:
    @wraps(func)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        options: dict[str, Any] = dict(kwargs)
        session = options["session"]
        request_id = options["request_id"]
        # The request row is needed for the VMID, but taking it with FOR UPDATE
        # before the lease could deadlock with a background apply.  The service
        # reads it once without the lock, then rechecks it under the lease below.
        request = spec_request_repo.get_spec_change_request_by_id(
            session=session, request_id=request_id
        )
        if request is None:
            return func(*args, **kwargs)
        # resource_vmid is nulled when the original resource is deleted.  In
        # that case there is no live VM to fence; taking request.vmid could
        # incorrectly block or take a lease on a newer VM that reused the ID.
        lease_vmid = request.resource_vmid
        if lease_vmid is None:
            return func(*args, **kwargs)
        try:
            with operation_lease_service.lease(
                session,
                lease_vmid,
                "cancel",
                ttl_seconds=operation_lease_service.DEFAULT_TTL_SECONDS,
            ):
                return func(*args, **kwargs)
        except Exception:
            # Release any row lock/transaction left by a rejected cancellation.
            session.rollback()
            raise

    return wrapped


@_leased_cancel
def cancel(
    *, session: Session, request_id: uuid.UUID, user: Any
) -> SpecChangeRequestPublic:
    """申請人（或管理員）撤銷：待審核、或已核准但尚未套用的申請。"""
    db_request = spec_request_repo.get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise NotFoundError(t("spec_change.not_found"))
    _require_manage(
        session=session, user=user, db_request=db_request,
        detail=t("spec_change.cancel_forbidden"),
    )
    # 管理員直接調整的申請掛在機器擁有者名下（擁有者可以重新套用），但撤銷只留給管理員
    if db_request.direct and not is_admin(user):
        raise PermissionDeniedError(t("gpu_change.direct_cancel_admin_only"))

    if (
        db_request.status == SpecChangeRequestStatus.approved
        and db_request.applied_at is None
    ):
        if background_tasks.is_active(
            _apply_task_id(db_request.id)
        ) or _apply_in_flight(session, db_request):
            raise ConflictError(t("spec_change.cancel_in_progress"))
    elif db_request.status != SpecChangeRequestStatus.pending:
        raise BadRequestError(
            t("spec_change.cannot_cancel_status", status=_describe_status(db_request))
        )

    by_requester = db_request.user_id == user.id
    comment = "Cancelled by requester" if by_requester else "Cancelled by admin"
    now = datetime.now(timezone.utc)
    # Do not use update_spec_change_request_status here: it is for review
    # decisions and would overwrite the original reviewer.  Keep the legacy
    # review_comment marker for older clients, but record cancellation separately.
    db_request.status = SpecChangeRequestStatus.cancelled
    # 取消後不再重試套用，待開機標記也一併清掉。
    db_request.apply_restart_pending = False
    db_request.review_comment = comment
    db_request.cancelled_by_id = user.id
    db_request.cancelled_at = now
    db_request.cancel_comment = comment
    session.add(db_request)
    session.flush()
    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=db_request.vmid,
        action="spec_change_request",
        details=f"Cancelled spec change request {request_id}",
        commit=False,
    )
    session.commit()

    refreshed = spec_request_repo.get_spec_change_request_by_id(
        session=session, request_id=db_request.id
    )
    # 比照清單：用 resource_vmid 查機器名稱與節點（機器已刪時 resource_vmid
    # 是 None，不查，避免拿 vmid 把新機器的名稱填進舊申請）。
    resource_name: str | None = None
    current_node: str | None = None
    if getattr(refreshed, "resource_vmid", None) is not None:
        name, node = _resource_index().get(
            refreshed.resource_vmid, ("", None)
        )
        resource_name = name or None
        current_node = node
    return _to_public(
        refreshed,
        session=session,
        viewer_is_admin=is_admin(user),
        resource_name=resource_name,
        current_node=current_node,
    )


# ---------------------------------------------------------------------------
# 套用（申請人觸發，背景執行）
# ---------------------------------------------------------------------------


def _require_manage(
    *, session: Session, user: Any, db_request: Any, detail: str
) -> None:
    """套用／撤銷都看「現在」誰管這台機器，不是誰送的單。

    申請送出後機器可能已轉移給別人（或改掛到別的班級）；只比對
    ``db_request.user_id`` 會讓前擁有者還能對別人的機器動手。機器已經不在
    DB（resource_vmid 為 None）時沒有擁有者可查，退回原本的申請人／管理員
    判斷，否則申請人連撤銷自己的殘單都做不到。
    """
    if db_request.resource_vmid is None:
        require_resource_access(user, db_request.user_id, detail=detail)
        return
    require_resource_management(session=session, user=user, vmid=db_request.vmid)


def needs_power_cycle(resource_type: str, was_running: bool, request: Any) -> bool:
    """執行中的 QEMU 改 cores/memory 只會進 pending，必須關機再開才生效。

    LXC 的 cores/memory 是 cgroup 限制、線上即生效；磁碟 resize 兩種類型
    都可線上進行。只有真的需要時才打斷使用者。
    """
    if resource_type != "qemu" or not was_running:
        return False
    return request.requested_cpu is not None or request.requested_memory is not None


def apply(
    *, session: Session, request_id: uuid.UUID, user: Any
) -> SpecChangeApplyAccepted:
    # 套用才是真正消耗容量的時點：檢查到 commit 之間不讓別的分配插隊，
    # 且要在鎖申請單列之前拿（見 pending_capacity.lock_allocation）
    pending_capacity.lock_allocation(session)
    db_request = spec_request_repo.get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise NotFoundError(t("spec_change.not_found"))
    _require_manage(
        session=session, user=user, db_request=db_request,
        detail=t("spec_change.apply_forbidden"),
    )
    if db_request.status != SpecChangeRequestStatus.approved:
        raise BadRequestError(
            t(
                "spec_change.apply_requires_approved",
                status=_describe_status(db_request),
            )
        )
    if db_request.applied_at is not None:
        raise BadRequestError(t("spec_change.already_applied"))
    if db_request.resource_vmid is None:
        raise BadRequestError(t("spec_change.resource_gone_apply"))
    # Recheck at the execution boundary, not only when the request was created.
    _reject_fixed_spec_resource(session=session, vmid=db_request.resource_vmid)
    # 因疑似挖礦被扣住的機器只有管理員能套用。套用不會讓暫停中的 VM 恢復執行（PVE
    # 不接受對它關機），擋在這裡是讓擁有者直接看到要等管理員審核，也不改動管理員
    # 還沒看過的設定；所以只放大磁碟、線上調整 LXC 也一樣擋
    mining_guard.ensure_start_allowed(
        session, db_request.resource_vmid, actor_id=user.id
    )
    task_id = _apply_task_id(db_request.id)
    if background_tasks.is_active(task_id):
        raise ConflictError(t("spec_change.apply_in_progress"))
    # is_active 只看本行程：服務重啟或多開 worker 時，DB 上的 apply_started_at
    # 才是唯一的共用證據。鎖定期內不讓第二次套用進來（磁碟 resize 是增量，
    # 重跑會把磁碟擴成兩倍）；失敗（apply_error 有值）則不受限，可直接重試。
    if _apply_recently_started(db_request):
        raise ConflictError(_apply_recently_started_message(db_request))

    # 每次套用都重新定位機器（顯卡調整上一次可能已經搬到別的節點）
    resource_info = proxmox_service.find_resource(db_request.vmid)
    if _is_gpu(db_request):
        _prepare_gpu_apply(session, db_request, resource_info)
    else:
        db_request = _refresh_current_specs(
            session, db_request, resource_info=resource_info, strict=True
        )
        _ensure_disk_current_known(
            requested_disk=db_request.requested_disk,
            current_disk=db_request.current_disk,
            vmid=db_request.vmid,
        )
        # 核准到套用之間使用者可能又拿到新機器，套用才是真正消耗資源的時點
        _check_quota_delta(session, db_request)
        # 節點容量同理：核准後到現在，同一台節點可能又被分出去
        _check_node_capacity(session, db_request, resource_info=resource_info)

    db_request = spec_request_repo.mark_spec_change_apply_started(
        session=session, request_id=db_request.id, commit=False
    )
    audit_service.log_action(
        session=session,
        user_id=user.id,
        vmid=db_request.vmid,
        action="spec_change_apply",
        details=(
            f"Started applying spec change request {request_id}: "
            f"{', '.join(_describe_changes(db_request))}"
        ),
        commit=False,
    )
    session.commit()

    submitted = background_tasks.submit_sync(
        _run_apply,
        db_request.id,
        _snapshot(db_request),
        dict(resource_info),
        user.id,
        name=f"spec-apply:{db_request.vmid}",
        task_id=task_id,
    )
    if not submitted:
        spec_request_repo.mark_spec_change_apply_failed(
            session=session,
            request_id=db_request.id,
            error=t("spec_change.runner_unavailable"),
        )
        raise AppError(status_code=503, message=t("spec_change.runner_unavailable"))

    refreshed = spec_request_repo.get_spec_change_request_by_id(
        session=session, request_id=db_request.id
    )
    return SpecChangeApplyAccepted(
        message=t("spec_change.apply_accepted"),
        task_id=submitted,
        request=_to_public(
            refreshed,
            session=session,
            viewer_is_admin=is_admin(user),
            resource_name=resource_info.get("name"),
            current_node=str(resource_info["node"]),
        ),
    )


def _prepare_gpu_apply(
    session: Session, db_request: Any, resource_info: dict[str, Any]
) -> None:
    """顯卡調整開始套用前的檢查，並把「目前」與要搬去的節點改成最新的。

    呼叫端已拿 ``lock_allocation``。這裡再拿重置／備份／還原入列共用的那把每台
    機器的交易鎖，所以「重置入列」和「開始套用顯卡調整」不會同時通過彼此的檢查；
    從拿鎖到呼叫端標記開始套用的那次 commit 之間不可以 commit（會放掉交易鎖）。
    被擋下時先 rollback 放掉鎖再拋錯。

    現況已經等於申請時不擋（``allow_no_change``）：上一次可能已經套用、只是讀回
    失敗，重試交給 runner，它不會再動設定、直接回報成功。
    """
    vmid = db_request.vmid
    try:
        reset_service._lock_reset_enqueue(session, vmid)
        gpu_move_check.backfill_gpu_move_storage_requests(
            session, exclude_request_id=db_request.id
        )
        # 同一台另一張顯卡調整還在套用中（這張自己在鎖定期內的，呼叫端已用
        # _apply_recently_started 擋下；失敗或逾時的不算套用中，可以重按套用）
        gpu_change_guard.ensure_not_applying(session, vmid, rollback=True)
        if gpu_move_check.machine_busy(session, vmid):
            raise ConflictError(t("gpu_change.machine_busy"))
        config = proxmox_service.get_config(
            str(resource_info["node"]), vmid, _rtype(resource_info)
        )
        lock = config.get("lock")
        if lock:
            raise ConflictError(t("gpu_change.pve_locked", lock=lock))
        validated = gpu_change_planner.validate_gpu_change(
            session,
            vmid=vmid,
            resource_info=resource_info,
            requested=_requested_gpu_specs(db_request),
            enforce_single=False,
            exclude_request_id=db_request.id,
            allow_no_change=True,
        )
        _store_gpu_validation(session, db_request.id, validated)
    except Exception:
        session.rollback()
        raise


def _snapshot(db_request: Any) -> SimpleNamespace:
    """背景執行緒不共用 request 的 session，先把要用的欄位抄成普通物件。"""
    is_gpu = _is_gpu(db_request)
    return SimpleNamespace(
        id=db_request.id,
        vmid=db_request.vmid,
        apply_started_at=db_request.apply_started_at,
        change_type=getattr(db_request, "change_type", None),
        current_cpu=db_request.current_cpu,
        current_memory=db_request.current_memory,
        current_disk=db_request.current_disk,
        requested_cpu=db_request.requested_cpu,
        requested_memory=db_request.requested_memory,
        requested_disk=db_request.requested_disk,
        target_node=getattr(db_request, "target_node", None),
        target_storage=getattr(db_request, "target_storage", None),
        apply_restart_pending=getattr(db_request, "apply_restart_pending", False),
        requested_gpus=_requested_gpu_specs(db_request) if is_gpu else [],
    )


def _poll_until_stopped(
    node: str, vmid: int, resource_type: ResourceType, timeout: float
) -> tuple[bool, Exception | None]:
    """輪詢到 stopped；回傳（是否停下，最後一次狀態查詢的例外）。

    單次狀態查詢失敗只記 WARNING 並繼續輪詢（刻意容忍短暫失敗），不能當成已
    停止；最後一次例外留給呼叫端在逾時時區分「真的還在執行」與「查不到狀態」。
    """
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        time.sleep(_POLL_INTERVAL_SECONDS)
        try:
            status = proxmox_service.get_status(node, vmid, resource_type)
        except Exception as exc:
            last_error = exc
            logger.warning(
                "Status poll failed for %s %s while waiting for stop: %s",
                resource_type,
                vmid,
                exc,
            )
            continue
        # 查詢成功代表狀態端點已回應：即使還在執行，也要清掉先前的例外，
        # 讓回傳值只反映最後一次查詢，而不是等待期間發生過的任何一次失敗。
        last_error = None
        if str(status.get("status") or "").lower() == "stopped":
            return True, None
    return False, last_error


def _wait_until_stopped(
    node: str, vmid: int, resource_type: ResourceType, timeout: float
) -> bool:
    stopped, _last_error = _poll_until_stopped(
        node, vmid, resource_type, timeout
    )
    return stopped


def _assert_apply_lease(vmid: int) -> None:
    """Require a live resource and renew its lease before another PVE write."""
    with _open_session() as session:
        operation_lease_service.ensure_current_owner(session, vmid)
        ensure_not_in_recycle_bin(session=session, vmid=vmid)


def _ensure_not_paused(vmid: int, status: dict[str, Any]) -> None:
    """要關機才能套用時，暫停中的 VM 先擋下並說明該怎麼做。

    它的 ``status`` 仍是 ``running``，照一般流程會送出關機，被 PVE 當場拒絕，申請單上
    只留下一句 PVE 的英文原文。反挖礦暫停的 VM 就是這種狀態。
    """
    if status.get("qmpstatus") in PAUSED_QMP_STATES:
        raise ConflictError(t("spec_change.machine_paused", vmid=vmid))


def _ensure_stopped(node: str, vmid: int, resource_type: ResourceType) -> None:
    """優雅關機，逾時強制斷電；仍停不下來就放棄（不能在開機狀態下改 QEMU 規格）。

    套用在租約內執行時 ``control("shutdown")`` 會等 PVE 關機任務結束：客體不理
    ACPI 時任務以非 OK 結束（``PveTaskFailedError``，任務已確定結束），要先查一次
    狀態、還沒停就走強制 ``stop``；任務等待逾時（``TimeoutError``，任務可能還在
    跑）則只再等它停下，不送強制 ``stop``。其他例外照舊往上拋。
    """
    _assert_apply_lease(vmid)
    try:
        proxmox_service.control(node, vmid, resource_type, "shutdown")
    except PveTaskFailedError as exc:
        logger.warning(
            "Graceful shutdown task of %s %s ended with failure (%s); "
            "checking status before forcing stop",
            resource_type,
            vmid,
            exc,
        )
    except TimeoutError as exc:
        logger.warning(
            "Graceful shutdown of %s %s timed out while waiting for the task "
            "(%s); waiting for it to stop",
            resource_type,
            vmid,
            exc,
        )
        stopped, _last_error = _poll_until_stopped(
            node, vmid, resource_type, SHUTDOWN_TIMEOUT_SECONDS
        )
        if stopped:
            if operation_lease_service.has_unresolved_tasks():
                # 任務逾時仍可能在 PVE 上執行，租約內的後續寫入都會被擋下；
                # 直接回傳會讓套用誤報成功。說明原因並保留待開機標記，
                # 等任務結束後重試時機器會自動開回來。
                raise ProxmoxError(
                    t("spec_change.shutdown_task_unresolved", vmid=vmid)
                ) from exc
            return
        logger.error(
            "Graceful shutdown task of %s %s still running after wait: %s",
            resource_type,
            vmid,
            exc,
        )
        raise ProxmoxError(t("spec_change.stop_timeout", vmid=vmid)) from exc
    stopped, last_error = _poll_until_stopped(
        node, vmid, resource_type, SHUTDOWN_TIMEOUT_SECONDS
    )
    if stopped:
        return
    if last_error is not None:
        logger.error(
            "Status checks kept failing while waiting for %s %s to stop: %s",
            resource_type,
            vmid,
            last_error,
        )
    logger.warning(
        "Graceful shutdown of %s %s timed out; forcing stop", resource_type, vmid
    )
    _assert_apply_lease(vmid)
    proxmox_service.control(node, vmid, resource_type, "stop")
    stopped, last_error = _poll_until_stopped(
        node, vmid, resource_type, STOP_TIMEOUT_SECONDS
    )
    if stopped:
        return
    if last_error is not None:
        logger.error(
            "Status checks kept failing after forcing %s %s to stop: %s",
            resource_type,
            vmid,
            last_error,
        )
        raise ProxmoxError(
            t(
                "spec_change.stop_status_unknown",
                vmid=vmid,
                error=_unexpected_error_text(last_error),
            )
        )
    raise ProxmoxError(t("spec_change.stop_timeout", vmid=vmid))


def _get_apply_resource(session: Session, vmid: int) -> Resource:
    """Return a live, non-trashed resource or fail before any PVE call."""
    ensure_not_in_recycle_bin(session=session, vmid=vmid)
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise BadRequestError(t("spec_change.resource_gone_apply"))
    return resource


def _get_apply_result_resource(
    session: Session, vmid: int, *, gpu: bool
) -> Resource:
    """Read a result resource without authorizing any further PVE write.

    A GPU apply may already have touched PVE before its resource was trashed.
    Only this result-only path reads that trashed row; background prechecks use
    ``_get_apply_resource`` and therefore fail closed.
    """
    if not gpu:
        return _get_apply_resource(session, vmid)
    resource = resource_repo.get_resource_with_trashed(session=session, vmid=vmid)
    if resource is None:
        raise BadRequestError(t("spec_change.resource_gone_apply"))
    return resource


def _check_apply_actor(
    session: Session,
    current: Any,
    resource: Resource,
    actor_id: uuid.UUID,
    *,
    allow_trashed_gpu: bool = False,
) -> None:
    """Authorize the actor without assuming the requester owns the VM.

    Administrator-created requests have ``current.user_id`` set to the admin,
    while ordinary requests have the resource owner.  A non-admin requester
    whose VM changed owners is stale; an administrator-created request remains
    completable by either an administrator or the current resource owner.
    """
    if allow_trashed_gpu and resource.trashed_at is not None:
        # Only the result writer may use this compatibility path.  It performs
        # no PVE I/O; background prechecks and write guards reject trash first.
        if resource.user_id != current.user_id:
            creator = session.get(User, current.user_id)
            if creator is None or not is_admin(creator):
                raise PermissionDeniedError(t("spec_change.apply_forbidden"))
        actor = session.get(User, actor_id)
        if actor is None:
            raise PermissionDeniedError(t("spec_change.apply_forbidden"))
        if actor_id != current.user_id and not is_admin(actor):
            # An administrator-created request remains completable by the
            # current resource owner, even when the result is written after
            # that owner moved the machine to the recycle bin.
            current_owner_of_admin_request = (
                resource.user_id != current.user_id and actor_id == resource.user_id
            )
            if not current_owner_of_admin_request:
                raise PermissionDeniedError(t("spec_change.apply_forbidden"))
        return
    if resource.user_id != current.user_id:
        creator = session.get(User, current.user_id)
        if creator is None or not is_admin(creator):
            raise PermissionDeniedError(t("spec_change.apply_forbidden"))
    actor = session.get(User, actor_id)
    if actor is None:
        raise PermissionDeniedError(t("spec_change.apply_forbidden"))
    require_resource_management(session=session, user=actor, vmid=resource.vmid)


def _check_background_apply(request: Any, user_id: uuid.UUID) -> None:
    """Recheck the request immediately before background PVE work starts."""
    with _open_session() as session:
        current = spec_request_repo.get_spec_change_request_by_id(
            session=session, request_id=request.id
        )
        if current is None:
            raise NotFoundError(t("spec_change.not_found"))
        if current.status != SpecChangeRequestStatus.approved:
            raise ConflictError(t("spec_change.apply_in_progress"))
        if current.applied_at is not None:
            # 另一副本已套用完（mark_spec_change_applied 不改 status，
            # 仍是 approved）；舊任務不能再動 PVE。
            raise BadRequestError(t("spec_change.already_applied"))
        expected_started = normalize_datetime(
            getattr(request, "apply_started_at", None)
        )
        current_started = normalize_datetime(current.apply_started_at)
        if expected_started is None or current_started != expected_started:
            # 這次任務排隊時的 apply_started_at 已不是最新一次（重按套用
            # 寫了新的時間）：照舊快照執行會重複套用。
            raise ConflictError(t("spec_change.apply_in_progress"))
        if current.resource_vmid != request.vmid:
            raise BadRequestError(t("spec_change.resource_gone_apply"))
        resource = _get_apply_resource(session, request.vmid)
        _reject_fixed_spec_resource(session=session, vmid=request.vmid)
        _check_apply_actor(session, current, resource, user_id)
        # 按下套用之後機器才被暫停：這裡已在租約內，一般規格與顯卡調整都會經過
        mining_guard.ensure_start_allowed(session, request.vmid, actor_id=user_id)


def _finalize_apply_failure(
    request: Any, user_id: uuid.UUID, exc: Exception
) -> None:
    """Finalize a failed apply without taking the contested VM lease.

    The attempt timestamp prevents a late worker from overwriting a newer
    attempt's result.  Cancellation and an already recorded result are left
    untouched.
    """
    expected_started = normalize_datetime(getattr(request, "apply_started_at", None))
    if expected_started is None:
        return
    with _open_session() as session:
        current = spec_request_repo.get_spec_change_request_by_id(
            session=session, request_id=request.id, for_update=True
        )
        if current is None:
            return
        if (
            current.status != SpecChangeRequestStatus.approved
            or current.applied_at is not None
            or current.apply_error is not None
        ):
            return
        current_started = normalize_datetime(current.apply_started_at)
        if current_started != expected_started:
            return
        error = _unexpected_error_text(exc)
        spec_request_repo.mark_spec_change_apply_failed(
            session=session, request_id=request.id, error=error, commit=False
        )
        audit_service.log_action(
            session=session,
            user_id=user_id,
            vmid=request.vmid,
            action=AuditAction.spec_change_apply,
            details=f"Failed to start spec change request {request.id}: {error}",
            commit=False,
        )
        session.commit()


def _run_apply(
    request_id: uuid.UUID,
    request: Any,
    resource_info: dict[str, Any],
    user_id: uuid.UUID,
) -> None:
    """Serialize the complete background apply, including its result write."""
    vmid = int(request.vmid)
    ttl_seconds = (
        _apply_lock_minutes(request) * 60
        if _is_gpu(request)
        else APPLY_LOCK_MINUTES * 60
    )
    try:
        with _open_session() as session:
            with operation_lease_service.lease(
                session,
                vmid,
                "spec_apply",
                ttl_seconds=ttl_seconds,
            ):
                _assert_apply_lease(vmid)
                _check_background_apply(request, user_id)
                return _run_apply_locked(request_id, request, resource_info, user_id)
    except Exception as exc:
        _finalize_apply_failure(request, user_id, exc)
        raise


def _mark_restart_pending(request_id: uuid.UUID, pending: bool) -> None:
    """把待開機標記寫進申請單並提交（獨立 session）。

    送出關機之前先寫 ``True``，行程中斷後重試時區域變數已不見，仍可由標記
    加目前電源狀態決定結束後要不要開機。寫不進去就往上拋，呼叫端不會送出
    關機。"""
    with _open_session() as session:
        spec_request_repo.set_spec_change_apply_restart_pending(
            session=session, request_id=request_id, pending=pending
        )


def _run_apply_locked(
    request_id: uuid.UUID,
    request: Any,
    resource_info: dict[str, Any],
    user_id: uuid.UUID,
) -> None:
    """背景任務本體：查電源 →（需要時）關機 → 改規格 →（需要時）開機 → 寫回結果。

    透過 ``asyncio.to_thread`` 執行時會帶著申請人請求的 contextvars，
    所以 ``t()`` 產生的錯誤／警告文字會是申請人當時的語言。
    """
    if _is_gpu(request):
        return _run_gpu_apply(request_id, request, resource_info, user_id)
    node = str(resource_info["node"])
    vmid = int(request.vmid)
    resource_type = _rtype(resource_info)

    power_cycle = False
    stopped_by_us = False
    was_running = False
    restart_pending = bool(getattr(request, "apply_restart_pending", False))
    try:
        status = proxmox_service.get_status(node, vmid, resource_type)
        was_running = str(status.get("status") or "").lower() == "running"
        shutdown_needed = needs_power_cycle(resource_type, was_running, request)
        # 上一次套用已把機器關掉、標記還在（中斷或開機失敗）：現在是關的就
        # 不用再關，但套用完要開回來。使用者已把機器開回來時（was_running）
        # 不需再開機；這次沒有關機、也沒有標記時維持原本行為。
        power_cycle = shutdown_needed or (restart_pending and not was_running)
        if shutdown_needed:
            _ensure_not_paused(vmid, status)
            # 送出關機之前先把待開機寫進申請單並提交：行程中斷後重試時
            # 區域變數已不見，靠標記加目前電源狀態決定結束後要不要開機。
            _mark_restart_pending(request_id, True)
            # 先把旗標設起來：_ensure_stopped 送出 shutdown 後才拋錯時
            # （例如狀態查詢持續失敗），失敗路徑仍要嘗試開回來。
            stopped_by_us = True
            _ensure_stopped(node, vmid, resource_type)
        if getattr(request, "requested_disk", None) is not None:
            # 磁碟增量以租約內的 PVE 現況重算，不能用排隊時抄的快照：
            # 另一副本先套用過時，快照還是舊值，重跑會把磁碟多放大一次。
            specs = proxmox_service.get_current_specs(node, vmid, resource_type)
            request.current_disk = specs.get("disk")
        changes = _apply_spec_changes(db_request=request, resource_info=resource_info)
    except Exception as exc:
        logger.error(
            "Failed to apply spec change request %s for VMID %s",
            request_id,
            vmid,
            exc_info=True,
        )
        original_exc = exc
        partial = exc if isinstance(exc, _PartialApplyError) else None
        if partial is not None:
            # 「全部失敗」與「只有磁碟失敗」對使用者是完全不同的處境
            error = t(
                "spec_change.partial_applied_disk_failed",
                applied="; ".join(partial.applied),
                error=_unexpected_error_text(partial.cause),
            )
        else:
            error = _unexpected_error_text(exc)
        # 失敗後要不要開回來：這次把機器關掉，或上一次已關、標記還在且
        # 入口時是關的。入口時已在跑（使用者已開回來）時標記不再需要。
        restart_pending_after: bool | None = None
        if stopped_by_us or (restart_pending and not was_running):
            # 是我們把機器關掉的，套用失敗也要把機器還給使用者；先查狀態，
            # 還在執行（例如 _ensure_stopped 還沒送出 shutdown 就失敗）就不重複開機。
            try:
                current_status = proxmox_service.get_status(
                    node, vmid, resource_type
                )
            except Exception:
                logger.error(
                    "Failed to read the power state of VMID %s on %s; "
                    "starting it anyway",
                    vmid,
                    node,
                    exc_info=True,
                )
                current_status = None
            if current_status is not None and str(
                current_status.get("status") or ""
            ).lower() == "running":
                restart_pending_after = False
            elif operation_lease_service.has_unresolved_tasks():
                # 未解決的 PVE 任務會讓租約擋下開機嘗試；不要接上
                # 「作業正在進行中，請手動開機」的說明，保留待開機標記
                # 給任務結束後的重試，屆時會自動開回來。
                restart_pending_after = True
            else:
                try:
                    _assert_apply_lease(vmid)
                    proxmox_service.control(node, vmid, resource_type, "start")
                    error += t("spec_change.restarted_after_failure")
                    restart_pending_after = False
                except Exception as start_exc:
                    logger.error(
                        "Failed to restart VMID %s on %s after its spec change "
                        "failed",
                        vmid,
                        node,
                        exc_info=True,
                    )
                    error += t(
                        "spec_change.restart_failed_after_failure",
                        error=_unexpected_error_text(start_exc),
                    )
                    # 還沒開回來：標記保留，重試時仍要開機。
                    restart_pending_after = True
        elif restart_pending and was_running:
            restart_pending_after = False
        try:
            _finish_apply(
                request_id,
                user_id,
                vmid,
                error=error,
                partial=partial,
                restart_pending=restart_pending_after,
            )
        except Exception:
            # 結果寫不進去（例如任務逾時留下未解決任務）時保留最初的錯誤，
            # 不要讓後來的租約錯誤蓋掉真正的失敗原因。
            logger.error(
                "Failed to record apply failure for spec change request %s; "
                "preserving the original error",
                request_id,
                exc_info=True,
            )
        raise original_exc

    warning: str | None = None
    if power_cycle:
        try:
            _assert_apply_lease(vmid)
            proxmox_service.control(node, vmid, resource_type, "start")
        except Exception as exc:
            logger.error(
                "Failed to start VMID %s on %s after its spec change",
                vmid,
                node,
                exc_info=True,
            )
            warning = t(
                "spec_change.applied_but_start_failed",
                error=_unexpected_error_text(exc),
            )
    _finish_apply(
        request_id,
        user_id,
        vmid,
        changes=changes,
        warning=warning,
        power_cycled=power_cycle,
    )


def _open_session() -> Session:
    """背景執行緒用的獨立 DB session（測試可替換成自己的 engine）。"""
    from app.core.db import engine

    return Session(engine)


def _check_apply_result(
    session: Session, request_id: uuid.UUID, vmid: int, user_id: uuid.UUID
) -> None:
    """Validate status, current ownership, and lease before writing a result."""
    current = spec_request_repo.get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if current is None:
        raise NotFoundError(t("spec_change.not_found"))
    if current.status != SpecChangeRequestStatus.approved:
        raise ConflictError(t("spec_change.apply_in_progress"))
    if current.resource_vmid != vmid:
        raise BadRequestError(t("spec_change.resource_gone_apply"))
    allow_trashed_gpu = _is_gpu(current)
    resource = _get_apply_result_resource(session, vmid, gpu=allow_trashed_gpu)
    _reject_fixed_spec_resource(session=session, vmid=vmid)
    _check_apply_actor(
        session,
        current,
        resource,
        user_id,
        allow_trashed_gpu=allow_trashed_gpu,
    )
    # 結果寫回只檢查擁有者與期限：PVE 任務等待逾時留下的未解決任務不能擋住
    # 寫回，否則已套用的申請會被記成失敗、原因也被後來的租約錯誤蓋掉。
    operation_lease_service.ensure_current_owner(
        session, vmid, allow_unresolved=True
    )


def _leased_result(func: Callable[P, None]) -> Callable[P, None]:
    """Give direct/internal result writes the same lease protection."""

    @wraps(func)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> None:
        options: dict[str, Any] = dict(kwargs)
        vmid = options.get("vmid", args[2] if len(args) > 2 else None)
        if vmid is None:
            raise ValueError("vmid is required")
        with _open_session() as session:
            if (
                operation_lease_service.current_owner() is not None
                and operation_lease_service.current_lease_vmid() == int(vmid)
            ):
                # 已在套用租約內：只續租、只檢查擁有者與期限。巢狀 lease()
                # 會再檢查未解決任務，任務等待逾時時結果就寫不進去。
                operation_lease_service.ensure_current_owner(
                    session, int(vmid), allow_unresolved=True
                )
                return func(*args, **kwargs)
            with operation_lease_service.lease(
                session,
                int(vmid),
                "spec_apply_result",
                ttl_seconds=operation_lease_service.DEFAULT_TTL_SECONDS,
            ):
                return func(*args, **kwargs)

    return wrapped


@_leased_result
def _finish_apply(
    request_id: uuid.UUID,
    user_id: uuid.UUID,
    vmid: int,
    *,
    changes: list[str] | None = None,
    error: str | None = None,
    warning: str | None = None,
    power_cycled: bool = False,
    partial: _PartialApplyError | None = None,
    restart_pending: bool | None = None,
) -> None:
    """背景任務寫回結果（獨立 session）。結果檢查與 lease 錯誤會往上拋；
    只有結果寫入本身的 DB 錯誤只記 log：規格已在 Proxmox 生效。

    失敗時 ``restart_pending`` 決定待開機標記的寫法：已開回來或確認不該開
    傳 ``False`` 清掉，開機失敗傳 ``True`` 保留給重試；未給時保留現值。
    成功時標記由 ``mark_spec_change_applied`` 清掉。
    """
    if error is None:
        detail = (
            f"Applied spec change request {request_id}: "
            f"{', '.join(changes or [])} (power_cycled={power_cycled})"
        )
        if warning:
            detail += f"; warning: {warning}"
            logger.warning(detail)
        else:
            logger.info(detail)
    else:
        detail = f"Failed to apply spec change request {request_id}: {error}"
        logger.error(detail)

    with _open_session() as session:
        _check_apply_result(session, request_id, vmid, user_id)
        try:
            if error is None:
                spec_request_repo.mark_spec_change_applied(
                    session=session,
                    request_id=request_id,
                    warning=warning,
                    commit=False,
                )
            else:
                if partial is not None:
                    # 已生效的部分寫回「目前規格」快照，重試時才會以真實值
                    # 計算磁碟增量（Proxmox 連不上時尤其重要）。
                    spec_request_repo.update_spec_change_current_specs(
                        session=session,
                        request_id=request_id,
                        current_cpu=partial.actual_cpu,
                        current_memory=partial.actual_memory,
                        current_disk=partial.actual_disk,
                        commit=False,
                    )
                spec_request_repo.mark_spec_change_apply_failed(
                    session=session,
                    request_id=request_id,
                    error=error,
                    restart_pending=restart_pending,
                    commit=False,
                )
            audit_service.log_action(
                session=session,
                user_id=user_id,
                vmid=vmid,
                action="spec_change_apply",
                details=detail,
                commit=False,
            )
            session.commit()
        except AppError:
            raise
        except SQLAlchemyError:
            logger.exception(
                "Failed to record apply result for spec change request %s", request_id
            )


def _run_gpu_apply(
    request_id: uuid.UUID,
    request: Any,
    resource_info: dict[str, Any],
    user_id: uuid.UUID,
) -> None:
    """顯卡調整的背景任務：（執行中就）關機 → 拔卡／搬移／掛卡 →（是我們關的就）
    開機 → 寫回結果。

    在哪個節點開回來：成功看 ``result.node``；``GpuApplyError`` 看 ``exc.node``
    （可能已經搬到目標節點）；其他例外發生在 runner 動設定之前，機器還在原本的
    ``node``。
    """
    vmid = int(request.vmid)
    with _open_session() as session:
        ensure_not_in_recycle_bin(session=session, vmid=vmid)
    node = str(resource_info["node"])
    resource_type = _rtype(resource_info)
    stopped_by_us = False
    was_running = False
    restart_pending = bool(getattr(request, "apply_restart_pending", False))
    try:
        status = proxmox_service.get_status(node, vmid, resource_type)
        was_running = str(status.get("status") or "").lower() == "running"
        if was_running:
            _ensure_not_paused(vmid, status)
            # 送出關機之前先把待開機寫進申請單並提交：行程中斷後重試時
            # 區域變數已不見，靠標記加目前電源狀態決定結束後要不要開機。
            _mark_restart_pending(request_id, True)
            # 先把旗標設起來：_ensure_stopped 送出 shutdown 後才拋錯時，
            # 失敗路徑仍要嘗試開回來（_start_after_failure 會先查狀態）。
            stopped_by_us = True
            _ensure_stopped(node, vmid, resource_type)
        _assert_apply_lease(vmid)
        runner_options: dict[str, Any] = {
            "node": node,
            "vmid": vmid,
            "requested": list(request.requested_gpus),
            "target_node": request.target_node,
            "user_id": user_id,
            "request_id": request_id,
        }
        if getattr(request, "target_storage", None) is not None:
            runner_options["target_storage"] = request.target_storage
        result = gpu_change_runner.apply_gpu_change(**runner_options)
    except Exception as exc:
        original_exc = exc
        if isinstance(exc, GpuApplyError):
            error, where = str(exc), exc.node
        else:
            logger.error(
                "GPU change request %s for VMID %s failed before its config changed",
                request_id,
                vmid,
                exc_info=True,
            )
            error, where = _unexpected_error_text(exc), node
        # 失敗後要不要開回來：這次把機器關掉，或上一次已關、標記還在且
        # 入口時是關的。入口時已在跑（使用者已開回來）時標記不再需要。
        restart_pending_after: bool | None = None
        if stopped_by_us or (restart_pending and not was_running):
            # 是我們把機器關掉的，套用失敗也要把機器還給使用者
            suffix, restart_pending_after = _start_after_failure(
                where, vmid, resource_type
            )
            error += suffix
        elif restart_pending and was_running:
            restart_pending_after = False
        try:
            _finish_gpu_apply(
                request_id,
                user_id,
                vmid,
                error=error,
                restart_pending=restart_pending_after,
            )
        except Exception:
            # 結果寫不進去時保留最初的錯誤，不要讓後來的租約錯誤蓋掉原因。
            logger.error(
                "Failed to record GPU apply failure for spec change request %s; "
                "preserving the original error",
                request_id,
                exc_info=True,
            )
        raise original_exc

    warning: str | None = None
    if stopped_by_us or (restart_pending and not was_running):
        warning = _start_after_apply(result.node, vmid, resource_type)
    _finish_gpu_apply(request_id, user_id, vmid, result=result, warning=warning)


def _unexpected_error_text(exc: Exception) -> str:
    """寫在申請單上給使用者看的錯誤；資料庫錯誤的原文（SQL、主機）只留在 log。"""
    if isinstance(exc, SQLAlchemyError):
        return type(exc).__name__
    return str(exc) or type(exc).__name__


def _is_trashed_for_start(vmid: int) -> bool:
    """開機前確認機器不在資源回收桶裡：套用途中機器可能被丟進回收桶（兩者沒有
    共用的鎖），回收桶裡的機器不可以被開起來。查詢失敗時往上拋，呼叫端記 ERROR
    並且不開機。"""
    with _open_session() as session:
        return resource_repo.is_resource_trashed(session=session, vmid=vmid)


def _start_after_apply(node: str, vmid: int, resource_type: ResourceType) -> str | None:
    """套用成功、機器是我們關的：開回來。回傳要寫在申請單上的警告（沒有是 None）。"""
    try:
        trashed = _is_trashed_for_start(vmid)
    except Exception as exc:
        logger.error(
            "Not starting VMID %s after its GPU change: recycle bin check failed",
            vmid,
            exc_info=True,
        )
        return t("spec_change.applied_but_start_failed", error=_unexpected_error_text(exc))
    if trashed:
        logger.error(
            "Not starting VMID %s after its GPU change: it is in the recycle bin", vmid
        )
        return t("gpu_change.not_started_in_recycle_bin")
    try:
        _assert_apply_lease(vmid)
        proxmox_service.control(node, vmid, resource_type, "start")
    except Exception as exc:
        logger.error(
            "Failed to start VMID %s on %s after its GPU change",
            vmid,
            node,
            exc_info=True,
        )
        return t(
            "spec_change.applied_but_start_failed", error=_unexpected_error_text(exc)
        )
    return None


def _start_after_failure(
    node: str, vmid: int, resource_type: ResourceType
) -> tuple[str, bool]:
    """套用失敗、機器是我們關的：開回來。回傳（要接在錯誤訊息後面的說明、
    還待不待開機）。

    回收桶裡的機器不開（只記 ERROR）；已經在跑（例如套用途中被別人開機）就不再
    送開機、也不接任何字。開回來成功、已在跑或確認在回收桶時待開機標記清掉；
    開機失敗或查不到回收桶狀態時標記保留，給重試。
    """
    try:
        trashed = _is_trashed_for_start(vmid)
    except Exception as exc:
        logger.error(
            "Not starting VMID %s after its GPU change failed: recycle bin check failed",
            vmid,
            exc_info=True,
        )
        return (
            t(
                "spec_change.restart_failed_after_failure",
                error=_unexpected_error_text(exc),
            ),
            True,
        )
    if trashed:
        logger.error(
            "Not starting VMID %s after its GPU change failed: it is in the recycle bin",
            vmid,
        )
        return "", False
    try:
        status = proxmox_service.get_status(node, vmid, resource_type)
    except Exception:
        logger.error(
            "Failed to read the power state of VMID %s on %s; starting it anyway",
            vmid,
            node,
            exc_info=True,
        )
    else:
        if str(status.get("status") or "").lower() == "running":
            logger.info(
                "VMID %s on %s is already running after its GPU change failed", vmid, node
            )
            return "", False
    if operation_lease_service.has_unresolved_tasks():
        # 未解決的 PVE 任務會讓租約擋下開機嘗試；不接矛盾的說明，
        # 保留待開機標記給任務結束後的重試。
        return "", True
    try:
        _assert_apply_lease(vmid)
        proxmox_service.control(node, vmid, resource_type, "start")
    except Exception as exc:
        logger.error(
            "Failed to start VMID %s on %s after its GPU change failed",
            vmid,
            node,
            exc_info=True,
        )
        return (
            t(
                "spec_change.restart_failed_after_failure",
                error=_unexpected_error_text(exc),
            ),
            True,
        )
    return t("spec_change.restarted_after_failure"), False


@_leased_result
def _finish_gpu_apply(
    request_id: uuid.UUID,
    user_id: uuid.UUID,
    vmid: int,
    *,
    result: GpuApplyResult | None = None,
    error: str | None = None,
    warning: str | None = None,
    restart_pending: bool | None = None,
) -> None:
    """顯卡調整寫回結果（獨立 session）。``result`` 與 ``error`` 恰好給一個。

    失敗時 ``restart_pending`` 的語意同 ``_finish_apply``；成功時標記由
    ``mark_spec_change_applied`` 清掉。

    「目前」那一側不改，維持調整前的樣子（歷史紀錄看得出從什麼改成什麼）。申請
    申請已被作廢或 lease 已轉移時會擋下結果寫入，避免蓋掉較新的操作狀態；
    結果檢查與 lease 錯誤會往上拋。只有結果寫入本身的 DB 錯誤只記 log：PVE 上已經改了。
    """
    if (result is None) == (error is None):
        raise ValueError("Give exactly one of result and error")
    if result is not None:
        action = AuditAction.gpu_change
        detail = (
            f"Applied GPU change request {request_id}: "
            f"{', '.join(result.changes) or 'no change'}; "
            f"now on {result.node}: [{_gpu_text(_gpu_row_list(result.gpus))}]"
        )
        if warning:
            detail += f"; warning: {warning}"
        logger.info("%s", detail)
    else:
        action = AuditAction.spec_change_apply
        detail = f"Failed to apply GPU change request {request_id}: {error}"
        logger.error("%s", detail)

    with _open_session() as session:
        _check_apply_result(session, request_id, vmid, user_id)
        try:
            if result is not None:
                spec_request_repo.mark_spec_change_applied(
                    session=session,
                    request_id=request_id,
                    warning=warning,
                    commit=False,
                )
            else:
                spec_request_repo.mark_spec_change_apply_failed(
                    session=session,
                    request_id=request_id,
                    error=str(error),
                    restart_pending=restart_pending,
                    commit=False,
                )
            audit_service.log_action(
                session=session,
                user_id=user_id,
                vmid=vmid,
                action=action,
                details=detail,
                commit=False,
            )
            session.commit()
        except AppError:
            raise
        except SQLAlchemyError:
            logger.exception(
                "Failed to record apply result for GPU change request %s", request_id
            )


def _apply_spec_changes(
    *, db_request: Any, resource_info: dict[str, Any] | None = None
) -> list[str]:
    """Apply spec changes to the Proxmox resource and return summaries.

    呼叫端負責電源狀態（執行中的 QEMU 要先關機，否則 cores/memory 只會進
    pending）。這裡只做設定寫入與磁碟 resize。
    """
    try:
        info = resource_info or proxmox_service.find_resource(db_request.vmid)

        node = info["node"]
        resource_type = _rtype(info)

        config_params: dict[str, Any] = {}
        changes: list[str] = []

        if db_request.requested_cpu is not None:
            config_params["cores"] = db_request.requested_cpu
            if resource_type == "qemu":
                # cores 是每個 socket 的核心數；不把 sockets 重置為 1，
                # 多 socket 的機器實際 vCPU 會變成 requested × sockets。
                config_params["sockets"] = 1
            changes.append(
                f"CPU: {db_request.current_cpu} -> {db_request.requested_cpu} cores"
            )
        if db_request.requested_memory is not None:
            config_params["memory"] = db_request.requested_memory
            if resource_type == "qemu":
                # 現況 balloon 大於新 memory 時 PVE 會拒絕整筆設定，要和
                # memory 放在同一筆 update_config 裡一併降下來（LXC 沒有
                # balloon）。函式內匯入，比照 clone_service 的寫法，避免
                # 頂層匯入和 provisioning_service 的匯入關係互相牽連。
                from app.services.proxmox import provisioning_service

                config_params.update(
                    provisioning_service.balloon_update_for_memory(
                        node, int(db_request.vmid), db_request.requested_memory
                    )
                )
            changes.append(
                f"Memory: {db_request.current_memory} -> {db_request.requested_memory}MB"
            )

        config_applied = False
        if config_params:
            _assert_apply_lease(int(db_request.vmid))
            proxmox_service.update_config(
                node, db_request.vmid, resource_type, **config_params
            )
            config_applied = True

        if db_request.requested_disk is not None:
            try:
                # Proxmox resize 只接受「增量」。current_disk 解析失敗（None）時
                # 不能把 requested 整個當增量套上去，那會把磁碟擴成
                # current + requested；增量 < 0 也必須擋下。增量 == 0 代表
                # 磁碟已是目標大小（例如上一次 resize 已完成、只是結果沒
                # 寫回），重試時略過 resize 並照常回報成功，不要再報錯。
                if db_request.current_disk is None:
                    raise ProxmoxError(
                        t("spec_change.disk_current_unknown", vmid=db_request.vmid)
                    )
                disk_increase = db_request.requested_disk - db_request.current_disk
                if disk_increase < 0:
                    raise ProxmoxError(
                        t(
                            "spec_change.disk_increase_only_detail",
                            current=db_request.current_disk,
                            requested=db_request.requested_disk,
                        )
                    )
                if disk_increase > 0:
                    size_param = f"+{disk_increase}G"
                    # 放大的是主磁碟，和 current_disk 讀的是同一顆：VM 的開機磁碟
                    # 不一定是 scsi0（Windows 沒裝 VirtIO 驅動時常見 sata0／ide0）
                    disk_name = proxmox_service.main_disk_key(
                        node, db_request.vmid, resource_type
                    )
                    if disk_name is None:
                        raise ProxmoxError(
                            t("spec_change.boot_disk_not_found", vmid=db_request.vmid)
                        )
                    _assert_apply_lease(int(db_request.vmid))
                    proxmox_service.resize_disk(
                        node, db_request.vmid, resource_type, disk_name, size_param
                    )
            except Exception as exc:
                if not config_applied:
                    raise
                # CPU／記憶體已經寫進機器了，錯誤訊息與快照都要照實反映
                raise _PartialApplyError(
                    exc,
                    applied=changes,
                    actual_cpu=db_request.requested_cpu or db_request.current_cpu,
                    actual_memory=(
                        db_request.requested_memory or db_request.current_memory
                    ),
                    actual_disk=db_request.current_disk,
                ) from exc
            changes.append(
                f"Disk: {db_request.current_disk} -> {db_request.requested_disk}GB"
            )

        return changes
    except (ProxmoxError, NotFoundError, _PartialApplyError):
        raise
    except SQLAlchemyError:
        # 資料庫錯誤的原文（SQL、主機）只留在 log，往上原樣拋出，
        # 由 _run_apply_locked 用 _unexpected_error_text 換成類別名稱。
        raise
    except Exception as e:
        logger.error("Failed to apply spec changes: %s", e, exc_info=True)
        raise ProxmoxError(
            t("spec_change.apply_failed", error=_unexpected_error_text(e))
        )


# ---------------------------------------------------------------------------
# 機器的顯卡（資源設定頁）與管理員直接調整
# ---------------------------------------------------------------------------


def get_vm_gpus(
    *, session: Session, vmid: int, resource_info: dict[str, Any]
) -> VmGpusPublic:
    """機器目前掛的顯卡，以及能不能調整。

    沒有登記在平台（``resources`` 沒有資料列）的機器照常列出掛著的卡，但不能
    調整（``locked_reason="not_registered"``）；``lxc``／``template``／``fixed_spec``
    先判斷。
    """
    # 不經資料列拿 vmid 動 PVE：回收桶裡的機器要自己擋
    ensure_not_in_recycle_bin(session=session, vmid=vmid)
    result = gpu_change_planner.vm_gpus_public(
        session,
        vmid=vmid,
        resource_info=resource_info,
        fixed_spec=is_fixed_spec_resource(session=session, vmid=vmid),
    )
    if (
        result.locked_reason is None
        and resource_repo.get_resource_by_vmid(session=session, vmid=vmid) is None
    ):
        result.adjustable = False
        result.locked_reason = "not_registered"
    return result


def get_gpu_options(
    *,
    session: Session,
    vmid: int,
    resource_info: dict[str, Any],
    mode: Literal["replace", "add"],
    user: Any | None = None,
) -> VmGpuOptionsPublic:
    """這台機器可以選的顯卡；``add``＝目前掛的再加一張。"""
    ensure_not_in_recycle_bin(session=session, vmid=vmid)
    _require_gpu_adjustable_resource(session=session, vmid=vmid)
    return gpu_change_planner.gpu_options(
        session,
        vmid=vmid,
        resource_info=resource_info,
        mode=mode,
        enforce_single=user is not None and not is_admin(user),
    )


def _ensure_expected_gpus(
    *, vmid: int, resource_info: dict[str, Any], expected: list[GpuSelection] | None
) -> None:
    """管理員畫面上的「目前掛的」和 PVE 現況不同就拒絕（409）。

    ``expected`` 是 None 時不比對；空清單表示畫面上這台沒掛卡，照樣比對。比的是
    (mapping, 規格) 的多重集合，不看順序與 slot。LXC 不掛顯卡，留給
    ``validate_gpu_change`` 回「只有 VM 可以」。讀不到 PVE 設定時例外往上拋。
    """
    if expected is None or resource_info.get("type") != "qemu":
        return
    attached = gpu_assignment_service.list_vm_gpus(str(resource_info["node"]), vmid)
    if not gpu_assignment_service.same_gpus(attached, _gpu_specs(expected)):
        raise ConflictError(t("gpu_change.current_changed"))


def set_gpus_direct(
    *,
    session: Session,
    vmid: int,
    gpus_in: list[GpuSelection],
    admin: Any,
    expected: list[GpuSelection] | None = None,
) -> SpecChangeApplyAccepted:
    """管理員直接設定機器要掛的顯卡：建一張已核准的顯卡調整（擁有者是機器的
    擁有者），馬上開始套用。

    ``expected`` 是管理員畫面上看到的「目前掛的顯卡」：和 PVE 現況不同（畫面
    過期，例如擁有者的申請剛套用完）就回 409，不建單；None 表示不比對。

    建單和開始套用是同一個交易：``apply()`` 在它唯一那次 commit 之前的檢查擋下
    （機器忙、PVE 上鎖、名額不足等）時整個 rollback，不留下等待套用的單與它佔
    的預留。commit 之後才發生的「背景執行器不可用」（503）會留下一張已核准、
    帶 ``apply_error`` 的直接調整單，和一般申請的既有行為一致：管理員可以重按
    套用或撤銷。
    """
    try:
        pending_capacity.lock_allocation(session)
        ensure_not_in_recycle_bin(session=session, vmid=vmid)
        resource = _require_gpu_adjustable_resource(session=session, vmid=vmid)
        existing = spec_request_repo.get_open_spec_change_request_by_vmid(
            session=session, vmid=vmid
        )
        if existing is not None:
            raise ConflictError(
                t(
                    "spec_change.duplicate_open_request",
                    status=_describe_status(existing),
                )
            )
        resource_info = proxmox_service.find_resource(vmid)
        # 在「沒有變更」、名額、搬移這些檢查之前：畫面過期時要先說清單變了
        _ensure_expected_gpus(vmid=vmid, resource_info=resource_info, expected=expected)
        gpu_move_check.backfill_gpu_move_storage_requests(session)
        validated = gpu_change_planner.validate_gpu_change(
            session,
            vmid=vmid,
            resource_info=resource_info,
            requested=_gpu_specs(gpus_in),
            enforce_single=False,
        )
        db_request = spec_request_repo.create_spec_change_request(
            session=session,
            user_id=resource.user_id,
            vmid=vmid,
            change_type=SpecChangeType.gpu,
            reason=DIRECT_GPU_REASON,
            target_node=validated.target_node,
            target_storage=getattr(validated, "target_storage", None),
            direct=True,
            status=SpecChangeRequestStatus.approved,
            reviewer_id=admin.id,
            current_gpus=_gpu_row_list(validated.current),
            requested_gpus=_gpu_row_list(validated.requested),
            commit=False,
        )
        audit_service.log_action(
            session=session,
            user_id=admin.id,
            vmid=vmid,
            action="spec_change_request",
            details=(
                f"Direct GPU change request {db_request.id}: "
                f"{_gpu_change_text(validated)}"
            ),
            commit=False,
        )
        # 不先 commit：apply() 最後那次 commit 連同這張單一起寫入
        return apply(session=session, request_id=db_request.id, user=admin)
    except Exception:
        session.rollback()
        raise
