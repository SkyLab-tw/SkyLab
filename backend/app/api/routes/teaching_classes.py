"""Teacher-facing classes, weekly content and multi-machine orchestration."""

import uuid
from collections.abc import Sequence
from typing import Any

from fastapi import APIRouter, File, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, func, select

from app.api.deps import InstructorUser, SessionDep
from app.core.authorizers import (
    can_bypass_teaching_ownership,
    require_teaching_access,
)
from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
    ClassCapacityReservation,
    CourseEnvironment,
    CourseEnvironmentEdge,
    CourseEnvironmentNode,
    CourseEnvironmentPublication,
    CourseEnvironmentVersion,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    TeachingClassTaskFile,
    TeachingClassWeek,
    User,
    VMTemplate,
)
from app.models.base import get_datetime_utc
from app.repositories import batch_provision as batch_provision_repo
from app.repositories import resource as resource_repo
from app.schemas.teaching_class import (
    ClassArchive,
    ClassCreate,
    ClassExtend,
    ClassPatch,
    ClassResourceUsageResponse,
    CourseSelect,
    InstructorMachineIn,
    MachineNodeIn,
    StudentAdd,
    StudentGroupImport,
    WeekIn,
)
from app.services.course import weekly_task_service
from app.services.course_environment import upload_store
from app.services.proxmox import proxmox_service
from app.services.resource import expiry_service
from app.services.teaching import (
    class_capacity_service,
    class_late_join_service,
    class_lifecycle_service,
    class_provision_service,
    class_roster_service,
    class_schedule_service,
    class_status_service,
)
from app.services.teaching.student_machine_mapping import late_join_user_ids
from app.services.user import roster_csv, roster_invite_service
from app.services.vm import pending_capacity

router = APIRouter(prefix="/teaching-classes", tags=["teaching-classes"])

# 教材檔的根目錄只定義在 weekly_task_service.TASK_FILE_ROOT（學生下載也讀它）；
# 這裡一律在呼叫當下讀該模組屬性，換掉它就同時涵蓋上傳、刪除與下載。
MAX_TASK_FILE_BYTES = 100 * 1024 * 1024
# 學生名單 CSV 的解析與大小上限在 roster_csv（使用者群組匯入共用同一套）
MAX_STUDENT_CSV_BYTES = roster_csv.MAX_ROSTER_CSV_BYTES
PUBLIC_PROVISION_ERROR = (
    "Machine provisioning failed. Retry or contact an administrator."
)


def _get_class(session: SessionDep, current_user, class_id: uuid.UUID) -> TeachingClass:
    item = session.get(TeachingClass, class_id)
    if not item:
        raise NotFoundError(t("teachingClasses.notFound"))
    require_teaching_access(current_user, item.owner_id)
    return item


def _ensure_class_editable(session: SessionDep, item: TeachingClass, message_key: str):
    """鎖住班級列、重讀狀態後確認還在可編輯的 planning 且尚未鎖定。

    ``provision_class`` 送出建機時先 commit ``locked_at``、再逐節點建立工作，
    那段期間狀態仍是 planning：只看 status 會讓名單與日期在送出途中被改掉。
    """
    session.refresh(item, with_for_update={"key_share": True})
    if item.status != TeachingClassStatus.planning or item.locked_at is not None:
        raise BadRequestError(t(message_key))


def _lock_and_check_extendable(session: SessionDep, item: TeachingClass) -> None:
    """鎖住班級列、重讀狀態後才確認還沒封存。

    到期封存（``_lock_and_recheck_expired``）與延長都要先鎖列再檢查，兩邊
    才會一前一後：延長先 commit 時封存重讀到的結束日不會到期；封存先
    commit 時這裡重讀到 archived 就拒絕，不會把已封存的班級延長回來。
    只看 ``_get_class`` 撈到的舊狀態，延長的寫入可能落在封存完成之後。
    """
    session.refresh(item, with_for_update={"key_share": True})
    if item.status == TeachingClassStatus.archived:
        raise BadRequestError(t("teachingClasses.archivedCannotExtend"))


#: 還沒建完、worker 之後仍會讀 template_params 的工作狀態
_UNFINISHED_JOB_STATUSES = frozenset(
    {
        BatchProvisionJobStatus.pending_review,
        BatchProvisionJobStatus.approved,
        BatchProvisionJobStatus.pending,
        BatchProvisionJobStatus.running,
    }
)


def _sync_unfinished_job_expiry(session: SessionDep, class_id: uuid.UUID, new_end) -> None:
    """延長時把未完成工作的 ``template_params.expiry_date`` 改成新的結束日。

    送出建機時到期日已寫死進工作參數，worker 建機時直接用那份快照；只更新已
    存在的機器會讓待審核或建機中的工作仍以舊日期建出機器。不 commit，交給
    ``extend_class`` 的同一筆交易一起寫入。
    """
    jobs = session.exec(
        select(BatchProvisionJob).where(
            BatchProvisionJob.teaching_class_id == class_id,
            col(BatchProvisionJob.status).in_(_UNFINISHED_JOB_STATUSES),
        )
    ).all()
    for job in jobs:
        params = dict(batch_provision_repo.job_params(job))
        if params.get("expiry_date") == new_end.isoformat():
            continue
        params["expiry_date"] = new_end.isoformat()
        job.template_params = params
        session.add(job)


