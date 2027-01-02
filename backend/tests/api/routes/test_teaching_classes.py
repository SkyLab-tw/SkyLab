"""Coverage for app.api.routes.teaching_classes: serializers and every route branch."""

import io
import uuid
from datetime import date, time, timedelta
from types import SimpleNamespace

import pytest
from fastapi import UploadFile
from pydantic import ValidationError
from sqlalchemy import event
from sqlmodel import Session, select

from app.api.routes import teaching_classes as routes
from app.exceptions import BadRequestError, NotFoundError
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    BatchProvisionJob,
    BatchProvisionJobStatus,
    ClassCapacityReservation,
    CourseEnvironment,
    CourseEnvironmentEdge,
    CourseEnvironmentNode,
    CourseEnvironmentPublication,
    CourseEnvironmentVersion,
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassScheduleSlot,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassTaskFile,
    TeachingClassWeek,
    User,
    UserRole,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.base import get_datetime_utc
from app.models.trash import get_with_trashed
from app.schemas.teaching_class import (
    ClassArchive,
    ClassCreate,
    ClassExtend,
    ClassPatch,
    CourseSelect,
    MachineNodeIn,
    ScheduleSlotIn,
    StudentAdd,
    WeekIn,
)
from app.services.user import roster_csv
from tests.utils.class_machines import add_student_machine
from tests.utils.class_schedule import add_slot, any_slot_id
from tests.utils.sqlite import sqlite_engine

TEACHER = SimpleNamespace(id=uuid.uuid4(), is_superuser=False, role="teacher")
ADMIN = SimpleNamespace(id=uuid.uuid4(), is_superuser=True, role="admin")

# 這裡的班級都排在 2026 年 9 月，_stub_services 把「課表已經結束」的檢查換成替身；
# 要測真的檢查時用這個（載入模組時先留一份）
REAL_ENSURE_SCHEDULE_NOT_ENDED = (
    routes.class_lifecycle_service.ensure_schedule_not_ended
)
REAL_VALIDATE_SCHEDULE_SPAN = routes.class_lifecycle_service.validate_schedule_span
REAL_GENERATE_WEEKS = routes.class_lifecycle_service.generate_weeks
REAL_CLEAR_SCHEDULE_WINDOWS = routes.class_lifecycle_service.clear_schedule_windows


@pytest.fixture
def db():
    engine = sqlite_engine()
    with Session(engine) as session:
        yield session


@pytest.fixture(autouse=True)
def _stub_services(monkeypatch, tmp_path):
    calls: dict[str, list] = {}

    def recorder(name, result=None):
        def _fn(*args, **kwargs):
            calls.setdefault(name, []).append((args, kwargs))
            return result

        return _fn

    monkeypatch.setattr(
        routes.class_capacity_service,
        "preview",
        recorder("preview", {"ok": True}),
    )
    lifecycle = routes.class_lifecycle_service
    monkeypatch.setattr(
        lifecycle,
        "ensure_schedule_not_ended",
        recorder("ensure_schedule_not_ended"),
    )
    monkeypatch.setattr(
        lifecycle, "validate_schedule_span", recorder("validate_schedule_span")
    )
    monkeypatch.setattr(lifecycle, "generate_weeks", recorder("generate_weeks"))
    monkeypatch.setattr(
        lifecycle, "clear_schedule_windows", recorder("clear_schedule_windows")
    )
    monkeypatch.setattr(
        lifecycle, "queue_reclaim", recorder("queue_reclaim", {"queued": True})
    )
    monkeypatch.setattr(
        lifecycle, "archive_and_reclaim", recorder("archive_and_reclaim", {"r": 1})
    )
    monkeypatch.setattr(
        lifecycle, "remove_task_file_blob", recorder("remove_task_file_blob")
    )
    provision = routes.class_provision_service
    for name in (
        "select_course",
        "provision_class",
        "retry_failed_class",
        "reset_failed_class",
        "reconcile_class",
    ):
        monkeypatch.setattr(provision, name, recorder(name))
    monkeypatch.setattr(routes.weekly_task_service, "TASK_FILE_ROOT", tmp_path)
    return calls


def _class(db: Session, *, status=TeachingClassStatus.planning, **overrides):
    fields = {
        "owner_id": TEACHER.id,
        "name": "Linux",
        "code": f"cls-{uuid.uuid4().hex[:8]}",
        "term": "115-1",
        "start_date": date(2026, 9, 1),
        "end_date": date(2026, 9, 15),
        "status": status,
    }
    fields.update(overrides)
    item = TeachingClass(**fields)
    db.add(item)
    # 每週二 13:10–16:00
    add_slot(db, item.id, weekday=1, start=time(13, 10), end=time(16, 0))
    db.commit()
    db.refresh(item)
    return item


def _node(db: Session, item: TeachingClass, key: str, **overrides):
    fields = {
        "class_id": item.id,
        "node_key": key,
        "source_type": "custom",
        "custom_image_ref": "local:vztmpl/debian.tar.zst",
        "name": key,
        "role": "target",
        "resource_type": "lxc",
        "cpu": 1,
        "memory_mb": 512,
        "disk_gb": 8,
        "sort_order": 0,
    }
    fields.update(overrides)
    node = TeachingClassMachineNode(**fields)
    db.add(node)
    db.commit()
    db.refresh(node)
    return node


