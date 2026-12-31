import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import sqlalchemy as sa
from sqlmodel import Session

from app.core.authorizers import (
    can_auto_approve_vm_request,
    can_request_open_ended_machine,
    require_immediate_vm_request_access,
    require_vm_request_access,
    require_vm_request_cancel,
    require_vm_request_review,
)
from app.core.i18n import t
from app.core.permissions import Permission, has_permission, is_admin
from app.core.security import encrypt_value
from app.domain.placement.window import open_ended_window_end
from app.domain.resource_markers import GPU_WAIT_MARKERS, RESOURCE_DELETED_MARKERS
from app.exceptions import (
    BadRequestError,
    NotFoundError,
    ProvisioningError,
    ProxmoxError,
)
from app.models import (
    User,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
    VMTemplateVisibility,
)
from app.repositories import governance as governance_repo
from app.repositories import vm_request as vm_request_repo
from app.repositories import vm_template as vm_template_repo
from app.schemas import (
    VMRequestCreate,
    VMRequestPublic,
    VMRequestReview,
    VMRequestReviewContext,
    VMRequestReviewNodeScore,
    VMRequestReviewOverlapItem,
    VMRequestReviewProjectedNode,
    VMRequestReviewRuntimeResource,
    VMRequestsPublic,
)
from app.services.proxmox import proxmox_service
from app.services.resource import quota_service
from app.services.scheduling import provision_pool
from app.services.template import password_policy
from app.services.user import audit_service
from app.services.vm import (
    pending_capacity,
    vm_request_availability_service,
    vm_request_placement_service,
    workload_advisor,
)
from app.services.vm.placement_service import CurrentPlacementSelection
from app.utils.timeutil import normalize_datetime

logger = logging.getLogger(__name__)


def _encrypt_login_password(password: str | None) -> str | None:
    """系統代發的密碼加密後暫存；None（沿用範本憑證）就直接存 None。"""
    return encrypt_value(password) if password else None


def _seal_request_password(
    session: Session, request_in: VMRequestCreate
) -> password_policy.SealedPassword:
    """申請人自訂的密碼：必填，而且只以不可還原的形式留在申請單上。

    範本的密碼平台設不了時回空的結果（沿用範本憑證）。Windows 是唯一要暫存
    明文的情況，所以得先確定範本是不是 Windows —— 這裡查不到就讓申請失敗，
    不能猜：猜錯會把雜湊字串當成明文密碼寫進 Windows。
    """
    password = password_policy.resolve_login_password(
        template=password_policy.find_template(
            session, pve_vmid=request_in.template_id
        ),
        custom=request_in.password,
        require_custom=True,
    )
    if password is None:
        return password_policy.SealedPassword()
    windows = False
    if request_in.resource_type == "vm" and request_in.template_id:
        from app.services.proxmox import provisioning_service

        windows = provisioning_service.template_is_windows(request_in.template_id)
    return password_policy.seal_custom_password(password, windows=windows)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _describe_request_status(status: Any) -> str:
    """申請狀態的在地化名稱，避免訊息直接露出英文 enum 值。"""
    value = getattr(status, "value", status)
    keys = {
        VMRequestStatus.pending.value: "vm_request.status_pending",
        VMRequestStatus.approved.value: "vm_request.status_approved",
        VMRequestStatus.rejected.value: "vm_request.status_rejected",
        VMRequestStatus.cancelled.value: "vm_request.status_cancelled",
        VMRequestStatus.expired.value: "vm_request.status_expired",
    }
    key = keys.get(str(value))
    return t(key) if key else str(value)


def _display_resource_warning(warning: str | None) -> str | None:
    """GPU 等待標記依目前語言顯示；其他警示（例如容量不足訊息）原樣回傳。

    舊資料存的是中文原文，一樣轉換，免得英文／日文介面看到中文。
    """
    if warning in GPU_WAIT_MARKERS:
        return t("vm_request.gpu_waiting")
    return warning


def _to_public(
    req: VMRequest,
    user_override=None,
    *,
    is_admin_viewer: bool = False,
) -> VMRequestPublic:
    user = user_override or req.user
    return VMRequestPublic(
        id=req.id,
        user_id=req.user_id,
        user_email=user.email if user else None,
        user_full_name=user.full_name if user else None,
        reason=req.reason,
        resource_type=req.resource_type,
        request_kind=req.request_kind,
        hostname=req.hostname,
        cores=req.cores,
        memory=req.memory,
        storage=req.storage,
        environment_type=req.environment_type,
        os_info=req.os_info,
        expiry_date=req.expiry_date,
        start_at=req.start_at,
        end_at=req.end_at,
        ostemplate=req.ostemplate,
        rootfs_size=req.rootfs_size,
        template_id=req.template_id,
        disk_size=req.disk_size,
        username=req.username,
        gpu_mapping_id=req.gpu_mapping_id,
        gpu_mdev_profile=req.gpu_mdev_profile,
        requested_mode=req.requested_mode,
        auto_decision_reason=req.auto_decision_reason,
        status=req.status,
        reviewer_id=req.reviewer_id,
        review_comment=req.review_comment,
        reviewed_at=req.reviewed_at,
        vmid=req.vmid,
        assigned_node=req.assigned_node,
        desired_node=req.desired_node,
        actual_node=req.actual_node,
        placement_strategy_used=req.placement_strategy_used,
        provisioning_status=req.provisioning_status,
        # 建機錯誤原文含節點、儲存池與例外全文，只給管理員看；
        # 非管理員一律清空（比照任務清單與「我的申請」頁的作法）。
        provisioning_error=req.provisioning_error if is_admin_viewer else None,
        resource_warning=_display_resource_warning(req.resource_warning),
        created_at=req.created_at,
    )


def _validate_gpu_profile_for_request(request: Any, node: str) -> None:
    """Validate a vGPU profile against the actual placement target.

    Public creation does not have a target node yet.  This runs only after
    placement has chosen one, so a source template node can never be used as a
    substitute for the eventual target.
    """
    if request.vmid is not None:
        return
    mapping_id = getattr(request, "gpu_mapping_id", None)
    profile = getattr(request, "gpu_mdev_profile", None)
    if not mapping_id or not profile:
        return
    from app.services.proxmox import gpu_service

    gpu_detail = gpu_service.get_gpu_mapping(mapping_id, node=node)
    if gpu_detail.profiles:
        known = {item.mdev_type for item in gpu_detail.profiles}
        if profile not in known:
            raise BadRequestError(
                t(
                    "vm_request.gpu_profile_not_found",
                    gpu=mapping_id,
                    profile=profile,
                )
            )


