import uuid
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import ColumnElement, and_, or_
from sqlalchemy.orm import selectinload
from sqlmodel import Session, col, func, select

from app.models import (
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
)
from app.repositories.resource import linked_resource_vmid

# 一張顯卡：(mapping_id, mdev_profile)；passthrough 的 mdev_profile 是 None
GpuRow = tuple[str, str | None]


def _new_gpu_rows(
    request_id: uuid.UUID, side: SpecChangeGpuSide, gpus: Sequence[GpuRow]
) -> list[SpecChangeRequestGpu]:
    return [
        SpecChangeRequestGpu(
            request_id=request_id,
            side=SpecChangeGpuSide(side).value,
            position=position,
            mapping_id=mapping_id,
            mdev_profile=mdev_profile,
        )
        for position, (mapping_id, mdev_profile) in enumerate(gpus)
    ]


def gpu_rows(request: SpecChangeRequest, side: SpecChangeGpuSide) -> list[GpuRow]:
    """申請單某一側的顯卡清單，依 position 由小到大。"""
    value = SpecChangeGpuSide(side).value
    rows = sorted(
        (row for row in request.gpus if row.side == value),
        key=lambda row: row.position,
    )
    return [(row.mapping_id, row.mdev_profile) for row in rows]


def create_spec_change_request(
    *,
    session: Session,
    user_id: uuid.UUID,
    vmid: int,
    change_type: str,
    reason: str,
    current_cpu: int | None = None,
    current_memory: int | None = None,
    current_disk: int | None = None,
    requested_cpu: int | None = None,
    requested_memory: int | None = None,
    requested_disk: int | None = None,
    current_expiry_date: date | None = None,
    requested_expiry_date: date | None = None,
    requested_no_expiry: bool = False,
    target_node: str | None = None,
    target_storage: str | None = None,
    direct: bool = False,
    status: SpecChangeRequestStatus = SpecChangeRequestStatus.pending,
    reviewer_id: uuid.UUID | None = None,
    current_gpus: Sequence[GpuRow] = (),
    requested_gpus: Sequence[GpuRow] = (),
    commit: bool = True,
) -> SpecChangeRequest:
    """建立申請單。管理員直接調整時以 ``status=approved`` 建，審核時間一併寫入。"""
    now = datetime.now(timezone.utc)
    status = SpecChangeRequestStatus(status)
    db_request = SpecChangeRequest(
        vmid=vmid,
        resource_vmid=linked_resource_vmid(session, vmid),
        user_id=user_id,
        change_type=change_type,
        reason=reason,
        current_cpu=current_cpu,
        current_memory=current_memory,
        current_disk=current_disk,
        requested_cpu=requested_cpu,
        requested_memory=requested_memory,
        requested_disk=requested_disk,
        current_expiry_date=current_expiry_date,
        requested_expiry_date=requested_expiry_date,
        requested_no_expiry=requested_no_expiry,
        target_node=target_node,
        target_storage=target_storage,
        direct=direct,
        status=status,
        reviewer_id=reviewer_id,
        reviewed_at=now if status == SpecChangeRequestStatus.approved else None,
        created_at=now,
    )
    db_request.gpus = [
        *_new_gpu_rows(db_request.id, SpecChangeGpuSide.current, current_gpus),
        *_new_gpu_rows(db_request.id, SpecChangeGpuSide.requested, requested_gpus),
    ]
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def get_spec_change_request_by_id(
    *, session: Session, request_id: uuid.UUID, for_update: bool = False
) -> SpecChangeRequest | None:
    statement = (
        select(SpecChangeRequest)
        .options(selectinload(SpecChangeRequest.user))
        .options(selectinload(SpecChangeRequest.reviewer))
        .options(selectinload(SpecChangeRequest.cancelled_by))
        .where(SpecChangeRequest.id == request_id)
    )
    if for_update:
        statement = statement.with_for_update()
        # 呼叫端可能已在同一個 session 載入過同一筆（例如 _leased_cancel
        # 先無鎖讀一次再加鎖重讀）：不加 populate_existing，identity map
        # 會回傳舊物件，鎖後的再檢查看到的還是等鎖前的狀態。
        # session.exec 預設 autoflush，未 flush 的修改會先寫進去再重讀。
        statement = statement.execution_options(populate_existing=True)
    return session.exec(statement).first()