def _students(session: SessionDep, class_id: uuid.UUID) -> list[TeachingClassStudent]:
    return list(
        session.exec(
            select(TeachingClassStudent)
            .where(TeachingClassStudent.class_id == class_id)
            .order_by(TeachingClassStudent.joined_at)
        ).all()
    )


def _class_nodes(
    session: SessionDep, class_id: uuid.UUID
) -> list[TeachingClassMachineNode]:
    """班級的機器節點，依編輯器排序。"""
    return list(
        session.exec(
            select(TeachingClassMachineNode)
            .where(TeachingClassMachineNode.class_id == class_id)
            .order_by(col(TeachingClassMachineNode.sort_order))
        ).all()
    )


def _class_machine_rows(
    session: SessionDep, enrollment_ids: list[uuid.UUID]
) -> list[TeachingClassStudentMachine]:
    """這些選課紀錄對應到的學生機器；沒有選課紀錄就不查。"""
    if not enrollment_ids:
        return []
    return list(
        session.exec(
            select(TeachingClassStudentMachine).where(
                col(TeachingClassStudentMachine.class_student_id).in_(enrollment_ids)
            )
        ).all()
    )


def _course_environment_summary(
    environment: CourseEnvironment, version: CourseEnvironmentVersion
) -> dict[str, object]:
    return {
        "id": environment.id,
        "version_id": version.id,
        "name": environment.name,
        "version": version.version,
        "status": version.status,
    }


def _public_machine_dump(row: TeachingClassStudentMachine) -> dict:
    """Serialize a class machine without exposing stored infrastructure errors.

    vmid / status / error 是透過建機工作讀出的 property，``model_dump`` 不會帶，
    要明確補上；少了 vmid 熱力圖、整班開關機與觀看畫面都對不到機器。
    """
    data = row.model_dump()
    data["vmid"] = row.vmid
    data["status"] = row.status
    data["error"] = PUBLIC_PROVISION_ERROR if row.error else None
    return data


def _machine_node_dump(
    row: TeachingClassMachineNode, template_names: dict[uuid.UUID, str]
) -> dict:
    # 對照用：範本來源的節點補上 vm_templates.name（自訂節點為 None，
    # 來源本來就記在 custom_image_ref）。
    data = row.model_dump()
    data["template_name"] = template_names.get(row.source_template_id)
    return data


def _template_names_for_nodes(
    session: SessionDep, nodes: list[TeachingClassMachineNode]
) -> dict[uuid.UUID, str]:
    template_ids = {row.source_template_id for row in nodes if row.source_template_id}
    if not template_ids:
        return {}
    return {
        row.id: row.name
        for row in session.exec(
            select(VMTemplate).where(col(VMTemplate.id).in_(template_ids))
        ).all()
    }


def _week_dump(
    week: TeachingClassWeek,
    class_slots: Sequence[TeachingClassScheduleSlot],
) -> dict:
    """課次加上它那個時段的星期與上下課時間（時間只存在時段上）。

    ``class_slots`` 是這個班級的全部時段；``label_detail`` 告訴前端除了第幾週
    之外還要帶什麼才分得出是哪一次（一週一次的班級只要第幾週）。
    """
    slot, label_detail = class_schedule_service.meeting_slot(class_slots, week.slot_id)
    return {
        **week.model_dump(),
        "weekday": slot.weekday,
        "start_time": slot.start_time,
        "end_time": slot.end_time,
        "label_detail": label_detail,
    }


def _week_order(week: dict) -> tuple:
    """課次依上課日、上課時間排：一週可以有好幾次，不能只看第幾週。"""
    return (week["session_date"], week["start_time"], week["week_number"])


def _student_row(
    enrollment: TeachingClassStudent,
    user: User | None,
    machines: list[dict[str, Any]],
    late_ids: set[uuid.UUID],
    pending_ids: set[uuid.UUID] | frozenset[uuid.UUID] = frozenset(),
) -> dict[str, Any]:
    """名單上的一列（學生，或老師自己那一列 instructor_machine）。

    ``late_ids`` 是 ``late_join_user_ids`` 的結果。``late_join_error`` 是補加後
    網路設定失敗的內部訊息，不能出現在回應裡：只帶 ``late_join_failed`` 旗標。
    ``pending_ids`` 是 ``class_late_join_service.pending_enrollment_ids`` 的結果：
    補加工作還沒結束、網路設定還沒有結果的名單列（``late_join_pending``）。
    """
    return {
        **enrollment.model_dump(exclude={"late_join_error"}),
        "email": user.email if user else None,
        "full_name": user.full_name if user else None,
        # 老師先加進名單、學生還沒用這個信箱完成註冊的帳號
        "registered": not (user and roster_invite_service.is_unregistered(user)),
        "machines": machines,
        "late_joined": enrollment.user_id in late_ids,
        "late_join_failed": bool(enrollment.late_join_error),
        "late_join_pending": enrollment.id in pending_ids,
    }


