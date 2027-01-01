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
import uuid
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone, tzinfo
from datetime import time as dt_time
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm.attributes import set_committed_value
from sqlmodel import Session, select

from app.core.i18n import t
from app.domain.placement.window import open_ended_window_end
from app.domain.resource_markers import RESOURCE_DELETED_MARKERS
from app.exceptions import BadRequestError, ConflictError, NotFoundError
from app.models import Resource, SpecChangeRequestStatus, SpecChangeType
from app.repositories import resource as resource_repo
from app.repositories import spec_change_request as spec_request_repo
from app.repositories import vm_request as vm_request_repo
from app.schemas.resource import ResourceExpiryPublic
from app.services.proxmox import gpu_assignment_service, proxmox_service
from app.services.resource import deletion_service, resource_service
from app.services.scheduling.recurrence import get_schedule_policy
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


def window_end_date(request: Any, tz: str | None = None) -> date:
    """時段迄點是操作者當地哪一天（``tz`` 不帶以 UTC 計，見 ``_zone``）。

    ``end_at`` 存的是 UTC：表單選當地 00:00 開始的時段，換成 UTC 是前一天，
    直接取 UTC 日期會少報一天（見 ``ensure_gpu_window_free`` 的衝突訊息）。
    """
    end_at = normalize_datetime(request.end_at)
    assert end_at is not None
    return end_at.astimezone(_zone(tz)).date()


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
    這是核准使用時段的迄點；``expiry_date``（TTL）的界線是當天 00:00 UTC，見
    ``lifecycle_policy.expiry_datetime``，兩者都有時以較早的為準。
    """
    local_end = datetime.combine(day, dt_time(23, 59, 59), tzinfo=_zone(tz))
    return local_end.astimezone(timezone.utc)


def effective_expiry(
    resource: Any | None, request: Any | None, tz: str | None = None
) -> date | None:
    """目前實際生效的到期：到期日（TTL）與核准時段迄日取較早者；兩者都沒有＝無期限。

    ``request`` 傳 ``window_request`` 的結果（沒有結束時間的時段不算到期）。
    時段迄日按 ``tz``（操作者的時區）換算，不帶以 UTC 計（見 ``window_end_date``）。
    """
    candidates: list[date] = []
    if resource is not None and resource.expiry_date is not None:
        candidates.append(resource.expiry_date)
    if request is not None:
        candidates.append(window_end_date(request, tz))
    return min(candidates) if candidates else None


def _local_date(value: datetime, tz: str | None) -> date:
    """UTC 時間在操作者（``tz``）當地是哪一天；不帶以 UTC 計。"""
    return value.astimezone(_zone(tz)).date()


def _attached_gpu_specs(vmid: int) -> tuple[str, list[Any]]:
    """這台現在掛的顯卡（mapping 與 mdev 規格）與它所在的節點。

    讀不到 PVE 時例外往上拋，不可當成沒掛卡而放行。LXC 不掛顯卡，回空清單。
    """
    info = proxmox_service.find_resource(vmid, strict=True)
    if info.get("type") != "qemu":
        return str(info.get("node", "")), []
    node = str(info["node"])
    return node, list(gpu_assignment_service.list_vm_gpus(node, vmid))


def _gpu_fits_after_extension(
    session: Session,
    *,
    vmid: int,
    mapping_id: str,
    node: str,
    specs: list[Any],
    window: tuple[datetime, datetime],
    exclude_request_id: uuid.UUID | None,
) -> bool:
    """把這台延到 ``window`` 後，它的卡在自己節點上還放得下嗎？

    mapping 是一組名額（可能有多張實體卡、分散在多個節點，或可切成多份的
    vGPU），所以不能只要有重疊預約就擋：用 ``free_slots_by_node`` 扣掉
    PVE 已用、時段內未建機的申請與已核准未套用的預留，再扣這台自己掛的
    每一張（``requested``），剩餘量不為負才放得下。對方排在別的節點時
    不扣本節點；用量讀不到時例外往上拋，不可當成有空位。
    """
    # 本節點用量不明時 free_slots_by_node 回負數，與真的滿了無法區分，
    # 先說明讀不到、請稍後再試，不說成顯卡已被預約
    if node in gpu_assignment_service.usage_unreadable_nodes(node):
        raise BadRequestError(t("gpu_change.usage_unreadable", node=node))
    requested = [
        gpu_assignment_service.GpuSpec(spec.mapping_id, spec.mdev_profile)
        for spec in specs
        if spec.mapping_id == mapping_id
    ] or [gpu_assignment_service.GpuSpec(mapping_id)]
    free = gpu_assignment_service.free_slots_by_node(
        mapping_id,
        session=session,
        node=node,
        vmid=vmid,
        window=window,
        exclude_vm_request_id=exclude_request_id,
        requested=requested,
    )
    return free.get(node, -1) >= 0


def ensure_gpu_window_free(
    session: Session,
    *,
    vmid: int,
    old_end_at: datetime,
    new_end_at: datetime | None,
    exclude_request_id: uuid.UUID | None = None,
    tz: str | None = None,
) -> None:
    """機器的使用時間從 ``old_end_at`` 往後延到 ``new_end_at``（None＝延成沒有結束
    時間）：多出來的那段不能撞到別人已核准、尚未開機的同一張 GPU 預約。

    看的是 PVE 上這台現在掛的每一張卡（``gpu_assignment_service.attached_mapping_ids``），
    不看開通它的申請單：顯卡可以事後加、換、拔。讀不到 PVE 時例外往上拋，不可當成
    沒掛卡而放行。``exclude_request_id`` 是這台自己的申請。

    CPU／記憶體容量交給管理員判斷（機器本來就佔著實體資源）；GPU 要看名額：
    mapping 有剩餘名額時別人的預約不擋，真的放不下才擋（見
    ``_gpu_fits_after_extension``），所以申請、核准、管理員直接調整都走同一套。
    訊息裡對方從哪天開始用按 ``tz``（操作者的時區）換算，不帶以 UTC 計。
    要從哪裡開始算由 ``ensure_extension_gpu_free`` 決定，呼叫端一律經過它。
    """
    mapping_ids = sorted(set(gpu_assignment_service.attached_mapping_ids(vmid)))
    if not mapping_ids:
        return
    window_start = normalize_datetime(old_end_at)
    assert window_start is not None
    window_end = new_end_at or open_ended_window_end(window_start)
    # 對方的時段可能沒有結束時間，所以告訴使用者的是對方從哪一天開始用；
    # 掛了好幾張卡時報最早撞到的那一筆（每張卡的查詢依開始時間排序）
    conflicting: dict[str, date] = {}
    for mapping_id in mapping_ids:
        conflicts = vm_request_repo.get_unprovisioned_gpu_requests_overlapping_window(
            session=session,
            gpu_mapping_id=mapping_id,
            window_start=window_start,
            window_end=window_end,
            exclude_request_id=exclude_request_id,
        )
        if not conflicts:
            continue
        first_start = normalize_datetime(conflicts[0].start_at)
        assert first_start is not None
        conflicting[mapping_id] = _local_date(first_start, tz)
    if not conflicting:
        return
    node, specs = _attached_gpu_specs(vmid)
    blocked_dates = [
        conflicting[mapping_id]
        for mapping_id in sorted(conflicting)
        if not _gpu_fits_after_extension(
            session,
            vmid=vmid,
            mapping_id=mapping_id,
            node=node,
            specs=specs,
            window=(window_start, window_end),
            exclude_request_id=exclude_request_id,
        )
    ]
    if not blocked_dates:
        return
    key = (
        "spec_change.no_expiry_gpu_reserved"
        if new_end_at is None
        else "spec_change.expiry_gpu_reserved"
    )
    raise BadRequestError(t(key, date=min(blocked_dates).isoformat()))


def _window_end_at(request: Any | None) -> datetime | None:
    """申請的時段迄點；沒有申請或時段沒有結束時間時 None。"""
    return normalize_datetime(request.end_at) if request is not None else None


def _expiry_day_end(day: date, tz: str | None, *, latest: bool) -> datetime:
    """到期日那天結束的時刻（顯卡預約檢查用）。

    事後加上的卡，佔用（``gpu_change_planner.occupancy_window``）算到 UTC 那天的
    最後一刻（``end_of_day(day)``）；操作者選的卻是他當地的那一天
    （``end_of_day(day, tz)``），兩者最多差十幾個小時。起點（修改前）取較早的：
    比佔用的結束晚的話（時區在 UTC 以西時帶 ``tz`` 的那個比較晚），中間那幾個小時
    就沒人檢查；早一點只是多查一段本來就被這台佔著、不可能有別人預約的時間。終點
    （修改後）取較晚的：比延期後的佔用早的話（時區在 UTC 以東時）一樣會漏；晚一點
    只是保守。
    """
    ends = (end_of_day(day, tz), end_of_day(day))
    return max(ends) if latest else min(ends)


def ensure_extension_gpu_free(
    session: Session,
    *,
    vmid: int,
    request: Any | None,
    expiry_date: date | None,
    new_window_end_at: datetime | None,
    new_expiry_date: date | None,
    tz: str | None = None,
) -> None:
    """這台機器的結束時間要改了：實際生效的結束往後延的話，先確認多出來的那段
    沒撞到別人的顯卡預約（規則見 ``ensure_gpu_window_free``）。

    ``request`` 是這台的申請（``machine_request`` 的結果，不論有沒有結束時間），
    ``expiry_date`` 是修改前的到期日；``new_window_end_at``／``new_expiry_date`` 是
    呼叫端接下來要寫的時段迄點與到期日（沒有就是 None）。

    實際生效的結束＝時段迄點與到期日那天結束的時刻取較早者，兩者都沒有＝無期限（同
    ``effective_expiry`` 與 ``gpu_change_planner.occupancy_window``）。事後用顯卡
    調整加上的卡只佔到這個時刻，之後到時段迄點之間別人可以預約，所以到期日在時段
    之內往後延也要查。到期日怎麼換成時刻見 ``_expiry_day_end``；到期日沒改時前後用
    同一個時刻，不會因為換算方式不同而多查。

    修改後沒有變晚（縮短或不變）、或本來就無期限，就不查、不讀 PVE。排除這台自己的
    申請（起點來自到期日時也一樣），不會撞到自己建機時的預約。延期送單與核准（經
    ``ensure_expiry_request_gpu_free``）、管理員直接調整（``set_date``）都經過這裡。
    """
    old_ends: list[datetime] = []
    window_end_at = _window_end_at(request)
    if window_end_at is not None:
        old_ends.append(window_end_at)
    if expiry_date is not None:
        old_ends.append(_expiry_day_end(expiry_date, tz, latest=False))
    if not old_ends:
        return
    old_end_at = min(old_ends)

    new_ends: list[datetime] = []
    if new_window_end_at is not None:
        new_end = normalize_datetime(new_window_end_at)
        assert new_end is not None
        new_ends.append(new_end)
    if new_expiry_date is not None:
        new_ends.append(
            _expiry_day_end(new_expiry_date, tz, latest=new_expiry_date != expiry_date)
        )
    new_end_at = min(new_ends) if new_ends else None
    if new_end_at is not None and new_end_at <= old_end_at:
        return
    ensure_gpu_window_free(
        session,
        vmid=vmid,
        old_end_at=old_end_at,
        new_end_at=new_end_at,
        exclude_request_id=request.id if request is not None else None,
        tz=tz,
    )


def _extended_ends(
    request: Any | None, expiry_date: date | None, requested: date, tz: str | None
) -> tuple[datetime | None, date | None]:
    """延到 ``requested`` 之後的時段迄點與到期日（``extend`` 會寫的值）。

    只往後不往前：已經比 ``requested`` 晚的不動；本來沒有的（時段沒有結束時間、沒有
    到期日）也不補。
    """
    window_end_at = _window_end_at(request)
    if window_end_at is not None:
        window_end_at = max(window_end_at, end_of_day(requested, tz))
    if expiry_date is not None:
        expiry_date = max(expiry_date, requested)
    return window_end_at, expiry_date


def ensure_expiry_request_gpu_free(
    session: Session,
    *,
    vmid: int,
    request: Any | None,
    expiry_date: date | None,
    requested: date | None,
    tz: str | None = None,
) -> None:
    """延期申請（延到 ``requested``，None＝改成無期限）核准後兩個時鐘會變成怎樣，
    就照那樣檢查顯卡預約。送單時與核准時（``extend``／``remove``）共用，兩邊才不會
    一邊放行、一邊擋下；送單時帶申請人的時區，核准時帶核准者的時區，不帶以 UTC 計。
    """
    if requested is None:
        new_window_end_at, new_expiry_date = None, None
    else:
        new_window_end_at, new_expiry_date = _extended_ends(
            request, expiry_date, requested, tz
        )
    ensure_extension_gpu_free(
        session,
        vmid=vmid,
        request=request,
        expiry_date=expiry_date,
        new_window_end_at=new_window_end_at,
        new_expiry_date=new_expiry_date,
        tz=tz,
    )


# ---------------------------------------------------------------------------
# 改到期
# ---------------------------------------------------------------------------


_TTL_DELETION_WITHDRAWN = "Cancelled: the expiry was moved before the deletion started"

# 到期日最多可往後多久：與申請時段長度上限同一數字。超過這個範圍的日期
# 加寬限期會溢出 datetime 上限，讓 TTL 排程每一輪都在同一台中斷。
_MAX_EXPIRY_DAYS = 3650


# 到期往後推或拿掉時要和資料庫對齊的四欄：呼叫端載入之後、TTL 才寫進
# 這些欄位的那段時間，記憶體裡還是舊值。只重讀這四欄（不重讀整列），
# 呼叫端剛改的到期日不被蓋回舊值。
_LOCKED_EXPIRED_FIELDS = (
    "scheduled_deletion_at",
    "expiry_notified_at",
    "auto_stop_at",
    "auto_stop_reason",
)


def _locked_scheduled_deletion_at(session: Session, resource: Any) -> Any:
    """鎖住資源列，把資料庫裡最新的四欄寫回資源物件，回傳 ``scheduled_deletion_at``。

    先 flush 呼叫端剛改的東西（例如 ``_move_window_end`` 剛把 ``window_grace``
    的關機清掉），再用 PostgreSQL 的 ``FOR UPDATE`` 鎖列重讀：TTL 在 flush
    刪除排程後還沒 commit 時，這裡的鎖會等它提交，鎖到之後才看得到它寫下的
    時間與已建好的刪除單，不會以載入時的舊值誤判沒有刪除單可收。非 PostgreSQL
    （測試用的 SQLite）沒有列鎖，照樣直接查已提交的值。
    用 ``set_committed_value`` 把資料庫的值寫回物件：只寫這四欄，呼叫端
    尚未提交的到期日不動；寫回後 ``_reset_expired_markers`` 設 None 會被
    判斷為變更並送出 UPDATE，否則資料庫裡的舊值會留著。
    沒有 ``exec`` 的測試替身 session 無法查資料庫，沿用傳進來的資源
    物件上的值（正式呼叫端一律是真的 Session）。
    """
    if not hasattr(session, "exec"):
        return resource.scheduled_deletion_at
    if hasattr(session, "flush"):
        session.flush()
    row = session.exec(
        select(*(getattr(Resource, field) for field in _LOCKED_EXPIRED_FIELDS))
        .where(Resource.vmid == resource.vmid)
        .with_for_update()
    ).first()
    if row is None:
        return None
    if isinstance(resource, Resource):
        for field, value in zip(_LOCKED_EXPIRED_FIELDS, row, strict=True):
            set_committed_value(resource, field, value)
    return row[0]


def _withdraw_ttl_deletion(session: Session, resource: Any) -> bool:
    """TTL 已經把這台排進刪除佇列的話，把那張刪除單收回來；收不回來回 False。

    寬限期滿時 TTL 建刪除單、把 ``scheduled_deletion_at`` 設成那一輪的時間（見
    ``lifecycle_service._apply_ttl_delete``），單要等之後的排程輪次才執行；這段期間
    到期被往後推或拿掉，只清欄位的話畫面說改好了，機器還是被刪掉。

    先鎖列重讀 ``scheduled_deletion_at`` 再判斷：呼叫端載入資源之後、TTL 才
    flush 刪除排程的那段時間，記憶體裡的 ``scheduled_deletion_at`` 還是舊
    值，直接回 True 會漏收已建好的刪除單。鎖列重讀後仍為 None 才代表
    真的沒有 TTL 刪除排程（TTL 寫欄位與建單在同一筆交易提交）。

    只收 TTL 排的單：使用者自己按刪除不會設 ``scheduled_deletion_at``；TTL 撿到使用者
    先送的單時也會設，但那張單比 TTL 記下的時間早建立，是使用者要刪的，不收。
    已經開始刪（執行端先認領了）就收不回來，回 False 由呼叫端決定拒絕或跳過這台。
    取消不 commit，跟改到期同一筆交易：其中一個失敗兩個都不算。
    """
    scheduled_at = _locked_scheduled_deletion_at(session, resource)
    if scheduled_at is None:
        return True
    queued = deletion_service.list_active_for_vmids(
        session=session, vmids=[resource.vmid]
    ).get(resource.vmid)
    if queued is None:
        return True
    queued_at = normalize_datetime(queued.created_at)
    scheduled_norm = normalize_datetime(scheduled_at)
    assert queued_at is not None and scheduled_norm is not None
    if queued_at < scheduled_norm:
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
    """改核准使用時段的迄點（None＝沒有結束時間）。

    不在這裡檢查顯卡預約：呼叫端（``extend``／``remove``／``set_date``）要先用
    ``ensure_extension_gpu_free`` 連同到期日一起檢查，只看時段算不出實際生效的結束。
    """
    old_end_at = normalize_datetime(request.end_at)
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
    # 手動開機排的 practice_quota 期限可能被夾到舊迄點（見
    # resource_service._set_auto_stop_for_user_start）：迄點往後推時，這次關機
    # 同樣不再成立，但不能直接清掉——要以新的練習時數重排、並以新迄點為上限，
    # 否則機器仍會在舊迄點被關機，或繞過練習時數的限制。
    if (
        old_end_at is not None
        and resource.auto_stop_reason == "practice_quota"
        and normalize_datetime(resource.auto_stop_at) == old_end_at
        and (new_end_at is None or normalize_datetime(new_end_at) > old_end_at)
    ):
        new_auto_stop_at = _utc_now() + timedelta(
            hours=get_schedule_policy(session=session).practice_session_hours
        )
        new_end = normalize_datetime(new_end_at)
        if new_end is not None:
            new_auto_stop_at = min(new_auto_stop_at, new_end)
        resource.auto_stop_at = new_auto_stop_at


def extend(
    session: Session, resource: Any, requested: date, tz: str | None = None
) -> None:
    """把到期往後延到 ``requested``：到期日與核准時段都推過去。

    只往後不往前：已經比 ``requested`` 晚的那個不動；本來沒有到期日的機器也不補上
    （補了會把它拉進 TTL 的寬限刪除流程）。``tz`` 是核准者的時區，見 ``end_of_day``。
    """
    request = machine_request(session, resource.vmid)
    ensure_expiry_request_gpu_free(
        session,
        vmid=resource.vmid,
        request=request,
        expiry_date=resource.expiry_date,
        requested=requested,
        tz=tz,
    )
    new_window_end_at, new_expiry_date = _extended_ends(
        request, resource.expiry_date, requested, tz
    )
    if request is not None and new_window_end_at != _window_end_at(request):
        _move_window_end(session, resource, request, new_window_end_at)
    resource.expiry_date = new_expiry_date
    _clear_expired_state(session, resource)
    session.add(resource)


def remove(session: Session, resource: Any, tz: str | None = None) -> None:
    """改成無期限：到期日拿掉，核准使用時段也不再有結束時間。"""
    request = machine_request(session, resource.vmid)
    ensure_expiry_request_gpu_free(
        session,
        vmid=resource.vmid,
        request=request,
        expiry_date=resource.expiry_date,
        requested=None,
        tz=tz,
    )
    if request is not None and request.end_at is not None:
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
    on_window = request is not None and request.start_at is not None
    new_window_end_at: datetime | None
    new_expiry_date: date | None
    if on_window:
        new_window_end_at = end_of_day(requested, tz)
        new_expiry_date = requested if resource.expiry_date is not None else None
    else:
        new_window_end_at = _window_end_at(request)
        new_expiry_date = requested
    # 往後延（含時段沒有結束時間、靠到期日結束的機器）要確認顯卡沒被預約；提前不用查
    ensure_extension_gpu_free(
        session,
        vmid=resource.vmid,
        request=request,
        expiry_date=resource.expiry_date,
        new_window_end_at=new_window_end_at,
        new_expiry_date=new_expiry_date,
        tz=tz,
    )
    if on_window:
        _move_window_end(session, resource, request, new_window_end_at)
    resource.expiry_date = new_expiry_date
    _clear_expired_state(session, resource)
    session.add(resource)


def extend_class_machines(
    session: Session, resources: Iterable[Any], end_date: date
) -> list[int]:
    """班級延長：每台班級機器的到期日改成新的結束日，到期狀態一併清掉。

    TTL 排了刪除、還沒開始的收回來；已經在刪的收不回來，那幾台維持原狀（到期欄位
    不動），回傳它們的 vmid。不像單台調整整筆拒絕：一個班有很多台，不能因為其中
    幾台已經在刪，整個班級就延長不了。不 commit，交給呼叫端跟班級的修改一起成立。

    這裡刻意不做 ``ensure_extension_gpu_free`` 的顯卡預約檢查：課程機不會有平台管的
    顯卡（班級建置不掛卡，顯卡調整也不接受課程機）。之後如果讓課程機掛卡，這裡要補。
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


def _supersede_pending_requests(session: Session, vmid: int, admin: Any) -> None:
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
    comment = "Superseded: an admin changed the expiry directly"
    pending.status = SpecChangeRequestStatus.cancelled
    pending.review_comment = comment
    pending.cancelled_by_id = admin.id
    pending.cancelled_at = datetime.now(timezone.utc)
    pending.cancel_comment = comment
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
    if expiry_date is not None and expiry_date > _utc_now().astimezone(
        zone
    ).date() + timedelta(days=_MAX_EXPIRY_DAYS):
        raise BadRequestError(t("resource_expiry.too_far", days=_MAX_EXPIRY_DAYS))

    previous = effective_expiry(resource, window_request(session, vmid), tz)
    try:
        if expiry_date is None:
            remove(session, resource, tz)
        else:
            set_date(session, resource, expiry_date, tz)
        _supersede_pending_requests(session, vmid, admin)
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
