"""範本建立／重試／刪除／更新循環／克隆的同步校驗不可在 event loop 上執行。

這些 async 入口在入列前會同步查 DB 與 PVE（find_resource、GPU mapping、
配額）；PVE 一慢就會凍住整個 worker 的 event loop（VNC、終端機、教室 WS
一起卡住）。這裡記錄同步步驟執行時的 thread，確認不在跑測試的 event loop
thread 上，且入列本身仍在 loop 上。

刪除改成移到資源回收桶之後不再入列，路由與服務整個是同步函式，由 FastAPI
放到 threadpool 執行。
"""

from __future__ import annotations

import inspect
import threading
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.routes import templates as template_routes
from app.models import VMTemplate, VMTemplateStatus
from app.schemas.template import TemplateCloneRequest, VMTemplateCreate
from app.services.template import clone_service, template_service


def _user(role: str = "admin") -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role=role, is_superuser=role == "admin")


def _template(status: VMTemplateStatus = VMTemplateStatus.ready) -> VMTemplate:
    return VMTemplate(
        id=uuid.uuid4(),
        pve_vmid=9001,
        name="lab-vm",
        owner_id=None,
        node="pve1",
        resource_type="qemu",
        status=status,
    )


@pytest.fixture
def threads(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    log: dict[str, int] = {}

    async def fake_enqueue(**kwargs: Any) -> Any:
        log["enqueue"] = threading.get_ident()
        return SimpleNamespace(id=uuid.uuid4(), payload=kwargs.get("payload"))

    monkeypatch.setattr(template_service, "enqueue_task", fake_enqueue)
    monkeypatch.setattr(clone_service, "enqueue_task", fake_enqueue)
    return log


async def test_create_template_checks_pve_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, threads: dict[str, int]
) -> None:
    loop_thread = threading.get_ident()

    def fake_find_resource(vmid: int) -> dict[str, Any]:
        threads["find_resource"] = threading.get_ident()
        return {"vmid": vmid, "node": "pve1", "type": "qemu", "template": 0}

    monkeypatch.setattr(template_service.proxmox_ops, "find_resource", fake_find_resource)
    monkeypatch.setattr(
        template_service.template_repo,
        "get_template_by_pve_vmid",
        lambda **_kw: None,
    )
    # 來源不是資源回收桶裡範本的母機
    monkeypatch.setattr(
        template_service.template_repo, "is_pve_vmid_in_trash", lambda **_kw: False
    )
    monkeypatch.setattr(
        template_service.template_repo,
        "create_template",
        lambda **kw: _template(VMTemplateStatus.creating),
    )
    # get 也會帶 execution_options 來查資源回收桶裡的機器；
    # exec 給鎖內查進行中的重置／備份／還原任務用（沒有任務）
    session = SimpleNamespace(
        get=lambda _model, _key, **_kw: None,
        exec=lambda *_a, **_kw: SimpleNamespace(all=lambda: [], first=lambda: None),
    )

    public, _record = await template_service.create_template(
        session=session,  # type: ignore[arg-type]
        user=_user("admin"),  # type: ignore[arg-type]
        data=VMTemplateCreate(source_vmid=9001, name="lab-vm"),
    )

    assert public.status == VMTemplateStatus.creating
    assert threads["find_resource"] != loop_thread
    assert threads["enqueue"] == loop_thread


async def test_create_template_public_is_built_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, threads: dict[str, int]
) -> None:
    loop_thread = threading.get_ident()
    real_to_public = template_service._to_public

    def recording_to_public(template: Any, **kwargs: Any) -> Any:
        threads["to_public"] = threading.get_ident()
        return real_to_public(template, **kwargs)

    monkeypatch.setattr(template_service, "_to_public", recording_to_public)
    monkeypatch.setattr(
        template_service, "_prepare_create", lambda *a, **k: _template(VMTemplateStatus.creating)
    )

    public, _record = await template_service.create_template(
        session=None,  # type: ignore[arg-type]
        user=_user("admin"),  # type: ignore[arg-type]
        data=VMTemplateCreate(source_vmid=9001, name="lab-vm"),
    )

    assert public.status == VMTemplateStatus.creating
    assert threads["to_public"] != loop_thread
    assert threads["enqueue"] == loop_thread