def _serialize(session: SessionDep, item: TeachingClass) -> dict:
    nodes = _class_nodes(session, item.id)
    slots = class_schedule_service.list_slots(session, item.id)
    weeks = class_schedule_service.ordered_weeks(session, item.id)
    # 全部週次的教材一次查好再分組，查詢次數不隨週次數成長
    files_by_week: dict[uuid.UUID, list[TeachingClassTaskFile]] = {}
    if weeks:
        for row in session.exec(
            select(TeachingClassTaskFile).where(
                col(TeachingClassTaskFile.week_id).in_([week.id for week in weeks])
            )
        ).all():
            files_by_week.setdefault(row.week_id, []).append(row)
    week_rows = [
        {
            **_week_dump(week, slots),
            "files": [row.model_dump() for row in files_by_week.get(week.id, [])],
        }
        for week in weeks
    ]

    enrollments = _students(session, item.id)
    enrollment_ids = [row.id for row in enrollments]
    user_ids = [row.user_id for row in enrollments]
    users = (
        {
            row.id: row
            for row in session.exec(select(User).where(User.id.in_(user_ids))).all()
        }
        if user_ids
        else {}
    )
    machine_rows = _class_machine_rows(session, enrollment_ids)
    machines_by_student: dict[uuid.UUID, list[dict]] = {}
    for row in machine_rows:
        machines_by_student.setdefault(row.class_student_id, []).append(
            _public_machine_dump(row)
        )
    late_ids = late_join_user_ids(session, item.id)
    pending_ids = class_late_join_service.pending_enrollment_ids(session, machine_rows)
    student_rows = []
    instructor_row = None
    for enrollment in enrollments:
        # 老師那一列（instructor_machine）和學生列同一個組法
        row = _student_row(
            enrollment,
            users.get(enrollment.user_id),
            machines_by_student.get(enrollment.id, []),
            late_ids,
            pending_ids=pending_ids,
        )
        if enrollment.status == INSTRUCTOR_ENROLLMENT_STATUS:
            instructor_row = row
        else:
            student_rows.append(row)

    # 節點的工作一次查好再對照，順序仍依節點；同一個工作被多個節點共用時
    # 依舊各回一次，找不到的工作不回（和逐筆 session.get 版相同）
    job_ids = [node.batch_job_id for node in nodes if node.batch_job_id]
    jobs_by_id: dict[uuid.UUID, BatchProvisionJob] = {}
    if job_ids:
        jobs_by_id = {
            row.id: row
            for row in session.exec(
                select(BatchProvisionJob).where(col(BatchProvisionJob.id).in_(job_ids))
            ).all()
        }
    jobs = [
        jobs_by_id[node.batch_job_id]
        for node in nodes
        if node.batch_job_id and node.batch_job_id in jobs_by_id
    ]
    ready = sum(
        1 for row in machine_rows if row.status == "completed" and row.vmid is not None
    )
    course_environment = None
    topology_edges = []
    # 上課環境要畫得跟課程環境一樣：位置沿用老師在編輯器排好的座標
    # （班級複本沒有存座標，只能回頭讀環境版本），對外服務也一併帶出來。
    node_positions: dict[str, dict[str, float]] = {}
    publications: list[dict] = []
    if item.course_version_id:
        version = session.get(CourseEnvironmentVersion, item.course_version_id)
        environment = (
            session.get(CourseEnvironment, version.environment_id) if version else None
        )
        if version and environment:
            topology_edges = [
                row.model_dump()
                for row in session.exec(
                    select(CourseEnvironmentEdge).where(
                        CourseEnvironmentEdge.version_id == version.id
                    )
                ).all()
            ]
            node_positions = {
                row.node_key: {"x": row.position_x, "y": row.position_y}
                for row in session.exec(
                    select(CourseEnvironmentNode).where(
                        CourseEnvironmentNode.version_id == version.id
                    )
                ).all()
            }
            publications = [
                row.model_dump()
                for row in session.exec(
                    select(CourseEnvironmentPublication)
                    .where(CourseEnvironmentPublication.version_id == version.id)
                    .order_by(CourseEnvironmentPublication.sort_order)
                ).all()
            ]
            course_environment = _course_environment_summary(environment, version)
    capacity = class_capacity_service.preview(
        session, nodes=nodes, students=enrollments
    )
    reservation = session.exec(
        select(ClassCapacityReservation).where(
            ClassCapacityReservation.class_id == item.id
        )
    ).first()
    template_names = _template_names_for_nodes(session, nodes)
    return {
        **item.model_dump(),
        "schedule_slots": [class_schedule_service.slot_public(row) for row in slots],
        "member_count": len(student_rows),
        "machine_nodes": [_machine_node_dump(row, template_names) for row in nodes],
        "weeks": week_rows,
        "students": student_rows,
        # 老師自己那套機器不列進學生名單，但仍算進 total_machines 與容量
        "instructor_machine": instructor_row,
        "ready_machines": ready,
        "total_machines": len(enrollments) * len(nodes),
        "provision_jobs": [
            {
                "id": job.id,
                "status": job.status,
                "total": job.total,
                "done": job.done,
                "failed_count": job.failed_count,
            }
            for job in jobs
            if job
        ],
        "course_environment": course_environment,
        "topology_edges": topology_edges,
        "node_positions": node_positions,
        "publications": publications,
        "capacity_preview": capacity,
        "capacity_reservation": reservation.model_dump() if reservation else None,
        # 補加上限與全班已補加人數（老師補加學生的對話框用）
        "late_join": class_late_join_service.summary(session, item.id),
    }