def _approve_and_place(
    *,
    session: Session,
    db_request: VMRequest,
    reviewer_id: uuid.UUID,
    preferred_node: str | None = None,
) -> CurrentPlacementSelection | None:
    """Approve a request and compute its placement.

    Shared helper used by both ``create()`` (auto-approve) and ``review()``.
    The caller is responsible for committing the session, and for taking
    ``pending_capacity.lock_allocation`` before any row lock in the same
    transaction (this function locks overlapping requests).

    ``preferred_node`` only applies to quick-practice / course machines: the
    node the caller's whole-group capacity check planned for this machine.
    """
    start_at = normalize_datetime(db_request.start_at)
    end_at = normalize_datetime(db_request.end_at)

    # For requests with a finite end_at, lock overlapping requests for the window.
    if start_at and end_at:
        locked_requests = vm_request_repo.lock_overlapping_vm_requests_for_window(
            session=session,
            window_start=start_at,
            window_end=end_at,
        )
    elif start_at:
        # Infinite end_at -- use a far-future sentinel so that overlapping lock
        # captures everything from start_at onward.
        far_future = start_at + timedelta(days=3650)
        locked_requests = vm_request_repo.lock_overlapping_vm_requests_for_window(
            session=session,
            window_start=start_at,
            window_end=far_future,
        )
    else:
        locked_requests = []

    vm_request_repo.update_vm_request_status(
        session=session,
        db_request=db_request,
        status=VMRequestStatus.approved,
        reviewer_id=reviewer_id,
        review_comment=None,
        assigned_node=None,
        desired_node=None,
        actual_node=None,
        placement_strategy_used=None,
        provisioning_status=VMProvisioningStatus.idle,
        provisioning_error=None,
        commit=False,
    )

    if db_request.request_kind in {"quick_template", "course"}:
        reserved_requests = [
            item
            for item in locked_requests
            if item.id != db_request.id and item.status == VMRequestStatus.approved
        ]
        selection = vm_request_placement_service.select_reserved_target_node(
            session=session,
            db_request=db_request,
            reserved_requests=reserved_requests,
            preferred_node=preferred_node,
        )
        if not selection or not selection.node:
            raise BadRequestError(
                t("vm_request.no_node_for_window")
            )
        _validate_gpu_profile_for_request(db_request, selection.node)
        vm_request_repo.update_vm_request_provisioning(
            session=session,
            db_request=db_request,
            vmid=db_request.vmid,
            assigned_node=selection.node,
            desired_node=selection.node,
            actual_node=db_request.actual_node,
            placement_strategy_used=selection.strategy,
            provisioning_status=(
                VMProvisioningStatus.pending
                if db_request.vmid is not None
                and db_request.actual_node
                and db_request.actual_node != selection.node
                else VMProvisioningStatus.idle
            ),
            provisioning_error=None,
            commit=False,
        )
        return selection

    approved_requests = [
        item
        for item in locked_requests
        if item.id != db_request.id and item.status == VMRequestStatus.approved
    ]
    approved_requests.append(db_request)

    # rebuild 會改寫 assigned_node：要分辨既有申請的落點有沒有真的改變，
    # 必須在呼叫它之前記下原落點。正在核准的這張已由 update_vm_request_status
    # 清掉 assigned_node，但它永遠要檢查，不受這個比對影響。
    original_nodes: dict[uuid.UUID, str | None] = {
        item.id: (str(getattr(item, "assigned_node", None) or "").strip() or None)
        for item in approved_requests
    }

    try:
        selections = vm_request_placement_service.rebuild_reserved_assignments(
            session=session,
            requests=approved_requests,
        )
    except pending_capacity.CapacityError:
        # 已指定的 storage reservation 必須保留 structured 400，不能被
        # ValueError 相容層包成「沒有節點」的泛型錯誤。
        raise
    except ValueError as exc:
        # 重排保留時任何一張已核准申請（含本張）放不下都會丟 ValueError；
        # 轉成在地化的 400，避免自動核准路徑回 500、審核路徑外洩內部 UUID
        logger.info("Reservation rebuild failed for %s: %s", db_request.id, exc)
        raise BadRequestError(t("vm_request.no_node_after_reservations")) from exc
    for request in approved_requests:
        if request.vmid is not None:
            current_node = request.actual_node or request.assigned_node
            if not current_node:
                raise BadRequestError(
                    t("vm_request.provisioned_request_no_node", request_id=request.id)
                )
            # 已有 vmid 的申請只同步節點欄位：provisioning_status 不是 completed
            # 代表還欠一次開機（例如 retry 設成 pending），只有開機成功後才可
            # 寫成 completed；這裡覆寫成 completed 會讓重試靜默失效。
            vm_request_repo.update_vm_request_provisioning(
                session=session,
                db_request=request,
                vmid=request.vmid,
                assigned_node=current_node,
                desired_node=current_node,
                actual_node=current_node,
                placement_strategy_used=request.placement_strategy_used,
                provisioning_status=None,
                provisioning_error=request.provisioning_error,
                commit=False,
            )
            continue
        if vm_request_placement_service.provisioning_pinned_node(request):
            # 正在 clone 的申請釘在開始 clone 的節點（rebuild 已固定），
            # 預留節點、策略與 running 狀態都不動
            continue
        selection = selections.get(request.id)
        if not selection or not selection.node:
            raise BadRequestError(
                t("vm_request.no_node_after_reservations")
            )
        # 只檢查正在核准的這張、或落點真的被重排改掉的既有申請：落點沒
        # 變的既有申請不可再去讀（可能已離線的）叢集的 mapping，規格不符
        # 由它自己建機時的檢查處理，不可擋住不相干的核准。
        if request.id == db_request.id or original_nodes.get(request.id) != selection.node:
            _validate_gpu_profile_for_request(request, selection.node)
        next_status = (
            VMProvisioningStatus.pending
            if request.vmid is not None
            and request.actual_node
            and request.actual_node != selection.node
            else VMProvisioningStatus.idle
        )
        if request.provisioning_status == VMProvisioningStatus.running:
            # 其他已核准、正在 worker 上 clone 的申請：重排只更新預留節點。
            # 改回 idle 會讓取消檢查（cancel_provisioning_in_progress）與排程的
            # 「clone 進行中」判斷失效
            next_status = VMProvisioningStatus.running
        vm_request_repo.update_vm_request_provisioning(
            session=session,
            db_request=request,
            vmid=request.vmid,
            assigned_node=selection.node,
            desired_node=selection.node,
            actual_node=request.actual_node,
            placement_strategy_used=selection.strategy,
            provisioning_status=next_status,
            provisioning_error=None,
            commit=False,
        )

    return selections.get(db_request.id)