# 「處理中」＝待審核，或已核准但申請人尚未套用完成。同一台機器同時只能有一張，
# 否則兩張以快照計算的磁碟增量會疊加（A 100→200 核准後，B 100→150 會再 +50）。
def _open_request_filter() -> ColumnElement[bool]:
    return or_(
        col(SpecChangeRequest.status) == SpecChangeRequestStatus.pending,
        and_(
            col(SpecChangeRequest.status) == SpecChangeRequestStatus.approved,
            col(SpecChangeRequest.applied_at).is_(None),
        ),
    )


def get_open_spec_change_request_by_vmid(
    *, session: Session, vmid: int
) -> SpecChangeRequest | None:
    # 用 resource_vmid 比對：機器刪掉（或轉範本）後 VMID 會被新機器回收，
    # 舊機器的申請 resource_vmid 已被 SET NULL（或本來就沒連結），
    # 不該擋住拿到同一個 VMID 的新機器。
    statement = (
        select(SpecChangeRequest)
        .options(selectinload(SpecChangeRequest.user))
        .where(SpecChangeRequest.resource_vmid == vmid)
        .where(_open_request_filter())
        .order_by(SpecChangeRequest.created_at.desc())
    )
    return session.exec(statement).first()


def cancel_open_spec_change_requests_for_vmid(
    *,
    session: Session,
    vmid: int,
    comment: str,
    commit: bool = True,
    lock_minutes: Callable[[str | None], int] | None = None,
    cancel_in_flight: bool = False,
) -> int:
    """Cancel open requests except attempts still inside their apply lock.

    ``apply_started_at`` alone does not prove that PVE work is still running:
    crashed and lock-expired attempts must remain cancellable.  GPU move requests
    can supply their longer lock period through ``lock_minutes``.

    ``cancel_in_flight`` is for the machine itself going away (deleted or
    converted to a template): the caller already holds the operation lease, so
    no apply can still be running under it, and a timestamp-only in-flight
    attempt must not be left behind to block a later machine that reuses the
    VMID.  Ownership transfers keep the default and spare in-flight applies.
    """
    if lock_minutes is None:
        def default_lock_minutes(_target_node: str | None) -> int:
            return 30

        lock_minutes = default_lock_minutes
    statement = (
        select(SpecChangeRequest)
        .where(SpecChangeRequest.vmid == vmid)
        .where(_open_request_filter())
    )
    rows = list(session.exec(statement).all())
    now = datetime.now(timezone.utc)
    cancellable = []
    for row in rows:
        started = row.apply_started_at
        in_flight = False
        if (
            not cancel_in_flight
            and started is not None
            and row.apply_error is None
        ):
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            in_flight = now - started < timedelta(
                minutes=lock_minutes(row.target_node)
            )
        if not in_flight:
            cancellable.append(row)
    for row in cancellable:
        row.status = SpecChangeRequestStatus.cancelled
        # 取消後不再重試套用，待開機標記也一併清掉。
        row.apply_restart_pending = False
        # Keep the original review actor and timestamp.  The cancellation marker
        # remains in review_comment for older clients, while the new fields give
        # current clients an explicit, separate cancellation record.
        row.review_comment = comment
        row.cancelled_at = now
        row.cancel_comment = comment
        session.add(row)
    if cancellable:
        if commit:
            session.commit()
        else:
            session.flush()
    return len(cancellable)


def get_spec_change_requests_by_user(
    *, session: Session, user_id: uuid.UUID, skip: int = 0, limit: int = 100
) -> tuple[list[SpecChangeRequest], int]:
    count = session.exec(
        select(func.count())
        .select_from(SpecChangeRequest)
        .where(SpecChangeRequest.user_id == user_id)
    ).one()
    statement = (
        select(SpecChangeRequest)
        .options(selectinload(SpecChangeRequest.user))
        .options(selectinload(SpecChangeRequest.reviewer))
        .options(selectinload(SpecChangeRequest.cancelled_by))
        .options(selectinload(SpecChangeRequest.gpus))
        .where(SpecChangeRequest.user_id == user_id)
        .order_by(SpecChangeRequest.created_at.desc())
        .offset(skip)
        .limit(limit)
    )
    return list(session.exec(statement).all()), count


def get_all_spec_change_requests(
    *,
    session: Session,
    skip: int = 0,
    limit: int = 100,
    status: SpecChangeRequestStatus | str | None = None,
    vmid: int | None = None,
) -> tuple[list[SpecChangeRequest], int]:
    filters = []
    if status is not None:
        if isinstance(status, str):
            status = SpecChangeRequestStatus(status)
        filters.append(SpecChangeRequest.status == status)
    if vmid is not None:
        filters.append(SpecChangeRequest.vmid == vmid)

    count_statement = select(func.count()).select_from(SpecChangeRequest)
    for f in filters:
        count_statement = count_statement.where(f)
    count = session.exec(count_statement).one()

    statement = (
        select(SpecChangeRequest)
        .options(selectinload(SpecChangeRequest.user))
        .options(selectinload(SpecChangeRequest.reviewer))
        .options(selectinload(SpecChangeRequest.cancelled_by))
        .options(selectinload(SpecChangeRequest.gpus))
        .order_by(SpecChangeRequest.created_at.desc())
    )
    for f in filters:
        statement = statement.where(f)
    statement = statement.offset(skip).limit(limit)
    return list(session.exec(statement).all()), count