def _user(db: Session, email: str, role=UserRole.student) -> User:
    user = User(email=email, hashed_password="x", role=role, full_name=email)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _week(db: Session, item, number: int, day: date) -> TeachingClassWeek:
    week = TeachingClassWeek(class_id=item.id, slot_id=any_slot_id(db, item.id), week_number=number, session_date=day)
    db.add(week)
    db.commit()
    db.refresh(week)
    return week


def _file(db: Session, week, name: str = "lab.txt") -> TeachingClassTaskFile:
    row = TeachingClassTaskFile(
        week_id=week.id, filename=name, storage_key=f"{uuid.uuid4().hex}.task"
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _batch_job(db: Session, item: TeachingClass) -> BatchProvisionJob:
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="t",
        template_params={},
        created_at=get_datetime_utc(),
    )
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _listed_file(db: Session, file_id: uuid.UUID) -> TeachingClassTaskFile | None:
    """一般查詢看得到的教材。用 select 而不是 session.get：

    同一個 session 已載入的物件，get 會直接從 identity map 拿，不經過回收桶的過濾。
    """
    return db.exec(
        select(TeachingClassTaskFile).where(TeachingClassTaskFile.id == file_id)
    ).first()


def _environment(db: Session, item: TeachingClass) -> CourseEnvironmentVersion:
    env = CourseEnvironment(owner_id=TEACHER.id, name="Web Lab")
    db.add(env)
    db.flush()
    version = CourseEnvironmentVersion(environment_id=env.id, version=1)
    db.add(version)
    db.flush()
    db.add(
        CourseEnvironmentNode(
            version_id=version.id,
            node_key="web",
            source_type="custom",
            custom_image_ref="local:vztmpl/debian.tar.zst",
            name="web",
            role="target",
            resource_type="lxc",
            cpu=1,
            memory_mb=512,
            disk_gb=8,
            position_x=10.0,
            position_y=20.0,
        )
    )
    db.add(
        CourseEnvironmentEdge(
            version_id=version.id, source_node_key="web", target_node_key="db"
        )
    )
    db.add(CourseEnvironmentPublication(version_id=version.id, node_key="web", port=80))
    item.course_version_id = version.id
    db.add(item)
    db.commit()
    return version


# --- _serialize / _serialize_list -------------------------------------------


def test_serialize_full_class(db: Session) -> None:
    item = _class(db)
    version = _environment(db, item)
    template = VMTemplate(
        pve_vmid=9001, name="Ubuntu", node="pve", status=VMTemplateStatus.ready
    )
    db.add(template)
    db.commit()
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="t",
        template_params={},
        created_at=get_datetime_utc(),
    )
    db.add(job)
    db.commit()
    node = _node(
        db,
        item,
        "web",
        source_type="template",
        source_template_id=template.id,
        batch_job_id=job.id,
    )
    _node(db, item, "orphan", sort_order=1, batch_job_id=uuid.uuid4())
    week = _week(db, item, 1, date(2026, 9, 1))
    _file(db, week)
    student = _user(db, "stu@x.edu")
    enrollment = TeachingClassStudent(class_id=item.id, user_id=student.id)
    instructor = TeachingClassStudent(
        class_id=item.id, user_id=TEACHER.id, status=INSTRUCTOR_ENROLLMENT_STATUS
    )
    db.add(enrollment)
    db.add(instructor)
    db.commit()
    add_student_machine(db, enrollment=enrollment, node=node, vmid=7001)
    db.add(
        ClassCapacityReservation(
            class_id=item.id,
            course_version_id=version.id,
            student_count=1,
            machine_count=1,
            cpu_cores=1,
            memory_mb=512,
            disk_gb=8,
            ip_count=1,
            network_count=1,
        )
    )
    db.commit()

    data = routes._serialize(db, item)

    assert data["member_count"] == 1
    assert data["students"][0]["email"] == "stu@x.edu"
    # 熱力圖／整班開關機／觀看畫面都靠 vmid 與 status 對機器，不能被 model_dump 漏掉
    machine = data["students"][0]["machines"][0]
    assert machine["vmid"] == 7001
    assert machine["status"] == "completed"
    assert machine["error"] is None
    assert data["instructor_machine"]["email"] is None
    assert data["ready_machines"] == 1
    assert data["total_machines"] == 4
    assert [job_row["id"] for job_row in data["provision_jobs"]] == [job.id]
    assert data["course_environment"]["name"] == "Web Lab"
    assert data["node_positions"] == {"web": {"x": 10.0, "y": 20.0}}
    assert len(data["topology_edges"]) == 1
    assert len(data["publications"]) == 1
    assert data["capacity_reservation"]["student_count"] == 1
    assert data["machine_nodes"][0]["template_name"] == "Ubuntu"
    assert data["weeks"][0]["files"][0]["filename"] == "lab.txt"