def _validate_template_source(
    *, session: Session, template_vmid: int, user: User, resource_type: str
) -> VMTemplate | None:
    """驗證申請所選的來源，回傳對應的平台母範本（基礎映像則回 None）。

    母範本同時也是 PVE template，所以不能只靠前端清單擋：任何帶
    template_id 的申請都要在建立當下確認範本存在、ready，且申請者確實有
    權限使用它。教師依可見範圍，其他角色則必須是「全部可見」的範本。
    provision 時仍會再查一次範本節點，這裡是為了不讓審核通過後才失敗。
    """
    template = vm_template_repo.get_template_by_pve_vmid(
        session=session, pve_vmid=template_vmid
    )
    if template is None:
        # 資源回收桶裡的範本查不到，但它不是「未註冊的基礎映像」：母機還在 PVE 上，
        # 不擋的話任何人都能拿它的 VMID 送出申請
        if vm_template_repo.is_pve_vmid_in_trash(
            session=session, pve_vmid=template_vmid
        ):
            raise BadRequestError(t("vm_request.template_not_ready"))
        if resource_type == "lxc":
            raise BadRequestError(t("vm_request.lxc_template_not_registered"))
        # 未註冊的 PVE template 就是平台基礎映像，任何人都能申請。
        return None
    # 其他模組一律把「非 lxc」視為 qemu，這裡沿用同一個判定
    template_kind = "lxc" if template.resource_type.lower() == "lxc" else "qemu"
    if template_kind != ("lxc" if resource_type == "lxc" else "qemu"):
        raise BadRequestError(t("vm_request.template_type_mismatch"))
    if template.status != VMTemplateStatus.ready:
        raise BadRequestError(t("vm_request.template_not_ready"))
    if is_admin(user):
        return template
    if has_permission(user, Permission.TEMPLATE_MANAGE):
        if not vm_template_repo.is_template_visible_to_user(
            template=template, user_id=user.id
        ):
            raise BadRequestError(t("vm_request.template_not_accessible"))
        return template
    if template.visibility != VMTemplateVisibility.global_:
        raise BadRequestError(t("vm_request.template_not_open_to_students"))
    return template


def _apply_template_floor(request_in: VMRequestCreate, template: VMTemplate) -> None:
    """套用範本後仍可自訂規格，但磁碟不得小於範本本身。

    CPU 與記憶體由申請者決定（配額仍會把關）；磁碟是物理限制：克隆出來的
    機器天生就是範本的大小，PVE 只能放大不能縮小，所以低於範本的值一律
    提高到範本大小，再進配額計算。
    """
    floor = template.default_disk
    if not floor:
        return
    if request_in.resource_type == "lxc":
        request_in.rootfs_size = max(int(request_in.rootfs_size or 0), floor)
    else:
        request_in.disk_size = max(int(request_in.disk_size or 0), floor)


def _require_template_gpu(request_in: VMRequestCreate, template: VMTemplate) -> None:
    """範本政策 requires_gpu：用這個範本申請時必須配置 GPU。

    前端在範本要求 GPU 時才顯示 GPU 區塊並強制選擇；這裡再守一次，
    避免直接打 API 或舊表單繞過。
    """
    if not template.requires_gpu:
        return
    if not str(getattr(request_in, "gpu_mapping_id", "") or "").strip():
        raise BadRequestError(t("vm_request.template_requires_gpu"))


# 送單配額鎖的命名空間（"VMRQ"）：兩個 int4 的 advisory lock，第一個是這個
# 命名空間，第二個是使用者 id 的雜湊；與回饋附圖、重置與克隆來源的鎖不重疊
_QUOTA_LOCK_NAMESPACE = 0x564D5251


def _lock_user_quota(session: Session, user_id: uuid.UUID) -> None:
    """鎖住這位使用者的送單配額檢查，持有到交易 commit／rollback。

    配額檢查讀到的保留量只含已 commit 的申請；同時送出的兩張單若都先檢查
    再寫入，會各自看不到對方而都通過。改用以 user_id 為鍵的交易層級
    advisory lock，後到的交易會等前一張 commit 後才檢查，保留量才看得到。

    鎖取順序：本鎖先於配額檢查、也先於自動核准的 ``lock_allocation``
    （見 create），與 review 路徑先拿分配鎖再鎖申請單列的順序不衝突。
    非 PostgreSQL（單元測試的 SQLite 或假 session）沒有 advisory lock，直接略過。
    """
    get_bind = getattr(session, "get_bind", None)
    if get_bind is None:
        return
    bind = get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    session.execute(
        sa.text("SELECT pg_advisory_xact_lock(:namespace, hashtext(:user_id))"),
        {"namespace": _QUOTA_LOCK_NAMESPACE, "user_id": str(user_id)},
    )


