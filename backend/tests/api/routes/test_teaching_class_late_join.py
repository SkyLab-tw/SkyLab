"""班級補加學生：加入學生端點的分流、單人重試端點與老師看的班級回應。

班級可以上課（``active``）時，加入學生端點改走 ``class_late_join_service``：
路由只把 Email 解析成帳號，名單列、建機與稽核都由服務一次寫入。準備中照舊
只加進名單；其他狀態一律拒絕。

``teaching_class_students.late_join_error`` 是補加後網路設定失敗的內部訊息，
只給重試判斷與後台排查用；班級回應的名單列（含老師自己那一列）都不能帶出它，
只帶 ``late_join_failed`` 這個旗標。
"""

import asyncio
import io
import json
import uuid
from collections.abc import Iterator
from datetime import date, time
from types import SimpleNamespace

import pytest
from fastapi import UploadFile
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.routes import teaching_classes as routes
from app.core.config import settings
from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError, PermissionDeniedError
from app.models import (
    INSTRUCTOR_ENROLLMENT_STATUS,
    BatchProvisionJob,
    BatchProvisionJobStatus,
    BatchProvisionTask,
    BatchProvisionTaskStatus,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    User,
    UserRole,
)
from app.models.base import get_datetime_utc
from app.models.registration_policy import RegistrationPolicy
from app.services.teaching import class_late_join_service
from app.services.user import roster_invite_service
from tests.utils.class_schedule import add_slot

RAW_ERROR = "vm 201: firewall exploded"
TEACHER = SimpleNamespace(id=uuid.uuid4(), is_superuser=False, role="teacher")


@pytest.fixture()
def db() -> Iterator[Session]:
    # CSV 匯入把查詢丟到 worker thread：同一個記憶體資料庫要跨執行緒共用
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


@pytest.fixture(autouse=True)
def _no_capacity_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    # 容量預估要讀 IP 管理設定，與這裡要驗的名單列無關
    monkeypatch.setattr(
        routes.class_capacity_service, "preview", lambda *_args, **_kwargs: {}
    )


