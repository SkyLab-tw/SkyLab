"""資源回收桶：使用者刪除的東西先保留 30 天，可還原，到期自動永久刪除。

涵蓋三層：
- 機制：回收桶裡的資料列對一般查詢隱形（``app.models.trash``）。
- 各功能：刪除變成移入回收桶、還原、永久刪除（機器、範本、備份、帳號、群組、
  回饋、教材、環境文件）。
- 回收桶服務：誰看得到哪些、誰動得了、到期清除。
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, col, create_engine, func, select

import app.models  # noqa: F401  (create_all 要看得到全部的表)
from app.api.deps import get_current_user, get_db
from app.api.routes import recycle_bin as recycle_bin_routes
from app.core.i18n import t
from app.domain.resource_markers import RESOURCE_DELETED_BY_USER_MARKER
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from app.infrastructure.proxmox import operations
from app.models import (
    AIAPIRequest,
    AIAPIRequestStatus,
    AuditAction,
    AuditLog,
    CourseEnvironment,
    CourseEnvironmentFile,
    CourseEnvironmentNode,
    CourseEnvironmentVersion,
    DeletionRequest,
    DeletionRequestStatus,
    GovernanceConfig,
    MiningIncidentStatus,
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
from app.services.governance import lifecycle_service
from app.services.network import firewall_service
from app.services.recycle_bin import service as recycle_bin
from app.services.recycle_bin.core import RETENTION_DAYS, TrashKind, aware
from app.services.recycle_bin.handlers import HANDLERS
from app.services.recycle_bin.handlers.machines import MachineHandler
from app.services.resource import (
    access,
    backup_service,
    deletion_service,
    expiry_service,
    machine_trash,
    resource_service,
)
from app.services.security import mining_guard
from app.services.system import feedback_service
from app.services.teaching import class_lifecycle_service
from app.services.template import template_files, template_service
from app.services.user import avatar_service, user_group_service, user_service
from app.services.vm import spec_change_service, vm_request_service

# conftest 的 autouse fixture 會把這支換成空集合；要測它本人就得先留一份
_platform_template_vmids = operations.platform_template_vmids
_platform_template_nodes = operations._platform_template_nodes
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
        operations,
        "list_all_resources_by_vmid_with_unreachable",
        lambda **_kw: (dict(state["machines"]), []),
    )
    monkeypatch.setattr(
        operations,
        "get_status",
        lambda node, vmid, rtype, **_kw: {
            "status": state["machines"][vmid]["status"]
        },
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


def test_restore_aborts_when_machine_left_the_bin_before_the_locked_recheck(
    db: Session,
    engine,
    student: User,
    pve: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 還原預查通過之後、鎖住重讀之前，永久刪除流程已把 trashed_at
    # 清成 NULL 並 commit：還原不能照舊執行（會把已排刪除的機器寫回
    # 可見狀態、還原申請單）。讀設定這一步模擬那個 commit 之後的空窗。
    _machine(db, student)
    deletion_service.request_deletion(session=db, user=student, vmid=132)
    student_id = student.id
    _next_request(db)

    def _config_after_purge(*, session: Session) -> Any:
        with Session(engine) as other:
            row = get_with_trashed(other, Resource, 132)
            assert row is not None
            row.trashed_at = None
            other.add(row)
            other.commit()
        return SimpleNamespace(
            ttl_enabled=False, expiry_warn_days=3, expiry_grace_delete_days=7
        )

    monkeypatch.setattr(
        machine_trash.governance_repo, "get_governance_config", _config_after_purge
    )
    with pytest.raises(NotFoundError):
        MachineHandler().restore(db, "132", actor_id=student_id)

    db.expire_all()
    row = get_with_trashed(db, Resource, 132)
    assert row is not None
    # restore_machine 沒跑：快照還在，不會把已移出回收桶的機器寫回來
    assert row.trash_snapshot is not None


@pytest.fixture
def ttl(
    db: Session, engine, pve: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """真的 TTL 排程接到測試資料庫；``tick(after=...)`` 模擬還原後過一段時間的那一輪。"""
    state: dict[str, Any] = {"emails": []}
    monkeypatch.setattr(lifecycle_service, "engine", engine)
    monkeypatch.setattr(
        lifecycle_service, "send_email", lambda **kw: state["emails"].append(kw)
    )

    def tick(*, after: timedelta = timedelta(minutes=1)) -> int:
        now = datetime.now(timezone.utc) + after
        monkeypatch.setattr(lifecycle_service, "_utc_now", lambda: now)
        db.commit()
        actions = lifecycle_service.process_ttl_lifecycle()
        db.expire_all()
        return actions

    state["tick"] = tick
    return state


def _trash_until_expired(
    db: Session, owner: User, pve: dict[str, Any], *, expired_days: int, **kw: Any
) -> Resource:
    """到期前刪進回收桶、在回收桶裡過了到期日 ``expired_days`` 天的機器（已關機）。"""
    today = datetime.now(timezone.utc).date()
    resource = _machine(
        db, owner, expiry_date=today - timedelta(days=expired_days), **kw
    )
    deletion_service.request_deletion(session=db, user=owner, vmid=132)
    pve["machines"][132]["status"] = "stopped"
    return resource


def _restore(db: Session, viewer: User) -> Resource:
    recycle_bin.restore_item(
        session=db, viewer=viewer, kind=TrashKind.resource, item_id="132"
    )
    resource = db.get(Resource, 132)
    assert resource is not None
    return resource


def _set_governance(db: Session, **values: Any) -> None:
    db.add(GovernanceConfig(id=1, **values))
    db.commit()


def test_restored_machine_past_its_grace_period_is_not_deleted_by_the_next_ttl_run(
    db: Session, student: User, pve: dict[str, Any], ttl: dict[str, Any]
) -> None:
    # 到期 15 天（寬限期預設 7 天）才還原：重新給一段完整的寬限期
    _trash_until_expired(db, student, pve, expired_days=15)
    before = datetime.now(timezone.utc)
    resource = _restore(db, student)
    held = aware(resource.scheduled_deletion_at)
    assert before + timedelta(days=7) <= held <= before + timedelta(days=7, minutes=1)

    ttl["tick"]()
    assert db.exec(select(DeletionRequest)).all() == []
    # 停著的機器也要通知擁有者：已到期、最快哪時會刪、要申請延期；只寄一次
    [email] = ttl["emails"]
    assert email["email_to"] == student.email
    assert "132" in email["subject"] and "申請延期" in email["subject"]
    assert held.strftime("%Y-%m-%d %H:%M UTC") in email["html_content"]
    ttl["tick"](after=timedelta(minutes=2))
    ttl["tick"](after=timedelta(days=6, hours=23))
    assert db.exec(select(DeletionRequest)).all() == []
    assert len(ttl["emails"]) == 1

    # 到了新的期限還沒延期：照常進刪除佇列，機器不會因為還原過就永遠留著
    ttl["tick"](after=timedelta(days=8, minutes=5))
    queued = db.exec(select(DeletionRequest)).one()
    assert (queued.vmid, queued.status) == (132, DeletionRequestStatus.pending)


def test_restoring_inside_the_grace_period_restarts_it(
    db: Session, student: User, pve: dict[str, Any], ttl: dict[str, Any]
) -> None:
    # 到期 6 天：原本的寬限期剩不到一天，還原後也要有完整的 7 天
    _trash_until_expired(db, student, pve, expired_days=6)
    _restore(db, student)

    ttl["tick"](after=timedelta(days=5))
    assert db.exec(select(DeletionRequest)).all() == []


def test_restore_replaces_what_an_earlier_expiry_run_left_behind(
    db: Session, student: User, pve: dict[str, Any], ttl: dict[str, Any]
) -> None:
    # 進回收桶之前 TTL 就通知過、也排過一次沒成功的刪除：舊時間留著的話，
    # 還原後會被當成「該重排了」而立刻再刪一次
    old = datetime.now(timezone.utc) - timedelta(days=5)
    _trash_until_expired(
        db,
        student,
        pve,
        expired_days=15,
        expiry_notified_at=old,
        scheduled_deletion_at=old,
    )
    _restore(db, student)

    ttl["tick"]()
    assert db.exec(select(DeletionRequest)).all() == []
    assert len(ttl["emails"]) == 1


def test_restored_machine_still_gets_notice_when_grace_is_zero(
    db: Session, student: User, pve: dict[str, Any], ttl: dict[str, Any]
) -> None:
    # 寬限 0 天＝到期即刪，平常靠到期前的通知讓人有時間反應；還原時至少給那麼多天
    _set_governance(db, expiry_grace_delete_days=0, expiry_warn_days=3)
    _trash_until_expired(db, student, pve, expired_days=1)
    _restore(db, student)

    ttl["tick"]()
    ttl["tick"](after=timedelta(days=2, hours=23))
    assert db.exec(select(DeletionRequest)).all() == []
    ttl["tick"](after=timedelta(days=4, minutes=5))
    assert len(db.exec(select(DeletionRequest)).all()) == 1


def test_restoring_just_before_expiry_still_leaves_time_when_grace_is_zero(
    db: Session, student: User, pve: dict[str, Any], ttl: dict[str, Any]
) -> None:
    # 明天到期、寬限 0 天：還原後不到一天就會刪，一樣要補足到期前通知的天數
    _set_governance(db, expiry_grace_delete_days=0, expiry_warn_days=3)
    _trash_until_expired(db, student, pve, expired_days=-1)
    _restore(db, student)

    ttl["tick"]()
    assert "即將到期" in ttl["emails"][0]["subject"]
    ttl["tick"](after=timedelta(days=1, minutes=1))
    ttl["tick"](after=timedelta(days=2, hours=23))
    assert db.exec(select(DeletionRequest)).all() == []
    # 到期後另外告訴擁有者最快哪時會刪
    assert len(ttl["emails"]) == 2
    assert "申請延期" in ttl["emails"][1]["subject"]
    ttl["tick"](after=timedelta(days=4, minutes=5))
    assert len(db.exec(select(DeletionRequest)).all()) == 1


def test_restored_expired_machine_is_still_shut_down_when_started(
    db: Session, student: User, pve: dict[str, Any], ttl: dict[str, Any]
) -> None:
    _trash_until_expired(db, student, pve, expired_days=15)
    resource = _restore(db, student)
    held = aware(resource.scheduled_deletion_at)
    pve["machines"][132]["status"] = "running"

    ttl["tick"]()
    db.refresh(resource)
    assert resource.auto_stop_reason == "ttl_expired"
    assert db.exec(select(DeletionRequest)).all() == []
    # 只有關機那一封，裡面也寫了最快哪時會刪
    [email] = ttl["emails"]
    assert "將自動關機" in email["subject"]
    assert held.strftime("%Y-%m-%d %H:%M UTC") in email["html_content"]


def test_extending_a_restored_machine_lifts_the_deletion(
    db: Session, student: User, pve: dict[str, Any], ttl: dict[str, Any]
) -> None:
    _trash_until_expired(db, student, pve, expired_days=15)
    resource = _restore(db, student)

    expiry_service.extend(
        db, resource, datetime.now(timezone.utc).date() + timedelta(days=60)
    )
    db.commit()

    assert resource.scheduled_deletion_at is None
    assert ttl["tick"](after=timedelta(days=30)) == 0
    assert db.exec(select(DeletionRequest)).all() == []


@pytest.mark.parametrize(
    ("expired_days", "governance"),
    [
        (-20, {}),  # 還沒到期
        (15, {"ttl_enabled": False}),  # 到期回收關著，不會自動刪除
    ],
)
def test_restore_does_not_announce_a_deletion_that_will_not_happen(
    db: Session,
    student: User,
    pve: dict[str, Any],
    expired_days: int,
    governance: dict[str, Any],
) -> None:
    _set_governance(db, **governance)
    _trash_until_expired(
        db, student, pve, expired_days=expired_days, expiry_notified_at=NOW
    )
    resource = _restore(db, student)

    assert resource.scheduled_deletion_at is None
    assert aware(resource.expiry_notified_at) == NOW
    handler = HANDLERS[TrashKind.resource]
    assert isinstance(handler, MachineHandler)
    assert handler.restore_notice(db, "132") is None


def test_restored_class_machine_is_left_to_the_class_lifecycle(
    db: Session, student: User, pve: dict[str, Any]
) -> None:
    # 班級機器現在不能單台刪除，但以前刪進來的還在：TTL 不管它，期限跟著班級
    _machine(
        db,
        student,
        allocation_scope="teaching_class",
        expiry_date=datetime.now(timezone.utc).date() - timedelta(days=15),
        trashed_at=NOW,
        trashed_by_id=student.id,
    )
    assert _restore(db, student).scheduled_deletion_at is None


def test_purging_an_expired_machine_gives_it_no_grace_period(
    db: Session, student: User, pve: dict[str, Any]
) -> None:
    # 永久刪除也會先把機器移出回收桶，但那是要刪它：不給寬限期
    _trash_until_expired(db, student, pve, expired_days=15)

    recycle_bin.purge_item(
        session=db, viewer=student, kind=TrashKind.resource, item_id="132"
    )

    resource = db.get(Resource, 132)
    assert resource is not None
    assert resource.scheduled_deletion_at is None
    assert db.exec(select(DeletionRequest)).one().status == (
        DeletionRequestStatus.pending
    )


def _hold_machine(monkeypatch: pytest.MonkeyPatch, vmid: int = 132) -> None:
    """讓挖礦扣留檢查認為這台被暫停等管理員審核。"""
    monkeypatch.setattr(
        mining_guard,
        "hold_status",
        lambda _session, target: (
            MiningIncidentStatus.suspended if target == vmid else None
        ),
    )


def test_owner_cannot_permanently_delete_a_held_machine(
    db: Session, student: User, pve: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 永久刪除會連挖礦存證快照與現場一起清掉：擁有者被擋下，機器留在回收桶
    _trash_until_expired(db, student, pve, expired_days=15)
    _hold_machine(monkeypatch)

    with pytest.raises(ConflictError):
        recycle_bin.purge_item(
            session=db, viewer=student, kind=TrashKind.resource, item_id="132"
        )

    db.expire_all()
    trashed = get_with_trashed(db, Resource, 132)
    assert trashed is not None and trashed.trashed_at is not None
    assert db.exec(select(DeletionRequest)).all() == []
    assert pve["enqueued"] == []


def test_admin_can_permanently_delete_a_held_machine(
    db: Session, admin: User, student: User, pve: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _trash_until_expired(db, student, pve, expired_days=15)
    _hold_machine(monkeypatch)

    recycle_bin.purge_item(
        session=db, viewer=admin, kind=TrashKind.resource, item_id="132"
    )

    assert db.exec(select(DeletionRequest)).one().status == (
        DeletionRequestStatus.pending
    )
    assert pve["enqueued"] == [132]


def test_expired_held_machine_is_deferred_by_the_sweep(
    db: Session, engine, student: User, pve: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 到期清除沒有操作者：被扣住的機器這一輪不刪，留給管理員判定後再處理
    monkeypatch.setattr(recycle_bin, "engine", engine)
    _trash_until_expired(db, student, pve, expired_days=15)
    resource = get_with_trashed(db, Resource, 132)
    assert resource is not None
    _backdate(db, resource, days=RETENTION_DAYS + 1)
    _hold_machine(monkeypatch)

    assert recycle_bin.purge_expired() == 0

    db.expire_all()
    trashed = get_with_trashed(db, Resource, 132)
    assert trashed is not None and trashed.trashed_at is not None
    assert db.exec(select(DeletionRequest)).all() == []
    assert pve["enqueued"] == []


def test_restore_notice_tells_the_user_to_extend(
    db: Session,
    student: User,
    pve: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _trash_until_expired(db, student, pve, expired_days=15)
    expiry = _restore(db, student).expiry_date
    handler = HANDLERS[TrashKind.resource]
    assert isinstance(handler, MachineHandler)

    notices: dict[str, str] = {}
    for lang in ("zh-TW", "en", "ja"):
        monkeypatch.setattr("app.core.i18n.get_current_language", lambda lang=lang: lang)
        notice = handler.restore_notice(db, "132")
        assert notice is not None
        assert str(expiry) in notice
        notices[lang] = notice
    assert "7 天後" in notices["zh-TW"] and "申請延期" in notices["zh-TW"]
    assert "7 day" in notices["en"] and "extension" in notices["en"]
    assert "7 日後" in notices["ja"] and "延長" in notices["ja"]


@pytest.fixture
def restore_api(engine) -> Iterator[Callable[..., Any]]:
    """真的走 ``POST /recycle-bin/{kind}/{id}/restore``；每個請求一個 session，跟正式環境一樣。"""
    app = FastAPI()
    app.include_router(recycle_bin_routes.router)

    def request_session() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = request_session

    def post(viewer: User, kind: TrashKind, item_id: str) -> Any:
        viewer_id = viewer.id

        def current_user(session: Session = Depends(get_db)) -> User:
            user = session.get(User, viewer_id)
            assert user is not None
            return user

        app.dependency_overrides[get_current_user] = current_user
        return client.post(f"/recycle-bin/{kind.value}/{item_id}/restore")

    with TestClient(app) as client:
        yield post


def test_restore_response_tells_the_user_an_expired_machine_will_be_deleted(
    db: Session, student: User, pve: dict[str, Any], restore_api: Callable[..., Any]
) -> None:
    resource = _trash_until_expired(db, student, pve, expired_days=15)
    expiry = resource.expiry_date

    response = restore_api(student, TrashKind.resource, "132")

    assert response.status_code == 200
    body = response.json()
    # message 照舊；要處理的事另外放，前端才分得出來
    assert body["message"] == "已還原"
    assert f"已於 {expiry} 到期" in body["notice"]
    assert "7 天後" in body["notice"] and "申請延期" in body["notice"]
    db.expire_all()
    assert db.get(Resource, 132) is not None


def test_restore_response_warns_when_the_remaining_time_was_topped_up(
    db: Session,
    student: User,
    pve: dict[str, Any],
    restore_api: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 明天到期、寬限 0 天：還沒到期，但還原時把可刪除時間補足到 3 天後
    _set_governance(db, expiry_grace_delete_days=0, expiry_warn_days=3)
    expiry = _trash_until_expired(db, student, pve, expired_days=-1).expiry_date

    body = restore_api(student, TrashKind.resource, "132").json()

    assert body["message"] == "已還原"
    # 跟已到期的不是同一句：說的是哪一天「將」到期
    assert f"將於 {expiry} 到期" in body["notice"]
    assert "3 天後" in body["notice"] and "申請延期" in body["notice"]

    handler = HANDLERS[TrashKind.resource]
    # API 用自己的 session 還原並提交，測試的 db 還留著還原前的物件：
    # 直接呼叫 restore_notice 前要重新讀，才看得到還原寫進去的預定刪除時間
    db.expire_all()
    for lang, days, action in (
        ("en", "3 day", "extension"),
        ("ja", "3 日後", "延長"),
    ):
        monkeypatch.setattr("app.core.i18n.get_current_language", lambda lang=lang: lang)
        notice = handler.restore_notice(db, "132")
        assert notice is not None
        assert str(expiry) in notice and days in notice and action in notice


@pytest.mark.parametrize("expired_days", [-20, -1, None])
def test_restore_response_has_no_notice_for_a_machine_with_time_left(
    db: Session,
    student: User,
    pve: dict[str, Any],
    restore_api: Callable[..., Any],
    expired_days: int | None,
) -> None:
    # 明天到期但寬限期（預設 7 天）還完整、很久以後才到期、沒有到期日：都照原本的走
    if expired_days is None:
        _machine(db, student)
        deletion_service.request_deletion(session=db, user=student, vmid=132)
    else:
        _trash_until_expired(db, student, pve, expired_days=expired_days)

    response = restore_api(student, TrashKind.resource, "132")

    assert response.status_code == 200
    assert response.json() == {"message": "已還原", "notice": None}


def test_restore_response_ignores_a_hold_left_from_when_ttl_was_on(
    db: Session, student: User, pve: dict[str, Any], restore_api: Callable[..., Any]
) -> None:
    # 上一次還原定過時間、又被刪進回收桶；這期間管理員關掉到期回收：不會自動刪除了
    _set_governance(db, ttl_enabled=False)
    _trash_until_expired(
        db,
        student,
        pve,
        expired_days=15,
        scheduled_deletion_at=datetime.now(timezone.utc) + timedelta(days=5),
    )

    assert restore_api(student, TrashKind.resource, "132").json()["notice"] is None


def test_restore_response_has_no_notice_for_other_kinds(
    db: Session, admin: User, student: User, restore_api: Callable[..., Any]
) -> None:
    group = _group(db, admin)
    user_group_service.delete_group(session=db, group_id=group.id, actor_id=admin.id)
    user_service.delete_user(session=db, user_id=student.id, current_user=admin)

    for kind, item_id in (
        (TrashKind.user_group, str(group.id)),
        # 帳號的處理器不是 RowTrashHandler，要自己有這支
        (TrashKind.user, str(student.id)),
    ):
        response = restore_api(admin, kind, item_id)
        assert response.status_code == 200
        assert response.json() == {"message": "已還原", "notice": None}


def test_only_machines_have_a_restore_notice(db: Session) -> None:
    for kind, handler in HANDLERS.items():
        if kind is not TrashKind.resource:
            assert handler.restore_notice(db, str(uuid.uuid4())) is None


def test_restore_still_succeeds_when_the_notice_cannot_be_built(
    db: Session,
    student: User,
    pve: dict[str, Any],
    restore_api: Callable[..., Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _trash_until_expired(db, student, pve, expired_days=15)

    def broken(**_kw: Any) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(machine_trash, "restored_deletion_deadline", broken)

    with caplog.at_level("ERROR", logger="app.services.recycle_bin.service"):
        response = restore_api(student, TrashKind.resource, "132")

    # 還原已經提交：不能回失敗，機器確實回來了、寬限期也在
    assert response.status_code == 200
    assert response.json() == {"message": "已還原", "notice": None}
    assert "failed to build its notice" in caplog.text
    db.expire_all()
    restored = db.get(Resource, 132)
    assert restored is not None and restored.scheduled_deletion_at is not None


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


def test_trash_shutdown_wait_is_bounded(
    db: Session, student: User, pve: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """進回收桶的關機不等 PVE 任務做完：等待上限是短的，逾時不擋刪除。"""
    from contextlib import contextmanager

    _machine(db, student)
    ceilings: list[float] = []

    @contextmanager
    def bounded(seconds: float):
        ceilings.append(seconds)
        yield

    monkeypatch.setattr(
        machine_trash.proxmox_service, "task_wait_ceiling", bounded
    )

    def slow_shutdown(node: str, vmid: int, rtype: str, action: str, **_kw: Any):
        pve["power"].append((vmid, action))
        raise TimeoutError("PVE task did not finish")

    monkeypatch.setattr(operations, "control", slow_shutdown)

    result = deletion_service.request_deletion(
        session=db, user=student, vmid=132
    )

    assert result.trashed is True
    assert pve["power"] == [(132, "shutdown")]
    assert ceilings == [machine_trash.TRASH_SHUTDOWN_WAIT_SECONDS]
    assert machine_trash.TRASH_SHUTDOWN_WAIT_SECONDS <= 10.0


def test_keep_stopped_rechecks_before_stopping_a_restored_machine(
    db: Session, engine, student: User, pve: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """停第一台等待期間第二台已還原：輪到第二台時重查，不可強制停止。"""
    monkeypatch.setattr(machine_trash, "engine", engine)
    first = _machine(db, student, 132)
    second = _machine(db, student, 133)
    for resource in (first, second):
        resource.trashed_at = datetime.now(timezone.utc) - timedelta(days=1)
        resource.trashed_by_id = student.id
        db.add(resource)
    db.commit()
    pve["machines"][133] = _pve_info(133, status="running")

    def control(node: str, vmid: int, rtype: str, action: str, **_kw: Any) -> None:
        pve["power"].append((vmid, action))
        if vmid == 132:
            # 停第一台的期間，使用者把第二台還原了
            with Session(engine) as session:
                row = get_with_trashed(session, Resource, 133)
                assert row is not None
                row.trashed_at = None
                row.trashed_by_id = None
                session.add(row)
                session.commit()

    monkeypatch.setattr(operations, "control", control)

    machine_trash.keep_trashed_machines_stopped()

    assert pve["power"] == [(132, "stop")]
    assert get_with_trashed(db, Resource, 133).trashed_at is None


def test_resource_repo_queries_separate_trashed_vmids(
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
    db: Session, engine, teacher: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    # platform_template_vmids 內部會呼叫 _platform_template_nodes，conftest
    # 預設把後者換成空的；測本身時換回原函式
    monkeypatch.setattr(
        operations, "_platform_template_nodes", _platform_template_nodes
    )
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
    # 等待刪除期間留在回收桶裡，不以 ready 重新公開給克隆與申請；
    # 刪除成功才標成 deleted，失敗時由刪除工作移出回收桶、帶著錯誤訊息回到範本清單
    stored = get_with_trashed(db, VMTemplate, template.id)
    assert stored is not None and stored.trashed_at is not None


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
    # 永久刪除以 volid 的 storage 為準，會查 PVE 該 storage 是否仍可放備份
    monkeypatch.setattr(
        operations, "storage_accepts_backups", lambda _node, _storage: True
    )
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


def _ai_api_request(
    db: Session,
    user: User,
    *,
    status: AIAPIRequestStatus = AIAPIRequestStatus.pending,
    reviewer_id: uuid.UUID | None = None,
    review_comment: str | None = None,
    reviewed_at: datetime | None = None,
) -> AIAPIRequest:
    request = AIAPIRequest(
        user_id=user.id,
        purpose="課堂專題使用",
        api_key_name="test",
        duration="30d",
        status=status,
        reviewer_id=reviewer_id,
        review_comment=review_comment,
        reviewed_at=reviewed_at,
    )
    db.add(request)
    db.commit()
    db.refresh(request)
    return request


def test_purging_an_account_rejects_its_pending_ai_api_requests(
    db: Session, admin: User, student: User
) -> None:
    pending_one = _ai_api_request(db, student)
    pending_two = _ai_api_request(db, student)
    # SQLite 讀回的 DateTime(timezone=True) 不帶時區，預設的已決定時間用 naive。
    decided_at = datetime(2026, 12, 1)
    approved = _ai_api_request(
        db,
        student,
        status=AIAPIRequestStatus.approved,
        reviewer_id=admin.id,
        review_comment="核准",
        reviewed_at=decided_at,
    )
    rejected = _ai_api_request(
        db,
        student,
        status=AIAPIRequestStatus.rejected,
        reviewer_id=admin.id,
        review_comment="用途不清",
        reviewed_at=decided_at,
    )

    # 只是移進回收桶時還能還原，待審申請要留著，不能提早結案。
    user_service.delete_user(session=db, user_id=student.id, current_user=admin)
    assert db.get(AIAPIRequest, pending_one.id).status == AIAPIRequestStatus.pending
    assert db.get(AIAPIRequest, pending_two.id).status == AIAPIRequestStatus.pending

    recycle_bin.purge_item(
        session=db, viewer=admin, kind=TrashKind.user, item_id=str(student.id)
    )
    db.expire_all()

    expected_comment = t(
        "ai_gateway.pending_request_rejected_account_permanently_deleted"
    )
    assert expected_comment != (
        "ai_gateway.pending_request_rejected_account_permanently_deleted"
    )
    for request_id in (pending_one.id, pending_two.id):
        stored = db.get(AIAPIRequest, request_id)
        assert stored.status == AIAPIRequestStatus.rejected
        assert stored.review_comment == expected_comment
        assert stored.reviewed_at is not None
        assert stored.reviewer_id == admin.id
    # 已決定過的申請不被永久刪除蓋掉：狀態、審核者、意見與時間都原樣保留。
    for stored, comment in (
        (db.get(AIAPIRequest, approved.id), "核准"),
        (db.get(AIAPIRequest, rejected.id), "用途不清"),
    ):
        assert (stored.status, stored.reviewer_id, stored.review_comment) == (
            AIAPIRequestStatus.approved
            if stored.id == approved.id
            else AIAPIRequestStatus.rejected,
            admin.id,
            comment,
        )
        assert stored.reviewed_at == decided_at
    # 每筆自動駁回都有稽核紀錄，操作者是永久刪除的這位管理員。
    reviews = [
        log
        for log in db.exec(select(AuditLog)).all()
        if log.action == "ai_api_request_review"
    ]
    assert {log.user_id for log in reviews} == {admin.id}
    assert len(reviews) == 2
    assert all("rejected" in log.details for log in reviews)
    for request_id in (pending_one.id, pending_two.id):
        assert any(str(request_id) in log.details for log in reviews)


def test_expired_account_purge_rejects_pending_ai_api_requests(
    db: Session, engine, admin: User, student: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recycle_bin, "engine", engine)
    pending = _ai_api_request(db, student)
    user_service.delete_user(session=db, user_id=student.id, current_user=admin)
    db.refresh(student)
    _backdate(db, student, days=RETENTION_DAYS + 1)

    assert recycle_bin.purge_expired() == 1
    db.expire_all()

    stored = db.get(AIAPIRequest, pending.id)
    assert stored.status == AIAPIRequestStatus.rejected
    assert stored.review_comment == t(
        "ai_gateway.pending_request_rejected_account_permanently_deleted"
    )
    assert stored.reviewed_at is not None
    # 到期清除沒有操作者：審核者留空，稽核紀錄也記系統（user_id 為 None）。
    assert stored.reviewer_id is None
    reviews = [
        log
        for log in db.exec(select(AuditLog)).all()
        if log.action == "ai_api_request_review"
    ]
    assert len(reviews) == 1
    assert reviews[0].user_id is None
    assert str(pending.id) in reviews[0].details


def _other_request_first(
    monkeypatch: pytest.MonkeyPatch, db: Session, other: Callable[[], None]
) -> None:
    """模擬這個 session 等列鎖時，另一個請求先完成了同一筆帳號的操作。

    攔截 ``Session.refresh``：這個 session 第一次上鎖重讀之前，先在另一個
    session 裡把對方的操作做完並提交，再照常重讀——重讀到的就是對方做完
    之後的狀態，跟真的等鎖等到對方 commit 完一樣。
    """
    real_refresh = Session.refresh
    fired = False

    def refresh(session: Session, instance: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal fired
        if session is db and not fired:
            fired = True
            other()
        real_refresh(session, instance, *args, **kwargs)

    monkeypatch.setattr(Session, "refresh", refresh)


def test_restoring_an_account_twice_does_not_deactivate_it(
    db: Session,
    engine,
    admin: User,
    student: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 兩個請求都通過了回收桶檢查，才輪到上鎖：第一個還原完成後，第二個上鎖
    # 重讀時就該發現帳號已經不在回收桶，不可把 is_active 寫成 False
    user_service.delete_user(session=db, user_id=student.id, current_user=admin)
    handler = HANDLERS[TrashKind.user]

    def first_restore() -> None:
        with Session(engine) as other:
            recycle_bin.restore_item(
                session=other,
                viewer=admin,
                kind=TrashKind.user,
                item_id=str(student.id),
            )

    _other_request_first(monkeypatch, db, first_restore)

    with pytest.raises(NotFoundError):
        handler.restore(db, str(student.id), actor_id=admin.id)

    db.expire_all()
    restored = db.get(User, student.id)
    assert restored is not None
    assert (restored.is_active, restored.deleted_at, restored.trashed_at) == (
        True,
        None,
        None,
    )


def test_restoring_after_a_purge_does_not_bring_the_account_back(
    db: Session,
    engine,
    admin: User,
    student: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 還原等鎖時對方已經永久刪除：不可把 deleted_at 清掉，讓已刪除的帳號
    # 以停用狀態重新出現
    user_service.delete_user(session=db, user_id=student.id, current_user=admin)
    handler = HANDLERS[TrashKind.user]

    def first_purge() -> None:
        with Session(engine) as other:
            recycle_bin.purge_item(
                session=other,
                viewer=admin,
                kind=TrashKind.user,
                item_id=str(student.id),
            )

    _other_request_first(monkeypatch, db, first_purge)

    with pytest.raises(NotFoundError):
        handler.restore(db, str(student.id), actor_id=admin.id)

    db.expire_all()
    purged = db.get(User, student.id)
    assert purged is not None
    assert (purged.is_active, purged.deleted_at is not None, purged.trashed_at) == (
        False,
        True,
        None,
    )


def test_purging_after_a_restore_keeps_the_account_and_its_avatar(
    db: Session,
    engine,
    admin: User,
    student: User,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 永久刪除要先上鎖重讀：等鎖時對方已經還原，照舊清掉回收桶記號並刪頭像
    # 就把還原好的帳號又弄壞了
    monkeypatch.setattr(avatar_service, "AVATAR_DIR", tmp_path)
    avatar = tmp_path / f"{student.id}.png"
    avatar.write_bytes(b"png")
    user_service.delete_user(session=db, user_id=student.id, current_user=admin)
    handler = HANDLERS[TrashKind.user]

    def first_restore() -> None:
        with Session(engine) as other:
            recycle_bin.restore_item(
                session=other,
                viewer=admin,
                kind=TrashKind.user,
                item_id=str(student.id),
            )

    _other_request_first(monkeypatch, db, first_restore)

    with pytest.raises(NotFoundError):
        handler.purge(db, str(student.id), actor_id=admin.id)

    db.expire_all()
    restored = db.get(User, student.id)
    assert restored is not None
    assert (restored.is_active, restored.deleted_at, restored.trashed_at) == (
        True,
        None,
        None,
    )
    assert avatar.exists()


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
        {"vmid": 9000, "node": "pve1", "name": "centos7", "template": 0, "pool": "SkyLab"},
        {"vmid": 9001, "node": "pve1", "name": "ubuntu", "template": 0, "pool": "SkyLab"},
    ]

    def raw_vms_by_connection(*, fresh: bool = False, raise_on_partial: bool = False):
        # 單一連線（key None）：清單與查找都走逐連線的這支，再逐連線套 pool 篩選
        return [(None, [dict(guest) for guest in guests])]

    monkeypatch.setattr(operations, "_raw_vms_by_connection", raw_vms_by_connection)
    monkeypatch.setattr(
        operations,
        "get_proxmox_settings",
        lambda _key: SimpleNamespace(pool_name="SkyLab"),
    )
    monkeypatch.setattr(
        operations,
        "_platform_template_nodes",
        lambda **_: {9000: {"pve1"}, 9001: {"pve1"}},
    )
    monkeypatch.setattr(operations, "get_connection_id_for_node", lambda _node: None)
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
    # 後續檢查換成通過的替身：回收桶檢查拿掉時，核准不會再被容量檢查
    # 的 BadRequestError 順手擋下，這支測試才驗得到回收桶檢查本身。
    monkeypatch.setattr(
        spec_change_service,
        "_refresh_current_specs",
        lambda session, request, **_kw: request,
    )
    monkeypatch.setattr(spec_change_service, "_check_quota_delta", lambda *_a, **_kw: None)
    monkeypatch.setattr(spec_change_service, "_check_node_capacity", lambda *_a, **_kw: None)

    # 管理員不看資料列就放行，也不能替回收桶裡的機器送申請
    with pytest.raises(NotFoundError):
        spec_change_service._check_ownership_and_get_info(
            session=db, user=admin, vmid=132
        )
    with pytest.raises(BadRequestError) as exc_info:
        spec_change_service.review(
            session=db,
            request_id=request_id,
            review_data=SpecChangeRequestReview(
                status=SpecChangeRequestStatus.approved
            ),
            reviewer=admin,
        )
    assert exc_info.value.message == t("spec_change.resource_in_recycle_bin")
    db.rollback()
    # 申請留著、仍是待審：還原之後照樣能審
    assert (
        db.get(SpecChangeRequest, request_id).status is SpecChangeRequestStatus.pending
    )
    admin_id = admin.id
    trashed = get_with_trashed(db, Resource, 132)
    trashed.trashed_at = None
    trashed.trashed_by_id = None
    db.add(trashed)
    db.commit()
    _next_request(db)
    admin = db.get(User, admin_id)

    approved = spec_change_service.review(
        session=db,
        request_id=request_id,
        review_data=SpecChangeRequestReview(
            status=SpecChangeRequestStatus.approved
        ),
        reviewer=admin,
    )
    assert approved.status is SpecChangeRequestStatus.approved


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