def create(
    *, session: Session, request_in: VMRequestCreate, user
) -> VMRequestPublic:
    if request_in.resource_type not in ("lxc", "vm"):
        raise BadRequestError(t("vm_request.invalid_resource_type"))
    # 只有 VM 有顯卡；LXC 帶 GPU 欄位會占住顯卡名額，建出來的容器卻沒有顯卡
    if request_in.resource_type == "lxc" and (
        getattr(request_in, "gpu_mapping_id", None)
        or getattr(request_in, "gpu_mdev_profile", None)
    ):
        raise BadRequestError(t("vm_request.lxc_gpu_not_supported"))

    # ---------- 來源範本：先驗證再算配額（磁碟下限會提高用量） ----------
    source_template: VMTemplate | None = None
    source_vmid = getattr(request_in, "template_id", None)
    if source_vmid:
        source_template = _validate_template_source(
            session=session,
            template_vmid=source_vmid,
            user=user,
            resource_type=request_in.resource_type,
        )
        if source_template is not None:
            _apply_template_floor(request_in, source_template)
            _require_template_gpu(request_in, source_template)
        elif request_in.resource_type == "vm":
            # 未註冊的 PVE 基礎映像：克隆磁碟只能放大，實際開出來的是範本
            # 大小。配額與申請單都要用含下限的值，查不到就讓送單失敗，
            # 不能照使用者填的值（下限可低至 1）記帳。
            from app.services.proxmox import provisioning_service

            floor = provisioning_service.template_disk_floor_gb(source_vmid)
            request_in.disk_size = max(
                int(getattr(request_in, "disk_size", None) or 0), floor
            )

    # ---------- 配額執法（E7）：寫入前先擋 ----------
    # 先鎖住這位使用者，再檢查配額並寫入申請單（鎖持有到 commit），
    # 否則同時送出的多張單會各自看不到對方而全部通過檢查。
    _lock_user_quota(session, user.id)
    # 與 _reserved_by_requests／provision 同一套規格換算（LXC 看 rootfs_size、
    # VM 看 disk_size，未填時用預設值），否則可以用另一個欄位騙過送單時的配額
    req_cores, req_memory_mb, req_disk_gb = quota_service.request_specs(request_in)
    quota_service.check_quota(
        session,
        user.id,
        delta_cores=req_cores,
        delta_memory_mb=req_memory_mb,
        delta_disk_gb=req_disk_gb,
        delta_instances=1,
    )

    # ---------- auto mode: 伺服器端重跑規則引擎記錄判斷理由 ----------
    auto_decision_reason: str | None = None
    if getattr(request_in, "requested_mode", "manual") == "auto":
        governance = governance_repo.get_governance_config(session=session)
        if not governance.workload_advisor_enabled:
            raise BadRequestError(t("vm_request.auto_mode_disabled"))
        advice = workload_advisor.advise(
            environment_type=request_in.environment_type,
            os_info=request_in.os_info,
            reason=request_in.reason,
            cores=request_in.cores,
            memory=request_in.memory,
            gpu_mapping_id=request_in.gpu_mapping_id,
        )
        auto_decision_reason = "；".join(advice.reasons)
        if advice.resource_type != request_in.resource_type:
            auto_decision_reason += "（提交值與伺服器建議不同）"
    if request_in.resource_type == "lxc":
        if not request_in.template_id and not request_in.ostemplate:
            raise BadRequestError(t("vm_request.lxc_requires_template"))
    if request_in.resource_type == "vm":
        if not request_in.template_id:
            raise BadRequestError(t("vm_request.vm_requires_template"))
        # Windows 範本帳號由 cloudbase-init 設定檔固定，前端不送 username。
        # 查不到是不是 Windows 時讓 PVE 的錯誤照實回報，不可猜成非 Windows
        # 而誤導使用者要求填表單上沒有的欄位。
        if not request_in.username:
            from app.services.proxmox import provisioning_service

            if not provisioning_service.template_is_windows(request_in.template_id):
                raise BadRequestError(t("vm_request.vm_requires_username"))

    # ---------- GPU / vGPU 規格 ----------
    if request_in.gpu_mdev_profile and not request_in.gpu_mapping_id:
        raise BadRequestError(t("vm_request.vgpu_requires_gpu"))
    # ---------- mode validation ----------
    mode = getattr(request_in, "mode", "scheduled") or "scheduled"

    if mode == "quick_template":
        # 舊的學生自助路徑會自動核准，繞過本次建立的目錄與審核治理。
        # 快速練習改由 quick_practice 服務整組建立（仍用同一個 request_kind）。
        raise BadRequestError(
            t("vm_request.quick_template_mode_disabled")
        )
    if mode == "immediate":
        require_immediate_vm_request_access(user)
        # Set start_at to now; end_at can be None (infinite) or user-specified.
        request_in.start_at = _utc_now()
        immediate_end_at = normalize_datetime(request_in.end_at)
        if immediate_end_at is not None:
            if immediate_end_at <= request_in.start_at:
                raise BadRequestError(t("vm_request.end_before_start"))
            vm_request_availability_service.ensure_window_bounds(
                start_at=request_in.start_at, end_at=immediate_end_at
            )
    else:
        # scheduled mode -- start_at is always required. end_at is required
        # too, unless the requester may ask for an open-ended machine
        # (teacher / admin): that request still goes through admin review.
        start_at = normalize_datetime(request_in.start_at)
        end_at = normalize_datetime(request_in.end_at)
        if start_at is None:
            raise BadRequestError(
                t("vm_request.scheduled_requires_window")
            )
        if end_at is None:
            if not can_request_open_ended_machine(user):
                raise BadRequestError(
                    t("vm_request.scheduled_requires_window")
                )
        elif end_at <= start_at:
            raise BadRequestError(t("vm_request.end_before_start"))
        vm_request_availability_service.ensure_window_bounds(
            start_at=start_at, end_at=end_at
        )

    # Immediate mode with end_at=None (infinite) skips window validation: it
    # is restricted to admin/teacher and placed from current capacity right
    # away. A scheduled open-ended request is validated like any other window,
    # as one that holds its capacity from start_at onward.
    open_ended = request_in.end_at is None
    if request_in.start_at is not None and not (mode == "immediate" and open_ended):
        vm_request_availability_service.validate_request_window(
            session=session,
            current_user=user,
            request_in=request_in,
            allow_open_ended=open_ended,
        )

    # 自動核准要先拿容量分配鎖：create_vm_request 的 flush 會因為 user_id
    # 外鍵對 user 列取得 FOR KEY SHARE，先 INSERT 再拿鎖會和 quick_practice
    # launch（先拿容量鎖、再對同一列 FOR UPDATE）形成死結。鎖必須在任何
    # 列鎖之前取得（見 pending_capacity.lock_allocation）。
    auto_approved = can_auto_approve_vm_request(user, mode=mode)
    sealed_password = _seal_request_password(session, request_in)
    if auto_approved:
        pending_capacity.lock_allocation(session)
    db_request = vm_request_repo.create_vm_request(
        session=session,
        vm_request_in=request_in,
        user_id=user.id,
        encrypted_password=sealed_password.encrypted,
        password_hash=sealed_password.crypt_hash,
        auto_decision_reason=auto_decision_reason,
        commit=False,
    )

    # ---------- role branching ----------
    if auto_approved:
        try:
            _approve_and_place(
                session=session,
                db_request=db_request,
                reviewer_id=user.id,
            )
        except BadRequestError:
            # 放不下就整張不建立，不留下未核准也未排程的半成品
            session.rollback()
            raise
    # Otherwise (student, or teacher+scheduled): stays pending

    action_label = "vm_request_submit_auto_approved" if auto_approved else "vm_request_submit"
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action=action_label,
        details=(
            f"Submitted {request_in.resource_type} request: {request_in.hostname}, "
            f"{request_in.cores} cores, {request_in.memory}MB RAM. "
            f"Mode: {mode}. "
            f"Reason: {request_in.reason}"
            + (". Auto-approved." if auto_approved else "")
        ),
        commit=False,
    )
    session.commit()

    # For auto-approved immediate requests, trigger provisioning right away in
    # the background so the HTTP request returns immediately (a VM clone can
    # take 30+ seconds and must not block the request handler).
    # (quick_template mode is rejected above; quick practice provisions via
    # its own orchestrator.)
    if auto_approved and mode == "immediate":
        _submit_provision_best_effort(session, db_request)

    logger.info(f"User {user.email} submitted VM request {db_request.id}")
    return _to_public(
        db_request, user_override=user, is_admin_viewer=is_admin(user)
    )


def create_quick_practice_request(
    *,
    session: Session,
    request_in: VMRequestCreate,
    user,
    placement_group_id: uuid.UUID | None = None,
    target_node: str | None = None,
) -> VMRequest:
    """Create one machine request inside an already validated quick-practice session.

    ``target_node`` is the node the orchestrator's whole-environment capacity
    check planned for this machine; placement honours it (or stays in its
    cluster) instead of letting the first machine pick a cluster on its own.
    The orchestrator holds ``pending_capacity.lock_allocation``.

    The quick-practice orchestrator validates the whole environment, enforces
    the one-active-session and rolling 24-hour (three sessions) limits, and
    checks that the cluster can hold the whole environment before calling
    this function. Quick practice does not count against the user's personal
    quota. Keeping the request creation here preserves the same approval,
    placement, audit and provisioning path used by the legacy quick-template
    flow. Disk floors are resolved by the orchestrator (``quick_practice``)
    so that the capacity check and the request written here use the same
    value.
    """
    db_request = vm_request_repo.create_vm_request(
        session=session,
        vm_request_in=request_in,
        user_id=user.id,
        encrypted_password=_encrypt_login_password(request_in.password),
        request_kind="quick_template",
        placement_group_id=placement_group_id,
        commit=False,
    )
    _approve_and_place(
        session=session,
        db_request=db_request,
        reviewer_id=user.id,
        preferred_node=target_node,
    )
    audit_service.log_action(
        session=session,
        user_id=user.id,
        action="quick_practice_machine_create",
        details=(
            f"Quick practice machine: {request_in.resource_type} "
            f"{request_in.hostname}, {request_in.cores} cores, "
            f"{request_in.memory}MB RAM. Auto-approved."
        ),
        commit=False,
    )
    return db_request


