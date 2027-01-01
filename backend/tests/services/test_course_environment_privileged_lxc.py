"""教學環境的 LXC 一律是非特權容器，擋在兩頭：

- 進來的請求：``custom_unprivileged=false`` 一律拒絕（建立、更新、發布草稿，管理員也一樣）
- 建機：資料列或已送出的工作不論存的是什麼，送給 PVE 的都是 ``unprivileged=1``

建機這一段用真的 worker 與 ``provisioning_service.create_lxc`` 跑（SQLite），只替換
PVE、IP 與防火牆，斷言的是最後送給 PVE 的參數。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.deps import get_current_user, get_db
from app.api.routes import course_environments as routes
from app.core.i18n import t
from app.exceptions import BadRequestError
from app.models import (
    BatchProvisionJob,
    BatchProvisionJobStatus,
    ClassCapacityReservation,
    CourseEnvironment,
    CourseEnvironmentNode,
    CourseEnvironmentVersion,
    CourseEnvironmentVersionStatus,
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    TeachingClassStudent,
    User,
    UserRole,
)
from app.schemas.course_environment import EnvironmentDraftIn
from app.schemas.teaching_class import MachineNodeIn
from app.services import quick_practice
from app.services.course_environment import environment_service
from app.services.proxmox import provisioning_service
from app.services.resource import reset_service
from app.services.teaching import class_provision_service, class_status_service
from app.services.vm import batch_provision_service

IMAGE = "local:vztmpl/debian.tar.zst"


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(batch_provision_service, "engine", engine)
    monkeypatch.setattr(
        environment_service.proxmox_service,
        "get_lxc_template_node_map",
        lambda: {IMAGE: "pve1"},
    )
    with Session(engine) as session:
        yield session


def _user(db: Session, role: UserRole) -> User:
    user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", role=role)
    db.add(user)
    db.commit()
    return user


@pytest.fixture
def teacher(db: Session) -> User:
    return _user(db, UserRole.teacher)


def _client(db: Session, user: User) -> TestClient:
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


def _payload(**node: Any) -> dict[str, Any]:
    return {
        "name": "Lab",
        "usage_scope": "both",
        "nodes": [
            {
                "node_key": "box",
                "source_type": "custom",
                "custom_image_ref": IMAGE,
                "name": "Box",
                "role": "server",
                "resource_type": "lxc",
                "cpu": 1,
                "memory_mb": 512,
                "disk_gb": 8,
                **node,
            }
        ],
    }


def _stored_environment(
    db: Session,
    owner: User,
    *,
    status: CourseEnvironmentVersionStatus = CourseEnvironmentVersionStatus.published,
) -> tuple[CourseEnvironment, CourseEnvironmentVersion]:
    """限制加上之前就存下來的環境：機器節點的 custom_unprivileged 是 False。"""
    environment = CourseEnvironment(owner_id=owner.id, name="Old", usage_scope="both")
    version = CourseEnvironmentVersion(
        environment_id=environment.id, version=1, status=status
    )
    db.add_all([environment, version])
    db.flush()
    db.add(
        CourseEnvironmentNode(
            version_id=version.id,
            node_key="box",
            source_type="custom",
            custom_image_ref=IMAGE,
            custom_unprivileged=False,
            name="Box",
            role="server",
            resource_type="lxc",
            cpu=1,
            memory_mb=512,
            disk_gb=8,
            sort_order=0,
        )
    )
    db.commit()
    return environment, version


# ---------------------------------------------------------------------------
# 請求
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", [UserRole.teacher, UserRole.admin])
@pytest.mark.parametrize("value", [False, "false", 0])
def test_create_refuses_a_privileged_container(
    db: Session, role: UserRole, value: object
) -> None:
    response = _client(db, _user(db, role)).post(
        "/course-environments", json=_payload(custom_unprivileged=value)
    )

    assert response.status_code == 422
    error = response.json()["detail"][0]
    assert error["loc"] == ["body", "nodes", 0, "custom_unprivileged"]
    assert t("course_env.node_privileged_not_allowed") in error["msg"]
    assert db.exec(select(CourseEnvironment)).all() == []


def test_update_refuses_a_privileged_container(db: Session, teacher: User) -> None:
    client = _client(db, teacher)
    created = client.post("/course-environments", json=_payload())
    assert created.status_code == 201

    response = client.put(
        f"/course-environments/{created.json()['id']}",
        json=_payload(custom_unprivileged=False),
    )

    assert response.status_code == 422
    assert db.exec(select(CourseEnvironmentNode)).one().custom_unprivileged is True


@pytest.mark.parametrize("extra", [{}, {"custom_unprivileged": True}])
def test_unprivileged_containers_are_still_accepted(
    db: Session, teacher: User, extra: dict[str, Any]
) -> None:
    response = _client(db, teacher).post("/course-environments", json=_payload(**extra))

    assert response.status_code == 201
    assert response.json()["nodes"][0]["custom_unprivileged"] is True


def test_publishing_a_draft_that_asks_for_a_privileged_container_is_refused(
    db: Session, teacher: User
) -> None:
    """草稿不驗內容，發布時才擋；訊息要指出是哪一台。"""
    draft = environment_service.create_draft(
        db,
        teacher,
        EnvironmentDraftIn(
            configuration=_payload(custom_unprivileged=False), editor={}
        ),
    )
    environment = db.get(CourseEnvironment, draft["id"])
    assert environment is not None

    with pytest.raises(BadRequestError) as caught:
        environment_service.publish(db, environment, teacher)

    assert str(caught.value) == t(
        "course_env.publish_machine_detail",
        machine=t("course_env.publish_machine_named", name="Box"),
        detail=t("course_env.node_privileged_not_allowed"),
    )
    assert db.exec(select(CourseEnvironmentNode)).all() == []


def test_class_machine_schema_refuses_a_privileged_container() -> None:
    fields = {
        "node_key": "box",
        "name": "Box",
        "role": "server",
        "resource_type": "lxc",
        "cpu": 1,
        "memory_mb": 512,
        "disk_gb": 8,
    }
    assert MachineNodeIn(**fields).custom_unprivileged is True
    with pytest.raises(ValidationError):
        MachineNodeIn(**fields, custom_unprivileged=False)


# ---------------------------------------------------------------------------
# 既有的環境資料列
# ---------------------------------------------------------------------------


def test_stored_environment_is_shown_the_way_it_will_be_built(
    db: Session, teacher: User
) -> None:
    """讀出來的設定原樣送回去存檔不會被拒絕，老師不會卡在改不了的舊值。"""
    environment, _version = _stored_environment(
        db, teacher, status=CourseEnvironmentVersionStatus.draft
    )
    client = _client(db, teacher)

    node = client.get(f"/course-environments/{environment.id}").json()["nodes"][0]
    assert node["custom_unprivileged"] is True

    saved = client.put(f"/course-environments/{environment.id}", json=_payload(**node))
    assert saved.status_code == 200
    assert db.exec(select(CourseEnvironmentNode)).one().custom_unprivileged is True


def test_publishing_a_stored_privileged_configuration_makes_it_unprivileged(
    db: Session, teacher: User
) -> None:
    environment, version = _stored_environment(
        db, teacher, status=CourseEnvironmentVersionStatus.draft
    )

    result = environment_service.publish(db, environment, teacher)

    assert result["status"] == CourseEnvironmentVersionStatus.published
    db.expire_all()
    node = db.exec(select(CourseEnvironmentNode)).one()
    assert node.custom_unprivileged is True
    # 雜湊算的是發布後真正的內容
    assert version.configuration_hash == environment_service.configuration_hash(
        version, [node], [], []
    )


# ---------------------------------------------------------------------------
# 建機
# ---------------------------------------------------------------------------


@pytest.fixture
def pve_creates(db: Session, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """跑真的 worker 與 create_lxc，收集送給 PVE 的建立參數。"""
    created: list[dict[str, Any]] = []
    vmids = count(700)
    ps = provisioning_service
    monkeypatch.setattr(
        ps.proxmox_service,
        "create_lxc",
        lambda _node, **config: created.append(config) or "UPID:create",
    )
    monkeypatch.setattr(
        ps.proxmox_service, "vmid_allocation_lock", lambda **_: nullcontext()
    )
    monkeypatch.setattr(ps, "allocate_free_vmid", lambda _session: next(vmids))
    monkeypatch.setattr(ps, "_resolve_managed_storage", lambda **_: "local-lvm")
    monkeypatch.setattr(
        ps, "get_proxmox_settings_for_node", lambda _n: SimpleNamespace(pool_name="p")
    )
    monkeypatch.setattr(ps, "get_connection_id_for_node", lambda _n: None)
    monkeypatch.setattr(ps, "initial_guest_os_identity", lambda **_: None)
    monkeypatch.setattr(ps.firewall_service, "setup_default_rules", lambda *_: None)
    monkeypatch.setattr(
        ps.operation_lease_service, "settle_abandoned_leases", lambda _session: None
    )
    monkeypatch.setattr(
        ps.operation_lease_service, "lease", lambda *_a, **_k: nullcontext()
    )
    monkeypatch.setattr(
        ps.operation_lease_service, "ensure_current_owner", lambda *_a, **_k: None
    )
    ip = ps.ip_management_service
    monkeypatch.setattr(
        ip,
        "get_network_config_for_vm",
        lambda _session: {
            "bridge_name": "vmbr1",
            "prefix_len": 24,
            "gateway": "10.0.0.1",
        },
    )
    monkeypatch.setattr(ip, "allocate_ip", lambda *_a, **_k: "10.0.0.71")
    monkeypatch.setattr(ip, "link_ip_to_resource", lambda *_a, **_k: True)
    monkeypatch.setattr(ip, "ensure_subnet_configured", lambda _session: None)
    monkeypatch.setattr(ip, "get_ip_stats", lambda _session: {"available": 100})
    monkeypatch.setattr(ps.audit_service, "log_action", lambda **_: None)
    monkeypatch.setattr(
        batch_provision_service, "_class_target_node", lambda **_: "pve1"
    )
    monkeypatch.setattr(reset_service, "ensure_init_snapshot", lambda _vmid: None)
    monkeypatch.setattr(
        class_status_service.class_network_service,
        "apply_class_topology",
        lambda _session, **_: [],
    )
    return created


def _class_with_student(db: Session, owner: User) -> tuple[TeachingClass, User]:
    today = datetime.now(UTC).date()
    item = TeachingClass(
        owner_id=owner.id,
        name="Linux",
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=today,
        end_date=today + timedelta(days=90),
        status=TeachingClassStatus.planning,
    )
    student = _user(db, UserRole.student)
    db.add(item)
    db.flush()
    db.add(TeachingClassStudent(class_id=item.id, user_id=student.id))
    db.add(
        ClassCapacityReservation(
            class_id=item.id,
            course_version_id=uuid.uuid4(),
            student_count=1,
            machine_count=1,
            cpu_cores=1,
            memory_mb=512,
            disk_gb=8,
            ip_count=1,
            network_count=1,
            status="reserved",
        )
    )
    db.commit()
    return item, student


def _submit(
    db: Session, item: TeachingClass, node: TeachingClassMachineNode, student: User
) -> BatchProvisionJob:
    job_id = class_provision_service.submit_node_job(
        db, item=item, node=node, member_user_ids=[student.id]
    )
    node.batch_job_id = job_id
    item.status = TeachingClassStatus.provisioning
    job = db.get(BatchProvisionJob, job_id)
    assert job is not None
    job.status = BatchProvisionJobStatus.approved
    db.add_all([node, item, job])
    db.commit()
    return job


def _assert_built_unprivileged(
    db: Session, created: list[dict[str, Any]], student: User
) -> None:
    db.expire_all()
    # 機器真的建起來、也掛在學生名下：不是因為建機失敗才沒有特權容器
    assert [row.user_id for row in db.exec(select(Resource)).all()] == [student.id]
    assert [(c["ostemplate"], c["unprivileged"]) for c in created] == [(IMAGE, 1)]


def test_class_using_a_stored_privileged_environment_gets_unprivileged_containers(
    db: Session, teacher: User, pve_creates: list[dict[str, Any]]
) -> None:
    """從選課、送出到建機整條走完：舊的已發布版本不會再建出特權容器。"""
    _environment, version = _stored_environment(db, teacher)
    item, student = _class_with_student(db, teacher)

    class_provision_service.select_course(
        db, item=item, course_version_id=version.id, current_user=teacher
    )
    node = db.exec(select(TeachingClassMachineNode)).one()
    assert node.custom_unprivileged is True
    job = _submit(db, item, node, student)
    batch_provision_service._run_queue(job.id)

    _assert_built_unprivileged(db, pve_creates, student)


def test_class_that_already_copied_the_privileged_setting_builds_unprivileged(
    db: Session, teacher: User, pve_creates: list[dict[str, Any]]
) -> None:
    """限制加上之前就選好課的班級：之後送出、重試或補加學生都照非特權建。"""
    item, student = _class_with_student(db, teacher)
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key="box",
        source_type="custom",
        custom_image_ref=IMAGE,
        custom_unprivileged=False,
        name="Box",
        role="server",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
        sort_order=0,
    )
    db.add(node)
    db.commit()

    batch_provision_service._run_queue(_submit(db, item, node, student).id)

    _assert_built_unprivileged(db, pve_creates, student)


def test_job_submitted_with_the_privileged_setting_builds_unprivileged(
    db: Session, teacher: User, pve_creates: list[dict[str, Any]]
) -> None:
    """限制加上之前就送出、還在等審核或等 worker 的工作。"""
    item, student = _class_with_student(db, teacher)
    _environment, version = _stored_environment(db, teacher)
    class_provision_service.select_course(
        db, item=item, course_version_id=version.id, current_user=teacher
    )
    node = db.exec(select(TeachingClassMachineNode)).one()
    job = _submit(db, item, node, student)
    job.template_params = {**job.template_params, "unprivileged": False}
    db.add(job)
    db.commit()

    batch_provision_service._run_queue(job.id)

    _assert_built_unprivileged(db, pve_creates, student)


def test_quick_practice_ignores_a_stored_privileged_setting(
    db: Session, teacher: User
) -> None:
    from app.repositories import vm_request as vm_request_repo

    environment, _version = _stored_environment(db, teacher)
    now = datetime.now(UTC)
    request = quick_practice._machine_request(
        session=db,
        node=db.exec(select(CourseEnvironmentNode)).one(),
        environment=environment,
        practice_session_id=uuid.uuid4(),
        now=now,
        expires_at=now + timedelta(hours=3),
    )

    stored = vm_request_repo.create_vm_request(
        session=db,
        vm_request_in=request,
        user_id=teacher.id,
        encrypted_password="x",
        request_kind="quick_template",
    )

    assert stored.unprivileged is True