def test_serialize_loads_week_files_and_jobs_in_batches(db: Session) -> None:
    """週次教材檔與節點工作要批次載入：查詢次數不隨週次數／節點數成長。

    內容要和逐筆查詢版相同：教材依週次分組且順序不變，工作依節點排序輸出。
    """
    small = _class(db)
    small_job = _batch_job(db, small)
    _node(db, small, "web", batch_job_id=small_job.id)
    small_week = _week(db, small, 1, date(2026, 9, 1))
    _file(db, small_week, "small.txt")

    large = _class(db, name="Large")
    large_jobs = [_batch_job(db, large), _batch_job(db, large)]
    _node(db, large, "web", batch_job_id=large_jobs[0].id)
    _node(db, large, "db", sort_order=1, batch_job_id=large_jobs[1].id)
    large_weeks = [
        _week(db, large, number, day)
        for number, day in [
            (1, date(2026, 9, 1)),
            (2, date(2026, 9, 8)),
            (3, date(2026, 9, 15)),
        ]
    ]
    for index, week in enumerate(large_weeks, start=1):
        _file(db, week, f"w{index}-a.txt")
        _file(db, week, f"w{index}-b.txt")

    # summary 讀的治理設定 singleton 第一次會建立列，兩次量測前先建好，
    # 否則第一次量測會多算建立與重讀的查詢。
    from app.repositories import governance as governance_repo

    governance_repo.get_governance_config(session=db)
    small_id, large_id = small.id, large.id
    small_job_id = small_job.id
    large_job_ids = [job.id for job in large_jobs]
    db.expunge_all()
    small = db.get(TeachingClass, small_id)
    large = db.get(TeachingClass, large_id)

    statements: list[str] = []

    @event.listens_for(db.get_bind(), "before_cursor_execute")
    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    try:
        statements.clear()
        small_data = routes._serialize(db, small)
        small_count = len(statements)
        statements.clear()
        large_data = routes._serialize(db, large)
        large_count = len(statements)
    finally:
        event.remove(db.get_bind(), "before_cursor_execute", _record)

    assert small_count == large_count, (
        f"查詢次數隨週次／節點數成長：1 週/1 節點用了 {small_count} 次，3 週/2 節點用了 {large_count} 次"
    )
    assert [
        [row["filename"] for row in week["files"]] for week in small_data["weeks"]
    ] == [["small.txt"]]
    assert [row["id"] for row in small_data["provision_jobs"]] == [small_job_id]
    assert [
        [row["filename"] for row in week["files"]] for week in large_data["weeks"]
    ] == [
        ["w1-a.txt", "w1-b.txt"],
        ["w2-a.txt", "w2-b.txt"],
        ["w3-a.txt", "w3-b.txt"],
    ]
    assert [row["id"] for row in large_data["provision_jobs"]] == large_job_ids


def test_serialize_list_empty_and_with_environment(db: Session) -> None:
    assert routes._serialize_list(db, []) == []
    item = _class(db)
    _environment(db, item)
    plain = _class(db)
    rows = routes._serialize_list(db, [item, plain])
    assert rows[0]["course_environment"]["name"] == "Web Lab"
    assert rows[1]["course_environment"] is None


# --- create / list / get / update ------------------------------------------


def test_create_class(db: Session, _stub_services) -> None:
    body = ClassCreate(
        name="Net",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 9, 15),
        # 一週兩次：週二上午、週四下午
        slots=[
            ScheduleSlotIn(weekday=1, start_time=time(9, 0), end_time=time(12, 0)),
            ScheduleSlotIn(weekday=3, start_time=time(14, 0), end_time=time(16, 0)),
        ],
    )
    data = routes.create_class(body, db, TEACHER)
    assert data["name"] == "Net"
    assert data["code"].startswith("cls-")
    assert data["owner_id"] == TEACHER.id
    assert [
        (slot["weekday"], slot["start_time"]) for slot in data["schedule_slots"]
    ] == [(1, time(9, 0)), (3, time(14, 0))]
    # 班級、時段、課次一次建好：9/1–9/15 兩個時段共五次上課
    assert [
        (week["week_number"], week["session_date"], week["label_detail"])
        for week in data["weeks"]
    ] == [
        (1, date(2026, 9, 1), "weekday"),
        (1, date(2026, 9, 3), "weekday"),
        (2, date(2026, 9, 8), "weekday"),
        (2, date(2026, 9, 10), "weekday"),
        (3, date(2026, 9, 15), "weekday"),
    ]
    # 存課表時也檢查了結束時間是不是已經過了
    assert len(_stub_services["ensure_schedule_not_ended"]) == 1
    # 老師自己那套機器預設就有，但不算進學生名單
    assert data["instructor_machine"]["user_id"] == TEACHER.id
    assert data["instructor_machine"]["machines"] == []
    assert data["students"] == []
    assert data["member_count"] == 0


def test_list_classes_scoped_to_owner_unless_bypass(db: Session) -> None:
    _class(db)
    _class(db, owner_id=uuid.uuid4())
    assert len(routes.list_classes(db, TEACHER)) == 1
    assert len(routes.list_classes(db, ADMIN)) == 2


def test_get_class_and_not_found(db: Session) -> None:
    item = _class(db)
    assert routes.get_class(item.id, db, TEACHER)["id"] == item.id
    with pytest.raises(NotFoundError):
        routes.get_class(uuid.uuid4(), db, TEACHER)


def test_update_class_locked_and_applied(db: Session, _stub_services) -> None:
    locked = _class(db, status=TeachingClassStatus.active)
    with pytest.raises(BadRequestError):
        routes.update_class(locked.id, ClassPatch(name="x"), db, TEACHER)
    assert "ensure_schedule_not_ended" not in _stub_services
    item = _class(db)
    data = routes.update_class(item.id, ClassPatch(name="Renamed"), db, TEACHER)
    assert data["name"] == "Renamed"
    # 改課表和建班走同一支存課表，一樣會檢查結束時間
    assert len(_stub_services["ensure_schedule_not_ended"]) == 1