def _submit_provision(session: Session, db_request: VMRequest) -> None:
    """把已核准、可立即開始的申請單入列給 arq worker clone（commit 後呼叫）。"""
    submit_course_provision(
        session, request_id=db_request.id, user_id=db_request.user_id
    )


def _submit_provision_best_effort(session: Session, db_request: VMRequest) -> None:
    """commit 後的入列：失敗只記 ERROR，申請單照常回傳。

    申請單在入列之前就已 commit，入列失敗（例如 Redis 短暫斷線）若讓整個
    請求回 500，使用者會以為沒送出而重送，造成重複建機；排程下一輪會替
    已核准且還沒建機的申請重新入列，所以這裡不要把例外往外拋。
    """
    try:
        _submit_provision(session, db_request)
    except Exception:
        logger.exception(
            "Failed to enqueue provisioning for VM request %s; "
            "the scheduler will retry",
            db_request.id,
        )


def submit_course_provision(
    session: Session, *, request_id: uuid.UUID, user_id: uuid.UUID
) -> None:
    """把已核准的申請單入列給 arq worker clone（commit 後呼叫）。

    名稱沿用舊稱，實際是所有申請單共用的 provision 入口：本模組的
    _submit_provision 與快速練習（quick_practice）都走這裡。
    併發上限取自 GovernanceConfig.provision_max_concurrency。
    """
    governance = governance_repo.get_governance_config(session=session)
    provision_pool.submit_provision(
        session,
        request_id=request_id,
        user_id=user_id,
        concurrency=governance.provision_max_concurrency,
    )


def list_by_user(
    *,
    session: Session,
    user_id: uuid.UUID,
    skip: int = 0,
    limit: int = 100,
    is_admin_viewer: bool = False,
) -> VMRequestsPublic:
    requests, count = vm_request_repo.get_vm_requests_by_user(
        session=session, user_id=user_id, skip=skip, limit=limit
    )
    return VMRequestsPublic(
        data=[
            _to_public(r, is_admin_viewer=is_admin_viewer) for r in requests
        ],
        count=count,
    )


def list_all(
    *,
    session: Session,
    status: VMRequestStatus | None = None,
    skip: int = 0,
    limit: int = 100,
) -> VMRequestsPublic:
    requests, count = vm_request_repo.get_all_vm_requests(
        session=session, status=status, skip=skip, limit=limit
    )
    # 呼叫端是管理員專用的清單端點（AdminUser），可以看錯誤原文
    return VMRequestsPublic(
        data=[_to_public(r, is_admin_viewer=True) for r in requests], count=count
    )


def get(
    *, session: Session, request_id: uuid.UUID, current_user
) -> VMRequestPublic:
    db_request = vm_request_repo.get_vm_request_by_id(
        session=session, request_id=request_id
    )
    if not db_request:
        raise NotFoundError(t("vm_request.not_found"))
    require_vm_request_access(current_user, db_request.user_id)
    return _to_public(db_request, is_admin_viewer=is_admin(current_user))


def _infeasible_review_explanation(
    *,
    blocked_request_id: uuid.UUID | None,
    overlapping_requests: list[VMRequest],
) -> tuple[str, list[str]]:
    """給審核者看的「為什麼不能核准」：摘要一句，加上原因。

    重排預留是照開始時間一張一張排的。排不進去的可能是正在審的這張，也可能是
    時段重疊、先前已核准的另一張；後者要指名是哪一張，審核者才知道該處理誰。
    """
    blocker = next(
        (item for item in overlapping_requests if item.id == blocked_request_id),
        None,
    )
    if blocker is not None:
        return (
            t("vm_request.review_blocked_summary", hostname=blocker.hostname),
            [t("vm_request.review_blocked_reason", hostname=blocker.hostname)],
        )
    return (
        t("vm_request.review_infeasible_summary"),
        [
            t("vm_request.review_infeasible_checked"),
            t("vm_request.review_infeasible_next"),
        ],
    )