# 列表頁只吃摘要欄位（班級數 × 週次數 筆查詢的 _serialize 會把首屏拖到數秒），
# 所以另走一條批次路徑：每種關聯各一次查詢，數量用 COUNT 讓資料庫算完再回來。
# 詳情頁仍走 _serialize，需要 students/拓撲/容量預估的那些欄位這裡一律不回。
def _serialize_list(session: SessionDep, items: list[TeachingClass]) -> list[dict]:
    if not items:
        return []
    class_ids = [item.id for item in items]

    nodes_by_class: dict[uuid.UUID, list[TeachingClassMachineNode]] = {}
    node_rows: list[TeachingClassMachineNode] = []
    for row in session.exec(
        select(TeachingClassMachineNode)
        .where(col(TeachingClassMachineNode.class_id).in_(class_ids))
        .order_by(TeachingClassMachineNode.sort_order)
    ).all():
        nodes_by_class.setdefault(row.class_id, []).append(row)
        node_rows.append(row)
    template_names = _template_names_for_nodes(session, node_rows)

    slots_by_class = class_schedule_service.slots_by_class(session, class_ids)
    weeks_by_class: dict[uuid.UUID, list[dict]] = {}
    for row in session.exec(
        select(TeachingClassWeek).where(
            col(TeachingClassWeek.class_id).in_(class_ids)
        )
    ).all():
        weeks_by_class.setdefault(row.class_id, []).append(
            _week_dump(row, slots_by_class[row.class_id])
        )
    for week_rows in weeks_by_class.values():
        week_rows.sort(key=_week_order)

    member_counts: dict[uuid.UUID, int] = {}
    enrollment_counts: dict[uuid.UUID, int] = {}
    for class_id, status, count in session.exec(
        select(
            col(TeachingClassStudent.class_id),
            col(TeachingClassStudent.status),
            func.count(),
        )
        .where(col(TeachingClassStudent.class_id).in_(class_ids))
        .group_by(col(TeachingClassStudent.class_id), col(TeachingClassStudent.status))
    ).all():
        enrollment_counts[class_id] = enrollment_counts.get(class_id, 0) + count
        if status != INSTRUCTOR_ENROLLMENT_STATUS:
            member_counts[class_id] = member_counts.get(class_id, 0) + count

    ready_counts = dict(
        session.exec(
            select(col(TeachingClassStudent.class_id), func.count())
            .join(
                TeachingClassStudentMachine,
                col(TeachingClassStudentMachine.class_student_id)
                == col(TeachingClassStudent.id),
            )
            .join(
                BatchProvisionTask,
                col(BatchProvisionTask.id)
                == col(TeachingClassStudentMachine.batch_task_id),
            )
            .where(col(TeachingClassStudent.class_id).in_(class_ids))
            .where(col(BatchProvisionTask.status) == BatchProvisionTaskStatus.completed)
            .where(col(BatchProvisionTask.vmid).is_not(None))
            .group_by(col(TeachingClassStudent.class_id))
        ).all()
    )

    version_ids = [item.course_version_id for item in items if item.course_version_id]
    environment_by_version: dict[uuid.UUID, dict] = {}
    if version_ids:
        for version, environment in session.exec(
            select(CourseEnvironmentVersion, CourseEnvironment)
            .join(
                CourseEnvironment,
                col(CourseEnvironment.id)
                == col(CourseEnvironmentVersion.environment_id),
            )
            .where(col(CourseEnvironmentVersion.id).in_(version_ids))
        ).all():
            environment_by_version[version.id] = _course_environment_summary(
                environment, version
            )

    rows = []
    for item in items:
        nodes = nodes_by_class.get(item.id, [])
        members = member_counts.get(item.id, 0)
        rows.append(
            {
                **item.model_dump(),
                "schedule_slots": [
                    class_schedule_service.slot_public(row)
                    for row in slots_by_class.get(item.id, [])
                ],
                "member_count": members,
                "machine_nodes": [
                    _machine_node_dump(row, template_names) for row in nodes
                ],
                "weeks": weeks_by_class.get(item.id, []),
                "ready_machines": ready_counts.get(item.id, 0),
                "total_machines": enrollment_counts.get(item.id, 0) * len(nodes),
                "course_environment": environment_by_version.get(
                    item.course_version_id
                ),
            }
        )
    return rows


