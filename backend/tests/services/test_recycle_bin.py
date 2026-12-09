"""資源回收桶：使用者刪除的東西先保留 30 天，可還原，到期自動永久刪除。

涵蓋三層：
- 機制：回收桶裡的資料列對一般查詢隱形（``app.models.trash``）。
- 各功能：刪除變成移入回收桶、還原、永久刪除（機器、範本、備份、帳號、群組、
  回饋、教材、環境文件）。
- 回收桶服務：誰看得到哪些、誰動得了、到期清除。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, col, create_engine, func, select

import app.models  # noqa: F401  (create_all 要看得到全部的表)
from app.domain.resource_markers import RESOURCE_DELETED_BY_USER_MARKER
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from app.infrastructure.proxmox import operations
from app.models import (
    AuditAction,
    AuditLog,
    CourseEnvironment,
    CourseEnvironmentFile,
    CourseEnvironmentNode,
    CourseEnvironmentVersion,
    DeletionRequest,
    DeletionRequestStatus,
    QuickPracticeSession,
    QuickPracticeSessionMachine,
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    TeachingClass,
    TeachingClassScheduleSlot,
    TeachingClassTaskFile,
    TeachingClassWeek,
    TemplateAttachment,
    TrashedBackup,
    User,
    UserFeedback,
    UserGroup,
    UserGroupMember,
    UserRole,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.trash import (
    get_with_trashed,
    trash_filter_suspended,
    trashable_models,
    with_trashed,
)
from app.repositories import resource_share as share_repo
from app.repositories import vm_template as vm_template_repo
from app.schemas.spec_change_request import SpecChangeRequestReview
from app.schemas.user_group import UserGroupIn
from app.services import quick_practice
from app.services.course_environment import environment_service
from app.services.network import firewall_service
from app.services.recycle_bin import service as recycle_bin
from app.services.recycle_bin.core import RETENTION_DAYS, TrashKind
from app.services.recycle_bin.handlers import HANDLERS
from app.services.resource import (
    access,
    backup_service,
    deletion_service,
    machine_trash,
    resource_service,
)
from app.services.system import feedback_service
from app.services.teaching import class_lifecycle_service
from app.services.template import template_files, template_service
from app.services.user import avatar_service, user_group_service, user_service
from app.services.vm import spec_change_service, vm_request_service

# conftest 的 autouse fixture 會把這支換成空集合；要測它本人就得先留一份
_platform_template_vmids = operations.platform_template_vmids
_trashed_template_vmids = operations.trashed_template_vmids

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture
def db(engine):
    with Session(engine) as session:
        yield session


def _user(db: Session, email: str, role: UserRole = UserRole.student, **kw) -> User:
    user = User(email=email, hashed_password="x", role=role, **kw)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture
def admin(db: Session) -> User:
    return _user(db, "admin@example.com", UserRole.admin, full_name="管理員")


@pytest.fixture
def teacher(db: Session) -> User:
    return _user(db, "teacher@example.com", UserRole.teacher, full_name="王老師")


@pytest.fixture
def student(db: Session) -> User:
    return _user(db, "student@example.com")


def _machine(db: Session, owner: User, vmid: int = 132, **kw) -> Resource:
    resource = Resource(
        vmid=vmid, user_id=owner.id, environment_type="lab", created_at=NOW, **kw
    )
    db.add(resource)
    db.commit()
    return resource


def _pve_info(vmid: int = 132, status: str = "running") -> dict[str, Any]:
    return {
        "vmid": vmid,
        "name": "web-lab-01",
        "node": "pve1",
        "type": "qemu",
        "status": status,
    }


def _next_request(db: Session) -> None:
    """模擬下一個請求：正式環境每個請求一個 session，不會留著剛才載入的物件。

    同一個 session 裡已經載入的物件，``session.get`` 會直接從 identity map 拿，
    不經過查詢，也就不經過回收桶的過濾。
    """
    db.expunge_all()


def _audit_actions(db: Session) -> list[str]:
    return [row.action for row in db.exec(select(AuditLog).order_by(AuditLog.created_at))]


def _backdate(db: Session, row: Any, days: int) -> None:
    row.trashed_at = datetime.now(timezone.utc) - timedelta(days=days)
    db.add(row)
    db.commit()


# ── 機制 ─────────────────────────────────────────────────────────────────────


def test_every_kind_has_a_handler() -> None:
    assert set(HANDLERS) == set(TrashKind)
    assert all(kind is handler.kind for kind, handler in HANDLERS.items())


def test_trashed_rows_are_invisible_to_ordinary_queries(
    db: Session, admin: User
) -> None:
    live = UserGroup(name="live")
    gone = UserGroup(name="gone", trashed_at=NOW, trashed_by_id=admin.id)
    db.add_all([live, gone])
    db.commit()
    db.add_all(
        [
            UserGroupMember(group_id=live.id, user_id=admin.id),
            UserGroupMember(group_id=gone.id, user_id=admin.id),
        ]
    )
    db.commit()
    live_id, gone_id = live.id, gone.id
    _next_request(db)

    assert [g.name for g in db.exec(select(UserGroup))] == ["live"]
    assert list(db.exec(select(UserGroup.name))) == ["live"]
    assert db.exec(select(func.count()).select_from(UserGroup)).one() == 1
    assert db.get(UserGroup, gone_id) is None
    # join 到回收桶裡的上層：子列跟著查不到
    joined = db.exec(
        select(UserGroupMember.group_id).join(
            UserGroup, col(UserGroup.id) == col(UserGroupMember.group_id)
        )
    ).all()
    assert joined == [live_id]
    # 明講才看得到
    assert {g.name for g in db.exec(with_trashed(select(UserGroup)))} == {
        "live",
        "gone",
    }
    assert get_with_trashed(db, UserGroup, gone_id).name == "gone"


def test_relationship_loads_skip_trashed_rows(db: Session, student: User) -> None:
    student_id = student.id
    _machine(db, student, 101)
    _machine(db, student, 102, trashed_at=NOW, trashed_by_id=student_id)
    _next_request(db)

    owner = db.get(User, student_id)
    assert [r.vmid for r in owner.resources] == [101]


def test_user_table_is_not_filtered_automatically() -> None:
    # 帳號刪除沿用 deleted_at 的明寫條件；被自動濾掉的話稽核、AI 用量會對不到人
    assert User not in trashable_models()
    assert Resource in trashable_models()


def test_migrations_run_without_the_filter(db: Session, admin: User) -> None:
    # 比 trash01 早的 migration 有用現行模型查資料的（tjsrc01，全新資料庫也會查
    # 一次）：那時資料表還沒有 trashed_at，條件一加上去查詢就失敗
    db.add(UserGroup(name="gone", trashed_at=NOW, trashed_by_id=admin.id))
    db.commit()
    _next_request(db)
    statements: list[str] = []
    bind = db.get_bind()

    def record(_conn, _cursor, statement, *_rest) -> None:
        statements.append(statement)

    event.listen(bind, "before_cursor_execute", record)
    try:
        with trash_filter_suspended():
            assert list(db.exec(select(UserGroup.name))) == ["gone"]
        during = list(statements)
        statements.clear()
        # 離開之後照常過濾
        assert list(db.exec(select(UserGroup.name))) == []
    finally:
        event.remove(bind, "before_cursor_execute", record)

    assert during and all("trashed_at" not in sql for sql in during)
    assert any("trashed_at" in sql for sql in statements)


# ── 使用者群組 ───────────────────────────────────────────────────────────────


def _group(db: Session, admin: User, name: str = "資管三甲") -> UserGroup:
    return user_group_service.create_group(
        session=db, body=UserGroupIn(name=name), actor_id=admin.id
    )


def test_group_delete_goes_to_bin_and_restores_with_members(
    db: Session, admin: User, student: User
) -> None:
    group = _group(db, admin)
    db.add(UserGroupMember(group_id=group.id, user_id=student.id))
    db.commit()

    user_group_service.delete_group(session=db, group_id=group.id, actor_id=admin.id)

    assert db.exec(select(UserGroup)).all() == []
    listing = recycle_bin.list_items(session=db, viewer=admin)
    assert [(e.kind, e.name) for e in listing.entries] == [
        (TrashKind.user_group, "資管三甲")
    ]
    # 成員留著，還原後原樣回來
    assert db.exec(select(func.count()).select_from(UserGroupMember)).one() == 1

    recycle_bin.restore_item(
        session=db, viewer=admin, kind=TrashKind.user_group, item_id=str(group.id)
    )
    assert [g.name for g in db.exec(select(UserGroup))] == ["資管三甲"]
    assert recycle_bin.list_items(session=db, viewer=admin).entries == []
    assert _audit_actions(db)[-2:] == [
        AuditAction.recycle_bin_trash.value,
        AuditAction.recycle_bin_restore.value,
    ]


def test_group_restore_is_refused_when_the_name_was_taken(
    db: Session, admin: User
) -> None:
    group = _group(db, admin)
    user_group_service.delete_group(session=db, group_id=group.id, actor_id=admin.id)
    _group(db, admin)  # 同名的新群組：回收桶裡的不佔名稱

    with pytest.raises(ConflictError):
        recycle_bin.restore_item(
            session=db, viewer=admin, kind=TrashKind.user_group, item_id=str(group.id)
        )
    # 被拒絕時什麼都沒改：還在回收桶
    assert len(recycle_bin.list_items(session=db, viewer=admin).entries) == 1


def test_group_restore_losing_a_race_is_a_conflict_not_a_crash(
    db: Session, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    group = _group(db, admin)
    user_group_service.delete_group(session=db, group_id=group.id, actor_id=admin.id)
    _group(db, admin)
    # 兩個請求同時進來：預查都通過，最後由資料庫的唯一索引擋下其中一個
    monkeypatch.setattr(
        user_group_service, "ensure_restorable", lambda _session, _group: None
    )

    with pytest.raises(ConflictError):
        recycle_bin.restore_item(
            session=db, viewer=admin, kind=TrashKind.user_group, item_id=str(group.id)
        )
    db.expire_all()
    assert len(recycle_bin.list_items(session=db, viewer=admin).entries) == 1
    assert [g.name for g in db.exec(select(UserGroup))] == ["資管三甲"]


def test_group_purge_really_deletes(db: Session, admin: User, student: User) -> None:
    group = _group(db, admin)
    db.add(UserGroupMember(group_id=group.id, user_id=student.id))
    db.commit()
    user_group_service.delete_group(session=db, group_id=group.id, actor_id=admin.id)

    recycle_bin.purge_item(
        session=db, viewer=admin, kind=TrashKind.user_group, item_id=str(group.id)
    )

    assert db.exec(with_trashed(select(UserGroup))).all() == []
    actions = _audit_actions(db)
    assert AuditAction.user_group_delete.value in actions
    assert actions[-1] == AuditAction.recycle_bin_purge.value


# ── 誰看得到、誰動得了 ───────────────────────────────────────────────────────


def test_users_only_see_and_touch_what_they_deleted(
    db: Session, admin: User, teacher: User, student: User
) -> None:
    mine = _machine(db, student, 201)
    theirs = _machine(db, teacher, 202)
    for resource, actor in ((mine, student), (theirs, teacher)):
        machine_trash.move_to_trash(
            session=db,
            resource=resource,
            resource_info=_pve_info(resource.vmid, status="stopped"),
            actor_id=actor.id,
        )

    own = recycle_bin.list_items(session=db, viewer=student)
    assert [e.item_id for e in own.entries] == ["201"]
    assert own.can_see_all is False
    assert own.trashed_by == {}

    everything = recycle_bin.list_items(session=db, viewer=admin)
    assert {e.item_id for e in everything.entries} == {"201", "202"}
    assert everything.can_see_all is True
    assert everything.trashed_by[teacher.id] == ("王老師", "teacher@example.com")

    # 別人刪的：對他來說不存在
    with pytest.raises(NotFoundError):
        recycle_bin.restore_item(
            session=db, viewer=student, kind=TrashKind.resource, item_id="202"
        )
    # 管理員可以代為還原
    recycle_bin.restore_item(
        session=db, viewer=admin, kind=TrashKind.resource, item_id="202"
    )
    assert db.get(Resource, 202) is not None


def test_admin_only_kinds_are_hidden_from_everyone_else(
    db: Session, admin: User, student: User
) -> None:
    group = _group(db, admin)
    # 當時是管理員的人刪的；之後不是管理員了
    user_group_service.delete_group(session=db, group_id=group.id, actor_id=student.id)

    assert recycle_bin.list_items(session=db, viewer=student).entries == []
    with pytest.raises(NotFoundError):
        recycle_bin.restore_item(
            session=db, viewer=student, kind=TrashKind.user_group, item_id=str(group.id)
        )
    assert len(recycle_bin.list_items(session=db, viewer=admin).entries) == 1


def test_unknown_or_live_items_are_not_found(db: Session, admin: User) -> None:
    group = _group(db, admin)
    for item_id in (str(group.id), str(uuid.uuid4()), "not-a-uuid"):
        with pytest.raises(NotFoundError):
            recycle_bin.purge_item(
                session=db, viewer=admin, kind=TrashKind.user_group, item_id=item_id
            )
    assert db.get(UserGroup, group.id) is not None


# ── 機器 ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def pve(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """假的 PVE：一台 VMID 132 的機器，記下送出的電源動作與入列的刪除單。"""
    state: dict[str, Any] = {
        "machines": {132: _pve_info()},
        "power": [],
        "enqueued": [],
    }

    def find_resource(vmid: int, **_kw: Any) -> dict[str, Any]:
        if vmid not in state["machines"]:
            raise NotFoundError(f"Resource {vmid} not found")
        return state["machines"][vmid]

    def control(node: str, vmid: int, rtype: str, action: str, **_kw: Any) -> None:
        state["power"].append((vmid, action))

    monkeypatch.setattr(operations, "find_resource", find_resource)
    monkeypatch.setattr(operations, "control", control)
    monkeypatch.setattr(
        operations, "list_all_resources_by_vmid", lambda: dict(state["machines"])
    )
    monkeypatch.setattr(
        deletion_service,
        "enqueue_processing",
        lambda *, session, req: state["enqueued"].append(req.vmid),
    )
    return state


def _approved_request(db: Session, owner: User, vmid: int) -> VMRequest:
    request = VMRequest(
        user_id=owner.id,
        reason="lab",
        resource_type="vm",
        hostname="web-lab-01",
        password="test-password",
        status=VMRequestStatus.approved,
        provisioning_status=VMProvisioningStatus.completed,
        vmid=vmid,
        reviewed_at=NOW,
        created_at=NOW,
    )
    db.add(request)
    db.commit()
    return request


def test_deleting_a_machine_moves_it_to_the_bin(
    db: Session, student: User, pve: dict[str, Any]
) -> None:
    _machine(db, student)
    request = _approved_request(db, student, 132)

    result = deletion_service.request_deletion(session=db, user=student, vmid=132)

    assert result.trashed is True
    assert result.status == DeletionRequestStatus.completed
    # 沒有排進刪除佇列；機器留在 PVE 上，只送了關機
    assert db.exec(select(DeletionRequest)).all() == []
    assert pve["enqueued"] == []
    assert pve["power"] == [(132, "shutdown")]
    # 對平台其他功能不存在
    assert db.exec(select(Resource)).all() == []
    trashed = get_with_trashed(db, Resource, 132)
    assert trashed.trashed_by_id == student.id
    assert trashed.trash_snapshot["name"] == "web-lab-01"
    # 申請單標成已消耗，排程器不會再替它開機或重建
    db.refresh(request)
    assert request.provisioning_status == VMProvisioningStatus.failed
    assert request.resource_warning == RESOURCE_DELETED_BY_USER_MARKER

    entry = recycle_bin.list_items(session=db, viewer=student).entries[0]
    assert (entry.kind, entry.item_id, entry.name, entry.detail) == (
        TrashKind.resource,
        "132",
        "web-lab-01",
        "VMID 132",
    )
    assert entry.expires_at - entry.trashed_at == timedelta(days=RETENTION_DAYS)


def test_trashed_machine_is_off_limits_even_to_admins(
    db: Session, admin: User, student: User, pve: dict[str, Any]
) -> None:
    _machine(db, student)
    deletion_service.request_deletion(session=db, user=student, vmid=132)

    for check in (access.require_resource_ownership, access.require_resource_management):
        with pytest.raises(NotFoundError):
            check(session=db, user=admin, vmid=132)
    # 再刪一次也不會走到「PVE 有、平台沒登記」那條直接刪除的路
    with pytest.raises(NotFoundError):
        deletion_service.request_deletion(session=db, user=admin, vmid=132)
    assert pve["enqueued"] == []
    # 配額與「帳號還有機器」的判斷照樣算它
    with pytest.raises(BadRequestError):
        user_service.delete_user(session=db, user_id=student.id, current_user=admin)


def test_restoring_a_machine_brings_back_its_request(
    db: Session, student: User, pve: dict[str, Any]
) -> None:
    _machine(db, student)
    request = _approved_request(db, student, 132)
    deletion_service.request_deletion(session=db, user=student, vmid=132)

    recycle_bin.restore_item(
        session=db, viewer=student, kind=TrashKind.resource, item_id="132"
    )

    resource = db.get(Resource, 132)
    assert resource is not None
    assert resource.trashed_at is None
    assert resource.trash_snapshot is None
    db.refresh(request)
    assert request.provisioning_status == VMProvisioningStatus.completed
    assert request.resource_warning is None
    # 還原不會自動開機
    assert pve["power"] == [(132, "shutdown")]
    access.require_resource_ownership(session=db, user=student, vmid=132)


def test_purging_a_machine_queues_the_ordinary_deletion(
    db: Session, student: User, pve: dict[str, Any]
) -> None:
    _machine(db, student)
    deletion_service.request_deletion(session=db, user=student, vmid=132)

    recycle_bin.purge_item(
        session=db, viewer=student, kind=TrashKind.resource, item_id="132"
    )

    queued = db.exec(select(DeletionRequest)).one()
    assert (queued.vmid, queued.status, queued.force, queued.purge) == (
        132,
        DeletionRequestStatus.pending,
        True,
        True,
    )
    assert queued.user_id == student.id
    assert pve["enqueued"] == [132]
    # 移出回收桶：刪除失敗的話機器回到清單上，不會卡在看不到的地方
    assert db.get(Resource, 132) is not None
    assert recycle_bin.list_items(session=db, viewer=student).entries == []


def test_purging_a_machine_stays_in_bin_when_pve_cannot_answer(
    db: Session, student: User, pve: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.exceptions import ProxmoxError

    _machine(db, student)
    deletion_service.request_deletion(session=db, user=student, vmid=132)

    def unavailable(vmid: int, **_kw: Any) -> dict[str, Any]:
        raise ProxmoxError("PVE unreachable")

    monkeypatch.setattr(operations, "find_resource", unavailable)
    with pytest.raises(ProxmoxError):
        recycle_bin.purge_item(
            session=db, viewer=student, kind=TrashKind.resource, item_id="132"
        )
    assert db.exec(select(DeletionRequest)).all() == []
    assert len(recycle_bin.list_items(session=db, viewer=student).entries) == 1


def test_batch_delete_uses_the_same_entry_point(
    db: Session, student: User, pve: dict[str, Any]
) -> None:
    _machine(db, student)

    response = resource_service.batch_action(
        session=db, vmids=[132], action="delete", user=student
    )

    assert [item.success for item in response.results] == [True]
    assert get_with_trashed(db, Resource, 132).trashed_at is not None
    assert pve["enqueued"] == []


def test_trashed_machines_are_kept_stopped(
    db: Session,
    engine,
    student: User,
    pve: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(machine_trash, "engine", engine)
    resource = _machine(db, student)
    deletion_service.request_deletion(session=db, user=student, vmid=132)
    pve["power"].clear()

    # 剛進回收桶：一般關機還在進行，不強制停止
    machine_trash.keep_trashed_machines_stopped()
    assert pve["power"] == []

    resource = get_with_trashed(db, Resource, 132)
    _backdate(db, resource, days=1)
    machine_trash.keep_trashed_machines_stopped()
    assert pve["power"] == [(132, "stop")]

    # 已經停了就不再碰
    pve["power"].clear()
    pve["machines"][132]["status"] = "stopped"
    machine_trash.keep_trashed_machines_stopped()
    assert pve["power"] == []


def test_admin_machine_list_leaves_out_trashed_vmids(
    db: Session, student: User
) -> None:
    from app.repositories import resource as resource_repo

    _machine(db, student, 301)
    _machine(db, student, 302, trashed_at=NOW, trashed_by_id=student.id)

    assert resource_repo.trashed_vmids(session=db) == {302}
    assert resource_repo.is_resource_trashed(session=db, vmid=302) is True
    assert resource_repo.is_resource_trashed(session=db, vmid=301) is False
    # 回收桶裡的機器資料列還在：稽核紀錄照樣連得到它
    assert resource_repo.linked_resource_vmid(db, 302) == 302
    assert [
        r.vmid
        for r in resource_repo.get_resources_by_user(session=db, user_id=student.id)
    ] == [301]
    assert {
        r.vmid
        for r in resource_repo.get_resources_by_user(
            session=db, user_id=student.id, include_trashed=True
        )
    } == {301, 302}


def test_class_reclaim_also_deletes_machines_in_the_bin(
    db: Session, teacher: User, student: User, pve: dict[str, Any]
) -> None:
    item = TeachingClass(
        name="Linux A",
        code="linux-a",
        term="115-1",
        owner_id=teacher.id,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
    )
    db.add(item)
    db.commit()
    resource = _machine(db, student, teaching_class_id=item.id)
    machine_trash.move_to_trash(
        session=db,
        resource=resource,
        resource_info=_pve_info(status="stopped"),
        actor_id=teacher.id,
    )

    result = class_lifecycle_service.queue_reclaim(
        session=db, item=item, requested_by=teacher.id, force=True
    )

    assert result["queued_vmids"] == [132]
    assert db.exec(select(DeletionRequest)).one().vmid == 132
    # 機器還沒真的刪掉之前，班級不算回收完
    assert item.resources_reclaimed_at is None


# ── 範本 ─────────────────────────────────────────────────────────────────────


def _template(db: Session, owner: User, pve_vmid: int = 9000) -> VMTemplate:
    template = VMTemplate(
        pve_vmid=pve_vmid,
        name="Ubuntu 24.04 基礎",
        owner_id=owner.id,
        node="pve1",
        resource_type="qemu",
        status=VMTemplateStatus.ready,
    )
    db.add(template)
    db.commit()
    return template


def test_template_delete_goes_to_bin_but_stays_a_template_on_pve(
    db: Session, engine, teacher: User
) -> None:
    template = _template(db, teacher)

    template_id, teacher_id = template.id, teacher.id
    template_service.delete_template(
        session=db, user=teacher, template_id=template_id
    )
    _next_request(db)
    teacher = db.get(User, teacher_id)

    assert db.exec(select(VMTemplate)).all() == []
    with pytest.raises(NotFoundError):
        template_service.get_or_404(db, template_id)
    # 母機還在 PVE 上：仍要被認成範本，否則會被當成一般機器列出來
    assert _platform_template_vmids(db_engine=engine) == {9000}
    entry = recycle_bin.list_items(session=db, viewer=teacher).entries[0]
    assert (entry.kind, entry.name, entry.detail) == (
        TrashKind.template,
        "Ubuntu 24.04 基礎",
        "VMID 9000",
    )

    recycle_bin.restore_item(
        session=db, viewer=teacher, kind=TrashKind.template, item_id=str(template_id)
    )
    _next_request(db)
    restored = template_service.get_or_404(db, template_id)
    assert restored.status == VMTemplateStatus.ready


def test_template_delete_is_still_blocked_by_clones_in_the_bin(
    db: Session, teacher: User, student: User
) -> None:
    template = _template(db, teacher)
    _machine(db, student, 150, template_id=9000, trashed_at=NOW, trashed_by_id=student.id)

    with pytest.raises(ConflictError):
        template_service.delete_template(
            session=db, user=teacher, template_id=template.id
        )


def test_template_purge_queues_the_pve_delete(
    db: Session, teacher: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(db, teacher)
    template_service.delete_template(
        session=db, user=teacher, template_id=template.id
    )
    queued: list[dict[str, Any]] = []
    monkeypatch.setattr(
        template_service,
        "enqueue_task_sync",
        lambda **kw: queued.append(kw) or SimpleNamespace(id=uuid.uuid4()),
    )

    recycle_bin.purge_item(
        session=db, viewer=teacher, kind=TrashKind.template, item_id=str(template.id)
    )

    assert queued[0]["task_type"] == template_service.TASK_DELETE
    assert queued[0]["payload"]["pve_vmid"] == 9000
    assert queued[0]["user_id"] == teacher.id
    # 移出回收桶，由刪除工作標成 deleted；失敗時帶著錯誤訊息留在範本清單
    assert db.get(VMTemplate, template.id).trashed_at is None


def test_template_attachment_round_trip(
    db: Session, teacher: User, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(template_files, "ATTACHMENT_DIR", tmp_path)
    template = _template(db, teacher)
    attachment = template_service.add_attachment(
        session=db,
        user=teacher,
        template_id=template.id,
        filename="manual.pdf",
        content_type="application/pdf",
        data=b"%PDF",
    )
    blob = tmp_path / str(template.id) / str(attachment.id)

    template_service.remove_attachment(
        session=db, user=teacher, template_id=template.id, attachment_id=attachment.id
    )
    assert template_service.list_attachments(
        session=db, user=teacher, template_id=template.id
    ) == []
    assert blob.is_file()  # 檔案留著，才還原得回來
    entry = recycle_bin.list_items(session=db, viewer=teacher).entries[0]
    assert (entry.kind, entry.name, entry.detail) == (
        TrashKind.template_attachment,
        "manual.pdf",
        "Ubuntu 24.04 基礎",
    )

    recycle_bin.restore_item(
        session=db,
        viewer=teacher,
        kind=TrashKind.template_attachment,
        item_id=str(attachment.id),
    )
    assert len(
        template_service.list_attachments(
            session=db, user=teacher, template_id=template.id
        )
    ) == 1

    template_service.remove_attachment(
        session=db, user=teacher, template_id=template.id, attachment_id=attachment.id
    )
    recycle_bin.purge_item(
        session=db,
        viewer=teacher,
        kind=TrashKind.template_attachment,
        item_id=str(attachment.id),
    )
    assert db.exec(with_trashed(select(TemplateAttachment))).all() == []
    assert not blob.exists()


# ── 備份 ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def backups(monkeypatch: pytest.MonkeyPatch, pve: dict[str, Any]) -> dict[str, Any]:
    """假的備份儲存：兩份屬於 VMID 132 的 SkyLab 備份。"""
    token = backup_service._owner_token(NOW)
    state: dict[str, Any] = {
        "items": [
            {
                "volid": f"nfs:backup/vzdump-qemu-132-{name}.vma.zst",
                "ctime": 1_780_000_000 + index,
                "size": 1024,
                "notes": backup_service.build_notes(token, note),
            }
            for index, (name, note) in enumerate(
                [("old", "改設定前"), ("new", None)]
            )
        ],
        "deleted": [],
    }
    monkeypatch.setattr(backup_service, "_require_storage", lambda _node: "nfs")
    monkeypatch.setattr(
        operations, "list_backups", lambda _node, _storage, _vmid: list(state["items"])
    )

    def delete_backup(_node: str, _storage: str, volid: str) -> None:
        state["deleted"].append(volid)
        state["items"] = [b for b in state["items"] if b["volid"] != volid]

    monkeypatch.setattr(operations, "delete_backup", delete_backup)
    return state


def test_backup_delete_goes_to_bin_and_is_hidden_from_restore(
    db: Session, student: User, backups: dict[str, Any]
) -> None:
    _machine(db, student)
    volid = backups["items"][0]["volid"]

    backup_service.delete_backup(
        session=db, vmid=132, resource_info=_pve_info(), user=student, volid=volid
    )

    assert backups["deleted"] == []  # 檔案還在 PVE 上
    listed = backup_service.list_backups(
        session=db, vmid=132, resource_info=_pve_info()
    )
    assert [b["volid"] for b in listed] == [backups["items"][1]["volid"]]
    # 在回收桶裡的備份不能拿來還原機器，也不能再刪一次
    for call in (backup_service.start_restore, backup_service.delete_backup):
        kwargs: dict[str, Any] = dict(
            vmid=132, resource_info=_pve_info(), user=student, volid=volid
        )
        with pytest.raises(NotFoundError):
            if call is backup_service.start_restore:
                call(db, **kwargs)
            else:
                call(session=db, **kwargs)

    entry = recycle_bin.list_items(session=db, viewer=student).entries[0]
    assert (entry.kind, entry.name) == (TrashKind.backup, "改設定前")
    assert entry.detail == "VMID 132 · vzdump-qemu-132-old.vma.zst"

    recycle_bin.restore_item(
        session=db, viewer=student, kind=TrashKind.backup, item_id=entry.item_id
    )
    assert len(
        backup_service.list_backups(session=db, vmid=132, resource_info=_pve_info())
    ) == 2
    assert db.exec(select(TrashedBackup)).all() == []


def test_backup_purge_deletes_the_file(
    db: Session, student: User, backups: dict[str, Any]
) -> None:
    _machine(db, student)
    volid = backups["items"][1]["volid"]
    backup_service.delete_backup(
        session=db, vmid=132, resource_info=_pve_info(), user=student, volid=volid
    )
    entry = recycle_bin.list_items(session=db, viewer=student).entries[0]
    assert entry.name == "vzdump-qemu-132-new.vma.zst"

    recycle_bin.purge_item(
        session=db, viewer=student, kind=TrashKind.backup, item_id=entry.item_id
    )

    assert backups["deleted"] == [volid]
    assert db.exec(select(TrashedBackup)).all() == []
    assert AuditAction.backup_delete.value in _audit_actions(db)


def test_backups_in_the_bin_still_count_towards_the_limit(
    db: Session, student: User, backups: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _machine(db, student)
    monkeypatch.setattr(backup_service, "_max_count", lambda _session, _user: 2)
    backup_service.delete_backup(
        session=db,
        vmid=132,
        resource_info=_pve_info(),
        user=student,
        volid=backups["items"][0]["volid"],
    )

    with pytest.raises(ConflictError) as excinfo:
        backup_service.start_backup(
            db, vmid=132, resource_info=_pve_info(), user=student, description=None
        )
    # 訊息要說出有幾份在回收桶，使用者才知道去哪裡清
    assert "1" in str(excinfo.value)


# ── 使用者帳號 ───────────────────────────────────────────────────────────────


def test_deleted_account_can_be_restored_by_an_admin(
    db: Session, admin: User, student: User
) -> None:
    user_service.delete_user(session=db, user_id=student.id, current_user=admin)
    db.refresh(student)
    assert (student.is_active, student.deleted_at is not None) == (False, True)

    entry = recycle_bin.list_items(session=db, viewer=admin).entries[0]
    assert (entry.kind, entry.name) == (TrashKind.user, "student@example.com")

    recycle_bin.restore_item(
        session=db, viewer=admin, kind=TrashKind.user, item_id=str(student.id)
    )
    db.refresh(student)
    assert (student.is_active, student.deleted_at, student.trashed_at) == (
        True,
        None,
        None,
    )


def test_restoring_an_account_does_not_reactivate_a_suspended_one(
    db: Session, admin: User
) -> None:
    suspended = _user(db, "suspended@example.com", is_active=False)
    user_service.delete_user(session=db, user_id=suspended.id, current_user=admin)

    recycle_bin.restore_item(
        session=db, viewer=admin, kind=TrashKind.user, item_id=str(suspended.id)
    )
    db.refresh(suspended)
    assert (suspended.is_active, suspended.deleted_at) == (False, None)


def test_purging_an_account_only_ends_the_restore_window(
    db: Session, admin: User, student: User
) -> None:
    user_service.delete_user(session=db, user_id=student.id, current_user=admin)

    recycle_bin.purge_item(
        session=db, viewer=admin, kind=TrashKind.user, item_id=str(student.id)
    )

    db.refresh(student)
    # 資料列與 deleted_at 留著：稽核紀錄與 AI 用量還要對得到人
    assert student.deleted_at is not None
    assert student.trashed_at is None
    assert recycle_bin.list_items(session=db, viewer=admin).entries == []
    with pytest.raises(NotFoundError):
        recycle_bin.restore_item(
            session=db, viewer=admin, kind=TrashKind.user, item_id=str(student.id)
        )


# ── 意見回饋、教材、環境文件 ─────────────────────────────────────────────────


def test_feedback_round_trip(db: Session, admin: User, student: User) -> None:
    feedback = UserFeedback(
        user_id=student.id,
        category="bug",
        content="按鈕按了沒反應 " * 10,
        created_at=NOW,
    )
    db.add(feedback)
    db.commit()

    feedback_service.delete(session=db, feedback_id=feedback.id, actor_id=admin.id)
    assert db.exec(select(UserFeedback)).all() == []
    entry = recycle_bin.list_items(session=db, viewer=admin).entries[0]
    assert entry.kind == TrashKind.feedback
    assert entry.name.endswith("…") and len(entry.name) == 61
    assert entry.detail == "student@example.com"

    recycle_bin.restore_item(
        session=db, viewer=admin, kind=TrashKind.feedback, item_id=str(feedback.id)
    )
    assert len(db.exec(select(UserFeedback)).all()) == 1

    feedback_service.delete(session=db, feedback_id=feedback.id, actor_id=admin.id)
    recycle_bin.purge_item(
        session=db, viewer=admin, kind=TrashKind.feedback, item_id=str(feedback.id)
    )
    assert db.exec(with_trashed(select(UserFeedback))).all() == []


def _class_with_week(db: Session, teacher: User) -> tuple[TeachingClass, TeachingClassWeek]:
    item = TeachingClass(
        name="Linux A",
        code="linux-a",
        term="115-1",
        owner_id=teacher.id,
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
    )
    db.add(item)
    db.commit()
    slot = TeachingClassScheduleSlot(
        class_id=item.id, weekday=1, start_time=time(9, 0), end_time=time(12, 0)
    )
    db.add(slot)
    db.commit()
    week = TeachingClassWeek(
        class_id=item.id,
        slot_id=slot.id,
        week_number=3,
        session_date=date(2026, 9, 15),
    )
    db.add(week)
    db.commit()
    return item, week


def test_class_material_round_trip(
    db: Session, teacher: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed: list[str | None] = []
    monkeypatch.setattr(
        class_lifecycle_service, "remove_task_file_blob", removed.append
    )
    _item, week = _class_with_week(db, teacher)
    task_file = TeachingClassTaskFile(
        week_id=week.id, filename="week3-講義.pdf", storage_key="abc.task"
    )
    db.add(task_file)
    db.commit()

    class_lifecycle_service.trash_task_file(db, task_file, actor_id=teacher.id)
    db.commit()

    assert db.exec(select(TeachingClassTaskFile)).all() == []
    assert removed == []  # 檔案留在磁碟上
    entry = recycle_bin.list_items(session=db, viewer=teacher).entries[0]
    assert (entry.kind, entry.name, entry.detail) == (
        TrashKind.class_week_file,
        "week3-講義.pdf",
        "Linux A · 2026-09-15",
    )

    recycle_bin.purge_item(
        session=db,
        viewer=teacher,
        kind=TrashKind.class_week_file,
        item_id=str(task_file.id),
    )
    assert db.exec(with_trashed(select(TeachingClassTaskFile))).all() == []
    assert removed == ["abc.task"]


def test_week_holding_trashed_material_still_counts_as_having_content(
    db: Session, teacher: User
) -> None:
    _item, week = _class_with_week(db, teacher)
    db.add(
        TeachingClassTaskFile(
            week_id=week.id,
            filename="a.pdf",
            storage_key="a.task",
            trashed_at=NOW,
            trashed_by_id=teacher.id,
        )
    )
    db.commit()

    weeks_with_content = class_lifecycle_service._weeks_with_content
    assert weeks_with_content(db, [week]) == []
    # 課次被刪掉時教材紀錄會跟著外鍵消失、磁碟上的檔案沒人收：要先去回收桶處理
    assert weeks_with_content(db, [week], include_trashed=True) == [week]


def test_environment_file_round_trip(
    db: Session, teacher: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    removed: list[str] = []
    monkeypatch.setattr(environment_service, "remove_file_blob", removed.append)
    # 這裡只看文件進出回收桶；回傳給前端的版本內容不在這支測試的範圍
    monkeypatch.setattr(environment_service, "latest_version", lambda *_a: None)
    monkeypatch.setattr(environment_service, "serialize_version", lambda *_a: {})
    monkeypatch.setattr(
        environment_service, "environment_references", lambda *_a: []
    )
    environment = CourseEnvironment(owner_id=teacher.id, name="n8n 實作")
    db.add(environment)
    db.commit()
    item = CourseEnvironmentFile(
        environment_id=environment.id, filename="lab.md", storage_key="lab.blob"
    )
    db.add(item)
    db.commit()

    environment_service.delete_file(db, environment, item, actor_id=teacher.id)
    assert db.exec(select(CourseEnvironmentFile)).all() == []
    assert removed == []
    entry = recycle_bin.list_items(session=db, viewer=teacher).entries[0]
    assert (entry.kind, entry.name, entry.detail) == (
        TrashKind.course_environment_file,
        "lab.md",
        "n8n 實作",
    )

    recycle_bin.restore_item(
        session=db,
        viewer=teacher,
        kind=TrashKind.course_environment_file,
        item_id=str(item.id),
    )
    assert len(db.exec(select(CourseEnvironmentFile)).all()) == 1

    # 環境整個刪掉再永久刪除：連同還在回收桶裡的文件一起清，磁碟上不留檔案
    environment_service.delete_file(db, environment, item, actor_id=teacher.id)
    environment_service.delete_environment(db, environment, actor_id=teacher.id)
    assert db.exec(select(CourseEnvironment)).all() == []
    recycle_bin.purge_item(
        session=db,
        viewer=teacher,
        kind=TrashKind.course_environment,
        item_id=str(environment.id),
    )
    assert db.exec(with_trashed(select(CourseEnvironment))).all() == []
    assert removed == ["lab.blob"]


# ── 到期清除 ─────────────────────────────────────────────────────────────────


def test_expired_items_are_purged_and_recent_ones_kept(
    db: Session, engine, admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recycle_bin, "engine", engine)
    old = _group(db, admin, "舊群組")
    recent = _group(db, admin, "新群組")
    for group in (old, recent):
        user_group_service.delete_group(
            session=db, group_id=group.id, actor_id=admin.id
        )
    _backdate(db, get_with_trashed(db, UserGroup, old.id), days=RETENTION_DAYS + 1)
    _backdate(db, get_with_trashed(db, UserGroup, recent.id), days=RETENTION_DAYS - 1)

    assert recycle_bin.purge_expired() == 1

    db.expire_all()
    remaining = db.exec(with_trashed(select(UserGroup))).all()
    assert [g.name for g in remaining] == ["新群組"]
    last = db.exec(select(AuditLog).order_by(col(AuditLog.created_at).desc())).first()
    assert last.action == AuditAction.recycle_bin_purge.value
    assert last.user_id is None  # 系統清的


def test_one_item_failing_to_purge_does_not_block_the_rest(
    db: Session, engine, admin: User, student: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recycle_bin, "engine", engine)
    stuck = _group(db, admin, "卡住的")
    fine = _group(db, admin, "正常的")
    for group in (stuck, fine):
        user_group_service.delete_group(
            session=db, group_id=group.id, actor_id=admin.id
        )
        _backdate(db, get_with_trashed(db, UserGroup, group.id), days=40)

    real_purge = user_group_service.purge_group

    def flaky(*, session: Session, group: UserGroup, actor_id: uuid.UUID | None) -> None:
        if group.id == stuck.id:
            raise RuntimeError("boom")
        real_purge(session=session, group=group, actor_id=actor_id)

    monkeypatch.setattr(user_group_service, "purge_group", flaky)

    assert recycle_bin.purge_expired() == 1
    db.expire_all()
    assert [g.name for g in db.exec(with_trashed(select(UserGroup)))] == ["卡住的"]


def test_expired_account_just_leaves_the_bin(
    db: Session, engine, admin: User, student: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recycle_bin, "engine", engine)
    user_service.delete_user(session=db, user_id=student.id, current_user=admin)
    db.refresh(student)
    _backdate(db, student, days=RETENTION_DAYS + 1)

    assert recycle_bin.purge_expired() == 1
    db.refresh(student)
    assert student.trashed_at is None
    assert student.deleted_at is not None


def test_sweep_is_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    monkeypatch.setattr(recycle_bin, "purge_expired", lambda: calls.append(1) or 0)
    monkeypatch.setattr(recycle_bin, "_last_sweep_at", None)

    recycle_bin.purge_expired_task()
    recycle_bin.purge_expired_task()

    assert calls == [1]


# ── 回收桶裡的東西不能從別的入口被用到 ───────────────────────────────────────
#
# 這些路徑不經資料列（管理員放行、分享、直接列 PVE、拿別張表上的 VMID），
# 自動過濾幫不上忙，各自擋。


def _trashed_template(db: Session, owner: User, pve_vmid: int = 9000) -> VMTemplate:
    template = _template(db, owner, pve_vmid)
    template.trashed_at = NOW
    template.trashed_by_id = owner.id
    db.add(template)
    db.commit()
    return template


def test_trashed_template_is_neither_listed_nor_found_as_a_clone_source(
    db: Session, engine, teacher: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    _trashed_template(db, teacher, 9000)
    _template(db, teacher, 9001)
    assert _trashed_template_vmids(db_engine=engine) == {9000}

    guests = [
        {"vmid": 9000, "name": "centos7", "template": 0},
        {"vmid": 9001, "name": "ubuntu", "template": 0},
    ]
    monkeypatch.setattr(operations, "_pool_vms", lambda **_: guests)
    monkeypatch.setattr(
        operations, "platform_template_vmids", lambda **_: {9000, 9001}
    )
    monkeypatch.setattr(operations, "trashed_template_vmids", lambda **_: {9000})

    assert [vm["vmid"] for vm in operations.get_vm_templates()] == [9001]
    assert operations.find_vm_template(9001)["vmid"] == 9001
    with pytest.raises(NotFoundError):
        operations.find_vm_template(9000)


def test_trashed_template_is_not_mistaken_for_an_unregistered_base_image(
    db: Session, teacher: User, student: User
) -> None:
    _trashed_template(db, teacher, 9000)

    # 仍算已註冊：不會出現在「未註冊的基礎映像」那一邊
    assert 9000 in vm_template_repo.registered_pve_vmids(session=db)
    with pytest.raises(BadRequestError):
        vm_request_service._validate_template_source(
            session=db, template_vmid=9000, user=student, resource_type="vm"
        )
    # 平台真的沒登記的 VMID 才是基礎映像
    assert (
        vm_request_service._validate_template_source(
            session=db, template_vmid=9555, user=student, resource_type="vm"
        )
        is None
    )


def test_template_named_by_a_custom_source_node_cannot_be_deleted(
    db: Session, teacher: User
) -> None:
    template = _template(db, teacher, 9000)
    environment = CourseEnvironment(owner_id=teacher.id, name="防火牆實作")
    db.add(environment)
    db.commit()
    version = CourseEnvironmentVersion(
        environment_id=environment.id, version=1, created_at=NOW
    )
    db.add(version)
    db.commit()
    db.add(
        CourseEnvironmentNode(
            version_id=version.id,
            node_key="fw",
            source_type="custom",
            custom_image_ref="9000",
            name="fw",
            role="firewall",
            resource_type="qemu",
            cpu=1,
            memory_mb=512,
            disk_gb=8,
        )
    )
    db.commit()

    assert template_service._environments_referencing(db, template) == ["防火牆實作"]
    with pytest.raises(ConflictError):
        template_service.delete_template(
            session=db, user=teacher, template_id=template.id
        )
    db.refresh(template)
    assert template.trashed_at is None


def test_shared_user_cannot_use_a_machine_in_the_bin(
    db: Session, student: User, pve: dict[str, Any]
) -> None:
    friend = _user(db, "friend@example.com")
    resource = _machine(db, student)
    share_repo.create_share(
        session=db,
        vmid=132,
        user_id=friend.id,
        granted_by=student.id,
        permission="control",
    )
    access.require_resource_use(session=db, user=friend, vmid=132)

    machine_trash.move_to_trash(
        session=db, resource=resource, resource_info=_pve_info(), actor_id=student.id
    )
    friend_id = friend.id
    _next_request(db)

    # 分享紀錄還在，但機器在回收桶裡：被分享的人也不能開關機、開主控台
    with pytest.raises(NotFoundError):
        access.require_resource_use(session=db, user=db.get(User, friend_id), vmid=132)


def test_spec_change_waits_until_the_machine_is_restored(
    db: Session,
    admin: User,
    student: User,
    pve: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = _machine(db, student)
    request = SpecChangeRequest(
        vmid=132,
        resource_vmid=132,
        user_id=student.id,
        change_type=SpecChangeType.cpu,
        reason="編譯太慢",
        requested_cpu=4,
        created_at=NOW,
    )
    db.add(request)
    db.commit()
    request_id = request.id
    machine_trash.move_to_trash(
        session=db, resource=resource, resource_info=_pve_info(), actor_id=student.id
    )
    monkeypatch.setattr(
        spec_change_service.pending_capacity, "lock_allocation", lambda _session: None
    )

    # 管理員不看資料列就放行，也不能替回收桶裡的機器送申請
    with pytest.raises(NotFoundError):
        spec_change_service._check_ownership_and_get_info(
            session=db, user=admin, vmid=132
        )
    with pytest.raises(BadRequestError):
        spec_change_service.review(
            session=db,
            request_id=request_id,
            review_data=SpecChangeRequestReview(
                status=SpecChangeRequestStatus.approved
            ),
            reviewer=admin,
        )
    db.rollback()
    # 申請留著、仍是待審：還原之後照樣能審
    assert (
        db.get(SpecChangeRequest, request_id).status is SpecChangeRequestStatus.pending
    )


def test_class_is_not_marked_reclaimed_while_a_machine_sits_in_the_bin(
    db: Session, teacher: User, student: User
) -> None:
    item, _week = _class_with_week(db, teacher)
    _machine(
        db,
        student,
        140,
        teaching_class_id=item.id,
        trashed_at=NOW,
        trashed_by_id=teacher.id,
    )

    resource_service._mark_class_reclaimed_if_empty(
        session=db, teaching_class_id=item.id
    )

    db.refresh(item)
    assert item.resources_reclaimed_at is None


def test_admin_cannot_manage_the_firewall_of_a_machine_in_the_bin(
    db: Session, admin: User, student: User
) -> None:
    _machine(db, student, 132, trashed_at=NOW, trashed_by_id=student.id)
    nodes = [
        SimpleNamespace(vmid=132, can_manage=None),
        # 平台沒登記、只在 PVE 上的機器：管理員照舊能管
        SimpleNamespace(vmid=777, can_manage=None),
    ]

    firewall_service._mark_manageable_nodes(nodes, db, admin)

    assert [node.can_manage for node in nodes] == [False, True]


def test_ending_a_practice_also_counts_its_machine_in_the_bin(
    db: Session, admin: User, student: User
) -> None:
    request = _approved_request(db, student, 132)
    practice = QuickPracticeSession(
        user_id=student.id,
        environment_version_id=uuid.uuid4(),
        created_at=NOW,
        expires_at=NOW + timedelta(hours=2),
    )
    db.add(practice)
    db.commit()
    db.add(
        QuickPracticeSessionMachine(
            session_id=practice.id, vm_request_id=request.id, node_key="web"
        )
    )
    db.commit()
    _machine(
        db, student, 132, request_id=request.id, trashed_at=NOW, trashed_by_id=admin.id
    )
    practice_id = practice.id
    _next_request(db)

    assert quick_practice._resources_for_session(db, practice_id=practice_id) == []
    # 回收練習時要連回收桶裡的一起收，不然它還佔著 PVE 與 IP
    assert [
        row.vmid
        for row in quick_practice._resources_for_session(
            db, practice_id=practice_id, include_trashed=True
        )
    ] == [132]


def test_avatar_survives_the_bin_and_is_removed_with_the_account(
    db: Session,
    admin: User,
    student: User,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(avatar_service, "AVATAR_DIR", tmp_path)
    avatar = tmp_path / f"{student.id}.png"
    avatar.write_bytes(b"png")

    user_service.delete_user(session=db, user_id=student.id, current_user=admin)
    # 還原之後頭像要拿得回來，所以這時還不能刪
    assert avatar.exists()

    recycle_bin.purge_item(
        session=db, viewer=admin, kind=TrashKind.user, item_id=str(student.id)
    )
    assert not avatar.exists()


# ── 班級與快速練習的機器不能單台刪除 ─────────────────────────────────────────


def test_class_machine_cannot_be_deleted_on_its_own(
    db: Session, admin: User, teacher: User, student: User, pve: dict[str, Any]
) -> None:
    """介面本來就不給刪；直接呼叫 API 也一樣。

    學生本來就沒有班級機器的管理權；有管理權的老師與管理員也不能單台刪。
    """
    item, _week = _class_with_week(db, teacher)
    _machine(
        db,
        student,
        teaching_class_id=item.id,
        allocation_scope="teaching_class",
    )

    admin_id = admin.id
    with pytest.raises(PermissionDeniedError):
        deletion_service.request_deletion(session=db, user=student, vmid=132)
    for user in (teacher, admin):
        with pytest.raises(ConflictError):
            deletion_service.request_deletion(session=db, user=user, vmid=132)

    _next_request(db)
    assert db.get(Resource, 132) is not None
    assert pve["power"] == []
    assert (
        recycle_bin.list_items(session=db, viewer=db.get(User, admin_id)).entries == []
    )


def test_practice_machine_cannot_be_deleted_while_the_practice_is_live(
    db: Session, student: User, pve: dict[str, Any]
) -> None:
    request = _approved_request(db, student, 132)
    practice = QuickPracticeSession(
        user_id=student.id,
        environment_version_id=uuid.uuid4(),
        created_at=NOW,
        expires_at=NOW + timedelta(hours=2),
        status="ready",
    )
    db.add(practice)
    db.commit()
    db.add(
        QuickPracticeSessionMachine(
            session_id=practice.id, vm_request_id=request.id, node_key="web"
        )
    )
    db.commit()
    _machine(db, student, request_id=request.id)

    with pytest.raises(ConflictError):
        deletion_service.request_deletion(session=db, user=student, vmid=132)
    assert db.get(Resource, 132).trashed_at is None

    # 練習已經回收完卻留下來的機器，介面會當成一般機器列出來：要能單獨刪掉
    practice.status = "reclaimed"
    db.add(practice)
    db.commit()
    result = deletion_service.request_deletion(session=db, user=student, vmid=132)
    assert result.trashed is True
