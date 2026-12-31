"""顯卡調整接進規格調整申請：送單、核准、開始套用、管理員直接調整、公開欄位。

背景執行（``_run_gpu_apply``）在 ``test_spec_change_gpu_apply_flow.py``，三個 API
在 ``tests/api/routes/test_resource_gpu_routes.py``；兩邊都用這裡的 ``make_env``。

PVE 一律用替身；資料庫是記憶體 SQLite（不用 conftest 的 ``db``）。機器固定是
VMID 150，在 pve-a 上；同一個連線還有 pve-b、pve-c。planner 與搬移檢查讀的替身在
``tests/utils/gpu_change_fakes``（``world``），``spec_change_service`` 自己呼叫的
operations 函式在這裡的 ``SvcPve``。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.i18n import t
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
)
from app.models import (
    AuditAction,
    AuditLog,
    ProxmoxNode,
    ProxmoxStorage,
    Resource,
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestStatus,
    SpecChangeType,
    TaskRecord,
    TaskRecordStatus,
    User,
    UserRole,
    VMTemplate,
    VMTemplateStatus,
)
from app.repositories import spec_change_request as spec_repo
from app.schemas import GpuSelection, SpecChangeRequestCreate, SpecChangeRequestReview
from app.schemas.gpu import GPUDeviceMap, GPUMappingDetail, GPUProfileOption, GPUSummary
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.proxmox.gpu_assignment_service import GpuSpec, MachineFootprint, VmGpu
from app.services.resource import operation_lease_service as operation_leases
from app.services.resource import reset_service, resource_service
from app.services.template import template_service
from app.services.user import audit_service
from app.services.vm import gpu_change_guard, gpu_move_check, pending_capacity
from app.services.vm import spec_change_service as svc
from tests.utils.gpu_change_fakes import VMID, World, install_world

REASON = "Need a GPU for the deep learning course"
NODES = ("pve-a", "pve-b", "pve-c")

# 模組載入時拿到的是真的函式（install_world 之後會換成替身）
_REAL_FREE_SLOTS = gas.free_slots_by_node
_REAL_FREE_SLOTS_DETAILED = gas.free_slots_by_node_detailed
_REAL_BATCH = gas.free_slots_for_requested_groups

GPUS = Iterator[tuple[str, str | None]]


# ---------------------------------------------------------------------------
# 環境
# ---------------------------------------------------------------------------


def memory_session() -> Iterator[Session]:
    """記憶體 SQLite，已有 pve-a／b／c 三個節點列。

    用 StaticPool：API 測試的路由在別的執行緒跑，每個執行緒都要看到同一個資料庫。
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        for name in NODES:
            s.add(ProxmoxNode(name=name, host=f"{name}.example"))
        s.commit()
        yield s


class SvcPve:
    """``spec_change_service`` 直接呼叫的 operations 函式；``calls`` 依序記下每次呼叫。"""

    def __init__(self, world: World) -> None:
        self.world = world
        self.node = "pve-a"
        self.lock: str | None = None
        # 依序給 get_status 的回應；只剩一個時一直給它
        self.statuses: list[str] = ["stopped"]
        self.start_error: Exception | None = None
        self.calls: list[str] = []
        self.listing: list[dict[str, Any]] = [
            {"vmid": VMID, "name": "gpu-vm", "node": "pve-a"}
        ]

    def find_resource(self, vmid: int) -> dict:
        self.calls.append(f"find_resource:{vmid}")
        if vmid != VMID:
            raise NotFoundError(f"Resource {vmid} not found")
        return {"vmid": VMID, "node": self.node, "type": "qemu", "name": "gpu-vm"}

    def get_config(self, node: str, vmid: int, resource_type: str, **_: Any) -> dict:
        self.calls.append(f"get_config@{node}")
        config = dict(self.world.pve.config)
        if self.lock:
            config["lock"] = self.lock
        return config

    def get_status(self, node: str, vmid: int, resource_type: str) -> dict:
        self.calls.append(f"get_status@{node}")
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {"status": status}

    def control(self, node: str, vmid: int, resource_type: str, action: str) -> None:
        self.calls.append(f"control:{action}@{node}")
        if action == "start" and self.start_error is not None:
            raise self.start_error

    def list_all_resources(self) -> list[dict[str, Any]]:
        self.calls.append("list_all_resources")
        return [dict(item) for item in self.listing]

    def get_current_specs(self, node: str, vmid: int, resource_type: str) -> dict:
        self.calls.append(f"get_current_specs@{node}")
        return {"cpu": 2, "memory": 2048, "disk": 20}


MAPPINGS = [
    GPUMappingDetail(id="gpu0", description="RTX 4090"),
    GPUMappingDetail(
        id="gpu1",
        description="NVIDIA A100 80GB",
        has_mdev=True,
        profiles=[GPUProfileOption(mdev_type="nvidia-4", name="A100-4C", vram_mb=4096)],
    ),
]

OPTIONS = [
    GPUSummary(
        mapping_id="gpu0",
        description="RTX 4090",
        model="RTX 4090",
        vram="24 GB",
        node="pve-a, pve-b",
        device_count=2,
        capacity_count=2,
        available_count=1,
        used_count=1,
    ),
]


@dataclass
class Env:
    session: Session
    world: World
    pve: SvcPve
    owner: User
    admin: User
    stranger: User
    submitted: list[dict[str, Any]]
    option_calls: list[str | None] = field(default_factory=list)
    vm_gpu_calls: list[tuple[str, int]] = field(default_factory=list)


def _user(session: Session, email: str, role: UserRole, full_name: str | None) -> User:
    user = User(email=email, hashed_password="x", role=role, full_name=full_name)
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def make_env(monkeypatch: pytest.MonkeyPatch, session: Session) -> Env:
    """VMID 150 是 owner 的個人機，在 pve-a、沒掛顯卡；gpu0 在 pve-a 有一個空位。"""
    world = install_world(monkeypatch, session)
    world.gpus.free = {"gpu0": {"pve-a": 1}}
    pve = SvcPve(world)
    monkeypatch.setattr(svc, "proxmox_service", pve)
    monkeypatch.setattr(gpu_move_check, "proxmox_service", pve)
    monkeypatch.setattr(gpu_move_check, "move_blockers", lambda *_a, **_k: [])
    monkeypatch.setattr(gpu_service, "list_gpu_mappings", lambda: list(MAPPINGS))
    engine = session.get_bind()
    monkeypatch.setattr(svc, "_open_session", lambda: Session(engine))
    submitted: list[dict[str, Any]] = []

    def submit_sync(func: Any, *args: Any, name: str, task_id: str) -> str:
        submitted.append({"func": func, "args": args, "name": name, "task_id": task_id})
        return task_id

    monkeypatch.setattr(svc.background_tasks, "submit_sync", submit_sync)
    monkeypatch.setattr(svc.background_tasks, "is_active", lambda _task_id: False)
    env = Env(
        session=session,
        world=world,
        pve=pve,
        owner=_user(session, "owner@example.com", UserRole.student, "Owner O"),
        admin=_user(session, "admin@example.com", UserRole.admin, "Admin A"),
        stranger=_user(session, "stranger@example.com", UserRole.student, None),
        submitted=submitted,
    )

    def list_gpu_options(node: str | None = None) -> list[GPUSummary]:
        env.option_calls.append(node)
        return [option.model_copy(deep=True) for option in OPTIONS]

    monkeypatch.setattr(gpu_service, "list_gpu_options", list_gpu_options)
    fake_list_vm_gpus = gas.list_vm_gpus

    def list_vm_gpus(node: str, vmid: int) -> list[VmGpu]:
        env.vm_gpu_calls.append((node, vmid))
        return fake_list_vm_gpus(node, vmid)

    monkeypatch.setattr(gas, "list_vm_gpus", list_vm_gpus)
    session.add(
        Resource(
            vmid=VMID,
            user_id=env.owner.id,
            environment_type="Owned VM",
            created_at=datetime.now(UTC),
        )
    )
    session.commit()
    return env


@pytest.fixture()
def session() -> Iterator[Session]:
    yield from memory_session()


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch, session: Session) -> Env:
    return make_env(monkeypatch, session)


def gpu(slot: int, mapping_id: str, profile: str | None = None) -> VmGpu:
    raw = f"mapping={mapping_id}" + (f",mdev={profile}" if profile else "")
    return VmGpu(slot=slot, mapping_id=mapping_id, mdev_profile=profile, raw=raw)


def gpu_request(
    session: Session,
    *,
    user_id: uuid.UUID,
    vmid: int = VMID,
    status: SpecChangeRequestStatus = SpecChangeRequestStatus.pending,
    current: tuple[tuple[str, str | None], ...] = (),
    requested: tuple[tuple[str, str | None], ...] = (("gpu0", None),),
    target_node: str | None = None,
    **fields: Any,
) -> SpecChangeRequest:
    """直接寫一張顯卡調整（不經檢查）；``fields`` 是要另外設的欄位。"""
    request = spec_repo.create_spec_change_request(
        session=session,
        user_id=user_id,
        vmid=vmid,
        change_type=SpecChangeType.gpu,
        reason=REASON,
        status=status,
        current_gpus=current,
        requested_gpus=requested,
        target_node=target_node,
    )
    for name, value in fields.items():
        setattr(request, name, value)
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


def reload(session: Session, request_id: uuid.UUID) -> SpecChangeRequest:
    session.expire_all()
    row = session.exec(
        select(SpecChangeRequest).where(SpecChangeRequest.id == request_id)
    ).one()
    return row


def audits(session: Session, action: AuditAction | str) -> list[AuditLog]:
    value = action.value if isinstance(action, AuditAction) else action
    session.expire_all()
    return list(session.exec(select(AuditLog).where(AuditLog.action == value)).all())