def test_update_class_can_clear_location_but_not_required_fields(
    db: Session, _stub_services
) -> None:
    """明確送 null 的 location 要清掉；不可為空的欄位送 null 要拒絕而非靜默略過。"""
    item = _class(db, location="電腦教室 A")
    data = routes.update_class(item.id, ClassPatch(location=None), db, TEACHER)
    assert data["location"] is None
    db.refresh(item)
    assert item.location is None

    with pytest.raises(BadRequestError):
        routes.update_class(item.id, ClassPatch(name=None), db, TEACHER)
    db.refresh(item)
    assert item.name == "Linux"


def test_create_and_update_reject_schedules_that_cannot_hold_a_class(
    db: Session, monkeypatch
) -> None:
    """不靠替身，確認建班與改課表真的會擋下排不出課、或已經結束的課表。"""
    lifecycle = routes.class_lifecycle_service
    monkeypatch.setattr(
        lifecycle, "ensure_schedule_not_ended", REAL_ENSURE_SCHEDULE_NOT_ENDED
    )
    next_year = date.today().year + 1
    fields = {"name": "Net", "term": "115-1"}
    monday = ScheduleSlotIn(weekday=0, start_time=time(9, 0), end_time=time(12, 0))
    # 期間只有週六～週日、每週一上課：一次課都排不進去
    saturday = date(next_year, 1, 1)
    while saturday.weekday() != 5:
        saturday += timedelta(days=1)
    sunday = saturday + timedelta(days=1)
    with pytest.raises(BadRequestError) as no_session:
        routes.create_class(
            ClassCreate(
                start_date=saturday, end_date=sunday, slots=[monday], **fields
            ),
            db,
            TEACHER,
        )
    assert "沒有任何上課日" in str(no_session.value)
    # 請求失敗時 get_db 不 commit：這裡照樣把沒送出的交易收掉
    db.rollback()
    # 結束時間已經過了
    with pytest.raises(BadRequestError) as ended:
        routes.create_class(
            ClassCreate(
                start_date=date(2025, 3, 3),
                end_date=date(2025, 3, 7),
                slots=[monday],
                **fields,
            ),
            db,
            TEACHER,
        )
    assert "結束時間已經過了" in str(ended.value)
    db.rollback()
    assert db.exec(select(TeachingClass)).all() == []
    assert db.exec(select(TeachingClassScheduleSlot)).all() == []

    # 準備中的班級改課表：每週六上課、期間是明年的一個週末
    item = TeachingClass(
        owner_id=TEACHER.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=saturday,
        end_date=sunday,
    )
    db.add(item)
    add_slot(db, item.id, weekday=5, start=time(9, 0), end=time(12, 0))
    db.commit()
    with pytest.raises(BadRequestError):
        # 改成每週一上課：期間內就沒有上課日了
        routes.update_class(item.id, ClassPatch(slots=[monday]), db, TEACHER)
    db.rollback()
    with pytest.raises(BadRequestError):
        routes.update_class(
            item.id,
            # 2025-03-01 是週六：期間內有上課日，只是整段都過去了
            ClassPatch(start_date=date(2025, 3, 1), end_date=date(2025, 3, 7)),
            db,
            TEACHER,
        )
    db.rollback()
    db.refresh(item)
    assert (item.start_date, item.end_date) == (saturday, sunday)
    assert [row.weekday for row in db.exec(select(TeachingClassScheduleSlot)).all()] == [
        5
    ]


# --- extend / archive / reclaim --------------------------------------------


def _restore_real_lifecycle(monkeypatch) -> None:
    lifecycle = routes.class_lifecycle_service
    monkeypatch.setattr(lifecycle, "validate_schedule_span", REAL_VALIDATE_SCHEDULE_SPAN)
    monkeypatch.setattr(lifecycle, "generate_weeks", REAL_GENERATE_WEEKS)
    monkeypatch.setattr(lifecycle, "clear_schedule_windows", REAL_CLEAR_SCHEDULE_WINDOWS)


def _wednesday_long_class(db: Session, monkeypatch):
    """週三開學、週一三五上課的 active 班級，原期間 28 天，已排好課次與一台班級機器。"""
    _restore_real_lifecycle(monkeypatch)
    start = date(2026, 1, 7)
    original_end = start + timedelta(days=28)
    item = TeachingClass(
        owner_id=TEACHER.id,
        name="Long",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=start,
        end_date=original_end,
        status=TeachingClassStatus.active,
    )
    db.add(item)
    for weekday in (0, 2, 4):
        add_slot(db, item.id, weekday=weekday, start=time(9, 0), end=time(12, 0))
    db.commit()
    db.refresh(item)
    routes.class_lifecycle_service.generate_weeks(db, item)
    db.add(
        Resource(
            vmid=7301,
            user_id=uuid.uuid4(),
            teaching_class_id=item.id,
            allocation_scope="teaching_class",
            environment_type="teaching_class",
            created_at=get_datetime_utc(),
            expiry_date=original_end,
        )
    )
    db.commit()
    return item, start, original_end


