"""app/services/template/template_service.py 剩餘分支的單元測試（in-memory SQLite，mock PVE／隊列）。"""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.i18n import t
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
    PveTaskFailedError,
)
from app.infrastructure.proxmox import guest
from app.models import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    CourseEnvironment,
    CourseEnvironmentNode,
    CourseEnvironmentVersion,
    CourseEnvironmentVersionStatus,
    MiningIncident,
    MiningIncidentStatus,
    QuickPracticeSession,
    QuickPracticeSessionMachine,
    Resource,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    TaskRecord,
    TaskRecordStatus,
    TeachingClassMachineNode,
    TemplateAttachment,
    VMTemplate,
    VMTemplateStatus,
    VMTemplateVisibility,
)
from app.models.trash import get_with_trashed
from app.schemas.template import VMTemplateCreate
from app.services.network import (
    ip_management_service,
    nat_service,
    reverse_proxy_service,
)
from app.services.proxmox import provisioning_service
from app.services.resource import backup_service, resource_service
from app.services.template import template_files
from app.services.template import template_service as ts

PVE_VMID = 900
TEMP_VMID = 950
GIB = 1024**3


# ---------------------------------------------------------------------------
# fixtures／helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def eng(monkeypatch: pytest.MonkeyPatch) -> Engine:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(ts, "engine", engine)
    monkeypatch.setattr(ts, "report_progress", lambda *a: None)
    return engine


@pytest.fixture()
def sess(eng: Engine) -> Session:
    with Session(eng) as session:
        yield session


@pytest.fixture()
def file_eng(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Engine:
    # 檔案型 SQLite：兩個 Session 用不同連線連到同一個檔案，另一個請求的
    # commit 才看得到對方的寫入（記憶體 StaticPool 會共用同一條連線）
    engine = create_engine(
        f"sqlite:///{tmp_path / 'x.db'}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(ts, "engine", engine)
    monkeypatch.setattr(ts, "report_progress", lambda *a: None)
    return engine


@pytest.fixture()
def file_sess(file_eng: Engine) -> Session:
    with Session(file_eng) as session:
        yield session


@pytest.fixture()
def files_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "template_files"
    monkeypatch.setattr(template_files, "ATTACHMENT_DIR", directory)
    return directory


def _user(role: str = "teacher") -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role=role, is_superuser=False)


def _template(session: Session, **overrides: Any) -> VMTemplate:
    values: dict[str, Any] = {
        "pve_vmid": PVE_VMID,
        "name": "ubuntu-lab",
        "owner_id": None,
        "node": "pve1",
        "resource_type": "qemu",
        "status": VMTemplateStatus.ready,
        "visibility": VMTemplateVisibility.private,
    }
    values.update(overrides)
    template = VMTemplate(**values)
    session.add(template)
    session.commit()
    session.refresh(template)
    return template


def _resource(
    session: Session,
    *,
    vmid: int,
    user_id: uuid.UUID,
    environment_type: str = "Custom",
    template_id: int | None = None,
) -> Resource:
    resource = Resource(
        vmid=vmid,
        user_id=user_id,
        environment_type=environment_type,
        template_id=template_id,
        created_at=datetime.now(UTC),
    )
    session.add(resource)
    session.commit()
    return resource


def _attachment(session: Session, template: VMTemplate, name: str = "a.pdf"):
    attachment = TemplateAttachment(
        template_id=template.id, filename=name, size_bytes=3
    )
    session.add(attachment)
    session.commit()
    session.refresh(attachment)
    return attachment


def _find(monkeypatch: pytest.MonkeyPatch, machines: dict[int, dict[str, Any]]):
    def find_resource(vmid: int, **_kwargs: Any) -> dict[str, Any]:
        if vmid not in machines:
            raise NotFoundError(f"Resource {vmid} not found")
        return {"vmid": vmid, "node": "pve1", "type": "qemu", **machines[vmid]}

    monkeypatch.setattr(ts.proxmox_ops, "find_resource", find_resource)


def _raise(exc: Exception):
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise exc

    return _boom


# ---------------------------------------------------------------------------
# 查詢：_to_public／附件數／PVE 原始紀錄／有效規格
# ---------------------------------------------------------------------------


def test_to_public_backfills_unset_spec_from_pve(sess: Session) -> None:
    template = _template(sess)
    raw = {PVE_VMID: {"maxcpu": 2, "maxmem": 2048 * 1024 * 1024, "maxdisk": 10 * GIB}}
    public = ts._to_public(template, pve_raw=raw, attachment_count=4)
    assert public.pve_exists is True
    assert (public.default_cores, public.default_memory, public.default_disk) == (
        2,
        2048,
        10,
    )
    assert public.attachment_count == 4


def test_to_public_backfilled_spec_is_not_custom(sess: Session) -> None:
    """資料庫沒自訂規格時，回填的母機規格不能標成自訂，否則前端存檔會寫死。"""
    template = _template(sess)
    raw = {PVE_VMID: {"maxcpu": 2, "maxmem": 2048 * 1024 * 1024, "maxdisk": 10 * GIB}}
    public = ts._to_public(template, pve_raw=raw)
    assert (public.default_cores, public.default_memory) == (2, 2048)
    assert public.has_custom_spec is False


def test_to_public_db_spec_is_custom(sess: Session) -> None:
    template = _template(sess, default_cores=2, default_memory=2048)
    public = ts._to_public(template)
    assert public.has_custom_spec is True
    assert (public.default_cores, public.default_memory) == (2, 2048)


def test_to_public_partial_db_spec_is_custom(sess: Session) -> None:
    """只自訂了其中一欄也算自訂：回填不能把那一欄的自訂狀態蓋掉。"""
    template = _template(sess, default_cores=3)
    raw = {PVE_VMID: {"maxcpu": 2, "maxmem": 2048 * 1024 * 1024, "maxdisk": 10 * GIB}}
    public = ts._to_public(template, pve_raw=raw)
    assert public.has_custom_spec is True
    assert public.default_cores == 3
    assert public.default_memory == 2048


def test_attachment_counts_failure_returns_empty() -> None:
    broken = SimpleNamespace(exec=_raise(RuntimeError("db down")))
    assert ts._attachment_counts(broken, [uuid.uuid4()]) == {}


def test_pve_template_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ts.proxmox_ops, "get_vm_templates", lambda **_: [{"vmid": "900", "maxcpu": 1}]
    )
    assert ts._pve_template_raw() == {900: {"vmid": "900", "maxcpu": 1}}
    monkeypatch.setattr(
        ts.proxmox_ops, "get_vm_templates", _raise(ProxmoxError("pve down"))
    )
    assert ts._pve_template_raw() is None


def test_pve_template_raw_logs_proxmox_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """連不上 PVE 只回 None，但必須記 ERROR 留下線索。"""
    monkeypatch.setattr(
        ts.proxmox_ops, "get_vm_templates", _raise(ProxmoxError("pve down"))
    )
    with caplog.at_level("ERROR", logger=ts.__name__):
        assert ts._pve_template_raw() is None
    assert any(
        record.levelname == "ERROR" and "pve down" in record.getMessage()
        for record in caplog.records
    )


def test_pve_template_raw_propagates_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """非預期的例外（程式錯誤、資料庫錯誤）不可吞掉回 None。"""
    monkeypatch.setattr(
        ts.proxmox_ops, "get_vm_templates", _raise(RuntimeError("boom"))
    )
    with pytest.raises(RuntimeError, match="boom"):
        ts._pve_template_raw()


def test_resolve_effective_spec_prefers_db_values(sess: Session) -> None:
    template = _template(sess, default_cores=2, default_memory=1024, default_disk=8)
    assert ts.resolve_effective_spec(template) == (2, 1024, 8)


def test_resolve_effective_spec_fills_from_pve(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess, default_cores=3)
    monkeypatch.setattr(
        ts,
        "_pve_template_raw",
        lambda *_: {PVE_VMID: {"maxcpu": 8, "maxmem": 512 * 1024 * 1024, "maxdisk": GIB}},
    )
    assert ts.resolve_effective_spec(template) == (3, 512, 1)
    # PVE 連不上：缺的欄位維持 None
    monkeypatch.setattr(ts, "_pve_template_raw", lambda *_: None)
    assert ts.resolve_effective_spec(template) == (3, None, None)


def test_list_student_catalog_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ts.template_repo, "list_student_catalog", lambda session: [])
    assert ts.list_student_catalog(session=SimpleNamespace()) == []


def test_reconcile_skips_when_no_failed_task(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess, status=VMTemplateStatus.creating)
    monkeypatch.setattr(
        ts.task_record_repo, "get_latest_template_task", lambda **kw: None
    )
    ts._reconcile_failed_template_tasks(sess, [template])
    assert template.status == VMTemplateStatus.creating


def test_get_or_404_missing_and_deleted(sess: Session) -> None:
    with pytest.raises(NotFoundError):
        ts.get_or_404(sess, uuid.uuid4())
    deleted = _template(sess, status=VMTemplateStatus.deleted)
    with pytest.raises(NotFoundError):
        ts.get_or_404(sess, deleted.id)


def test_require_view_admin_and_hidden(sess: Session) -> None:
    template = _template(sess, owner_id=uuid.uuid4())
    ts.require_view(sess, _user("admin"), template)
    with pytest.raises(NotFoundError):
        ts.require_view(sess, _user("student"), template)


def test_require_view_hides_non_ready_global_template_from_student(
    sess: Session,
) -> None:
    """列表只給學生 ready 的範本，單筆查詢也要一致擋下更新中的範本。"""
    template = _template(
        sess,
        owner_id=uuid.uuid4(),
        status=VMTemplateStatus.updating,
        visibility=VMTemplateVisibility.global_,
    )
    with pytest.raises(NotFoundError):
        ts.require_view(sess, _user("student"), template)
    # 有 TEMPLATE_MANAGE 的老師仍看得到
    ts.require_view(sess, _user("teacher"), template)
    # ready 的全域範本學生看得到
    ready = _template(
        sess,
        pve_vmid=PVE_VMID + 1,
        owner_id=uuid.uuid4(),
        status=VMTemplateStatus.ready,
        visibility=VMTemplateVisibility.global_,
    )
    ts.require_view(sess, _user("student"), ready)


def test_to_public_masks_error_message_from_non_owner(sess: Session) -> None:
    """error_message 是例外原文，只給擁有者與管理員看。"""
    owner = _user("teacher")
    template = _template(
        sess,
        owner_id=owner.id,
        status=VMTemplateStatus.ready,
        visibility=VMTemplateVisibility.global_,
        error_message="PVE node pve1 task UPID:xxx failed",
    )
    assert ts._to_public(template, viewer=owner).error_message == (
        "PVE node pve1 task UPID:xxx failed"
    )
    assert ts._to_public(template, viewer=_user("admin")).error_message == (
        "PVE node pve1 task UPID:xxx failed"
    )
    assert ts._to_public(template, viewer=_user("teacher")).error_message is None
    assert ts._to_public(template, viewer=_user("student")).error_message is None


def test_require_owner_rejects_downgraded_student_owner(sess: Session) -> None:
    """被降為學生的前任老師仍是 owner_id，但寫入端點要先擋 TEMPLATE_MANAGE。"""
    owner = _user("student")
    template = _template(sess, owner_id=owner.id)
    with pytest.raises(PermissionDeniedError):
        ts._require_owner(owner, template)
    # 老師擁有者與管理員照常放行
    teacher = _user("teacher")
    ts._require_owner(teacher, _template(sess, pve_vmid=PVE_VMID + 1, owner_id=teacher.id))
    ts._require_owner(_user("admin"), template)


# ---------------------------------------------------------------------------
# 建立／重試轉換
# ---------------------------------------------------------------------------