def _create(env: Env, *mapping_ids: str, user: User | None = None):
    return svc.create(
        session=env.session,
        request_in=SpecChangeRequestCreate(
            vmid=VMID,
            change_type=SpecChangeType.gpu,
            reason=REASON,
            requested_gpus=[GpuSelection(mapping_id=m) for m in mapping_ids],
        ),
        user=user or env.owner,
    )


def _approve(env: Env, request_id: uuid.UUID):
    return svc.review(
        session=env.session,
        request_id=request_id,
        review_data=SpecChangeRequestReview(status=SpecChangeRequestStatus.approved),
        reviewer=env.admin,
    )


def _request_count(session: Session) -> int:
    session.expire_all()
    return len(session.exec(select(SpecChangeRequest)).all())


# ---------------------------------------------------------------------------
# 送單
# ---------------------------------------------------------------------------


def test_create_gpu_request_stores_rows_and_target_node(env: Env) -> None:
    # gpu0 只有 pve-b 有空位：要搬過去
    env.world.gpus.free = {"gpu0": {"pve-b": 1}}

    result = _create(env, "gpu0")

    assert result.change_type == "gpu"
    assert result.requested_gpus[0].mapping_id == "gpu0"
    assert result.current_gpus == []
    assert result.target_node == "pve-b"
    assert result.direct is False
    assert result.current_node == "pve-a"
    assert result.status == SpecChangeRequestStatus.pending
    # 不查規格、不查配額
    assert not any(call.startswith("get_current_specs") for call in env.pve.calls)
    [log] = audits(env.session, AuditAction.spec_change_request)
    assert log.details == "Requested gpu change: [] -> [gpu0]; target_node=pve-b"


def test_concurrent_create_has_single_winner(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two creates serialize on the allocation lock; the loser sees the winner's row."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from threading import Lock, local

    engine = create_engine(
        f"sqlite:///{tmp_path / 'concurrent-spec.db'}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    SQLModel.metadata.create_all(engine)
    # Keep the setup session open: the worker threads only read the detached
    # user's scalar fields, and closing it would make SQLAlchemy refresh fail.
    setup = Session(engine)
    for name in NODES:
        setup.add(ProxmoxNode(name=name, host=f"{name}.example"))
    setup.commit()
    env = make_env(monkeypatch, setup)

    # Do not share an ORM User between threads/sessions. The service only needs
    # these scalar identity fields.
    owner = SimpleNamespace(
        id=env.owner.id,
        email=env.owner.email,
        full_name=env.owner.full_name,
        role=env.owner.role,
        is_superuser=False,
    )
    allocation_lock = Lock()
    thread_state = local()
    real_get_open = spec_repo.get_open_spec_change_request_by_vmid

    def delayed_get_open(*args, **kwargs):
        # Without the allocation lock both transactions read before either commits.
        time.sleep(0.15)
        return real_get_open(*args, **kwargs)

    def fake_lock(_session):
        allocation_lock.acquire()
        thread_state.acquired = True

    monkeypatch.setattr(spec_repo, "get_open_spec_change_request_by_vmid", delayed_get_open)
    monkeypatch.setattr(pending_capacity, "lock_allocation", fake_lock)

    def create_one(_index):
        with Session(engine) as session:
            try:
                return svc.create(
                    session=session,
                    request_in=SpecChangeRequestCreate(
                        vmid=VMID,
                        change_type=SpecChangeType.gpu,
                        reason=REASON,
                        requested_gpus=[GpuSelection(mapping_id="gpu0")],
                    ),
                    user=owner,
                )
            except Exception as exc:  # surfaced by the assertions below
                return exc
            finally:
                if getattr(thread_state, "acquired", False):
                    allocation_lock.release()
                    thread_state.acquired = False

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(create_one, range(2)))

    successes = [result for result in results if not isinstance(result, Exception)]
    conflicts = [result for result in results if isinstance(result, ConflictError)]
    assert len(successes) == 1, results
    assert len(conflicts) == 1, results
    with Session(engine) as check:
        assert len(check.exec(select(SpecChangeRequest)).all()) == 1
    setup.close()
    engine.dispose()


def test_create_gpu_request_skips_quota(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        svc.quota_service,
        "check_quota",
        lambda *_a, **_k: pytest.fail("GPU requests must not check quota"),
    )
    assert _create(env, "gpu0").requested_gpus[0].mapping_id == "gpu0"


def test_create_gpu_request_rejects_second_card_for_non_admin(env: Env) -> None:
    env.world.gpus.free = {"gpu0": {"pve-a": 1}, "gpu1": {"pve-a": 1}}
    with pytest.raises(BadRequestError) as excinfo:
        _create(env, "gpu0", "gpu1")
    assert excinfo.value.message == t("gpu_change.single_gpu_only")
    assert _request_count(env.session) == 0


def test_create_gpu_request_admin_may_ask_for_several_cards(env: Env) -> None:
    env.world.gpus.free = {"gpu0": {"pve-a": 1}, "gpu1": {"pve-a": 1}}
    result = _create(env, "gpu0", "gpu1", user=env.admin)
    assert [item.mapping_id for item in result.requested_gpus] == ["gpu0", "gpu1"]


@pytest.mark.parametrize("actor", ["admin", "owner"])
def test_admin_created_request_can_complete_background_apply(
    env: Env, monkeypatch: pytest.MonkeyPatch, actor: str
) -> None:
    created = _create(env, "gpu0", user=env.admin)
    _approve(env, created.id)
    acting_user = env.admin if actor == "admin" else env.owner
    svc.apply(session=env.session, request_id=created.id, user=acting_user)
    [task] = env.submitted

    def fake_apply(**kwargs: Any) -> svc.GpuApplyResult:
        return svc.GpuApplyResult(
            node=kwargs["node"],
            gpus=[gpu(0, "gpu0")],
            changes=[],
            moved_from=None,
        )

    monkeypatch.setattr(svc.gpu_change_runner, "apply_gpu_change", fake_apply)
    task["func"](*task["args"])

    stored = reload(env.session, created.id)
    assert stored.applied_at is not None
    assert stored.apply_error is None


def test_create_gpu_request_rejected_for_class_machine(env: Env) -> None:
    resource = env.session.get(Resource, VMID)
    resource.allocation_scope = "teaching_class"
    env.session.add(resource)
    env.session.commit()
    with pytest.raises(BadRequestError) as excinfo:
        _create(env, "gpu0", user=env.admin)
    assert excinfo.value.message == t("spec_change.class_machine_spec_fixed")
    assert _request_count(env.session) == 0


def test_review_rechecks_fixed_spec_after_class_reassignment(env: Env) -> None:
    created = _create(env, "gpu0")
    resource = env.session.get(Resource, VMID)
    resource.allocation_scope = "teaching_class"
    env.session.add(resource)
    env.session.commit()

    with pytest.raises(BadRequestError) as excinfo:
        _approve(env, created.id)

    assert excinfo.value.message == t("spec_change.class_machine_spec_fixed")
    assert reload(env.session, created.id).status == SpecChangeRequestStatus.pending


def test_apply_rechecks_fixed_spec_after_class_reassignment(env: Env) -> None:
    created = _create(env, "gpu0")
    _approve(env, created.id)
    resource = env.session.get(Resource, VMID)
    resource.allocation_scope = "teaching_class"
    env.session.add(resource)
    env.session.commit()

    with pytest.raises(BadRequestError) as excinfo:
        svc.apply(session=env.session, request_id=created.id, user=env.admin)

    assert excinfo.value.message == t("spec_change.class_machine_spec_fixed")
    assert env.submitted == []


def test_apply_lease_is_required_without_current_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(svc.operation_lease_service, "current_owner", lambda: None)
    with pytest.raises(ConflictError):
        svc._assert_apply_lease(VMID)


def test_gpu_and_cpu_requests_exclude_each_other(env: Env) -> None:
    cpu = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=env.owner.id,
        change_type=SpecChangeType.cpu,
        reason=REASON,
        current_cpu=2,
        requested_cpu=4,
        status=SpecChangeRequestStatus.pending,
        created_at=datetime.now(UTC),
    )
    env.session.add(cpu)
    env.session.commit()
    with pytest.raises(ConflictError):
        _create(env, "gpu0")

    cpu.status = SpecChangeRequestStatus.cancelled
    env.session.add(cpu)
    env.session.commit()
    _create(env, "gpu0")
    with pytest.raises(ConflictError):
        svc.create(
            session=env.session,
            request_in=SpecChangeRequestCreate(
                vmid=VMID,
                change_type=SpecChangeType.cpu,
                reason=REASON,
                requested_cpu=4,
            ),
            user=env.owner,
        )


# ---------------------------------------------------------------------------
# 核准
# ---------------------------------------------------------------------------


def test_review_approve_refreshes_current_and_target_node(env: Env) -> None:
    env.world.gpus.free = {"gpu0": {"pve-b": 1}}
    created = _create(env, "gpu0")
    assert created.target_node == "pve-b"
    # 送單後管理員手動掛了 gpu9、gpu2，gpu0 也在 pve-a 空出位子
    env.world.gpus.attached = [gpu(0, "gpu9"), gpu(3, "gpu2")]
    env.world.gpus.free = {"gpu0": {"pve-a": 1, "pve-b": 1}}

    result = _approve(env, created.id)

    assert result.status == SpecChangeRequestStatus.approved
    assert result.current_gpus[0].mapping_id == "gpu9"
    assert [item.mapping_id for item in result.current_gpus] == ["gpu9", "gpu2"]
    assert result.target_node is None
    assert result.current_node == "pve-a"
    # 核准時不跑配額與節點容量（顯卡名額與搬移容量在 validate_gpu_change 裡）
    assert not any(call.startswith("get_current_specs") for call in env.pve.calls)
    approved = [
        log.details
        for log in audits(env.session, AuditAction.spec_change_request)
        if log.details.startswith("Approved")
    ]
    assert len(approved) == 1
    assert "target node changed pve-b -> none" in approved[0]
    assert "GPU: [gpu9, gpu2] -> [gpu0]" in approved[0]