def test_extend_class_rejects_span_reaching_week_105_before_writing(
    db: Session, monkeypatch
) -> None:
    """延長到第 105 週要先被擋下：結束日、機器到期日與課次都不可先被改掉。"""
    item, start, original_end = _wednesday_long_class(db, monkeypatch)
    week_count_before = len(
        db.exec(
            select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)
        ).all()
    )
    assert week_count_before == 13

    with pytest.raises(BadRequestError):
        routes.extend_class(
            item.id,
            ClassExtend(end_date=start + timedelta(days=727)),
            db,
            TEACHER,
        )
    db.rollback()

    with Session(db.get_bind()) as fresh:
        reloaded = fresh.get(TeachingClass, item.id)
        assert reloaded.end_date == original_end
        assert fresh.get(Resource, 7301).expiry_date == original_end
        assert (
            len(
                fresh.exec(
                    select(TeachingClassWeek).where(
                        TeachingClassWeek.class_id == item.id
                    )
                ).all()
            )
            == week_count_before
        )


def test_extend_class_to_week_104_succeeds(db: Session, monkeypatch) -> None:
    """開始日加 725 天剛好排到第 104 週：延長成功，課次排到最後一週。"""
    item, start, _original_end = _wednesday_long_class(db, monkeypatch)
    new_end = start + timedelta(days=725)

    data = routes.extend_class(item.id, ClassExtend(end_date=new_end), db, TEACHER)

    assert data["end_date"] == new_end
    db.expire_all()
    assert db.get(Resource, 7301).expiry_date == new_end
    weeks = db.exec(
        select(TeachingClassWeek).where(TeachingClassWeek.class_id == item.id)
    ).all()
    assert max(week.week_number for week in weeks) == 104
    assert max(week.session_date for week in weeks) == date(2027, 12, 31)


def test_extend_class_branches(db: Session, _stub_services) -> None:
    archived = _class(db, status=TeachingClassStatus.archived)
    with pytest.raises(BadRequestError):
        routes.extend_class(
            archived.id, ClassExtend(end_date=date(2027, 1, 1)), db, TEACHER
        )
    item = _class(db, status=TeachingClassStatus.active)
    with pytest.raises(BadRequestError):
        routes.extend_class(item.id, ClassExtend(end_date=item.end_date), db, TEACHER)

    db.add(
        Resource(
            vmid=7100,
            user_id=uuid.uuid4(),
            teaching_class_id=item.id,
            allocation_scope="teaching_class",
            environment_type="teaching_class",
            created_at=get_datetime_utc(),
            expiry_notified_at=get_datetime_utc(),
            scheduled_deletion_at=get_datetime_utc(),
        )
    )
    db.commit()
    new_end = date(2026, 12, 31)
    data = routes.extend_class(item.id, ClassExtend(end_date=new_end), db, TEACHER)
    assert data["end_date"] == new_end
    resource = db.get(Resource, 7100)
    assert resource.expiry_date is not None
    assert resource.expiry_notified_at is None
    assert resource.scheduled_deletion_at is None
    assert "clear_schedule_windows" in _stub_services


def test_extend_locks_the_class_row_before_checking_archived() -> None:
    """延長必須先鎖列重讀再檢查封存：鎖住之後才變 archived 的班級要拒絕，
    否則延長的寫入可能落在封存完成之後。"""
    calls: list = []

    class FakeSession:
        def refresh(self, item, **kwargs):
            calls.append(kwargs)
            # 鎖住之後才讀到的現值：剛剛被到期封存處理封存了
            item.status = TeachingClassStatus.archived

    item = SimpleNamespace(status=TeachingClassStatus.active)

    with pytest.raises(BadRequestError):
        routes._lock_and_check_extendable(FakeSession(), item)

    assert calls == [{"with_for_update": {"key_share": True}}]
    assert item.status == TeachingClassStatus.archived


def test_extend_lock_passes_for_a_live_class() -> None:
    class FakeSession:
        def refresh(self, item, **kwargs):
            item.status = TeachingClassStatus.active

    item = SimpleNamespace(status=TeachingClassStatus.active)
    routes._lock_and_check_extendable(FakeSession(), item)
    assert item.status == TeachingClassStatus.active


def test_extend_class_updates_unfinished_job_expiry(db: Session, _stub_services) -> None:
    """待審核／建機中的工作參數裡寫死的到期日要跟著延長；已完成的工作不動。"""
    item = _class(db, status=TeachingClassStatus.pending_review)
    pending = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="t",
        template_params={"expiry_date": item.end_date.isoformat(), "cores": 1},
        status=BatchProvisionJobStatus.pending_review,
        created_at=get_datetime_utc(),
    )
    done = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="t",
        template_params={"expiry_date": item.end_date.isoformat()},
        status=BatchProvisionJobStatus.completed,
        created_at=get_datetime_utc(),
    )
    db.add(pending)
    db.add(done)
    db.commit()
    old_end = item.end_date
    new_end = date(2026, 12, 31)
    routes.extend_class(item.id, ClassExtend(end_date=new_end), db, TEACHER)
    db.expire_all()
    updated = db.get(BatchProvisionJob, pending.id)
    assert updated.template_params == {
        "expiry_date": new_end.isoformat(),
        "cores": 1,
    }
    finished = db.get(BatchProvisionJob, done.id)
    assert finished.template_params["expiry_date"] == old_end.isoformat()


def test_reclaim_requires_archived(db: Session) -> None:
    item = _class(db, status=TeachingClassStatus.active)
    with pytest.raises(BadRequestError):
        routes.reclaim_class_resources(item.id, ClassArchive(), db, TEACHER)
    archived = _class(db, status=TeachingClassStatus.archived)
    assert routes.reclaim_class_resources(
        archived.id, ClassArchive(force=True), db, TEACHER
    ) == {"queued": True}