async def test_retry_public_is_built_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, threads: dict[str, int]
) -> None:
    loop_thread = threading.get_ident()
    real_to_public = template_service._to_public

    def recording_to_public(template: Any, **kwargs: Any) -> Any:
        threads["to_public"] = threading.get_ident()
        return real_to_public(template, **kwargs)

    monkeypatch.setattr(template_service, "_to_public", recording_to_public)
    monkeypatch.setattr(
        template_service,
        "_prepare_retry",
        lambda *a, **k: (_template(VMTemplateStatus.creating), None),
    )

    public, _record = await template_service.retry_template_conversion(
        session=None,  # type: ignore[arg-type]
        user=_user("admin"),  # type: ignore[arg-type]
        template_id=uuid.uuid4(),
    )

    assert public.status == VMTemplateStatus.creating
    assert threads["to_public"] != loop_thread
    assert threads["enqueue"] == loop_thread


async def test_enqueue_convert_failure_marking_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop_thread = threading.get_ident()
    touch_threads: list[int] = []

    def recording_touch(**kwargs: Any) -> None:
        touch_threads.append(threading.get_ident())

    monkeypatch.setattr(template_service.template_repo, "touch", recording_touch)

    async def boom(**_kwargs: Any) -> Any:
        raise RuntimeError("redis down")

    monkeypatch.setattr(template_service, "enqueue_task", boom)
    template = SimpleNamespace(
        id=uuid.uuid4(),
        pve_vmid=9001,
        resource_type="qemu",
        node="pve1",
        status=VMTemplateStatus.creating,
        error_message=None,
    )

    with pytest.raises(RuntimeError, match="redis down"):
        await template_service._enqueue_convert(
            session=None,  # type: ignore[arg-type]
            user=_user("admin"),  # type: ignore[arg-type]
            template=template,  # type: ignore[arg-type]
        )

    assert template.status == VMTemplateStatus.failed
    assert "redis down" in (template.error_message or "")
    assert touch_threads == [tid for tid in touch_threads if tid != loop_thread]
    assert touch_threads


async def test_retry_checks_pve_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, threads: dict[str, int]
) -> None:
    from app.services.resource import backup_service

    loop_thread = threading.get_ident()
    template = _template(VMTemplateStatus.failed)

    def fake_get_or_404(session: Any, template_id: uuid.UUID) -> VMTemplate:
        threads["get_or_404"] = threading.get_ident()
        return template

    def fake_find_resource(vmid: int, **_kw: Any) -> dict[str, Any]:
        threads["find_resource"] = threading.get_ident()
        return {"vmid": vmid, "node": "pve1", "type": "qemu", "template": 0}

    monkeypatch.setattr(template_service, "get_or_404", fake_get_or_404)
    monkeypatch.setattr(template_service, "_require_owner", lambda user, tpl: None)
    monkeypatch.setattr(template_service, "_reconcile_failed_template_tasks", lambda *a, **k: None)
    monkeypatch.setattr(template_service, "_require_source_not_in_trash", lambda *a, **k: None)
    # 拿鎖後的重查也會直接查資料庫（鎖定查詢），這支只看 PVE 查詢的執行緒，
    # 回收桶重查的行為由範本服務的覆蓋測試負責
    monkeypatch.setattr(
        template_service, "_recheck_source_not_in_trash_after_lock", lambda *a, **k: None
    )
    monkeypatch.setattr(template_service.proxmox_ops, "find_resource", fake_find_resource)
    # 轉換鎖與備份任務檢查不屬於這支測試的範圍：只留 find_resource 的執行緒
    monkeypatch.setattr(
        template_service.reset_service, "_lock_reset_enqueue", lambda *a, **k: None
    )
    monkeypatch.setattr(
        backup_service, "_has_active_machine_task", lambda *a, **k: False
    )
    monkeypatch.setattr(
        template_service.mining_repo, "has_open_incident", lambda **_kw: False
    )
    monkeypatch.setattr(template_service.template_repo, "touch", lambda **_kw: None)
    # 來源機器未登記在平台上，管理員可以重試；session.get 只查 Resource
    session = SimpleNamespace(get=lambda _model, _key, **_kw: None)

    public, _record = await template_service.retry_template_conversion(
        session=session,  # type: ignore[arg-type]
        user=_user("admin"),  # type: ignore[arg-type]
        template_id=template.id,
    )

    assert public.status == VMTemplateStatus.creating
    assert threads["get_or_404"] != loop_thread
    assert threads["find_resource"] != loop_thread
    assert threads["enqueue"] == loop_thread


