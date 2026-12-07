"""機器的到期：兩個時鐘、怎麼往後延、怎麼改成無期限。

一台機器有兩個會讓它「過期」的時鐘：

- ``resources.expiry_date``（TTL）：過了會通知、關機，寬限期後刪除。
- 核准使用時段的 ``vm_requests.end_at``：過了會關機，而且不能再開機。自己申請的
  機器通常只有這一個。

實際生效的到期是兩者較早的那個；兩個都沒有就是無期限。延期申請
（``spec_change_service``，要審核）與管理員直接調整（``set_by_admin``，不用審核）
都走這裡，兩條路才不會各自漏改一個時鐘。
"""

import logging
from collections.abc import Iterable
from datetime import date, datetime, timezone, tzinfo
from datetime import time as dt_time
from typing import Any
from zoneinfo import ZoneInfo

from sqlmodel import Session

from app.core.i18n import t
from app.domain.placement.window import open_ended_window_end
from app.domain.resource_markers import RESOURCE_DELETED_MARKERS
from app.exceptions import BadRequestError, ConflictError, NotFoundError
from app.models import SpecChangeRequestStatus, SpecChangeType
from app.repositories import resource as resource_repo
from app.repositories import spec_change_request as spec_request_repo
from app.repositories import vm_request as vm_request_repo
from app.schemas.resource import ResourceExpiryPublic
from app.services.resource import deletion_service, resource_service
from app.services.user import audit_service
from app.services.vm import pending_capacity
from app.utils.timeutil import normalize_datetime

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 目前的到期
# ---------------------------------------------------------------------------


def machine_request(session: Session, vmid: int) -> Any | None:
    """這台機器的使用時段看哪張申請（沒有結束時間的也算）；沒有就 None。"""
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    # 與 start_window_state 同一套規則：機器自己的來源申請優先
    request = vm_request_repo.get_window_request_for_vmid(
        session=session,
        vmid=vmid,
        source_request_id=getattr(resource, "request_id", None),
    )
    if request is None:
        return None
    # 已結案（機器刪除／轉範本）的申請保留 vmid，VMID 被新機器回收後不屬於它
    if getattr(request, "resource_warning", None) in RESOURCE_DELETED_MARKERS:
        return None
    return request


def window_request(session: Session, vmid: int) -> Any | None:
    """有結束時間的核准使用時段；機器沒有時段、或時段沒有結束時間就 None。

    自己申請的機器通常沒有 ``resources.expiry_date``，真正讓它「過期」的是
    這張申請的 ``end_at``（時段結束後 start_window_state 會擋開機）。
    """
    request = machine_request(session, vmid)
    if request is None or request.end_at is None:
        return None
    return request


def window_end_date(request: Any) -> date:
    end_at = normalize_datetime(request.end_at)
    assert end_at is not None
    return end_at.date()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _zone(name: str | None) -> tzinfo:
    """操作者的 IANA 時區；不帶是舊用戶端，以 UTC 計（文件化的預設，不是猜）。"""
    if name is None:
        return timezone.utc
    try:
        return ZoneInfo(name)
    # 跟 schema 的 require_known_timezone 同一組例外：不認得的值不能默默當成 UTC
    except (KeyError, ValueError, OSError) as exc:
        raise BadRequestError(t("availability.invalid_timezone")) from exc


def end_of_day(day: date, tz: str | None = None) -> datetime:
    """``tz`` 當地 ``day`` 那天的最後一刻（換成 UTC）。

    管理員直接調整與延期核准選的是他當地的那一天，跟申請表單選日期時存瀏覽器本地
    當天的最後一刻同一個意思；台灣選 12/20 就用到台灣 12/20 23:59:59，畫面依本地
    時區顯示也是 12/20。``tz`` 不帶時以 UTC 計。
    """
    local_end = datetime.combine(day, dt_time(23, 59, 59), tzinfo=_zone(tz))
    return local_end.astimezone(timezone.utc)


def effective_expiry(resource: Any | None, request: Any | None) -> date | None:
    """目前實際生效的到期：到期日（TTL）與核准時段迄日取較早者；兩者都沒有＝無期限。

    ``request`` 傳 ``window_request`` 的結果（沒有結束時間的時段不算到期）。
    """
    candidates: list[date] = []
    if resource is not None and resource.expiry_date is not None:
        candidates.append(resource.expiry_date)
    if request is not None:
        candidates.append(window_end_date(request))
    return min(candidates) if candidates else None