def test_prepare_create_source_vm_not_found(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _find(monkeypatch, {})
    data = VMTemplateCreate(source_vmid=PVE_VMID, name="x")
    with pytest.raises(NotFoundError):
        ts._prepare_create(sess, _user(), data)


def test_prepare_create_rejects_existing_pve_template(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _find(monkeypatch, {PVE_VMID: {"template": 1}})
    data = VMTemplateCreate(source_vmid=PVE_VMID, name="x")
    with pytest.raises(BadRequestError):
        ts._prepare_create(sess, _user(), data)


def test_prepare_create_rejects_other_users_vm(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(sess, vmid=PVE_VMID, user_id=uuid.uuid4())
    data = VMTemplateCreate(source_vmid=PVE_VMID, name="x")
    with pytest.raises(PermissionDeniedError):
        ts._prepare_create(sess, _user(), data)


def _class_machine(
    session: Session,
    *,
    vmid: int,
    user_id: uuid.UUID,
    class_id: uuid.UUID | None,
) -> Resource:
    """掛在某個帳號名下的課堂機；``class_id=None`` 是班級歸屬已經遺失的那種。"""
    resource = _resource(session, vmid=vmid, user_id=user_id)
    resource.teaching_class_id = class_id
    resource.allocation_scope = "teaching_class"
    session.add(resource)
    session.commit()
    return resource


@pytest.mark.parametrize(
    "class_id", [uuid.uuid4(), None], ids=["in-a-class", "class-assignment-lost"]
)
def test_prepare_create_rejects_a_class_machine_the_caller_owns(
    sess: Session, monkeypatch: pytest.MonkeyPatch, class_id: uuid.UUID | None
) -> None:
    """課堂機不能轉成範本，就算機器掛在呼叫者名下：轉換後原機消失，班級就少一台。

    老師可以當別的老師班上的學生，也可以替自己開的班留一套機器，所以「機器是
    我的」不代表它是個人機。
    """
    teacher = _user()
    _find(monkeypatch, {PVE_VMID: {}})
    _class_machine(sess, vmid=PVE_VMID, user_id=teacher.id, class_id=class_id)
    data = VMTemplateCreate(source_vmid=PVE_VMID, name="x")
    with pytest.raises(PermissionDeniedError):
        ts._prepare_create(sess, teacher, data)
    assert sess.exec(select(VMTemplate)).all() == []


def test_prepare_retry_rejects_a_class_machine_that_took_over_the_vmid(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """失敗的範本保留 pve_vmid；母機刪掉後這個 VMID 可能發給呼叫者分到的課堂機，
    重試不能把那台課堂機轉掉。"""
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    _find(monkeypatch, {PVE_VMID: {}})
    _class_machine(sess, vmid=PVE_VMID, user_id=owner.id, class_id=uuid.uuid4())
    with pytest.raises(PermissionDeniedError):
        ts._prepare_retry(sess, owner, template.id)
    sess.refresh(template)
    assert template.status == VMTemplateStatus.failed


def _quick_practice_machine(
    session: Session,
    *,
    vmid: int,
    user_id: uuid.UUID,
    status: str = "ready",
) -> Resource:
    """掛在某個帳號名下的快速練習機器（練習未回收完時 status 不是 reclaimed）。"""
    request_id = uuid.uuid4()
    resource = _resource(session, vmid=vmid, user_id=user_id)
    resource.request_id = request_id
    session.add(resource)
    session.flush()
    session.add(
        QuickPracticeSession(
            id=uuid.uuid4(),
            user_id=user_id,
            environment_version_id=uuid.uuid4(),
            expires_at=datetime.now(UTC),
            status=status,
        )
    )
    session.flush()
    session.add(
        QuickPracticeSessionMachine(
            session_id=session.exec(
                select(QuickPracticeSession.id).where(
                    QuickPracticeSession.user_id == user_id
                )
            ).first(),
            vm_request_id=request_id,
            node_key="node-1",
        )
    )
    session.commit()
    return resource


@pytest.mark.parametrize("status", ["creating", "ready", "partial_failed", "stopping", "reclaiming"])
def test_prepare_create_rejects_live_quick_practice_machine(
    sess: Session, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """還沒回收完的快速練習機器不能轉成範本，否則練習少一台、母機還可能被回收。"""
    owner = _user()
    _find(monkeypatch, {PVE_VMID: {}})
    _quick_practice_machine(sess, vmid=PVE_VMID, user_id=owner.id, status=status)
    data = VMTemplateCreate(source_vmid=PVE_VMID, name="x")
    with pytest.raises(ConflictError):
        ts._prepare_create(sess, owner, data)
    assert sess.exec(select(VMTemplate)).all() == []


def test_prepare_create_allows_reclaimed_quick_practice_machine(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """練習回收完卻留下的機器不再受這條擋（與單台刪除的判斷一致）。"""
    owner = _user()
    _find(monkeypatch, {PVE_VMID: {}})
    _quick_practice_machine(
        sess, vmid=PVE_VMID, user_id=owner.id, status="reclaimed"
    )
    template = ts._prepare_create(
        sess, owner, VMTemplateCreate(source_vmid=PVE_VMID, name="x")
    )
    assert template.status == VMTemplateStatus.creating


def test_prepare_retry_rejects_live_quick_practice_machine(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    _find(monkeypatch, {PVE_VMID: {}})
    _quick_practice_machine(sess, vmid=PVE_VMID, user_id=owner.id)
    with pytest.raises(ConflictError):
        ts._prepare_retry(sess, owner, template.id)
    sess.refresh(template)
    assert template.status == VMTemplateStatus.failed


@pytest.mark.parametrize(
    "task_type",
    ["resource.reset", "resource.backup", "resource.restore"],
    ids=["reset", "backup", "restore"],
)
def test_prepare_create_rejects_machine_with_active_task(
    sess: Session, monkeypatch: pytest.MonkeyPatch, task_type: str
) -> None:
    """重置／備份／還原任務進行中不能轉成範本，兩邊會搶同一台機器。"""
    owner = _user()
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    sess.add(
        TaskRecord(
            task_type=task_type,
            user_id=owner.id,
            payload={"vmid": PVE_VMID},
            status=TaskRecordStatus.queued,
        )
    )
    sess.commit()
    data = VMTemplateCreate(source_vmid=PVE_VMID, name="x")
    with pytest.raises(ConflictError) as excinfo:
        ts._prepare_create(sess, owner, data)
    assert excinfo.value.message == t("template.machineTaskRunning")
    assert sess.exec(select(VMTemplate)).all() == []


def test_prepare_retry_rejects_machine_with_active_task(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    sess.add(
        TaskRecord(
            task_type="resource.backup",
            user_id=owner.id,
            payload={"vmid": PVE_VMID},
            status=TaskRecordStatus.running,
        )
    )
    sess.commit()
    with pytest.raises(ConflictError):
        ts._prepare_retry(sess, owner, template.id)
    sess.refresh(template)
    assert template.status == VMTemplateStatus.failed


def _record_gpu_guard(
    monkeypatch: pytest.MonkeyPatch, session: Session, *, applying: bool
) -> list[str]:
    """記下拿交易鎖、查顯卡調整套用中、rollback、建立／更新範本列的順序。"""
    order: list[str] = []
    monkeypatch.setattr(
        ts.reset_service,
        "_lock_reset_enqueue",
        lambda _s, vmid: order.append(f"lock:{vmid}"),
    )

    def is_applying(_s: Session, vmid: int) -> bool:
        order.append(f"applying:{vmid}")
        return applying

    monkeypatch.setattr(ts.gpu_change_guard, "is_applying", is_applying)
    real_rollback = session.rollback

    def rollback() -> None:
        order.append("rollback")
        real_rollback()

    monkeypatch.setattr(session, "rollback", rollback)
    real_create = ts.template_repo.create_template
    real_touch = ts.template_repo.touch

    def create_template(**kwargs: Any) -> VMTemplate:
        order.append("create_template")
        return real_create(**kwargs)

    def touch(**kwargs: Any) -> VMTemplate:
        order.append(f"touch:{kwargs['template'].status.value}")
        return real_touch(**kwargs)

    monkeypatch.setattr(ts.template_repo, "create_template", create_template)
    monkeypatch.setattr(ts.template_repo, "touch", touch)
    return order


@pytest.mark.parametrize("applying", [True, False], ids=["gpu-applying", "idle"])
def test_prepare_create_waits_for_gpu_change_apply(
    sess: Session, monkeypatch: pytest.MonkeyPatch, applying: bool
) -> None:
    """顯卡調整套用中不能轉成範本：在交易鎖裡查，擋下時先放鎖、不建範本列；
    沒在套用時，鎖一直拿到建立範本列（creating）那次 commit。"""
    owner = _user()
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    order = _record_gpu_guard(monkeypatch, sess, applying=applying)
    data = VMTemplateCreate(source_vmid=PVE_VMID, name="x")

    if applying:
        with pytest.raises(ConflictError) as excinfo:
            ts._prepare_create(sess, owner, data)
        assert excinfo.value.message == t("gpu_change.applying")
        assert order == [f"lock:{PVE_VMID}", f"applying:{PVE_VMID}", "rollback"]
        assert sess.exec(select(VMTemplate)).all() == []
        return

    template = ts._prepare_create(sess, owner, data)
    assert template.status == VMTemplateStatus.creating
    assert order == [f"lock:{PVE_VMID}", f"applying:{PVE_VMID}", "create_template"]


@pytest.mark.parametrize("applying", [True, False], ids=["gpu-applying", "idle"])
def test_prepare_retry_waits_for_gpu_change_apply(
    sess: Session, monkeypatch: pytest.MonkeyPatch, applying: bool
) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    order = _record_gpu_guard(monkeypatch, sess, applying=applying)

    if applying:
        with pytest.raises(ConflictError) as excinfo:
            ts._prepare_retry(sess, owner, template.id)
        assert excinfo.value.message == t("gpu_change.applying")
        assert order == [f"lock:{PVE_VMID}", f"applying:{PVE_VMID}", "rollback"]
        sess.refresh(template)
        assert template.status == VMTemplateStatus.failed
        return

    result, record = ts._prepare_retry(sess, owner, template.id)
    assert record is None
    assert result.status == VMTemplateStatus.creating
    assert order == [f"lock:{PVE_VMID}", f"applying:{PVE_VMID}", "touch:creating"]


async def test_enqueue_convert_failure_marks_template_failed(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess, status=VMTemplateStatus.creating)

    async def boom(**kwargs: Any) -> Any:
        raise RuntimeError("redis down")

    monkeypatch.setattr(ts, "enqueue_task", boom)
    with pytest.raises(RuntimeError):
        await ts._enqueue_convert(session=sess, user=_user(), template=template)
    sess.refresh(template)
    assert template.status == VMTemplateStatus.failed
    assert "redis down" in (template.error_message or "")


def _mining_incident(
    session: Session,
    *,
    vmid: int,
    status: MiningIncidentStatus,
    user_id: uuid.UUID | None = None,
) -> MiningIncident:
    incident = MiningIncident(
        vmid=vmid,
        user_id=user_id or uuid.uuid4(),
        node="pve1",
        resource_type="qemu",
        avg_cpu=97.5,
        window_hours=6,
        status=status,
        detected_at=datetime.now(UTC),
    )
    session.add(incident)
    session.commit()
    return incident


@pytest.mark.parametrize(
    "status", [MiningIncidentStatus.detected, MiningIncidentStatus.suspended]
)
def test_prepare_create_rejects_machine_with_open_mining_incident(
    sess: Session, monkeypatch: pytest.MonkeyPatch, status: MiningIncidentStatus
) -> None:
    """有未結挖礦事件（detected 也算）不能轉範本：轉換會刪掉 Resource 列，
    事件卻不跟著結案，擁有者能克隆出沒有事件的新機。"""
    owner = _user()
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    _mining_incident(sess, vmid=PVE_VMID, status=status, user_id=owner.id)
    with pytest.raises(ConflictError) as excinfo:
        ts._prepare_create(
            sess, owner, VMTemplateCreate(source_vmid=PVE_VMID, name="x")
        )
    assert excinfo.value.message == t(
        "template.sourceVmHasOpenMiningIncident", vmid=PVE_VMID
    )
    assert sess.exec(select(VMTemplate)).all() == []


@pytest.mark.parametrize(
    "status", [MiningIncidentStatus.detected, MiningIncidentStatus.suspended]
)
def test_prepare_retry_rejects_machine_with_open_mining_incident(
    sess: Session, monkeypatch: pytest.MonkeyPatch, status: MiningIncidentStatus
) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    _mining_incident(sess, vmid=PVE_VMID, status=status, user_id=owner.id)
    with pytest.raises(ConflictError) as excinfo:
        ts._prepare_retry(sess, owner, template.id)
    assert excinfo.value.message == t(
        "template.sourceVmHasOpenMiningIncident", vmid=PVE_VMID
    )
    sess.refresh(template)
    assert template.status == VMTemplateStatus.failed


def _update_temp_machine(
    session: Session, *, vmid: int, user_id: uuid.UUID
) -> VMTemplate:
    """把 vmid 登記成範本 A 更新循環的暫存母機，回傳範本 A。"""
    _resource(
        session,
        vmid=vmid,
        user_id=user_id,
        environment_type=ts.UPDATE_TEMP_ENVIRONMENT_TYPE,
    )
    return _template(
        session,
        pve_vmid=vmid + 100,
        owner_id=user_id,
        status=VMTemplateStatus.updating,
        source_vmid=vmid,
    )


def test_prepare_create_rejects_update_cycle_temp_vm(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """更新循環的暫存母機不能再轉成另一個範本，否則正在更新的範本
    完成不了（Resource 列被轉換刪掉）。"""
    owner = _user()
    _update_temp_machine(sess, vmid=PVE_VMID, user_id=owner.id)
    _find(monkeypatch, {PVE_VMID: {}})
    with pytest.raises(ConflictError) as excinfo:
        ts._prepare_create(
            sess, owner, VMTemplateCreate(source_vmid=PVE_VMID, name="x")
        )
    assert "完成更新" in excinfo.value.message
    # 只有更新中的範本 A，沒有新建的範本列
    assert len(sess.exec(select(VMTemplate)).all()) == 1


def test_prepare_retry_rejects_update_cycle_temp_vm(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    _update_temp_machine(sess, vmid=PVE_VMID, user_id=owner.id)
    _find(monkeypatch, {PVE_VMID: {}})
    with pytest.raises(ConflictError):
        ts._prepare_retry(sess, owner, template.id)
    sess.refresh(template)
    assert template.status == VMTemplateStatus.failed


def test_prepare_create_closes_stale_failed_template_for_reused_vmid(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """failed 範本的母機刪掉、VMID 配給新機器後，新擁有者可以轉範本：
    舊的 failed 列要先結案成 deleted，不擋新列。"""
    owner = _user()
    stale = _template(sess, owner_id=uuid.uuid4(), status=VMTemplateStatus.failed)
    resource = _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    resource.created_at = stale.created_at + timedelta(days=1)
    sess.add(resource)
    sess.commit()
    _find(monkeypatch, {PVE_VMID: {}})
    template = ts._prepare_create(
        sess, owner, VMTemplateCreate(source_vmid=PVE_VMID, name="new")
    )
    assert template.status == VMTemplateStatus.creating
    sess.refresh(stale)
    assert stale.status == VMTemplateStatus.deleted


def test_prepare_create_keeps_failed_template_when_mother_still_exists(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """母機還在（Resource 建立時間比 failed 範本早）時維持 409，讓擁有者
    走重試，而不是新建一列。"""
    owner = _user()
    stale = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    resource = _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    resource.created_at = stale.created_at - timedelta(days=1)
    sess.add(resource)
    sess.commit()
    _find(monkeypatch, {PVE_VMID: {}})
    with pytest.raises(ConflictError) as excinfo:
        ts._prepare_create(
            sess, owner, VMTemplateCreate(source_vmid=PVE_VMID, name="x")
        )
    assert excinfo.value.message == t(
        "template.vmidAlreadyRegistered", vmid=PVE_VMID
    )
    sess.refresh(stale)
    assert stale.status == VMTemplateStatus.failed


def test_prepare_create_closes_trashed_failed_template_for_reused_vmid(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """failed 範本在回收桶裡、VMID 已被新機器接走時一樣要結案，
    不能回「找不到來源機器」。"""
    owner = _user()
    stale = _template(sess, owner_id=uuid.uuid4(), status=VMTemplateStatus.failed)
    stale.trashed_at = datetime.now(UTC)
    sess.add(stale)
    sess.commit()
    resource = _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    resource.created_at = stale.created_at + timedelta(days=1)
    sess.add(resource)
    sess.commit()
    _find(monkeypatch, {PVE_VMID: {}})
    template = ts._prepare_create(
        sess, owner, VMTemplateCreate(source_vmid=PVE_VMID, name="new")
    )
    assert template.status == VMTemplateStatus.creating
    sess.refresh(stale)
    assert stale.status == VMTemplateStatus.deleted
    # 結案時也要離開回收桶，否則到期永久刪除會再用舊的 pve_vmid 刪新範本的母機
    assert stale.trashed_at is None
    from app.services.recycle_bin.handlers.templates import TemplateHandler

    assert all(
        entry.item_id != str(stale.id)
        for entry in TemplateHandler().list_entries(sess)
    )


def test_prepare_retry_rejects_source_in_recycle_bin(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重試轉換也要擋回收桶裡的母機（管理員也一樣）：只用 session.get
    查不到回收桶的列，非管理員才擋得住。"""
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    resource = _resource(sess, vmid=PVE_VMID, user_id=owner.id)
    resource.trashed_at = datetime.now(UTC)
    sess.add(resource)
    sess.commit()
    _find(monkeypatch, {PVE_VMID: {}})
    with pytest.raises(NotFoundError) as excinfo:
        ts._prepare_retry(sess, _user("admin"), template.id)
    assert excinfo.value.message == t(
        "template.sourceVmNotFound", vmid=PVE_VMID
    )
    sess.refresh(template)
    assert template.status == VMTemplateStatus.failed


def _trash_source_on_lock(
    monkeypatch: pytest.MonkeyPatch, engine: Engine, sess: Session
) -> list[bool]:
    """拿交易鎖的當下用另一個 Session 把來源移進回收桶。

    模擬另一個請求在首次檢查與拿鎖之間寫入回收桶標記：另一個 Session 的
    commit 必須讓鎖內重查看到，而不是改同一個 session 裡的物件。
    """
    rollbacks: list[bool] = []
    real_rollback = sess.rollback

    def rollback() -> None:
        rollbacks.append(True)
        real_rollback()

    monkeypatch.setattr(sess, "rollback", rollback)

    def lock(_session: Session, vmid: int) -> None:
        assert vmid == PVE_VMID
        with Session(engine) as other:
            trashed = get_with_trashed(other, Resource, PVE_VMID)
            assert trashed is not None
            trashed.trashed_at = datetime.now(UTC)
            other.add(trashed)
            other.commit()

    monkeypatch.setattr(ts.reset_service, "_lock_reset_enqueue", lock)
    return rollbacks


def test_prepare_create_rechecks_trash_after_lock(
    file_sess: Session, file_eng: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """首次檢查通過後、拿鎖之前被另一個請求移進回收桶，鎖內重查要擋下並先放鎖。"""
    owner = _user()
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(file_sess, vmid=PVE_VMID, user_id=owner.id)
    rollbacks = _trash_source_on_lock(monkeypatch, file_eng, file_sess)
    with pytest.raises(NotFoundError) as excinfo:
        ts._prepare_create(
            file_sess, owner, VMTemplateCreate(source_vmid=PVE_VMID, name="x")
        )
    assert excinfo.value.message == t(
        "template.sourceVmNotFound", vmid=PVE_VMID
    )
    assert rollbacks
    assert file_sess.exec(select(VMTemplate)).all() == []


def test_prepare_retry_rechecks_trash_after_lock(
    file_sess: Session, file_eng: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重試轉換鎖內重查也要擋回收桶裡的母機，並先放鎖。"""
    owner = _user()
    template = _template(file_sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(file_sess, vmid=PVE_VMID, user_id=owner.id)
    rollbacks = _trash_source_on_lock(monkeypatch, file_eng, file_sess)
    with pytest.raises(NotFoundError) as excinfo:
        ts._prepare_retry(file_sess, owner, template.id)
    assert excinfo.value.message == t(
        "template.sourceVmNotFound", vmid=PVE_VMID
    )
    assert rollbacks
    file_sess.refresh(template)
    assert template.status == VMTemplateStatus.failed


def _record_lock_order(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> tuple[list[str], Any]:
    """記錄 FOR UPDATE 查詢與 advisory lock 的相對順序。

    刪除路徑是先拿 advisory lock、再鎖資源列；轉範本這邊也要一樣，
    否則查 PVE 的空窗會卡住別人更新資源列、還可能和刪除路徑死結。
    """
    from sqlalchemy import event

    events: list[str] = []

    def _record(state: Any) -> None:
        if getattr(state.statement, "_for_update_arg", None) is not None:
            events.append("for_update")

    event.listen(session, "do_orm_execute", _record)

    def _advisory(_session: Session, vmid: int) -> None:
        assert vmid == PVE_VMID
        events.append("advisory")

    monkeypatch.setattr(ts.reset_service, "_lock_reset_enqueue", _advisory)
    return events, _record


def _assert_lock_order(events: list[str]) -> None:
    assert events.count("advisory") == 1
    advisory_at = events.index("advisory")
    assert "for_update" not in events[:advisory_at]
    assert "for_update" in events[advisory_at + 1 :]


def test_prepare_create_locks_row_only_after_advisory_lock(
    file_sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """建立範本時資源列的鎖定查詢只能出現在 advisory lock 之後。"""
    from sqlalchemy import event

    owner = _user()
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(file_sess, vmid=PVE_VMID, user_id=owner.id)
    events, listener = _record_lock_order(monkeypatch, file_sess)
    try:
        template = ts._prepare_create(
            file_sess, owner, VMTemplateCreate(source_vmid=PVE_VMID, name="x")
        )
    finally:
        event.remove(file_sess, "do_orm_execute", listener)
    assert template.status == VMTemplateStatus.creating
    _assert_lock_order(events)


def test_prepare_retry_locks_row_only_after_advisory_lock(
    file_sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重試轉換時資源列的鎖定查詢只能出現在 advisory lock 之後。"""
    from sqlalchemy import event

    owner = _user()
    template = _template(file_sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    _find(monkeypatch, {PVE_VMID: {}})
    _resource(file_sess, vmid=PVE_VMID, user_id=owner.id)
    events, listener = _record_lock_order(monkeypatch, file_sess)
    try:
        result, _record = ts._prepare_retry(file_sess, owner, template.id)
    finally:
        event.remove(file_sess, "do_orm_execute", listener)
    assert result.status == VMTemplateStatus.creating
    _assert_lock_order(events)


def test_prepare_retry_requires_failed_status(sess: Session) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    with pytest.raises(ConflictError):
        ts._prepare_retry(sess, owner, template.id)


def test_prepare_retry_source_gone(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    _find(monkeypatch, {})
    with pytest.raises(NotFoundError):
        ts._prepare_retry(sess, owner, template.id)


def test_prepare_retry_already_converted_records_password_settable(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _user()
    template = _template(
        sess,
        owner_id=owner.id,
        status=VMTemplateStatus.failed,
        password_settable=False,
    )
    _find(monkeypatch, {PVE_VMID: {"template": 1}})
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: True)
    result, record = ts._prepare_retry(sess, owner, template.id)
    assert result.status == VMTemplateStatus.ready
    assert result.password_settable is True
    assert isinstance(record, TaskRecord)


# ---------------------------------------------------------------------------
# 附件
# ---------------------------------------------------------------------------


def test_get_manual_for_cloned_resource_without_registered_template(
    sess: Session,
) -> None:
    _resource(sess, vmid=300, user_id=uuid.uuid4(), template_id=12345)
    assert ts.get_manual_for_cloned_resource(session=sess, vmid=300) == (None, [])


def _updated_template_with_history(
    sess: Session, *, old_vmid: int, new_vmid: int
) -> VMTemplate:
    """範本已從 old_vmid 更新到 new_vmid，克隆機仍記舊 VMID，更新任務
    紀錄留著 old_pve_vmid 與範本列的 id。"""
    resource_created = datetime(2026, 1, 1, tzinfo=UTC)
    _resource(
        sess,
        vmid=302,
        user_id=uuid.uuid4(),
        template_id=old_vmid,
    )
    resource = sess.get(Resource, 302)
    assert resource is not None
    resource.created_at = resource_created
    sess.add(resource)
    sess.commit()
    template = _template(sess, pve_vmid=new_vmid, version=2)
    template.created_at = datetime(2025, 12, 31, tzinfo=UTC)
    sess.add(template)
    sess.commit()
    sess.add(
        TaskRecord(
            task_type=ts.TASK_UPDATE_CONVERT,
            user_id=uuid.uuid4(),
            template_id=template.id,
            payload={
                "old_pve_vmid": old_vmid,
                "temp_vmid": new_vmid,
                "resource_type": "qemu",
                "node": "pve1",
            },
            status=TaskRecordStatus.succeeded,
            created_at=datetime(2026, 1, 2, tzinfo=UTC),
        )
    )
    sess.commit()
    return template


def test_manual_lookup_follows_template_after_update(sess: Session) -> None:
    """範本更新後 pve_vmid 已換掉，既有克隆機仍應拿得到同一列範本的手冊。"""
    template = _updated_template_with_history(
        sess, old_vmid=PVE_VMID, new_vmid=1234
    )
    attachment = _attachment(sess, template)
    found, attachments = ts.get_manual_for_cloned_resource(session=sess, vmid=302)
    assert found is not None and found.id == template.id
    assert [a.id for a in attachments] == [attachment.id]


def test_manual_lookup_ignores_later_template_reusing_old_vmid(
    sess: Session,
) -> None:
    """舊 VMID 之後被別的範本接走時，不可對到那個範本的手冊。"""
    template = _updated_template_with_history(
        sess, old_vmid=PVE_VMID, new_vmid=1234
    )
    _template(sess, pve_vmid=PVE_VMID, name="other")
    attachment = _attachment(sess, template)
    found, attachments = ts.get_manual_for_cloned_resource(session=sess, vmid=302)
    assert found is not None and found.id == template.id
    assert [a.id for a in attachments] == [attachment.id]


def test_manual_lookup_prefers_update_history_over_earlier_template(
    sess: Session,
) -> None:
    """舊 VMID 被比機器還早建立的範本接走時，仍要依更新歷史回來源範本。"""
    template = _updated_template_with_history(
        sess, old_vmid=PVE_VMID, new_vmid=1234
    )
    other = _template(sess, pve_vmid=PVE_VMID, name="other")
    other.created_at = datetime(2025, 12, 1, tzinfo=UTC)
    sess.add(other)
    sess.commit()
    attachment = _attachment(sess, template)
    found, attachments = ts.get_manual_for_cloned_resource(session=sess, vmid=302)
    assert found is not None and found.id == template.id
    assert [a.id for a in attachments] == [attachment.id]


def test_manual_lookup_returns_none_when_history_source_deleted(
    sess: Session,
) -> None:
    """更新歷史指向的來源範本已刪除時不可退回以舊 VMID 直接查到別的範本。"""
    template = _updated_template_with_history(
        sess, old_vmid=PVE_VMID, new_vmid=1234
    )
    template.status = VMTemplateStatus.deleted
    sess.add(template)
    sess.commit()
    other = _template(sess, pve_vmid=PVE_VMID, name="other")
    other.created_at = datetime(2025, 12, 1, tzinfo=UTC)
    sess.add(other)
    sess.commit()
    assert ts.get_manual_for_cloned_resource(session=sess, vmid=302) == (None, [])


def test_get_manual_attachment_for_cloned_resource(
    sess: Session, files_dir: Path
) -> None:
    # 沒有來源範本
    with pytest.raises(NotFoundError):
        ts.get_manual_attachment_for_cloned_resource(
            session=sess, vmid=301, attachment_id=uuid.uuid4()
        )
    template = _template(sess)
    _resource(sess, vmid=302, user_id=uuid.uuid4(), template_id=PVE_VMID)
    attachment = _attachment(sess, template)
    # 範本有但附件 id 不符
    with pytest.raises(NotFoundError):
        ts.get_manual_attachment_for_cloned_resource(
            session=sess, vmid=302, attachment_id=uuid.uuid4()
        )
    # 紀錄在但實體檔不見
    with pytest.raises(NotFoundError):
        ts.get_manual_attachment_for_cloned_resource(
            session=sess, vmid=302, attachment_id=attachment.id
        )
    template_files.save_attachment(template.id, attachment.id, b"abc")
    path, found = ts.get_manual_attachment_for_cloned_resource(
        session=sess, vmid=302, attachment_id=attachment.id
    )
    assert path.read_bytes() == b"abc"
    assert found.id == attachment.id


def test_add_attachment_rejects_blank_filename(sess: Session) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    with pytest.raises(BadRequestError):
        ts.add_attachment(
            session=sess,
            user=owner,
            template_id=template.id,
            filename="\r\n",
            content_type=None,
            data=b"x",
        )


def test_add_attachment_saves_file_and_row(sess: Session, files_dir: Path) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    attachment = ts.add_attachment(
        session=sess,
        user=owner,
        template_id=template.id,
        filename="../manual.PDF",
        content_type="",
        data=b"hello",
    )
    assert attachment.filename == "manual.PDF"
    assert attachment.content_type is None
    assert attachment.size_bytes == 5
    assert (files_dir / str(template.id) / str(attachment.id)).read_bytes() == b"hello"


def test_add_attachment_counts_trashed_files_toward_limit(
    sess: Session, files_dir: Path
) -> None:
    """刪掉的附件還在回收桶裡（檔案留 30 天），數量上限要算進去，
    不能刪掉再上傳繞過上限。"""
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    for index in range(template_files.ATTACHMENT_MAX_COUNT):
        attachment = _attachment(sess, template, name=f"a{index}.pdf")
        attachment.trashed_at = datetime.now(UTC)
        sess.add(attachment)
    sess.commit()
    # 全部都在回收桶裡、看得見的列是 0 個，仍要擋
    with pytest.raises(BadRequestError) as excinfo:
        ts.add_attachment(
            session=sess,
            user=owner,
            template_id=template.id,
            filename="new.pdf",
            content_type="application/pdf",
            data=b"x",
        )
    assert excinfo.value.message == t(
        "template.attachmentLimitReachedWithTrash",
        limit=template_files.ATTACHMENT_MAX_COUNT,
    )


def test_add_attachment_truncates_overlong_content_type(
    sess: Session, files_dir: Path
) -> None:
    """上傳端自稱的 content_type 超過欄位上限 100 字時要截斷，
    不能寫檔後在 commit 失敗留下孤兒檔。"""
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    attachment = ts.add_attachment(
        session=sess,
        user=owner,
        template_id=template.id,
        filename="manual.pdf",
        content_type="x" * 150,
        data=b"hello",
    )
    assert attachment.content_type == "x" * 100


def test_add_attachment_removes_file_when_commit_fails(
    sess: Session, files_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """檔案寫好但資料列沒寫進去時，要刪掉剛寫的檔案再把例外往外拋。"""
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    monkeypatch.setattr(
        sess, "commit", _raise(RuntimeError("db write failed"))
    )
    with pytest.raises(RuntimeError, match="db write failed"):
        ts.add_attachment(
            session=sess,
            user=owner,
            template_id=template.id,
            filename="manual.pdf",
            content_type="application/pdf",
            data=b"hello",
        )
    assert sess.exec(select(TemplateAttachment)).all() == []
    assert [p for p in files_dir.rglob("*") if p.is_file()] == []


def test_get_attachment_for_download(sess: Session, files_dir: Path) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    other = _template(sess, pve_vmid=901, owner_id=owner.id)
    foreign = _attachment(sess, other)
    attachment = _attachment(sess, template)
    with pytest.raises(NotFoundError):
        ts.get_attachment_for_download(
            session=sess,
            user=owner,
            template_id=template.id,
            attachment_id=foreign.id,
        )
    with pytest.raises(NotFoundError):
        ts.get_attachment_for_download(
            session=sess,
            user=owner,
            template_id=template.id,
            attachment_id=attachment.id,
        )
    template_files.save_attachment(template.id, attachment.id, b"data")
    path, found = ts.get_attachment_for_download(
        session=sess, user=owner, template_id=template.id, attachment_id=attachment.id
    )
    assert path.read_bytes() == b"data"
    assert found.id == attachment.id


def test_remove_attachment(sess: Session, files_dir: Path) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    with pytest.raises(NotFoundError):
        ts.remove_attachment(
            session=sess,
            user=owner,
            template_id=template.id,
            attachment_id=uuid.uuid4(),
        )
    attachment = _attachment(sess, template)
    template_files.save_attachment(template.id, attachment.id, b"x")
    template_id, attachment_id = template.id, attachment.id
    ts.remove_attachment(
        session=sess, user=owner, template_id=template_id, attachment_id=attachment_id
    )
    # 移進資源回收桶：一般查詢看不到，紀錄與檔案都留著，30 天內還原得回來
    # （先清 identity map：已載入的物件 session.get 不經過回收桶的過濾）
    sess.expunge_all()
    assert sess.get(TemplateAttachment, attachment_id) is None
    trashed = get_with_trashed(sess, TemplateAttachment, attachment_id)
    assert trashed is not None
    assert trashed.trashed_by_id == owner.id
    assert template_files.attachment_path(template_id, attachment_id) is not None

    # 永久刪除才刪紀錄與檔案
    ts.purge_attachment(sess, trashed)
    assert get_with_trashed(sess, TemplateAttachment, attachment_id) is None
    assert template_files.attachment_path(template_id, attachment_id) is None


# ---------------------------------------------------------------------------
# 刪除前檢查
# ---------------------------------------------------------------------------


def test_prepare_delete_blocks_during_update_cycle(sess: Session) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.updating)
    with pytest.raises(ConflictError):
        ts.delete_template(session=sess, user=owner, template_id=template.id)
    # 擋下來時沒有進資源回收桶
    assert template.trashed_at is None
    # 永久刪除（真的排 PVE 工作）前也會再檢查一次
    with pytest.raises(ConflictError):
        ts.purge_template(session=sess, template=template, actor_id=owner.id)


def test_prepare_delete_blocks_on_open_batch_jobs(sess: Session) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    for params, status in (
        ({"vm_template_id": str(template.id)}, BatchProvisionJobStatus.running),
        ({"vm_template_id": str(uuid.uuid4())}, BatchProvisionJobStatus.pending),
        ({}, BatchProvisionJobStatus.approved),
    ):
        sess.add(
            BatchProvisionJob(
                teaching_class_id=uuid.uuid4(),
                resource_type="qemu",
                hostname_prefix="lab",
                template_params=params,
                status=status,
                created_at=datetime.now(UTC),
            )
        )
    sess.commit()
    assert ts._open_batch_job_count(sess, template.id) == 1
    with pytest.raises(ConflictError):
        ts.delete_template(session=sess, user=owner, template_id=template.id)
    assert template.trashed_at is None


# ---------------------------------------------------------------------------
# 更新循環的請求端校驗
# ---------------------------------------------------------------------------


def test_is_update_temp_vm_edge_cases(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        ts._is_update_temp_vm(
            sess, owner_id=None, pve_vmid=PVE_VMID, temp_vmid=PVE_VMID
        )
        is False
    )
    _find(monkeypatch, {})
    assert (
        ts._is_update_temp_vm(
            sess, owner_id=None, pve_vmid=PVE_VMID, temp_vmid=TEMP_VMID
        )
        is False
    )
    _find(monkeypatch, {TEMP_VMID: {"template": 1}})
    assert (
        ts._is_update_temp_vm(
            sess, owner_id=None, pve_vmid=PVE_VMID, temp_vmid=TEMP_VMID
        )
        is False
    )
    # 範本沒有擁有者，但這個 VMID 已有資源紀錄（被別人接走）
    _resource(sess, vmid=TEMP_VMID, user_id=uuid.uuid4())
    assert (
        ts._is_update_temp_vm(
            sess, owner_id=None, pve_vmid=PVE_VMID, temp_vmid=TEMP_VMID
        )
        is False
    )


def test_is_update_temp_vm_propagates_connection_unavailable(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """連線列不出清單時不可回 False。

    非嚴格查詢會把連不上那條連線上的暫存母機當成不存在，取消更新會刪
    掉平台紀錄卻把機器留在 PVE；嚴格查詢拋出例外讓任務失敗、範本留在
    updating 可重試。
    """
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        _raise(ts.proxmox_ops.ProxmoxConnectionUnavailableError("connection down")),
    )
    with pytest.raises(ts.proxmox_ops.ProxmoxConnectionUnavailableError):
        ts._is_update_temp_vm(
            sess, owner_id=None, pve_vmid=PVE_VMID, temp_vmid=TEMP_VMID
        )


def test_prepare_update_start_requires_ready(sess: Session) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.failed)
    with pytest.raises(ConflictError):
        ts._prepare_update_start(sess, owner, template.id)


def test_prepare_update_finish_guards(sess: Session) -> None:
    owner = _user()
    ready = _template(sess, owner_id=owner.id)
    with pytest.raises(ConflictError):
        ts._prepare_update_finish(sess, owner, ready.id)
    no_clone = _template(
        sess,
        pve_vmid=901,
        owner_id=owner.id,
        status=VMTemplateStatus.updating,
        source_vmid=None,
    )
    with pytest.raises(ConflictError):
        ts._prepare_update_finish(sess, owner, no_clone.id)


def test_prepare_update_cancel_requires_updating(sess: Session) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    with pytest.raises(ConflictError):
        ts._prepare_update_cancel(sess, owner, template.id)


# ---------------------------------------------------------------------------
# 停機、cloud-init 重設與偵測
# ---------------------------------------------------------------------------


def _record_control(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    actions: list[str] = []
    monkeypatch.setattr(ts.proxmox_ops, "get_status", lambda *a: {"status": "running"})
    monkeypatch.setattr(
        ts.proxmox_ops,
        "control",
        lambda node, vmid, rtype, action: actions.append(action),
    )
    return actions


def test_ensure_stopped_graceful_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    actions = _record_control(monkeypatch)
    monkeypatch.setattr(ts, "_wait_until_stopped", lambda *a: True)
    ts._ensure_stopped("pve1", PVE_VMID, "qemu")
    assert actions == ["shutdown"]


def test_ensure_stopped_force_stop_then_gives_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actions = _record_control(monkeypatch)
    monkeypatch.setattr(ts, "_wait_until_stopped", lambda *a: False)
    with pytest.raises(RuntimeError):
        ts._ensure_stopped("pve1", PVE_VMID, "qemu")
    assert actions == ["shutdown", "stop"]


def test_ensure_stopped_shutdown_task_failed_falls_back_to_force_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 租約內 control("shutdown") 等任務：任務以非 OK 結束時要先查狀態，
    # 還沒停就改用強制 stop，而不是直接失敗。
    actions: list[str] = []

    def control(node: str, vmid: int, rtype: str, action: str) -> None:
        actions.append(action)
        if action == "shutdown":
            raise PveTaskFailedError("powerdown task failed")

    monkeypatch.setattr(ts.proxmox_ops, "get_status", lambda *a: {"status": "running"})
    monkeypatch.setattr(ts.proxmox_ops, "control", control)
    waits = iter([False, True])
    monkeypatch.setattr(ts, "_wait_until_stopped", lambda *a: next(waits))

    ts._ensure_stopped("pve1", PVE_VMID, "qemu")
    assert actions == ["shutdown", "stop"]


def test_ensure_stopped_shutdown_task_failed_but_already_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actions: list[str] = []

    def control(node: str, vmid: int, rtype: str, action: str) -> None:
        actions.append(action)
        raise PveTaskFailedError("powerdown task failed")

    monkeypatch.setattr(ts.proxmox_ops, "get_status", lambda *a: {"status": "running"})
    monkeypatch.setattr(ts.proxmox_ops, "control", control)
    monkeypatch.setattr(ts, "_wait_until_stopped", lambda *a: True)

    ts._ensure_stopped("pve1", PVE_VMID, "qemu")
    assert actions == ["shutdown"]


def test_ensure_stopped_shutdown_timeout_waits_without_force_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 任務等待逾時時任務可能還在跑：只再等它停下，不送強制 stop。
    actions = _record_control(monkeypatch)

    def control(node: str, vmid: int, rtype: str, action: str) -> None:
        actions.append(action)
        raise TimeoutError("task wait timed out")

    monkeypatch.setattr(ts.proxmox_ops, "control", control)
    monkeypatch.setattr(ts, "_wait_until_stopped", lambda *a: True)

    ts._ensure_stopped("pve1", PVE_VMID, "qemu")
    assert actions == ["shutdown"]


def test_ensure_stopped_shutdown_timeout_still_running_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actions: list[str] = []

    def control(node: str, vmid: int, rtype: str, action: str) -> None:
        actions.append(action)
        raise TimeoutError("task wait timed out")

    monkeypatch.setattr(ts.proxmox_ops, "get_status", lambda *a: {"status": "running"})
    monkeypatch.setattr(ts.proxmox_ops, "control", control)
    monkeypatch.setattr(ts, "_wait_until_stopped", lambda *a: False)

    with pytest.raises(RuntimeError):
        ts._ensure_stopped("pve1", PVE_VMID, "qemu")
    assert actions == ["shutdown"]


def test_ensure_stopped_other_shutdown_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    actions: list[str] = []

    def control(node: str, vmid: int, rtype: str, action: str) -> None:
        actions.append(action)
        raise RuntimeError("shutdown boom")

    monkeypatch.setattr(ts.proxmox_ops, "get_status", lambda *a: {"status": "running"})
    monkeypatch.setattr(ts.proxmox_ops, "control", control)

    with pytest.raises(RuntimeError, match="shutdown boom"):
        ts._ensure_stopped("pve1", PVE_VMID, "qemu")
    assert actions == ["shutdown"]


def test_describe_template_status_translates_all_statuses() -> None:
    from app.core.i18n import translate

    expected_zh = {
        VMTemplateStatus.creating: "建立中",
        VMTemplateStatus.ready: "就緒",
        VMTemplateStatus.updating: "更新中",
        VMTemplateStatus.failed: "失敗",
        VMTemplateStatus.deleted: "已刪除",
    }
    for status, expected in expected_zh.items():
        assert ts.describe_template_status(status) == expected
        assert ts.describe_template_status(status) != status.value
    # 三語鍵都存在且不回傳鍵名本身或英文 enum 值（en 的名稱與值相同是預期）。
    keys = {
        VMTemplateStatus.creating: "template.status_creating",
        VMTemplateStatus.ready: "template.status_ready",
        VMTemplateStatus.updating: "template.status_updating",
        VMTemplateStatus.failed: "template.status_failed",
        VMTemplateStatus.deleted: "template.status_deleted",
    }
    for lang in ("zh-TW", "en", "ja"):
        for status, key in keys.items():
            translated = translate(key, lang)
            assert translated != key
            if lang != "en":
                assert translated != status.value


def test_reset_cloud_init_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ts.proxmox_ops, "get_status", lambda *a: {"status": "running"})
    monkeypatch.setattr(guest, "get_osinfo_qemu", lambda node, vmid: {"id": "ubuntu"})
    monkeypatch.setattr(guest, "exec_qemu", lambda node, vmid, cmd: (1, "", " boom "))
    assert ts._reset_cloud_init_state("pve1", PVE_VMID, "qemu") is False


def test_strip_hostpci_reports_success_and_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 沒有 hostpci 與 LXC 都算成功（沒有東西要剝）
    monkeypatch.setattr(ts.proxmox_ops, "get_config", lambda *a: {})
    assert ts._strip_hostpci_for_convert("pve1", PVE_VMID, "qemu") is True
    assert ts._strip_hostpci_for_convert("pve1", PVE_VMID, "lxc") is True

    deleted: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops, "get_config", lambda *a: {"hostpci0": "0000:01:00.0"}
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "update_config",
        lambda node, vmid, rtype, **kw: deleted.append(kw),
    )
    assert ts._strip_hostpci_for_convert("pve1", PVE_VMID, "qemu") is True
    assert deleted == [{"delete": "hostpci0"}]

    # PVE 更新失敗要回傳 False（不阻擋轉換，但呼叫端要記警告）
    monkeypatch.setattr(
        ts.proxmox_ops, "update_config", _raise(RuntimeError("device busy"))
    )
    assert ts._strip_hostpci_for_convert("pve1", PVE_VMID, "qemu") is False


def test_probe_guest_cloud_init(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ts._probe_guest_cloud_init("pve1", PVE_VMID, "lxc") is None

    monkeypatch.setattr(guest, "ping_qemu_agent", lambda node, vmid: False)
    assert ts._probe_guest_cloud_init("pve1", PVE_VMID, "qemu") is None

    commands: list[list[str]] = []
    monkeypatch.setattr(guest, "ping_qemu_agent", lambda node, vmid: True)
    monkeypatch.setattr(
        guest, "get_osinfo_qemu", lambda node, vmid: {"id": "MSWindows"}
    )

    def exec_ok(node: str, vmid: int, cmd: list[str]) -> tuple[int, str, str]:
        commands.append(cmd)
        return 0, "", ""

    monkeypatch.setattr(guest, "exec_qemu", exec_ok)
    assert ts._probe_guest_cloud_init("pve1", PVE_VMID, "qemu") is True
    assert commands[-1][0] == "powershell.exe"

    monkeypatch.setattr(guest, "get_osinfo_qemu", lambda node, vmid: None)
    monkeypatch.setattr(guest, "exec_qemu", lambda node, vmid, cmd: (1, "", ""))
    assert ts._probe_guest_cloud_init("pve1", PVE_VMID, "qemu") is False

    monkeypatch.setattr(guest, "exec_qemu", _raise(RuntimeError("agent gone")))
    assert ts._probe_guest_cloud_init("pve1", PVE_VMID, "qemu") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("local:vm-1-disk-0", None),
        ("local:vm-1-disk-0,size=512M", 1),
        ("local:vm-1-disk-0,size=2049M", 3),
        ("local:vm-1-disk-0,size=2T", 2048),
        ("local:vm-1-disk-0,size=32G", 32),
        # PVE 依 format_size 寫法：沒有單位是位元組數、K 是 KiB，進位到 GB
        ("local:vm-1-disk-0,size=10", 1),
        ("local:vm-1-disk-0,size=2306048K", 3),
        ("local:vm-1-disk-0,size=10486784K", 11),
        ("local:vm-1-disk-0,size=1073741824", 1),
        ("local:vm-1-disk-0,size=2.5G", 3),
        ("local:vm-1-disk-0,size=10X", None),
    ],
)
def test_parse_disk_size_gb(raw: str, expected: int | None) -> None:
    assert ts._parse_disk_size_gb(raw) == expected


def test_detect_template_disk_gb(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ts.proxmox_ops, "get_config", lambda *a: {"rootfs": "local:subvol,size=8G"}
    )
    assert ts._detect_template_disk_gb("pve1", 1, "lxc") == 8
    monkeypatch.setattr(
        ts.proxmox_ops, "get_config", lambda *a: {"scsi0": "local:vm,size=20G"}
    )
    assert ts._detect_template_disk_gb("pve1", 1, "qemu") == 20
    monkeypatch.setattr(ts.proxmox_ops, "get_config", lambda *a: {})
    assert ts._detect_template_disk_gb("pve1", 1, "qemu") is None
    monkeypatch.setattr(ts.proxmox_ops, "get_config", _raise(RuntimeError("down")))
    assert ts._detect_template_disk_gb("pve1", 1, "qemu") is None


def test_set_template_error(sess: Session) -> None:
    ts._set_template_error(uuid.uuid4(), "ignored")  # 範本不存在直接略過
    template = _template(sess, status=VMTemplateStatus.creating)
    ts._set_template_error(template.id, "x" * 2000, status=VMTemplateStatus.failed)
    sess.refresh(template)
    assert template.status == VMTemplateStatus.failed
    assert len(template.error_message or "") == 1000


# ---------------------------------------------------------------------------
# worker：轉範本
# ---------------------------------------------------------------------------


def _convert_payload(template: VMTemplate) -> dict[str, Any]:
    return {
        "template_id": str(template.id),
        "pve_vmid": template.pve_vmid,
        "resource_type": template.resource_type,
        "node": template.node,
    }


def _stub_convert_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """轉範本任務的 PVE／網路副作用全 no-op，讓收尾的 DB 行為可測。"""
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: True)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: True)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "protect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: 40)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: True)
    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", lambda s, v: None)
    monkeypatch.setattr(
        reverse_proxy_service, "remove_reverse_proxy_rules_for_vmid", lambda s, v: None
    )
    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **kw: None
    )


def test_run_convert_task_failure_marks_failed(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess, status=VMTemplateStatus.creating)
    monkeypatch.setattr(
        ts, "_reset_cloud_init_state", _raise(RuntimeError("pve exploded"))
    )
    with pytest.raises(RuntimeError):
        ts.run_convert_task(uuid.uuid4(), _convert_payload(template))
    sess.refresh(template)
    assert template.status == VMTemplateStatus.failed
    assert template.error_message == "pve exploded"


def test_run_convert_task_blocked_by_existing_lease(sess: Session) -> None:
    """別的操作（例如重置）持有這台機器的租約時，轉換任務不能同時跑。"""
    from datetime import timedelta

    from app.repositories import resource_operation_lease as lease_repo

    template = _template(sess, status=VMTemplateStatus.creating)
    now = datetime.now(UTC)
    assert lease_repo.acquire(
        sess,
        vmid=PVE_VMID,
        operation="reset",
        owner="reset:other-worker",
        expires_at=now + timedelta(seconds=300),
        now=now,
    )
    sess.commit()
    with pytest.raises(ConflictError):
        ts.run_convert_task(uuid.uuid4(), _convert_payload(template))
    sess.refresh(template)
    assert template.status == VMTemplateStatus.creating


def _hold_lease(sess: Session, vmid: int) -> None:
    """模擬別的操作持有這台機器的租約。"""
    from datetime import timedelta

    from app.repositories import resource_operation_lease as lease_repo

    now = datetime.now(UTC)
    assert lease_repo.acquire(
        sess,
        vmid=vmid,
        operation="reset",
        owner="reset:other-worker",
        expires_at=now + timedelta(seconds=300),
        now=now,
    )
    sess.commit()


def test_run_delete_task_blocked_by_existing_lease(sess: Session) -> None:
    template = _template(sess)
    _hold_lease(sess, PVE_VMID)
    with pytest.raises(ConflictError):
        ts.run_delete_task(uuid.uuid4(), _delete_payload(template))
    sess.refresh(template)
    assert template.status == VMTemplateStatus.ready


def test_run_update_clone_task_blocked_by_existing_lease(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新機 VMID 已經被別的操作持有租約時，克隆不能同時跑。"""
    template = _template(sess, status=VMTemplateStatus.updating)
    clones = _stub_update_clone(monkeypatch)
    _hold_lease(sess, TEMP_VMID)
    with pytest.raises(ConflictError):
        ts.run_update_clone_task(uuid.uuid4(), _update_clone_payload(template, "qemu"))
    assert clones == []


def test_run_update_cancel_task_blocked_by_existing_lease(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess, status=VMTemplateStatus.updating, source_vmid=TEMP_VMID)
    monkeypatch.setattr(ts, "_is_update_temp_vm", lambda *a, **kw: True)
    stopped: list[int] = []
    monkeypatch.setattr(ts, "_ensure_stopped", lambda node, vmid, rtype: stopped.append(vmid))
    _hold_lease(sess, TEMP_VMID)
    with pytest.raises(ConflictError):
        ts.run_update_cancel_task(
            uuid.uuid4(),
            {
                "template_id": str(template.id),
                "temp_vmid": TEMP_VMID,
                "pve_vmid": PVE_VMID,
                "resource_type": "qemu",
                "node": "pve1",
            },
        )
    assert stopped == []


def test_run_update_convert_task_blocked_by_existing_lease(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """暫存母機已有別的操作持有租約時，更新收尾不能同時跑。"""
    template = _template(sess, status=VMTemplateStatus.updating, source_vmid=TEMP_VMID)
    initial_version = template.version
    initial_pve_vmid = template.pve_vmid
    monkeypatch.setattr(ts, "_is_update_temp_vm", lambda *a, **kw: True)
    reset_calls: list[tuple] = []
    monkeypatch.setattr(
        ts, "_reset_cloud_init_state", lambda *a: reset_calls.append(a)
    )
    stopped_calls: list[tuple] = []
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: stopped_calls.append(a))
    protected_calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "protect_template_guest",
        lambda *a: protected_calls.append(a),
    )
    _hold_lease(sess, TEMP_VMID)
    with pytest.raises(ConflictError):
        ts.run_update_convert_task(
            uuid.uuid4(),
            {
                "template_id": str(template.id),
                "old_pve_vmid": PVE_VMID,
                "temp_vmid": TEMP_VMID,
                "resource_type": "qemu",
                "node": "pve1",
            },
        )
    assert reset_calls == []
    assert stopped_calls == []
    assert protected_calls == []
    sess.refresh(template)
    assert template.status == VMTemplateStatus.updating
    assert template.version == initial_version
    assert template.pve_vmid == initial_pve_vmid


def test_run_convert_task_success_records_detected_values(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess, status=VMTemplateStatus.creating)
    _resource(sess, vmid=PVE_VMID, user_id=uuid.uuid4())
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: True)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: True)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: True)
    protected: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops, "protect_template_guest", lambda *a: protected.append(a)
    )
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: 40)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: True)
    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", lambda s, v: None)
    monkeypatch.setattr(
        reverse_proxy_service, "remove_reverse_proxy_rules_for_vmid", lambda s, v: None
    )
    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **kw: None
    )

    result = ts.run_convert_task(uuid.uuid4(), _convert_payload(template))

    assert result == {"vmid": PVE_VMID, "cloud_init_reset": True}
    # 平台範本：PVE 端不轉換，只把母機鎖定
    assert protected == [("pve1", PVE_VMID, "qemu")]
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.status == VMTemplateStatus.ready
    assert stored.default_disk == 40
    assert stored.password_settable is True
    assert sess.get(Resource, PVE_VMID) is None


# ---------------------------------------------------------------------------
# worker：刪除範本
# ---------------------------------------------------------------------------


def _delete_payload(template: VMTemplate) -> dict[str, Any]:
    return {
        "template_id": str(template.id),
        "pve_vmid": template.pve_vmid,
        "resource_type": "lxc",
        "node": "pve1",
    }


def test_run_delete_task_removes_pve_template_and_files(
    sess: Session, files_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess)
    _trash_template(sess, template)
    attachment = _attachment(sess, template)
    template_files.save_attachment(template.id, attachment.id, b"x")
    calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", lambda *a: calls.append(("delete", *a))
    )

    assert ts.run_delete_task(uuid.uuid4(), _delete_payload(template)) == {
        "vmid": PVE_VMID
    }

    # 平台範本的母機開著 protection，要先解除才刪得掉
    assert calls == [
        ("unprotect", "pve1", PVE_VMID, "lxc"),
        ("delete", "pve1", PVE_VMID, "lxc"),
    ]
    sess.expire_all()
    assert sess.get(VMTemplate, template.id).status == VMTemplateStatus.deleted
    assert sess.exec(select(TemplateAttachment)).all() == []
    assert not (files_dir / str(template.id)).exists()


def test_run_delete_task_skips_pve_when_vmid_reused_by_resource(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """母機已刪、VMID 被新機器沿用時，刪除範本不可刪掉那台一般機器。"""
    template = _template(sess)
    _trash_template(sess, template)
    _resource(sess, vmid=PVE_VMID, user_id=uuid.uuid4())
    calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", lambda *a: calls.append(("delete", *a))
    )
    purged: list[tuple] = []
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: purged.append(kw) or (0, []),
    )

    assert ts.run_delete_task(uuid.uuid4(), _delete_payload(template)) == {
        "vmid": PVE_VMID
    }

    assert calls == []
    assert purged == []
    sess.expire_all()
    assert sess.get(VMTemplate, template.id).status == VMTemplateStatus.deleted
    assert sess.get(Resource, PVE_VMID) is not None


def test_run_delete_task_skips_pve_when_template_already_gone(
    sess: Session, files_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts.proxmox_ops, "find_resource", _raise(NotFoundError("gone"))
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", _raise(AssertionError("must not delete"))
    )
    ts.run_delete_task(uuid.uuid4(), _delete_payload(template))
    sess.expire_all()
    assert sess.get(VMTemplate, template.id).status == VMTemplateStatus.deleted


def test_run_delete_task_failure_keeps_status(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "protect_template_guest", lambda *a: None)
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", _raise(RuntimeError("locked"))
    )
    with pytest.raises(RuntimeError):
        ts.run_delete_task(uuid.uuid4(), _delete_payload(template))
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.status == VMTemplateStatus.ready
    assert stored.error_message == "locked"


def test_run_delete_task_fails_when_connection_unavailable(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """連線列不出清單時不可誤判「母機已不存在」。

    嚴格查詢回 ProxmoxConnectionUnavailableError 時任務要失敗、範本
    移出回收桶回到清單，等連線恢復再刪，不可把範本標成 deleted 卻把
    母機留在 PVE 上。
    """
    template = _template(sess)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        _raise(ts.proxmox_ops.ProxmoxConnectionUnavailableError("connection down")),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", _raise(AssertionError("must not delete"))
    )

    with pytest.raises(ts.proxmox_ops.ProxmoxConnectionUnavailableError):
        ts.run_delete_task(uuid.uuid4(), _delete_payload(template))

    sess.expire_all()
    stored = get_with_trashed(sess, VMTemplate, template.id)
    assert stored is not None
    assert stored.status == VMTemplateStatus.ready
    assert stored.trashed_at is None
    assert stored.error_message == "connection down"


def test_run_delete_task_reprotects_on_delete_failure(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刪除失敗時把已解除的 protection 設回去。

    母機仍在 PVE 上、範本仍可用，但保護沒補回來之後，PVE 介面隨便
    誰都能刪掉母機。
    """
    template = _template(sess)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    protected: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "protect_template_guest",
        lambda *a: protected.append(a),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", _raise(RuntimeError("locked"))
    )

    with pytest.raises(RuntimeError):
        ts.run_delete_task(uuid.uuid4(), _delete_payload(template))

    assert protected == [("pve1", PVE_VMID, "lxc")]
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.status == VMTemplateStatus.ready
    assert stored.error_message == "locked"


def test_run_delete_task_reports_failed_reprotect(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重新保護也失敗時記 ERROR 並寫進錯誤訊息。"""
    template = _template(sess)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "protect_template_guest",
        _raise(RuntimeError("config write failed")),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", _raise(RuntimeError("locked"))
    )

    with pytest.raises(RuntimeError):
        ts.run_delete_task(uuid.uuid4(), _delete_payload(template))

    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.status == VMTemplateStatus.ready
    assert "locked" in (stored.error_message or "")
    assert t("template.reprotectFailed", vmid=PVE_VMID) in (
        stored.error_message or ""
    )


def test_run_delete_task_purges_backups(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """永久刪除範本後清掉母機留下的 SkyLab 備份。"""
    template = _template(sess)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "delete_resource", lambda *a: None)
    purged: list[tuple] = []
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: purged.append(kw) or (0, []),
    )

    ts.run_delete_task(uuid.uuid4(), _delete_payload(template))

    assert purged == [{"node": "pve1", "vmid": PVE_VMID, "session": None}]


def test_run_delete_task_failed_template_leaves_source_machine_alone(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """轉換失敗的範本來源仍是一般機器：刪除只結案平台紀錄，不碰 PVE。"""
    template = _template(sess, status=VMTemplateStatus.failed)
    _trash_template(sess, template)
    calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1", "name": "prod-infra"},
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", lambda *a: calls.append(("delete", *a))
    )
    purged: list[tuple] = []
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: purged.append(kw) or (0, []),
    )

    assert ts.run_delete_task(uuid.uuid4(), _delete_payload(template)) == {
        "vmid": PVE_VMID
    }

    assert calls == []
    assert purged == []
    sess.expire_all()
    assert sess.get(VMTemplate, template.id).status == VMTemplateStatus.deleted


def test_run_delete_task_deletes_pve_template_flag_machine_when_failed(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PVE 上是 template 旗標的機器就算範本狀態是失敗也能刪除。"""
    template = _template(sess, status=VMTemplateStatus.failed)
    _trash_template(sess, template)
    calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1", "template": 1},
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", lambda *a: calls.append(("delete", *a))
    )

    assert ts.run_delete_task(uuid.uuid4(), _delete_payload(template)) == {
        "vmid": PVE_VMID
    }

    assert calls == [
        ("unprotect", "pve1", PVE_VMID, "lxc"),
        ("delete", "pve1", PVE_VMID, "lxc"),
    ]
    sess.expire_all()
    assert sess.get(VMTemplate, template.id).status == VMTemplateStatus.deleted


def test_run_delete_task_skips_pve_when_live_template_shares_vmid(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """舊列已結案且同 VMID 已有新範本時，刪除任務只結案舊列，
    不可解除保護或刪除 PVE 上那台屬於新範本的母機。"""
    stale = _template(sess, status=VMTemplateStatus.deleted)
    _trash_template(sess, stale)
    live = _template(sess, name="live", status=VMTemplateStatus.ready)
    calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1", "template": 1},
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", lambda *a: calls.append(("delete", *a))
    )
    purged: list[tuple] = []
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: purged.append(kw) or (0, []),
    )

    assert ts.run_delete_task(uuid.uuid4(), _delete_payload(stale)) == {
        "vmid": PVE_VMID
    }

    assert calls == []
    assert purged == []
    sess.expire_all()
    stored_stale = get_with_trashed(sess, VMTemplate, stale.id)
    assert stored_stale is not None
    assert stored_stale.status == VMTemplateStatus.deleted
    assert stored_stale.trashed_at is None
    assert sess.get(VMTemplate, live.id).status == VMTemplateStatus.ready


def test_run_delete_task_skips_pve_for_failed_when_vmid_superseded(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """failed 範本的 VMID 已被新範本接走時（唯一索引不允許兩筆未刪除列
    同時存在，改以模擬查詢結果呈現）一樣只結案、不動 PVE。"""
    stale = _template(sess, status=VMTemplateStatus.failed)
    _trash_template(sess, stale)
    monkeypatch.setattr(ts, "_has_other_live_template", lambda *a, **kw: True)
    calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1", "template": 1},
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", lambda *a: calls.append(("delete", *a))
    )

    assert ts.run_delete_task(uuid.uuid4(), _delete_payload(stale)) == {
        "vmid": PVE_VMID
    }

    assert calls == []
    sess.expire_all()
    assert sess.get(VMTemplate, stale.id).status == VMTemplateStatus.deleted


def test_run_delete_task_fails_when_mother_moved_to_other_node(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """母機被搬到別的節點時確認不了身分：任務失敗，範本留在清單。"""
    template = _template(sess)
    _trash_template(sess, template)
    calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve2"},
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", lambda *a: calls.append(("delete", *a))
    )

    with pytest.raises(RuntimeError):
        ts.run_delete_task(uuid.uuid4(), _delete_payload(template))

    assert calls == []
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.status == VMTemplateStatus.ready
    assert stored.error_message == t(
        "template.deleteMotherNodeMismatch",
        vmid=PVE_VMID,
        registered_node="pve1",
        actual_node="pve2",
    )


def test_purge_backups_best_effort_records_pending_on_failures(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清不掉的備份要留下待重試紀錄，否則檔案會留在儲存空間上無人補清。"""
    owner_id = uuid.uuid4()
    failures = [{"storage": "backup", "volid": "backup:backup/vm-900-2026.vzdump"}]
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: (1, failures),
    )
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        backup_service,
        "record_pending_backup_purge",
        lambda **kw: recorded.append(kw) or None,
    )

    ts._purge_backups_best_effort(node="pve1", vmid=PVE_VMID, user_id=owner_id)

    assert len(recorded) == 1
    assert recorded[0]["node"] == "pve1"
    assert recorded[0]["vmid"] == PVE_VMID
    assert recorded[0]["user_id"] == owner_id
    assert recorded[0]["failures"] == failures
    assert isinstance(recorded[0]["session"], Session)


def test_purge_backups_best_effort_without_user_does_not_record_pending(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """沒有可歸屬的使用者時只記 log，不建待重試紀錄。"""
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: (0, [{"storage": "backup"}]),
    )
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        backup_service,
        "record_pending_backup_purge",
        lambda **kw: recorded.append(kw) or None,
    )

    ts._purge_backups_best_effort(node="pve1", vmid=PVE_VMID)

    assert recorded == []


def test_purge_backups_best_effort_logs_error_on_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """清備份整個失敗時要記 ERROR，不能只記 WARNING 就放過去。"""
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        _raise(RuntimeError("backup storage unreachable")),
    )
    with caplog.at_level("ERROR", logger=ts.__name__):
        ts._purge_backups_best_effort(node="pve1", vmid=PVE_VMID)
    assert any(
        record.levelname == "ERROR"
        and "Failed to purge backups of removed resource" in record.getMessage()
        for record in caplog.records
    )
    assert not any(
        record.levelname == "WARNING"
        and "Failed to purge backups of removed resource" in record.getMessage()
        for record in caplog.records
    )


def test_purge_backups_best_effort_owner_token_read_recovers_session(
    sess: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """讀 owner_token 出錯時只回滾這一步：同一個 session 之後仍能查詢與 commit。

    清不掉的備份要趁資源列還在時讀建立時間；讀取在 session 層出錯時
    （這裡用查詢執行前的自動 flush 撞唯一約束模擬）不能把呼叫端同一個
    session 的後續收尾一起毒掉。重複列要在查詢執行前才預備：begin_nested
    建立 savepoint 時會先 flush 預備中的變更，提早預備的話錯誤會在
    savepoint 外就發生。
    """
    from sqlalchemy import event

    from app.models import TrashedBackup

    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: (0, [{"storage": "backup"}]),
    )
    sess.add(
        TrashedBackup(resource_vmid=PVE_VMID, volid="nas1:backup/vm-900/old")
    )
    sess.commit()

    added: list[bool] = []

    def _add_duplicate(orm_execute_state: Any) -> None:
        if added:
            return
        added.append(True)
        sess.add(
            TrashedBackup(resource_vmid=PVE_VMID, volid="nas1:backup/vm-900/old")
        )

    event.listen(sess, "do_orm_execute", _add_duplicate)
    try:
        with caplog.at_level("WARNING", logger=ts.__name__):
            ts._purge_backups_best_effort(node="pve1", vmid=PVE_VMID, session=sess)
    finally:
        event.remove(sess, "do_orm_execute", _add_duplicate)
    assert any(
        record.levelname == "ERROR"
        and "Could not read owner token for pending backup purge" in record.getMessage()
        for record in caplog.records
    )
    assert not any(
        record.levelname == "WARNING"
        and "Could not read owner token for pending backup purge" in record.getMessage()
        for record in caplog.records
    )
    assert len(sess.exec(select(TrashedBackup)).all()) == 1
    sess.commit()


# ---------------------------------------------------------------------------
# worker：更新循環 clone／convert
# ---------------------------------------------------------------------------


@contextmanager
def _no_lock():
    yield


def _stub_update_clone(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    clones: list[tuple] = []
    monkeypatch.setattr(ts.proxmox_ops, "vmid_allocation_lock", _no_lock)
    monkeypatch.setattr(
        provisioning_service, "allocate_free_vmid", lambda session: TEMP_VMID
    )
    monkeypatch.setattr(
        ts,
        "get_proxmox_settings_for_node",
        lambda node: SimpleNamespace(pool_name="pool"),
    )
    monkeypatch.setattr(ts, "get_connection_id_for_node", lambda node: 7)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "clone_vm",
        lambda node, vmid, **kw: clones.append(("qemu", node, vmid, kw)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "clone_lxc",
        lambda node, vmid, **kw: clones.append(("lxc", node, vmid, kw)),
    )
    # 暫存母機的 IP 與網路設定在 test_template_update_clone_ip.py 用真的配發紀錄測
    monkeypatch.setattr(
        ip_management_service,
        "get_network_config_for_vm",
        lambda session: {
            "bridge_name": "vmbr0",
            "vlan_tag": None,
            "prefix_len": 24,
            "gateway": "10.0.0.1",
        },
    )
    monkeypatch.setattr(
        ip_management_service, "allocate_ip", lambda session, vmid, purpose: "10.0.0.9"
    )
    monkeypatch.setattr(ts.proxmox_ops, "update_config", lambda *a, **kw: None)
    return clones


def _update_clone_payload(template: VMTemplate, resource_type: str) -> dict[str, Any]:
    return {
        "template_id": str(template.id),
        "pve_vmid": template.pve_vmid,
        "resource_type": resource_type,
        "node": "pve1",
    }


def test_run_update_clone_task_qemu_registers_owner_resource(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_id = uuid.uuid4()
    template = _template(
        sess, owner_id=owner_id, status=VMTemplateStatus.updating, error_message="old"
    )
    clones = _stub_update_clone(monkeypatch)

    result = ts.run_update_clone_task(
        uuid.uuid4(), _update_clone_payload(template, "qemu")
    )

    assert result == {"vmid": TEMP_VMID}
    assert clones == [
        (
            "qemu",
            "pve1",
            PVE_VMID,
            {
                "newid": TEMP_VMID,
                "name": f"tpl-{PVE_VMID}-edit",
                "full": 1,
                "pool": "pool",
            },
        )
    ]
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.source_vmid == TEMP_VMID
    assert stored.error_message is None
    temp = sess.get(Resource, TEMP_VMID)
    assert temp.user_id == owner_id
    assert temp.connection_id == 7
    assert temp.environment_type == ts.UPDATE_TEMP_ENVIRONMENT_TYPE


def test_run_update_clone_task_discards_leftover_when_clone_raises(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """克隆任務成功後、後續步驟失敗時也要清掉已建出的暫存母機。

    clone_vm／clone_lxc 在 PVE 克隆任務完成後還會讀寫設定，任一步失敗
    時機器已完整建好；只把範本改回 ready 會留下帶 protection 的副本，
    而且 new_vmid 沒有寫進 template.source_vmid，取消更新也找不到它。
    """
    template = _template(sess, owner_id=uuid.uuid4(), status=VMTemplateStatus.updating)
    _stub_update_clone(monkeypatch)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "clone_vm",
        _raise(RuntimeError("pve 500 while clearing inherited marks")),
    )
    # 機器已建出：節點與名稱都對得上
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"node": "pve1", "name": f"tpl-{PVE_VMID}-edit"},
    )
    calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "delete_resource",
        lambda *a: calls.append(("delete", *a)),
    )
    released: list[int] = []
    monkeypatch.setattr(
        ip_management_service,
        "release_ip",
        lambda session, vmid, **_kw: released.append(vmid),
    )

    with pytest.raises(RuntimeError):
        ts.run_update_clone_task(
            uuid.uuid4(), _update_clone_payload(template, "qemu")
        )

    assert calls == [
        ("unprotect", "pve1", TEMP_VMID, "qemu"),
        ("delete", "pve1", TEMP_VMID, "qemu"),
    ]
    assert released == [TEMP_VMID]
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.status == VMTemplateStatus.ready
    assert stored.source_vmid is None
    assert "pve 500" in (stored.error_message or "")


def test_run_update_clone_task_reports_leftover_when_discard_fails(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """殘留清不掉時錯誤訊息要寫出 VMID，讓管理員知道要人工處理。"""
    template = _template(sess, owner_id=uuid.uuid4(), status=VMTemplateStatus.updating)
    _stub_update_clone(monkeypatch)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "clone_vm",
        _raise(RuntimeError("pve 500 while clearing inherited marks")),
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"node": "pve1", "name": f"tpl-{PVE_VMID}-edit"},
    )
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", _raise(RuntimeError("locked"))
    )
    monkeypatch.setattr(
        ip_management_service, "release_ip", lambda session, vmid, **_kw: None
    )

    with pytest.raises(RuntimeError):
        ts.run_update_clone_task(
            uuid.uuid4(), _update_clone_payload(template, "qemu")
        )

    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.status == VMTemplateStatus.ready
    assert t("template.updateCloneLeftover", vmid=TEMP_VMID) in (
        stored.error_message or ""
    )