async def test_finish_update_cycle_checks_pve_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, threads: dict[str, int]
) -> None:
    from app.services.resource import backup_service

    loop_thread = threading.get_ident()
    user = _user()
    template = _template(VMTemplateStatus.updating)
    template.owner_id = user.id
    template.source_vmid = 9002

    def fake_get_or_404(session: Any, template_id: uuid.UUID) -> VMTemplate:
        threads["get_or_404"] = threading.get_ident()
        return template

    def fake_find_resource(vmid: int, **_kw: Any) -> dict[str, Any]:
        threads["find_resource"] = threading.get_ident()
        return {"vmid": vmid, "name": "tpl-9001-edit", "template": 0}

    def fake_session_get(_model: Any, key: Any, **_kw: Any) -> Any:
        if key == 9002:
            return SimpleNamespace(
                user_id=user.id,
                environment_type=template_service.UPDATE_TEMP_ENVIRONMENT_TYPE,
            )
        return None

    monkeypatch.setattr(template_service, "get_or_404", fake_get_or_404)
    monkeypatch.setattr(template_service, "_require_owner", lambda user, tpl: None)
    monkeypatch.setattr(template_service, "_ensure_no_active_update_task", lambda *a, **k: None)
    monkeypatch.setattr(template_service.proxmox_ops, "find_resource", fake_find_resource)
    monkeypatch.setattr(
        template_service.reset_service, "_lock_reset_enqueue", lambda *a, **k: None
    )
    monkeypatch.setattr(
        backup_service, "_has_active_machine_task", lambda *a, **k: False
    )
    monkeypatch.setattr(template_service.template_repo, "touch", lambda **_kw: None)
    session = SimpleNamespace(get=fake_session_get)

    await template_service.finish_update_cycle(
        session=session,  # type: ignore[arg-type]
        user=user,  # type: ignore[arg-type]
        template_id=template.id,
    )

    assert threads["get_or_404"] != loop_thread
    assert threads["find_resource"] != loop_thread
    assert threads["enqueue"] == loop_thread


async def test_cancel_update_cycle_checks_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, threads: dict[str, int]
) -> None:
    loop_thread = threading.get_ident()
    template = _template(VMTemplateStatus.updating)
    template.source_vmid = 9002

    def fake_get_or_404(session: Any, template_id: uuid.UUID) -> VMTemplate:
        threads["get_or_404"] = threading.get_ident()
        return template

    monkeypatch.setattr(template_service, "get_or_404", fake_get_or_404)
    monkeypatch.setattr(template_service, "_require_owner", lambda user, tpl: None)
    monkeypatch.setattr(template_service, "_ensure_no_active_update_task", lambda *a, **k: None)

    await template_service.cancel_update_cycle(
        session=None,  # type: ignore[arg-type]
        user=_user(),  # type: ignore[arg-type]
        template_id=template.id,
    )

    assert threads["get_or_404"] != loop_thread
    assert threads["enqueue"] == loop_thread


async def test_start_update_cycle_checks_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, threads: dict[str, int]
) -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []

    def fake_get_or_404(session: Any, template_id: uuid.UUID) -> VMTemplate:
        seen.append(threading.get_ident())
        return _template(VMTemplateStatus.ready)

    monkeypatch.setattr(template_service, "get_or_404", fake_get_or_404)
    monkeypatch.setattr(template_service, "_require_owner", lambda user, template: None)
    monkeypatch.setattr(template_service, "_open_batch_job_count", lambda s, i: 0)
    monkeypatch.setattr(template_service, "_has_active_task", lambda s, i, types: False)
    monkeypatch.setattr(
        template_service.template_repo, "touch", lambda **_kw: None
    )

    await template_service.start_update_cycle(
        session=None,  # type: ignore[arg-type]
        user=_user(),  # type: ignore[arg-type]
        template_id=uuid.uuid4(),
    )

    assert len(seen) == 1
    assert loop_thread not in seen
    assert threads["enqueue"] == loop_thread