def get_review_context(
    *,
    session: Session,
    request_id: uuid.UUID,
    current_user,
) -> VMRequestReviewContext:
    db_request = vm_request_repo.get_vm_request_by_id(
        session=session,
        request_id=request_id,
    )
    if not db_request:
        raise NotFoundError(t("vm_request.not_found"))

    require_vm_request_review(current_user)

    start_at = normalize_datetime(db_request.start_at)
    if not start_at:
        raise BadRequestError(t("vm_request.window_required_for_review"))
    # Use a far-future sentinel when end_at is None (infinite request).
    effective_end_at = normalize_datetime(db_request.end_at)
    if effective_end_at is None:
        # 無期限的迄點從申請的開始時間起算，不是從現在：開始時間晚於
        # 現在 3650 天之後時，用現在起算的迄點會早於開始時間，重疊查詢
        # 範圍就縮短了。
        effective_end_at = open_ended_window_end(start_at)

    overlapping_requests = [
        item
        for item in vm_request_repo.get_approved_vm_requests_overlapping_window(
            session=session,
            window_start=start_at,
            window_end=effective_end_at,
        )
        if item.id != db_request.id
    ]

    # 重排試算會直接改寫 assigned_node／desired_node／placement_strategy_used：
    # overlapping 也要像 projection_request 一樣做脫離 session 的副本，否則
    # 後續查詢的 autoflush 會把試算值寫進資料庫並持有列鎖，回應也讀到
    # 試算值而不是資料庫裡的落點。overlapping_requests 保留原物件，
    # 回應的 assigned_node／desired_node 從它讀。
    projected_overlapping = [
        VMRequest.model_validate(item.model_dump()) for item in overlapping_requests
    ]
    projection_request = VMRequest.model_validate(db_request.model_dump())
    projection_request.status = VMRequestStatus.approved
    projection_request.assigned_node = None
    projection_request.desired_node = None
    projection_request.placement_strategy_used = None
    projection_request.reviewed_at = projection_request.reviewed_at or _utc_now()
    projected_requests = projected_overlapping + [projection_request]
    # 排不進去的那張申請；None 表示重排成功
    blocked_request_id: uuid.UUID | None = None
    try:
        selections = vm_request_placement_service.rebuild_reserved_assignments(
            session=session,
            requests=projected_requests,
        )
    except vm_request_placement_service.NoFeasibleReservationError as exc:
        # 放不下是評估的結果，不是錯誤：照樣回審核脈絡（feasible=False 與原因），
        # 審核者才知道「核准」為什麼不能按。沒接的話整支端點是 500。
        logger.info(
            "Review context for %s: no feasible reservation for %s",
            db_request.id,
            exc.request_id,
        )
        selections = {}
        blocked_request_id = exc.request_id
    request_selection = selections.get(projection_request.id)
    if blocked_request_id is None and (
        not request_selection or not request_selection.node
    ):
        raise BadRequestError(t("vm_request.no_projected_node"))

    now = _utc_now()
    active_requests = vm_request_repo.list_active_approved_vm_requests(
        session=session,
        at_time=now,
    )
    active_by_vmid = {
        int(item.vmid): item
        for item in active_requests
        if item.vmid is not None
    }

    current_running_resources: list[VMRequestReviewRuntimeResource] = []
    cluster_nodes = sorted(
        {
            str(item.get("node") or item.get("name") or "").strip()
            for item in proxmox_service.list_nodes()
            if str(item.get("node") or item.get("name") or "").strip()
        }
    )
    for resource in proxmox_service.list_all_resources():
        status = str(resource.get("status") or "").lower()
        if status != "running":
            continue
        vmid = int(resource.get("vmid"))
        linked_request = active_by_vmid.get(vmid)
        current_running_resources.append(
            VMRequestReviewRuntimeResource(
                vmid=vmid,
                name=str(resource.get("name") or f"vm-{vmid}"),
                node=str(resource.get("node") or "unknown"),
                resource_type=str(resource.get("type") or "unknown"),
                status=status,
                linked_request_id=linked_request.id if linked_request else None,
                linked_hostname=linked_request.hostname if linked_request else None,
                linked_actual_node=linked_request.actual_node if linked_request else None,
                linked_desired_node=linked_request.desired_node if linked_request else None,
            )
        )
    current_running_resources.sort(
        key=lambda item: (item.node, item.name, item.vmid)
    )

    running_vmids = {item.vmid for item in current_running_resources}
    overlap_items: list[VMRequestReviewOverlapItem] = []
    projected_by_node: dict[str, list[str]] = {}
    for request in projected_requests:
        selection = selections.get(request.id)
        # 正在 clone 的申請不重新選點（見 rebuild_reserved_assignments），
        # 落點就是它開始 clone 的節點
        projected_node = (
            selection.node
            if selection
            else vm_request_placement_service.provisioning_pinned_node(request)
        )
        if projected_node:
            projected_by_node.setdefault(projected_node, []).append(request.hostname)
        # 非目前這張的 assigned_node／desired_node 讀回重排前的原物件：
        # 副本上的值是試算落點，資料庫裡的落點才是回應要顯示的現況。
        original = next(
            (item for item in overlapping_requests if item.id == request.id),
            None,
        )
        overlap_items.append(
            VMRequestReviewOverlapItem(
                request_id=request.id,
                hostname=request.hostname,
                resource_type=request.resource_type,
                start_at=request.start_at,
                end_at=request.end_at,
                vmid=request.vmid,
                status=db_request.status if request.id == db_request.id else request.status,
                assigned_node=(
                    original.assigned_node
                    if original is not None
                    else request.assigned_node
                ),
                desired_node=(
                    original.desired_node
                    if original is not None
                    else request.desired_node
                ),
                actual_node=request.actual_node,
                projected_node=projected_node,
                projected_strategy=selection.strategy if selection else None,
                provisioning_status=request.provisioning_status,
                is_current_request=request.id == db_request.id,
                is_running_now=bool(request.vmid is not None and request.vmid in running_vmids),
                is_provisioned=request.vmid is not None,
            )
        )
    overlap_items.sort(
        key=lambda item: (
            not item.is_current_request,
            item.start_at or datetime.min.replace(tzinfo=UTC),
            item.hostname,
        )
    )

    projected_nodes = [
        VMRequestReviewProjectedNode(
            node=node,
            request_count=len(hostnames),
            includes_current_request=db_request.hostname in hostnames,
            hostnames=sorted(hostnames),
        )
        for node, hostnames in sorted(
            projected_by_node.items(),
            key=lambda item: (-len(item[1]), item[0]),
        )
    ]

    node_score_breakdowns: list[VMRequestReviewNodeScore] = []
    node_scores_unavailable = False
    # 排不進任何節點時沒有選定節點，也就沒有各節點的評分可比
    if request_selection is not None:
        try:
            breakdowns = vm_request_placement_service.get_preview_node_scores(
                session=session,
                db_request=projection_request,
                # 評分要看重排後的預留落點，所以傳副本，不是原物件。
                reserved_requests=projected_overlapping,
                # 直接沿用核准路徑（rebuild_reserved_assignments）算出的落點，
                # 讓畫面標示的選定節點與按下核准後的結果必然一致。
                selected_node=request_selection.node,
            )
            node_score_breakdowns = [
                VMRequestReviewNodeScore(
                    node=b.node,
                    balance_score=b.balance_score,
                    cpu_share=b.cpu_share,
                    memory_share=b.memory_share,
                    disk_share=b.disk_share,
                    peak_penalty=b.peak_penalty,
                    loadavg_penalty=b.loadavg_penalty,
                    storage_penalty=b.storage_penalty,
                    reassignment_cost=b.reassignment_cost,
                    priority=b.priority,
                    is_selected=b.is_selected,
                    reason=b.reason,
                )
                for b in breakdowns
            ]
        except Exception:
            # 評分失敗不能只記 DEBUG：正式環境日誌看不到，審核者也無從知道
            # 節點評分是算不出來還是本來就沒有。記 ERROR 並在 warnings 提示。
            logger.exception(
                "Could not compute node score breakdown for review context %s",
                db_request.id,
            )
            node_scores_unavailable = True

    plan = request_selection.plan if request_selection is not None else None
    feasible = bool(plan is not None and plan.feasible)
    plan_warnings = list(plan.warnings or []) if plan is not None else []
    if feasible and plan is not None:
        summary = plan.summary
        reasons = list(plan.rationale or [])
    else:
        # 不能核准時的說明是給審核者看的，一律走 i18n；placement advisor 的
        # summary／rationale 是英文診斷字串，只留在 warnings 與日誌。
        summary, reasons = _infeasible_review_explanation(
            blocked_request_id=blocked_request_id,
            overlapping_requests=overlapping_requests,
        )

    # 節點評分算不出來時只在 warnings 提示（不混進 plan_warnings／
    # resource_warnings，那兩個是容量預警的清單）。
    response_warnings = list(plan_warnings)
    if node_scores_unavailable:
        response_warnings.append(t("vm_request.node_scores_unavailable"))

    # --- gather resource warnings ---
    resource_warnings: list[str] = []
    if not feasible:
        resource_warnings.append(summary)
    resource_warnings.extend(plan_warnings)
    if db_request.resource_warning is not None:
        resource_warnings.append(_display_resource_warning(db_request.resource_warning))

    return VMRequestReviewContext(
        # 呼叫端是管理員專用的審核端點（AdminUser），可以看錯誤原文
        request=_to_public(db_request, is_admin_viewer=True),
        window_start=start_at,
        window_end=effective_end_at,
        window_active_now=start_at <= now < effective_end_at,
        feasible=feasible,
        placement_strategy=(
            request_selection.strategy if request_selection is not None else None
        ),
        projected_node=(
            request_selection.node if request_selection is not None else None
        ),
        summary=summary,
        reasons=reasons,
        warnings=response_warnings,
        resource_warnings=resource_warnings,
        cluster_nodes=sorted(
            {
                *cluster_nodes,
                *(item.node for item in current_running_resources),
                *(item.node for item in projected_nodes),
            }
        ),
        current_running_resources=current_running_resources,
        overlapping_approved_requests=overlap_items,
        projected_nodes=projected_nodes,
        node_scores=node_score_breakdowns,
    )


