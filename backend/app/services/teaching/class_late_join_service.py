"""班級可以上課之後補加學生：加入名單並立刻建機、工作結束後套網路設定、單人重試。

老師在班級已經「可以上課」時加入學生，學生不經管理員審核就拿到和同學一樣的
一整套機器。班級狀態與同學的機器都不能因此改變：

- 補加工作是班級另開的 BatchProvisionJob：建立時就已核准、以
  ``late_join_node_id`` 指向它要建的機器節點，不掛在節點的 ``batch_job_id`` 上，
  所以 ``class_status_service.recompute`` 看不到它。這裡也從不呼叫 recompute。
- 「誰是補加的學生」只認 ``late_join_user_ids``。
- 補加學生的網路設定（防火牆等拓樸）只替他自己的名單列套用；錯誤記在
  ``TeachingClassStudent.late_join_error``（內部訊息，不出現在 API 回應），
  不影響班級狀態。
- 老師最多可補加 ``GovernanceConfig.class_late_join_limit`` 位，算的是全班補加
  的總人數，不論是誰加的；管理員不受限，但他加的學生一樣算進總數。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlmodel import Session, col, select

from app.core.authorizers import can_bypass_teaching_ownership
from app.core.db import engine
from app.core.i18n import t
from app.exceptions import BadRequestError
from app.models import (
    AuditAction,
    BatchProvisionJob,
    BatchProvisionJobStatus,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    User,
)
from app.repositories import batch_provision as bp_repo
from app.repositories import governance as governance_repo
from app.services.network import ip_management_service
from app.services.teaching import (
    class_capacity_service,
    class_network_service,
    class_provision_service,
)
from app.services.teaching.class_lifecycle_service import roster_refusal
from app.services.teaching.student_machine_mapping import (
    late_join_user_ids,
    upsert_student_machine_mapping,
)
from app.services.user import audit_service
from app.services.vm import batch_provision_service, pending_capacity

logger = logging.getLogger(__name__)

#: 收尾時遇到預期外的例外，寫進名單列的固定訊息（原文與 traceback 只在日誌裡）
UNEXPECTED_NETWORK_ERROR = "network setup raised an unexpected error"

#: ``TeachingClassStudent.late_join_error`` 的欄位長度
_ERROR_MAX_LENGTH = 500

#: 對應列的狀態（``TeachingClassStudentMachine.status``）
_BUILDING = {"pending", "running"}
_RETRYABLE = {"failed", "reclaimed"}

#: 還沒結束的工作狀態：補加工作在這些狀態時，它的學生網路設定還沒有結果
_UNFINISHED_JOB_STATUSES = [
    BatchProvisionJobStatus.pending_review,
    BatchProvisionJobStatus.approved,
    BatchProvisionJobStatus.pending,
    BatchProvisionJobStatus.running,
]


def summary(session: Session, class_id: uuid.UUID) -> dict[str, int]:
    """班級的補加上限與已補加人數。"""
    limit = governance_repo.get_governance_config(session=session).class_late_join_limit
    return {"limit": limit, "used": len(late_join_user_ids(session, class_id))}


def pending_enrollment_ids(
    session: Session, mappings: Iterable[TeachingClassStudentMachine]
) -> set[uuid.UUID]:
    """補加學生裡，網路設定還沒有結果的名單列（班級回應的 ``late_join_pending``）。

    建機 worker 先替補加工作的學生套網路設定，套完（成功或把錯誤寫進
    ``late_join_error``）才把工作標成結束；回收卡住的補加工作時也一樣先套再
    結案。所以對應列指到的補加工作只要還沒結束，就算機器都建好了，網路設定
    也還沒有結果，前端不能把他當成就緒而停止輪詢。

    ``mappings`` 是呼叫端已經讀出來的對應列（``batch_task`` 一起載入），這裡
    只再查一次這些工作的狀態，不會每位學生各查一次。
    """
    by_enrollment: dict[uuid.UUID, set[uuid.UUID]] = {}
    for row in mappings:
        if row.batch_task is not None:
            by_enrollment.setdefault(row.class_student_id, set()).add(
                row.batch_task.job_id
            )
    if not by_enrollment:
        return set()
    job_ids = set().union(*by_enrollment.values())
    unfinished = set(
        session.exec(
            select(BatchProvisionJob.id).where(
                col(BatchProvisionJob.id).in_(job_ids),
                col(BatchProvisionJob.late_join_node_id).is_not(None),
                col(BatchProvisionJob.status).in_(_UNFINISHED_JOB_STATUSES),
            )
        ).all()
    )
    return {
        enrollment_id
        for enrollment_id, jobs in by_enrollment.items()
        if jobs & unfinished
    }


def _ensure_student_usable(
    session: Session, *, item: TeachingClass, user_id: uuid.UUID
) -> None:
    """重試／補加前重新載入帳號，套用與名單加入相同的 ``roster_refusal`` 判斷。

    帳號被刪除、停用（含挖礦停權）、註冊未核准或還沒完成註冊時回 400，不替
    用不了的帳號建一整套機器。``populate_existing`` 讓持鎖後重查時拿到資料庫
    裡的最新值，不沿用 session 裡先前讀到的舊物件。
    """
    user = session.exec(
        select(User)
        .where(User.id == user_id)
        .execution_options(populate_existing=True)
    ).first()
    if user is None or roster_refusal(item, user, unregistered_ok=False) is not None:
        raise BadRequestError(t("teachingClasses.lateJoinStudentUnavailable"))


def add_students(
    session: Session, *, item: TeachingClass, users: list[User], actor: Any
) -> int:
    """把學生補加進可以上課的班級，並替每個機器節點送出已核准的建機工作。

    回傳實際加入的人數（已在名單上的與重複的不算）。名單列、容量與 IP 預留、
    建機工作、學生機器對應與稽核紀錄在同一個交易一次 commit，任何一步失敗都
    rollback 後原樣拋出，什麼都不留下。commit 之後才入列；入列失敗只記 ERROR，
    排程的 ``requeue_stalled_approved_jobs`` 會在幾分鐘內補入列。
    """
    if item.status != TeachingClassStatus.active:
        raise BadRequestError(t("teachingClasses.lateJoinOnlyWhenActive"))
    actor_id = actor.id
    # 設定列不存在時這裡會自己 commit，一定要在取鎖之前讀
    limit = governance_repo.get_governance_config(session=session).class_late_join_limit
    try:
        # 名單、已補加人數與容量帳本都在同一把鎖內讀寫：兩個同時送出的補加
        # 不會一起超過上限，也不會搶到同一份容量
        pending_capacity.lock_allocation(session)
        # 上面那次狀態檢查之後班級可能已被封存：鎖住班級列再確認一次
        _lock_active_class(session, item)
        enrolled = set(
            session.exec(
                select(TeachingClassStudent.user_id).where(
                    TeachingClassStudent.class_id == item.id
                )
            ).all()
        )
        new_users: list[User] = []
        for user in users:
            if user.id in enrolled:
                continue
            enrolled.add(user.id)
            new_users.append(user)
        if not new_users:
            # 沒有寫入任何東西；結束交易，放掉鎖
            session.rollback()
            return 0
        for user in new_users:
            _ensure_student_usable(session, item=item, user_id=user.id)
        used = len(late_join_user_ids(session, item.id))
        if not can_bypass_teaching_ownership(actor) and used + len(new_users) > limit:
            raise BadRequestError(
                t("teachingClasses.lateJoinLimitReached", limit=limit, used=used)
            )
        nodes = _class_nodes(session, item.id)
        class_provision_service.require_node_templates_ready(session, nodes)
        enrollments = [
            TeachingClassStudent(class_id=item.id, user_id=user.id)
            for user in new_users
        ]
        session.add_all(enrollments)
        session.flush()
        class_capacity_service.extend_for_late_join(
            session, item=item, nodes=nodes, students=enrollments
        )
        job_ids = _submit_jobs(
            session, item=item, nodes=nodes, enrollments=enrollments, actor_id=actor_id
        )
        audit_service.log_action(
            session=session,
            user_id=actor_id,
            action=AuditAction.teaching_class_late_join,
            details=(
                f"Added {len(new_users)} student(s) late to teaching class {item.id}: "
                f"{', '.join(user.email for user in new_users)}; "
                f"{len(nodes) * len(new_users)} machine(s) to build"
            ),
            commit=False,
        )
        session.commit()
    except Exception:
        session.rollback()
        raise
    _enqueue(session, job_ids=job_ids, actor_id=actor_id)
    return len(new_users)


def finish_job(session: Session, *, job: BatchProvisionJob) -> list[str]:
    """一份補加工作結束後，替它的學生套用網路設定；回傳拓樸錯誤（空＝成功）。

    只處理這份工作裡的學生，同學的機器與班級狀態都不碰。錯誤記在這些名單列
    的 ``late_join_error``，成功就清空。班級不存在或已封存時什麼都不做。
    自己 commit。
    """
    item = session.get(TeachingClass, job.teaching_class_id)
    if item is None or item.status == TeachingClassStatus.archived:
        return []
    return _apply_topology(
        session, class_id=item.id, enrollments=_job_enrollments(session, job)
    )


def finish_job_by_id(job_id: uuid.UUID) -> None:
    """建機 worker 收尾用：自己開 session 跑 ``finish_job``，任何例外都不往外拋。

    預期外的例外記 ERROR（含 traceback），並在新的交易把這份工作的學生的
    ``late_join_error`` 寫成固定訊息，老師才看得到要重試。
    """
    try:
        with Session(engine) as session:
            job = session.get(BatchProvisionJob, job_id)
            if job is None:
                logger.warning(
                    "Late-join batch job %s no longer exists; no network setup to do",
                    job_id,
                )
                return
            finish_job(session, job=job)
    except Exception:
        logger.exception(
            "Network setup for late-join batch job %s raised an unexpected error",
            job_id,
        )
        _record_unexpected_error(job_id)


def retry_student(
    session: Session,
    *,
    item: TeachingClass,
    enrollment: TeachingClassStudent,
    actor: Any,
) -> None:
    """重試一位補加學生的機器與網路設定。

    分兩段做，鎖不跨交易，也不帶進套網路設定（PVE 呼叫）的交易：

    1. 失敗或已被回收的機器先試著認回（worker 中途掛掉時機器其實已經建好）。
       每一台各自一個交易：先鎖它的工作再讓認回動 task（``bp_repo.lock_job``
       規定一律工作 → task），認回就立刻依 task 重算這份工作，然後 commit；
       之後的步驟失敗也不會丟掉認回的結果與計數。查不到機器時認回會自己
       commit（孤兒清理）。
    2. 認不回的節點重新送出，全部在一個交易裡：這位學生的重試鎖 → 容量分配
       鎖 → 班級列鎖並確認班級仍然可以上課（封存不會和重試交錯）→ 重讀對應列
       （兩個同時進來的重試不會替同一台送兩次；另一個請求已經送出的節點視為
       還在建）→ 再次確認學生帳號仍可用（取鎖前可能剛被停用或刪除）→
       補回這些節點被刪掉的 IP 預留 → 送出補加工作 → 一次 commit，
       commit 後入列。

    之後：

    - 沒有要重新送出、也沒有還在建的機器，而且有認回的機器或上次網路設定失敗：
      重新套用這位學生的網路設定，仍失敗就回 400。
    - 有認回、但他的其他機器還在建：保留認回的結果；還在建的那份工作結束時，
      收尾會連同認回的機器一起套網路設定。
    - 其餘情況沒有可以重試的項目，回 400。

    重試不受補加上限限制，也不重新檢查容量、不動預留的計數與落點（加入時已經
    預留）。只補回 IP 預留列：機器被刪除或孤兒清理時，IP 連同預留列一起被刪，
    不補回的話建機 worker 拿不到預留的 IP，這台永遠重試失敗。還在的預留原樣
    保留；可用 IP 不夠就拋 ``ConflictError``，什麼都不送出。
    """
    if item.status != TeachingClassStatus.active:
        raise BadRequestError(t("teachingClasses.lateJoinOnlyWhenActive"))
    if enrollment.class_id != item.id or enrollment.user_id not in late_join_user_ids(
        session, item.id
    ):
        raise BadRequestError(t("teachingClasses.lateJoinNotLateStudent"))
    # 認回與送出之前先擋下已刪除／停用／未核准的帳號：補加建機失敗時名單列
    # 還在，帳號卻可能已經不能登入，重試不能替他再建一整套機器
    _ensure_student_usable(session, item=item, user_id=enrollment.user_id)
    actor_id = actor.id
    # 認回會 commit，之後 item／enrollment 都會過期；先記下要用的值，送出那段
    # 的交易才會從重試鎖開始，而不是從重新載入這些物件開始
    class_id, enrollment_id, user_id = item.id, enrollment.id, enrollment.user_id
    job_ids: list[uuid.UUID] = []
    building = False
    try:
        nodes = _class_nodes(session, class_id)
        mappings = {
            row.machine_node_id: row
            for row in session.exec(
                select(TeachingClassStudentMachine).where(
                    TeachingClassStudentMachine.class_student_id == enrollment_id
                )
            ).all()
        }
        failed = []
        for node in nodes:
            mapping = mappings.get(node.id)
            task = mapping.batch_task if mapping is not None else None
            if task is None:
                # 沒有任何 task 在替他建這台：只能重新送出
                failed.append((node, None))
            elif mapping.status in _BUILDING:
                building = True
            elif mapping.status in _RETRYABLE:
                failed.append((node, task))

        recovered = False
        to_submit: list[TeachingClassMachineNode] = []
        for node, task in failed:
            if task is not None and _recover(session, item=item, node=node, task=task):
                recovered = True
            else:
                to_submit.append(node)

        if to_submit:
            # 同一位學生的兩個重試同時進來時，只有一個能重新送出：持鎖後重讀，
            # 另一個請求已經送出的節點就不再送。這些鎖都在下面的 commit／
            # rollback 釋放
            _xact_lock(session, f"late-join-retry:{enrollment_id}")
            pending_capacity.lock_allocation(session)
            _lock_active_class(session, item)
            to_submit, now_building = _nodes_still_to_submit(
                session, enrollment_id=enrollment_id, candidates=to_submit
            )
            building = building or now_building
        if to_submit:
            # 持鎖、重讀對應列之後再檢查一次：取鎖前帳號可能剛被停用或刪除
            _ensure_student_usable(session, item=item, user_id=user_id)
            ip_management_service.reserve_ips(
                session,
                teaching_class_id=class_id,
                reservation_keys=[
                    class_capacity_service.class_ip_reservation_key(
                        class_id, node.node_key, user_id
                    )
                    for node in to_submit
                ],
            )
            job_ids = _submit_jobs(
                session,
                item=item,
                nodes=to_submit,
                enrollments=[enrollment],
                actor_id=actor_id,
            )
        elif not recovered and (building or not enrollment.late_join_error):
            raise BadRequestError(t("teachingClasses.lateJoinNothingToRetry"))
        session.commit()
    except Exception:
        session.rollback()
        raise

    if job_ids:
        _enqueue(session, job_ids=job_ids, actor_id=actor_id)
        return
    if building:
        return
    if _apply_topology(session, class_id=class_id, enrollments=[enrollment]):
        raise BadRequestError(t("teachingClasses.lateJoinNetworkRetryFailed"))


def _class_nodes(
    session: Session, class_id: uuid.UUID
) -> list[TeachingClassMachineNode]:
    """班級的機器節點，依編輯器排序。"""
    return list(
        session.exec(
            select(TeachingClassMachineNode)
            .where(TeachingClassMachineNode.class_id == class_id)
            .order_by(col(TeachingClassMachineNode.sort_order))
        ).all()
    )


def _submit_jobs(
    session: Session,
    *,
    item: TeachingClass,
    nodes: list[TeachingClassMachineNode],
    enrollments: list[TeachingClassStudent],
    actor_id: uuid.UUID,
) -> list[uuid.UUID]:
    """每個節點送一份補加工作，並把這些學生在該節點的機器對應指到新的 task。

    對應列在建工作時就寫，不等 worker：介面以「機器數少於節點數」判斷還在建。
    不 commit。
    """
    member_user_ids = [row.user_id for row in enrollments]
    job_ids: list[uuid.UUID] = []
    # 同一次補加是同一個核准動作：所有節點的工作共用同一個審核時間，
    # 不要每個節點建工作時各取一次現在時間
    reviewed_at = datetime.now(UTC)
    for node in nodes:
        job_id = class_provision_service.submit_node_job(
            session,
            item=item,
            node=node,
            member_user_ids=member_user_ids,
            late_join_by=actor_id,
        )
        job = session.get(BatchProvisionJob, job_id)
        if job is not None and job.reviewed_at is not None:
            job.reviewed_at = reviewed_at
            session.add(job)
        task_by_user = {
            task.user_id: task
            for task in bp_repo.get_job_tasks(session=session, job_id=job_id)
        }
        for row in enrollments:
            upsert_student_machine_mapping(
                session,
                enrollment_id=row.id,
                node_id=node.id,
                task_id=task_by_user[row.user_id].id,
            )
        job_ids.append(job_id)
    session.flush()
    return job_ids


def _enqueue(
    session: Session, *, job_ids: list[uuid.UUID], actor_id: uuid.UUID
) -> None:
    """已 commit 的補加工作逐一入列；入列失敗只記 ERROR，不讓補加失敗。"""
    for job_id in job_ids:
        try:
            batch_provision_service.enqueue_approved_job(
                session=session, job_id=job_id, reviewer_id=actor_id
            )
        except Exception:
            session.rollback()
            logger.exception(
                "Late-join batch job %s is approved but could not be enqueued; "
                "the scheduler will re-enqueue it",
                job_id,
            )


def _job_enrollments(
    session: Session, job: BatchProvisionJob
) -> list[TeachingClassStudent]:
    """這份工作的 task 對到的名單列（已離開名單的學生沒有列，不算）。"""
    user_ids = [
        task.user_id for task in bp_repo.get_job_tasks(session=session, job_id=job.id)
    ]
    if not user_ids:
        return []
    return list(
        session.exec(
            select(TeachingClassStudent).where(
                TeachingClassStudent.class_id == job.teaching_class_id,
                col(TeachingClassStudent.user_id).in_(user_ids),
            )
        ).all()
    )


def _xact_lock(session: Session, key: str) -> None:
    """取得以 ``key`` 雜湊出的交易層級 advisory lock。

    交易結束（commit／rollback）時釋放；持鎖期間不可呼叫
    ``core.db.end_read_transaction``（它會 commit，鎖就放掉了）。非 PostgreSQL
    （單元測試的 SQLite）沒有 advisory lock，直接略過。
    """
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(
        sa.text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key}
    )


def _acquire_topology_lock(session: Session, class_id: uuid.UUID) -> Session | None:
    """在專用 session 上取班級拓樸鎖，整段套用期間都不讓它結束交易。

    ``apply_class_topology`` 的下游（NAT／反向代理規則建立）會對傳進去的主
    session 直接 commit，鎖若取在主 session 上，第一次發布成功就放掉，後面
    的 plan 與 ``sync_scope_rules`` 就沒有鎖保護，並行的補加工作會互相刪規則。
    鎖改放在另一條連線的專用 session 上：主 session 怎麼 commit／rollback，
    鎖都還在。非 PostgreSQL（單元測試的 SQLite）沒有 advisory lock，回傳 None。
    """
    if session.get_bind().dialect.name != "postgresql":
        return None
    lock_session = Session(session.get_bind())
    try:
        _xact_lock(lock_session, f"class-topology:{class_id}")
    except Exception:
        # 取鎖失敗時專用 session 不會再被使用，連線要立刻歸還，不要等垃圾回收
        lock_session.close()
        raise
    return lock_session


def _release_topology_lock(lock_session: Session | None) -> None:
    """釋放 ``_acquire_topology_lock`` 的專用 session（rollback 即放掉 xact 鎖）。"""
    if lock_session is None:
        return
    try:
        lock_session.rollback()
    finally:
        lock_session.close()


def _lock_active_class(session: Session, item: TeachingClass) -> None:
    """鎖住班級列並重讀狀態；已經不是可以上課就拋 ``BadRequestError``。

    在容量分配鎖之後呼叫。封存、退回準備中與狀態重算都會更新這一列，鎖住它
    讓這些寫入和補加／重試一前一後：封存先 commit 時這裡讀到已封存而拒絕；
    這裡先拿到鎖時，封存要等這邊 commit 後才開始，就看得到這次新增的 IP
    預留與補加工作，一起放掉、取消。用 ``FOR NO KEY UPDATE``（和 UPDATE 取的
    列鎖同一種），不擋其他交易寫入指向這個班級的外鍵（例如建機 worker 寫資源
    列）。SQLite 沒有列鎖，只會重讀。
    """
    session.refresh(item, with_for_update={"key_share": True})
    if item.status != TeachingClassStatus.active:
        raise BadRequestError(t("teachingClasses.lateJoinOnlyWhenActive"))


def _recover(
    session: Session,
    *,
    item: TeachingClass,
    node: TeachingClassMachineNode,
    task: Any,
) -> bool:
    """在自己的交易裡試著認回一台機器；認回就重算它的工作。最後一律 commit。

    先鎖工作再讓認回動 task，和 worker 收尾同一個順序。認回與重算在同一個交易
    commit，不會留下「task 已完成、工作仍是失敗」（排程器只替 completed 的工作
    開機）。沒認回時也 commit 結束交易、放掉工作鎖：之後取 advisory lock 時手上
    不能帶著列鎖。
    """
    job_id = task.job_id
    bp_repo.lock_job(session=session, job_id=job_id)
    recovered = class_provision_service.recover_existing_task_resource(
        session=session, item=item, node=node, task=task
    )
    if recovered:
        # 和 worker 收尾同一套計數與終態：只要有一台完成就是 completed，
        # 排程器才會替認回的機器開機
        bp_repo.recount_job(session=session, job_id=job_id)
    session.commit()
    return recovered


def _nodes_still_to_submit(
    session: Session,
    *,
    enrollment_id: uuid.UUID,
    candidates: list[TeachingClassMachineNode],
) -> tuple[list[TeachingClassMachineNode], bool]:
    """持重試鎖後重讀對應列：回傳 (仍要重新送出的節點, 是否有節點已經在建)。

    拿到重試鎖之前，別的請求可能已經替他重新送出。沒有任何認回時前面不會
    commit，session 裡的對應列與 task 還是第一次讀到的那一份，所以用
    ``populate_existing`` 讀資料庫裡的最新值。對應列已經指到 pending／
    running／completed 的 task，代表另一個重試請求已經替它重新送出（或已建好），
    這裡就不再送。
    """
    fresh = {
        row.machine_node_id: row
        for row in session.exec(
            select(TeachingClassStudentMachine)
            .where(TeachingClassStudentMachine.class_student_id == enrollment_id)
            .execution_options(populate_existing=True)
        ).all()
    }
    remaining: list[TeachingClassMachineNode] = []
    building = False
    for node in candidates:
        mapping = fresh.get(node.id)
        if mapping is None or mapping.batch_task is None:
            remaining.append(node)
        elif mapping.status in _BUILDING:
            building = True
        elif mapping.status != "completed":
            remaining.append(node)
    return remaining, building


def _apply_topology(
    session: Session,
    *,
    class_id: uuid.UUID,
    enrollments: list[TeachingClassStudent],
) -> list[str]:
    """只替這幾列名單套拓樸，結果寫進它們的 ``late_join_error`` 後 commit。

    一位學生套一次：拓樸回傳的錯誤沒有標是誰的，一次替好幾位套用就只能把同一則
    錯誤寫給每個人，網路其實設定好的同學也會顯示失敗、出現重試鈕。分開套用的
    結果和一次套用相同：規則只開在同一位學生自己的機器之間，同步也只碰該次
    範圍內的機器。回傳所有人的錯誤（空＝全部成功）。

    錯誤先收在區域變數、全部套用完才一次寫入：下游發布服務會對同一個 session
    做 commit／rollback，逐位寫入卻到最後才 commit 時，後一位的 rollback 會
    把前一位已算出的錯誤還原成舊值。鎖也放在專用 session 上（見
    ``_acquire_topology_lock``），下游的 commit 不會提早放掉班級的網路設定鎖。
    """
    if not enrollments:
        # 空集合在 apply_class_topology 代表「沒有人」；直接不呼叫
        return []
    enrollment_ids = [row.id for row in enrollments]
    lock_session = _acquire_topology_lock(session, class_id)
    try:
        results: dict[uuid.UUID, str | None] = {}
        all_errors: list[str] = []
        for enrollment_id in enrollment_ids:
            errors = class_network_service.apply_class_topology(
                session, class_id=class_id, enrollment_ids={enrollment_id}
            )
            results[enrollment_id] = "；".join(errors)[:_ERROR_MAX_LENGTH] or None
            if errors:
                logger.error(
                    "Network setup failed for late-joined enrollment %s of class %s: %s",
                    enrollment_id,
                    class_id,
                    "; ".join(errors),
                )
            all_errors.extend(errors)
        # 下游可能已 commit／rollback 過主 session，傳進來的列物件可能過期或
        # 還原：重讀最新列再寫入，一次 commit 落地
        for row in session.exec(
            select(TeachingClassStudent).where(
                col(TeachingClassStudent.id).in_(enrollment_ids)
            )
        ).all():
            if row.id in results:
                row.late_join_error = results[row.id]
                session.add(row)
        session.commit()
    finally:
        _release_topology_lock(lock_session)
    return all_errors


def _record_unexpected_error(job_id: uuid.UUID) -> None:
    """在新的交易把這份工作的學生標成網路設定失敗，老師才看得到要重試。"""
    try:
        with Session(engine) as session:
            job = session.get(BatchProvisionJob, job_id)
            if job is None:
                logger.warning(
                    "Late-join batch job %s no longer exists; cannot record its "
                    "network setup failure",
                    job_id,
                )
                return
            for row in _job_enrollments(session, job):
                row.late_join_error = UNEXPECTED_NETWORK_ERROR
                session.add(row)
            session.commit()
    except Exception:
        logger.exception(
            "Failed to record the network setup failure of late-join batch job %s",
            job_id,
        )


__all__ = [
    "UNEXPECTED_NETWORK_ERROR",
    "add_students",
    "finish_job",
    "finish_job_by_id",
    "pending_enrollment_ids",
    "retry_student",
    "summary",
]
