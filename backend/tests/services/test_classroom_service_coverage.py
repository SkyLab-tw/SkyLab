"""app.services.classroom.classroom_service 的分支覆蓋測試（權限、清單、編排與結束事件）。"""

import asyncio
import logging
import struct
import threading
import time as time_module
import uuid
from datetime import UTC, date, datetime, time
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from app.infrastructure.vnc.handshake import (
    PIXEL_FORMAT_32BPP,
    RFB_VERSION,
    ServerInitInfo,
)
from app.models import (
    BatchProvisionJob,
    BatchProvisionTask,
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    TeachingClassStudentMachine,
    User,
    UserRole,
)
from app.services.classroom import classroom_service
from app.services.classroom.vnc_session_manager import (
    ClassroomSession,
    SessionMode,
    VncSessionManager,
)
from tests.utils.class_machines import add_student_machine

_TABLES = [
    User.__table__,  # type: ignore[attr-defined]
    TeachingClass.__table__,  # type: ignore[attr-defined]
    TeachingClassStudent.__table__,  # type: ignore[attr-defined]
    TeachingClassMachineNode.__table__,  # type: ignore[attr-defined]
    TeachingClassStudentMachine.__table__,  # type: ignore[attr-defined]
    BatchProvisionJob.__table__,  # type: ignore[attr-defined]
    BatchProvisionTask.__table__,  # type: ignore[attr-defined]
    Resource.__table__,  # type: ignore[attr-defined]
]


@pytest.fixture
def engine():
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(eng, tables=_TABLES)
    return eng


@pytest.fixture
def db(engine):
    with Session(engine) as session:
        yield session


def _user(db: Session, role: UserRole) -> User:
    user = User(
        email=f"{uuid.uuid4().hex[:12]}@example.com",
        hashed_password="x",
        role=role,
        is_superuser=role is UserRole.admin,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _class(
    db: Session,
    owner: User,
    *students: User,
    status: TeachingClassStatus = TeachingClassStatus.active,
) -> TeachingClass:
    teaching_class = TeachingClass(
        owner_id=owner.id,
        name="Linux",
        code=f"CS-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2027, 1, 31),
        weekday=1,
        start_time=time(13, 10),
        end_time=time(16, 0),
        status=status,
    )
    db.add(teaching_class)
    db.commit()
    db.refresh(teaching_class)
    for student in students:
        db.add(TeachingClassStudent(class_id=teaching_class.id, user_id=student.id))
    db.commit()
    return teaching_class


def _enrollment(
    db: Session, teaching_class: TeachingClass, user_id: uuid.UUID
) -> TeachingClassStudent:
    row = db.exec(
        select(TeachingClassStudent).where(
            TeachingClassStudent.class_id == teaching_class.id,
            TeachingClassStudent.user_id == user_id,
        )
    ).first()
    assert row is not None
    return row


def _node(
    db: Session,
    teaching_class: TeachingClass,
    *,
    resource_type: str = "qemu",
    node_key: str = "client",
) -> TeachingClassMachineNode:
    node = TeachingClassMachineNode(
        class_id=teaching_class.id,
        node_key=node_key,
        source_template_id=uuid.uuid4(),
        name="Client",
        role="student",
        resource_type=resource_type,
        cpu=2,
        memory_mb=2048,
        disk_gb=20,
    )
    db.add(node)
    db.commit()
    db.refresh(node)
    return node


def _resource(db: Session, owner_id: uuid.UUID, vmid: int) -> Resource:
    resource = Resource(
        vmid=vmid,
        user_id=owner_id,
        environment_type="vm",
        created_at=datetime.now(UTC),
    )
    db.add(resource)
    db.commit()
    return resource


def _live(
    *,
    mode: SessionMode = SessionMode.monitor,
    class_id: uuid.UUID | None = None,
    started_by: uuid.UUID | None = None,
    controller: uuid.UUID | None = None,
    vmid: int = 900,
    subscriber_count: int = 0,
    subscriber_user_ids: frozenset[uuid.UUID] | None = None,
) -> ClassroomSession:
    return ClassroomSession(
        id=uuid.uuid4().hex,
        vmid=vmid,
        mode=mode,
        class_id=class_id or uuid.uuid4(),
        started_by=started_by or uuid.uuid4(),
        controller_user_id=controller,
        subscriber_count=subscriber_count,
        subscriber_user_ids=(
            frozenset() if subscriber_user_ids is None else subscriber_user_ids
        ),
    )


class _FakeManager:
    def __init__(self, sessions: list[ClassroomSession] | None = None) -> None:
        self.sessions = sessions or []
        self.started: list[dict[str, Any]] = []
        self.stopped: list[str] = []
        self.controllers: list[uuid.UUID | None] = []
        self.forget_after_control = False

    def list_sessions(self) -> list[ClassroomSession]:
        return list(self.sessions)

    def get_session(self, session_id: str) -> ClassroomSession | None:
        return next((s for s in self.sessions if s.id == session_id), None)

    def get_session_for_vmid(self, vmid: int) -> ClassroomSession | None:
        return next((s for s in self.sessions if s.vmid == vmid), None)

    async def start_session(self, **kwargs: Any) -> ClassroomSession:
        self.started.append(kwargs)
        live = _live(
            mode=kwargs["mode"],
            class_id=kwargs["class_id"],
            started_by=kwargs["started_by"],
            vmid=kwargs["vmid"],
        )
        self.sessions.append(live)
        return live

    async def stop_session(self, session_id: str) -> None:
        self.stopped.append(session_id)

    async def set_controller(self, session_id: str, user_id: uuid.UUID | None) -> None:
        self.controllers.append(user_id)
        if self.forget_after_control:
            self.sessions = []


class _FakePresence:
    def __init__(self, *, fail: bool = False) -> None:
        self.class_events: list[tuple[uuid.UUID, dict[str, Any]]] = []
        self.user_events: list[tuple[uuid.UUID, dict[str, Any]]] = []
        self.fail = fail

    def online_user_ids_for_class(self, class_id: uuid.UUID) -> set[uuid.UUID]:
        return set()

    async def broadcast_to_class(
        self, class_id: uuid.UUID, event: dict[str, Any]
    ) -> None:
        if self.fail:
            raise RuntimeError("push failed")
        self.class_events.append((class_id, event))

    async def send_to_user(self, user_id: uuid.UUID, event: dict[str, Any]) -> None:
        if self.fail:
            raise RuntimeError("push failed")
        self.user_events.append((user_id, event))


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch) -> _FakeManager:
    fake = _FakeManager()
    monkeypatch.setattr(classroom_service, "vnc_session_manager", fake)
    return fake


