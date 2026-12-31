import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import selectinload
from sqlmodel import Session, col, func, select

from app.domain.resource_markers import RESOURCE_DELETED_MARKERS
from app.models import VMProvisioningStatus, VMRequest, VMRequestStatus
from app.repositories import resource as resource_repo
from app.schemas import VMRequestCreate
from app.utils.hostname import to_punycode_hostname


def create_vm_request(
    *,
    session: Session,
    vm_request_in: VMRequestCreate,
    user_id: uuid.UUID,
    encrypted_password: str | None,
    password_hash: str | None = None,
    auto_decision_reason: str | None = None,
    request_kind: str | None = None,
    placement_group_id: uuid.UUID | None = None,
    commit: bool = True,
) -> VMRequest:
    """Create VM request. Password should be pre-encrypted by the service layer.

    ``password_hash`` carries a user-chosen password as a SHA-512 crypt hash
    instead; see ``services.template.password_policy`` for which one applies.

    Hostname is normalised to Punycode on creation so all downstream
    comparisons use a single canonical form.

    ``request_kind`` 明確指定時優先（Course Lab 走 "course"），
    否則依 mode 推導（quick_template / research）。
    """
    db_request = VMRequest(
        user_id=user_id,
        reason=vm_request_in.reason,
        resource_type=vm_request_in.resource_type,
        request_kind=request_kind
        or (
            "quick_template"
            if getattr(vm_request_in, "mode", "scheduled") == "quick_template"
            else "research"
        ),
        hostname=to_punycode_hostname(vm_request_in.hostname),
        cores=vm_request_in.cores,
        memory=vm_request_in.memory,
        password=encrypted_password,
        password_hash=password_hash,
        storage=vm_request_in.storage,
        environment_type=vm_request_in.environment_type,
        os_info=vm_request_in.os_info,
        expiry_date=vm_request_in.expiry_date,
        start_at=vm_request_in.start_at,
        end_at=vm_request_in.end_at,
        ostemplate=vm_request_in.ostemplate,
        rootfs_size=vm_request_in.rootfs_size,
        template_id=vm_request_in.template_id,
        disk_size=vm_request_in.disk_size,
        username=vm_request_in.username,
        gpu_mapping_id=vm_request_in.gpu_mapping_id,
        gpu_mdev_profile=getattr(vm_request_in, "gpu_mdev_profile", None),
        requested_mode=getattr(vm_request_in, "requested_mode", "manual"),
        auto_decision_reason=auto_decision_reason,
        placement_group_id=placement_group_id,
        status=VMRequestStatus.pending,
        provisioning_status=VMProvisioningStatus.idle,
        created_at=datetime.now(timezone.utc),
    )
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def get_vm_request_by_id(
    *,
    session: Session,
    request_id: uuid.UUID,
    for_update: bool = False,
    skip_locked: bool = False,
) -> VMRequest | None:
    statement = (
        select(VMRequest)
        .where(VMRequest.id == request_id)
        .options(selectinload(VMRequest.user))  # type: ignore[arg-type]
    )
    if for_update:
        statement = statement.with_for_update(skip_locked=skip_locked)
        statement = statement.execution_options(populate_existing=True)
    return session.exec(statement).first()


def get_vm_requests_by_user(
    *, session: Session, user_id: uuid.UUID, skip: int = 0, limit: int = 100
) -> tuple[list[VMRequest], int]:
    count = session.exec(
        select(func.count()).select_from(VMRequest).where(VMRequest.user_id == user_id)
    ).one()
    statement = (
        select(VMRequest)
        .where(VMRequest.user_id == user_id)
        .options(selectinload(VMRequest.user))  # type: ignore[arg-type]
        .order_by(VMRequest.created_at.desc())  # type: ignore[union-attr]
        .offset(skip)
        .limit(limit)
    )
    return list(session.exec(statement).all()), count


def get_all_vm_requests(
    *,
    session: Session,
    status: VMRequestStatus | None = None,
    skip: int = 0,
    limit: int = 100,
) -> tuple[list[VMRequest], int]:
    base = select(func.count()).select_from(VMRequest)
    if status:
        base = base.where(VMRequest.status == status)
    count = session.exec(base).one()

    statement = (
        select(VMRequest)
        .options(selectinload(VMRequest.user))  # type: ignore[arg-type]
        .order_by(VMRequest.created_at.desc())  # type: ignore[union-attr]
    )
    if status:
        statement = statement.where(VMRequest.status == status)
    return list(session.exec(statement.offset(skip).limit(limit)).all()), count