def test_run_update_convert_task_tolerates_old_delete_failure(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_id = uuid.uuid4()
    template = _template(
        sess,
        owner_id=owner_id,
        status=VMTemplateStatus.updating,
        source_vmid=TEMP_VMID,
        password_settable=True,
    )
    _resource(
        sess,
        vmid=TEMP_VMID,
        user_id=owner_id,
        environment_type=ts.UPDATE_TEMP_ENVIRONMENT_TYPE,
    )
    monkeypatch.setattr(ts, "_is_update_temp_vm", lambda *a, **kw: True)
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: False)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: False)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "protect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", _raise(RuntimeError("has linked clones"))
    )
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: 50)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: False)

    result = ts.run_update_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(template.id),
            "old_pve_vmid": PVE_VMID,
            "temp_vmid": TEMP_VMID,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    assert result["vmid"] == TEMP_VMID
    assert "has linked clones" in result["warning"]
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.pve_vmid == TEMP_VMID
    assert stored.version == 2
    assert stored.default_disk == 50
    assert stored.password_settable is False
    assert "has linked clones" in (stored.error_message or "")
    assert sess.get(Resource, TEMP_VMID) is None


def test_run_update_convert_task_purges_old_mother_backups(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完成更新刪掉舊母機後清掉它的 SkyLab 備份。"""
    owner_id = uuid.uuid4()
    template = _template(
        sess,
        owner_id=owner_id,
        status=VMTemplateStatus.updating,
        source_vmid=TEMP_VMID,
        password_settable=True,
    )
    _resource(
        sess,
        vmid=TEMP_VMID,
        user_id=owner_id,
        environment_type=ts.UPDATE_TEMP_ENVIRONMENT_TYPE,
    )
    monkeypatch.setattr(ts, "_is_update_temp_vm", lambda *a, **kw: True)
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: False)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: False)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "protect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "delete_resource", lambda *a: None)
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: 50)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: False)
    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    purged: list[tuple] = []
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: purged.append(kw) or (0, []),
    )

    ts.run_update_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(template.id),
            "old_pve_vmid": PVE_VMID,
            "temp_vmid": TEMP_VMID,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    assert len(purged) == 2
    assert set(purged[0]) == {"node", "vmid", "session"}
    assert purged[0]["node"] == "pve1"
    assert purged[0]["vmid"] == TEMP_VMID
    assert isinstance(purged[0]["session"], Session)
    assert purged[1] == {"node": "pve1", "vmid": PVE_VMID, "session": None}


def test_run_update_convert_task_purges_temp_mother_backups(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """完成更新把暫存母機轉成新版後，清掉它在修改期間留下的備份。

    暫存母機的 Resource 列一刪，備份清單與刪除就再也沒有入口；清備份
    要在刪列之前做，且舊母機的備份也要清。
    """
    owner_id = uuid.uuid4()
    template = _template(
        sess,
        owner_id=owner_id,
        status=VMTemplateStatus.updating,
        source_vmid=TEMP_VMID,
        password_settable=True,
    )
    _resource(
        sess,
        vmid=TEMP_VMID,
        user_id=owner_id,
        environment_type=ts.UPDATE_TEMP_ENVIRONMENT_TYPE,
    )
    monkeypatch.setattr(ts, "_is_update_temp_vm", lambda *a, **kw: True)
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: False)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: False)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "protect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "delete_resource", lambda *a: None)
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: 50)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: False)
    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    purged: list[tuple] = []
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: purged.append(kw) or (0, []),
    )

    ts.run_update_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(template.id),
            "old_pve_vmid": PVE_VMID,
            "temp_vmid": TEMP_VMID,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    assert len(purged) == 2
    assert set(purged[0]) == {"node", "vmid", "session"}
    assert purged[0]["node"] == "pve1"
    assert purged[0]["vmid"] == TEMP_VMID
    assert isinstance(purged[0]["session"], Session)
    assert purged[1] == {"node": "pve1", "vmid": PVE_VMID, "session": None}
    sess.expire_all()
    assert sess.get(Resource, TEMP_VMID) is None


def _stub_update_convert(
    monkeypatch: pytest.MonkeyPatch, *, delete_error: Exception | None = None
) -> list[tuple]:
    """完成更新的 PVE 步驟替身；回傳 protect／unprotect／delete 呼叫紀錄。"""
    calls: list[tuple] = []
    monkeypatch.setattr(ts, "_is_update_temp_vm", lambda *a, **kw: True)
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: False)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: False)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: True)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "protect_template_guest",
        lambda *a: calls.append(("protect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    if delete_error is None:
        monkeypatch.setattr(
            ts.proxmox_ops,
            "delete_resource",
            lambda *a: calls.append(("delete", *a)),
        )
    else:

        def _delete(*a: Any, **_kw: Any) -> None:
            calls.append(("delete", *a))
            raise delete_error

        monkeypatch.setattr(ts.proxmox_ops, "delete_resource", _delete)
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: 50)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: False)
    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    return calls


def _update_convert_payload(template: VMTemplate) -> dict[str, Any]:
    return {
        "template_id": str(template.id),
        "old_pve_vmid": PVE_VMID,
        "temp_vmid": TEMP_VMID,
        "resource_type": "qemu",
        "node": "pve1",
    }


def _updating_template(
    sess: Session, *, owner_id: uuid.UUID | None = None
) -> VMTemplate:
    template = _template(
        sess,
        owner_id=owner_id,
        status=VMTemplateStatus.updating,
        source_vmid=TEMP_VMID,
    )
    _resource(
        sess,
        vmid=TEMP_VMID,
        user_id=owner_id or uuid.uuid4(),
        environment_type=ts.UPDATE_TEMP_ENVIRONMENT_TYPE,
    )
    return template


def test_run_update_convert_task_keeps_old_mother_when_db_switch_fails(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新 VMID 寫不進資料庫時舊母機不能先刪，否則範本會指向已不存在的機器。"""
    owner_id = uuid.uuid4()
    template = _updating_template(sess, owner_id=owner_id)
    calls = _stub_update_convert(monkeypatch)
    monkeypatch.setattr(
        ip_management_service, "release_ip", _raise(RuntimeError("db down"))
    )

    with pytest.raises(RuntimeError, match="db down"):
        ts.run_update_convert_task(uuid.uuid4(), _update_convert_payload(template))

    assert calls == [("protect", "pve1", TEMP_VMID, "qemu")]
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.status == VMTemplateStatus.updating
    assert stored.pve_vmid == PVE_VMID
    assert "db down" in (stored.error_message or "")
    assert sess.get(Resource, TEMP_VMID) is not None


def test_run_update_convert_task_old_delete_failure_logs_and_reprotects(
    sess: Session, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """舊母機刪不掉要記 ERROR 並把 protection 設回去。"""
    owner_id = uuid.uuid4()
    template = _updating_template(sess, owner_id=owner_id)
    calls = _stub_update_convert(
        monkeypatch, delete_error=RuntimeError("has linked clones")
    )

    with caplog.at_level("ERROR", logger=ts.__name__):
        result = ts.run_update_convert_task(
            uuid.uuid4(), _update_convert_payload(template)
        )

    assert "has linked clones" in result["warning"]
    assert ("protect", "pve1", PVE_VMID, "qemu") in calls
    assert any(
        record.levelname == "ERROR"
        and "Failed to delete superseded template mother 900" in record.getMessage()
        for record in caplog.records
    )
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.pve_vmid == TEMP_VMID
    assert stored.status == VMTemplateStatus.ready
    assert "has linked clones" in (stored.error_message or "")


def test_run_update_convert_task_repoints_custom_source_references(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """以 VMID 填「自訂來源」的教學環境、班級節點與未結束批次工作要跟著換號。"""
    owner_id = uuid.uuid4()
    template = _updating_template(sess, owner_id=owner_id)
    environment = CourseEnvironment(
        owner_id=owner_id, name="lab-env", usage_scope="both"
    )
    sess.add(environment)
    sess.commit()
    version = CourseEnvironmentVersion(
        environment_id=environment.id,
        version=1,
        status=CourseEnvironmentVersionStatus.published,
    )
    sess.add(version)
    sess.commit()
    base_node: dict[str, Any] = {
        "version_id": version.id,
        "node_key": "web",
        "name": "Web",
        "role": "操作主機",
        "cpu": 2,
        "memory_mb": 4096,
        "disk_gb": 20,
    }
    env_qemu = CourseEnvironmentNode(
        **base_node,
        source_type="custom",
        custom_image_ref=str(PVE_VMID),
        resource_type="qemu",
    )
    env_lxc = CourseEnvironmentNode(
        **{**base_node, "node_key": "container"},
        source_type="custom",
        custom_image_ref=str(PVE_VMID),
        resource_type="lxc",
    )
    env_template = CourseEnvironmentNode(
        **{**base_node, "node_key": "by-template"},
        source_type="template",
        source_template_id=template.id,
        resource_type="qemu",
    )
    class_node = TeachingClassMachineNode(
        class_id=uuid.uuid4(),
        node_key="web",
        source_type="custom",
        custom_image_ref=str(PVE_VMID),
        name="Web",
        role="操作主機",
        resource_type="qemu",
        cpu=2,
        memory_mb=4096,
        disk_gb=20,
    )
    open_job = BatchProvisionJob(
        teaching_class_id=uuid.uuid4(),
        resource_type="qemu",
        hostname_prefix="lab",
        template_params={"template_id": PVE_VMID, "cores": 2},
        status=BatchProvisionJobStatus.running,
        created_at=datetime.now(UTC),
    )
    done_job = BatchProvisionJob(
        teaching_class_id=uuid.uuid4(),
        resource_type="qemu",
        hostname_prefix="lab",
        template_params={"template_id": PVE_VMID, "cores": 2},
        status=BatchProvisionJobStatus.completed,
        created_at=datetime.now(UTC),
    )
    sess.add_all([env_qemu, env_lxc, env_template, class_node, open_job, done_job])
    sess.commit()
    _stub_update_convert(monkeypatch)

    ts.run_update_convert_task(uuid.uuid4(), _update_convert_payload(template))

    sess.expire_all()
    assert sess.get(CourseEnvironmentNode, env_qemu.id).custom_image_ref == str(
        TEMP_VMID
    )
    assert sess.get(TeachingClassMachineNode, class_node.id).custom_image_ref == str(
        TEMP_VMID
    )
    assert sess.get(BatchProvisionJob, open_job.id).template_params[
        "template_id"
    ] == TEMP_VMID
    # LXC 自訂來源存 ostemplate 路徑、已結束的工作與以範本選的節點不動
    assert sess.get(CourseEnvironmentNode, env_lxc.id).custom_image_ref == str(
        PVE_VMID
    )
    assert sess.get(BatchProvisionJob, done_job.id).template_params[
        "template_id"
    ] == PVE_VMID
    assert sess.get(CourseEnvironmentNode, env_template.id).source_template_id == (
        template.id
    )


# ---------------------------------------------------------------------------
# 回歸：刪除與更新循環的併發守門
# ---------------------------------------------------------------------------


def _trash_template(sess: Session, template: VMTemplate) -> None:
    from app.services.recycle_bin.core import mark_trashed

    mark_trashed(template, actor_id=None)
    sess.add(template)
    sess.commit()


def _active_task(
    sess: Session, *, user_id: uuid.UUID, template_id: uuid.UUID, task_type: str
) -> TaskRecord:
    record = TaskRecord(
        task_type=task_type,
        user_id=user_id,
        template_id=template_id,
        payload={},
        status=TaskRecordStatus.queued,
    )
    sess.add(record)
    sess.commit()
    return record


def test_delete_template_blocks_creating(sess: Session) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.creating)
    with pytest.raises(ConflictError):
        ts.delete_template(session=sess, user=owner, template_id=template.id)
    assert template.trashed_at is None
    with pytest.raises(ConflictError):
        ts.purge_template(session=sess, template=template, actor_id=owner.id)


def test_run_convert_task_trashed_template_still_becomes_ready(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess, status=VMTemplateStatus.creating)
    _resource(sess, vmid=PVE_VMID, user_id=uuid.uuid4())
    _trash_template(sess, template)
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: True)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: True)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "protect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: 40)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: True)
    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", lambda s, v: None)
    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **kw: None
    )

    ts.run_convert_task(uuid.uuid4(), _convert_payload(template))

    sess.expire_all()
    stored = get_with_trashed(sess, VMTemplate, template.id)
    assert stored is not None
    assert stored.status == VMTemplateStatus.ready
    assert sess.get(Resource, PVE_VMID) is None