def review(
    *,
    session: Session,
    request_id: uuid.UUID,
    review_data: VMRequestReview,
    reviewer,
) -> VMRequestPublic:
    if review_data.status == "approved":
        # 要在鎖申請單列之前拿：核准會鎖重疊時段的申請，先拿列鎖再等分配鎖
        # 會和另一個正在核准的交易互相等待
        pending_capacity.lock_allocation(session)
    db_request = vm_request_repo.get_vm_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise NotFoundError(t("vm_request.not_found"))
    if db_request.status != VMRequestStatus.pending:
        raise BadRequestError(t("vm_request.already_reviewed"))

    reservation = None
    try:
        if review_data.status == "approved":
            if not db_request.start_at:
                raise BadRequestError(
                    t("vm_request.window_required_before_approval")
                )
            end_at = normalize_datetime(db_request.end_at)
            if end_at is not None and end_at <= _utc_now():
                raise BadRequestError(t("vm_request.window_already_ended"))

            reservation = _approve_and_place(
                session=session,
                db_request=db_request,
                reviewer_id=reviewer.id,
            )
            # Apply reviewer comment if provided
            if review_data.review_comment:
                db_request.review_comment = review_data.review_comment
                session.add(db_request)
                session.flush()
        else:
            vm_request_repo.update_vm_request_status(
                session=session,
                db_request=db_request,
                status=VMRequestStatus.rejected,
                reviewer_id=reviewer.id,
                review_comment=review_data.review_comment,
                assigned_node=None,
                desired_node=None,
                actual_node=None,
                placement_strategy_used=None,
                provisioning_status=VMProvisioningStatus.idle,
                provisioning_error=None,
                commit=False,
            )

        action = (
            "approved"
            if review_data.status == "approved"
            else "rejected"
        )
        details = f"Reviewed VM request {request_id}: {action}"
        if review_data.status == "approved":
            details += (
                ", reserved node "
                f"{reservation.node if reservation else db_request.assigned_node} for the approved time window"
            )
        if review_data.review_comment:
            details += f". Comment: {review_data.review_comment}"

        audit_service.log_action(
            session=session,
            user_id=reviewer.id,
            vmid=db_request.vmid,
            action="vm_request_review",
            details=details,
            commit=False,
        )
        session.commit()

        logger.info(
            f"Admin {reviewer.email} {action} VM request {request_id}"
        )
    except BadRequestError:
        session.rollback()
        raise
    except ValueError as exc:
        session.rollback()
        raise BadRequestError(str(exc)) from exc
    except Exception:
        logger.exception(
            "Failed to process review for VM request %s", request_id
        )
        session.rollback()

        raise ProvisioningError(
            t("vm_request.review_processing_failed")
        )

    refreshed = vm_request_repo.get_vm_request_by_id(
        session=session, request_id=db_request.id
    )
    # If the approved request's start window is already open, kick off
    # provisioning in the background so we don't wait for the next scheduler
    # tick (which can be up to SCHEDULER_POLL_SECONDS away).
    if (
        refreshed is not None
        and refreshed.status == VMRequestStatus.approved
        and refreshed.start_at is not None
    ):
        start_at = normalize_datetime(refreshed.start_at)
        if start_at is not None and start_at <= _utc_now():
            _submit_provision_best_effort(session, refreshed)
    return _to_public(refreshed, is_admin_viewer=is_admin(reviewer))


def _is_provisioning_in_flight(db_request: Any) -> bool:
    """clone 是否正在 worker 上跑：running 且未超過 stale 門檻。"""
    from app.services.scheduling import (
        policy as scheduling_policy,
    )

    if getattr(db_request, "provisioning_status", None) != VMProvisioningStatus.running:
        return False
    return not scheduling_policy.is_provisioning_stale(
        getattr(db_request, "provisioning_started_at", None), now=_utc_now()
    )


def _clear_leftover_before_cancel(session: Session, db_request: Any) -> bool:
    """清掉中斷的佈建留下的 PVE 機器與 IP，回傳是否可以安全地取消。

    只有曾經開始過佈建（running 且有 ``provisioning_started_at``）的單可能
    在 PVE 上留著 clone 好的機器卻沒把 vmid 寫回來；查不到 PVE、刪不掉
    機器或放不掉 IP 時回傳 False，呼叫端不要把單標成 cancelled，否則殘留
    機器與已配發的 IP 就再也沒有流程收。查不到殘留機器時回傳 True。
    """
    from app.services.network import ip_management_service
    from app.services.proxmox import provisioning_service
    from app.services.scheduling import policy as scheduling_policy
    from app.services.scheduling import support as scheduling_support

    try:
        existing = scheduling_support.find_existing_resource_for_request(
            session=session,
            request=db_request,
        )
    except ProxmoxError as exc:
        logger.warning(
            "Deferring cancel of request %s: cannot confirm whether a leftover "
            "machine exists: %s",
            getattr(db_request, "id", None),
            exc,
        )
        return False
    except Exception:
        logger.exception(
            "Deferring cancel of request %s: failed to look for a leftover machine",
            getattr(db_request, "id", None),
        )
        return False
    if existing is None:
        return True
    try:
        vmid = int(existing["vmid"])
        node = str(existing["node"])
    except (KeyError, TypeError, ValueError):
        logger.warning(
            "Deferring cancel of request %s: leftover machine entry is unusable: %s",
            getattr(db_request, "id", None),
            existing,
        )
        return False
    if not node:
        logger.warning(
            "Deferring cancel of request %s: leftover VMID %s has no node",
            getattr(db_request, "id", None),
            vmid,
        )
        return False
    hostname = getattr(db_request, "hostname", None)
    if not provisioning_service.cleanup_failed_resource(
        node,
        vmid,
        str(existing.get("type") or scheduling_policy.resource_type_for_request(db_request)),  # type: ignore[arg-type]
        name=str(hostname) if hostname else None,
    ):
        logger.warning(
            "Deferring cancel of request %s: leftover VMID %s on %s could not "
            "be removed yet",
            getattr(db_request, "id", None),
            vmid,
            node,
        )
        return False
    try:
        ip_management_service.release_ip(session, vmid)
        session.flush()
    except Exception:
        # 放 IP 失敗時回滾剛剛的變更（包含對申請單列的鎖），下一輪重試
        # 時才能重新取得鎖並再確認殘留
        session.rollback()
        logger.exception(
            "Deferring cancel of request %s: failed to release the IP of "
            "leftover VMID %s",
            getattr(db_request, "id", None),
            vmid,
        )
        return False
    return True