_ACTIVE_STATUSES = (VMRequestStatus.approved,)

# 終態：申請單不會再建機，建機前暫存的密碼（加密明文與雜湊）沒有保留的理由。
_TERMINAL_STATUSES = (
    VMRequestStatus.rejected,
    VMRequestStatus.cancelled,
    VMRequestStatus.expired,
)


def _drop_password_material(db_request: VMRequest) -> None:
    """清掉終態申請單上暫存的密碼欄位（與狀態變更同一個交易）。"""
    db_request.password = None
    db_request.password_hash = None


def get_approved_vm_requests_overlapping_window(
    *,
    session: Session,
    window_start: datetime,
    window_end: datetime,
) -> list[VMRequest]:
    statement = (
        select(VMRequest)
        .where(
            VMRequest.status.in_(_ACTIVE_STATUSES),
            VMRequest.provisioning_status != VMProvisioningStatus.failed,
            VMRequest.start_at.is_not(None),
            VMRequest.desired_node.is_not(None),
            VMRequest.start_at < window_end,
            sa.or_(VMRequest.end_at.is_(None), VMRequest.end_at > window_start),
        )
        .options(selectinload(VMRequest.user))  # type: ignore[arg-type]
        .order_by(VMRequest.start_at.asc(), VMRequest.reviewed_at.asc())  # type: ignore[union-attr]
    )
    return list(session.exec(statement).all())


def get_unprovisioned_gpu_requests_overlapping_window(
    *,
    session: Session,
    gpu_mapping_id: str,
    window_start: datetime,
    window_end: datetime,
    exclude_request_id: uuid.UUID | None = None,
) -> list[VMRequest]:
    """同一張 GPU、已核准但還沒開機（``vmid`` 為空）、與時段重疊的其他申請。

    延長到期日用：已開機的機器實際佔用已反映在 PVE，不算預約衝突。
    """
    statement = (
        select(VMRequest)
        .where(
            VMRequest.status.in_(_ACTIVE_STATUSES),
            VMRequest.provisioning_status != VMProvisioningStatus.failed,
            VMRequest.gpu_mapping_id == gpu_mapping_id,
            VMRequest.vmid.is_(None),
            VMRequest.start_at.is_not(None),
            VMRequest.start_at < window_end,
            sa.or_(VMRequest.end_at.is_(None), VMRequest.end_at > window_start),
        )
        .order_by(VMRequest.start_at.asc())
    )
    if exclude_request_id is not None:
        statement = statement.where(VMRequest.id != exclude_request_id)
    return list(session.exec(statement).all())


def lock_overlapping_vm_requests_for_window(
    *,
    session: Session,
    window_start: datetime,
    window_end: datetime,
    statuses: tuple[VMRequestStatus, ...] = (
        VMRequestStatus.pending,
        VMRequestStatus.approved,
    ),
) -> list[VMRequest]:
    statement = (
        select(VMRequest)
        .where(
            VMRequest.status.in_(statuses),
            VMRequest.provisioning_status != VMProvisioningStatus.failed,
            VMRequest.start_at.is_not(None),
            VMRequest.start_at < window_end,
            sa.or_(VMRequest.end_at.is_(None), VMRequest.end_at > window_start),
        )
        .options(selectinload(VMRequest.user))  # type: ignore[arg-type]
        .order_by(
            VMRequest.start_at.asc(),  # type: ignore[union-attr]
            VMRequest.created_at.asc(),  # type: ignore[union-attr]
            VMRequest.id.asc(),
        )
        .with_for_update()
    )
    return list(session.exec(statement).all())


