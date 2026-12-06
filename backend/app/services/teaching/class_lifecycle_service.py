"""Teaching-class schedule, weekly sessions, archive and resource reclaim."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta

from sqlmodel import Session, select

from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
    TeachingClass,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassWeek,
    User,
    UserRole,
)
from app.models.base import get_datetime_utc
from app.repositories import resource as resource_repo
from app.services.course import weekly_task_service
from app.services.course_environment import upload_store
from app.services.proxmox import proxmox_service
from app.services.resource import deletion_service, resource_service
from app.services.teaching import class_capacity_service, class_provision_service
from app.services.vm import pending_capacity

logger = logging.getLogger(__name__)

# 課程期間最多兩年份的課次
MAX_CLASS_WEEKS = 104

# 用 Email 或 CSV 指名加入名單時收的帳號。「在這個班是學生」是關係不是帳號角色：
# 老師可以當別的老師班上的學生（例如教師研習）。管理員帳號不收。
# 群組匯入另外只收學生（群組裡常有導師，整批帶進來會替他也建一套機器）。
ROSTER_ROLES = frozenset({UserRole.student, UserRole.teacher})


def can_join_roster(item: TeachingClass, user: User) -> bool:
    """這個帳號能不能用 Email／CSV 加進這個班的名單。

    開這個班的人一律不收：他自己那一套機器走 ``set_instructor_machine``，和學生
    共用名單上同一列（一個人在一個班只有一列），當成學生加進來的話，之後取消
    「老師也要一套機器」會把這列刪掉。以前是「只收學生」順便擋掉，現在要明寫。
    """
    return user.id != item.owner_id and user.role in ROSTER_ROLES


def validate_schedule(item: TeachingClass) -> None:
    """結束日不得早於開始日、下課時間必須晚於上課時間，期間不超過上限。

    期間內還要至少有一個上課日。課次是從「開始日之後第一個上課星期」起每七天
    推一次，推到結束日之後就一週都不會產生：班級建得起來，老師卻沒有任何一週
    可以放主題與教材，學生端也沒有內容可看（例如期間只有週六～週日、每週一上課）。
    """
    if item.end_date < item.start_date or item.end_time <= item.start_time:
        raise BadRequestError(t("teachingClasses.scheduleInvalid"))
    validate_schedule_span(item.start_date, item.end_date)
    if class_provision_service.first_session_date(item) > item.end_date:
        raise BadRequestError(t("teachingClasses.scheduleNoSessionDay"))


def ensure_schedule_not_ended(
    item: TeachingClass, *, now: datetime | None = None
) -> None:
    """結束時間已經過了的課表不收。

    排程器每一輪都會把過了「結束日＋下課時間」的班級封存並回收機器
    （``recurrence_scheduler._class_expired``，與 ``pending_capacity.class_end_at``
    同一個時間點）。這種班級建好不到一分鐘就被封存，名單與機器都來不及設定，
    與其讓老師事後才發現整個班級鎖住，不如在存檔前講清楚。
    """
    current = now or get_datetime_utc()
    if current >= pending_capacity.class_end_at(item):
        raise BadRequestError(t("teachingClasses.scheduleAlreadyEnded"))


def validate_schedule_span(start_date: date, end_date: date) -> None:
    """課程期間上限兩年。

    每一週都會寫一列 teaching_class_weeks，日期範圍沒有上限的話，
    一個手滑打錯的年份就能讓單一班級生出幾萬列課次。
    """
    if (end_date - start_date).days > MAX_CLASS_WEEKS * 7:
        raise BadRequestError(
            t("teachingClasses.scheduleTooLong", weeks=MAX_CLASS_WEEKS)
        )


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


def planned_week_count(item: TeachingClass) -> int:
    """依目前的課表會產生幾週（與 generate_weeks 的推算方式相同）。"""
    current = class_provision_service.first_session_date(item)
    count = 0
    while current <= item.end_date and count < MAX_CLASS_WEEKS:
        count += 1
        current += timedelta(days=7)
    return count


def ensure_weeks_not_removed(
    session: Session, item: TeachingClass, *, rebuild: bool = False
) -> None:
    """已建立的週次不能刪：AI導師檢查一週一個對話，週次一刪對話就沒有歸屬。

    課表改短（結束日提前、改上課日讓課次變少）會少掉後面的週次，在寫入任何
    資料前就擋下；``rebuild`` 是整批重建，既有週次全部都會被刪，一樣擋下。
    """
    weeks = session.exec(
        select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)
    ).all()
    planned = 0 if rebuild else planned_week_count(item)
    dropped = sorted(week.week_number for week in weeks if week.week_number > planned)
    if dropped:
        raise BadRequestError(
            t(
                "teachingClasses.weeksCannotBeRemoved",
                weeks="、".join(str(number) for number in dropped),
            )
        )


def generate_weeks(
    session: Session, item: TeachingClass, *, preserve: bool = False
) -> None:
    """依課表產生課次；既有週次沿用原本的主題與教材，只更新日期。

    對應的鍵是「第幾週」而不是上課日期：改動每週上課日或開始日期會讓所有日期
    整批位移，用日期比對會一筆都對不上，等於把老師填好的主題與上傳的教材全部
    刪掉。改用 week_number 之後，第 N 週的內容仍然留在第 N 週，只是日期跟著搬。

    週次只增不減（見 ensure_weeks_not_removed）；``preserve=False`` 只用在剛建立、
    還沒有任何週次的班級。
    """
    validate_schedule_span(item.start_date, item.end_date)
    ensure_weeks_not_removed(session, item, rebuild=not preserve)
    existing = {
        row.week_number: row
        for row in session.exec(
            select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)
        ).all()
    }
    # 課次推算與排程 RRULE 共用同一個「第一次上課日」
    current = class_provision_service.first_session_date(item)
    number = 1
    while current <= item.end_date and number <= MAX_CLASS_WEEKS:
        row = existing.get(number)
        if row:
            row.session_date = current
            session.add(row)
        else:
            session.add(
                TeachingClassWeek(
                    class_id=item.id, week_number=number, session_date=current
                )
            )
        current += timedelta(days=7)
        number += 1
    session.commit()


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


def queue_reclaim(
    *,
    session: Session,
    item: TeachingClass,
    requested_by: uuid.UUID,
    force: bool,
) -> dict:
    """Queue every remaining class resource for idempotent deletion."""
    resources = resource_repo.get_resources_by_teaching_class(
        session=session, teaching_class_id=item.id
    )
    active = deletion_service.list_active_for_vmids(
        session=session,
        vmids=[resource.vmid for resource in resources],
    )
    queued: list[int] = []
    in_progress: list[int] = []
    cleaned: list[int] = []
    failed: list[dict] = []
    item.reclaim_requested_at = get_datetime_utc()
    session.add(item)
    session.commit()

    for resource in resources:
        if resource.vmid in active:
            in_progress.append(resource.vmid)
            continue
        try:
            resource_info = proxmox_service.find_resource(resource.vmid)
        except NotFoundError:
            resource_service.delete_orphan_db_record(
                session=session,
                vmid=resource.vmid,
                user_id=requested_by,
            )
            session.commit()
            cleaned.append(resource.vmid)
            continue
        except Exception:
            logger.exception(
                "Failed to inspect class resource before reclaim class_id=%s vmid=%s",
                item.id,
                resource.vmid,
            )
            failed.append(
                {
                    "vmid": resource.vmid,
                    "error": "Resource reclaim could not be queued; retry later.",
                }
            )
            continue

        request = deletion_service.create_deletion_request(
            session=session,
            user_id=requested_by,
            vmid=resource.vmid,
            resource_info=resource_info,
            purge=True,
            force=force,
        )
        deletion_service.enqueue_processing(session=session, req=request)
        queued.append(resource.vmid)


    if not resource_repo.get_resources_by_teaching_class(
        session=session, teaching_class_id=item.id
    ):
        item.resources_reclaimed_at = get_datetime_utc()
        session.add(item)
        session.commit()

    return {
        "queued_vmids": queued,
        "in_progress_vmids": in_progress,
        "cleaned_vmids": cleaned,
        "failed": failed,
    }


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
    item.updated_at = now
    cancel_jobs(session, item.id)
    clear_schedule_windows(session, item.id)
    class_capacity_service.release(
        session, class_id=item.id, delete_snapshot=False
    )
    session.add(item)
    session.commit()
    return queue_reclaim(
        session=session,
        item=item,
        requested_by=requested_by,
        force=force,
    )


__all__ = [
    "MAX_CLASS_WEEKS",
    "archive_and_reclaim",
    "cancel_jobs",
    "clear_schedule_windows",
    "ensure_schedule_not_ended",
    "generate_weeks",
    "queue_reclaim",
    "remove_task_file_blob",
    "validate_schedule",
    "validate_schedule_span",
]