@pytest.fixture
def presence(monkeypatch: pytest.MonkeyPatch) -> _FakePresence:
    fake = _FakePresence()
    monkeypatch.setattr(classroom_service, "classroom_presence_hub", fake)
    return fake


# --- 權限檢查 ---------------------------------------------------------------


def test_inactive_class_is_rejected(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher, status=TeachingClassStatus.archived)
    with pytest.raises(BadRequestError):
        classroom_service.require_can_watch_class(db, teacher, teaching_class.id, 1)


def test_watch_unknown_vmid_is_denied(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    with pytest.raises(PermissionDeniedError):
        classroom_service.require_can_watch_class(db, teacher, teaching_class.id, 404)


def test_watch_lxc_machine_is_rejected(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    student = _user(db, UserRole.student)
    teaching_class = _class(db, teacher, student)
    node = _node(db, teaching_class, resource_type="lxc")
    add_student_machine(
        db, enrollment=_enrollment(db, teaching_class, student.id), node=node, vmid=510
    )
    db.commit()
    with pytest.raises(BadRequestError):
        classroom_service.require_can_watch_class(db, teacher, teaching_class.id, 510)


def test_broadcast_missing_resource_is_not_found(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    with pytest.raises(NotFoundError):
        classroom_service.require_can_broadcast_class(
            db, teacher, teaching_class.id, 9999
        )


# --- 清單 -------------------------------------------------------------------


def test_list_students_skips_missing_accounts_and_unbuilt_machines(
    db: Session, presence: _FakePresence
) -> None:
    teacher = _user(db, UserRole.teacher)
    student = _user(db, UserRole.student)
    teaching_class = _class(db, teacher, student)
    # 學生帳號已不在的修課紀錄（SQLite 不強制 FK）
    ghost_id = uuid.uuid4()
    db.add(TeachingClassStudent(class_id=teaching_class.id, user_id=ghost_id))
    db.commit()
    enrollment = _enrollment(db, teaching_class, student.id)
    node = _node(db, teaching_class)
    other = _node(db, teaching_class, node_key="server")
    # 還沒有 vmid 的機器要跳過
    add_student_machine(db, enrollment=enrollment, node=node, vmid=None)
    built = add_student_machine(db, enrollment=enrollment, node=other, vmid=520)
    # 節點已不在的機器也要跳過
    third = _node(db, teaching_class, node_key="extra")
    dangling = add_student_machine(db, enrollment=enrollment, node=third, vmid=521)
    dangling.machine_node_id = uuid.uuid4()
    db.add(dangling)
    db.commit()

    rows = classroom_service.list_class_students(
        db,
        teaching_class.id,
        teacher,
        cluster_resources=[{"vmid": None}, {"vmid": 520, "status": "stopped"}],
    )

    assert [row.email for row in rows] == [student.email]
    assert [(vm.vmid, vm.status) for vm in rows[0].vms] == [(built.vmid, "stopped")]
    assert rows[0].online is False


def test_list_broadcast_sources_only_running_qemu(db: Session) -> None:
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    for vmid in (601, 602, 603, 604, 605):
        _resource(db, teacher.id, vmid)

    rows = classroom_service.list_class_broadcast_sources(
        db,
        teaching_class.id,
        teacher,
        cluster_resources=[
            {"vmid": None},
            {"vmid": 601, "type": "lxc", "status": "running"},
            {"vmid": 602, "type": "qemu", "status": "stopped"},
            {"vmid": 603, "type": "qemu", "status": "running", "name": "demo"},
            {"vmid": 604, "status": "running"},
        ],
    )

    assert [(vm.vmid, vm.name, vm.vm_type) for vm in rows] == [
        (603, "demo", "qemu"),
        (604, "VM 604", "qemu"),
    ]


def test_list_sessions_for_admin_and_starter(manager: _FakeManager) -> None:
    starter = User(email="a@example.com", hashed_password="x", role=UserRole.teacher)
    admin = User(
        email="b@example.com",
        hashed_password="x",
        role=UserRole.admin,
        is_superuser=True,
    )
    mine = _live(started_by=starter.id)
    theirs = _live()
    manager.sessions = [mine, theirs]

    assert classroom_service.list_sessions_for(admin) == [mine, theirs]
    assert classroom_service.list_sessions_for(starter) == [mine]


# --- 編排 -------------------------------------------------------------------


async def test_start_broadcast_pushes_live_started(
    db: Session,
    manager: _FakeManager,
    presence: _FakePresence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    _resource(db, teacher.id, 610)
    monkeypatch.setattr(
        classroom_service.proxmox_service,
        "find_resource",
        lambda _vmid: {"type": "qemu", "node": "pve1"},
    )

    live = await classroom_service.start_class_broadcast(
        db, teacher, 610, teaching_class.id
    )

    assert live.mode is SessionMode.broadcast
    assert presence.class_events == [
        (
            teaching_class.id,
            {
                "type": "live_started",
                "session_id": live.id,
                "vmid": 610,
                "class_id": str(teaching_class.id),
            },
        )
    ]


async def test_stop_session_not_found(db: Session, manager: _FakeManager) -> None:
    teacher = _user(db, UserRole.teacher)
    with pytest.raises(NotFoundError):
        await classroom_service.stop_session(db, teacher, "missing")


async def test_stop_session_by_other_user_is_denied(
    db: Session, manager: _FakeManager
) -> None:
    teacher = _user(db, UserRole.teacher)
    live = _live()
    manager.sessions = [live]
    with pytest.raises(PermissionDeniedError):
        await classroom_service.stop_session(db, teacher, live.id)
    assert manager.stopped == []


async def test_stop_session_when_class_is_gone(
    db: Session, manager: _FakeManager
) -> None:
    teacher = _user(db, UserRole.teacher)
    live = _live(started_by=teacher.id)
    manager.sessions = [live]
    await classroom_service.stop_session(db, teacher, live.id)
    assert manager.stopped == [live.id]


async def test_set_control_not_found(db: Session, manager: _FakeManager) -> None:
    teacher = _user(db, UserRole.teacher)
    with pytest.raises(NotFoundError):
        await classroom_service.set_control(db, teacher, "missing", "take")


async def test_set_control_rejects_broadcast_session(
    db: Session, manager: _FakeManager
) -> None:
    teacher = _user(db, UserRole.teacher)
    live = _live(mode=SessionMode.broadcast, started_by=teacher.id)
    manager.sessions = [live]
    with pytest.raises(BadRequestError):
        await classroom_service.set_control(db, teacher, live.id, "take")


async def test_set_control_take_and_release_notify_owner(
    db: Session, manager: _FakeManager, presence: _FakePresence
) -> None:
    teacher = _user(db, UserRole.teacher)
    student = _user(db, UserRole.student)
    teaching_class = _class(db, teacher, student)
    _resource(db, student.id, 620)
    live = _live(class_id=teaching_class.id, started_by=teacher.id, vmid=620)
    manager.sessions = [live]

    taken = await classroom_service.set_control(db, teacher, live.id, "take")
    assert taken is live
    manager.forget_after_control = True
    released = await classroom_service.set_control(db, teacher, live.id, "release")

    # session 在操作後消失時回傳原本的快照
    assert released is live
    assert manager.controllers == [teacher.id, None]
    assert [event["type"] for _, event in presence.user_events] == [
        "takeover_started",
        "takeover_stopped",
    ]
    assert {user_id for user_id, _ in presence.user_events} == {student.id}


# --- 直播來源種類 -------------------------------------------------------------


async def test_start_broadcast_rejects_lxc_source(
    db: Session,
    manager: _FakeManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LXC 不能直播：上游一律用 qemu 路徑取 ticket，必須在這裡擋下，
    否則會走到 PVE 才以誤導的 502 失敗。"""
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    _resource(db, teacher.id, 611)
    monkeypatch.setattr(
        classroom_service.proxmox_service,
        "find_resource",
        lambda _vmid: {"type": "lxc", "node": "pve1"},
    )

    with pytest.raises(BadRequestError) as caught:
        await classroom_service.start_class_broadcast(
            db, teacher, 611, teaching_class.id
        )

    assert caught.value.status_code == 400
    assert caught.value.message == "目前直播只支援 VM"
    assert manager.started == []


# --- 跨班既有 session ----------------------------------------------------------


async def test_start_broadcast_in_other_class_names_the_occupying_class(
    db: Session, manager: _FakeManager
) -> None:
    """示範機正被別班直播時要說是哪一班，不要只回一個看不出對象的 409。"""
    teacher = _user(db, UserRole.teacher)
    other_class = _class(db, teacher)
    other_class.name = "資安專題"
    db.add(other_class)
    db.commit()
    teaching_class = _class(db, teacher)
    _resource(db, teacher.id, 612)
    manager.sessions = [
        _live(
            mode=SessionMode.broadcast,
            class_id=other_class.id,
            started_by=teacher.id,
            vmid=612,
        )
    ]

    with pytest.raises(ConflictError) as caught:
        await classroom_service.start_class_broadcast(
            db, teacher, 612, teaching_class.id
        )

    assert caught.value.status_code == 409
    assert "資安專題" in caught.value.message
    assert "612" in caught.value.message
    assert manager.started == []


async def test_start_broadcast_in_same_class_lets_manager_conflict(
    db: Session,
    manager: _FakeManager,
    presence: _FakePresence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一班已有直播時行為不變：交給 manager 建新的（測試替身會回新的一場）。"""
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    _resource(db, teacher.id, 613)
    monkeypatch.setattr(
        classroom_service.proxmox_service,
        "find_resource",
        lambda _vmid: {"type": "qemu", "node": "pve1"},
    )
    manager.sessions = [
        _live(
            mode=SessionMode.broadcast,
            class_id=teaching_class.id,
            started_by=teacher.id,
            vmid=613,
        )
    ]

    live = await classroom_service.start_class_broadcast(
        db, teacher, 613, teaching_class.id
    )

    assert live.mode is SessionMode.broadcast
    assert len(manager.started) == 1


# --- DB 檢查移出 event loop ---------------------------------------------------


def _watchable_machine(
    db: Session, teacher: User, student: User, vmid: int
) -> TeachingClass:
    teaching_class = _class(db, teacher, student)
    node = _node(db, teaching_class)
    add_student_machine(
        db,
        enrollment=_enrollment(db, teaching_class, student.id),
        node=node,
        vmid=vmid,
    )
    db.commit()
    return teaching_class


async def test_start_class_watch_checks_off_the_event_loop(
    db: Session, manager: _FakeManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    teacher = _user(db, UserRole.teacher)
    student = _user(db, UserRole.student)
    teaching_class = _watchable_machine(db, teacher, student, 801)
    checked_on: list[int] = []
    original = classroom_service.require_can_watch_class

    def recording(*args: Any, **kwargs: Any) -> Any:
        checked_on.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(classroom_service, "require_can_watch_class", recording)
    loop_thread = threading.get_ident()

    live = await classroom_service.start_class_watch(
        db, teacher, 801, teaching_class.id
    )

    assert live.mode is SessionMode.monitor
    assert checked_on and checked_on[0] != loop_thread
    # 檢查完交易就結束：等 PVE 連線與握手的期間不抱著 DB 連線
    assert db.in_transaction() is False


async def test_start_class_broadcast_checks_off_the_event_loop(
    db: Session,
    manager: _FakeManager,
    presence: _FakePresence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    _resource(db, teacher.id, 802)
    monkeypatch.setattr(
        classroom_service.proxmox_service,
        "find_resource",
        lambda _vmid: {"type": "qemu", "node": "pve1"},
    )
    checked_on: list[int] = []
    original = classroom_service.require_can_broadcast_class

    def recording(*args: Any, **kwargs: Any) -> Any:
        checked_on.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(classroom_service, "require_can_broadcast_class", recording)
    loop_thread = threading.get_ident()

    live = await classroom_service.start_class_broadcast(
        db, teacher, 802, teaching_class.id
    )

    assert live.mode is SessionMode.broadcast
    assert checked_on and checked_on[0] != loop_thread
    assert db.in_transaction() is False


async def test_stop_session_checks_off_the_event_loop(
    db: Session, manager: _FakeManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    live = _live(class_id=teaching_class.id, started_by=teacher.id, vmid=803)
    manager.sessions = [live]
    checked_on: list[int] = []
    original = classroom_service._require_session_operator

    def recording(*args: Any, **kwargs: Any) -> Any:
        checked_on.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(classroom_service, "_require_session_operator", recording)
    loop_thread = threading.get_ident()

    await classroom_service.stop_session(db, teacher, live.id)

    assert manager.stopped == [live.id]
    assert checked_on and checked_on[0] != loop_thread
    assert db.in_transaction() is False


async def test_set_control_checks_off_the_event_loop(
    db: Session,
    manager: _FakeManager,
    presence: _FakePresence,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    teacher = _user(db, UserRole.teacher)
    student = _user(db, UserRole.student)
    teaching_class = _class(db, teacher, student)
    _resource(db, student.id, 804)
    live = _live(class_id=teaching_class.id, started_by=teacher.id, vmid=804)
    manager.sessions = [live]
    checked_on: list[int] = []
    original = classroom_service._require_session_operator

    def recording(*args: Any, **kwargs: Any) -> Any:
        checked_on.append(threading.get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(classroom_service, "_require_session_operator", recording)
    loop_thread = threading.get_ident()

    await classroom_service.set_control(db, teacher, live.id, "take")

    assert manager.controllers == [teacher.id]
    assert [event["type"] for _, event in presence.user_events] == ["takeover_started"]
    assert checked_on and checked_on[0] != loop_thread
    assert db.in_transaction() is False


# --- 還有人在看時不沿用、不收掉 ------------------------------------------------


async def test_start_class_watch_does_not_reuse_busy_monitor_session(
    db: Session, manager: _FakeManager
) -> None:
    """還有人掛著時沿用會讓後來的人關視窗把正在觀看的人踢掉，
    改開新的 session（manager 會回衝突），不要回傳既有的。"""
    teacher = _user(db, UserRole.teacher)
    student = _user(db, UserRole.student)
    teaching_class = _watchable_machine(db, teacher, student, 805)
    existing = _live(
        class_id=teaching_class.id,
        started_by=teacher.id,
        vmid=805,
        subscriber_count=1,
    )
    manager.sessions = [existing]

    live = await classroom_service.start_class_watch(
        db, teacher, 805, teaching_class.id
    )

    assert live.id != existing.id
    assert len(manager.started) == 1


async def test_stop_session_with_other_subscribers_only_leaves(
    db: Session, manager: _FakeManager, presence: _FakePresence
) -> None:
    """管理員沿用老師的 session 後關視窗：只釋放自己的控制權，
    不要把老師的 session 收掉。"""
    teacher = _user(db, UserRole.teacher)
    admin = _user(db, UserRole.admin)
    student = _user(db, UserRole.student)
    teaching_class = _class(db, teacher, student)
    _resource(db, student.id, 806)
    live = _live(
        class_id=teaching_class.id,
        started_by=teacher.id,
        controller=admin.id,
        vmid=806,
        subscriber_count=2,
        subscriber_user_ids=frozenset({admin.id, teacher.id}),
    )
    manager.sessions = [live]

    await classroom_service.stop_session(db, admin, live.id)

    assert manager.stopped == []
    assert manager.controllers == [None]
    assert [(uid, event["type"]) for uid, event in presence.user_events] == [
        (student.id, "takeover_stopped")
    ]


async def test_stop_session_with_other_subscribers_keeps_session_for_starter(
    db: Session, manager: _FakeManager, presence: _FakePresence
) -> None:
    """發起者關視窗但還有人掛著：交給閒置回收，不要立刻收掉。"""
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    live = _live(
        class_id=teaching_class.id,
        started_by=teacher.id,
        vmid=807,
        subscriber_count=2,
        subscriber_user_ids=frozenset({teacher.id, uuid.uuid4()}),
    )
    manager.sessions = [live]

    await classroom_service.stop_session(db, teacher, live.id)

    assert manager.stopped == []
    assert manager.controllers == []
    assert presence.user_events == []


async def test_stop_session_with_only_one_other_subscriber_keeps_session(
    db: Session, manager: _FakeManager, presence: _FakePresence
) -> None:
    """呼叫者先斷線時訂閱連線數只剩 1，那一位是別人：仍不能收掉 session。"""
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    other = uuid.uuid4()
    live = _live(
        class_id=teaching_class.id,
        started_by=teacher.id,
        vmid=808,
        subscriber_count=1,
        subscriber_user_ids=frozenset({other}),
    )
    manager.sessions = [live]

    await classroom_service.stop_session(db, teacher, live.id)

    assert manager.stopped == []
    assert manager.controllers == []
    assert presence.user_events == []


async def test_stop_session_with_only_caller_subscribed_closes_session(
    db: Session, manager: _FakeManager
) -> None:
    """訂閱者只有呼叫者自己時照舊收掉，不要留沒人用的 session。"""
    teacher = _user(db, UserRole.teacher)
    teaching_class = _class(db, teacher)
    live = _live(
        class_id=teaching_class.id,
        started_by=teacher.id,
        vmid=809,
        subscriber_count=1,
        subscriber_user_ids=frozenset({teacher.id}),
    )
    manager.sessions = [live]

    await classroom_service.stop_session(db, teacher, live.id)

    assert manager.stopped == [live.id]


# --- 真實 VncSessionManager：呼叫者先斷線 -------------------------------------


_REAL_INIT = ServerInitInfo(
    width=640, height=480, pixel_format=PIXEL_FORMAT_32BPP, name=b"vm"
)
_REAL_HANDSHAKE_FRAMES = [RFB_VERSION, b"\x01", b"\x01"]
_REAL_HANDSHAKE_PREFIX = (
    RFB_VERSION
    + b"\x01\x01"
    + b"\x00\x00\x00\x00"
    + struct.pack(">HH", 640, 480)
    + PIXEL_FORMAT_32BPP
    + struct.pack(">I", 2)
    + b"vm"
)


class _RealUpstream:
    """不連真實 PVE 的上游替身（只餵握手，不送畫面）。"""

    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.closed = False
        self._incoming: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def recv(self) -> str | bytes:
        item = await self._incoming.get()
        if item is None:
            raise ConnectionError("upstream closed")
        return item

    async def send(self, data: bytes) -> None:
        self.sent.append(bytes(data))

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)


class _RealSubscriberWs:
    """已 accept 的下游訂閱者替身。"""

    def __init__(self, frames: list[bytes] | None = None) -> None:
        self.sent: list[bytes] = []
        self.closed_code: int | None = None
        self._send_gate = asyncio.Event()
        self._send_gate.set()
        self._incoming: asyncio.Queue[bytes | None] = asyncio.Queue()
        for frame in frames or []:
            self._incoming.put_nowait(frame)

    async def receive_bytes(self) -> bytes:
        item = await self._incoming.get()
        if item is None:
            raise RuntimeError("client disconnected")
        return item

    async def send_bytes(self, data: bytes) -> None:
        await self._send_gate.wait()
        if self.closed_code is not None:
            raise RuntimeError("websocket closed")
        self.sent.append(bytes(data))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_code = code
        self._send_gate.set()
        self._incoming.put_nowait(None)

    def disconnect(self) -> None:
        self._incoming.put_nowait(None)


async def _wait_until(predicate: Any, timeout: float = 2.0) -> None:
    deadline = time_module.monotonic() + timeout
    while time_module.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met within timeout")


@pytest.fixture
def real_manager(monkeypatch: pytest.MonkeyPatch) -> VncSessionManager:
    async def fake_connect(
        _self: VncSessionManager, _vmid: int
    ) -> tuple[_RealUpstream, ServerInitInfo]:
        return _RealUpstream(), _REAL_INIT

    monkeypatch.setattr(VncSessionManager, "_connect_upstream", fake_connect)
    manager = VncSessionManager()
    monkeypatch.setattr(classroom_service, "vnc_session_manager", manager)
    return manager


async def _attach_real(
    manager: VncSessionManager, session_id: str, user_id: uuid.UUID
) -> tuple[_RealSubscriberWs, asyncio.Task[None]]:
    ws = _RealSubscriberWs(frames=list(_REAL_HANDSHAKE_FRAMES))
    task = asyncio.create_task(
        manager.attach_subscriber(session_id, user_id=user_id, websocket=ws)
    )
    await _wait_until(lambda: b"".join(ws.sent).startswith(_REAL_HANDSHAKE_PREFIX))
    return ws, task


async def test_stop_session_keeps_session_when_caller_disconnected_first(
    db: Session,
    real_manager: VncSessionManager,
    presence: _FakePresence,
) -> None:
    """A、B 都在看，A 先斷線再按停止：B 的畫面不能被中斷。"""
    teacher = _user(db, UserRole.teacher)
    other_teacher = _user(db, UserRole.teacher)
    student = _user(db, UserRole.student)
    teaching_class = _class(db, teacher, student)
    _resource(db, student.id, 810)
    live = await real_manager.start_session(
        vmid=810,
        mode=SessionMode.monitor,
        class_id=teaching_class.id,
        started_by=teacher.id,
    )
    _ws_a, task_a = await _attach_real(real_manager, live.id, teacher.id)
    ws_b, task_b = await _attach_real(real_manager, live.id, other_teacher.id)
    await _wait_until(
        lambda: (
            real_manager.get_session(live.id).subscriber_user_ids  # type: ignore[union-attr]
            == frozenset({teacher.id, other_teacher.id})
        )
    )

    _ws_a.disconnect()
    await _wait_until(
        lambda: (
            real_manager.get_session(live.id).subscriber_user_ids  # type: ignore[union-attr]
            == frozenset({other_teacher.id})
        )
    )
    await _wait_until(task_a.done)

    await classroom_service.stop_session(db, teacher, live.id)

    remaining = real_manager.get_session(live.id)
    assert remaining is not None
    assert remaining.subscriber_user_ids == frozenset({other_teacher.id})
    assert ws_b.closed_code is None
    await real_manager.stop_session(live.id)
    await asyncio.wait_for(task_b, timeout=5)


async def test_stop_session_closes_session_when_only_caller_has_two_tabs(
    db: Session,
    real_manager: VncSessionManager,
    presence: _FakePresence,
) -> None:
    """同一個人開兩個分頁，關掉一個後沒有別人：照舊收掉，不要留閒置 session。"""
    teacher = _user(db, UserRole.teacher)
    student = _user(db, UserRole.student)
    teaching_class = _class(db, teacher, student)
    _resource(db, student.id, 811)
    live = await real_manager.start_session(
        vmid=811,
        mode=SessionMode.monitor,
        class_id=teaching_class.id,
        started_by=teacher.id,
    )
    ws_first, task_first = await _attach_real(real_manager, live.id, teacher.id)
    _ws_second, task_second = await _attach_real(real_manager, live.id, teacher.id)
    await _wait_until(
        lambda: real_manager.get_session(live.id).subscriber_count == 2  # type: ignore[union-attr]
    )

    ws_first.disconnect()
    await _wait_until(
        lambda: real_manager.get_session(live.id).subscriber_count == 1  # type: ignore[union-attr]
    )
    await _wait_until(task_first.done)

    await classroom_service.stop_session(db, teacher, live.id)

    assert real_manager.get_session(live.id) is None
    await asyncio.wait_for(task_second, timeout=5)


async def test_stop_session_releases_control_when_other_still_watching(
    db: Session,
    real_manager: VncSessionManager,
    presence: _FakePresence,
) -> None:
    """A 有控制權、B 在看，A 先斷線再停止：控制權釋放、session 還在。"""
    teacher = _user(db, UserRole.teacher)
    other_teacher = _user(db, UserRole.teacher)
    student = _user(db, UserRole.student)
    teaching_class = _class(db, teacher, student)
    _resource(db, student.id, 812)
    live = await real_manager.start_session(
        vmid=812,
        mode=SessionMode.monitor,
        class_id=teaching_class.id,
        started_by=teacher.id,
    )
    _ws_a, task_a = await _attach_real(real_manager, live.id, teacher.id)
    ws_b, task_b = await _attach_real(real_manager, live.id, other_teacher.id)
    await real_manager.set_controller(live.id, teacher.id)

    _ws_a.disconnect()
    await _wait_until(
        lambda: (
            real_manager.get_session(live.id).subscriber_user_ids  # type: ignore[union-attr]
            == frozenset({other_teacher.id})
        )
    )
    await _wait_until(task_a.done)

    await classroom_service.stop_session(db, teacher, live.id)

    remaining = real_manager.get_session(live.id)
    assert remaining is not None
    assert remaining.controller_user_id is None
    assert remaining.subscriber_user_ids == frozenset({other_teacher.id})
    assert ws_b.closed_code is None
    assert [(uid, event["type"]) for uid, event in presence.user_events] == [
        (student.id, "takeover_stopped")
    ]
    await real_manager.stop_session(live.id)
    await asyncio.wait_for(task_b, timeout=5)


# --- 結束事件 ---------------------------------------------------------------


def test_lookup_resource_owner_reads_db(
    engine: Any, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _user(db, UserRole.student)
    _resource(db, owner.id, 630)
    monkeypatch.setattr("app.core.db.engine", engine)

    assert classroom_service._lookup_resource_owner(630) == owner.id
    assert classroom_service._lookup_resource_owner(631) is None


def test_lookup_resource_owner_logs_db_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken_session(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("db down")

    monkeypatch.setattr(classroom_service, "Session", broken_session)
    with caplog.at_level(logging.ERROR, logger=classroom_service.__name__):
        assert classroom_service._lookup_resource_owner(632) is None
    assert "Failed to look up resource owner" in caplog.text


async def test_session_end_monitor_with_controller_notifies_owner(
    presence: _FakePresence, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_id = uuid.uuid4()
    lookups: list[int] = []

    def lookup(vmid: int) -> uuid.UUID | None:
        lookups.append(vmid)
        return owner_id if vmid == 640 else None

    monkeypatch.setattr(classroom_service, "_lookup_resource_owner", lookup)
    await classroom_service._on_session_end(
        _live(vmid=640, controller=uuid.uuid4()), "closed"
    )
    await classroom_service._on_session_end(
        _live(vmid=641, controller=uuid.uuid4()), "closed"
    )
    # 沒有控制者的 monitor 結束不必查擁有者
    await classroom_service._on_session_end(_live(vmid=642), "closed")

    assert lookups == [640, 641]
    assert presence.user_events == [
        (owner_id, presence.user_events[0][1]),
    ]
    assert presence.user_events[0][1]["type"] == "takeover_stopped"


async def test_session_end_push_failure_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        classroom_service, "classroom_presence_hub", _FakePresence(fail=True)
    )
    with caplog.at_level(logging.ERROR, logger=classroom_service.__name__):
        await classroom_service._on_session_end(
            _live(mode=SessionMode.broadcast), "closed"
        )
    assert "Classroom session end event push failed" in caplog.text


async def test_controller_released_notifies_owner(
    presence: _FakePresence, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_id = uuid.uuid4()
    monkeypatch.setattr(
        classroom_service,
        "_lookup_resource_owner",
        lambda vmid: owner_id if vmid == 650 else None,
    )
    await classroom_service._on_controller_released(_live(vmid=650))
    await classroom_service._on_controller_released(_live(vmid=651))
    assert [user_id for user_id, _ in presence.user_events] == [owner_id]


async def test_controller_released_failure_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def lookup(_vmid: int) -> uuid.UUID | None:
        raise RuntimeError("boom")

    monkeypatch.setattr(classroom_service, "_lookup_resource_owner", lookup)
    with caplog.at_level(logging.ERROR, logger=classroom_service.__name__):
        await classroom_service._on_controller_released(_live())
    assert "Classroom controller release event push failed" in caplog.text