def update_vm_request_status(
    *,
    session: Session,
    db_request: VMRequest,
    status: VMRequestStatus,
    reviewer_id: uuid.UUID,
    review_comment: str | None = None,
    vmid: int | None = None,
    assigned_node: str | None = None,
    desired_node: str | None = None,
    actual_node: str | None = None,
    placement_strategy_used: str | None = None,
    provisioning_status: VMProvisioningStatus | None = None,
    provisioning_error: str | None = None,
    commit: bool = True,
) -> VMRequest:
    db_request.status = status
    if status in _TERMINAL_STATUSES:
        _drop_password_material(db_request)
    db_request.reviewer_id = reviewer_id
    db_request.review_comment = review_comment
    db_request.reviewed_at = datetime.now(timezone.utc)
    if vmid is not None:
        db_request.vmid = vmid
    if assigned_node is not None:
        db_request.assigned_node = assigned_node
    if desired_node is not None:
        db_request.desired_node = desired_node
    if actual_node is not None:
        db_request.actual_node = actual_node
    if placement_strategy_used is not None:
        db_request.placement_strategy_used = placement_strategy_used
    if provisioning_status is not None:
        db_request.provisioning_status = provisioning_status
    db_request.provisioning_error = provisioning_error
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def update_vm_request_provisioning(
    *,
    session: Session,
    db_request: VMRequest,
    vmid: int | None,
    assigned_node: str | None = None,
    desired_node: str | None = None,
    actual_node: str | None = None,
    placement_strategy_used: str | None = None,
    provisioning_status: VMProvisioningStatus | None = None,
    provisioning_error: str | None = None,
    commit: bool = True,
) -> VMRequest:
    if vmid is not None:
        db_request.vmid = vmid
    db_request.assigned_node = assigned_node
    db_request.desired_node = (
        desired_node if desired_node is not None else assigned_node
    )
    if actual_node is not None:
        db_request.actual_node = actual_node
    db_request.placement_strategy_used = placement_strategy_used
    if provisioning_status is not None:
        db_request.provisioning_status = provisioning_status
    db_request.provisioning_error = provisioning_error
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def clear_vm_request_provisioning(
    *,
    session: Session,
    db_request: VMRequest,
    commit: bool = True,
) -> VMRequest:
    stale_vmid = db_request.vmid
    db_request.vmid = None
    db_request.assigned_node = None
    db_request.desired_node = None
    db_request.actual_node = None
    db_request.placement_strategy_used = None
    db_request.provisioning_status = VMProvisioningStatus.idle
    db_request.provisioning_error = None
    session.add(db_request)
    if stale_vmid is not None:
        resource_repo.delete_resource(
            session=session,
            vmid=stale_vmid,
            commit=False,
        )
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def get_latest_approved_vm_request_by_vmid(
    *, session: Session, vmid: int
) -> VMRequest | None:
    statement = (
        select(VMRequest)
        .where(
            VMRequest.vmid == vmid,
            VMRequest.status.in_(_ACTIVE_STATUSES),
            _not_closed(),
        )
        .options(selectinload(VMRequest.user))  # type: ignore[arg-type]
        .order_by(VMRequest.reviewed_at.desc(), VMRequest.created_at.desc())  # type: ignore[union-attr]
    )
    return session.exec(statement).first()


def _not_closed() -> Any:
    """申請單沒有「機器已刪除／轉範本」的結案標記。

    結案的申請仍是 approved、也保留 vmid（稽核用）；PVE 會把同一個 VMID 配給
    下一台新機器，查那台新機器的使用時段時不能拿到它。
    """
    return sa.or_(
        col(VMRequest.resource_warning).is_(None),
        col(VMRequest.resource_warning).not_in(sorted(RESOURCE_DELETED_MARKERS)),
    )


def get_window_request_for_vmid(
    *,
    session: Session,
    vmid: int,
    source_request_id: uuid.UUID | None = None,
) -> VMRequest | None:
    """這台機器的使用時段要看哪張申請單。

    機器有來源申請（``resources.request_id``）就用它；沒有（或那張單已不指向
    這個 VMID）才找同 VMID 最新、尚未結案的 approved 申請。只看 VMID 的話，
    VMID 被回收給新機器後會拿到前一台已結案的申請。
    """
    if source_request_id is not None:
        source = session.get(VMRequest, source_request_id)
        if source is not None and source.vmid == vmid:
            return source
    statement = (
        select(VMRequest)
        .where(
            VMRequest.vmid == vmid,
            col(VMRequest.status).in_(_ACTIVE_STATUSES),
            _not_closed(),
        )
        .order_by(col(VMRequest.reviewed_at).desc(), col(VMRequest.created_at).desc())
    )
    return session.exec(statement).first()