def update_spec_change_request_status(
    *,
    session: Session,
    request_id: uuid.UUID,
    status: SpecChangeRequestStatus | str,
    reviewer_id: uuid.UUID,
    review_comment: str | None = None,
    commit: bool = True,
) -> SpecChangeRequest:
    if isinstance(status, str):
        status = SpecChangeRequestStatus(status)
    db_request = get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise ValueError(f"Spec change request {request_id} not found")
    db_request.status = status
    db_request.reviewer_id = reviewer_id
    db_request.review_comment = review_comment
    db_request.reviewed_at = datetime.now(timezone.utc)
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def update_spec_change_current_specs(
    *,
    session: Session,
    request_id: uuid.UUID,
    current_cpu: int | None,
    current_memory: int | None,
    current_disk: int | None,
    commit: bool = True,
) -> SpecChangeRequest:
    """用 Proxmox 上實際生效的值覆寫建立時的「目前規格」快照。"""
    db_request = get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise ValueError(f"Spec change request {request_id} not found")
    db_request.current_cpu = current_cpu
    db_request.current_memory = current_memory
    db_request.current_disk = current_disk
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def mark_spec_change_apply_started(
    *, session: Session, request_id: uuid.UUID, commit: bool = True
) -> SpecChangeRequest:
    db_request = get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise ValueError(f"Spec change request {request_id} not found")
    db_request.apply_started_at = datetime.now(timezone.utc)
    db_request.apply_error = None
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def set_spec_change_apply_restart_pending(
    *,
    session: Session,
    request_id: uuid.UUID,
    pending: bool,
    commit: bool = True,
) -> SpecChangeRequest:
    """記錄／清除「平台已關機、套用結束後待開機」。

    送出關機之前以 ``pending=True`` 寫入並提交，行程中斷後重試時仍看得到；
    成功開回來或確認不該開時以 ``pending=False`` 清掉。"""
    db_request = get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise ValueError(f"Spec change request {request_id} not found")
    db_request.apply_restart_pending = pending
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def mark_spec_change_applied(
    *,
    session: Session,
    request_id: uuid.UUID,
    warning: str | None = None,
    commit: bool = True,
) -> SpecChangeRequest:
    """規格已寫進 Proxmox。``warning`` 用於「已套用但自動開機失敗」這類
    不影響套用結果、但使用者必須知道的情況。套用已完成，待開機標記不再
    需要，一併清掉（開機失敗已寫在 ``warning`` 裡）。"""
    db_request = get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise ValueError(f"Spec change request {request_id} not found")
    db_request.applied_at = datetime.now(timezone.utc)
    db_request.apply_error = warning
    db_request.apply_restart_pending = False
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


def mark_spec_change_apply_failed(
    *,
    session: Session,
    request_id: uuid.UUID,
    error: str,
    restart_pending: bool | None = None,
    commit: bool = True,
) -> SpecChangeRequest:
    db_request = get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise ValueError(f"Spec change request {request_id} not found")
    db_request.apply_error = error[:2000]
    # ``restart_pending`` 未給時保留現值：失敗後開機也失敗的機器仍待開機，
    # 重試要靠標記知道；已開回來或確認不該開時呼叫端傳 False 清掉。
    if restart_pending is not None:
        db_request.apply_restart_pending = restart_pending
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_request)
    return db_request


# ---------------------------------------------------------------------------
# 顯卡調整（change_type=gpu）
# ---------------------------------------------------------------------------


def replace_spec_change_gpus(
    *,
    session: Session,
    request_id: uuid.UUID,
    side: SpecChangeGpuSide,
    gpus: Sequence[GpuRow],
    commit: bool = True,
) -> None:
    """把申請單某一側的顯卡清單整份換掉，另一側不動。"""
    db_request = get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise ValueError(f"Spec change request {request_id} not found")
    value = SpecChangeGpuSide(side).value
    db_request.gpus = [row for row in db_request.gpus if row.side != value]
    # 先把舊的刪掉再寫新的：同一次 flush 裡 SQLAlchemy 先 INSERT 後 DELETE，
    # 位置相同就會撞 uq_spec_change_request_gpus_slot
    session.flush()
    db_request.gpus.extend(_new_gpu_rows(db_request.id, SpecChangeGpuSide(side), gpus))
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()