@pytest.fixture()
def spy(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """把補加服務換成只記錄呼叫的替身；班級回應換成只回 id。"""
    calls = SimpleNamespace(add_calls=[], retry_calls=[])

    def fake_add_students(session, *, item, users, actor):
        calls.add_calls.append({"item": item, "users": list(users), "actor": actor})
        return len(users)

    def fake_retry_student(session, *, item, enrollment, actor):
        calls.retry_calls.append(
            {"item": item, "enrollment": enrollment, "actor": actor}
        )

    monkeypatch.setattr(class_late_join_service, "add_students", fake_add_students)
    monkeypatch.setattr(class_late_join_service, "retry_student", fake_retry_student)
    monkeypatch.setattr(
        routes, "_serialize", lambda _session, item: {"id": str(item.id)}
    )
    return calls


def _user(db: Session, email: str, role: UserRole = UserRole.student) -> User:
    user = User(email=email, hashed_password="x", full_name=email, role=role)
    db.add(user)
    db.flush()
    return user


def _class(
    db: Session, *, status: TeachingClassStatus = TeachingClassStatus.active
) -> TeachingClass:
    item = TeachingClass(
        owner_id=TEACHER.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        status=status,
    )
    db.add(item)
    db.flush()
    add_slot(db, item.id, weekday=1, start=time(13, 10), end=time(16, 0))
    db.commit()
    db.refresh(item)
    return item


def _enroll(db: Session, item: TeachingClass, user: User) -> TeachingClassStudent:
    row = TeachingClassStudent(class_id=item.id, user_id=user.id)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _roster(db: Session, item: TeachingClass) -> list[TeachingClassStudent]:
    return list(
        db.exec(
            select(TeachingClassStudent).where(TeachingClassStudent.class_id == item.id)
        ).all()
    )


def _add(db: Session, item: TeachingClass, emails: list[str], *, invite=False):
    return routes.add_students(
        item.id,
        routes.StudentAdd(emails=emails, invite_unregistered=invite),
        db,
        TEACHER,
    )


# --- 加入學生端點的分流 ---------------------------------------------------


def test_planning_class_still_adds_without_building(db: Session, spy) -> None:
    item = _class(db, status=TeachingClassStatus.planning)
    amy = _user(db, "amy@example.com")

    result = _add(db, item, ["amy@example.com"])

    assert result["added"] == 1
    assert spy.add_calls == []
    assert [row.user_id for row in _roster(db, item)] == [amy.id]


def test_active_class_routes_to_late_join(db: Session, spy) -> None:
    active = _class(db)
    _user(db, "amy@example.com")

    result = _add(db, active, ["amy@example.com"])

    (call,) = spy.add_calls
    assert [user.email for user in call["users"]] == ["amy@example.com"]
    assert call["item"].id == active.id
    assert call["actor"] is TEACHER
    assert result["added"] == 1
    assert result["class"] == {"id": str(active.id)}
    # 名單列由補加服務和建機工作一起寫入，路由自己不寫
    assert _roster(db, active) == []


def test_active_add_students_takes_no_row_lock_before_late_join_service(
    db: Session, spy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """可以上課的班級補加：走到補加服務之前不能先取班級列鎖。

    補加服務要先取容量分配鎖、再鎖班級列；路由先鎖列再進服務
    會和先取容量鎖再鎖列的重試互相等待。鎖只留在服務層依正確
    順序取，路由不檢查。
    """
    active = _class(db)
    _user(db, "amy@example.com")

    refresh_calls: list[dict] = []
    seen_before_service: list[list[dict]] = []
    original_refresh = Session.refresh

    def recording_refresh(self, instance, *args, **kwargs):
        refresh_calls.append(kwargs)
        return original_refresh(self, instance, *args, **kwargs)

    def fake_add_students(session, *, item, users, actor):
        seen_before_service.append(list(refresh_calls))
        return len(users)

    monkeypatch.setattr(Session, "refresh", recording_refresh)
    monkeypatch.setattr(
        class_late_join_service, "add_students", fake_add_students
    )

    result = _add(db, active, ["amy@example.com"])

    assert result["added"] == 1
    assert len(seen_before_service) == 1
    assert not any(
        "with_for_update" in call for call in seen_before_service[0]
    )


def test_added_count_comes_from_the_service(db: Session, spy, monkeypatch) -> None:
    """服務在鎖內再濾掉剛好被別人加進名單的人：回應照它算的人數。"""
    active = _class(db)
    _user(db, "amy@example.com")
    monkeypatch.setattr(
        class_late_join_service,
        "add_students",
        lambda session, *, item, users, actor: 0,
    )

    assert _add(db, active, ["amy@example.com"])["added"] == 0


def test_duplicate_emails_are_added_once(db: Session, spy) -> None:
    active = _class(db)
    _user(db, "amy@example.com")

    _add(db, active, ["Amy@Example.com", " amy@example.com "])

    assert len(spy.add_calls[0]["users"]) == 1


def test_students_already_on_the_roster_are_not_sent_again(db: Session, spy) -> None:
    active = _class(db)
    amy = _user(db, "amy@example.com")
    _enroll(db, active, amy)

    result = _add(db, active, ["amy@example.com"])

    assert result["added"] == 0
    assert spy.add_calls == []


def test_unknown_and_non_student_emails_are_reported_not_built(
    db: Session, spy
) -> None:
    active = _class(db)
    _user(db, "admin@example.com", role=UserRole.admin)

    result = _add(db, active, ["nobody@example.com", "admin@example.com"])

    assert result["not_found"] == ["nobody@example.com"]
    assert result["invalid_role"] == ["admin@example.com"]
    assert result["added"] == 0
    assert spy.add_calls == []


def test_a_teacher_account_can_be_added_late(db: Session, spy) -> None:
    """其他老師可以當這個班的學生：和準備中加入名單同一套規則。"""
    active = _class(db)
    colleague = _user(db, "tea@example.com", role=UserRole.teacher)

    result = _add(db, active, ["tea@example.com"])

    assert [user.id for user in spy.add_calls[0]["users"]] == [colleague.id]
    assert result["invalid_role"] == []
    assert result["added"] == 1


@pytest.fixture()
def invites_open(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """平台開著 Google 首次登入自動建帳：準備中的班級可以邀請未註冊的信箱。"""
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "client-id")
    db.add(RegistrationPolicy(id=1, signup_enabled=False, google_signup_enabled=True))
    db.commit()
    # 前提：換成準備中的班級，這些信箱是可以邀請的
    assert roster_invite_service.invite_available(db) is True


def test_active_class_does_not_invite_unregistered_addresses(
    db: Session, spy, invites_open
) -> None:
    active = _class(db)

    result = _add(db, active, ["new@example.com"])

    assert result["not_found"] == ["new@example.com"]
    assert result["invited"] == []
    assert result["invalid_email"] == []
    assert result["invite_available"] is False
    assert db.exec(select(User).where(User.email == "new@example.com")).first() is None
    assert spy.add_calls == []


def test_active_class_rejects_the_invite_flag(
    db: Session, spy, invites_open, monkeypatch
) -> None:
    active = _class(db)
    _user(db, "amy@example.com")

    def no_invites(**_kwargs):
        raise AssertionError("an active class must not invite unregistered emails")

    monkeypatch.setattr(roster_invite_service, "invite_students", no_invites)

    with pytest.raises(BadRequestError) as caught:
        _add(db, active, ["amy@example.com", "new@example.com"], invite=True)

    key = "teachingClasses.lateJoinInviteNotAllowed"
    assert caught.value.message == t(key)
    assert caught.value.message != key
    assert spy.add_calls == []
    assert db.exec(select(User).where(User.email == "new@example.com")).first() is None


def _placeholder(db: Session, email: str) -> User:
    """另一個班級準備中時邀請的信箱：照邀請服務的做法留下待註冊的帳號。"""
    elsewhere = _class(db, status=TeachingClassStatus.planning)
    (user,), invalid, wrong_role = roster_invite_service.invite_students(
        session=db, emails=[email], actor_id=TEACHER.id, class_id=elsewhere.id
    )
    assert (invalid, wrong_role) == ([], [])
    db.commit()
    db.refresh(user)
    # 前提：真的是還沒完成註冊的帳號
    assert roster_invite_service.is_unregistered(user) is True
    return user


def test_active_class_does_not_add_an_unregistered_placeholder_account(
    db: Session, spy, invites_open
) -> None:
    """可以上課的班級只收已完成註冊的帳號：待註冊的帳號和找不到的信箱一樣退回。"""
    active = _class(db)
    _placeholder(db, "new@example.com")
    before = _roster(db, active)

    result = _add(db, active, ["new@example.com"])

    assert result["not_found"] == ["new@example.com"]
    assert result["invalid_role"] == []
    assert result["added"] == 0
    assert spy.add_calls == []
    assert _roster(db, active) == before == []


def test_planning_class_still_accepts_a_placeholder_account(
    db: Session, spy, invites_open
) -> None:
    item = _class(db, status=TeachingClassStatus.planning)
    placeholder = _placeholder(db, "new@example.com")

    result = _add(db, item, ["new@example.com"])

    assert result["added"] == 1
    assert result["not_found"] == []
    assert spy.add_calls == []
    assert [row.user_id for row in _roster(db, item)] == [placeholder.id]


@pytest.mark.parametrize(
    ("status", "message_key"),
    [
        (TeachingClassStatus.pending_review, "teachingClasses.lateJoinOnlyWhenActive"),
        (TeachingClassStatus.provisioning, "teachingClasses.lateJoinOnlyWhenActive"),
        (TeachingClassStatus.partial_failed, "teachingClasses.lateJoinOnlyWhenActive"),
        # 封存的班級不會再變成可以上課：照舊回名單已鎖定
        (TeachingClassStatus.archived, "teachingClasses.studentsLocked"),
    ],
)
def test_other_statuses_are_rejected(db: Session, spy, status, message_key) -> None:
    item = _class(db, status=status)
    _user(db, "amy@example.com")

    with pytest.raises(BadRequestError) as caught:
        _add(db, item, ["amy@example.com"])

    assert caught.value.message == t(message_key)
    assert caught.value.message != message_key
    assert spy.add_calls == []
    assert _roster(db, item) == []


def test_remove_group_import_and_instructor_toggle_stay_locked_on_active(
    db: Session, spy
) -> None:
    active = _class(db)
    row = _enroll(db, active, _user(db, "amy@example.com"))

    for call in (
        lambda: routes.remove_student(active.id, row.id, db, TEACHER),
        lambda: routes.import_group_students(
            active.id, routes.StudentGroupImport(group_id=uuid.uuid4()), db, TEACHER
        ),
        lambda: routes.set_instructor_machine(
            active.id, routes.InstructorMachineIn(enabled=True), db, TEACHER
        ),
    ):
        with pytest.raises(BadRequestError):
            call()

    assert [enrollment.id for enrollment in _roster(db, active)] == [row.id]
    assert spy.add_calls == []


def test_csv_import_stays_locked_on_active(db: Session, spy) -> None:
    active = _class(db)
    _user(db, "amy@example.com")
    upload = UploadFile(
        filename="roster.csv", file=io.BytesIO(b"email\namy@example.com\n")
    )

    with pytest.raises(BadRequestError):
        asyncio.run(routes.import_students(active.id, db, TEACHER, file=upload))

    assert spy.add_calls == []


# --- 單人重試端點 ---------------------------------------------------------


def test_retry_endpoint_calls_the_service(db: Session, spy) -> None:
    active = _class(db)
    row = _enroll(db, active, _user(db, "amy@example.com"))

    result = routes.retry_student_machines(active.id, row.id, db, TEACHER)

    (call,) = spy.retry_calls
    assert call["enrollment"].id == row.id
    assert call["item"].id == active.id
    assert call["actor"] is TEACHER
    assert result == {"id": str(active.id)}


def test_retry_endpoint_rejects_a_student_of_another_class(db: Session, spy) -> None:
    active = _class(db)
    other = _class(db)
    other_class_row = _enroll(db, other, _user(db, "amy@example.com"))

    for student_id in (other_class_row.id, uuid.uuid4()):
        with pytest.raises(NotFoundError):
            routes.retry_student_machines(active.id, student_id, db, TEACHER)

    assert spy.retry_calls == []


# --- 不是這個班的老師 -----------------------------------------------------


def _someone_elses_class(db: Session) -> TeachingClass:
    item = _class(db)
    item.owner_id = uuid.uuid4()
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


def _neighbour_refusal(db: Session, item: TeachingClass) -> PermissionDeniedError:
    """同一個班級旁邊的端點（老師要不要拿一套機器）給的拒絕。"""
    with pytest.raises(PermissionDeniedError) as caught:
        routes.set_instructor_machine(
            item.id, routes.InstructorMachineIn(enabled=True), db, TEACHER
        )
    return caught.value


def test_retry_endpoint_refuses_a_teacher_who_does_not_own_the_class(
    db: Session, spy
) -> None:
    item = _someone_elses_class(db)
    row = _enroll(db, item, _user(db, "amy@example.com"))
    expected = _neighbour_refusal(db, item)

    with pytest.raises(PermissionDeniedError) as caught:
        routes.retry_student_machines(item.id, row.id, db, TEACHER)

    assert caught.value.status_code == 403
    assert caught.value.message == expected.message
    assert spy.retry_calls == []


def test_late_add_refuses_a_teacher_who_does_not_own_the_class(
    db: Session, spy
) -> None:
    item = _someone_elses_class(db)
    _user(db, "amy@example.com")
    expected = _neighbour_refusal(db, item)

    with pytest.raises(PermissionDeniedError) as caught:
        _add(db, item, ["amy@example.com"])

    assert caught.value.status_code == 403
    assert caught.value.message == expected.message
    assert spy.add_calls == []
    assert _roster(db, item) == []


# --- 班級回應 -------------------------------------------------------------


def test_student_row_flags_late_joiners_and_hides_the_raw_error() -> None:
    user = User(id=uuid.uuid4(), email="amy@example.com", hashed_password="x")
    user2 = User(id=uuid.uuid4(), email="bob@example.com", hashed_password="x")
    class_id = uuid.uuid4()
    enrollment_with_error = TeachingClassStudent(
        class_id=class_id, user_id=user.id, late_join_error=RAW_ERROR
    )
    plain_enrollment = TeachingClassStudent(class_id=class_id, user_id=user2.id)

    row = routes._student_row(enrollment_with_error, user, [], {user.id})

    assert (row["late_joined"], row["late_join_failed"]) == (True, True)
    assert "late_join_error" not in row
    # 現有的名單欄位都保留
    assert row["email"] == "amy@example.com"
    assert row["registered"] is True
    assert row["machines"] == []
    plain = routes._student_row(plain_enrollment, user2, [], set())
    assert (plain["late_joined"], plain["late_join_failed"]) == (False, False)


def test_class_response_never_carries_the_raw_late_join_error(db: Session) -> None:
    teacher = _user(db, "teacher@example.com")
    student = _user(db, "student@example.com")
    item = TeachingClass(
        owner_id=teacher.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        status=TeachingClassStatus.active,
    )
    db.add(item)
    db.flush()
    add_slot(db, item.id, weekday=1, start=time(13, 10), end=time(16, 0))
    enrollment = TeachingClassStudent(
        class_id=item.id, user_id=student.id, late_join_error=RAW_ERROR
    )
    # 老師那一列放在 instructor_machine，組法和學生列相同
    instructor = TeachingClassStudent(
        class_id=item.id,
        user_id=teacher.id,
        status=INSTRUCTOR_ENROLLMENT_STATUS,
        late_join_error=RAW_ERROR,
    )
    db.add(enrollment)
    db.add(instructor)
    db.commit()
    db.refresh(item)
    # 前提：訊息真的存進名單列了，下面「回應裡沒有」才有意義
    db.expire_all()
    assert db.get(TeachingClassStudent, enrollment.id).late_join_error == RAW_ERROR
    assert db.get(TeachingClassStudent, instructor.id).late_join_error == RAW_ERROR

    result = routes._serialize(db, item)

    assert [row["email"] for row in result["students"]] == ["student@example.com"]
    assert all("late_join_error" not in row for row in result["students"])
    assert result["instructor_machine"]["email"] == "teacher@example.com"
    assert "late_join_error" not in result["instructor_machine"]
    assert "firewall exploded" not in json.dumps(result, default=str)


def test_class_response_marks_late_joiners_and_counts_them(db: Session) -> None:
    """補加的學生（在補加工作裡有 task 的人）帶旗標，班級帶上限與已補加人數。"""
    item = _class(db)
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key="web",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian.tar.zst",
        name="web",
        role="target",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
        sort_order=0,
    )
    db.add(node)
    classmate = _enroll(db, item, _user(db, "amy@example.com"))
    late_user = _user(db, "late@example.com")
    late = TeachingClassStudent(
        class_id=item.id, user_id=late_user.id, late_join_error=RAW_ERROR
    )
    db.add(late)
    db.flush()
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="late",
        template_params={},
        created_at=get_datetime_utc(),
        late_join_node_id=node.id,
    )
    db.add(job)
    db.flush()
    task = BatchProvisionTask(
        job_id=job.id,
        user_id=late_user.id,
        member_index=0,
        status=BatchProvisionTaskStatus.pending,
    )
    db.add(task)
    db.flush()
    db.add(
        TeachingClassStudentMachine(
            class_student_id=late.id, machine_node_id=node.id, batch_task_id=task.id
        )
    )
    db.commit()

    result = routes._serialize(db, item)

    rows = {row["email"]: row for row in result["students"]}
    assert rows["late@example.com"]["late_joined"] is True
    assert rows["late@example.com"]["late_join_failed"] is True
    assert [m["status"] for m in rows["late@example.com"]["machines"]] == ["pending"]
    assert rows["amy@example.com"]["id"] == classmate.id
    assert rows["amy@example.com"]["late_joined"] is False
    assert rows["amy@example.com"]["late_join_failed"] is False
    assert result["late_join"] == {"limit": 5, "used": 1}
    assert "firewall exploded" not in json.dumps(result, default=str)