def test_review_approve_persists_selected_target_storage(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    def move_with_storage(*_args: Any, target_node: str, storage_sink=None, **_kwargs: Any):
        if storage_sink is not None:
            storage_sink[target_node] = "local-lvm"
        return []

    monkeypatch.setattr(gpu_move_check, "move_blockers", move_with_storage)
    env.world.gpus.free = {"gpu0": {"pve-b": 1}}
    created = _create(env, "gpu0")

    _approve(env, created.id)

    stored = reload(env.session, created.id)
    assert stored.target_node == "pve-b"
    assert stored.target_storage == "local-lvm"


def _seed_overfull_legacy_moves(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    *,
    create_current: bool = True,
    legacy_vmids: tuple[int, ...] = (151, 152),
    current_target_node: str | None = None,
    resource_disk_gb: int = 60,
    persisted_vmids: tuple[int, ...] = (),
) -> tuple[SpecChangeRequest | None, list[SpecChangeRequest]]:
    for vmid in legacy_vmids:
        env.session.add(
            Resource(
                vmid=vmid,
                user_id=env.owner.id,
                environment_type="Owned VM",
                created_at=datetime.now(UTC),
            )
        )
    env.session.add(
        ProxmoxStorage(
            node_name="pve-b",
            storage="local-lvm",
            total_gb=100,
            avail_gb=100,
            can_vm=True,
        )
    )
    env.session.commit()
    legacy = [
        gpu_request(
            env.session,
            user_id=env.owner.id,
            vmid=vmid,
            status=SpecChangeRequestStatus.approved,
            current=(),
            requested=(),
            target_node="pve-b",
            target_storage=(
                "local-lvm" if vmid in persisted_vmids else None
            ),
        )
        for vmid in legacy_vmids
    ]
    current = None
    if create_current:
        current = gpu_request(
            env.session,
            user_id=env.owner.id,
            current=(("gpu9", None),),
            requested=(("gpu0", None),),
            target_node=current_target_node,
        )
    env.world.gpus.attached = [gpu(0, "gpu9")]
    env.world.gpus.free = {"gpu0": {"pve-a": 1}}
    env.world.footprint = MachineFootprint(
        cores=2,
        memory_mb=4096,
        local_disk_gb=60,
        local_storages=frozenset({"local-lvm"}),
    )
    resources = {
        vmid: {
            "vmid": vmid,
            "node": "pve-a",
            "type": "qemu",
            "maxcpu": 4,
            "maxmem": 8 * 1024**3,
            "maxdisk": resource_disk_gb * 1024**3,
        }
        for vmid in (150, 151, 152)
    }
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(list_all_resources_by_vmid=lambda: resources),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    monkeypatch.setattr(
        gpu_move_check,
        "proxmox_service",
        SimpleNamespace(
            find_resource=lambda vmid: {
                "vmid": vmid,
                "node": "pve-a",
                "type": "qemu",
            },
            resolve_target_storage=lambda _node, storage, *, required_content: storage,
        ),
    )
    return current, legacy


@pytest.mark.parametrize("resource_disk_gb", [60, 0], ids=["reported-disk", "zero-disk-size"])
def test_review_backfill_allows_non_moving_current_with_overfull_legacy_moves(
    env: Env, monkeypatch: pytest.MonkeyPatch, resource_disk_gb: int
) -> None:
    """別人兩張 60 GB 的搬移共用 100 GB 的儲存放不下，這張在 pve-a 原地加卡
    卻不搬移：核准不該被別人的容量擋下，legacy 仍補上選定的儲存。"""
    current, legacy = _seed_overfull_legacy_moves(
        env, monkeypatch, resource_disk_gb=resource_disk_gb
    )
    assert current is not None

    approved = _approve(env, current.id)

    assert approved.status == SpecChangeRequestStatus.approved
    for request in legacy:
        assert reload(env.session, request.id).target_storage == "local-lvm"


def test_review_backfill_allows_mixed_persisted_and_null_overfull_legacy_moves(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    current, legacy = _seed_overfull_legacy_moves(
        env,
        monkeypatch,
        resource_disk_gb=10,
        persisted_vmids=(151,),
    )
    assert current is not None

    approved = _approve(env, current.id)

    assert approved.status == SpecChangeRequestStatus.approved
    assert reload(env.session, legacy[0].id).target_storage == "local-lvm"
    assert reload(env.session, legacy[1].id).target_storage == "local-lvm"


def test_review_approve_excludes_its_own_reservation(env: Env) -> None:
    created = _create(env, "gpu0")
    env.world.gpus.excluded.clear()
    _approve(env, created.id)
    assert env.world.gpus.excluded == [created.id]


def test_review_approve_missing_machine_is_bad_request(env: Env) -> None:
    created = _create(env, "gpu0")
    env.pve.node = "pve-a"

    def gone(vmid: int) -> dict:
        raise NotFoundError("gone")

    env.pve.find_resource = gone  # type: ignore[method-assign]
    with pytest.raises(BadRequestError) as excinfo:
        _approve(env, created.id)
    assert excinfo.value.message == t("spec_change.resource_not_in_proxmox", vmid=VMID)
    assert reload(env.session, created.id).status == SpecChangeRequestStatus.pending


@pytest.mark.real_gpu_reservations
def test_review_approve_fails_when_slot_reserved_by_other_approved_change(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """名額用真的 free_slots_by_node 算：gpu0 只有 pve-a 一個位子，已被另一台
    已核准、還沒套用的顯卡調整預留。"""
    monkeypatch.setattr(gas, "free_slots_by_node", _REAL_FREE_SLOTS)
    monkeypatch.setattr(gas, "free_slots_by_node_detailed", _REAL_FREE_SLOTS_DETAILED)
    monkeypatch.setattr(gas, "free_slots_for_requested_groups", _REAL_BATCH)
    monkeypatch.setattr(gas, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(gas, "get_nodes_for_connection", lambda _cid: set(NODES))
    monkeypatch.setattr(
        gpu_service, "get_gpu_node_counts", lambda _mapping_id=None: {"pve-a": 1}
    )
    monkeypatch.setattr(
        gpu_service, "usage_scan", lambda _node: gpu_service.UsageScan({})
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})
    # pve-a 上 gpu0 只有一個裝置（passthrough），其他節點沒有
    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda _mapping_id, node=None: GPUMappingDetail(
            id="gpu0",
            maps=(
                [GPUDeviceMap(node="pve-a", path="0000:15:00.0")]
                if node == "pve-a"
                else []
            ),
            physical_gpu_count=1 if node == "pve-a" else 0,
            device_count=1 if node == "pve-a" else 0,
            capacity_count=1 if node == "pve-a" else 0,
            has_mdev=False,
            mdev_status="passthrough" if node == "pve-a" else "unknown",
            total_vram_mb=1024,
        ),
    )
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                VMID: {"vmid": VMID, "node": "pve-a"},
                151: {"vmid": 151, "node": "pve-a"},
            }
        ),
    )
    other_owner = _user(env.session, "other@example.com", UserRole.student, None)
    env.session.add(
        Resource(
            vmid=151,
            user_id=other_owner.id,
            environment_type="Owned VM",
            created_at=datetime.now(UTC),
        )
    )
    env.session.commit()
    pending = gpu_request(env.session, user_id=env.owner.id)
    other = gpu_request(
        env.session,
        user_id=other_owner.id,
        vmid=151,
        status=SpecChangeRequestStatus.approved,
    )

    with pytest.raises(BadRequestError) as excinfo:
        _approve(env, pending.id)

    assert excinfo.value.message == t("gpu_change.gpu_full", mapping_id="gpu0")
    assert reload(env.session, pending.id).status == SpecChangeRequestStatus.pending

    # 另一台套用完（不再預留）之後就核准得了
    other = reload(env.session, other.id)
    other.applied_at = datetime.now(UTC)
    env.session.add(other)
    env.session.commit()
    assert _approve(env, pending.id).status == SpecChangeRequestStatus.approved


def test_gpu_rows_after_replace_in_same_session_are_new_and_ordered(
    env: Env,
) -> None:
    """核准與套用在同一個 session 改寫「目前」後馬上讀（改狀態時還會 refresh）。"""
    request = gpu_request(
        env.session,
        user_id=env.owner.id,
        current=(("gpu2", None), ("gpu0", None)),
        requested=(("gpu1", "nvidia-4"),),
    )
    spec_repo.replace_spec_change_gpus(
        session=env.session,
        request_id=request.id,
        side=SpecChangeGpuSide.current,
        gpus=[("gpu9", None), ("gpu0", "nvidia-8"), ("gpu1", None)],
        commit=False,
    )
    row = spec_repo.update_spec_change_request_status(
        session=env.session,
        request_id=request.id,
        status=SpecChangeRequestStatus.approved,
        reviewer_id=env.admin.id,
        commit=False,
    )
    assert spec_repo.gpu_rows(row, SpecChangeGpuSide.current) == [
        ("gpu9", None),
        ("gpu0", "nvidia-8"),
        ("gpu1", None),
    ]
    assert spec_repo.gpu_rows(row, SpecChangeGpuSide.requested) == [
        ("gpu1", "nvidia-4")
    ]


# ---------------------------------------------------------------------------
# 開始套用
# ---------------------------------------------------------------------------


def _approved(env: Env, **fields: Any) -> SpecChangeRequest:
    return gpu_request(
        env.session,
        user_id=env.owner.id,
        status=SpecChangeRequestStatus.approved,
        reviewer_id=env.admin.id,
        **fields,
    )


