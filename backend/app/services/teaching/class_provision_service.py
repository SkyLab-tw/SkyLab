"""班級機器佈建：節點 job 入列、失敗重試與殘留資源復原。

原本這些流程寫在 ``api/routes/teaching_classes.py`` 裡，和路由層的序列化
綁在一起，排程器或其他 service 無法重用。這裡只收「佈建」相關的邏輯；
班級狀態的重算仍在 ``class_status_service``。
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlmodel import Session, col, delete, or_, select

from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError, NotFoundError
from app.models import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
    CourseEnvironment,
    CourseEnvironmentNode,
    CourseEnvironmentVersion,
    CourseEnvironmentVersionStatus,
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    TeachingClassWeek,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.base import get_datetime_utc
from app.models.trash import with_trashed
from app.repositories import batch_provision as bp_repo
from app.repositories import resource as resource_repo
from app.services.network import ip_management_service
from app.services.proxmox import provisioning_service, proxmox_service
from app.services.resource import resource_service
from app.services.teaching import class_capacity_service
from app.services.teaching.student_machine_mapping import (
    clear_late_join_markers,
    machine_node_for_job,
    upsert_student_machine_mapping,
)
from app.services.vm import batch_provision_service

logger = logging.getLogger(__name__)

# running 超過這段時間沒完成的 task，重試時視為 worker 已死而非仍在進行。
# 和回收器提早回收補加工作用同一個值，定義在 batch_provision_service（本模組
# 匯入它，反過來會循環）
STALE_TASK_MINUTES = batch_provision_service.STALE_TASK_MINUTES

#: 可以重試建機的班級狀態
_RETRYABLE_CLASS_STATUSES = {
    TeachingClassStatus.partial_failed,
    TeachingClassStatus.provisioning,
}
#: 已經結束、worker 不會再往下做的工作狀態
_FINISHED_JOB_STATUSES = {
    BatchProvisionJobStatus.completed,
    BatchProvisionJobStatus.failed,
    BatchProvisionJobStatus.rejected,
    BatchProvisionJobStatus.cancelled,
}
#: 已核准、還沒結束的工作狀態
_BUILDING_JOB_STATUSES = {
    BatchProvisionJobStatus.approved,
    BatchProvisionJobStatus.pending,
    BatchProvisionJobStatus.running,
}
#: 尚未結束、退回編輯前要取消的工作狀態
_UNFINISHED_JOB_STATUSES = {
    BatchProvisionJobStatus.pending_review,
    *_BUILDING_JOB_STATUSES,
}


def node_source_params(node: TeachingClassMachineNode) -> dict:
    if node.source_type == "template" and node.source_template_id:
        return {"vm_template_id": str(node.source_template_id)}
    if node.resource_type.lower() == "lxc":
        # 不帶 custom_unprivileged：容器一律非特權，由 batch_provision_service 決定
        return {
            "ostemplate": node.custom_image_ref,
            "storage": "local-lvm",
        }
    return {
        "template_id": int(node.custom_image_ref or "0"),
        "storage": "local-lvm",
        "username": node.custom_username or "student",
    }


def submit_node_job(
    session: Session,
    *,
    item: TeachingClass,
    node: TeachingClassMachineNode,
    member_user_ids: list[uuid.UUID],
    retry: bool = False,
    late_join_by: uuid.UUID | None = None,
) -> uuid.UUID:
    """替一個機器節點建立批次佈建 job，回傳 job id。

    開關機的時間不寫在 job 上：排程器每輪直接從班級的每週時段算。

    ``late_join_by`` 有值時建的是補加學生的工作：由這位使用者核准、建立時
    就是 approved、以 ``late_join_node_id`` 指向這個節點（節點的
    ``batch_job_id`` 不動），而且不 commit，交給呼叫端在同一個交易裡一起
    commit 後再入列。規格、到期日與 IP 預留前綴和一般工作用同一份。

    ``retry=True`` 同樣不 commit：新工作與節點改指要在同一個交易生效，否則
    中途失敗會留下沒有節點指著的待審工作。
    """
    if late_join_by is not None:
        suffix = f"-j{uuid.uuid4().hex[:8]}"
        job_options: dict[str, Any] = {
            "initial_status": BatchProvisionJobStatus.approved,
            "reviewer_id": late_join_by,
            "late_join_node_id": node.id,
            "commit": False,
        }
    elif retry:
        suffix = f"-r{uuid.uuid4().hex[:8]}"
        job_options = {"commit": False}
    else:
        suffix = ""
        job_options = {}
    return batch_provision_service.submit_batch_job_for_users(
        session=session,
        member_user_ids=member_user_ids,
        teaching_class_id=item.id,
        initiated_by_id=item.owner_id,
        resource_type="lxc" if node.resource_type.lower() == "lxc" else "qemu",
        hostname_prefix=(
            f"{item.code.lower().replace('_', '-')[:35]}-{node.sort_order + 1}{suffix}"
        ),
        params={
            **node_source_params(node),
            "cores": node.cpu,
            "memory": node.memory_mb,
            "disk_size": node.disk_gb,
            "rootfs_size": node.disk_gb,
            "environment_type": f"{item.name}-{node.role}",
            # 老師取的機器名：和快速練習走同一個欄位，學生在清單上才會看到
            # 「n8n」而不是 cls-973465c8-1-1 這種產生出來的主機名
            "os_info": node.name,
            "expiry_date": item.end_date.isoformat(),
            "ip_reservation_prefix": f"{item.id}:{node.node_key}",
        },
        capacity_reserved=True,
        **job_options,
    )


def _find_existing_resource(
    *,
    session: Session,
    item: TeachingClass,
    node: TeachingClassMachineNode,
    task: BatchProvisionTask,
) -> Resource | None:
    """這位學生這個節點已經建好的機器；找不到回 None。

    先看目前這份工作。再看更早的工作：舊工作晚到成功時，節點的
    ``batch_job_id`` 已被重試改指新工作，只認目前工作 id 會認不回那台，
    之後的重試又會撞同一個 IP 預留而永遠失敗。較早的工作用
    ``machine_node_for_job``（``ip_reservation_prefix`` 反查節點）認出是不是
    這個節點，再看它有沒有替這位學生建過機器。
    """
    resource = session.exec(
        select(Resource).where(
            Resource.batch_job_id == task.job_id,
            Resource.user_id == task.user_id,
        )
    ).first()
    if resource is not None:
        return resource
    current_job = session.get(BatchProvisionJob, task.job_id)
    if current_job is None or current_job.created_at is None:
        return None
    candidates = session.exec(
        select(BatchProvisionJob)
        .where(
            BatchProvisionJob.teaching_class_id == item.id,
            BatchProvisionJob.id != task.job_id,
        )
        .order_by(col(BatchProvisionJob.created_at).desc())
    ).all()
    for candidate in candidates:
        if candidate.created_at is None or candidate.created_at >= current_job.created_at:
            continue
        found_node = machine_node_for_job(session, candidate)
        if found_node is None or found_node.id != node.id:
            continue
        if (
            session.exec(
                select(BatchProvisionTask).where(
                    BatchProvisionTask.job_id == candidate.id,
                    BatchProvisionTask.user_id == task.user_id,
                )
            ).first()
            is None
        ):
            continue
        resource = session.exec(
            select(Resource).where(
                Resource.batch_job_id == candidate.id,
                Resource.user_id == task.user_id,
            )
        ).first()
        if resource is not None:
            return resource
    return None


def recover_existing_task_resource(
    *,
    session: Session,
    item: TeachingClass,
    node: TeachingClassMachineNode,
    task: BatchProvisionTask,
) -> bool:
    """Recover a VM created before a worker crash instead of cloning twice."""
    resource = _find_existing_resource(
        session=session, item=item, node=node, task=task
    )
    if resource is None:
        return False
    try:
        proxmox_service.find_resource(resource.vmid, strict=True)
    except NotFoundError:
        resource_service.delete_orphan_db_record(
            session=session,
            vmid=resource.vmid,
            user_id=item.owner_id,
        )
        session.commit()
        return False
    except Exception:
        logger.exception(
            "Failed to verify existing class resource class_id=%s vmid=%s",
            item.id,
            resource.vmid,
        )
        raise BadRequestError(
            t("teachingClasses.cannotVerifyResourceRetryLater")
        ) from None

    resource_repo.assign_to_teaching_class(
        session=session,
        vmid=resource.vmid,
        teaching_class_id=item.id,
        commit=False,
    )
    enrollment = session.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == item.id,
            TeachingClassStudent.user_id == task.user_id,
        )
    ).first()
    if enrollment is None:
        raise BadRequestError(t("teachingClasses.provisionedUserNoLongerInClass"))
    upsert_student_machine_mapping(
        session,
        enrollment_id=enrollment.id,
        node_id=node.id,
        task_id=task.id,
    )
    task.status = BatchProvisionTaskStatus.completed
    task.vmid = resource.vmid
    task.error = None
    task.finished_at = get_datetime_utc()
    session.add(task)
    # 認回了機器，班級就不是「資源已回收」：清掉殘留的回收旗標，否則
    # 之後封存時回收失敗就再也沒有重試機會（呼叫端 commit 後才生效）。
    item.resources_reclaimed_at = None
    session.add(item)
    session.flush()
    return True


def _close_abandoned_builds(
    session: Session, jobs: list[BatchProvisionJob]
) -> None:
    """重試前確認班級的建機工作都不會再往下做；worker 已停掉的在這裡結案。

    只要有一份工作還在進行（已核准等 worker、或 worker 仍有心跳）就拋
    BadRequestError，什麼都不改：重試會把節點改指新工作，還在跑的工作一旦被
    結案，worker 就會略過其餘還沒輪到的學生，而他們又不在新工作裡。

    執行中但 worker 已經停掉的工作：鎖住後再確認一次，然後把所有沒結束的
    task（建到一半的與還沒輪到的）連同工作在同一個交易標成結束。之後 worker
    就算又活過來也不會再替這些 task 建機器（``claim_pending_task``），所以
    他們全部都能安全地交給新工作。
    """
    from app.services.teaching import class_status_service

    if any(class_status_service.job_in_progress(session, job) for job in jobs):
        raise BadRequestError(t("teachingClasses.stillBuildingRetryLater"))
    for job in jobs:
        if job.status != BatchProvisionJobStatus.running:
            continue
        session.refresh(job, with_for_update=True)
        if class_status_service.job_in_progress(session, job):
            # 等鎖的期間 worker 恢復了
            session.rollback()
            raise BadRequestError(t("teachingClasses.stillBuildingRetryLater"))
        if job.status == BatchProvisionJobStatus.running:
            for task in bp_repo.get_job_tasks(session=session, job_id=job.id):
                bp_repo.mark_task_failed_if_open(
                    session=session,
                    task_id=task.id,
                    error="Stale provisioning task superseded by class retry",
                )
            # 終態由 recount_job 決定，與 worker 收尾同一條規則：全部失敗才是
            # failed。已建好的機器仍屬於班級，排程器的週期開關機只認
            # completed，標成 failed 會讓這些學生整學期都不再自動開機。
            job.status = BatchProvisionJobStatus.failed
            job.finished_at = get_datetime_utc()
            session.add(job)
            bp_repo.recount_job(session=session, job_id=job.id)
        session.commit()


def _recover_or_fail_task(
    session: Session,
    *,
    item: TeachingClass,
    node: TeachingClassMachineNode,
    task: BatchProvisionTask,
) -> bool:
    """認回一台沒建完的 task 的機器；認不回就確定標成失敗。回傳是否認回。

    自己一個交易並 commit：先鎖工作再動 task（和 worker 收尾同一個順序），
    計數與終態由 ``recount_job`` 重算，被回收標成 failed 的工作認回機器後會
    改回 completed，排程器才會照課表替它開機。
    """
    job_id, task_id = task.job_id, task.id
    bp_repo.lock_job(session=session, job_id=job_id)
    recovered = recover_existing_task_resource(
        session=session, item=item, node=node, task=task
    )
    if not recovered:
        # 認回途中可能已經 commit（清掉機器不存在的資源列），鎖跟著放掉了
        bp_repo.lock_job(session=session, job_id=job_id)
        bp_repo.mark_task_failed_if_open(
            session=session,
            task_id=task_id,
            error="Incomplete task superseded by class retry",
        )
    bp_repo.recount_job(session=session, job_id=job_id)
    session.commit()
    return recovered


def _resubmit_missing_node(
    session: Session,
    *,
    item: TeachingClass,
    node: TeachingClassMachineNode,
) -> tuple[bool, int]:
    """節點完全沒有工作時（送出中途失敗、審核前就缺一份），替全班補送一份。

    送出時每個節點各自 commit，中途失敗的節點不會有工作；審核擋下缺節點的
    核准後，這裡是缺節點回到 provisioning／partial_failed 時唯一的補送路徑。
    沒有名單列就沒有人可以建，回傳 (False, 0)。
    """
    students = _class_students(session, item.id)
    if not students:
        return False, 0
    member_user_ids = [row.user_id for row in students]
    # 鎖住班級再確認一次：同時送出的重試只有一個能替這個節點建新工作，
    # 期間被封存的班級也不再送出。新工作與節點改指在同一個交易 commit
    session.refresh(item, with_for_update={"key_share": True})
    if item.status not in _RETRYABLE_CLASS_STATUSES | {
        TeachingClassStatus.pending_review
    }:
        session.rollback()
        raise BadRequestError(t("teachingClasses.onlyFailedCanRetry"))
    session.refresh(node)
    if node.batch_job_id is not None:
        session.rollback()
        logger.warning(
            "Class %s node %s already points at a job; a concurrent retry "
            "submitted it first",
            item.id,
            node.id,
        )
        return False, 0
    ip_management_service.reserve_ips(
        session,
        teaching_class_id=item.id,
        reservation_keys=[
            class_capacity_service.class_ip_reservation_key(
                item.id, node.node_key, user_id
            )
            for user_id in member_user_ids
        ],
    )
    node.batch_job_id = submit_node_job(
        session=session,
        item=item,
        node=node,
        member_user_ids=member_user_ids,
        retry=True,
    )
    session.add(node)
    session.commit()
    return True, 0


def _retry_node(
    session: Session,
    *,
    item: TeachingClass,
    node: TeachingClassMachineNode,
) -> tuple[bool, int]:
    """處理一個節點沒建完的 task；回傳 (是否重新送出, 認回的 task 數)。

    只處理已經結束的工作，而且所有不是 completed 的 task 都會被認回或重新
    送出，不會有學生留在舊工作裡。還在等審核的工作沒有東西可以重試。
    節點完全沒有工作時，改替全班補送一份新工作（``_resubmit_missing_node``）。
    """
    job = session.get(BatchProvisionJob, node.batch_job_id) if node.batch_job_id else None
    if job is None:
        return _resubmit_missing_node(session, item=item, node=node)
    if job.status not in _FINISHED_JOB_STATUSES:
        return False, 0
    job_id = job.id
    recovered = 0
    retry_user_ids: list[uuid.UUID] = []
    for task in bp_repo.get_job_tasks(session=session, job_id=job_id):
        if task.status == BatchProvisionTaskStatus.completed:
            continue
        user_id = task.user_id
        if _recover_or_fail_task(session, item=item, node=node, task=task):
            recovered += 1
        else:
            retry_user_ids.append(user_id)
    if not retry_user_ids:
        return False, recovered

    # 鎖住班級再確認一次：兩個同時送出的重試只有一個能替這個節點建新工作，
    # 期間被封存的班級也不再送出。新工作與節點改指在同一個交易 commit
    session.refresh(item, with_for_update={"key_share": True})
    if item.status not in _RETRYABLE_CLASS_STATUSES | {
        TeachingClassStatus.pending_review
    }:
        session.rollback()
        raise BadRequestError(t("teachingClasses.onlyFailedCanRetry"))
    session.refresh(node)
    if node.batch_job_id != job_id:
        session.rollback()
        logger.warning(
            "Class %s node %s already points at a newer job; a concurrent retry "
            "resubmitted job %s",
            item.id,
            node.id,
            job_id,
        )
        return False, recovered
    # 認回失敗時孤兒清理可能已把這台的 IP 預留列整列刪掉；不補回的話新工作的
    # allocate_ip 會找不到預留而永遠重試失敗。已存在的預留由 reserve_ips 原樣保留。
    ip_management_service.reserve_ips(
        session,
        teaching_class_id=item.id,
        reservation_keys=[
            class_capacity_service.class_ip_reservation_key(
                item.id, node.node_key, user_id
            )
            for user_id in retry_user_ids
        ],
    )
    node.batch_job_id = submit_node_job(
        session=session,
        item=item,
        node=node,
        member_user_ids=retry_user_ids,
        retry=True,
    )
    session.add(node)
    session.commit()
    return True, recovered


def _current_jobs(
    session: Session, nodes: list[TeachingClassMachineNode]
) -> list[BatchProvisionJob]:
    """各節點目前指到的建機工作（查不到的略過）。"""
    return [
        job
        for node in nodes
        if node.batch_job_id
        and (job := session.get(BatchProvisionJob, node.batch_job_id)) is not None
    ]


def retry_failed_class(session: Session, *, item: TeachingClass) -> None:
    """重跑班級裡失敗／殘留的佈建 task，並依結果推進班級狀態。

    - 還有建機工作在進行 → 400，等這一輪結束再重試（``_close_abandoned_builds``）
    - 有 task 重新送出 → 班級回到 ``pending_review`` 等審核
    - 只有復原、沒有重新送出且所有 job 都完成 → 套用拓樸並轉 ``active``
    - 什麼都沒做 → 依原狀態決定：``provisioning`` 視為沒有可重試的項目（400）
    """
    from app.services.teaching import class_status_service

    if item.status not in _RETRYABLE_CLASS_STATUSES:
        raise BadRequestError(t("teachingClasses.onlyFailedCanRetry"))
    nodes = _class_nodes(session, item.id)
    _close_abandoned_builds(session, _current_jobs(session, nodes))
    submitted = 0
    recovered = 0
    for node in nodes:
        resubmitted, node_recovered = _retry_node(session, item=item, node=node)
        submitted += int(resubmitted)
        recovered += node_recovered

    # 上面每一步各自 commit 過：重讀班級，期間被封存或已由另一個重試送審的
    # 不能用這裡的結果蓋掉
    session.refresh(item)
    if item.status == TeachingClassStatus.pending_review:
        # 已經送審（可能是另一個重試先送的）：回收旗標仍要清掉，班級
        # 還在重新建機，舊值不該擋住之後封存回收的重試。
        item.resources_reclaimed_at = None
        session.add(item)
        session.commit()
        return
    if item.status not in _RETRYABLE_CLASS_STATUSES:
        raise BadRequestError(t("teachingClasses.onlyFailedCanRetry"))
    current_jobs = _current_jobs(session, nodes)
    if submitted or any(
        job.status == BatchProvisionJobStatus.pending_review for job in current_jobs
    ):
        item.status = TeachingClassStatus.pending_review
    elif item.status == TeachingClassStatus.provisioning and not recovered:
        raise BadRequestError(t("teachingClasses.noFailedOrStaleTasksToRetry"))
    elif not class_status_service.jobs_all_ready(nodes, current_jobs):
        item.status = TeachingClassStatus.provisioning
    else:
        topology_errors = class_status_service.activate_class(
            session, item, current_jobs
        )
        if topology_errors:
            raise BadRequestError(
                t(
                    "teachingClasses.topologyRetryFailed",
                    details="；".join(topology_errors),
                )
            )
    # 重試成功（重新送出、認回或推進狀態）：班級正在重新建機或已恢復，
    # 殘留的回收旗標清掉，否則之後封存時回收失敗就再也沒有重試機會。
    item.resources_reclaimed_at = None
    item.updated_at = get_datetime_utc()
    session.add(item)
    session.commit()


def _class_nodes(
    session: Session, class_id: uuid.UUID
) -> list[TeachingClassMachineNode]:
    """班級的機器節點，依編輯器排序。"""
    return list(
        session.exec(
            select(TeachingClassMachineNode)
            .where(TeachingClassMachineNode.class_id == class_id)
            .order_by(col(TeachingClassMachineNode.sort_order))
            .execution_options(populate_existing=True)
        ).all()
    )


def _class_students(
    session: Session, class_id: uuid.UUID
) -> list[TeachingClassStudent]:
    return list(
        session.exec(
            select(TeachingClassStudent)
            .where(TeachingClassStudent.class_id == class_id)
            .order_by(col(TeachingClassStudent.joined_at))
            .execution_options(populate_existing=True)
        ).all()
    )


def revert_class_to_planning(
    session: Session,
    item: TeachingClass,
    nodes: list[TeachingClassMachineNode],
) -> None:
    """把班級退回可編輯的 planning：解除節點與 job 的關聯、放掉容量並解鎖。

    審核退回與「重設失敗班級」共用這段收尾；不 commit，由呼叫端決定。
    補加學生的標記一併清掉：重新送出後他們由節點的主工作建機器，和其他人一樣。
    """
    for node in nodes:
        node.batch_job_id = None
        session.add(node)
    clear_late_join_markers(session, item.id)
    class_capacity_service.release(session, class_id=item.id)
    item.status = TeachingClassStatus.planning
    item.locked_at = None
    item.updated_at = get_datetime_utc()
    session.add(item)


def select_course(
    session: Session,
    *,
    item: TeachingClass,
    course_version_id: uuid.UUID,
    current_user: object,
) -> None:
    """班級改用某個已發佈的課程版本：依版本的機器節點整批重建班級節點。"""
    from app.core.authorizers import require_teaching_access

    if item.status != TeachingClassStatus.planning or item.locked_at is not None:
        raise BadRequestError(t("teachingClasses.courseLockedCannotChange"))
    version = session.get(CourseEnvironmentVersion, course_version_id)
    if version is None or version.status != CourseEnvironmentVersionStatus.published:
        raise BadRequestError(t("teachingClasses.onlyPublishedCourseVersion"))
    environment = session.get(CourseEnvironment, version.environment_id)
    if environment is None:
        raise NotFoundError(t("teachingClasses.courseEnvironmentNotFound"))
    if environment.usage_scope not in {"course", "both"}:
        raise BadRequestError(t("teachingClasses.environmentNotForFormalCourse"))
    require_teaching_access(current_user, environment.owner_id)
    source_nodes = list(
        session.exec(
            select(CourseEnvironmentNode)
            .where(CourseEnvironmentNode.version_id == version.id)
            .order_by(col(CourseEnvironmentNode.sort_order))
        ).all()
    )
    if not source_nodes:
        raise BadRequestError(t("teachingClasses.courseVersionNoMachines"))
    session.exec(
        delete(TeachingClassMachineNode).where(
            col(TeachingClassMachineNode.class_id) == item.id
        )
    )
    for node in source_nodes:
        session.add(
            TeachingClassMachineNode(
                class_id=item.id,
                node_key=node.node_key,
                source_type=node.source_type,
                source_template_id=node.source_template_id,
                custom_image_ref=node.custom_image_ref,
                custom_storage=None,
                custom_username=node.custom_username,
                # 舊的環境版本可能還存著 False，不照抄
                custom_unprivileged=True,
                name=node.name,
                role=node.role,
                resource_type=node.resource_type,
                cpu=node.cpu,
                memory_mb=node.memory_mb,
                # 克隆機不可能小於來源範本；把下限寫進班級節點，之後的容量
                # 預檢、IP/資源保留與開機才會用同一個數字。
                disk_gb=provisioning_service.clone_source_disk_gb(session, node),
                network=node.network,
                sort_order=node.sort_order,
            )
        )
    # 換課程版本後機器節點整批重建：新版本沒有的節點，週次指向它就會讓
    # 學生端看不到任何機器，改回「全部機器」
    new_keys = {node.node_key for node in source_nodes}
    for week in session.exec(
        select(TeachingClassWeek).where(
            TeachingClassWeek.class_id == item.id,
            col(TeachingClassWeek.target_node_key).is_not(None),
        )
    ).all():
        if week.target_node_key not in new_keys:
            week.target_node_key = None
            session.add(week)
    item.course_version_id = version.id
    item.updated_at = get_datetime_utc()
    session.add(item)
    session.commit()


def require_node_templates_ready(
    session: Session, nodes: list[TeachingClassMachineNode]
) -> None:
    """範本來源的節點，範本都必須存在且 ready；否則拋 BadRequestError。"""
    for node in nodes:
        if node.source_type != "template" or not node.source_template_id:
            continue
        template = session.get(VMTemplate, node.source_template_id)
        if template is None or template.status != VMTemplateStatus.ready:
            raise BadRequestError(t("course_env.template_not_ready", name=node.name))


def _recover_failed_provision_submit(session: Session, item: TeachingClass) -> None:
    """送出批次 job 中途失敗時，讓班級回到還能處理的狀態。

    鎖與容量保留在送 job 前就 commit 了；若就此放著，班級會卡在
    「planning + locked_at」：/provision 因鎖拒絕、reset/retry 要求
    partial_failed、審核又找不到 pending job，只剩封存一途。
    - 一個 job 都沒建成：放掉容量與 IP、解鎖，回到可以重送的 planning。
    - 已經建了部分 job：轉成 pending_review，交給既有的審核／退回流程
      （退回會放掉容量並解鎖）收尾。
    """
    session.rollback()
    if any(node.batch_job_id for node in _class_nodes(session, item.id)):
        item.status = TeachingClassStatus.pending_review
    else:
        class_capacity_service.release(session, class_id=item.id)
        item.locked_at = None
    item.updated_at = get_datetime_utc()
    session.add(item)
    session.commit()


def _node_snapshot(node: TeachingClassMachineNode) -> tuple:
    """預留時用到的節點欄位快照：reserve 後比對，期間被改過就不能照舊送出。"""
    return (
        node.id,
        node.node_key,
        node.source_type,
        node.source_template_id,
        node.custom_image_ref,
        node.custom_storage,
        node.custom_username,
        node.custom_unprivileged,
        node.name,
        node.role,
        node.resource_type,
        node.cpu,
        node.memory_mb,
        node.disk_gb,
        node.network,
        node.sort_order,
        node.batch_job_id,
    )


def _student_snapshot(row: TeachingClassStudent) -> tuple:
    return (row.id, row.user_id, row.status)


def provision_class(
    session: Session,
    *,
    item: TeachingClass,
    nodes: list[TeachingClassMachineNode],
    students: list[TeachingClassStudent],
) -> None:
    """保留容量、鎖定班級並替每個機器節點送出批次 job，班級轉待審核。

    ``students`` 是班級全部的成員列，含老師自己那一列（status=instructor）。
    那一列在建立班級時預設就有，名單有沒有完成只看學生
    （``class_capacity_service.has_enrolled_student``），不然每個班級一建好
    就都算「有名單」了。

    呼叫端傳進來的 ``nodes``／``students`` 是等鎖之前讀到的快照。因此先鎖住
    班級列再重讀節點與名單，預留之後再驗一次：名單或節點變了就回滾預留並
    拒絕，讓呼叫端用新名單重新送出，而不是把沒預留過的人漏掉。
    """
    # 先鎖班級列，再重讀：等鎖的期間另一個請求送出、封存或改了名單，都要
    # 在預留之前看得到。排他列鎖要持有到 ``locked_at`` commit：名單異動入口
    # 用同一種鎖，期間加入或移除的學生會等到鎖定之後才被拒絕，不會漏進
    # 預留與工作之外。reserve() 內部也會再鎖同一列（同一個交易，同一把鎖）。
    session.refresh(item, with_for_update=True)
    nodes = _class_nodes(session, item.id)
    students = _class_students(session, item.id)
    if not nodes or not class_capacity_service.has_enrolled_student(students):
        raise BadRequestError(t("teachingClasses.studentsAndMachinesRequired"))
    if item.status != TeachingClassStatus.planning or item.locked_at is not None:
        raise BadRequestError(t("teachingClasses.classLockedOrSubmitted"))
    if item.course_version_id is None:
        raise BadRequestError(t("teachingClasses.selectPublishedCourseFirst"))
    # 送 job 時才會發現範本不是 ready（例如範本正在更新），那時容量與鎖
    # 都已經 commit 了；先在沒有任何副作用前擋下來。
    require_node_templates_ready(session, nodes)
    reserved_nodes = sorted((_node_snapshot(node) for node in nodes), key=lambda s: str(s[0]))
    reserved_students = sorted(
        (_student_snapshot(row) for row in students), key=lambda s: str(s[0])
    )
    class_capacity_service.reserve(
        session,
        class_id=item.id,
        course_version_id=item.course_version_id,
        nodes=nodes,
        students=students,
    )
    # 排他列鎖要持有到下面的 locked_at commit，名單與節點的異動入口取
    # 班級列鎖，期間會等到這邊結束；仍重讀班級狀態與名單／節點當作備援
    # （例如沒有列鎖的資料庫），不是「規劃中、未鎖定」、或名單／節點和預留
    # 時不一樣，就整個回滾預留，才不會同一班送出兩批建機工作、把已封存的
    # 班級改回待審核，或漏掉預檢期間加入的學生。
    session.refresh(item)
    if item.status != TeachingClassStatus.planning or item.locked_at is not None:
        session.rollback()
        raise BadRequestError(t("teachingClasses.classLockedOrSubmitted"))
    if sorted(
        (_node_snapshot(node) for node in _class_nodes(session, item.id)),
        key=lambda s: str(s[0]),
    ) != reserved_nodes or sorted(
        (_student_snapshot(row) for row in _class_students(session, item.id)),
        key=lambda s: str(s[0]),
    ) != reserved_students:
        session.rollback()
        raise BadRequestError(t("teachingClasses.rosterChangedDuringProvision"))
    item.locked_at = get_datetime_utc()
    session.add(item)
    session.commit()
    member_user_ids = [row.user_id for row in students]
    try:
        for node in nodes:
            if node.batch_job_id:
                continue
            node.batch_job_id = submit_node_job(
                session=session,
                item=item,
                node=node,
                member_user_ids=member_user_ids,
            )
            session.add(node)
            session.commit()
    except Exception:
        _recover_failed_provision_submit(session, item)
        raise
    # 逐節點送工作期間班級可能已被封存（封存會取消待審工作）：重讀後
    # 不是 planning 就不要把已封存的班級改回待審核。
    session.refresh(item, with_for_update=True)
    if item.status != TeachingClassStatus.planning:
        return
    item.status = TeachingClassStatus.pending_review
    item.updated_at = get_datetime_utc()
    session.add(item)
    session.commit()


def reset_failed_class(session: Session, *, item: TeachingClass) -> None:
    """建機全數失敗（沒有任何一台成功）時，把班級退回 planning 重新編輯。

    先鎖住班級與各工作再判斷：有 task 還在 running 就拒絕，舊工作不能被
    解除關聯後繼續建機、留下無主機器。其餘尚未結束的工作與 pending task
    在同一個交易標成 cancelled／failed，worker 之後領不到這些 task，
    才解除節點關聯並退回 planning。
    """
    if item.status != TeachingClassStatus.partial_failed:
        raise BadRequestError(t("teachingClasses.onlyFailedCanResetToEdit"))
    session.refresh(item, with_for_update={"key_share": True})
    if item.status != TeachingClassStatus.partial_failed:
        session.rollback()
        raise BadRequestError(t("teachingClasses.onlyFailedCanResetToEdit"))
    # 鎖住班級的全部工作（含節點已改指後殘留的舊工作），鎖的順序一律
    # 由小到大，避免和 worker 收尾的鎖順序互鎖
    job_ids = sorted(
        {
            job.id
            for job in session.exec(
                select(BatchProvisionJob).where(
                    BatchProvisionJob.teaching_class_id == item.id
                )
            ).all()
        },
        key=lambda job_id: job_id.int,
    )
    locked_jobs: list[BatchProvisionJob] = []
    for job_id in job_ids:
        locked = bp_repo.lock_job(session=session, job_id=job_id)
        if locked is not None:
            locked_jobs.append(locked)
    for job in locked_jobs:
        if any(
            task.status == BatchProvisionTaskStatus.running
            for task in bp_repo.get_job_tasks(session=session, job_id=job.id)
        ):
            session.rollback()
            raise BadRequestError(t("teachingClasses.stillBuildingResetLater"))
    enrollment_ids = [row.id for row in _class_students(session, item.id)]
    machine_rows: list[TeachingClassStudentMachine] = []
    if enrollment_ids:
        machine_rows = list(
            session.exec(
                select(TeachingClassStudentMachine).where(
                    col(TeachingClassStudentMachine.class_student_id).in_(
                        enrollment_ids
                    )
                )
            ).all()
        )
    if any(row.vmid is not None for row in machine_rows):
        session.rollback()
        raise BadRequestError(t("teachingClasses.partialMachinesUseRetry"))
    now = get_datetime_utc()
    for job in locked_jobs:
        if job.status not in _UNFINISHED_JOB_STATUSES:
            continue
        for task in bp_repo.get_job_tasks(session=session, job_id=job.id):
            if task.status == BatchProvisionTaskStatus.pending:
                bp_repo.mark_task_failed_if_open(
                    session=session,
                    task_id=task.id,
                    error="Class reset to planning before provisioning completed",
                )
        job.status = BatchProvisionJobStatus.cancelled
        job.finished_at = now
        session.add(job)
        bp_repo.recount_job(session=session, job_id=job.id)
    for row in machine_rows:
        session.delete(row)
    revert_class_to_planning(session, item, _class_nodes(session, item.id))
    session.commit()


def reconcile_class(session: Session, *, item: TeachingClass) -> None:
    """把建機工作的結果寫回班級：學生機器對應、班級狀態、必要時套用拓樸。"""
    from app.services.teaching import class_status_service

    if item.status == TeachingClassStatus.archived:
        return
    enrollment_by_user = {row.user_id: row for row in _class_students(session, item.id)}
    for node in _class_nodes(session, item.id):
        job = (
            session.get(BatchProvisionJob, node.batch_job_id)
            if node.batch_job_id
            else None
        )
        if not job:
            continue
        tasks = session.exec(
            select(BatchProvisionTask).where(BatchProvisionTask.job_id == job.id)
        ).all()
        for task in tasks:
            enrollment = enrollment_by_user.get(task.user_id)
            if not enrollment:
                continue
            upsert_student_machine_mapping(
                session,
                enrollment_id=enrollment.id,
                node_id=node.id,
                task_id=task.id,
            )
    class_status_service.recompute(session=session, class_id=item.id)
    session.commit()
    session.refresh(item)


def _class_has_machines(session: Session, class_id: uuid.UUID) -> bool:
    """這個班級是不是還有任何一台機器，不論是哪一次送出的工作建的。

    重試後節點改指新工作，先前建好的機器只記在舊工作上，所以不能只看節點
    目前的工作。用資源列判斷：掛在班級下的，加上班級任何一份工作建出來、但
    worker 中斷而還沒掛上班級的。資源回收桶裡的機器還在 PVE 上，也算。
    """
    statement = select(Resource.vmid).where(
        or_(
            col(Resource.teaching_class_id) == class_id,
            col(Resource.batch_job_id).in_(
                select(BatchProvisionJob.id).where(
                    BatchProvisionJob.teaching_class_id == class_id
                )
            ),
        )
    )
    return session.exec(with_trashed(statement)).first() is not None


def review_teaching_class(
    session: Session,
    *,
    item: TeachingClass,
    reviewer_id: uuid.UUID,
    decision: BatchProvisionJobStatus,
    review_comment: str | None = None,
    job_ids: list[uuid.UUID] | None = None,
) -> list[BatchProvisionJob]:
    """管理員一次審核班級所有待審 job，並依結果推進班級狀態。

    - 核准 → 班級轉 ``provisioning``
    - 退回且班級已有機器（含先前的工作建好的）或還有工作在建 →
      ``partial_failed``（交給重試／回收）
    - 退回且整個班級一台都沒有 → 退回 ``planning`` 並放掉容量
    """
    nodes = _class_nodes(session, item.id)
    jobs = [
        job
        for job_id in (node.batch_job_id for node in nodes if node.batch_job_id)
        if (job := bp_repo.get_job(session=session, job_id=job_id)) is not None
    ]
    pending_ids = [
        job.id for job in jobs if job.status == BatchProvisionJobStatus.pending_review
    ]
    # 呼叫端帶了畫面看到的 job 清單時，要和當下待審的集合完全相同才審核：
    # 中間若有其他人駁回、老師改完重送，畫面上的內容就不是待審的了，
    # 不可審核審核者沒看過的批次。沒給時照舊（相容既有呼叫端）。
    if job_ids is not None and set(job_ids) != set(pending_ids):
        raise ConflictError(t("batchProvision.jobsChanged"))
    # 保留原本審核頁看到的訊息；review_batch_jobs 自己的同類檢查給其他呼叫端用
    if not pending_ids:
        raise BadRequestError(t("batchProvision.noPendingJobs"))
    # 送出中途失敗、部分節點沒有工作時，核准只會讓班級永遠停在建立中：
    # 每個節點都查得到工作才能核准，否則只能退回重新送出
    if decision == BatchProvisionJobStatus.approved and (
        any(node.batch_job_id is None for node in nodes)
        or len(jobs) != len(nodes)
    ):
        raise BadRequestError(t("teachingClasses.approveRequiresEveryNodeJob"))
    reviewed = batch_provision_service.review_batch_jobs(
        session=session,
        job_ids=pending_ids,
        reviewer_id=reviewer_id,
        decision=decision,
        review_comment=review_comment,
    )
    # review_batch_jobs 內部已 commit：期間班級可能已被封存並取消工作。
    # 鎖住重讀後已封存就只回審核結果，不把班級改回 provisioning／
    # partial_failed／planning。
    session.refresh(item, with_for_update=True)
    if item.status == TeachingClassStatus.archived:
        return reviewed
    if decision == BatchProvisionJobStatus.approved:
        item.status = TeachingClassStatus.provisioning
    elif _class_has_machines(session, item.id) or any(
        job.status in _BUILDING_JOB_STATUSES for job in jobs
    ):
        item.status = TeachingClassStatus.partial_failed
    else:
        revert_class_to_planning(session, item, nodes)
    item.updated_at = get_datetime_utc()
    session.add(item)
    session.commit()
    return reviewed


__all__ = [
    "STALE_TASK_MINUTES",
    "node_source_params",
    "provision_class",
    "reconcile_class",
    "recover_existing_task_resource",
    "require_node_templates_ready",
    "reset_failed_class",
    "retry_failed_class",
    "revert_class_to_planning",
    "review_teaching_class",
    "select_course",
    "submit_node_job",
]