def test_delete_template_is_synchronous() -> None:
    # 刪除只標進資源回收桶、不入列：路由與服務都得是同步函式，才會整個跑在
    # threadpool；哪天又改回 async，檢查就會回到 event loop 上
    assert not inspect.iscoroutinefunction(template_service.delete_template)
    assert not inspect.iscoroutinefunction(template_routes.delete_template)


async def test_clone_request_resolves_gpu_nodes_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch, threads: dict[str, int]
) -> None:
    from app.services.proxmox import provisioning_service

    loop_thread = threading.get_ident()
    template = _template()
    monkeypatch.setattr(
        template_service, "get_or_404", lambda session, template_id: template
    )
    monkeypatch.setattr(
        template_service, "require_view", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        template_service, "resolve_effective_spec", lambda template: (2, 2048, 20)
    )
    monkeypatch.setattr(
        clone_service.quota_service, "check_quota", lambda session, user_id, **d: None
    )

    def fake_gpu_nodes(mapping_id: str, node: str | None = None) -> set[str]:
        threads["gpu_nodes"] = threading.get_ident()
        return {"pve1"}

    monkeypatch.setattr(provisioning_service, "_gpu_mapping_nodes", fake_gpu_nodes)

    records = await clone_service.request_clone(
        session=None,  # type: ignore[arg-type]
        user=_user("teacher"),  # type: ignore[arg-type]
        template_id=template.id,
        data=TemplateCloneRequest(hostname="lab-vm", gpu_mapping_id="h200"),
    )

    assert len(records) == 1
    assert threads["gpu_nodes"] != loop_thread
    assert threads["enqueue"] == loop_thread


def _sqlite_engine_with_user_and_template(status: VMTemplateStatus):
    """記憶體 SQLite（StaticPool）建立使用者與範本，回傳 (engine, session, user, template)。"""
    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel, create_engine

    from app.models import User, UserRole

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    session = Session(engine)
    user = User(
        email="offloop@example.com",
        hashed_password="unused",
        role=UserRole.teacher,
    )
    session.add(user)
    session.commit()
    template = _template(status)
    template.owner_id = user.id
    session.add(template)
    session.commit()
    # 先把 id 存成區域變數，測試呼叫時不要再讀過期的屬性（那會在 loop 上發 SQL）
    user_id, template_id = user.id, template.id
    # 模擬準備階段 commit 後的狀態：屬性過期，讀取就要重新查 DB
    session.expire_all()
    return engine, session, user, template, user_id, template_id


def _record_sql_threads(engine: Any) -> tuple[list[int], Any]:
    from sqlalchemy import event

    executed: list[int] = []

    def record_execution(
        _conn: Any, _cursor: Any, _statement: str, _parameters: Any, _context: Any, _executemany: bool
    ) -> None:
        executed.append(threading.get_ident())

    event.listen(engine, "before_cursor_execute", record_execution)
    return executed, record_execution