def test_apply_gpu_starts_background_task_with_fresh_node(env: Env) -> None:
    # 上一次已經搬到 pve-b：這次以 find_resource 查到的節點為準
    request = _approved(env, target_node="pve-b")
    env.pve.node = "pve-b"
    env.world.gpus.free = {"gpu0": {"pve-b": 1}}

    accepted = svc.apply(session=env.session, request_id=request.id, user=env.owner)

    assert accepted.request.apply_started_at is not None
    assert accepted.request.current_node == "pve-b"
    [task] = env.submitted
    assert task["func"] is svc._run_apply
    request_id, snapshot, resource_info, user_id = task["args"]
    assert request_id == request.id
    assert resource_info["node"] == "pve-b"
    assert snapshot.change_type == SpecChangeType.gpu
    assert snapshot.requested_gpus == [GpuSpec("gpu0", None)]
    # 留在 pve-b：不用再搬
    assert snapshot.target_node is None
    assert user_id == env.owner.id
    stored = reload(env.session, request.id)
    assert stored.target_node is None
    assert stored.apply_started_at is not None
    assert env.world.gpus.excluded and set(env.world.gpus.excluded) == {request.id}
    started = audits(env.session, AuditAction.spec_change_apply)
    assert len(started) == 1
    assert "GPU: [] -> [gpu0]" in started[0].details