@router.post("")
def create_class(body: ClassCreate, session: SessionDep, current_user: InstructorUser):
    class_id = uuid.uuid4()
    item = TeachingClass(
        id=class_id,
        owner_id=current_user.id,
        code=f"cls-{class_id.hex[:8]}",
        **body.model_dump(exclude={"slots"}),
    )
    session.add(item)
    # 老師自己那套機器預設就有，跟班級同一筆交易寫入；班級列要先送出去，
    # 成員列與時段列的外鍵才對得到
    session.flush()
    class_lifecycle_service.set_instructor_machine(session, item, enabled=True)
    # 課表不能用（期間內沒有上課日、時段重疊…）會在這裡擋下，整筆都不寫入
    class_lifecycle_service.save_schedule(session, item, slots=body.slots)
    session.refresh(item)
    return _serialize(session, item)


@router.get("")
def list_classes(session: SessionDep, current_user: InstructorUser):
    query = select(TeachingClass).order_by(TeachingClass.updated_at.desc())
    if not can_bypass_teaching_ownership(current_user):
        query = query.where(TeachingClass.owner_id == current_user.id)
    return _serialize_list(session, list(session.exec(query).all()))


@router.get("/{class_id}")
def get_class(class_id: uuid.UUID, session: SessionDep, current_user: InstructorUser):
    return _serialize(session, _get_class(session, current_user, class_id))


@router.get(
    "/{class_id}/resource-usage",
    response_model=ClassResourceUsageResponse,
)
def get_class_resource_usage(
    class_id: uuid.UUID,
    session: SessionDep,
    current_user: InstructorUser,
) -> ClassResourceUsageResponse:
    item = _get_class(session, current_user, class_id)
    enrollment_ids = [row.id for row in _students(session, item.id)]
    machine_rows = _class_machine_rows(session, enrollment_ids)
    vmids = [row.vmid for row in machine_rows if row.vmid is not None]
    resources = proxmox_service.list_resources_by_vmids(vmids) if vmids else []
    return ClassResourceUsageResponse(
        collected_at=get_datetime_utc(),
        items=class_status_service.class_resource_usage_items(vmids, resources),
    )