def cancel(

    *,
    session: Session,
    request_id: uuid.UUID,
    current_user,
) -> VMRequestPublic:
    """Cancel a VM request.

    - ``pending``: standard flow.
    - ``approved`` without ``vmid``: cancel before the resource becomes
      controllable. If the worker is mid-Proxmox-clone the clone may still
      complete; the scheduler reconciliation will then expose the live machine
      in resources. We surface 409 in that case rather than silently lying
      about the state.
    - ``approved`` with ``vmid``: rejected. The machine is already provisioned
      and the scheduler manages it through the active-approved-request list;
      cancelling here would orphan the live VM (no start window, auto-shutdown
      or lifecycle management). The resource deletion flow keeps the approval record
      intact and marks the request as no longer schedulable.
    """
    db_request = vm_request_repo.get_vm_request_by_id(
        session=session,
        request_id=request_id,
        for_update=True,
    )
    if not db_request:
        raise NotFoundError(t("vm_request.not_found"))

    require_vm_request_cancel(current_user, db_request.user_id)

    if getattr(db_request, "request_kind", None) in {"quick_template", "course"}:
        # 快速練習與課程實驗的機器是整組建立、整組回收的：單獨取消其中一張
        # 會讓 reconcile 永遠等不到全部完成，練習卡在建立中。請改走結束整組
        # 的流程，不要在這裡拆掉其中一台。
        raise BadRequestError(t("vm_request.cancel_group_managed"))

    cancellable = (
        VMRequestStatus.pending,
        VMRequestStatus.approved,
    )
    if db_request.status not in cancellable:
        raise BadRequestError(
            t("vm_request.cannot_cancel_status", status=_describe_request_status(db_request.status))
        )

    if (
        db_request.status == VMRequestStatus.approved
        and db_request.vmid is not None
    ):
        raise BadRequestError(
            t("vm_request.cancel_already_provisioned")
        )

    if (
        db_request.status == VMRequestStatus.approved
        and db_request.vmid is None
        and _is_provisioning_in_flight(db_request)
    ):
        # clone 正在 worker 上跑（DB 是唯一跨行程的證據）：這時取消會留下
        # 孤兒機器，請使用者等完成後走刪除流程。排隊中但還沒開始的任務
        # 會在開跑時看到 status != approved 自行放棄。
        raise BadRequestError(t("vm_request.cancel_provisioning_in_progress"))

    if (
        db_request.status == VMRequestStatus.approved
        and db_request.vmid is None
        and db_request.provisioning_status == VMProvisioningStatus.running
        and db_request.provisioning_started_at is not None
    ):
        # running 已超過 stale 門檻（未超過的上一段已擋下）：worker 可能在
        # clone 完成、vmid 寫回之前就中斷。取消前先清掉 PVE 殘留機器與 IP，
        # 清不掉或查不到 PVE 時不要標成 cancelled，留給下一次取消再試。
        if not _clear_leftover_before_cancel(session, db_request):
            raise BadRequestError(t("vm_request.cancel_leftover_unconfirmed"))

    vm_request_repo.update_vm_request_status(
        session=session,
        db_request=db_request,
        status=VMRequestStatus.cancelled,
        reviewer_id=current_user.id,
        review_comment=(
            "Cancelled by requester"
            if db_request.user_id == current_user.id
            else "Cancelled by admin"
        ),
        assigned_node=None,
        desired_node=None,
        actual_node=None,
        placement_strategy_used=None,
        provisioning_status=VMProvisioningStatus.idle,
        provisioning_error=None,
        commit=False,
    )

    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action="vm_request_review",
        details=f"Cancelled VM request {request_id}",
        commit=False,
    )
    session.commit()

    refreshed = vm_request_repo.get_vm_request_by_id(
        session=session,
        request_id=request_id,
    )
    return _to_public(refreshed, is_admin_viewer=is_admin(current_user))


def retry(
    *,
    session: Session,
    request_id: uuid.UUID,
    current_user,
) -> VMRequestPublic:
    """Re-fire provisioning for an approved VM request.

    Useful when the previous attempt failed (status reverted to ``approved``)
    and the user doesn't want to wait for the next scheduler tick.
    """
    db_request = vm_request_repo.get_vm_request_by_id(
        session=session, request_id=request_id, for_update=True,
    )
    if not db_request:
        raise NotFoundError(t("vm_request.not_found"))

    require_vm_request_cancel(current_user, db_request.user_id)

    if db_request.status != VMRequestStatus.approved:
        raise BadRequestError(
            t("vm_request.retry_requires_approved", status=_describe_request_status(db_request.status))
        )
    if db_request.provisioning_status != VMProvisioningStatus.failed:
        raise BadRequestError(
            t("vm_request.retry_requires_failed")
        )
    if db_request.vmid is not None:
        # 機器已建好、是之後開機失敗：failed 會讓排程當成「使用者已刪機」而跳過，
        # 永遠不再自動開機，所以要重設狀態讓 worker 與排程重新接手（只會開機，不會再 clone）。
        # 使用者刪機留下的已消耗申請不能被重試復活。
        if db_request.resource_warning in RESOURCE_DELETED_MARKERS:
            raise BadRequestError(t("vm_request.retry_already_provisioned"))
        # 申請單仍留在原擁有者名下，但機器可能已被轉移：重試只會把現在
        # 屬於別人的機器開起來，所以要重新確認呼叫者仍有這台機器的管理權
        # （管理員由 require_resource_management 內的 bypass 處理）。
        from app.services.resource.access import require_resource_management

        require_resource_management(
            session=session, user=current_user, vmid=db_request.vmid
        )
        # 一般開機經過 start_window_state 的時段檢查，重試這條路也要用同一份
        # 判斷，否則時段已結束（或還沒開始）、已到期、班級非 active 的機器
        # 照樣被開起來。
        from app.services.resource.resource_service import (
            _raise_start_blocked,
            start_window_state,
        )

        reason, _, _ = start_window_state(
            session=session, vmid=db_request.vmid, latest_request=db_request
        )
        _raise_start_blocked(reason)
        db_request.provisioning_status = VMProvisioningStatus.pending
        db_request.provisioning_error = None
        session.add(db_request)
        session.commit()
        session.refresh(db_request)
    else:
        # 還沒建好的申請時段已過，重試只會白白再 clone 一次；沿用開機
        # 時段已結束的同一則訊息擋下。
        end_at = normalize_datetime(getattr(db_request, "end_at", None))
        if end_at is not None and _utc_now() >= end_at:
            raise BadRequestError(t("resource.start_window_ended"))

    _submit_provision_best_effort(session, db_request)
    return _to_public(db_request, is_admin_viewer=is_admin(current_user))

