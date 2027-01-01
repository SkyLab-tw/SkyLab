"""批量克隆入列中途失敗時已入列的任務不該被整體失敗掩蓋；建機前配額複查。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.routes import templates as template_routes
from app.exceptions import ConflictError
from app.models import TaskRecord, TaskRecordStatus, VMTemplateStatus
from app.schemas.template import TemplateCloneRequest, TemplateCloneResponse
from app.services.template import clone_service


def _user() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), role="teacher")


def _prepare_three(session: Any, user: Any, template_id: uuid.UUID, data: Any):
    template = SimpleNamespace(id=template_id)
    payloads = [{"hostname": f"lab-{i + 1:02d}"} for i in range(3)]
    return template, payloads


async def test_request_clone_returns_enqueued_when_one_enqueue_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clone_service, "_prepare_clone", _prepare_three)
    attempts: list[str] = []

    async def flaky_enqueue(**kwargs: Any) -> SimpleNamespace:
        attempts.append(kwargs["payload"]["hostname"])
        if kwargs["payload"]["hostname"] == "lab-02":
            raise RuntimeError("redis down")
        return SimpleNamespace(id=uuid.uuid4(), payload=kwargs["payload"])

    monkeypatch.setattr(clone_service, "enqueue_task", flaky_enqueue)
    records = await clone_service.request_clone(
        session=None,  # type: ignore[arg-type]
        user=_user(),  # type: ignore[arg-type]
        template_id=uuid.uuid4(),
        data=TemplateCloneRequest(count=3),
    )
    assert attempts == ["lab-01", "lab-02", "lab-03"]
    assert [r.payload["hostname"] for r in records] == ["lab-01", "lab-03"]
    assert records.failed_count == 1


async def test_clone_route_reports_failed_count_when_one_enqueue_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第 2 筆入列失敗時，路由回應仍要帶回前後已入列的任務與 failed_count。"""
    monkeypatch.setattr(clone_service, "_prepare_clone", _prepare_three)

    async def flaky_enqueue(**kwargs: Any) -> TaskRecord:
        if kwargs["payload"]["hostname"] == "lab-02":
            raise RuntimeError("redis down")
        return TaskRecord(
            task_type="template.clone",
            user_id=kwargs["user_id"],
            template_id=kwargs["template_id"],
            payload=kwargs["payload"],
            status=TaskRecordStatus.queued,
        )

    monkeypatch.setattr(clone_service, "enqueue_task", flaky_enqueue)
    template_id = uuid.uuid4()
    response = await template_routes.clone_template(
        session=None,  # type: ignore[arg-type]
        current_user=_user(),  # type: ignore[arg-type]
        template_id=template_id,
        body=TemplateCloneRequest(count=3),
    )
    assert len(response.tasks) == 2
    assert response.failed_count == 1


def test_clone_response_failed_count_defaults_to_zero() -> None:
    assert TemplateCloneResponse(tasks=[]).failed_count == 0
    assert TemplateCloneResponse(tasks=[], failed_count=2).failed_count == 2


async def test_request_clone_raises_only_when_every_enqueue_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clone_service, "_prepare_clone", _prepare_three)

    async def always_fail(**_kwargs: Any) -> Any:
        raise RuntimeError("redis down")

    monkeypatch.setattr(clone_service, "enqueue_task", always_fail)
    with pytest.raises(RuntimeError, match="redis down"):
        await clone_service.request_clone(
            session=None,  # type: ignore[arg-type]
            user=_user(),  # type: ignore[arg-type]
            template_id=uuid.uuid4(),
            data=TemplateCloneRequest(count=3),
        )


