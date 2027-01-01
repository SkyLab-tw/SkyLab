"""Teaching-class schedule, weekly sessions, archive and resource reclaim."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlmodel import Session, col, select

from app.core.i18n import t
from app.domain import class_schedule
from app.domain.class_schedule import Slot
from app.exceptions import BadRequestError, NotFoundError
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    AuditAction,
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
    TeacherJudgeSession,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassTaskFile,
    TeachingClassWeek,
    User,
    UserRole,
)
from app.models.base import get_datetime_utc
from app.models.trash import with_trashed
from app.repositories import mining as mining_repo
from app.repositories import resource as resource_repo
from app.schemas.teaching_class import ScheduleSlotIn
from app.services.course import weekly_task_service
from app.services.course_environment import upload_store
from app.services.proxmox import proxmox_service
from app.services.recycle_bin.core import mark_trashed
from app.services.resource import deletion_service, machine_trash, resource_service
from app.services.teaching import class_capacity_service, class_schedule_service
from app.services.user import audit_service, roster_invite_service

logger = logging.getLogger(__name__)

# 課程期間最多兩年份的課次
MAX_CLASS_WEEKS = 104

# 用 Email 或 CSV 指名加入名單時收的帳號。「在這個班是學生」是關係不是帳號角色：
# 老師可以當別的老師班上的學生（例如教師研習）。管理員帳號不收。
# 群組匯入另外只收學生（群組裡常有導師，整批帶進來會替他也建一套機器）。
ROSTER_ROLES = frozenset({UserRole.student, UserRole.teacher})
GROUP_IMPORT_ROLES = frozenset({UserRole.student})

# 不能進名單的原因。owner／role 回應列在 invalid_role；unregistered 只在補加時
# 出現，和找不到的信箱一樣退回；其餘列在 unavailable，前端照原因說明
RosterRefusal = Literal[
    "owner", "role", "deleted", "inactive", "pending_review", "rejected", "unregistered"
]


def roster_refusal(
    item: TeachingClass,
    user: User,
    *,
    unregistered_ok: bool,
    roles: frozenset[UserRole] = ROSTER_ROLES,
) -> RosterRefusal | None:
    """這個帳號能不能進這個班的名單：可以回 None，不行回原因。

    名單的每個入口都只問這裡：準備中用 Email／CSV 加入、從群組匯入、可以上課
    後補加、先替信箱留帳號時撞到既有帳號。收的只有：

    - 帳號可用：沒被刪除、註冊已核准、啟用中。停用（含因挖礦被停權）、註冊
      待審、被退回的不收，否則會替用不了的帳號建一整套機器。
    - 或是還沒完成註冊的帳號（老師先替信箱留的、自己註冊到一半的），而且
      ``unregistered_ok``：準備中的班級要等送出才建機，學生來得及完成註冊；
      補加會立刻建機，不收。
    - 角色在 ``roles`` 裡，而且不是開這個班的人。開這個班的人一律不收：他自己
      那一套機器走 ``set_instructor_machine``，和學生共用名單上同一列（一個人在
      一個班只有一列），當成學生加進來的話，之後取消「老師也要一套機器」會把
      這列刪掉。
    """
    if user.deleted_at is not None:
        return "deleted"
    if user.id == item.owner_id:
        return "owner"
    if user.role not in roles:
        return "role"
    if roster_invite_service.is_unregistered(user):
        return None if unregistered_ok else "unregistered"
    if user.registration_status == "pending_review":
        return "pending_review"
    if user.registration_status == "rejected":
        return "rejected"
    if not user.is_active:
        return "inactive"
    return None


_SLOT_PROBLEM_KEYS = {
    "no_slots": "teachingClasses.scheduleNeedsSlot",
    "too_many_slots": "teachingClasses.scheduleTooManySlots",
    "end_not_after_start": "teachingClasses.scheduleInvalid",
    "overlap": "teachingClasses.scheduleSlotsOverlap",
}


def validate_schedule(start_date: date, end_date: date, slots: Sequence[Slot]) -> None:
    """課表能不能用：期間、每週時段，而且期間內至少要有一次上課。

    最後一項擋的是「每週二上課、期間卻只有週三到週四」這種一次課都排不出來的
    課表：班級會一個課次都沒有，機器也永遠不會自動開機。
    """
    if end_date < start_date:
        raise BadRequestError(t("teachingClasses.scheduleInvalid"))
    problem = class_schedule.slot_problem(slots)
    if problem is not None:
        raise BadRequestError(
            t(_SLOT_PROBLEM_KEYS[problem], max=class_schedule.MAX_SLOTS)
        )
    validate_schedule_span(start_date, end_date, slots)
    if not class_schedule.list_meetings(start_date, end_date, slots, max_weeks=1):
        raise BadRequestError(t("teachingClasses.scheduleHasNoSessions"))


def ensure_schedule_not_ended(
    item: TeachingClass, slots: Sequence[Slot], *, now: datetime | None = None
) -> None:
    """結束時間已經過了的課表不收。

    排程器每一輪都會把過了「結束日當天最晚的下課時間」的班級封存並回收機器
    （``recurrence_scheduler._class_expired``，同一個時間點）。這種班級建好不到
    一分鐘就被封存，名單與機器都來不及設定，與其讓老師事後才發現整個班級鎖住，
    不如在存檔前講清楚。
    """
    current = now or get_datetime_utc()
    ends_at = class_schedule.class_end_at(
        item.end_date, slots, ZoneInfo(item.timezone)
    )
    if current >= ends_at:
        raise BadRequestError(t("teachingClasses.scheduleAlreadyEnded"))


def validate_schedule_span(
    start_date: date,
    end_date: date,
    slots: Sequence[Slot] | None = None,
) -> None:
    """課程期間上限兩年。

    每一週都會寫一列 teaching_class_weeks，日期範圍沒有上限的話，
    一個手滑打錯的年份就能讓單一班級生出幾萬列課次。

    週次是從第一次上課那週的週一（``week_one_monday``）算起的，不是從開始日：
    第一次上課落在開始日那週的後面幾天時，結束日就算在 728 天之內，
    也可能落進第 105 週。給了時段就一併用同一個基準算結束日的週次，
    超過 ``MAX_CLASS_WEEKS`` 就擋下，存檔時才不會少掉最後一週的課次。
    """
    if (end_date - start_date).days > MAX_CLASS_WEEKS * 7:
        raise BadRequestError(
            t("teachingClasses.scheduleTooLong", weeks=MAX_CLASS_WEEKS)
        )
    if slots:
        week_one = class_schedule.week_one_monday(start_date, end_date, slots)
        if (
            week_one is not None
            and (end_date - week_one).days // 7 + 1 > MAX_CLASS_WEEKS
        ):
            raise BadRequestError(
                t("teachingClasses.scheduleTooLong", weeks=MAX_CLASS_WEEKS)
            )


def validate_stored_schedule_span(
    session: Session,
    item: TeachingClass,
    *,
    end_date: date | None = None,
) -> list[TeachingClassScheduleSlot]:
    """讀班級已存的每週時段，檢查到 ``end_date`` 的期間是否超過兩年。

    延長結束日與重新產生課次共用這支：兩邊都要用已存時段算週次，否則只看
    天數的檢查放行、課次卻排不到第 105 週（見 ``validate_schedule_span``）。
    檢查失敗時不改任何資料，呼叫端可以在寫入前先呼叫它。回傳讀到的時段列，
    給重新產生課次直接重算用。
    """
    rows = class_schedule_service.list_slots(session, item.id)
    validate_schedule_span(
        item.start_date,
        end_date if end_date is not None else item.end_date,
        [Slot(row.weekday, row.start_time, row.end_time) for row in rows],
    )
    return rows


def set_instructor_machine(
    session: Session, item: TeachingClass, *, enabled: bool
) -> None:
    """班級擁有者要不要也拿一套和學生相同的機器。不 commit，交給呼叫端。

    做法是替擁有者加一列 status=instructor 的成員：容量預留、建機、機器
    對應、拓樸與到期回收都照學生的流程走，不必另開一條路。建立班級時預設
    就加上（少了這一列，老師在自己的班上沒有機器可以示範），不要的老師
    自己取消。和名單一樣，送出建機後就鎖定。
    """
    if item.status != TeachingClassStatus.planning:
        raise BadRequestError(t("teachingClasses.studentsLocked"))
    row = session.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == item.id,
            TeachingClassStudent.user_id == item.owner_id,
        )
    ).first()
    if enabled and row is None:
        session.add(
            TeachingClassStudent(
                class_id=item.id,
                user_id=item.owner_id,
                status=INSTRUCTOR_ENROLLMENT_STATUS,
            )
        )
    elif not enabled and row is not None:
        session.delete(row)


def remove_task_file_blob(storage_key: str | None) -> None:
    """刪掉磁碟上的教材檔；storage_key 一律當成教材根目錄底下的相對路徑。

    教材根目錄只定義在 ``weekly_task_service.TASK_FILE_ROOT``（學生下載也讀它），
    這裡在呼叫當下才讀該模組屬性，換掉它就同時涵蓋上傳、刪除與下載。
    """
    upload_store.remove_blob(weekly_task_service.TASK_FILE_ROOT, storage_key)


def trash_task_file(
    session: Session, task_file: TeachingClassTaskFile, *, actor_id: uuid.UUID
) -> None:
    """老師移除教材：移到資源回收桶（紀錄與磁碟上的檔案都留著）。不 commit。"""
    mark_trashed(task_file, actor_id=actor_id)
    session.add(task_file)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        action=AuditAction.recycle_bin_trash,
        details=f"Moved class material {task_file.filename} to the recycle bin",
        commit=False,
    )


def purge_task_file(session: Session, task_file: TeachingClassTaskFile) -> None:
    """真正刪除教材：紀錄與磁碟上的檔案（回收桶的永久刪除與到期清除）。"""
    storage_key = task_file.storage_key
    session.delete(task_file)
    session.commit()
    remove_task_file_blob(storage_key)


def _weeks_with_content(
    session: Session,
    weeks: Sequence[TeachingClassWeek],
    *,
    include_trashed: bool = False,
) -> list[TeachingClassWeek]:
    """這些課次裡已經有內容的：填了主題、發布了、有教材，或有 AI 導師檢查。

    ``include_trashed=True`` 連資源回收桶裡的教材與對話也算：它們還掛在課次上，
    課次一刪，教材的紀錄會跟著外鍵消失（磁碟上的檔案沒人收）、對話的外鍵則會擋下刪除。
    """
    ids = [week.id for week in weeks]
    if not ids:
        return []
    files_query = select(TeachingClassTaskFile.week_id).where(
        col(TeachingClassTaskFile.week_id).in_(ids)
    )
    judge_query = select(TeacherJudgeSession.teaching_class_week_id).where(
        col(TeacherJudgeSession.teaching_class_week_id).in_(ids)
    )
    if include_trashed:
        files_query = with_trashed(files_query)
        judge_query = with_trashed(judge_query)
    with_files = set(session.exec(files_query).all())
    with_judge_sessions = set(session.exec(judge_query).all())
    return [
        week
        for week in weeks
        if week.title.strip()
        or week.status != "draft"
        or week.id in with_files
        or week.id in with_judge_sessions
    ]


def _lock_schedule(session: Session, item: TeachingClass) -> None:
    """鎖住班級列，之後讀到的時段、課次與班級欄位都是最新的。

    改課表是先讀現有時段再寫入，新時段的 id 在這裡產生：兩個同時送出的修改
    各自看不到對方新增的時段，會多出兩段一樣的時段，繞過重疊檢查；延長後的
    重算也可能和改課表同時寫同一組課次。鎖住班級列讓它們一前一後，後到的在
    鎖住之後才讀，看到前一個 commit 的結果，再以自己送來的完整清單為準。

    先 flush，呼叫端改過的班級欄位（期間等）才不會被重讀蓋掉；再讓 session
    裡先前讀過的物件全部過期，鎖住之後的查詢才不會沿用舊的時段與課次。鎖和
    ``class_late_join_service._lock_active_class`` 同一種：``FOR NO KEY UPDATE``
    （和 UPDATE 取的列鎖相同），不擋其他交易寫入指向這個班級的外鍵；交易結束
    時釋放。SQLite 沒有列鎖，只會重讀。
    """
    session.flush()
    session.expire_all()
    session.refresh(item, with_for_update={"key_share": True})


def _sync_schedule(
    session: Session,
    item: TeachingClass,
    slots: Sequence[tuple[uuid.UUID, Slot]],
) -> None:
    """把時段與課次改成 ``slots``（(時段 id, 時段) 的完整清單）算出來的樣子。

    既有課次逐個時段對應：同一個時段的課次依週次排好，第 n 個對到新課表裡這個
    時段的第 n 次上課，內容留在那一列，週次與日期改成新的。不拿日期比對：改
    星期或開始日期會讓日期整批位移，一筆都對不上，等於把老師填好的主題與教材
    全部刪掉。也不拿週次比對：週次從所有時段裡第一次上課那一週算起，別的時段
    一新增、移除或改星期，這個時段的週次就可能整串差一週。

    只有一個時段的班級，這和「第 N 週還是第 N 週」完全相同：改星期、改期間都是
    第 n 課還是第 n 課，少的是最後一課。好幾個時段時，別的時段怎麼改都不會動到
    這個時段的課次內容與日期（週次可能跟著重編）。

    某個時段的上課次數變少時少掉它最後的幾次，拿掉的時段課次全部少掉：空的
    直接刪；已經有內容的（AI 導師檢查一個課次一個對話，課次一刪對話就沒有歸屬）
    整個擋下。檢查在動到任何資料列之前做完，被擋下時什麼都沒改。次數變多的
    時段與新增的時段，多出來的是空的課次。
    """
    current = {
        row.id: row for row in class_schedule_service.list_slots(session, item.id)
    }
    # 不傳 max_weeks：週次上限已由 validate_schedule_span 以時段算好擋在
    # 存檔前，這裡截斷只會讓超過上限的課次無聲消失（開機與學生端仍算得出
    # 那天有課）。沒有經過驗證就直接呼叫時，也要把算得到的課次都寫出來。
    meetings = class_schedule.list_meetings(
        item.start_date,
        item.end_date,
        [slot for _, slot in slots],
    )
    # 時段 id → 這個時段每次上課的 (週次, 日期)，list_meetings 已經依日期排好
    planned: dict[uuid.UUID, list[tuple[int, date]]] = {
        slot_id: [] for slot_id, _ in slots
    }
    for meeting in meetings:
        planned[slots[meeting.slot_index][0]].append(
            (meeting.week_number, meeting.session_date)
        )
    weeks = session.exec(
        select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)
    ).all()
    series: dict[uuid.UUID, list[TeachingClassWeek]] = {}
    for week in sorted(weeks, key=lambda week: week.week_number):
        series.setdefault(week.slot_id, []).append(week)
    kept: list[tuple[TeachingClassWeek, int, date]] = []
    added: list[tuple[uuid.UUID, int, date]] = []
    dropped: list[TeachingClassWeek] = []
    for slot_id in dict.fromkeys([*planned, *series]):
        rows = series.get(slot_id, [])
        meetings_of_slot = planned.get(slot_id, [])
        kept.extend(
            (week, number, day)
            for week, (number, day) in zip(rows, meetings_of_slot, strict=False)
        )
        added.extend((slot_id, *meeting) for meeting in meetings_of_slot[len(rows) :])
        dropped.extend(rows[len(meetings_of_slot) :])
    blocked = _weeks_with_content(session, dropped)
    if blocked:
        raise BadRequestError(
            t(
                "teachingClasses.weeksCannotBeRemoved",
                weeks=", ".join(
                    sorted({week.session_date.isoformat() for week in blocked})
                ),
            )
        )
    # 看起來是空的課次，教材或對話可能還躺在資源回收桶裡：要老師先去處理，
    # 不替他決定是還原還是永久刪除
    holding_trash = _weeks_with_content(session, dropped, include_trashed=True)
    if holding_trash:
        raise BadRequestError(
            t(
                "teachingClasses.weeksHaveTrashedContent",
                weeks=", ".join(
                    sorted({week.session_date.isoformat() for week in holding_trash})
                ),
            )
        )

    for slot_id, slot in slots:
        row = current.get(slot_id) or TeachingClassScheduleSlot(
            id=slot_id, class_id=item.id, weekday=slot.weekday,
            start_time=slot.start_time, end_time=slot.end_time,
        )
        row.weekday = slot.weekday
        row.start_time = slot.start_time
        row.end_time = slot.end_time
        session.add(row)
    # 新時段要先存在，指向它的課次才寫得進去
    session.flush()

    # 要刪的課次先刪：底下已經沒有課次的時段才刪得掉；留下來的課次改號後，也
    # 可能正好用到它們現在的週次
    for gone in dropped:
        session.delete(gone)
    session.flush()
    renumbered = [week for week, number, _ in kept if week.week_number != number]
    if renumbered:
        # 唯一鍵 (班級, 週次, 時段) 不是 deferrable，一列一列改號會撞到同一個
        # 時段還沒改的那一列：先把要改號的搬到負的週次（現有的都是正的）再寫回
        for moving in renumbered:
            moving.week_number = -moving.week_number
            session.add(moving)
        session.flush()
    for week, number, day in kept:
        week.week_number = number
        week.session_date = day
        session.add(week)
    for slot_id, number, day in added:
        session.add(
            TeachingClassWeek(
                class_id=item.id, slot_id=slot_id, week_number=number, session_date=day
            )
        )
    kept_ids = {slot_id for slot_id, _ in slots}
    for slot_id, row in current.items():
        if slot_id not in kept_ids:
            session.delete(row)
    session.commit()


def save_schedule(
    session: Session,
    item: TeachingClass,
    *,
    slots: Sequence[ScheduleSlotIn] | None = None,
) -> None:
    """課表定案（建立班級、準備中改課表）：檢查、寫入每週時段、重算課次並 commit。

    檢查包含課表本身能不能用（``validate_schedule``）與是不是已經結束
    （``ensure_schedule_not_ended``）；延長結束日走 ``generate_weeks``，不經過這裡。

    ``slots`` 是完整的新時段清單：帶 id 的是修改既有時段，沒帶的是新增，沒出現
    的既有時段移除。``None`` 表示時段不動，只有期間或其他欄位改了。
    """
    _lock_schedule(session, item)
    current = class_schedule_service.list_slots(session, item.id)
    if slots is None:
        resolved = [
            (row.id, Slot(row.weekday, row.start_time, row.end_time))
            for row in current
        ]
    else:
        known = {row.id for row in current}
        resolved = []
        for entry in slots:
            if entry.id is None:
                slot_id = uuid.uuid4()
            elif entry.id in known:
                # 同一個 id 不能出現兩次
                known.discard(entry.id)
                slot_id = entry.id
            else:
                raise BadRequestError(t("teachingClasses.scheduleSlotUnknown"))
            resolved.append(
                (slot_id, Slot(entry.weekday, entry.start_time, entry.end_time))
            )
    planned = [slot for _, slot in resolved]
    validate_schedule(item.start_date, item.end_date, planned)
    ensure_schedule_not_ended(item, planned)
    _sync_schedule(session, item, resolved)


def generate_weeks(session: Session, item: TeachingClass) -> None:
    """照目前的每週時段重算課次（延長結束日之後用），不改時段。

    這裡只檢查期間上限：延長的對象可能是很早以前建立、課表本來就排不出課的
    班級，不能因為這樣就不讓它延長。
    """
    _lock_schedule(session, item)
    rows = validate_stored_schedule_span(session, item)
    slots = [
        Slot(row.weekday, row.start_time, row.end_time) for row in rows
    ]
    _sync_schedule(
        session,
        item,
        [(row.id, slot) for row, slot in zip(rows, slots, strict=True)],
    )


def clear_schedule_windows(session: Session, class_id: uuid.UUID) -> None:
    jobs = session.exec(
        select(BatchProvisionJob).where(
            BatchProvisionJob.teaching_class_id == class_id
        )
    ).all()
    for job in jobs:
        job.next_window_start = None
        job.next_window_end = None
        session.add(job)
    session.flush()


def cancel_jobs(session: Session, class_id: uuid.UUID) -> None:
    now = get_datetime_utc()
    jobs = session.exec(
        select(BatchProvisionJob).where(
            BatchProvisionJob.teaching_class_id == class_id
        )
    ).all()
    for job in jobs:
        if job.status in {
            BatchProvisionJobStatus.pending_review,
            BatchProvisionJobStatus.approved,
            BatchProvisionJobStatus.pending,
            BatchProvisionJobStatus.running,
        }:
            job.status = BatchProvisionJobStatus.cancelled
            job.finished_at = now
            session.add(job)
        tasks = session.exec(
            select(BatchProvisionTask).where(
                BatchProvisionTask.job_id == job.id,
                BatchProvisionTask.status.in_(  # type: ignore[union-attr]
                    [
                        BatchProvisionTaskStatus.pending,
                        BatchProvisionTaskStatus.running,
                    ]
                ),
            )
        ).all()
        for task in tasks:
            task.status = BatchProvisionTaskStatus.failed
            task.error = "Teaching class archived before provisioning completed"
            task.finished_at = now
            session.add(task)
    session.flush()


def _find_or_confirm_gone(session: Session, vmid: int) -> dict[str, Any] | None:
    """PVE 上的這台機器；確定不在任何 PVE 上才回 None。

    連線停用、斷線或機器不在 pool 內時 ``find_resource`` 也說找不到，但機器還活著。
    這時往外拋，由呼叫端記成失敗、留給排程下一輪重試，不能清掉紀錄。
    """
    try:
        return proxmox_service.find_resource(vmid)
    except NotFoundError:
        deletion_service.ensure_vm_absent_everywhere(session, vmid)
        return None


def _has_unfinished_provision_jobs(session: Session, class_id: uuid.UUID) -> bool:
    """班級是不是還有建機工作沒結束，機器可能還會在回收之後才建出來。

    測試替身不是真 Session 時跳過查詢（呼叫端已以其他方式處理）。
    """
    if not isinstance(session, Session):
        return False
    return (
        session.exec(
            select(BatchProvisionJob.id).where(
                BatchProvisionJob.teaching_class_id == class_id,
                BatchProvisionJob.status.in_(  # type: ignore[union-attr]
                    [
                        BatchProvisionJobStatus.pending_review,
                        BatchProvisionJobStatus.approved,
                        BatchProvisionJobStatus.pending,
                        BatchProvisionJobStatus.running,
                    ]
                ),
            )
        ).first()
        is not None
    )


def queue_reclaim(
    *,
    session: Session,
    item: TeachingClass,
    requested_by: uuid.UUID,
    force: bool,
    provision_in_flight: bool = False,
) -> dict:
    """Queue every remaining class resource for idempotent deletion.

    資源回收桶裡的班級機器也一起回收（回收班級資源是系統刪除，不留 30 天）：
    先移出回收桶，後面就和其他機器走同一條刪除路。

    有未結案挖礦事件的機器這一輪不動（回收桶裡的也留在回收桶）：刪掉會連存證快照
    一起消失，管理員就無從審核。不看是誰封存的，封存是對整個班級的決定，不代表
    看過這台的事件。班級因此還沒清空，排程會再回來收，結案後就刪得掉。
    """
    resources = resource_repo.get_resources_by_teaching_class(
        session=session, teaching_class_id=item.id, include_trashed=True
    )
    under_review = mining_repo.list_open_incident_vmids(session=session)
    for resource in resources:
        if resource.trashed_at is not None and resource.vmid not in under_review:
            machine_trash.restore_machine(session=session, resource=resource)
    active = deletion_service.list_active_for_vmids(
        session=session,
        vmids=[resource.vmid for resource in resources],
    )
    queued: list[int] = []
    in_progress: list[int] = []
    cleaned: list[int] = []
    held: list[int] = []
    failed: list[dict] = []
    item.reclaim_requested_at = get_datetime_utc()
    if resources:
        # 名下還有機器，回收還沒完成：舊的 resources_reclaimed_at 要清掉，
        # 否則這次回收失敗後排程與班級頁都不會再挑到這個班級重試。
        # 真的清空（迴圈後查不到機器）才在下面寫入。
        item.resources_reclaimed_at = None
    session.add(item)
    session.commit()

    for resource in resources:
        # rollback 會讓 ORM 物件過期，進迴圈就先把 vmid 取出來
        vmid = resource.vmid
        if vmid in active:
            in_progress.append(vmid)
            continue
        if vmid in under_review:
            held.append(vmid)
            continue
        try:
            resource_info = _find_or_confirm_gone(session, vmid)
        except Exception:
            logger.exception(
                "Failed to inspect class resource before reclaim class_id=%s vmid=%s",
                item.id,
                vmid,
            )
            failed.append(
                {
                    "vmid": vmid,
                    "error": "Resource reclaim could not be queued; retry later.",
                }
            )
            continue

        if resource_info is None:
            try:
                resource_service.delete_orphan_db_record(
                    session=session,
                    vmid=vmid,
                    user_id=requested_by,
                )
                session.commit()
            except Exception:
                # Gateway 清理失敗時資源列與規則還在：回滾後記成失敗、下一輪重試，
                # 不能讓這一台擋住同班其他機器的回收
                session.rollback()
                logger.exception(
                    "Failed to clean up orphan class resource class_id=%s vmid=%s",
                    item.id,
                    vmid,
                )
                failed.append(
                    {
                        "vmid": vmid,
                        "error": "Resource reclaim could not be queued; retry later.",
                    }
                )
                continue
            cleaned.append(vmid)
            continue

        request = deletion_service.create_deletion_request(
            session=session,
            user_id=requested_by,
            vmid=vmid,
            resource_info=resource_info,
            purge=True,
            force=force,
        )
        deletion_service.enqueue_processing(session=session, req=request)
        queued.append(vmid)

    if held:
        logger.info(
            "Class reclaim keeps machines under mining review class_id=%s vmids=%s",
            item.id,
            held,
        )

    if not resource_repo.get_resources_by_teaching_class(
        session=session, teaching_class_id=item.id, include_trashed=True
    ):
        if provision_in_flight or _has_unfinished_provision_jobs(session, item.id):
            # 還在建機的工作之後還會建出機器，這一刻的「沒有機器」不是回收
            # 完成：不可寫入 resources_reclaimed_at，否則那台建出來又被丟棄
            # 失敗時就再也沒有重試機會。等工作結束後再由下一輪回收寫入。
            # ``provision_in_flight`` 給 archive_and_reclaim 用：它在取消工作
            # 之前先判斷，取消之後工作狀態已變成 cancelled，單看狀態抓不到
            # 還在 clone 的 worker。
            item.resources_reclaimed_at = None
        else:
            item.resources_reclaimed_at = get_datetime_utc()
        session.add(item)
        session.commit()

    return {
        "queued_vmids": queued,
        "in_progress_vmids": in_progress,
        "cleaned_vmids": cleaned,
        "mining_review_vmids": held,
        "failed": failed,
    }


def _stop_classroom_sessions(class_id: uuid.UUID) -> None:
    """停掉這個班級的直播與監看 session（封存時呼叫）。

    封存是同步函式、session 綁在主 event loop 上，經 manager 的同步版
    丟回那個 loop 執行。停止失敗不能擋住封存：記 ERROR 後繼續回收機器，
    學生機器回收與班級狀態不該因為一條卡住的訂閱者連線就永遠停住。
    """
    try:
        from app.services.classroom.vnc_session_manager import vnc_session_manager

        vnc_session_manager.stop_sessions_for_class_sync(class_id)
    except Exception:
        logger.exception(
            "Failed to stop classroom sessions for archived class %s", class_id
        )


def archive_and_reclaim(
    *,
    session: Session,
    item: TeachingClass,
    requested_by: uuid.UUID,
    force: bool = True,
) -> dict:
    """Archive a class, stop its schedule, release capacity, and reclaim VMs.

    封存一律回收學生機器；沒有「封存但保留機器」的選項（要讓學生繼續用請延長班級）。
    """
    now = get_datetime_utc()
    item.status = TeachingClassStatus.archived
    item.archived_at = item.archived_at or now
    # 封存開始就清掉舊的回收旗標：這次回收還沒開始，舊值若殘留（例如班級
    # 中途清空過一次），回收失敗後排程與班級頁都不會再重試。真正清空後
    # 才由 queue_reclaim 重新寫入。
    item.resources_reclaimed_at = None
    item.updated_at = now
    # 取消工作之前先判斷有沒有建機工作還在進行（worker 可能還在 clone，
    # 機器還沒建出來）：取消之後狀態已變成 cancelled，queue_reclaim 就
    # 抓不到它了。進行中的話不要讓 queue_reclaim 誤寫回收旗標。
    from app.services.teaching import class_status_service

    provision_in_flight = any(
        class_status_service.job_in_progress(session, job)
        for job in session.exec(
            select(BatchProvisionJob).where(
                BatchProvisionJob.teaching_class_id == item.id
            )
        ).all()
    )
    cancel_jobs(session, item.id)
    clear_schedule_windows(session, item.id)
    class_capacity_service.release(
        session, class_id=item.id, delete_snapshot=False
    )
    session.add(item)
    session.commit()
    # 直播用的是老師自己的機器，回收學生機器不會關掉它：封存後若不主動
    # 停掉，直播與監看會一直留著，示範機在別的班級也用不了。
    # 涵蓋手動封存與排程自動封存，兩邊都經這支函式。
    _stop_classroom_sessions(item.id)
    return queue_reclaim(
        session=session,
        item=item,
        requested_by=requested_by,
        force=force,
        provision_in_flight=provision_in_flight,
    )


__all__ = [
    "MAX_CLASS_WEEKS",
    "archive_and_reclaim",
    "cancel_jobs",
    "clear_schedule_windows",
    "ensure_schedule_not_ended",
    "generate_weeks",
    "queue_reclaim",
    "save_schedule",
    "remove_task_file_blob",
    "validate_schedule",
    "validate_schedule_span",
    "validate_stored_schedule_span",
]