def test_apply_backfill_allows_non_moving_current_with_overfull_legacy_moves(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    current, legacy = _seed_overfull_legacy_moves(env, monkeypatch)
    assert current is not None
    current.status = SpecChangeRequestStatus.approved
    current.reviewer_id = env.admin.id
    env.session.add(current)
    env.session.commit()

    accepted = svc.apply(session=env.session, request_id=current.id, user=env.owner)

    assert accepted.request.apply_started_at is not None
    assert len(env.submitted) == 1
    for request in legacy:
        assert reload(env.session, request.id).target_storage == "local-lvm"


def test_apply_no_move_ignores_stale_current_storage_reservation(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    current, legacy = _seed_overfull_legacy_moves(
        env,
        monkeypatch,
        legacy_vmids=(151,),
        current_target_node="pve-b",
    )
    assert current is not None
    current.status = SpecChangeRequestStatus.approved
    current.reviewer_id = env.admin.id
    env.session.add(current)
    env.session.commit()

    accepted = svc.apply(session=env.session, request_id=current.id, user=env.owner)

    assert accepted.request.target_node is None
    stored = reload(env.session, current.id)
    assert stored.target_node is None
    assert stored.target_storage is None
    assert stored.apply_started_at is not None
    assert reload(env.session, legacy[0].id).target_storage == "local-lvm"
    assert len(env.submitted) == 1


def test_apply_gpu_rewrites_current_with_pve_state(env: Env) -> None:
    request = _approved(env)
    env.world.gpus.attached = [gpu(1, "gpu9")]
    accepted = svc.apply(session=env.session, request_id=request.id, user=env.owner)
    assert [item.mapping_id for item in accepted.request.current_gpus] == ["gpu9"]
    stored = reload(env.session, request.id)
    assert spec_repo.gpu_rows(stored, SpecChangeGpuSide.current) == [("gpu9", None)]


def test_apply_gpu_uses_long_lock(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """要搬移的顯卡調整鎖到搬移上限之後。"""
    assert gpu_change_guard.lock_minutes() > 45
    started = datetime.now(UTC) - timedelta(minutes=45)
    request = _approved(env, apply_started_at=started, target_node="pve-b")

    with pytest.raises(ConflictError) as excinfo:
        svc.apply(session=env.session, request_id=request.id, user=env.owner)
    # 訊息帶顯卡調整實際的鎖定時間（原本那句寫死 30 分鐘）
    assert excinfo.value.message == t(
        "gpu_change.apply_recently_started", minutes=gpu_change_guard.lock_minutes()
    )

    # 同樣狀態的 CPU 申請只鎖 30 分鐘，不擋
    request = reload(env.session, request.id)
    request.status = SpecChangeRequestStatus.cancelled
    env.session.add(request)
    cpu = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=env.owner.id,
        change_type=SpecChangeType.cpu,
        reason=REASON,
        current_cpu=2,
        requested_cpu=4,
        status=SpecChangeRequestStatus.approved,
        apply_started_at=started,
        created_at=datetime.now(UTC),
    )
    env.session.add(cpu)
    env.session.commit()
    monkeypatch.setattr(svc, "_node_capacity_issues", lambda *_a, **_k: [])
    accepted = svc.apply(session=env.session, request_id=cpu.id, user=env.owner)
    assert accepted.request.id == cpu.id


@pytest.mark.parametrize(
    ("target_node", "minutes"),
    [(None, svc.APPLY_LOCK_MINUTES), ("pve-b", gpu_change_guard.lock_minutes())],
    ids=["stays", "moves"],
)
def test_apply_gpu_lock_period_follows_whether_it_moves(
    env: Env, target_node: str | None, minutes: int
) -> None:
    """不搬移的和一般規格調整一樣鎖 30 分鐘；要搬移的鎖到搬移上限之後。訊息寫
    這張申請實際的分鐘數。"""
    request = _approved(
        env,
        apply_started_at=datetime.now(UTC) - timedelta(minutes=5),
        target_node=target_node,
    )
    with pytest.raises(ConflictError) as excinfo:
        svc.apply(session=env.session, request_id=request.id, user=env.owner)
    assert excinfo.value.message == t(
        "gpu_change.apply_recently_started", minutes=minutes
    )
    with pytest.raises(ConflictError) as excinfo:
        _cancel(env, request.id)
    assert excinfo.value.message == t("spec_change.cancel_in_progress")


def test_apply_gpu_without_move_can_be_retried_after_31_minutes(env: Env) -> None:
    request = _approved(env, apply_started_at=datetime.now(UTC) - timedelta(minutes=31))
    accepted = svc.apply(session=env.session, request_id=request.id, user=env.owner)
    assert accepted.request.id == request.id
    assert len(env.submitted) == 1


def test_gpu_request_without_move_can_be_cancelled_after_31_minutes(env: Env) -> None:
    request = _approved(env, apply_started_at=datetime.now(UTC) - timedelta(minutes=31))
    assert _cancel(env, request.id).status == SpecChangeRequestStatus.cancelled


def test_gpu_request_with_move_still_applying_after_31_minutes(env: Env) -> None:
    request = _approved(
        env,
        apply_started_at=datetime.now(UTC) - timedelta(minutes=31),
        target_node="pve-b",
    )
    with pytest.raises(ConflictError) as excinfo:
        svc.apply(session=env.session, request_id=request.id, user=env.owner)
    assert excinfo.value.message == t(
        "gpu_change.apply_recently_started", minutes=gpu_change_guard.lock_minutes()
    )
    with pytest.raises(ConflictError):
        _cancel(env, request.id)
    assert reload(env.session, request.id).status == SpecChangeRequestStatus.approved


@pytest.mark.real_gpu_change_guard
def test_apply_gpu_refused_while_another_gpu_change_applies(env: Env) -> None:
    """同一台已有另一張顯卡調整在套用中：第二張開始套用回 409、沒有標記開始。"""
    _approved(env, apply_started_at=datetime.now(UTC) - timedelta(minutes=1))
    second = _approved(env)

    with pytest.raises(ConflictError) as excinfo:
        svc.apply(session=env.session, request_id=second.id, user=env.owner)

    assert excinfo.value.message == t("gpu_change.applying")
    assert reload(env.session, second.id).apply_started_at is None
    assert env.submitted == []


@pytest.mark.real_gpu_change_guard
@pytest.mark.parametrize(
    "apply_error", ["Migration to pve-b failed", "read back failed"]
)
def test_apply_gpu_retry_after_failure_not_blocked_by_itself(
    env: Env, apply_error: str
) -> None:
    """套用失敗、讀回失敗之後重按套用：這張單自己不算「另一張套用中」。"""
    env.world.gpus.attached = [gpu(0, "gpu0")]
    request = _approved(
        env,
        apply_started_at=datetime.now(UTC) - timedelta(minutes=2),
        apply_error=apply_error,
    )
    accepted = svc.apply(session=env.session, request_id=request.id, user=env.owner)
    assert accepted.request.apply_error is None
    assert len(env.submitted) == 1


def test_apply_gpu_rejects_when_pve_lock_present(env: Env) -> None:
    request = _approved(env)
    env.pve.lock = "migrate"
    with pytest.raises(ConflictError) as excinfo:
        svc.apply(session=env.session, request_id=request.id, user=env.owner)
    assert excinfo.value.message == t("gpu_change.pve_locked", lock="migrate")
    assert reload(env.session, request.id).apply_started_at is None
    assert env.submitted == []


def test_apply_gpu_rejects_when_machine_busy(env: Env) -> None:
    request = _approved(env)
    env.session.add(
        TaskRecord(
            task_type=reset_service.TASK_RESET,
            user_id=env.owner.id,
            payload={"vmid": VMID, "node": "pve-a", "rtype": "qemu"},
            status=TaskRecordStatus.running,
        )
    )
    env.session.commit()
    with pytest.raises(ConflictError) as excinfo:
        svc.apply(session=env.session, request_id=request.id, user=env.owner)
    assert excinfo.value.message == t("gpu_change.machine_busy")
    assert reload(env.session, request.id).apply_started_at is None


def test_apply_gpu_locks_in_order_and_rolls_back_when_blocked(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """lock_allocation → 重置入列的交易鎖 → 機器忙不忙；被擋下時先 rollback 放鎖。"""
    order: list[str] = []
    real_rollback = env.session.rollback

    def rollback() -> None:
        order.append("rollback")
        real_rollback()

    monkeypatch.setattr(
        pending_capacity, "lock_allocation", lambda _s: order.append("lock_allocation")
    )
    monkeypatch.setattr(
        reset_service,
        "_lock_reset_enqueue",
        lambda _s, vmid: order.append(f"reset_lock:{vmid}"),
    )

    def machine_busy(_s: Session, vmid: int) -> bool:
        order.append(f"machine_busy:{vmid}")
        return True

    monkeypatch.setattr(gpu_move_check, "machine_busy", machine_busy)
    request = _approved(env)
    monkeypatch.setattr(env.session, "rollback", rollback)

    with pytest.raises(ConflictError):
        svc.apply(session=env.session, request_id=request.id, user=env.owner)

    assert order == [
        "lock_allocation",
        f"reset_lock:{VMID}",
        f"machine_busy:{VMID}",
        "rollback",
    ]
    assert reload(env.session, request.id).apply_started_at is None


def test_apply_gpu_checks_other_gpu_apply_after_reset_lock(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一台另一張顯卡調整套用中：拿到重置入列的交易鎖之後才查，擋下時先放鎖。"""
    order: list[str] = []
    real_rollback = env.session.rollback

    def rollback() -> None:
        order.append("rollback")
        real_rollback()

    monkeypatch.setattr(
        reset_service,
        "_lock_reset_enqueue",
        lambda _s, vmid: order.append(f"reset_lock:{vmid}"),
    )

    def is_applying(_s: Session, vmid: int) -> bool:
        order.append(f"applying:{vmid}")
        return True

    monkeypatch.setattr(gpu_change_guard, "is_applying", is_applying)
    monkeypatch.setattr(
        gpu_move_check,
        "machine_busy",
        lambda _s, vmid: order.append(f"machine_busy:{vmid}") or False,
    )
    request = _approved(env)
    monkeypatch.setattr(env.session, "rollback", rollback)

    with pytest.raises(ConflictError) as excinfo:
        svc.apply(session=env.session, request_id=request.id, user=env.owner)

    assert excinfo.value.message == t("gpu_change.applying")
    assert order[:3] == [f"reset_lock:{VMID}", f"applying:{VMID}", "rollback"]
    assert f"machine_busy:{VMID}" not in order
    assert reload(env.session, request.id).apply_started_at is None


def test_apply_gpu_retry_when_machine_already_matches_runs_runner(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上一次「已套用但讀回失敗」：機器已經掛著申請的卡。重按套用不被 no_change
    擋下，runner 照常跑（不再動設定），最後標成已套用。"""
    started = datetime.now(UTC) - timedelta(minutes=5)
    request = _approved(
        env,
        target_node="pve-b",
        apply_started_at=started,
        apply_error="read back failed",
    )
    # 上一次已經搬到 pve-b、gpu0 也掛上了
    env.pve.node = "pve-b"
    env.world.gpus.attached = [gpu(0, "gpu0")]
    env.world.gpus.free = {"gpu0": {"pve-b": 1}}

    accepted = svc.apply(session=env.session, request_id=request.id, user=env.owner)

    assert accepted.request.apply_error is None
    [task] = env.submitted
    calls: list[dict[str, Any]] = []

    def apply_gpu_change(**kwargs: Any) -> svc.GpuApplyResult:
        calls.append(kwargs)
        return svc.GpuApplyResult(
            node=kwargs["node"], gpus=[gpu(0, "gpu0")], changes=[], moved_from=None
        )

    monkeypatch.setattr(svc.gpu_change_runner, "apply_gpu_change", apply_gpu_change)
    task["func"](*task["args"])

    assert calls[0]["node"] == "pve-b"
    assert calls[0]["target_node"] is None
    assert calls[0]["requested"] == [GpuSpec("gpu0", None)]
    stored = reload(env.session, request.id)
    assert stored.applied_at is not None
    assert stored.apply_error is None


def test_apply_gpu_validation_failure_marks_nothing(env: Env) -> None:
    # 核准後 gpu0 的位子被別人用掉了
    request = _approved(env)
    env.world.gpus.free = {}
    with pytest.raises(BadRequestError) as excinfo:
        svc.apply(session=env.session, request_id=request.id, user=env.owner)
    assert excinfo.value.message == t("gpu_change.gpu_full", mapping_id="gpu0")
    assert reload(env.session, request.id).apply_started_at is None
    assert env.submitted == []


# ---------------------------------------------------------------------------
# 撤銷
# ---------------------------------------------------------------------------


def _cancel(env: Env, request_id: uuid.UUID, user: User | None = None):
    return svc.cancel(
        session=env.session, request_id=request_id, user=user or env.owner
    )


def test_cancel_clears_restart_pending(env: Env) -> None:
    request = _approved(env, apply_restart_pending=True)

    _cancel(env, request.id)

    stored = reload(env.session, request.id)
    assert stored.status == SpecChangeRequestStatus.cancelled
    assert stored.apply_restart_pending is False


def test_cancel_refused_while_operation_lease_is_held(env: Env) -> None:
    request = _approved(env)
    assert operation_leases.acquire(env.session, VMID, "snapshot", "lease-holder", 60)
    try:
        with pytest.raises(ConflictError):
            _cancel(env, request.id)
        assert reload(env.session, request.id).status == SpecChangeRequestStatus.approved
    finally:
        operation_leases.release(env.session, VMID, "snapshot", "lease-holder")


def test_cancel_deleted_request_does_not_lease_reused_vmid(env: Env) -> None:
    request = _approved(env)
    _unregister(env)
    request.resource_vmid = None
    env.session.add(request)
    env.session.commit()
    env.session.add(
        Resource(
            vmid=VMID,
            user_id=env.stranger.id,
            environment_type="reused VM",
            created_at=datetime.now(UTC),
        )
    )
    env.session.commit()
    assert operation_leases.acquire(env.session, VMID, "snapshot", "new-owner", 60)
    try:
        result = _cancel(env, request.id)
        assert result.status == SpecChangeRequestStatus.cancelled
        assert operation_leases.is_held(env.session, VMID)
    finally:
        operation_leases.release(env.session, VMID, "snapshot", "new-owner")


def test_cancel_refused_while_gpu_apply_in_flight_per_database(env: Env) -> None:
    """本行程沒有這個背景任務（重啟過、或在別的副本跑），但資料庫顯示還在套用中：
    PVE 上可能還在搬移，撤銷會讓套用中的互斥提早失效。"""
    request = _approved(env, apply_started_at=datetime.now(UTC) - timedelta(minutes=10))

    for user in (env.owner, env.admin):
        with pytest.raises(ConflictError) as excinfo:
            _cancel(env, request.id, user)
        assert excinfo.value.message == t("spec_change.cancel_in_progress")

    stored = reload(env.session, request.id)
    assert stored.status == SpecChangeRequestStatus.approved
    assert audits(env.session, AuditAction.spec_change_request) == []


@pytest.mark.parametrize(
    ("minutes_ago", "apply_error"),
    [
        (gpu_change_guard.lock_minutes() + 1, None),
        (10, "Migration to pve-b failed"),
    ],
    ids=["lock-expired", "apply-failed"],
)
def test_cancel_allowed_when_gpu_apply_failed_or_lock_expired(
    env: Env, minutes_ago: int, apply_error: str | None
) -> None:
    request = _approved(
        env,
        apply_started_at=datetime.now(UTC) - timedelta(minutes=minutes_ago),
        apply_error=apply_error,
    )
    assert _cancel(env, request.id).status == SpecChangeRequestStatus.cancelled
    assert reload(env.session, request.id).status == SpecChangeRequestStatus.cancelled


def test_cancel_cpu_request_refused_while_apply_is_in_flight(env: Env) -> None:
    """CPU 申請已開始但尚未記錄結果時，也不能撤銷並解除互斥。"""
    cpu = SpecChangeRequest(
        vmid=VMID,
        resource_vmid=VMID,
        user_id=env.owner.id,
        change_type=SpecChangeType.cpu,
        reason=REASON,
        current_cpu=2,
        requested_cpu=4,
        status=SpecChangeRequestStatus.approved,
        apply_started_at=datetime.now(UTC) - timedelta(minutes=10),
        created_at=datetime.now(UTC),
    )
    env.session.add(cpu)
    env.session.commit()
    with pytest.raises(ConflictError) as excinfo:
        _cancel(env, cpu.id)
    assert excinfo.value.message == t("spec_change.cancel_in_progress")
    assert reload(env.session, cpu.id).status == SpecChangeRequestStatus.approved


def test_cancel_refused_while_background_task_runs_here(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """既有的本行程檢查照舊（鎖定期外、資料庫看起來已中斷也擋）。"""
    started = datetime.now(UTC) - timedelta(minutes=gpu_change_guard.lock_minutes() + 1)
    request = _approved(env, apply_started_at=started)
    monkeypatch.setattr(svc.background_tasks, "is_active", lambda _task_id: True)
    with pytest.raises(ConflictError):
        _cancel(env, request.id)


def test_cancel_direct_request_refused_for_owner(env: Env) -> None:
    """管理員直接調整的申請掛在機器擁有者名下，但擁有者不能撤銷（可以重新套用）。"""
    request = _approved(env, direct=True)

    with pytest.raises(PermissionDeniedError) as excinfo:
        _cancel(env, request.id, env.owner)
    assert excinfo.value.status_code == 403
    assert excinfo.value.message == t("gpu_change.direct_cancel_admin_only")

    stored = reload(env.session, request.id)
    assert stored.status == SpecChangeRequestStatus.approved
    assert stored.reviewer_id == env.admin.id
    assert audits(env.session, AuditAction.spec_change_request) == []


def test_cancel_direct_request_allowed_for_admin(env: Env) -> None:
    request = _approved(env, direct=True)

    assert (
        _cancel(env, request.id, env.admin).status == SpecChangeRequestStatus.cancelled
    )
    stored = reload(env.session, request.id)
    assert stored.status == SpecChangeRequestStatus.cancelled
    assert stored.review_comment == "Cancelled by admin"


def test_cancel_direct_request_preserves_original_reviewer_and_records_canceller(
    env: Env,
) -> None:
    admin_b = _user(env.session, "admin-b@example.com", UserRole.admin, "Admin B")
    original_reviewed_at = datetime.now(UTC) - timedelta(hours=1)
    request = _approved(
        env,
        direct=True,
        reviewed_at=original_reviewed_at,
    )

    public = _cancel(env, request.id, admin_b)

    stored = reload(env.session, request.id)
    assert stored.reviewer_id == env.admin.id
    assert stored.reviewed_at.replace(tzinfo=UTC) == original_reviewed_at
    assert stored.cancelled_by_id == admin_b.id
    assert stored.cancelled_at is not None
    assert stored.cancel_comment == "Cancelled by admin"
    assert public.reviewer_id == env.admin.id
    assert public.reviewer_name == "Admin A"
    assert public.cancelled_by_id == admin_b.id
    assert public.cancelled_by_name == "Admin B"
    assert public.cancelled_at is not None
    assert public.cancel_comment == "Cancelled by admin"


def test_cancel_response_keeps_resource_name_and_node(env: Env) -> None:
    """撤銷回應要帶機器名稱與節點，前端整筆換快取後名稱不能變成「機器 {vmid}」。"""
    request = _approved(env)

    public = _cancel(env, request.id)

    assert public.status == SpecChangeRequestStatus.cancelled
    assert public.resource_name == "gpu-vm"
    assert public.current_node == "pve-a"


def test_public_actions_fail_closed_while_database_apply_lock_is_valid(env: Env) -> None:
    request = _approved(
        env,
        apply_started_at=datetime.now(UTC) - timedelta(minutes=10),
    )

    public = svc.list_by_user(
        session=env.session, user_id=env.owner.id
    ).data[0]

    assert public.id == request.id
    assert public.apply_status == "interrupted"
    assert public.can_apply is False
    assert public.can_cancel is False
    # Serialization without a session must fail closed too; it cannot prove
    # that another worker is not still inside the GPU apply lock.
    without_session = svc._to_public(request)
    assert without_session.can_apply is False
    assert without_session.can_cancel is False


def test_public_direct_request_owner_cannot_cancel(env: Env) -> None:
    request = _approved(env, direct=True)

    public = svc.list_by_user(
        session=env.session, user_id=env.owner.id
    ).data[0]

    assert public.id == request.id
    assert public.can_apply is True
    assert public.can_cancel is False


def test_public_actions_are_available_for_ready_request(env: Env) -> None:
    request = _approved(env)

    public = svc.list_by_user(
        session=env.session, user_id=env.owner.id
    ).data[0]

    assert public.id == request.id
    assert public.apply_status == "ready"
    assert public.can_apply is True
    assert public.can_cancel is True


def test_cancel_own_gpu_request_still_allowed_for_owner(env: Env) -> None:
    """一般的顯卡申請（不是直接調整）照舊由申請人撤銷。"""
    request = gpu_request(env.session, user_id=env.owner.id)

    assert (
        _cancel(env, request.id, env.owner).status == SpecChangeRequestStatus.cancelled
    )
    stored = reload(env.session, request.id)
    assert stored.status == SpecChangeRequestStatus.cancelled
    assert stored.review_comment == "Cancelled by requester"


def test_automatic_cancel_failure_aborts_cleanup_and_rolls_back(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = gpu_request(env.session, user_id=env.owner.id)
    deleted: list[int] = []
    from app.services.network import (
        ip_management_service,
        nat_service,
        reverse_proxy_service,
    )

    monkeypatch.setattr(
        reverse_proxy_service,
        "remove_reverse_proxy_rules_for_vmid",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        nat_service, "remove_nat_rules_for_vmid", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        ip_management_service, "release_ip", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        resource_service.batch_provision_repo,
        "clear_task_vmid_references",
        lambda *_args, **_kwargs: 0,
    )
    monkeypatch.setattr(
        resource_service, "_built_by_late_join_job", lambda **_kwargs: None
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "delete_resource",
        lambda **kwargs: deleted.append(kwargs["vmid"]),
    )
    monkeypatch.setattr(
        resource_service, "_mark_class_reclaimed_if_empty", lambda **_kwargs: None
    )

    def fail_cancel(**_kwargs):
        row = env.session.get(SpecChangeRequest, request.id)
        row.status = SpecChangeRequestStatus.cancelled
        env.session.add(row)
        env.session.flush()
        raise RuntimeError("cancel write failed")

    monkeypatch.setattr(
        resource_service.spec_request_repo,
        "cancel_open_spec_change_requests_for_vmid",
        fail_cancel,
    )

    with pytest.raises(RuntimeError, match="cancel write failed"):
        resource_service._cleanup_after_resource_removed(
            session=env.session,
            vmid=VMID,
            teaching_class_id=None,
            marker="Resource deleted by user",
        )

    assert deleted == []
    assert reload(env.session, request.id).status == SpecChangeRequestStatus.pending


# ---------------------------------------------------------------------------
# 管理員直接調整
# ---------------------------------------------------------------------------


def _direct_disk_update(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    requested_disk: int,
    resize: list[str] | None = None,
):
    if resize is None:
        resize = []
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_current_specs",
        lambda _node, _vmid, _rtype: {"cpu": 2, "memory": 2048, "disk": 120},
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "main_disk_key",
        lambda _node, _vmid, _rtype: "scsi0",
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "resize_disk",
        lambda _node, _vmid, _rtype, _disk, size: resize.append(size),
    )
    monkeypatch.setattr(resource_service.audit_service, "log_action", lambda **_kwargs: None)
    return resource_service.direct_update_spec(
        session=env.session,
        vmid=VMID,
        resource_info={"node": "pve-a", "type": "qemu"},
        user_id=env.admin.id,
        requested_disk=requested_disk,
    ), resize


def test_direct_spec_update_rejects_existing_open_request(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create(env, "gpu0")
    config_calls: list[dict] = []
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "update_config",
        lambda _node, _vmid, _rtype, **kwargs: config_calls.append(kwargs),
    )
    monkeypatch.setattr(resource_service.audit_service, "log_action", lambda **_kwargs: None)

    with pytest.raises(ConflictError):
        resource_service.direct_update_spec(
            session=env.session,
            vmid=VMID,
            resource_info={"node": "pve-a", "type": "qemu"},
            user_id=env.admin.id,
            cores=4,
        )
    assert config_calls == []


def test_direct_disk_update_rejects_target_below_fresh_disk(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    resize: list[str] = []
    with pytest.raises(BadRequestError):
        _direct_disk_update(env, monkeypatch, requested_disk=110, resize=resize)
    assert resize == []


def test_direct_disk_update_uses_fresh_disk_for_increment(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The cached value is 100 and the requested target is 130. The fresh value
    # is 120, so the only safe Proxmox increment is +10G (not a stale +30G).
    _result, resize = _direct_disk_update(env, monkeypatch, requested_disk=130)
    assert resize == ["+10G"]


def test_direct_disk_update_rejects_stale_relative_increment(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    resize: list[str] = []
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_current_specs",
        lambda _node, _vmid, _rtype: {"cpu": 2, "memory": 2048, "disk": 120},
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "main_disk_key",
        lambda _node, _vmid, _rtype: "scsi0",
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "resize_disk",
        lambda _node, _vmid, _rtype, _disk, size: resize.append(size),
    )
    monkeypatch.setattr(resource_service.audit_service, "log_action", lambda **_kwargs: None)

    with pytest.raises(BadRequestError, match="requested_disk"):
        resource_service.direct_update_spec(
            session=env.session,
            vmid=VMID,
            resource_info={"node": "pve-a", "type": "qemu"},
            user_id=env.admin.id,
            disk_size="+10G",
        )
    assert resize == []


def _direct(env: Env, *specs: tuple[str, str | None]):
    return svc.set_gpus_direct(
        session=env.session,
        vmid=VMID,
        gpus_in=[GpuSelection(mapping_id=m, mdev_profile=p) for m, p in specs],
        admin=env.admin,
    )


def test_direct_backfill_allows_non_moving_direct_with_overfull_legacy_moves(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    current, legacy = _seed_overfull_legacy_moves(
        env, monkeypatch, create_current=False
    )
    assert current is None

    accepted = _direct(env, ("gpu0", None))

    assert accepted.request.apply_started_at is not None
    assert len(env.submitted) == 1
    for request in legacy:
        assert reload(env.session, request.id).target_storage == "local-lvm"


def test_direct_change_creates_approved_request_owned_by_machine_owner(
    env: Env,
) -> None:
    env.world.gpus.free = {"gpu0": {"pve-a": 1}, "gpu1": {"pve-a": 1}}
    env.world.gpus.profiles = {("gpu1", "pve-a"): ["nvidia-4"]}

    accepted = _direct(env, ("gpu0", None), ("gpu1", None))

    stored = reload(env.session, accepted.request.id)
    assert stored.user_id == env.owner.id
    assert stored.reviewer_id == env.admin.id
    assert stored.direct is True
    assert stored.status == SpecChangeRequestStatus.approved
    assert stored.reason == "Direct GPU change by admin" == svc.DIRECT_GPU_REASON
    assert stored.apply_started_at is not None
    # 管理員可以一次掛多張；沒指定規格的 vGPU 補成最小的
    assert spec_repo.gpu_rows(stored, SpecChangeGpuSide.requested) == [
        ("gpu0", None),
        ("gpu1", "nvidia-4"),
    ]
    assert accepted.request.direct is True
    assert accepted.request.reviewer_name == "Admin A"
    assert [item.label for item in accepted.request.requested_gpus] == [
        "RTX 4090",
        "NVIDIA A100 80GB · A100-4C",
    ]
    [task] = env.submitted
    assert task["func"] is svc._run_apply
    assert task["args"][3] == env.admin.id
    logs = audits(env.session, AuditAction.spec_change_request)
    assert any(
        log.details.startswith("Direct GPU change") and log.user_id == env.admin.id
        for log in logs
    )


def test_direct_change_blocked_at_apply_leaves_nothing(env: Env) -> None:
    """建單與開始套用是同一個交易：套用前的檢查擋下時不留申請、不留稽核。"""
    env.session.add(
        TaskRecord(
            task_type=reset_service.TASK_RESET,
            user_id=env.owner.id,
            payload={"vmid": VMID, "node": "pve-a", "rtype": "qemu"},
            status=TaskRecordStatus.running,
        )
    )
    env.session.commit()

    with pytest.raises(ConflictError) as excinfo:
        _direct(env, ("gpu0", None))

    assert excinfo.value.message == t("gpu_change.machine_busy")
    assert _request_count(env.session) == 0
    assert audits(env.session, AuditAction.spec_change_request) == []
    assert audits(env.session, AuditAction.spec_change_apply) == []
    assert env.submitted == []


def test_direct_change_blocked_by_pve_lock_leaves_nothing(env: Env) -> None:
    env.pve.lock = "migrate"
    with pytest.raises(ConflictError):
        _direct(env, ("gpu0", None))
    assert _request_count(env.session) == 0
    assert audits(env.session, AuditAction.spec_change_request) == []


def _unregister(env: Env) -> None:
    resource = env.session.get(Resource, VMID)
    env.session.delete(resource)
    env.session.commit()


def test_direct_change_on_unregistered_machine_is_refused(env: Env) -> None:
    """沒有登記在平台（resources 沒有資料列）的機器不能調整顯卡，開頭就擋。"""
    _unregister(env)
    with pytest.raises(BadRequestError) as excinfo:
        _direct(env, ("gpu0", None))
    assert excinfo.value.message == t("gpu_change.not_registered")
    assert _request_count(env.session) == 0
    assert env.pve.calls == []
    assert env.world.pve.mapping_lists == []


def test_direct_change_conflicts_with_any_open_request(env: Env) -> None:
    gpu_request(env.session, user_id=env.owner.id)
    with pytest.raises(ConflictError) as excinfo:
        _direct(env, ("gpu0", None))
    assert excinfo.value.message == t(
        "spec_change.duplicate_open_request", status=t("spec_change.status_pending")
    )
    assert _request_count(env.session) == 1


def test_direct_change_blocked_for_trashed_machine(env: Env) -> None:
    resource = env.session.get(Resource, VMID)
    resource.trashed_at = datetime.now(UTC)
    resource.trashed_by_id = env.admin.id
    env.session.add(resource)
    env.session.commit()
    with pytest.raises(NotFoundError):
        _direct(env, ("gpu0", None))
    assert _request_count(env.session) == 0
    assert env.pve.calls == []


def test_direct_change_blocked_for_class_machine(env: Env) -> None:
    resource = env.session.get(Resource, VMID)
    resource.allocation_scope = "teaching_class"
    env.session.add(resource)
    env.session.commit()
    with pytest.raises(BadRequestError) as excinfo:
        _direct(env, ("gpu0", None))
    assert excinfo.value.message == t("spec_change.class_machine_spec_fixed")
    assert _request_count(env.session) == 0


def test_direct_change_blocked_for_practice_machine(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svc.resource_service, "_is_practice_resource", lambda *_a: True)
    with pytest.raises(BadRequestError) as excinfo:
        _direct(env, ("gpu0", None))
    assert excinfo.value.message == t("spec_change.practice_machine_spec_fixed")
    assert _request_count(env.session) == 0


def _direct_expecting(
    env: Env,
    expected: list[tuple[str, str | None]] | None,
    *specs: tuple[str, str | None],
):
    return svc.set_gpus_direct(
        session=env.session,
        vmid=VMID,
        gpus_in=[GpuSelection(mapping_id=m, mdev_profile=p) for m, p in specs],
        admin=env.admin,
        expected=(
            None
            if expected is None
            else [GpuSelection(mapping_id=m, mdev_profile=p) for m, p in expected]
        ),
    )


def test_direct_change_goes_ahead_when_expected_matches_pve(env: Env) -> None:
    """畫面上的清單和 PVE 一樣：不看順序，直通卡的空字串規格等於沒有規格。"""
    env.world.gpus.attached = [gpu(0, "gpu0"), gpu(1, "gpu1", "nvidia-4")]
    env.world.gpus.free = {"gpu0": {"pve-a": 1}}

    accepted = _direct_expecting(
        env, [("gpu1", "nvidia-4"), ("gpu0", "")], ("gpu0", None)
    )

    assert accepted.request.apply_started_at is not None
    assert len(env.submitted) == 1


def test_direct_change_with_empty_expected_on_machine_without_gpus(env: Env) -> None:
    accepted = _direct_expecting(env, [], ("gpu0", None))
    assert accepted.request.apply_started_at is not None


@pytest.mark.parametrize(
    ("attached", "expected"),
    [
        ([gpu(0, "gpu0")], [("gpu0", None), ("gpu1", "nvidia-4")]),
        ([gpu(0, "gpu0"), gpu(1, "gpu1", "nvidia-4")], [("gpu0", None)]),
        ([gpu(0, "gpu0"), gpu(1, "gpu0")], [("gpu0", None)]),
        ([gpu(0, "gpu1", "nvidia-8")], [("gpu1", "nvidia-4")]),
        ([gpu(0, "gpu0")], []),
    ],
    ids=["one-more", "one-less", "same-mapping-count", "vgpu-profile", "thought-none"],
)
def test_direct_change_refused_when_expected_is_stale(
    env: Env, attached: list[VmGpu], expected: list[tuple[str, str | None]]
) -> None:
    """畫面上的清單過期：在其他檢查之前就擋下（送的剛好等於 PVE 現況時，使用者
    看到的也是這一句，不是「沒有變更」），不建單、不留預留。"""
    env.world.gpus.attached = attached
    requested = [(item.mapping_id, item.mdev_profile) for item in attached]

    with pytest.raises(ConflictError) as excinfo:
        _direct_expecting(env, expected, *requested)

    assert excinfo.value.status_code == 409
    assert excinfo.value.message == t("gpu_change.current_changed")
    assert _request_count(env.session) == 0
    assert audits(env.session, AuditAction.spec_change_request) == []
    assert audits(env.session, AuditAction.spec_change_apply) == []
    assert env.submitted == []
    # 沒有走到名額檢查
    assert env.world.gpus.free_calls == []


def test_direct_change_without_expected_does_not_compare(env: Env) -> None:
    env.world.gpus.attached = [gpu(0, "gpu0")]
    env.world.gpus.free = {"gpu0": {"pve-a": 2}}
    accepted = _direct_expecting(env, None, ("gpu0", None), ("gpu0", None))
    assert accepted.request.apply_started_at is not None


# ---------------------------------------------------------------------------
# 機器的顯卡與選項（門面）
# ---------------------------------------------------------------------------


def test_is_fixed_spec_resource(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    assert svc.is_fixed_spec_resource(session=env.session, vmid=VMID) is False
    assert svc.is_fixed_spec_resource(session=env.session, vmid=999) is False
    monkeypatch.setattr(svc.resource_service, "_is_practice_resource", lambda *_a: True)
    assert svc.is_fixed_spec_resource(session=env.session, vmid=VMID) is True
    monkeypatch.setattr(
        svc.resource_service, "_is_practice_resource", lambda *_a: False
    )
    resource = env.session.get(Resource, VMID)
    resource.allocation_scope = "teaching_class"
    env.session.add(resource)
    env.session.commit()
    assert svc.is_fixed_spec_resource(session=env.session, vmid=VMID) is True


def test_get_vm_gpus_reports_fixed_spec_machine(env: Env) -> None:
    env.world.gpus.attached = [gpu(0, "gpu0")]
    info = {"vmid": VMID, "node": "pve-a", "type": "qemu"}

    result = svc.get_vm_gpus(session=env.session, vmid=VMID, resource_info=info)
    assert result.adjustable is True
    assert [(item.slot, item.model) for item in result.data] == [(0, "RTX 4090")]

    resource = env.session.get(Resource, VMID)
    resource.allocation_scope = "teaching_class"
    env.session.add(resource)
    env.session.commit()
    result = svc.get_vm_gpus(session=env.session, vmid=VMID, resource_info=info)
    assert result.adjustable is False
    assert result.locked_reason == "fixed_spec"


def test_get_vm_gpus_reports_unregistered_machine(env: Env) -> None:
    _unregister(env)
    env.world.gpus.attached = [gpu(0, "gpu0")]
    info = {"vmid": VMID, "node": "pve-a", "type": "qemu"}

    result = svc.get_vm_gpus(session=env.session, vmid=VMID, resource_info=info)

    assert result.adjustable is False
    assert result.locked_reason == "not_registered"
    # 目前掛的照常列出，管理員看得到現況
    assert [item.mapping_id for item in result.data] == ["gpu0"]


@pytest.mark.parametrize(
    ("status", "locked_reason"),
    [(VMTemplateStatus.creating, "template"), (VMTemplateStatus.failed, None)],
)
def test_get_vm_gpus_reports_machine_being_converted_to_template(
    env: Env, status: VMTemplateStatus, locked_reason: str | None
) -> None:
    """正在轉成範本的機器不能調整顯卡；轉換失敗的照常是一般機器。"""
    env.session.add(
        VMTemplate(
            pve_vmid=VMID,
            name="gpu-vm",
            owner_id=env.owner.id,
            node="pve-a",
            resource_type="qemu",
            status=status,
        )
    )
    env.session.commit()
    info = {"vmid": VMID, "node": "pve-a", "type": "qemu"}

    result = svc.get_vm_gpus(session=env.session, vmid=VMID, resource_info=info)

    assert result.locked_reason == locked_reason
    assert result.adjustable is (locked_reason is None)


def _template_update_cycle(
    env: Env, *, temp_type: bool, status: VMTemplateStatus
) -> None:
    """有一個範本的 ``source_vmid`` 指向 VMID；``temp_type`` 時 VMID 的資源列登記成
    範本更新循環的暫存母機（和 ``template_service.run_update_clone_task`` 寫的一樣）。"""
    if temp_type:
        resource = env.session.get(Resource, VMID)
        resource.environment_type = template_service.UPDATE_TEMP_ENVIRONMENT_TYPE
        env.session.add(resource)
    env.session.add(
        VMTemplate(
            pve_vmid=900,
            name="ubuntu",
            owner_id=env.owner.id,
            node="pve-a",
            resource_type="qemu",
            status=status,
            source_vmid=VMID,
        )
    )
    env.session.commit()


@pytest.mark.parametrize(
    ("temp_type", "status", "locked_reason"),
    [
        (True, VMTemplateStatus.updating, "template"),
        # 更新循環已經結束（範本回到 ready）：暫存母機的登記留著也只是一般機器
        (True, VMTemplateStatus.ready, None),
        # 一般機器剛好被範本的 source_vmid 指到，不算
        (False, VMTemplateStatus.updating, None),
    ],
    ids=["update-temp", "update-finished", "ordinary-machine"],
)
def test_get_vm_gpus_reports_template_update_temp_machine(
    env: Env, temp_type: bool, status: VMTemplateStatus, locked_reason: str | None
) -> None:
    """範本更新循環的暫存母機和範本的母機一樣不能調整顯卡（判斷與刪除共用
    ``deletion_service.updating_template_of_temp_vm``）。"""
    _template_update_cycle(env, temp_type=temp_type, status=status)
    info = {"vmid": VMID, "node": "pve-a", "type": "qemu"}

    result = svc.get_vm_gpus(session=env.session, vmid=VMID, resource_info=info)

    assert result.locked_reason == locked_reason
    assert result.adjustable is (locked_reason is None)


@pytest.mark.parametrize("entry", ["create", "direct", "approve", "apply"])
def test_template_update_temp_machine_cannot_change_gpus(env: Env, entry: str) -> None:
    """送單、管理員直接調整、核准、開始套用都擋下，訊息和範本的母機一樣。"""
    _template_update_cycle(env, temp_type=True, status=VMTemplateStatus.updating)

    with pytest.raises(BadRequestError) as excinfo:
        if entry == "create":
            _create(env, "gpu0")
        elif entry == "direct":
            _direct(env, ("gpu0", None))
        elif entry == "approve":
            _approve(env, gpu_request(env.session, user_id=env.owner.id).id)
        else:
            request = _approved(env)
            svc.apply(session=env.session, request_id=request.id, user=env.owner)

    assert excinfo.value.message == t("gpu_change.template_not_allowed")


def test_template_update_cycle_does_not_block_once_finished(env: Env) -> None:
    _template_update_cycle(env, temp_type=True, status=VMTemplateStatus.ready)

    result = _create(env, "gpu0")

    assert result.requested_gpus[0].mapping_id == "gpu0"


@pytest.mark.parametrize("mode", ["replace", "add"])
def test_get_gpu_options_passes_mode(env: Env, mode: str) -> None:
    env.world.gpus.attached = [gpu(0, "gpu1", "nvidia-4")]
    env.world.gpus.free = {"gpu0": {"pve-a": 1}, "gpu1": {"pve-a": 1}}
    env.world.gpus.profiles = {("gpu1", "pve-a"): ["nvidia-4"]}
    info = {"vmid": VMID, "node": "pve-a", "type": "qemu"}

    result = svc.get_gpu_options(
        session=env.session, vmid=VMID, resource_info=info, mode=mode
    )

    assert result.current_node == "pve-a"
    [option] = result.data
    assert option.mapping_id == "gpu0"
    assert option.selectable is True
    # add：目前的 gpu1 再加 gpu0，兩張都要查名額
    assert ("gpu1" in env.world.gpus.free_calls) is (mode == "add")


@pytest.mark.parametrize("call", ["gpus", "options", "direct"])
def test_trashed_machine_is_blocked_before_any_pve_call(env: Env, call: str) -> None:
    resource = env.session.get(Resource, VMID)
    resource.trashed_at = datetime.now(UTC)
    resource.trashed_by_id = env.admin.id
    env.session.add(resource)
    env.session.commit()
    info = {"vmid": VMID, "node": "pve-a", "type": "qemu"}

    with pytest.raises(NotFoundError) as excinfo:
        if call == "gpus":
            svc.get_vm_gpus(session=env.session, vmid=VMID, resource_info=info)
        elif call == "options":
            svc.get_gpu_options(
                session=env.session, vmid=VMID, resource_info=info, mode="add"
            )
        else:
            _direct(env, ("gpu0", None))

    assert excinfo.value.message == t("access.resource_not_found", vmid=VMID)
    assert env.pve.calls == []
    assert env.vm_gpu_calls == []
    assert env.option_calls == []
    assert env.world.gpus.free_calls == []
    assert env.world.pve.mapping_lists == []
    assert _request_count(env.session) == 0


# ---------------------------------------------------------------------------
# 公開欄位
# ---------------------------------------------------------------------------


def test_public_includes_gpu_fields(env: Env) -> None:
    created = _create(env, "gpu0")
    env.world.gpus.attached = [gpu(0, "gpu9")]
    _approve(env, created.id)

    [item] = svc.list_all(session=env.session).data

    assert item.current_node == "pve-a"
    assert item.reviewer_name == "Admin A"
    assert item.requested_gpus[0].label == "RTX 4090"
    # 查不到型號的卡用 mapping id
    assert item.current_gpus[0].label == "gpu9"
    assert item.resource_name == "gpu-vm"


def test_public_reviewer_name_falls_back_to_email(env: Env) -> None:
    env.admin.full_name = None
    env.session.add(env.admin)
    env.session.commit()
    created = _create(env, "gpu0")
    assert _approve(env, created.id).reviewer_name == "admin@example.com"


def test_public_labels_fall_back_to_mapping_id_when_pve_is_down(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    gpu_request(env.session, user_id=env.owner.id, requested=(("gpu1", "nvidia-4"),))

    def down() -> list[GPUMappingDetail]:
        raise RuntimeError("pve down")

    monkeypatch.setattr(gpu_service, "list_gpu_mappings", down)
    with caplog.at_level("ERROR", logger=svc.__name__):
        [item] = svc.list_all(session=env.session).data
    assert item.requested_gpus[0].label == "gpu1 · nvidia-4"
    assert any(record.levelname == "ERROR" for record in caplog.records)


def test_public_cpu_request_has_no_gpu_fields_and_skips_gpu_lookup(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.session.add(
        SpecChangeRequest(
            vmid=VMID,
            resource_vmid=VMID,
            user_id=env.owner.id,
            change_type=SpecChangeType.cpu,
            reason=REASON,
            current_cpu=2,
            requested_cpu=4,
            status=SpecChangeRequestStatus.pending,
            created_at=datetime.now(UTC),
        )
    )
    env.session.commit()
    monkeypatch.setattr(
        gpu_service,
        "list_gpu_mappings",
        lambda: pytest.fail("no GPU request in the list"),
    )
    [item] = svc.list_all(session=env.session).data
    assert item.current_gpus == [] and item.requested_gpus == []
    assert item.current_node is None
    assert item.direct is False


def test_list_loads_gpu_rows_in_one_query(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """顯卡列一次載入；型號與規格名稱（PVE）也是整份清單只查一次。"""
    for _ in range(3):
        gpu_request(
            env.session,
            user_id=env.owner.id,
            status=SpecChangeRequestStatus.rejected,
            current=(("gpu9", None),),
        )
    mapping_lists: list[int] = []

    def list_gpu_mappings() -> list[GPUMappingDetail]:
        mapping_lists.append(1)
        return list(MAPPINGS)

    monkeypatch.setattr(gpu_service, "list_gpu_mappings", list_gpu_mappings)
    engine = env.session.get_bind()
    statements: list[str] = []

    def record(_conn, _cursor, statement, _params, _context, _executemany) -> None:
        statements.append(statement)

    for lister in (
        lambda: svc.list_all(session=env.session),
        lambda: svc.list_by_user(session=env.session, user_id=env.owner.id),
        lambda: svc.list_all(session=env.session, vmid=VMID),
    ):
        env.session.expire_all()
        statements.clear()
        mapping_lists.clear()
        event.listen(engine, "before_cursor_execute", record)
        try:
            result = lister()
        finally:
            event.remove(engine, "before_cursor_execute", record)
        assert len(result.data) == 3
        assert all(len(item.current_gpus) == 1 for item in result.data)
        gpu_selects = [s for s in statements if "FROM spec_change_request_gpus" in s]
        assert len(gpu_selects) == 1, gpu_selects
        assert len(mapping_lists) == 1


# ---------------------------------------------------------------------------
# 稽核分類
# ---------------------------------------------------------------------------


def test_gpu_audit_actions_are_resource_actions() -> None:
    assert audit_service.ACTION_CATEGORY[AuditAction.gpu_change] == "resource"
    assert audit_service.ACTION_CATEGORY[AuditAction.resource_node_move] == "resource"