def test_class_response_waits_until_the_late_joiners_network_has_a_result(
    db: Session,
) -> None:
    """機器建好了但補加工作還沒結束（網路設定在結束前套用）：late_join_pending。

    三個階段：網路還沒套完 → 套用失敗 → 重試後成功。只有 pending 為 false
    之後，前端才依 late_join_failed 決定顯示失敗或就緒、停止輪詢。
    """
    item = _class(db)
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key="web",
        source_type="custom",
        custom_image_ref="local:vztmpl/debian.tar.zst",
        name="web",
        role="target",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
        sort_order=0,
    )
    db.add(node)
    _enroll(db, item, _user(db, "amy@example.com"))
    late_user = _user(db, "late@example.com")
    late = TeachingClassStudent(class_id=item.id, user_id=late_user.id)
    db.add(late)
    db.flush()
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="late",
        template_params={},
        created_at=get_datetime_utc(),
        late_join_node_id=node.id,
        status=BatchProvisionJobStatus.running,
    )
    db.add(job)
    db.flush()
    task = BatchProvisionTask(
        job_id=job.id,
        user_id=late_user.id,
        member_index=0,
        status=BatchProvisionTaskStatus.completed,
        vmid=201,
    )
    db.add(task)
    db.flush()
    db.add(
        TeachingClassStudentMachine(
            class_student_id=late.id, machine_node_id=node.id, batch_task_id=task.id
        )
    )
    db.commit()

    def rows() -> dict[str, dict]:
        db.expire_all()
        return {row["email"]: row for row in routes._serialize(db, item)["students"]}

    # 1. 機器建好、網路還沒套完
    waiting = rows()
    assert [m["status"] for m in waiting["late@example.com"]["machines"]] == [
        "completed"
    ]
    assert waiting["late@example.com"]["late_join_pending"] is True
    assert waiting["late@example.com"]["late_join_failed"] is False
    assert waiting["amy@example.com"]["late_join_pending"] is False

    # 2. 網路設定失敗，工作結束
    job.status = BatchProvisionJobStatus.completed
    late.late_join_error = RAW_ERROR
    db.add_all([job, late])
    db.commit()
    failed = rows()["late@example.com"]
    assert (failed["late_join_pending"], failed["late_join_failed"]) == (False, True)

    # 3. 重試成功
    late.late_join_error = None
    db.add(late)
    db.commit()
    ready = rows()["late@example.com"]
    assert (ready["late_join_pending"], ready["late_join_failed"]) == (False, False)