@router.patch("/{class_id}")
def update_class(
    class_id: uuid.UUID,
    body: ClassPatch,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    _ensure_class_editable(session, item, "teachingClasses.fixedScheduleLocked")
    # 用 exclude_unset：明確送 null 的 location 要清掉；不可為空的欄位送 null
    # 直接拒絕，不可用 exclude_none 把它當成沒送而靜默略過
    for key, value in body.model_dump(exclude_unset=True, exclude={"slots"}).items():
        if value is None and key != "location":
            raise BadRequestError(t("teachingClasses.nonNullableFieldCannotBeEmpty"))
        setattr(item, key, value)
    item.updated_at = get_datetime_utc()
    session.add(item)
    # 班級欄位、每週時段與課次同一筆交易：課表被擋下（排不出課、會少掉已經有
    # 內容的課次）時整筆都不存，不會留下日期跟課次對不上的資料
    class_lifecycle_service.save_schedule(session, item, slots=body.slots)
    return _serialize(session, item)


@router.post("/{class_id}/extend")
def extend_class(
    class_id: uuid.UUID,
    body: ClassExtend,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    _lock_and_check_extendable(session, item)
    if body.end_date <= item.end_date:
        raise BadRequestError(t("teachingClasses.extendDateMustBeLater"))
    # 寫入任何欄位與 commit 之前先用已存時段檢查：只看天數會放行落進第 105
    # 週的延長，commit 之後才由 generate_weeks 擋下，結束日與機器到期日
    # 已改、課次卻沒排，同一天也再也無法重送。
    class_lifecycle_service.validate_stored_schedule_span(
        session, item, end_date=body.end_date
    )
    item.end_date = body.end_date
    item.updated_at = get_datetime_utc()
    item.resources_reclaimed_at = None
    # TTL 已經排了刪除的機器要把刪除單收回來，否則班級延長了機器照樣被刪
    expiry_service.extend_class_machines(
        session,
        resource_repo.get_resources_by_teaching_class(
            session=session, teaching_class_id=class_id
        ),
        body.end_date,
    )
    class_lifecycle_service.clear_schedule_windows(session, class_id)
    _sync_unfinished_job_expiry(session, class_id, body.end_date)
    session.add(item)
    session.commit()
    class_lifecycle_service.generate_weeks(session, item)
    return _serialize(session, item)


@router.post("/{class_id}/archive")
def archive_class(
    class_id: uuid.UUID,
    body: ClassArchive,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    reclaim = class_lifecycle_service.archive_and_reclaim(
        session=session,
        item=item,
        requested_by=current_user.id,
        force=body.force,
    )
    return {"class": _serialize(session, item), "reclaim": reclaim}


@router.post("/{class_id}/reclaim")
def reclaim_class_resources(
    class_id: uuid.UUID,
    body: ClassArchive,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    if item.status != TeachingClassStatus.archived:
        raise BadRequestError(t("teachingClasses.mustBeArchivedBeforeReclaim"))
    return class_lifecycle_service.queue_reclaim(
        session=session,
        item=item,
        requested_by=current_user.id,
        force=body.force,
    )


@router.post("/{class_id}/students")
def add_students(
    class_id: uuid.UUID,
    body: StudentAdd,
    session: SessionDep,
    current_user: InstructorUser,
):
    """用 Email 指名加入名單（CSV 匯入也走這裡）。

    準備中的班級只加進名單；可以上課的班級走補加，加入的學生立刻建機；其他
    狀態不能加入。信箱的讀法、誰能加入與依班級狀態的分流都在
    ``class_roster_service.add_students``。
    """
    item = _get_class(session, current_user, class_id)
    result = class_roster_service.add_students(
        session,
        item=item,
        emails=body.emails,
        invite=body.invite_unregistered,
        actor=current_user,
    )
    return {**result.as_response(), "class": _serialize(session, item)}


@router.delete("/{class_id}/students/{student_id}")
def remove_student(
    class_id: uuid.UUID,
    student_id: uuid.UUID,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    _ensure_class_editable(session, item, "teachingClasses.studentsLocked")
    row = session.get(TeachingClassStudent, student_id)
    if not row or row.class_id != class_id:
        raise NotFoundError(t("teachingClasses.studentNotFound"))
    session.delete(row)
    session.commit()
    return _serialize(session, item)


@router.post("/{class_id}/students/{student_id}/retry-machines")
def retry_student_machines(
    class_id: uuid.UUID,
    student_id: uuid.UUID,
    session: SessionDep,
    current_user: InstructorUser,
):
    """重試一位補加學生的機器與網路設定。

    能不能重試、要重送哪幾台由 ``class_late_join_service.retry_student`` 判斷；
    不是補加的學生、沒有可以重試的項目時回 400。
    """
    item = _get_class(session, current_user, class_id)
    enrollment = session.get(TeachingClassStudent, student_id)
    if not enrollment or enrollment.class_id != class_id:
        raise NotFoundError(t("teachingClasses.studentNotFound"))
    class_late_join_service.retry_student(
        session, item=item, enrollment=enrollment, actor=current_user
    )
    return _serialize(session, item)


@router.put("/{class_id}/instructor-machine")
def set_instructor_machine(
    class_id: uuid.UUID,
    body: InstructorMachineIn,
    session: SessionDep,
    current_user: InstructorUser,
):
    """班級擁有者要不要也拿一套和學生相同的機器（建立班級時預設要）。

    管理員代操作時對象仍是班級擁有者；和名單一樣，送出建機後就鎖定。
    """
    item = _get_class(session, current_user, class_id)
    _ensure_class_editable(session, item, "teachingClasses.studentsLocked")
    class_lifecycle_service.set_instructor_machine(session, item, enabled=body.enabled)
    session.commit()
    return _serialize(session, item)


@router.post("/{class_id}/students/import-csv")
async def import_students(
    class_id: uuid.UUID,
    session: SessionDep,
    current_user: InstructorUser,
    file: UploadFile = File(...),
):
    # 同步 DB 查詢丟到 worker thread：名單每一筆都要查一次帳號，上千筆在
    # event loop 上跑會凍住整個 loop（VNC／終端機／其他請求一起卡住）
    item = await run_in_threadpool(_get_class, session, current_user, class_id)
    if item.status != TeachingClassStatus.planning:
        raise BadRequestError(t("teachingClasses.studentsLocked"))
    emails = await roster_csv.read_roster_upload(file, session)
    return await run_in_threadpool(
        add_students, class_id, StudentAdd(emails=emails), session, current_user
    )


@router.post("/{class_id}/students/import-group")
def import_group_students(
    class_id: uuid.UUID,
    body: StudentGroupImport,
    session: SessionDep,
    current_user: InstructorUser,
):
    """把管理員建的群組（例如某一班）的學生一次加進名單。

    只複製匯入當下的成員，群組裡的老師、管理員不會被加進來，列在
    invalid_role；規則在 ``class_roster_service.import_group``。
    """
    item = _get_class(session, current_user, class_id)
    _ensure_class_editable(session, item, "teachingClasses.studentsLocked")
    result = class_roster_service.import_group(
        session, item=item, group_id=body.group_id
    )
    return {
        **result.as_response(),
        "class": _serialize(session, item),
    }


@router.post("/{class_id}/generate-weeks")
def generate_weeks(
    class_id: uuid.UUID, session: SessionDep, current_user: InstructorUser
):
    item = _get_class(session, current_user, class_id)
    class_lifecycle_service.generate_weeks(session, item)
    return _serialize(session, item)


@router.put("/{class_id}/machines")
def replace_machines(
    class_id: uuid.UUID,
    body: list[MachineNodeIn],
    session: SessionDep,
    current_user: InstructorUser,
):
    _get_class(session, current_user, class_id)
    raise BadRequestError(t("teachingClasses.machinesManagedByCourseEnvironment"))


@router.put("/{class_id}/course")
def select_course(
    class_id: uuid.UUID,
    body: CourseSelect,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    class_provision_service.select_course(
        session,
        item=item,
        course_version_id=body.course_version_id,
        current_user=current_user,
    )
    return _serialize(session, item)


@router.put("/{class_id}/weeks")
def replace_weeks(
    class_id: uuid.UUID,
    body: list[WeekIn],
    session: SessionDep,
    current_user: InstructorUser,
):
    """逐個課次差異更新（主題、學生可見、對象機器、教材）。

    以前是整批刪掉再重建：週次的 id 每存一次就換一組（掛在週次上的檢查
    session 會跟著斷），檔案列也跟著重建，磁碟上的舊檔沒人清。現在改成
    就地更新，被移出清單的檔案和單檔刪除一樣移到資源回收桶。

    課次有哪幾列、各在哪一天由課表決定（``save_schedule``），這裡改不了：
    送來的清單必須剛好是班級現有的課次，一列不多一列不少。

    每週內容不跟著班級的時間鎖：班級到期封存之後老師仍然可以補主題、補教材、
    改發布（上傳與刪除單一檔案也一樣），學生端照樣看得到。封存鎖住的是課表、
    名單與機器，那些在各自的路由檢查。
    """
    item = _get_class(session, current_user, class_id)
    # 已發布的週次主題不可空白：學生端直接用主題當標題，空白會顯示成沒有名稱的週次
    if any(row.status == "published" and not row.title.strip() for row in body):
        raise BadRequestError(t("teachingClasses.publishedWeekNeedsTitle"))
    weeks = list(
        session.exec(
            select(TeachingClassWeek).where(TeachingClassWeek.class_id == class_id)
        ).all()
    )
    weeks_by_id = {row.id: row for row in weeks}
    if len(body) != len(weeks) or {row.id for row in body} != set(weeks_by_id):
        raise BadRequestError(t("teachingClasses.weekDatesMustMatchSchedule"))

    targets = {row.target_node_key for row in body if row.target_node_key is not None}
    node_keys = (
        set(
            session.exec(
                select(TeachingClassMachineNode.node_key).where(
                    TeachingClassMachineNode.class_id == class_id
                )
            ).all()
        )
        if targets
        else set()
    )
    unknown_targets = targets - node_keys
    if unknown_targets:
        raise BadRequestError(
            t(
                "teachingClasses.weekTargetNodeUnknown",
                keys=", ".join(sorted(unknown_targets)),
            )
        )

    # 班級底下所有的教材檔：送進來的 id 必須落在這個範圍內，
    # 才不會把別的班級的檔案接管過來
    files_by_id: dict[uuid.UUID, TeachingClassTaskFile] = {}
    if weeks:
        files_by_id = {
            row.id: row
            for row in session.exec(
                select(TeachingClassTaskFile).where(
                    col(TeachingClassTaskFile.week_id).in_(
                        [week.id for week in weeks]
                    )
                )
            ).all()
        }

    kept_file_ids: set[uuid.UUID] = set()
    for row in body:
        # 上方已要求送來的 id 與既有課次完全相同，這裡一定找得到
        week = weeks_by_id[row.id]
        week.title = row.title
        week.target_node_key = row.target_node_key
        week.status = row.status
        session.add(week)
        session.flush()
        for file in row.files:
            task_file = files_by_id.get(file.id)
            if task_file is None:
                raise NotFoundError(t("teachingClasses.taskFileNotFound"))
            task_file.week_id = week.id
            task_file.target_path = file.target_path
            session.add(task_file)
            kept_file_ids.add(task_file.id)

    # 被移出清單的教材和單檔刪除一樣，移到資源回收桶（30 天內可還原）
    for row in files_by_id.values():
        if row.id not in kept_file_ids:
            class_lifecycle_service.trash_task_file(
                session, row, actor_id=current_user.id
            )
    session.commit()
    return _serialize(session, item)


def _week_for_upload(
    session: SessionDep,
    current_user: InstructorUser,
    class_id: uuid.UUID,
    week_id: uuid.UUID,
) -> TeachingClass:
    """上傳週次教材前的檢查（同步 DB，由 upload_week_file 丟到 worker thread）。

    封存的班級也收：見 replace_weeks。
    """
    item = _get_class(session, current_user, class_id)
    week = session.get(TeachingClassWeek, week_id)
    if not week or week.class_id != class_id:
        raise NotFoundError(t("teachingClasses.weekNotFound"))
    return item


def _record_week_file(
    session: SessionDep,
    item: TeachingClass,
    *,
    week_id: uuid.UUID,
    file_id: uuid.UUID,
    filename: str,
    storage_key: str,
) -> dict:
    session.add(
        TeachingClassTaskFile(
            id=file_id,
            week_id=week_id,
            filename=filename,
            storage_key=storage_key,
        )
    )
    try:
        session.commit()
    except IntegrityError:
        # 課次在上傳途中被刪掉時，week_id 外鍵會失敗：刪掉剛寫進磁碟的
        # 檔案後以 404 回應，不要留孤兒檔；課次還在時不是這個原因，原樣拋出
        session.rollback()
        upload_store.remove_blob(weekly_task_service.TASK_FILE_ROOT, storage_key)
        if session.get(TeachingClassWeek, week_id) is None:
            raise NotFoundError(t("teachingClasses.weekNotFound")) from None
        raise
    except Exception:
        session.rollback()
        upload_store.remove_blob(weekly_task_service.TASK_FILE_ROOT, storage_key)
        raise
    return _serialize(session, item)


@router.post("/{class_id}/weeks/{week_id}/files")
async def upload_week_file(
    class_id: uuid.UUID,
    week_id: uuid.UUID,
    session: SessionDep,
    current_user: InstructorUser,
    file: UploadFile = File(...),
):
    # 檔案串流要留在 event loop（UploadFile 的 async read）；前後的同步 DB
    # 查詢與寫入丟到 worker thread，避免卡住整個 loop
    item = await run_in_threadpool(
        _week_for_upload, session, current_user, class_id, week_id
    )

    filename = upload_store.sanitize_upload_filename(
        file.filename,
        default="task-file",
        invalid_message=t("teachingClasses.invalidFileName"),
        too_long_message=t("teachingClasses.taskFileNameTooLong"),
    )
    file_id, storage_key, _written = await upload_store.save_upload(
        file,
        root=weekly_task_service.TASK_FILE_ROOT,
        suffix=".task",
        max_bytes=MAX_TASK_FILE_BYTES,
        too_large_message=t("teachingClasses.taskFileTooLarge"),
    )

    return await run_in_threadpool(
        _record_week_file,
        session,
        item,
        week_id=week_id,
        file_id=file_id,
        filename=filename,
        storage_key=storage_key,
    )


@router.delete("/{class_id}/weeks/{week_id}/files/{file_id}")
def delete_week_file(
    class_id: uuid.UUID,
    week_id: uuid.UUID,
    file_id: uuid.UUID,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    week = session.get(TeachingClassWeek, week_id)
    task_file = session.get(TeachingClassTaskFile, file_id)
    if (
        not week
        or week.class_id != class_id
        or not task_file
        or task_file.week_id != week_id
    ):
        raise NotFoundError(t("teachingClasses.taskFileNotFound"))

    class_lifecycle_service.trash_task_file(
        session, task_file, actor_id=current_user.id
    )
    session.commit()
    return _serialize(session, item)


@router.get("/{class_id}/capacity-preview")
def capacity_preview(
    class_id: uuid.UUID,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    if item.status != TeachingClassStatus.planning:
        raise BadRequestError(t("teachingClasses.onlyPlanningCanRecheckCapacity"))
    nodes = _class_nodes(session, class_id)
    students = _students(session, class_id)
    return class_capacity_service.preview(
        session,
        nodes=nodes,
        students=students,
        check_cluster=True,
        until=pending_capacity.class_end_at(session, item),
    )


@router.post("/{class_id}/provision")
def provision_class(
    class_id: uuid.UUID, session: SessionDep, current_user: InstructorUser
):
    item = _get_class(session, current_user, class_id)
    class_provision_service.provision_class(
        session,
        item=item,
        nodes=_class_nodes(session, class_id),
        students=_students(session, class_id),
    )
    return _serialize(session, item)


@router.post("/{class_id}/retry-failed")
def retry_failed_class(
    class_id: uuid.UUID,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    class_provision_service.retry_failed_class(session, item=item)
    return _serialize(session, item)


@router.post("/{class_id}/reset-failed")
def reset_failed_class(
    class_id: uuid.UUID,
    session: SessionDep,
    current_user: InstructorUser,
):
    item = _get_class(session, current_user, class_id)
    class_provision_service.reset_failed_class(session, item=item)
    return _serialize(session, item)


@router.get("/{class_id}/provision-status")
def provision_status(
    class_id: uuid.UUID, session: SessionDep, current_user: InstructorUser
):
    """純讀取的建機進度。

    這支以前會順手把建機結果寫回班級、重算狀態、並在全部完成時套用
    網路拓樸——而前端每三秒打一次。一個 GET 送出幾百次 PVE 呼叫，
    而且任何人重整頁面都會觸發。改寫的部分搬到 ``/reconcile``。
    """
    return _serialize(session, _get_class(session, current_user, class_id))


@router.post("/{class_id}/reconcile")
def reconcile_class(
    class_id: uuid.UUID, session: SessionDep, current_user: InstructorUser
):
    """把建機工作的結果寫回班級：學生機器對應、班級狀態、必要時套用拓樸。

    建機 worker 每完成一個節點也會重算一次狀態；這支是給老師開著班級頁
    時補齊「哪位學生拿到哪台機器」用的，前端不需要每次輪詢都呼叫。
    """
    item = _get_class(session, current_user, class_id)
    class_provision_service.reconcile_class(session, item=item)
    return _serialize(session, item)