def ensure_gpu_window_free(
    session: Session, request: Any, new_end_at: datetime | None
) -> None:
    """GPU 機器的時段往後延（``new_end_at`` 為 None＝延成沒有結束時間）：多出來的
    那段不能撞到別人已核准、尚未開機的同一張 GPU 預約。

    CPU／記憶體容量交給管理員判斷（機器本來就佔著實體資源）；GPU 是獨占資源，
    被排進去的人到時會開不了機，所以申請、核准、管理員直接調整都擋。
    """
    mapping_id = str(getattr(request, "gpu_mapping_id", "") or "").strip()
    if not mapping_id:
        return
    old_end_at = normalize_datetime(request.end_at)
    assert old_end_at is not None
    conflicts = vm_request_repo.get_unprovisioned_gpu_requests_overlapping_window(
        session=session,
        gpu_mapping_id=mapping_id,
        window_start=old_end_at,
        window_end=new_end_at or open_ended_window_end(old_end_at),
        exclude_request_id=request.id,
    )
    if not conflicts:
        return
    # 對方的時段可能沒有結束時間，所以告訴使用者的是對方從哪一天開始用
    starts_on = normalize_datetime(conflicts[0].start_at)
    assert starts_on is not None
    key = (
        "spec_change.no_expiry_gpu_reserved"
        if new_end_at is None
        else "spec_change.expiry_gpu_reserved"
    )
    raise BadRequestError(t(key, date=starts_on.date().isoformat()))


# ---------------------------------------------------------------------------
# 改到期
# ---------------------------------------------------------------------------


_TTL_DELETION_WITHDRAWN = "Cancelled: the expiry was moved before the deletion started"


def _withdraw_ttl_deletion(session: Session, resource: Any) -> bool:
    """TTL 已經把這台排進刪除佇列的話，把那張刪除單收回來；收不回來回 False。

    寬限期滿時 TTL 建刪除單、把 ``scheduled_deletion_at`` 設成那一輪的時間（見
    ``lifecycle_service._apply_ttl_delete``），單要等之後的排程輪次才執行；這段期間
    到期被往後推或拿掉，只清欄位的話畫面說改好了，機器還是被刪掉。

    只收 TTL 排的單：使用者自己按刪除不會設 ``scheduled_deletion_at``；TTL 撿到使用者
    先送的單時也會設，但那張單比 TTL 記下的時間早建立，是使用者要刪的，不收。
    已經開始刪（執行端先認領了）就收不回來，回 False 由呼叫端決定拒絕或跳過這台。
    取消不 commit，跟改到期同一筆交易：其中一個失敗兩個都不算。
    """
    if resource.scheduled_deletion_at is None:
        return True
    queued = deletion_service.list_active_for_vmids(
        session=session, vmids=[resource.vmid]
    ).get(resource.vmid)
    if queued is None:
        return True
    queued_at = normalize_datetime(queued.created_at)
    scheduled_at = normalize_datetime(resource.scheduled_deletion_at)
    assert queued_at is not None and scheduled_at is not None
    if queued_at < scheduled_at:
        return True
    return deletion_service.cancel_pending(
        session, queued, reason=_TTL_DELETION_WITHDRAWN
    )


def _reset_expired_markers(resource: Any) -> None:
    """先前的到期通知、刪除排程與 TTL 關機都不再成立。"""
    resource.expiry_notified_at = None
    resource.scheduled_deletion_at = None
    if resource.auto_stop_reason == "ttl_expired":
        resource.auto_stop_at = None
        resource.auto_stop_reason = None


def _clear_expired_state(session: Session, resource: Any) -> None:
    """到期往後推或拿掉之後的收尾；已經在刪的機器整筆調整拒絕，到期不能顯示成改好了。"""
    if not _withdraw_ttl_deletion(session, resource):
        raise ConflictError(t("resource_expiry.deletion_in_progress"))
    _reset_expired_markers(resource)


def _move_window_end(
    session: Session, resource: Any, request: Any, new_end_at: datetime | None
) -> None:
    """改核准使用時段的迄點（None＝沒有結束時間）。往後延之前先確認 GPU 沒被預約。"""
    old_end_at = normalize_datetime(request.end_at)
    if old_end_at is not None and (new_end_at is None or new_end_at > old_end_at):
        ensure_gpu_window_free(session, request, new_end_at)
    request.end_at = new_end_at
    session.add(request)
    # 時段結束時排程器會排一次關機，期限就是舊的迄點（見
    # coordinator.process_due_request_stops）；迄點改了，這次關機就不成立。
    # 上課時段排的 window_grace 期限不是這個值，不會被清掉。
    if (
        old_end_at is not None
        and resource.auto_stop_reason == "window_grace"
        and normalize_datetime(resource.auto_stop_at) == old_end_at
    ):
        resource.auto_stop_at = None
        resource.auto_stop_reason = None


def extend(
    session: Session, resource: Any, requested: date, tz: str | None = None
) -> None:
    """把到期往後延到 ``requested``：到期日與核准時段都推過去。

    只往後不往前：已經比 ``requested`` 晚的那個不動；本來沒有到期日的機器也不補上
    （補了會把它拉進 TTL 的寬限刪除流程）。``tz`` 是核准者的時區，見 ``end_of_day``。
    """
    request = window_request(session, resource.vmid)
    if request is not None:
        new_end_at = end_of_day(requested, tz)
        if new_end_at > normalize_datetime(request.end_at):  # type: ignore[operator]
            _move_window_end(session, resource, request, new_end_at)
    if resource.expiry_date is not None and requested > resource.expiry_date:
        resource.expiry_date = requested
    _clear_expired_state(session, resource)
    session.add(resource)


