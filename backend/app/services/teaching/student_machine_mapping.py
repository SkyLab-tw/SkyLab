"""「這位學生的這台班級機器」對應列的寫入，以及建機工作與機器節點的對應。

建機 worker（``batch_provision_service._sync_class_machine_mapping``）、
老師按 reconcile、以及重試時復原殘留機器三條路徑共用同一套 upsert。
本模組刻意只依賴 ``app.models``，讓 ``services/vm``、``services/network`` 與
``services/teaching`` 都能 import 而不形成循環。
"""

from __future__ import annotations

import uuid

from sqlmodel import Session, col, select

from app.models import (
    BatchProvisionJob,
    BatchProvisionTask,
    TeachingClassMachineNode,
    TeachingClassStudent,
    TeachingClassStudentMachine,
)


def machine_node_for_job(
    session: Session, job: BatchProvisionJob
) -> TeachingClassMachineNode | None:
    """這份建機工作替哪個機器節點建機器。

    補加工作自己記著節點（``late_join_node_id``）；一般工作反過來由節點的
    ``batch_job_id`` 指過來。重試後節點改指新的工作，舊工作就查不到節點：
    這時改用工作建立時記在 ``template_params`` 的 ``ip_reservation_prefix``
    （``{class_id}:{node_key}``，node_key 跨重試穩定）反查，晚到成功的舊
    工作才能把對應列寫回正確的節點。
    """
    if job.late_join_node_id is not None:
        return session.get(TeachingClassMachineNode, job.late_join_node_id)
    node = session.exec(
        select(TeachingClassMachineNode).where(
            TeachingClassMachineNode.batch_job_id == job.id
        )
    ).first()
    if node is not None:
        return node
    prefix = _reservation_prefix_node_key(job)
    if prefix is None:
        return None
    return session.exec(
        select(TeachingClassMachineNode).where(
            TeachingClassMachineNode.class_id == job.teaching_class_id,
            TeachingClassMachineNode.node_key == prefix,
        )
    ).first()


def _reservation_prefix_node_key(job: BatchProvisionJob) -> str | None:
    """從工作的 ``ip_reservation_prefix`` 取出 node_key；格式不對就回 None。

    ``template_params`` 相容遷移前以 JSON 字串存放的舊值（和
    ``batch_provision`` repository 的 ``job_params`` 同一套讀法），不經
    repository 是為了讓本模組只依賴 ``app.models``。
    """
    import json

    value = getattr(job, "template_params", None)
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    if not isinstance(value, dict):
        return None
    prefix = value.get("ip_reservation_prefix")
    if not isinstance(prefix, str) or ":" not in prefix:
        return None
    node_key = prefix.split(":", 1)[1]
    return node_key or None


def late_join_user_ids(session: Session, class_id: uuid.UUID) -> set[uuid.UUID]:
    """班級裡已補加的學生：在這個班級的補加工作裡有建機 task 的使用者。

    「誰是補加的學生」只認這個函式，不另外用加入時間或其他欄位判斷。
    """
    return set(
        session.exec(
            select(BatchProvisionTask.user_id)
            .join(
                BatchProvisionJob,
                col(BatchProvisionJob.id) == col(BatchProvisionTask.job_id),
            )
            .where(
                BatchProvisionJob.teaching_class_id == class_id,
                col(BatchProvisionJob.late_join_node_id).is_not(None),
            )
            .distinct()
        ).all()
    )


def clear_late_join_markers(session: Session, class_id: uuid.UUID) -> int:
    """班級退回準備中時忘掉補加的標記；回傳清掉幾份補加工作。只 ``flush``。

    重新送出建機後，原本補加的學生由節點的主工作建機器，和其他人一樣。舊的
    補加工作若還指著節點，``late_join_user_ids`` 會繼續把他們算成補加學生：
    全班拓樸排除他們、名單上掛著「補加」、還佔掉補加名額。工作本身留著（建機
    紀錄），只把 ``late_join_node_id`` 設回空值，並清空名單列的網路設定錯誤。
    """
    jobs = session.exec(
        select(BatchProvisionJob).where(
            BatchProvisionJob.teaching_class_id == class_id,
            col(BatchProvisionJob.late_join_node_id).is_not(None),
        )
    ).all()
    for job in jobs:
        job.late_join_node_id = None
        session.add(job)
    for enrollment in session.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == class_id,
            col(TeachingClassStudent.late_join_error).is_not(None),
        )
    ).all():
        enrollment.late_join_error = None
        session.add(enrollment)
    session.flush()
    return len(jobs)


def upsert_student_machine_mapping(
    session: Session,
    *,
    enrollment_id: uuid.UUID,
    node_id: uuid.UUID,
    task_id: uuid.UUID,
) -> TeachingClassStudentMachine:
    """寫入（或建立）學生在某個機器節點上的對應；只 ``session.add``。

    不 flush、不 commit —— 交易邊界由呼叫端決定。機器的 vmid／狀態／錯誤
    屬於 batch task（對應列只記是哪個 task），呼叫端更新 task 即可。
    """
    mapping = session.exec(
        select(TeachingClassStudentMachine).where(
            TeachingClassStudentMachine.class_student_id == enrollment_id,
            TeachingClassStudentMachine.machine_node_id == node_id,
        )
    ).first()
    if mapping is None:
        mapping = TeachingClassStudentMachine(
            class_student_id=enrollment_id,
            machine_node_id=node_id,
        )
    mapping.batch_task_id = task_id
    session.add(mapping)
    return mapping


def mapping_moved_to_newer_job(
    session: Session,
    *,
    enrollment_id: uuid.UUID,
    node_id: uuid.UUID,
    job_id: uuid.UUID,
) -> bool:
    """學生在這個節點的對應，是否已經指到比 ``job_id`` 更晚建立的工作的 task。

    重試會另開一份工作、把對應改指到新的 task。被它取代的舊 task 之後才失敗
    結束時，不能再把對應搶回去。兩份工作的建立時間在資料庫裡直接比，不經
    Python 的時區換算。
    """
    this_job_created_at = (
        select(BatchProvisionJob.created_at)
        .where(BatchProvisionJob.id == job_id)
        .scalar_subquery()
    )
    return (
        session.exec(
            select(TeachingClassStudentMachine.id)
            .join(
                BatchProvisionTask,
                col(BatchProvisionTask.id)
                == col(TeachingClassStudentMachine.batch_task_id),
            )
            .join(
                BatchProvisionJob,
                col(BatchProvisionJob.id) == col(BatchProvisionTask.job_id),
            )
            .where(
                TeachingClassStudentMachine.class_student_id == enrollment_id,
                TeachingClassStudentMachine.machine_node_id == node_id,
                col(BatchProvisionJob.created_at) > this_job_created_at,
            )
        ).first()
        is not None
    )


__all__ = [
    "clear_late_join_markers",
    "late_join_user_ids",
    "machine_node_for_job",
    "mapping_moved_to_newer_job",
    "upsert_student_machine_mapping",
]