def set_spec_change_target_node(
    *,
    session: Session,
    request_id: uuid.UUID,
    target_node: str | None,
    commit: bool = True,
) -> None:
    db_request = get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise ValueError(f"Spec change request {request_id} not found")
    db_request.target_node = target_node
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()


def set_spec_change_target_storage(
    *,
    session: Session,
    request_id: uuid.UUID,
    target_storage: str | None,
    commit: bool = True,
) -> None:
    db_request = get_spec_change_request_by_id(
        session=session, request_id=request_id, for_update=True
    )
    if not db_request:
        raise ValueError(f"Spec change request {request_id} not found")
    db_request.target_storage = target_storage
    session.add(db_request)
    if commit:
        session.commit()
    else:
        session.flush()


def get_applying_gpu_request_by_vmid(
    *, session: Session, vmid: int, lock_minutes: Callable[[str | None], int]
) -> SpecChangeRequest | None:
    """這台機器正在套用中的顯卡調整：已核准、開始套用了、還沒成功也還沒失敗，
    而且還在它自己的鎖定期內。超過時間的視為中斷，不再擋其他操作。

    ``lock_minutes(target_node)`` 回這張申請的鎖定分鐘數（要搬移的比較長），
    所以時間在 Python 端逐張比，不放進 SQL。符合的有多張時回最近開始套用的。

    用 ``resource_vmid`` 比對：機器刪掉後 VMID 被新機器拿去，舊機器的申請
    ``resource_vmid`` 已被 SET NULL，不會擋到新機器。"""
    statement = (
        select(SpecChangeRequest)
        .where(SpecChangeRequest.resource_vmid == vmid)
        .where(SpecChangeRequest.change_type == SpecChangeType.gpu)
        .where(SpecChangeRequest.status == SpecChangeRequestStatus.approved)
        .where(col(SpecChangeRequest.apply_started_at).is_not(None))
        .where(col(SpecChangeRequest.applied_at).is_(None))
        .where(col(SpecChangeRequest.apply_error).is_(None))
        .order_by(col(SpecChangeRequest.apply_started_at).desc())
    )
    now = datetime.now(timezone.utc)
    for request in session.exec(statement).all():
        started = request.apply_started_at
        if started is None:
            continue
        if started.tzinfo is None:
            # SQLite 讀回來是 naive；資料庫裡存的一律是 UTC
            started = started.replace(tzinfo=timezone.utc)
        if now - started < timedelta(minutes=lock_minutes(request.target_node)):
            return request
    return None


def get_latest_applied_gpu_request(
    *, session: Session, vmid: int
) -> SpecChangeRequest | None:
    """這台機器最近一次套用成功的顯卡調整（它的 requested＝應該掛的顯卡）。

    用 ``resource_vmid`` 比對：機器刪掉後 VMID 被新機器拿去，舊機器的申請
    ``resource_vmid`` 已被 SET NULL，不會算到新機器頭上。"""
    statement = (
        select(SpecChangeRequest)
        .options(selectinload(SpecChangeRequest.gpus))
        .where(SpecChangeRequest.resource_vmid == vmid)
        .where(SpecChangeRequest.change_type == SpecChangeType.gpu)
        .where(col(SpecChangeRequest.applied_at).is_not(None))
        .order_by(col(SpecChangeRequest.applied_at).desc())
    )
    return session.exec(statement).first()


def get_approved_unapplied_gpu_requests(
    *, session: Session, exclude_request_id: uuid.UUID | None = None
) -> list[SpecChangeRequest]:
    """已核准、還沒套用、機器還在的顯卡調整（顯卡名額與搬移的帳本用）。"""
    statement = (
        select(SpecChangeRequest)
        .options(selectinload(SpecChangeRequest.gpus))
        .where(SpecChangeRequest.change_type == SpecChangeType.gpu)
        .where(SpecChangeRequest.status == SpecChangeRequestStatus.approved)
        .where(col(SpecChangeRequest.applied_at).is_(None))
        .where(col(SpecChangeRequest.resource_vmid).is_not(None))
        .order_by(col(SpecChangeRequest.created_at))
    )
    if exclude_request_id is not None:
        statement = statement.where(SpecChangeRequest.id != exclude_request_id)
    return list(session.exec(statement).all())