def remove(session: Session, resource: Any) -> None:
    """改成無期限：到期日拿掉，核准使用時段也不再有結束時間。"""
    request = window_request(session, resource.vmid)
    if request is not None:
        _move_window_end(session, resource, request, None)
    resource.expiry_date = None
    _clear_expired_state(session, resource)
    session.add(resource)


def set_date(
    session: Session, resource: Any, requested: date, tz: str | None = None
) -> None:
    """把到期定在 ``requested``，可以比現在早也可以晚（管理員直接調整用）。

    機器有核准使用時段就改時段迄點（``tz`` 當地那天的最後一刻），本來有到期日的也
    一起改；兩者都沒有（不是從申請來的機器）才補上到期日，否則這台機器沒有任何
    東西會讓它過期。
    """
    request = machine_request(session, resource.vmid)
    if request is not None and request.start_at is not None:
        _move_window_end(session, resource, request, end_of_day(requested, tz))
        if resource.expiry_date is not None:
            resource.expiry_date = requested
    else:
        resource.expiry_date = requested
    _clear_expired_state(session, resource)
    session.add(resource)


def extend_class_machines(
    session: Session, resources: Iterable[Any], end_date: date
) -> list[int]:
    """班級延長：每台班級機器的到期日改成新的結束日，到期狀態一併清掉。

    TTL 排了刪除、還沒開始的收回來；已經在刪的收不回來，那幾台維持原狀（到期欄位
    不動），回傳它們的 vmid。不像單台調整整筆拒絕：一個班有很多台，不能因為其中
    幾台已經在刪，整個班級就延長不了。不 commit，交給呼叫端跟班級的修改一起成立。
    """
    deleting: list[int] = []
    for resource in resources:
        if not _withdraw_ttl_deletion(session, resource):
            deleting.append(resource.vmid)
            continue
        resource.expiry_date = end_date
        _reset_expired_markers(resource)
        session.add(resource)
    if deleting:
        logger.warning(
            "Class extension left VMIDs %s unchanged: their TTL deletion has already started",
            deleting,
        )
    return deleting


# ---------------------------------------------------------------------------
# 管理員直接調整（不用審核）
# ---------------------------------------------------------------------------


def _format(expiry: date | None) -> str:
    return expiry.isoformat() if expiry else "unlimited"


def _reject_fixed_lifetime(session: Session, resource: Any) -> None:
    """課堂機器的期限跟著班級走、快速練習機器的使用時間是固定的，都不個別調整。"""
    if resource.allocation_scope == "teaching_class":
        raise BadRequestError(t("resource_expiry.class_machine_fixed"))
    if resource_service._is_practice_resource(session, resource, None):
        raise BadRequestError(t("resource_expiry.practice_machine_fixed"))


def _supersede_pending_requests(session: Session, vmid: int) -> None:
    """管理員已經直接決定到期，這台機器還在等審核的延期申請就不用再審了。"""
    pending = spec_request_repo.get_open_spec_change_request_by_vmid(
        session=session, vmid=vmid
    )
    if (
        pending is None
        or pending.change_type != SpecChangeType.expiry
        or pending.status != SpecChangeRequestStatus.pending
    ):
        return
    pending.status = SpecChangeRequestStatus.cancelled
    pending.review_comment = "Superseded: an admin changed the expiry directly"
    pending.reviewed_at = datetime.now(timezone.utc)
    session.add(pending)


def set_by_admin(
    *,
    session: Session,
    vmid: int,
    expiry_date: date | None,
    admin: Any,
    tz: str | None = None,
) -> ResourceExpiryPublic:
    """管理員直接改一台機器的到期：給日期就定在那天，``None`` 就改成無期限。

    不經審核、立刻生效。誰可以呼叫由路由的 ``AdminUser`` 決定。``tz`` 是管理員
    所在的時區：日期是他當地的那一天，「必須在今天之後」也以他當地的今天比。
    """
    zone = _zone(tz)
    # 時段往後延會佔到之後的 GPU 預約，和核准路徑搶同一份容量
    pending_capacity.lock_allocation(session)
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise NotFoundError(t("access.resource_not_found", vmid=vmid))
    _reject_fixed_lifetime(session, resource)
    if expiry_date is not None and expiry_date <= _utc_now().astimezone(zone).date():
        raise BadRequestError(t("spec_change.expiry_must_be_future"))

    previous = effective_expiry(resource, window_request(session, vmid))
    try:
        if expiry_date is None:
            remove(session, resource)
        else:
            set_date(session, resource, expiry_date, tz)
        _supersede_pending_requests(session, vmid)
        audit_service.log_action(
            session=session,
            user_id=admin.id,
            vmid=vmid,
            action="expiry_direct_update",
            details=f"Direct expiry update: {_format(previous)} -> {_format(expiry_date)}",
            commit=False,
        )
        session.commit()
    except Exception:
        session.rollback()
        raise

    logger.info(
        "Admin %s set expiry of VMID %s to %s", admin.email, vmid, _format(expiry_date)
    )
    return ResourceExpiryPublic(vmid=vmid, expiry_date=expiry_date)