async def test_request_clone_real_enqueue_runs_no_sql_on_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不替換 enqueue_task：5 筆入列的建表與過期屬性重讀都不可在 loop 上發 SQL。"""
    from sqlalchemy import event
    from sqlmodel import select

    from app.infrastructure.queue import dispatch as queue_dispatch
    from app.models import TaskRecord

    engine, session, user, template, _user_id, template_id = (
        _sqlite_engine_with_user_and_template(VMTemplateStatus.ready)
    )
    try:
        def fake_prepare(session: Any, user: Any, template_id: Any, data: Any):
            return template, [
                {"hostname": f"lab-{i + 1:02d}"} for i in range(5)
            ]

        async def no_dispatch(**_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(clone_service, "_prepare_clone", fake_prepare)
        monkeypatch.setattr(queue_dispatch, "_dispatch", no_dispatch)

        executed, record_execution = _record_sql_threads(engine)
        loop_thread = threading.get_ident()
        try:
            records = await clone_service.request_clone(
                session=session,
                user=user,
                template_id=template_id,
                data=TemplateCloneRequest(count=5),
            )
            # 先取快照再碰 record 屬性：過期的 record 讀取會發 SQL
            on_loop = [tid for tid in executed if tid == loop_thread]
            assert executed, "入列期間應有 SQL 執行"
            assert on_loop == []
            assert len(records) == 5
        finally:
            event.remove(engine, "before_cursor_execute", record_execution)

        assert len(session.exec(select(TaskRecord)).all()) == 5
    finally:
        session.close()
        engine.dispose()


async def test_enqueue_convert_real_enqueue_runs_no_sql_on_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不替換 enqueue_task：_enqueue_convert 取 id 與 payload 不可在 loop 上發 SQL。"""
    from sqlalchemy import event
    from sqlmodel import select

    from app.infrastructure.queue import dispatch as queue_dispatch
    from app.models import TaskRecord

    engine, session, user, template, _user_id, template_id = (
        _sqlite_engine_with_user_and_template(VMTemplateStatus.creating)
    )
    try:
        async def no_dispatch(**_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(queue_dispatch, "_dispatch", no_dispatch)

        executed, record_execution = _record_sql_threads(engine)
        loop_thread = threading.get_ident()
        try:
            record = await template_service._enqueue_convert(
                session=session, user=user, template=template
            )
            on_loop = [tid for tid in executed if tid == loop_thread]
            assert executed, "入列期間應有 SQL 執行"
            assert on_loop == []
            assert record is not None
        finally:
            event.remove(engine, "before_cursor_execute", record_execution)

        rows = session.exec(select(TaskRecord)).all()
        assert len(rows) == 1
        assert rows[0].task_type == template_service.TASK_CONVERT
        assert rows[0].payload["template_id"] == str(template_id)
    finally:
        session.close()
        engine.dispose()


def _expire_after_update_cycle_setup(session: Any, template: Any, **changes: Any) -> None:
    """在記錄 SQL 之前把準備階段要用的狀態寫進 DB，再讓屬性過期。"""
    for key, value in changes.items():
        setattr(template, key, value)
    session.add(template)
    session.commit()
    session.expire_all()


async def test_start_update_cycle_real_enqueue_runs_no_sql_on_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """準備階段 touch 有 commit：入列取 id／payload 與建表都不可在 loop 上發 SQL。"""
    from sqlalchemy import event
    from sqlmodel import select

    from app.infrastructure.queue import dispatch as queue_dispatch
    from app.models import TaskRecord, VMTemplate

    engine, session, user, template, _user_id, template_id = (
        _sqlite_engine_with_user_and_template(VMTemplateStatus.ready)
    )
    try:

        async def no_dispatch(**_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(queue_dispatch, "_dispatch", no_dispatch)

        executed, record_execution = _record_sql_threads(engine)
        loop_thread = threading.get_ident()
        try:
            record = await template_service.start_update_cycle(
                session=session, user=user, template_id=template_id
            )
            on_loop = [tid for tid in executed if tid == loop_thread]
            assert executed, "入列期間應有 SQL 執行"
            assert on_loop == []
            assert record is not None
        finally:
            event.remove(engine, "before_cursor_execute", record_execution)

        rows = session.exec(select(TaskRecord)).all()
        assert len(rows) == 1
        assert rows[0].task_type == template_service.TASK_UPDATE_CLONE
        assert rows[0].payload["template_id"] == str(template_id)
        assert rows[0].payload["pve_vmid"] == 9001
        updated = session.exec(
            select(VMTemplate).where(VMTemplate.id == template_id)
        ).first()
        assert updated is not None
        assert updated.status == VMTemplateStatus.updating
    finally:
        session.close()
        engine.dispose()


async def test_finish_update_cycle_real_enqueue_runs_no_sql_on_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """準備階段清錯誤訊息有 commit：入列取 id／payload 不可在 loop 上發 SQL。"""
    from datetime import datetime, timezone

    from sqlalchemy import event
    from sqlmodel import select

    from app.infrastructure.queue import dispatch as queue_dispatch
    from app.models import Resource, TaskRecord
    from app.services.resource import backup_service

    engine, session, user, template, _user_id, template_id = (
        _sqlite_engine_with_user_and_template(VMTemplateStatus.updating)
    )
    try:
        _expire_after_update_cycle_setup(
            session,
            template,
            source_vmid=9002,
            error_message="previous failure",
        )
        # 暫存母機仍是這次克隆出來的：Resource 與 PVE 名稱都要對得上
        session.add(
            Resource(
                vmid=9002,
                user_id=user.id,
                environment_type=template_service.UPDATE_TEMP_ENVIRONMENT_TYPE,
                created_at=datetime.now(timezone.utc),
            )
        )
        session.commit()
        session.expire_all()

        def fake_find_resource(vmid: int, **_kwargs: Any) -> dict[str, Any]:
            return {"name": "tpl-9001-edit", "template": 0}

        monkeypatch.setattr(
            template_service.proxmox_ops, "find_resource", fake_find_resource
        )
        monkeypatch.setattr(
            backup_service, "_has_active_machine_task", lambda *a, **k: False
        )

        async def no_dispatch(**_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(queue_dispatch, "_dispatch", no_dispatch)

        executed, record_execution = _record_sql_threads(engine)
        loop_thread = threading.get_ident()
        try:
            record = await template_service.finish_update_cycle(
                session=session, user=user, template_id=template_id
            )
            on_loop = [tid for tid in executed if tid == loop_thread]
            assert executed, "入列期間應有 SQL 執行"
            assert on_loop == []
            assert record is not None
        finally:
            event.remove(engine, "before_cursor_execute", record_execution)

        rows = session.exec(select(TaskRecord)).all()
        assert len(rows) == 1
        assert rows[0].task_type == template_service.TASK_UPDATE_CONVERT
        assert rows[0].payload["temp_vmid"] == 9002
        assert rows[0].payload["old_pve_vmid"] == 9001
    finally:
        session.close()
        engine.dispose()


async def test_cancel_update_cycle_real_enqueue_runs_no_sql_on_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """準備階段清錯誤訊息有 commit：入列取 id／payload 不可在 loop 上發 SQL。"""
    from sqlalchemy import event
    from sqlmodel import select

    from app.infrastructure.queue import dispatch as queue_dispatch
    from app.models import TaskRecord

    engine, session, user, template, _user_id, template_id = (
        _sqlite_engine_with_user_and_template(VMTemplateStatus.updating)
    )
    try:
        _expire_after_update_cycle_setup(
            session,
            template,
            source_vmid=9002,
            error_message="previous failure",
        )

        async def no_dispatch(**_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(queue_dispatch, "_dispatch", no_dispatch)

        executed, record_execution = _record_sql_threads(engine)
        loop_thread = threading.get_ident()
        try:
            record = await template_service.cancel_update_cycle(
                session=session, user=user, template_id=template_id
            )
            on_loop = [tid for tid in executed if tid == loop_thread]
            assert executed, "入列期間應有 SQL 執行"
            assert on_loop == []
            assert record is not None
        finally:
            event.remove(engine, "before_cursor_execute", record_execution)

        rows = session.exec(select(TaskRecord)).all()
        assert len(rows) == 1
        assert rows[0].task_type == template_service.TASK_UPDATE_CANCEL
        assert rows[0].payload["temp_vmid"] == 9002
        assert rows[0].payload["pve_vmid"] == 9001
    finally:
        session.close()
        engine.dispose()


async def test_clone_route_real_enqueue_runs_no_sql_on_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """路由組回應（逐筆轉 TaskRecordPublic）也不可在 loop 上重讀過期的 record。"""
    from sqlalchemy import event

    from app.infrastructure.queue import dispatch as queue_dispatch

    engine, session, user, template, _user_id, template_id = (
        _sqlite_engine_with_user_and_template(VMTemplateStatus.ready)
    )
    try:

        def fake_prepare(session: Any, user: Any, template_id: Any, data: Any):
            return template, [
                {"hostname": f"lab-{i + 1:02d}"} for i in range(5)
            ]

        async def no_dispatch(**_kwargs: Any) -> None:
            return None

        monkeypatch.setattr(clone_service, "_prepare_clone", fake_prepare)
        monkeypatch.setattr(queue_dispatch, "_dispatch", no_dispatch)

        executed, record_execution = _record_sql_threads(engine)
        loop_thread = threading.get_ident()
        try:
            response = await template_routes.clone_template(
                session=session,
                current_user=user,
                template_id=template_id,
                body=TemplateCloneRequest(count=5),
            )
            on_loop = [tid for tid in executed if tid == loop_thread]
            assert executed, "入列期間應有 SQL 執行"
            assert on_loop == []
            assert len(response.tasks) == 5
            assert response.failed_count == 0
        finally:
            event.remove(engine, "before_cursor_execute", record_execution)
    finally:
        session.close()
        engine.dispose()