# --- students ---------------------------------------------------------------


def test_add_students_accepts_another_teacher(db: Session) -> None:
    """老師可以當別的老師班上的學生（例如教師研習）：指名加入時跟學生帳號一樣進名單。"""
    item = _class(db)
    colleague = _user(db, "tea@x.edu", role=UserRole.teacher)
    result = routes.add_students(item.id, StudentAdd(emails=["tea@x.edu"]), db, TEACHER)
    assert result["added"] == 1
    assert result["invalid_role"] == []
    row = db.exec(
        select(TeachingClassStudent).where(TeachingClassStudent.class_id == item.id)
    ).one()
    assert (row.user_id, row.status) == (colleague.id, "active")


def test_add_students_rejects_the_class_owner(db: Session) -> None:
    """開這個班的老師不能把自己當學生加進來。

    他自己那一套機器走「老師也要一套機器」，和學生共用名單上同一列（同一個人在
    一個班只能有一列）：當成學生加進來的話，之後取消那個選項會把這列刪掉。
    """
    owner = _user(db, "owner@x.edu", role=UserRole.teacher)
    item = _class(db, owner_id=owner.id)
    acting = SimpleNamespace(id=owner.id, is_superuser=False, role="teacher")
    result = routes.add_students(
        item.id, StudentAdd(emails=["owner@x.edu"]), db, acting
    )
    assert result["added"] == 0
    assert result["invalid_role"] == ["owner@x.edu"]
    assert db.exec(select(TeachingClassStudent)).all() == []


def test_remove_student_branches(db: Session) -> None:
    locked = _class(db, status=TeachingClassStatus.active)
    with pytest.raises(BadRequestError):
        routes.remove_student(locked.id, uuid.uuid4(), db, TEACHER)

    item = _class(db)
    other = _class(db)
    with pytest.raises(NotFoundError):
        routes.remove_student(item.id, uuid.uuid4(), db, TEACHER)
    foreign = TeachingClassStudent(class_id=other.id, user_id=uuid.uuid4())
    mine = TeachingClassStudent(class_id=item.id, user_id=uuid.uuid4())
    db.add(foreign)
    db.add(mine)
    db.commit()
    with pytest.raises(NotFoundError):
        routes.remove_student(item.id, foreign.id, db, TEACHER)
    routes.remove_student(item.id, mine.id, db, TEACHER)
    assert db.get(TeachingClassStudent, mine.id) is None


def test_locked_planning_class_cannot_be_edited(db: Session, _stub_services) -> None:
    """送出建機途中（planning 但 locked_at 已設定）名單與日期都要鎖住。"""
    locked = _class(db, locked_at=get_datetime_utc())
    with pytest.raises(BadRequestError):
        routes.update_class(locked.id, ClassPatch(name="Renamed"), db, TEACHER)
    with pytest.raises(BadRequestError):
        routes.remove_student(locked.id, uuid.uuid4(), db, TEACHER)
    with pytest.raises(BadRequestError):
        routes.add_students(locked.id, StudentAdd(emails=[]), db, TEACHER)
    with pytest.raises(BadRequestError):
        routes.set_instructor_machine(
            locked.id, routes.InstructorMachineIn(enabled=True), db, TEACHER
        )
    assert db.exec(select(TeachingClassStudent)).all() == []


def _upload(raw: bytes, name: str = "students.csv") -> UploadFile:
    return UploadFile(file=io.BytesIO(raw), filename=name)


async def test_import_students_locked_class(db: Session) -> None:
    item = _class(db, status=TeachingClassStatus.active)
    with pytest.raises(BadRequestError):
        await routes.import_students(item.id, db, TEACHER, _upload(b"a@x.edu\n"))


async def test_import_students_undecodable(monkeypatch) -> None:
    monkeypatch.setattr(
        routes,
        "_get_class",
        lambda *_a: SimpleNamespace(status=TeachingClassStatus.planning),
    )
    monkeypatch.setattr(roster_csv, "student_email_domain", lambda _session: None)
    with pytest.raises(BadRequestError):
        await routes.import_students(uuid.uuid4(), None, TEACHER, _upload(b"\x80"))


async def test_import_students_skips_blank_rows(monkeypatch) -> None:
    captured: list[list[str]] = []
    monkeypatch.setattr(
        routes,
        "_get_class",
        lambda *_a: SimpleNamespace(status=TeachingClassStatus.planning),
    )
    monkeypatch.setattr(
        routes,
        "add_students",
        lambda _cid, body, _s, _u: captured.append(body.emails) or {},
    )
    monkeypatch.setattr(roster_csv, "student_email_domain", lambda _session: None)
    await routes.import_students(
        uuid.uuid4(), None, TEACHER, _upload(b"email\n\na@x.edu\n ,\n")
    )
    assert captured == [["a@x.edu"]]


# --- misc routes ------------------------------------------------------------


def test_generate_weeks_route(db: Session, _stub_services) -> None:
    item = _class(db)
    assert routes.generate_weeks(item.id, db, TEACHER)["id"] == item.id
    assert _stub_services["generate_weeks"]


def test_replace_machines_is_rejected(db: Session) -> None:
    item = _class(db)
    node = MachineNodeIn(
        node_key="a",
        name="a",
        role="r",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
    )
    with pytest.raises(BadRequestError):
        routes.replace_machines(item.id, [node], db, TEACHER)