def test_run_convert_task_trashed_template_failure_marks_failed(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess, status=VMTemplateStatus.creating)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts, "_reset_cloud_init_state", _raise(RuntimeError("pve exploded"))
    )
    with pytest.raises(RuntimeError):
        ts.run_convert_task(uuid.uuid4(), _convert_payload(template))
    sess.expire_all()
    stored = get_with_trashed(sess, VMTemplate, template.id)
    assert stored is not None
    assert stored.status == VMTemplateStatus.failed
    assert stored.error_message == "pve exploded"


def test_run_convert_task_removes_trashed_source_resource(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """轉換期間母機被移進回收桶，收尾仍要把資源列刪掉。

    收尾用 ``session.get`` 時回收桶過濾會回 None，資源列留在回收桶裡、
    範本卻已 ready，之後還原或永久刪除都會和範本打架。
    """
    template = _template(sess, status=VMTemplateStatus.creating)
    resource = _resource(sess, vmid=PVE_VMID, user_id=uuid.uuid4())
    resource.trashed_at = datetime.now(UTC)
    sess.add(resource)
    sess.commit()
    _stub_convert_success(monkeypatch)

    ts.run_convert_task(uuid.uuid4(), _convert_payload(template))

    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored is not None
    assert stored.status == VMTemplateStatus.ready
    assert get_with_trashed(sess, Resource, PVE_VMID) is None


def test_run_convert_task_purges_backups(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """轉成範本後清掉這台留下的 SkyLab 備份。

    資源列一刪，備份清單與刪除就再也沒有入口；不補這一步，備份檔會
    一直留在備份儲存空間，只能管理員登入 PVE 逐一刪除。
    """
    template = _template(sess, status=VMTemplateStatus.creating)
    _resource(sess, vmid=PVE_VMID, user_id=uuid.uuid4())
    _stub_convert_success(monkeypatch)
    purged: list[tuple] = []
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: purged.append(kw) or (0, []),
    )

    ts.run_convert_task(uuid.uuid4(), _convert_payload(template))

    assert len(purged) == 1
    assert set(purged[0]) == {"node", "vmid", "session"}
    assert purged[0]["node"] == "pve1"
    assert purged[0]["vmid"] == PVE_VMID
    assert isinstance(purged[0]["session"], Session)


def test_run_convert_task_cancels_open_spec_change_requests(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """轉成範本前作廢這台未結的規格調整申請。

    資源列刪除後外鍵 SET NULL，核准與套用只會以機器不存在拒絕，
    申請單卻停在待審；VMID 之後被新機器回收時，殘單還會擋住新機器的調整。
    """
    template = _template(sess, status=VMTemplateStatus.creating)
    _resource(sess, vmid=PVE_VMID, user_id=uuid.uuid4())
    _stub_convert_success(monkeypatch)
    owner_id = uuid.uuid4()
    pending = SpecChangeRequest(
        vmid=PVE_VMID,
        resource_vmid=PVE_VMID,
        user_id=owner_id,
        change_type=SpecChangeType.memory,
        reason="more RAM",
        status=SpecChangeRequestStatus.pending,
        created_at=datetime.now(UTC),
    )
    approved = SpecChangeRequest(
        vmid=PVE_VMID,
        resource_vmid=PVE_VMID,
        user_id=owner_id,
        change_type=SpecChangeType.cpu,
        reason="more cores",
        status=SpecChangeRequestStatus.approved,
        created_at=datetime.now(UTC),
    )
    # 套用鎖定期內的申請：轉換已持有租約，套用不會再跑，殘單也要作廢
    applying = SpecChangeRequest(
        vmid=PVE_VMID,
        resource_vmid=PVE_VMID,
        user_id=owner_id,
        change_type=SpecChangeType.cpu,
        reason="applying when converted",
        status=SpecChangeRequestStatus.approved,
        created_at=datetime.now(UTC),
        apply_started_at=datetime.now(UTC),
        apply_error=None,
    )
    other = SpecChangeRequest(
        vmid=901,
        user_id=owner_id,
        change_type=SpecChangeType.memory,
        reason="unrelated machine",
        status=SpecChangeRequestStatus.pending,
        created_at=datetime.now(UTC),
    )
    sess.add_all([pending, approved, applying, other])
    sess.commit()

    ts.run_convert_task(uuid.uuid4(), _convert_payload(template))

    sess.expire_all()
    assert sess.get(SpecChangeRequest, pending.id).status == (
        SpecChangeRequestStatus.cancelled
    )
    assert sess.get(SpecChangeRequest, approved.id).status == (
        SpecChangeRequestStatus.cancelled
    )
    assert sess.get(SpecChangeRequest, applying.id).status == (
        SpecChangeRequestStatus.cancelled
    )
    assert sess.get(SpecChangeRequest, other.id).status == (
        SpecChangeRequestStatus.pending
    )


def test_run_convert_task_missing_template_keeps_resource(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess, status=VMTemplateStatus.creating)
    _resource(sess, vmid=PVE_VMID, user_id=uuid.uuid4())
    sess.delete(template)
    sess.commit()
    released: list[int] = []
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: True)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: True)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "protect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: 40)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: True)
    monkeypatch.setattr(
        ip_management_service,
        "release_ip",
        lambda s, v: released.append(v),
    )
    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", lambda s, v: None)
    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **kw: None
    )

    ts.run_convert_task(uuid.uuid4(), _convert_payload(template))

    assert sess.get(Resource, PVE_VMID) is not None
    assert released == []