def test_recheck_clone_quota_checks_one_instance_excluding_self(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_check_quota(session: Any, user_id: uuid.UUID, **kwargs: Any) -> None:
        seen.update(kwargs, user_id=user_id)

    monkeypatch.setattr(clone_service.quota_service, "check_quota", fake_check_quota)
    task_id = uuid.uuid4()
    user_id = uuid.uuid4()
    clone_service._recheck_clone_quota(
        None,  # type: ignore[arg-type]
        user_id=user_id,
        task_id=task_id,
        cores=2,
        memory=2048,
        disk=20,
    )
    assert seen == {
        "delta_cores": 2,
        "delta_memory_mb": 2048,
        "delta_disk_gb": 20,
        "delta_instances": 1,
        "exclude_clone_task_id": task_id,
        "user_id": user_id,
    }


def test_prepare_clone_not_ready_uses_translated_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template = SimpleNamespace(id=uuid.uuid4(), status=VMTemplateStatus.creating)
    monkeypatch.setattr(
        clone_service.template_service, "get_or_404", lambda *_a, **_k: template
    )
    monkeypatch.setattr(
        clone_service.template_service, "require_view", lambda *_a, **_k: None
    )
    monkeypatch.setattr(
        clone_service, "require_template_manage", lambda *_a, **_k: None
    )
    with pytest.raises(ConflictError) as excinfo:
        clone_service._prepare_clone(
            None,  # type: ignore[arg-type]
            _user(),  # type: ignore[arg-type]
            template.id,
            TemplateCloneRequest(count=1),
        )
    assert "建立中" in excinfo.value.message
    assert "creating" not in excinfo.value.message


def test_recheck_clone_quota_propagates_exceeded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def exceeded(*_args: Any, **_kwargs: Any) -> None:
        raise ConflictError("quota exceeded")

    monkeypatch.setattr(clone_service.quota_service, "check_quota", exceeded)
    with pytest.raises(ConflictError):
        clone_service._recheck_clone_quota(
            None,  # type: ignore[arg-type]
            user_id=uuid.uuid4(),
            task_id=uuid.uuid4(),
            cores=None,
            memory=None,
            disk=None,
        )


def _ready_template(template_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(
        id=template_id,
        status=VMTemplateStatus.ready,
        pve_vmid=100,
        name="Ubuntu",
        node="pve1",
        resource_type="qemu",
        default_cores=4,
        default_memory=4096,
        default_disk=40,
        password_settable=True,
    )


def _stub_clone_preflight(
    monkeypatch: pytest.MonkeyPatch,
    template: SimpleNamespace,
    recheck_calls: list[dict[str, Any]],
) -> None:
    """讓 run_clone_task 只走到配額複查，之後在分配 VMID 前停下，不碰資料庫與 PVE。"""

    class _FakeSession:
        def __init__(self, _engine: Any) -> None:
            pass

        def __enter__(self) -> _FakeSession:
            return self

        def __exit__(self, *_exc: Any) -> bool:
            return False

        def get(self, _model: Any, _pk: Any) -> SimpleNamespace:
            return template

    monkeypatch.setattr(clone_service, "Session", lambda _engine: _FakeSession(_engine))
    monkeypatch.setattr(
        clone_service, "_ensure_clone_owner_active", lambda *_a, **_k: None
    )

    def record_recheck(
        _session: Any,
        *,
        user_id: uuid.UUID,
        task_id: uuid.UUID,
        cores: int | None,
        memory: int | None,
        disk: int | None,
    ) -> None:
        recheck_calls.append(
            {
                "user_id": user_id,
                "task_id": task_id,
                "cores": cores,
                "memory": memory,
                "disk": disk,
            }
        )

    monkeypatch.setattr(clone_service, "_recheck_clone_quota", record_recheck)

    def stop_at_allocation_lock() -> Any:
        raise RuntimeError("stop after quota check")

    monkeypatch.setattr(
        clone_service.proxmox_ops, "vmid_allocation_lock", stop_at_allocation_lock
    )


def test_run_clone_task_rechecks_quota_for_personal_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template = _ready_template(uuid.uuid4())
    user_id = uuid.uuid4()
    task_id = uuid.uuid4()
    recheck_calls: list[dict[str, Any]] = []
    _stub_clone_preflight(monkeypatch, template, recheck_calls)

    with pytest.raises(RuntimeError, match="stop after quota check"):
        clone_service.run_clone_task(
            task_id,
            {
                "template_id": str(template.id),
                "user_id": str(user_id),
                "hostname": "lab-01",
            },
        )

    # 沒帶規格時，複查要帶範本預設值
    assert recheck_calls == [
        {
            "user_id": user_id,
            "task_id": task_id,
            "cores": 4,
            "memory": 4096,
            "disk": 40,
        }
    ]


def test_run_clone_task_skips_quota_recheck_for_batch_clone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template = _ready_template(uuid.uuid4())
    recheck_calls: list[dict[str, Any]] = []
    _stub_clone_preflight(monkeypatch, template, recheck_calls)

    with pytest.raises(RuntimeError, match="stop after quota check"):
        clone_service.run_clone_task(
            uuid.uuid4(),
            {
                "template_id": str(template.id),
                "user_id": str(uuid.uuid4()),
                "hostname": "lab-01",
                "batch_job_id": str(uuid.uuid4()),
                "cores": 2,
                "memory": 2048,
                "disk": 20,
            },
        )

    assert recheck_calls == []