def test_select_course(db: Session, _stub_services) -> None:
    item = _class(db)
    version_id = uuid.uuid4()
    routes.select_course(
        item.id, CourseSelect(course_version_id=version_id), db, TEACHER
    )
    (_args, kwargs) = _stub_services["select_course"][0]
    assert kwargs["course_version_id"] == version_id


def test_provision_related_routes(db: Session, _stub_services) -> None:
    item = _class(db)
    routes.provision_class(item.id, db, TEACHER)
    routes.retry_failed_class(item.id, db, TEACHER)
    routes.reset_failed_class(item.id, db, TEACHER)
    routes.reconcile_class(item.id, db, TEACHER)
    assert routes.provision_status(item.id, db, TEACHER)["id"] == item.id
    for name in (
        "provision_class",
        "retry_failed_class",
        "reset_failed_class",
        "reconcile_class",
    ):
        assert _stub_services[name]


def test_capacity_preview_route(db: Session, _stub_services) -> None:
    locked = _class(db, status=TeachingClassStatus.active)
    with pytest.raises(BadRequestError):
        routes.capacity_preview(locked.id, db, TEACHER)
    item = _class(db)
    assert routes.capacity_preview(item.id, db, TEACHER) == {"ok": True}
    assert _stub_services["preview"][-1][1]["check_cluster"] is True


# --- weeks ------------------------------------------------------------------


def test_weekly_content_stays_editable_after_archive(db: Session) -> None:
    """班級到期封存後老師仍可改每週內容：補主題、發布、收掉檔案，學生看得到更新。"""
    item = _class(db, status=TeachingClassStatus.archived)
    day = date(2026, 9, 1)
    week = _week(db, item, 1, day)
    kept = _file(db, week, "slides.pdf")
    dropped_id = _file(db, week, "old.pdf").id

    data = routes.replace_weeks(
        item.id,
        [
            WeekIn(
                id=week.id,
                title="Recap",
                status="published",
                files=[{"id": kept.id}],
            )
        ],
        db,
        TEACHER,
    )

    saved = data["weeks"][0]
    assert (saved["title"], saved["status"]) == ("Recap", "published")
    assert [row["filename"] for row in saved["files"]] == ["slides.pdf"]
    assert data["status"] == TeachingClassStatus.archived
    # 收掉的檔案移進資源回收桶：週次上看不到，紀錄還在、30 天內還原得回來
    db.expunge_all()
    assert db.get(TeachingClassTaskFile, dropped_id) is None
    trashed = get_with_trashed(db, TeachingClassTaskFile, dropped_id)
    assert trashed is not None
    assert trashed.trashed_by_id == TEACHER.id


def test_replace_weeks_rejects_title_over_255_chars(db: Session) -> None:
    item = _class(db)
    week = _week(db, item, 1, date(2026, 9, 1))
    # 超過 255 字在 WeekIn schema 階段就擋下（422），不會進到 replace_weeks
    with pytest.raises(ValidationError):
        WeekIn(id=week.id, title="x" * 256)
    db.refresh(week)
    assert week.title == ""

    data = routes.replace_weeks(
        item.id, [WeekIn(id=week.id, title="x" * 255)], db, TEACHER
    )
    assert data["weeks"][0]["title"] == "x" * 255


def test_week_for_upload_branches(db: Session) -> None:
    # 封存的班級一樣可以補教材，只檢查週次是不是這個班的
    archived = _class(db, status=TeachingClassStatus.archived)
    with pytest.raises(NotFoundError):
        routes._week_for_upload(db, TEACHER, archived.id, uuid.uuid4())
    archived_week = _week(db, archived, 1, date(2026, 9, 1))
    assert (
        routes._week_for_upload(db, TEACHER, archived.id, archived_week.id) is archived
    )
    item = _class(db, status=TeachingClassStatus.active)
    other = _class(db)
    with pytest.raises(NotFoundError):
        routes._week_for_upload(db, TEACHER, item.id, uuid.uuid4())
    foreign = _week(db, other, 1, date(2026, 9, 1))
    with pytest.raises(NotFoundError):
        routes._week_for_upload(db, TEACHER, item.id, foreign.id)
    week = _week(db, item, 1, date(2026, 9, 1))
    assert routes._week_for_upload(db, TEACHER, item.id, week.id) is item


@pytest.mark.parametrize(
    "status", [TeachingClassStatus.active, TeachingClassStatus.archived]
)
async def test_upload_week_file_records_file(db: Session, tmp_path, status) -> None:
    item = _class(db, status=status)
    week = _week(db, item, 1, date(2026, 9, 1))
    data = await routes.upload_week_file(
        item.id, week.id, db, TEACHER, _upload(b"hello", name="lab.txt")
    )
    files = data["weeks"][0]["files"]
    assert [row["filename"] for row in files] == ["lab.txt"]
    assert (tmp_path / files[0]["storage_key"]).read_bytes() == b"hello"