def test_purge_template_deleted_only_clears_trash(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已結案的範本永久刪除時只拿掉回收桶標記，不入列 PVE 刪除工作。"""
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.deleted)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts,
        "enqueue_task_sync",
        _raise(AssertionError("must not enqueue PVE deletion")),
    )
    assert (
        ts.purge_template(session=sess, template=template, actor_id=owner.id) is None
    )
    stored = get_with_trashed(sess, VMTemplate, template.id)
    assert stored is not None
    assert stored.status == VMTemplateStatus.deleted
    assert stored.trashed_at is None


def test_purge_template_keeps_trashed_and_blocks_second_purge(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    _trash_template(sess, template)
    calls: list[dict[str, Any]] = []

    def fake_enqueue(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "task-record"

    monkeypatch.setattr(ts, "enqueue_task_sync", fake_enqueue)
    assert (
        ts.purge_template(session=sess, template=template, actor_id=owner.id)
        == "task-record"
    )
    assert calls[0]["job_id"] == f"template_delete:{template.id}"
    # 等待刪除期間範本仍在回收桶裡，不以 ready 重新公開
    stored = get_with_trashed(sess, VMTemplate, template.id)
    assert stored is not None and stored.trashed_at is not None

    _active_task(
        sess,
        user_id=owner.id,
        template_id=template.id,
        task_type=ts.TASK_DELETE,
    )
    with pytest.raises(ConflictError):
        ts.purge_template(session=sess, template=template, actor_id=owner.id)
    assert len(calls) == 1


def test_run_delete_task_trashed_success_clears_trash(
    sess: Session, files_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "delete_resource", lambda *a: None)

    ts.run_delete_task(uuid.uuid4(), _delete_payload(template))

    sess.expire_all()
    stored = get_with_trashed(sess, VMTemplate, template.id)
    assert stored is not None
    assert stored.status == VMTemplateStatus.deleted
    assert stored.trashed_at is None


def test_run_delete_task_trashed_failure_restores_to_list(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess)
    _trash_template(sess, template)
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "protect_template_guest", lambda *a: None)
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", _raise(RuntimeError("locked"))
    )
    with pytest.raises(RuntimeError):
        ts.run_delete_task(uuid.uuid4(), _delete_payload(template))
    sess.expire_all()
    stored = get_with_trashed(sess, VMTemplate, template.id)
    assert stored is not None
    assert stored.status == VMTemplateStatus.ready
    assert stored.error_message == "locked"
    assert stored.trashed_at is None


def test_run_delete_task_rechecks_before_touching_pve(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(sess)
    _trash_template(sess, template)
    # 入列之後才出現子機：動 PVE 之前要再校驗並把範本放回清單
    _resource(
        sess, vmid=901, user_id=uuid.uuid4(), template_id=template.pve_vmid
    )
    deleted: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: {"vmid": vmid, "node": "pve1"},
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", lambda *a: deleted.append(a)
    )
    with pytest.raises(ConflictError):
        ts.run_delete_task(uuid.uuid4(), _delete_payload(template))
    assert deleted == []
    sess.expire_all()
    stored = get_with_trashed(sess, VMTemplate, template.id)
    assert stored is not None
    assert stored.trashed_at is None
    assert stored.status == VMTemplateStatus.ready


def test_template_handler_restore_blocked_by_queued_delete_task(
    sess: Session,
) -> None:
    """永久刪除已入列時還原要被擋下，否則範本會以 ready 重新公開。"""
    from app.services.recycle_bin.handlers.templates import TemplateHandler

    owner = _user()
    template = _template(sess, owner_id=owner.id)
    _trash_template(sess, template)
    _active_task(
        sess,
        user_id=owner.id,
        template_id=template.id,
        task_type=ts.TASK_DELETE,
    )
    with pytest.raises(ConflictError) as excinfo:
        TemplateHandler().restore(sess, str(template.id), actor_id=owner.id)
    assert excinfo.value.message == t("template.deleteInProgress")
    sess.expire_all()
    stored = get_with_trashed(sess, VMTemplate, template.id)
    assert stored is not None
    assert stored.trashed_at is not None
    assert stored.status == VMTemplateStatus.ready


def test_run_delete_task_skips_pve_when_template_restored(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """刪除任務執行前範本已被還原時，不動 PVE、不改狀態，直接結束任務。"""
    template = _template(sess)
    _attachment(sess, template)
    calls: list[tuple] = []
    monkeypatch.setattr(
        ts.proxmox_ops,
        "find_resource",
        lambda vmid, **_kw: calls.append(("find", vmid)) or {"vmid": vmid},
    )
    monkeypatch.setattr(
        ts.proxmox_ops,
        "unprotect_template_guest",
        lambda *a: calls.append(("unprotect", *a)),
    )
    monkeypatch.setattr(
        ts.proxmox_ops, "delete_resource", lambda *a: calls.append(("delete", *a))
    )

    assert ts.run_delete_task(uuid.uuid4(), _delete_payload(template)) == {
        "vmid": PVE_VMID
    }

    assert calls == []
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored is not None
    assert stored.status == VMTemplateStatus.ready
    assert stored.trashed_at is None
    assert len(sess.exec(select(TemplateAttachment)).all()) == 1


def test_prepare_update_start_blocks_open_batch_jobs(sess: Session) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id)
    sess.add(
        BatchProvisionJob(
            teaching_class_id=uuid.uuid4(),
            resource_type="qemu",
            hostname_prefix="lab",
            template_params={"vm_template_id": str(template.id)},
            status=BatchProvisionJobStatus.running,
            created_at=datetime.now(UTC),
        )
    )
    sess.commit()
    with pytest.raises(ConflictError) as excinfo:
        ts._prepare_update_start(sess, owner, template.id)
    assert excinfo.value.message == t(
        "template.updateBlockedByBatchJobs", count=1
    )
    sess.refresh(template)
    assert template.status == VMTemplateStatus.ready


def test_prepare_update_finish_blocks_active_task(sess: Session) -> None:
    owner = _user()
    template = _template(
        sess,
        owner_id=owner.id,
        status=VMTemplateStatus.updating,
        source_vmid=TEMP_VMID,
    )
    _active_task(
        sess,
        user_id=owner.id,
        template_id=template.id,
        task_type=ts.TASK_UPDATE_CONVERT,
    )
    with pytest.raises(ConflictError):
        ts._prepare_update_finish(sess, owner, template.id)


def test_prepare_update_cancel_blocks_active_clone(sess: Session) -> None:
    owner = _user()
    template = _template(sess, owner_id=owner.id, status=VMTemplateStatus.updating)
    _active_task(
        sess,
        user_id=owner.id,
        template_id=template.id,
        task_type=ts.TASK_UPDATE_CLONE,
    )
    with pytest.raises(ConflictError):
        ts._prepare_update_cancel(sess, owner, template.id)


def test_run_update_convert_task_second_run_does_not_bump_version(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_id = uuid.uuid4()
    template = _template(
        sess,
        owner_id=owner_id,
        pve_vmid=TEMP_VMID,
        status=VMTemplateStatus.ready,
        source_vmid=TEMP_VMID,
        version=2,
    )
    monkeypatch.setattr(ts, "_is_update_temp_vm", lambda *a, **kw: True)
    monkeypatch.setattr(ts, "_reset_cloud_init_state", lambda *a: False)
    monkeypatch.setattr(ts, "_probe_guest_cloud_init", lambda *a: False)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts, "_strip_hostpci_for_convert", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "protect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "unprotect_template_guest", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "delete_resource", lambda *a: None)
    monkeypatch.setattr(ts, "_detect_template_disk_gb", lambda *a: 50)
    monkeypatch.setattr(ts, "_detect_password_settable", lambda *a: True)

    ts.run_update_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(template.id),
            "old_pve_vmid": PVE_VMID,
            "temp_vmid": TEMP_VMID,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.version == 2
    assert stored.pve_vmid == TEMP_VMID
    assert stored.error_message is None


def test_run_update_cancel_task_ready_template_keeps_error(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(
        sess,
        status=VMTemplateStatus.ready,
        error_message="舊版刪除失敗的警告",
    )
    monkeypatch.setattr(ts, "_is_update_temp_vm", lambda *a, **kw: False)
    monkeypatch.setattr(ts, "_is_gone_from_pve", lambda vmid: False)
    result = ts.run_update_cancel_task(
        uuid.uuid4(),
        {
            "template_id": str(template.id),
            "temp_vmid": TEMP_VMID,
            "pve_vmid": PVE_VMID,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )
    assert result == {"vmid": PVE_VMID, "temp_removed": False}
    sess.refresh(template)
    assert template.status == VMTemplateStatus.ready
    assert template.error_message == "舊版刪除失敗的警告"


def test_run_update_cancel_task_purges_temp_backups(
    sess: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """取消更新刪掉暫存母機後清掉它的 SkyLab 備份。"""
    owner_id = uuid.uuid4()
    template = _template(
        sess,
        owner_id=owner_id,
        status=VMTemplateStatus.updating,
        source_vmid=TEMP_VMID,
    )
    _resource(
        sess,
        vmid=TEMP_VMID,
        user_id=owner_id,
        environment_type=ts.UPDATE_TEMP_ENVIRONMENT_TYPE,
    )
    monkeypatch.setattr(ts, "_is_update_temp_vm", lambda *a, **kw: True)
    monkeypatch.setattr(ts, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(ts.proxmox_ops, "delete_resource", lambda *a: None)
    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    purged: list[tuple] = []
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: purged.append(kw) or (0, []),
    )

    result = ts.run_update_cancel_task(
        uuid.uuid4(),
        {
            "template_id": str(template.id),
            "temp_vmid": TEMP_VMID,
            "pve_vmid": PVE_VMID,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    assert result == {"vmid": PVE_VMID, "temp_removed": True}
    assert purged == [{"node": "pve1", "vmid": TEMP_VMID, "session": None}]
    sess.expire_all()
    stored = sess.get(VMTemplate, template.id)
    assert stored.status == VMTemplateStatus.ready
    assert stored.source_vmid is None
    assert sess.get(Resource, TEMP_VMID) is None