def get_latest_approved_vm_requests_by_vmids(
    *, session: Session, vmids: Iterable[int], skip_closed: bool = False
) -> dict[int, VMRequest]:
    """get_latest_approved_vm_request_by_vmid 的批次版（不預載 user）。

    ``skip_closed`` 排除已結案（機器刪除／轉範本）的申請，查使用時段時用。
    """
    wanted = {vmid for vmid in vmids if vmid is not None}
    if not wanted:
        return {}
    statement = (
        select(VMRequest)
        .where(
            col(VMRequest.vmid).in_(wanted),
            VMRequest.status.in_(_ACTIVE_STATUSES),
        )
        .order_by(VMRequest.reviewed_at.desc(), VMRequest.created_at.desc())  # type: ignore[union-attr]
    )
    if skip_closed:
        statement = statement.where(_not_closed())
    latest: dict[int, VMRequest] = {}
    for request in session.exec(statement).all():
        if request.vmid is not None:
            latest.setdefault(request.vmid, request)
    return latest


def list_active_approved_vm_requests(
    *,
    session: Session,
    at_time: datetime,
) -> list[VMRequest]:
    statement = (
        select(VMRequest)
        .where(
            VMRequest.status.in_(_ACTIVE_STATUSES),
            VMRequest.provisioning_status != VMProvisioningStatus.failed,
            VMRequest.start_at.is_not(None),
            VMRequest.start_at <= at_time,
            sa.or_(VMRequest.end_at.is_(None), VMRequest.end_at > at_time),
        )
        .options(selectinload(VMRequest.user))  # type: ignore[arg-type]
        .order_by(
            VMRequest.start_at.asc(),  # type: ignore[union-attr]
            VMRequest.reviewed_at.asc(),  # type: ignore[union-attr]
            VMRequest.created_at.asc(),  # type: ignore[union-attr]
        )
    )
    return list(session.exec(statement).all())


def list_expired_pending_vm_requests(
    *,
    session: Session,
    at_time: datetime,
    limit: int = 100,
) -> list[VMRequest]:
    """Pending requests whose usage window has already ended.

    ``end_at IS NULL`` means an open-ended (immediate-mode) request, which
    never expires. Rows are locked with SKIP LOCKED so concurrent scheduler
    ticks pick disjoint batches instead of blocking on each other.
    """
    statement = (
        select(VMRequest)
        .where(
            VMRequest.status == VMRequestStatus.pending,
            VMRequest.end_at.is_not(None),  # type: ignore[union-attr]
            VMRequest.end_at <= at_time,  # type: ignore[operator]
        )
        .order_by(VMRequest.end_at.asc())  # type: ignore[union-attr]
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list(session.exec(statement).all())


def list_expired_unprovisioned_approved_vm_requests(
    *,
    session: Session,
    at_time: datetime,
    limit: int = 100,
) -> list[VMRequest]:
    """Approved requests whose usage window ended before a machine was provisioned.

    The scheduler only provisions inside the window, so these never become a
    machine; left alone they reserve quota forever. ``end_at IS NULL``
    (open-ended immediate mode) never expires. Requests that already have a
    vmid are managed by ``process_due_request_stops`` and are not returned.
    Rows are locked with SKIP LOCKED like the pending variant.
    """
    statement = (
        select(VMRequest)
        .where(
            VMRequest.status == VMRequestStatus.approved,
            col(VMRequest.vmid).is_(None),
            col(VMRequest.end_at).is_not(None),
            col(VMRequest.end_at) <= at_time,
        )
        .order_by(col(VMRequest.end_at).asc())
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return list(session.exec(statement).all())


def mark_vm_request_expired(
    *,
    session: Session,
    db_request: VMRequest,
    commit: bool = True,
) -> VMRequest:
    """Mark a request expired without touching any review field.

    ``reviewer_id`` / ``reviewed_at`` / ``review_comment`` are deliberately
    left alone: nobody reviewed this request, so no review trace should be
    fabricated. This is why ``update_vm_request_status`` cannot be reused —
    it requires a ``reviewer_id`` and always overwrites ``reviewed_at``.
    """
    db_request.status = VMRequestStatus.expired
    _drop_password_material(db_request)
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request