def test_delete_week_file_branches(db: Session, _stub_services) -> None:
    # 封存的班級一樣可以收掉教材
    archived = _class(db, status=TeachingClassStatus.archived)
    archived_week = _week(db, archived, 1, date(2026, 9, 1))
    archived_file = _file(db, archived_week)
    routes.delete_week_file(
        archived.id, archived_week.id, archived_file.id, db, TEACHER
    )
    assert _listed_file(db, archived_file.id) is None
    item = _class(db, status=TeachingClassStatus.active)
    week = _week(db, item, 1, date(2026, 9, 1))
    with pytest.raises(NotFoundError):
        routes.delete_week_file(item.id, week.id, uuid.uuid4(), db, TEACHER)
    task_file = _file(db, week)
    task_file_id, storage_key = task_file.id, task_file.storage_key
    routes.delete_week_file(item.id, week.id, task_file_id, db, TEACHER)
    # 刪除只是移進資源回收桶：看不到了，但紀錄與磁碟檔都留著，還原得回來
    assert _listed_file(db, task_file_id) is None
    assert task_file.trashed_by_id == TEACHER.id
    assert "remove_task_file_blob" not in _stub_services

    # 回收桶的永久刪除才刪紀錄並清磁碟檔
    routes.class_lifecycle_service.purge_task_file(db, task_file)
    assert get_with_trashed(db, TeachingClassTaskFile, task_file_id) is None
    (args, _kwargs) = _stub_services["remove_task_file_blob"][-1]
    assert args == (storage_key,)


def _record_with_failing_commit(db, item, week, tmp_path, monkeypatch, error):
    storage_key = f"{uuid.uuid4().hex}.task"
    (tmp_path / storage_key).write_bytes(b"hello")

    def _fail(self):
        raise error

    monkeypatch.setattr(Session, "commit", _fail)
    return storage_key


def test_record_week_file_removes_blob_when_commit_fails(
    db: Session, tmp_path, monkeypatch
) -> None:
    """DB 寫入失敗時剛存進磁碟的教材要清掉，不要留下沒有資料列指向的孤兒檔。"""
    item = _class(db)
    week = _week(db, item, 1, date(2026, 9, 1))
    storage_key = _record_with_failing_commit(
        db, item, week, tmp_path, monkeypatch, RuntimeError("db down")
    )
    with pytest.raises(RuntimeError):
        routes._record_week_file(
            db,
            item,
            week_id=week.id,
            file_id=uuid.uuid4(),
            filename="lab.txt",
            storage_key=storage_key,
        )
    assert not (tmp_path / storage_key).exists()
    assert db.exec(select(TeachingClassTaskFile)).all() == []


def test_class_resource_usage_only_queries_given_vmids(monkeypatch) -> None:
    """資源用量只依該班 VMID 批次查詢，不拉整份叢集清單。

    找不到的 VMID 仍回 unknown 列（由 class_resource_usage_items 處理），
    不可因改用批次查詢而消失或拋錯。
    """
    class_id = uuid.uuid4()
    enrollment_id = uuid.uuid4()
    machine_rows = [
        SimpleNamespace(class_student_id=enrollment_id, vmid=7300),
        SimpleNamespace(class_student_id=enrollment_id, vmid=7301),
        SimpleNamespace(class_student_id=enrollment_id, vmid=7302),
    ]

    class _Result:
        def all(self):
            return machine_rows

    class _Session:
        def exec(self, _statement):
            return _Result()

    calls: list[list[int]] = []

    def _list_resources_by_vmids(vmids, **_kwargs):
        calls.append(list(vmids))
        return [
            {"vmid": 7300, "status": "running", "cpu": 0.1, "mem": 1, "maxmem": 2},
            {"vmid": 7301, "status": "stopped", "cpu": 0, "mem": 0, "maxmem": 2},
        ]

    def _boom(*_args, **_kwargs):
        raise AssertionError("resource usage must not call list_all_resources")

    monkeypatch.setattr(
        routes,
        "_get_class",
        lambda _session, _user, requested_id: SimpleNamespace(id=requested_id),
    )
    monkeypatch.setattr(
        routes,
        "_students",
        lambda _session, _class_id: [SimpleNamespace(id=enrollment_id)],
    )
    monkeypatch.setattr(
        routes.proxmox_service,
        "list_resources_by_vmids",
        _list_resources_by_vmids,
    )
    monkeypatch.setattr(routes.proxmox_service, "list_all_resources", _boom)

    response = routes.get_class_resource_usage(
        class_id=class_id,
        session=_Session(),
        current_user=SimpleNamespace(),
    )

    assert calls == [[7300, 7301, 7302]]
    assert [item.vmid for item in response.items] == [7300, 7301, 7302]
    assert response.items[-1].status == "unknown"


def test_record_week_file_integrity_error_is_week_not_found(
    db: Session, tmp_path, monkeypatch
) -> None:
    """課次在上傳途中消失（外鍵失敗）要回 404 並清掉磁碟檔。"""
    from sqlalchemy.exc import IntegrityError

    item = _class(db)
    week = _week(db, item, 1, date(2026, 9, 1))
    # 上傳途中課次被刪掉：先刪列，再模擬 INSERT 時的外鍵失敗
    db.delete(week)
    db.commit()
    storage_key = _record_with_failing_commit(
        db,
        item,
        week,
        tmp_path,
        monkeypatch,
        IntegrityError("insert", {}, Exception("foreign key")),
    )
    with pytest.raises(NotFoundError):
        routes._record_week_file(
            db,
            item,
            week_id=week.id,
            file_id=uuid.uuid4(),
            filename="lab.txt",
            storage_key=storage_key,
        )
    assert not (tmp_path / storage_key).exists()
