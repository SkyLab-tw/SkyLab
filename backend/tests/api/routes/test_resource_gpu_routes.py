"""顯卡調整的三個端點（``resource_settings``）：權限與回應形狀。

不用 conftest 的 ``client``／``db``（要真的 PostgreSQL）：建一個只掛這個 router 的
FastAPI app，用 ``dependency_overrides`` 換掉「目前使用者」「資料庫 session」與
「資源資訊」（後者原本會做擁有者檢查再查 PVE；換掉之後，擋人的只剩路由自己呼叫的
``require_resource_management`` 與 ``AdminUser``，測得到路由有沒有呼叫它們）。
service 以下走真的程式，PVE 換成 ``tests/services/test_spec_change_gpu`` 的替身。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime, time

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.api.deps.auth import get_current_user
from app.api.deps.database import get_db
from app.api.deps.proxmox import check_resource_ownership, get_resource_info
from app.api.routes import resource_settings
from app.core.i18n import t
from app.exceptions import AppError, BadRequestError
from app.models import (
    Resource,
    SpecChangeRequest,
    SpecChangeType,
    TeachingClass,
    TeachingClassStatus,
    User,
)
from app.schemas import GpuSelection, SpecChangeRequestCreate
from app.schemas.gpu import GPUProfileOption, GPUSummary
from app.services.proxmox import gpu_service
from app.services.vm import spec_change_service as svc
from tests.services.test_spec_change_gpu import (
    VMID,
    Env,
    gpu,
    make_env,
    memory_session,
)

BASE = f"/api/v1/resources/{VMID}"


@pytest.fixture()
def session() -> Iterator[Session]:
    yield from memory_session()


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch, session: Session) -> Env:
    environment = make_env(monkeypatch, session)
    environment.world.gpus.attached = [gpu(0, "gpu0")]
    environment.world.gpus.free = {"gpu0": {"pve-a": 1}, "gpu1": {"pve-a": 1}}
    environment.world.gpus.profiles = {("gpu1", "pve-a"): ["nvidia-4"]}
    return environment


def _client(env: Env, user: User) -> TestClient:
    app = FastAPI()
    app.include_router(resource_settings.router, prefix="/api/v1")

    @app.exception_handler(AppError)
    async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        # 和 app.main 的全域 handler 一樣
        return JSONResponse(
            status_code=exc.status_code, content={"detail": exc.message}
        )

    def db() -> Iterator[Session]:
        yield env.session

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = db

    def resource_info(vmid: int) -> dict:
        # The real ResourceInfoDep performs this check before the route. Keep it
        # in the override so the route tests also cover class-member read access.
        check_resource_ownership(vmid, user, env.session)
        return {
            "vmid": vmid,
            "node": "pve-a",
            "type": "qemu",
            "name": "gpu-vm",
        }

    app.dependency_overrides[get_resource_info] = resource_info
    return TestClient(app)


def _requests(env: Env) -> list[SpecChangeRequest]:
    env.session.expire_all()
    return list(env.session.exec(select(SpecChangeRequest)).all())


def test_put_gpus_requires_admin(env: Env) -> None:
    body = {"gpus": [{"mapping_id": "gpu1", "mdev_profile": None}]}
    for user in (env.owner, env.stranger):
        response = _client(env, user).put(f"{BASE}/gpus", json=body)
        assert response.status_code == 403, response.text
    assert _requests(env) == []
    assert env.pve.calls == []


def test_put_gpus_by_admin_is_accepted(env: Env) -> None:
    body = {
        "gpus": [
            {"mapping_id": "gpu0", "mdev_profile": None},
            {"mapping_id": "gpu1", "mdev_profile": ""},
        ]
    }
    response = _client(env, env.admin).put(f"{BASE}/gpus", json=body)

    assert response.status_code == 202, response.text
    payload = response.json()
    assert payload["task_id"] == f"spec-apply-{payload['request']['id']}"
    request = payload["request"]
    assert request["change_type"] == "gpu"
    assert request["direct"] is True
    assert request["user_id"] == str(env.owner.id)
    assert request["reviewer_name"] == "Admin A"
    assert request["apply_started_at"] is not None
    assert [item["label"] for item in request["requested_gpus"]] == [
        "RTX 4090",
        "NVIDIA A100 80GB · A100-4C",
    ]
    assert [item["mapping_id"] for item in request["current_gpus"]] == ["gpu0"]
    assert request["current_node"] == "pve-a"
    assert len(env.submitted) == 1


def test_put_gpus_validates_body(env: Env) -> None:
    client = _client(env, env.admin)
    too_many = {"gpus": [{"mapping_id": "gpu0"}] * 17}
    assert client.put(f"{BASE}/gpus", json=too_many).status_code == 422
    assert client.put(f"{BASE}/gpus", json={}).status_code == 422
    expected_too_many = {"gpus": [], "expected": [{"mapping_id": "gpu0"}] * 17}
    assert client.put(f"{BASE}/gpus", json=expected_too_many).status_code == 422
    assert _requests(env) == []


def test_put_gpus_passes_expected_to_service(env: Env) -> None:
    """畫面上的「目前掛的」和 PVE 不同：路由把 ``expected`` 交給 service，回 409。"""
    client = _client(env, env.admin)
    body = {
        "gpus": [{"mapping_id": "gpu1", "mdev_profile": "nvidia-4"}],
        "expected": [],
    }

    response = client.put(f"{BASE}/gpus", json=body)

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == t("gpu_change.current_changed")
    assert _requests(env) == []

    body["expected"] = [{"mapping_id": "gpu0", "mdev_profile": None}]
    assert client.put(f"{BASE}/gpus", json=body).status_code == 202


def test_get_gpus_and_options_require_management(env: Env) -> None:
    stranger = _client(env, env.stranger)
    assert stranger.get(f"{BASE}/gpus").status_code == 403
    assert stranger.get(f"{BASE}/gpu-options").status_code == 403
    assert env.vm_gpu_calls == []

    owner = _client(env, env.owner)
    gpus = owner.get(f"{BASE}/gpus")
    assert gpus.status_code == 200, gpus.text
    assert gpus.json()["adjustable"] is True
    assert [item["mapping_id"] for item in gpus.json()["data"]] == ["gpu0"]

    options = owner.get(f"{BASE}/gpu-options")
    assert options.status_code == 200, options.text
    assert options.json()["current_node"] == "pve-a"
    # 兩種模式權限相同；模式只影響清單怎麼算
    assert owner.get(f"{BASE}/gpu-options", params={"mode": "add"}).status_code == 200
    assert owner.get(f"{BASE}/gpu-options", params={"mode": "bogus"}).status_code == 422


def test_class_member_gets_fixed_spec_gpu_card_but_not_options_or_writes(env: Env) -> None:
    teaching_class = TeachingClass(
        owner_id=env.admin.id,
        name="GPU class",
        code="gpu-class",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
        weekday=1,
        start_time=time(9, 0),
        end_time=time(12, 0),
        status=TeachingClassStatus.active,
    )
    env.session.add(teaching_class)
    env.session.flush()
    resource = env.session.get(Resource, VMID)
    resource.teaching_class_id = teaching_class.id
    resource.allocation_scope = "teaching_class"
    env.session.add(resource)
    env.session.commit()

    member = _client(env, env.owner)
    response = member.get(f"{BASE}/gpus")

    assert response.status_code == 200, response.text
    assert response.json()["adjustable"] is False
    assert response.json()["locked_reason"] == "fixed_spec"
    assert [item["mapping_id"] for item in response.json()["data"]] == ["gpu0"]
    assert member.get(f"{BASE}/gpu-options").status_code == 403
    assert member.put(f"{BASE}/gpus", json={"gpus": []}).status_code == 403


def test_fixed_spec_gpu_options_reject_like_write(env: Env) -> None:
    resource = env.session.get(Resource, VMID)
    resource.allocation_scope = "teaching_class"
    env.session.add(resource)
    env.session.commit()

    options = _client(env, env.admin).get(f"{BASE}/gpu-options")
    direct_write = _client(env, env.admin).put(f"{BASE}/gpus", json={"gpus": []})

    assert options.status_code == direct_write.status_code == 400
    assert options.json()["detail"] == direct_write.json()["detail"] == t(
        "spec_change.class_machine_spec_fixed"
    )


def test_non_admin_gpu_options_mark_single_gpu_rule_unselectable(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gpu_service,
        "list_gpu_options",
        lambda _node=None: [
            GPUSummary(
                mapping_id="gpu1",
                has_mdev=True,
                profiles=[GPUProfileOption(mdev_type="nvidia-4")],
            )
        ],
    )

    response = _client(env, env.owner).get(f"{BASE}/gpu-options", params={"mode": "add"})

    assert response.status_code == 200, response.text
    (option,) = response.json()["data"]
    assert option["selectable"] is False
    assert option["blocked_reason"] == t("gpu_change.single_gpu_only")

    # The same requested two-card change is rejected by the write service for
    # this non-admin owner; the read model must not offer it as selectable.
    with pytest.raises(BadRequestError) as excinfo:
        svc.create(
            session=env.session,
            request_in=SpecChangeRequestCreate(
                vmid=VMID,
                change_type=SpecChangeType.gpu,
                reason="Need two GPU cards for a course",
                requested_gpus=[
                    GpuSelection(mapping_id="gpu0"),
                    GpuSelection(mapping_id="gpu1", mdev_profile="nvidia-4"),
                ],
            ),
            user=env.owner,
        )
    assert excinfo.value.message == t("gpu_change.single_gpu_only")


def test_replace_option_matching_current_gpu_is_not_selectable(env: Env) -> None:
    response = _client(env, env.owner).get(f"{BASE}/gpu-options")

    assert response.status_code == 200, response.text
    (option,) = response.json()["data"]
    assert option["selectable"] is False
    assert option["blocked_reason"] == t("gpu_change.no_change")

    with pytest.raises(BadRequestError) as excinfo:
        svc.create(
            session=env.session,
            request_in=SpecChangeRequestCreate(
                vmid=VMID,
                change_type=SpecChangeType.gpu,
                reason="Keep the currently attached GPU",
                requested_gpus=[GpuSelection(mapping_id="gpu0")],
            ),
            user=env.owner,
        )
    assert excinfo.value.message == t("gpu_change.no_change")


def test_option_filling_to_current_profile_is_not_selectable(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.world.gpus.attached = [gpu(0, "gpu0", "nvidia-4")]
    env.world.gpus.free = {"gpu0": {"pve-a": 1}}
    env.world.gpus.profiles = {("gpu0", "pve-a"): ["nvidia-4"]}
    monkeypatch.setattr(
        gpu_service,
        "list_gpu_options",
        lambda _node=None: [
            GPUSummary(
                mapping_id="gpu0",
                has_mdev=True,
                profiles=[GPUProfileOption(mdev_type="nvidia-4")],
            )
        ],
    )

    response = _client(env, env.owner).get(f"{BASE}/gpu-options")

    assert response.status_code == 200, response.text
    (option,) = response.json()["data"]
    assert option["selectable"] is False
    assert option["blocked_reason"] == t("gpu_change.no_change")

    with pytest.raises(BadRequestError) as excinfo:
        svc.create(
            session=env.session,
            request_in=SpecChangeRequestCreate(
                vmid=VMID,
                change_type=SpecChangeType.gpu,
                reason="Keep the current GPU profile",
                requested_gpus=[GpuSelection(mapping_id="gpu0")],
            ),
            user=env.owner,
        )
    assert excinfo.value.message == t("gpu_change.no_change")


def test_two_profile_options_keep_valid_alternate_actionable(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.world.gpus.attached = [gpu(0, "gpu0", "nvidia-4")]
    env.world.gpus.free = {"gpu0": {"pve-a": 2}}
    env.world.gpus.profiles = {("gpu0", "pve-a"): ["nvidia-4", "nvidia-8"]}
    monkeypatch.setattr(
        gpu_service,
        "list_gpu_options",
        lambda _node=None: [
            GPUSummary(
                mapping_id="gpu0",
                has_mdev=True,
                profiles=[
                    GPUProfileOption(mdev_type="nvidia-4", vram_mb=4096),
                    GPUProfileOption(mdev_type="nvidia-8", vram_mb=8192),
                ],
            )
        ],
    )

    response = _client(env, env.owner).get(f"{BASE}/gpu-options")

    assert response.status_code == 200, response.text
    (option,) = response.json()["data"]
    assert option["selectable"] is True
    assert option["blocked_reason"] is None
    assert [(p["mdev_type"], p["creatable"]) for p in option["profiles"]] == [
        ("nvidia-4", False),
        ("nvidia-8", True),
    ]

    with pytest.raises(BadRequestError) as excinfo:
        svc.create(
            session=env.session,
            request_in=SpecChangeRequestCreate(
                vmid=VMID,
                change_type=SpecChangeType.gpu,
                reason="Keep the current GPU profile",
                requested_gpus=[
                    GpuSelection(mapping_id="gpu0", mdev_profile="nvidia-4")
                ],
            ),
            user=env.owner,
        )
    assert excinfo.value.message == t("gpu_change.no_change")

    created = svc.create(
        session=env.session,
        request_in=SpecChangeRequestCreate(
            vmid=VMID,
            change_type=SpecChangeType.gpu,
            reason="Move to the alternate GPU profile",
            requested_gpus=[
                GpuSelection(mapping_id="gpu0", mdev_profile="nvidia-8")
            ],
        ),
        user=env.owner,
    )
    assert created.requested_gpus[0].mdev_profile == "nvidia-8"


def test_gpu_routes_hide_trashed_machine_from_admin(env: Env) -> None:
    resource = env.session.get(Resource, VMID)
    resource.trashed_at = datetime.now(UTC)
    resource.trashed_by_id = env.admin.id
    env.session.add(resource)
    env.session.commit()
    admin = _client(env, env.admin)

    assert admin.get(f"{BASE}/gpus").status_code == 404
    assert admin.get(f"{BASE}/gpu-options").status_code == 404
    assert admin.put(f"{BASE}/gpus", json={"gpus": []}).status_code == 404
    assert env.vm_gpu_calls == []
    assert env.pve.calls == []
