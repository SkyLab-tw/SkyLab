"""配額 I/O 層測試（mock DB 查詢與 PVE）。"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.exceptions import ConflictError, ProxmoxError
from app.models import (
    CourseEnvironment,
    CourseEnvironmentVersion,
    CourseEnvironmentVersionStatus,
    QuickPracticeSession,
    QuickPracticeSessionMachine,
    QuotaConfig,
    Resource,
    TaskRecordStatus,
    User,
    UserRole,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.services.resource import quota_service
from app.services.resource.quota_policy import DEFAULT_QUOTA, NO_QUOTA, QuotaUsage

USER_ID = uuid.uuid4()


def _quota_row(**overrides: object) -> SimpleNamespace:
    values: dict = {
        "max_cpu_cores": 8,
        "max_memory_mb": 16384,
        "max_disk_gb": 100,
        "max_instances": 5,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _FakeResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self) -> list[object]:
        return self._rows


class _FakeSession:
    """最小 DB session 替身：只支援 singleton 讀寫與申請單查詢路徑。"""

    def __init__(
        self,
        existing: object | None = None,
        requests: list[object] | None = None,
    ) -> None:
        self.existing = existing
        self.requests = requests or []
        self.added: list[object] = []
        self.commits = 0

    def get(self, model: type, pk: object) -> object | None:
        del model, pk
        return self.existing

    def exec(self, statement: object) -> _FakeResult:
        """get_usage 只用 exec 查「尚未佈建的申請單」。"""
        del statement
        return _FakeResult(self.requests)

    def add(self, obj: object) -> None:
        self.added.append(obj)
        self.existing = obj

    def commit(self) -> None:
        self.commits += 1

    def refresh(self, obj: object) -> None:
        del obj


class _SequencedSession:
    """每次 exec 依序回傳一批列：get_usage 的查詢順序是申請單、規格調整、
    克隆任務、範本。"""

    def __init__(self, batches: list[list[object]]) -> None:
        self._batches = list(batches)
        self._index = 0

    def exec(self, statement: object) -> _FakeResult:
        del statement
        if self._index < len(self._batches):
            rows = self._batches[self._index]
        else:
            rows = []
        self._index += 1
        return _FakeResult(rows)


def _clone_record(
    *,
    status: TaskRecordStatus = TaskRecordStatus.queued,
    template_id: uuid.UUID | None = None,
    payload: dict | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        task_type="template.clone",
        status=status,
        user_id=USER_ID,
        template_id=template_id,
        payload=payload or {},
    )


def _template_row(
    template_id: uuid.UUID, *, cores: int = 2, memory: int = 2048, disk: int = 20
) -> SimpleNamespace:
    return SimpleNamespace(
        id=template_id,
        default_cores=cores,
        default_memory=memory,
        default_disk=disk,
        resource_type="qemu",
    )


@pytest.fixture()
def stub_quota(monkeypatch: pytest.MonkeyPatch):
    """樁掉 DB 查詢：申請人身分、個人覆寫與全域預設兩個來源。"""

    def _set(user_quota=None, global_quota=None, admin=False):
        monkeypatch.setattr(
            quota_service,
            "_is_admin_user",
            lambda session, user_id: admin,
        )
        monkeypatch.setattr(
            quota_service,
            "_quota_for_user",
            lambda session, user_id: user_quota,
        )
        monkeypatch.setattr(
            quota_service,
            "_global_quota_row",
            lambda session: global_quota,
        )

    return _set


def test_get_effective_quota_defaults(stub_quota) -> None:
    stub_quota()
    assert quota_service.get_effective_quota(None, USER_ID) == DEFAULT_QUOTA


def test_get_effective_quota_uses_global_when_no_override(stub_quota) -> None:
    stub_quota(global_quota=_quota_row(max_cpu_cores=16, max_instances=20))
    quota = quota_service.get_effective_quota(None, USER_ID)
    assert quota.max_cpu_cores == 16
    assert quota.max_instances == 20


def test_get_effective_quota_user_override_beats_global(stub_quota) -> None:
    stub_quota(
        user_quota=_quota_row(max_cpu_cores=2),
        global_quota=_quota_row(max_cpu_cores=16),
    )
    assert quota_service.get_effective_quota(None, USER_ID).max_cpu_cores == 2


def test_effective_quota_lookup_never_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """check_quota 走在 provisioning 熱路徑上：查詢配額不得碰觸交易。

    若這裡 lazy-create 並 commit，會把呼叫端尚未完成的變更一起提交。
    """
    monkeypatch.setattr(quota_service, "_quota_for_user", lambda session, user_id: None)
    session = _FakeSession(existing=None)

    quota = quota_service.get_effective_quota(session, USER_ID)  # type: ignore[arg-type]

    assert quota == DEFAULT_QUOTA
    assert session.added == []
    assert session.commits == 0


def test_get_global_quota_creates_row_when_missing() -> None:
    session = _FakeSession(existing=None)

    config = quota_service.get_global_quota(session)  # type: ignore[arg-type]

    assert isinstance(config, QuotaConfig)
    assert config.id == 1
    assert config.max_cpu_cores == DEFAULT_QUOTA.max_cpu_cores
    assert session.added == [config]
    assert session.commits == 1


def test_get_global_quota_returns_existing_row_without_writing() -> None:
    existing = QuotaConfig(id=1, max_cpu_cores=32)
    session = _FakeSession(existing=existing)

    assert quota_service.get_global_quota(session) is existing  # type: ignore[arg-type]
    assert session.added == []
    assert session.commits == 0


class _RaceLosingQuotaSession:
    """模擬另一邊先插入 id=1：第一次 get 查不到、commit 撞主鍵、之後讀得到。"""

    def __init__(self, winner: QuotaConfig) -> None:
        self.winner = winner
        self.gets = 0
        self.added: list[object] = []
        self.rollbacks = 0

    def get(self, model: type, pk: object) -> object | None:
        self.gets += 1
        return None if self.gets == 1 else self.winner

    def add(self, obj: object) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        raise IntegrityError(
            "INSERT INTO quota_config", {}, Exception("UNIQUE constraint failed")
        )

    def rollback(self) -> None:
        self.rollbacks += 1

    def refresh(self, obj: object) -> None:
        raise AssertionError("撞主鍵的插入不該 refresh")


def test_get_global_quota_returns_winner_on_concurrent_insert() -> None:
    winner = QuotaConfig(id=1, max_cpu_cores=64)
    session = _RaceLosingQuotaSession(winner)

    config = quota_service.get_global_quota(session)  # type: ignore[arg-type]

    assert config is winner
    assert config.max_cpu_cores == 64
    assert session.rollbacks == 1
    assert len(session.added) == 1
    assert session.added[0].id == 1  # type: ignore[attr-defined]


def test_update_global_quota_applies_only_given_fields() -> None:
    existing = QuotaConfig(id=1, max_cpu_cores=8, max_memory_mb=16384)
    session = _FakeSession(existing=existing)
    before = existing.updated_at

    updated = quota_service.update_global_quota(
        session,  # type: ignore[arg-type]
        {"max_cpu_cores": 32},
    )

    assert updated.max_cpu_cores == 32
    assert updated.max_memory_mb == 16384
    assert updated.updated_at > before


def test_update_global_quota_ignores_unknown_and_none_values() -> None:
    existing = QuotaConfig(id=1, max_cpu_cores=8)
    session = _FakeSession(existing=existing)

    updated = quota_service.update_global_quota(
        session,  # type: ignore[arg-type]
        {"max_cpu_cores": None, "bogus_field": 999},
    )

    assert updated.max_cpu_cores == 8
    assert not hasattr(updated, "bogus_field")


def test_get_usage_sums_cluster_specs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        quota_service, "_owned_vmids", lambda session, user_id: [101, 102]
    )
    cluster = [
        {"vmid": 101, "maxcpu": 2, "maxmem": 2 * 1024**3, "maxdisk": 20 * 1024**3},
        {"vmid": 102, "maxcpu": 4, "maxmem": 4 * 1024**3, "maxdisk": 30 * 1024**3},
        {"vmid": 999, "maxcpu": 64, "maxmem": 64 * 1024**3, "maxdisk": 999 * 1024**3},
    ]
    usage = quota_service.get_usage(
        _FakeSession(), USER_ID, cluster_resources=cluster  # type: ignore[arg-type]
    )
    assert usage == QuotaUsage(cpu_cores=6, memory_mb=6144, disk_gb=50, instances=2)


def _pending_request(**overrides: object) -> SimpleNamespace:
    values: dict = {
        "id": uuid.uuid4(),
        "user_id": USER_ID,
        "resource_type": "qemu",
        "cores": 2,
        "memory": 4096,
        "disk_size": 40,
        "rootfs_size": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_get_usage_counts_unprovisioned_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """待審核／已核准但還沒開機的申請單也要佔用額度，否則連送多張就能繞過配額。"""
    monkeypatch.setattr(quota_service, "_owned_vmids", lambda session, user_id: [101])
    cluster = [
        {"vmid": 101, "maxcpu": 2, "maxmem": 2 * 1024**3, "maxdisk": 20 * 1024**3}
    ]
    session = _FakeSession(
        requests=[
            _pending_request(),
            _pending_request(resource_type="lxc", cores=1, memory=1024,
                             disk_size=None, rootfs_size=10),
        ]
    )

    usage = quota_service.get_usage(
        session, USER_ID, cluster_resources=cluster  # type: ignore[arg-type]
    )

    # 機器 2C/2048MB/20GB + 申請單 (2C/4096MB/40GB) + (1C/1024MB/10GB)；
    # 台數也要算進兩張未佈建的申請單
    assert usage == QuotaUsage(
        cpu_cores=5, memory_mb=7168, disk_gb=70, instances=3
    )


def test_get_usage_ignores_quick_practice_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """還在建立中的 quick_template 申請單不能先被算成預約（建好的機器見
    test_get_usage_ignores_built_quick_practice_machines）。"""
    monkeypatch.setattr(quota_service, "_owned_vmids", lambda session, user_id: [])
    session = _FakeSession(
        requests=[
            _pending_request(request_kind="research"),
            _pending_request(request_kind="quick_template", cores=1, memory=512),
            _pending_request(request_kind="quick_template", cores=1, memory=512),
        ]
    )

    usage = quota_service.get_usage(
        session, USER_ID, cluster_resources=[]  # type: ignore[arg-type]
    )

    assert usage == QuotaUsage(cpu_cores=2, memory_mb=4096, disk_gb=40, instances=1)


@pytest.fixture()
def quota_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def _built_practice_machine(db: Session, *, status: str = "ready") -> User:
    """建好的快速練習機器：Resource 用預設的 allocation_scope=personal。

    這正是 coordinator 建機時不傳 allocation_scope 的結果；配額靠
    QuickPracticeSessionMachine + 未回收的 session 把它排除。
    """
    teacher = User(
        email=f"teacher-{uuid.uuid4()}@example.edu",
        hashed_password="hash",
        role=UserRole.teacher,
    )
    student = User(
        email=f"student-{uuid.uuid4()}@example.edu",
        hashed_password="hash",
        role=UserRole.student,
    )
    db.add_all([teacher, student])
    db.flush()
    environment = CourseEnvironment(
        owner_id=teacher.id, name="練習環境", usage_scope="quick_practice"
    )
    db.add(environment)
    db.flush()
    version = CourseEnvironmentVersion(
        environment_id=environment.id,
        version=1,
        status=CourseEnvironmentVersionStatus.published,
        published_at=datetime.now(UTC),
    )
    db.add(version)
    db.flush()
    practice = QuickPracticeSession(
        user_id=student.id,
        environment_version_id=version.id,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        status=status,
    )
    db.add(practice)
    db.flush()
    request = VMRequest(
        user_id=student.id,
        reason="quick practice",
        resource_type="lxc",
        request_kind="quick_template",
        hostname="practice-0",
        password="encrypted",
        status=VMRequestStatus.approved,
        vmid=9200,
        provisioning_status=VMProvisioningStatus.completed,
        created_at=datetime.now(UTC),
    )
    db.add(request)
    db.flush()
    db.add(
        QuickPracticeSessionMachine(
            session_id=practice.id, vm_request_id=request.id, node_key="n0"
        )
    )
    db.add(
        Resource(
            vmid=9200,
            request_id=request.id,
            user_id=student.id,
            environment_type="快速練習",
            created_at=datetime.now(UTC),
        )
    )
    db.commit()
    return student


def test_get_usage_ignores_built_quick_practice_machines(quota_db: Session) -> None:
    """建好的快速練習機器不計入個人配額，練習回收完才跟個人機器一樣算。"""
    student = _built_practice_machine(quota_db)
    cluster = [
        {
            "vmid": 9200,
            "maxcpu": 2,
            "maxmem": 2 * 1024**3,
            "maxdisk": 20 * 1024**3,
        }
    ]

    assert 9200 not in quota_service._owned_vmids(quota_db, student.id)
    usage = quota_service.get_usage(
        quota_db, student.id, cluster_resources=cluster
    )
    assert usage == QuotaUsage(cpu_cores=0, memory_mb=0, disk_gb=0, instances=0)

    practice = quota_db.exec(
        select(QuickPracticeSession).where(
            QuickPracticeSession.user_id == student.id
        )
    ).one()
    practice.status = "reclaimed"
    quota_db.add(practice)
    quota_db.commit()

    assert 9200 in quota_service._owned_vmids(quota_db, student.id)


def test_check_quota_raises_conflict(
    monkeypatch: pytest.MonkeyPatch, stub_quota
) -> None:
    stub_quota(user_quota=None)
    monkeypatch.setattr(
        quota_service,
        "get_usage",
        lambda session, user_id, **kwargs: QuotaUsage(
            cpu_cores=8, memory_mb=0, disk_gb=0, instances=0
        ),
    )
    with pytest.raises(ConflictError):
        quota_service.check_quota(None, USER_ID, delta_cores=1)


def test_check_quota_fail_open_on_pve_error(
    monkeypatch: pytest.MonkeyPatch, stub_quota, caplog: pytest.LogCaptureFixture
) -> None:
    stub_quota()

    def _boom(session, user_id, **kwargs):
        raise ProxmoxError("PVE down")

    monkeypatch.setattr(quota_service, "get_usage", _boom)
    with caplog.at_level(logging.ERROR, logger=quota_service.__name__):
        quota_service.check_quota(None, USER_ID, delta_cores=100)  # 不 raise
    assert any(
        record.levelno == logging.ERROR and "PVE unavailable" in record.getMessage()
        for record in caplog.records
    )


def test_check_quota_propagates_non_pve_errors(
    monkeypatch: pytest.MonkeyPatch, stub_quota
) -> None:
    """資料庫／程式錯誤不是 PVE 不可用，不能無聲放行配額執法。"""
    stub_quota()

    def _boom(session, user_id, **kwargs):
        raise RuntimeError("db query failed")

    monkeypatch.setattr(quota_service, "get_usage", _boom)
    with pytest.raises(RuntimeError, match="db query failed"):
        quota_service.check_quota(None, USER_ID, delta_cores=100)


def test_check_quota_for_provision_fail_open_only_on_pve_error(
    monkeypatch: pytest.MonkeyPatch, stub_quota, caplog: pytest.LogCaptureFixture
) -> None:
    stub_quota()

    def _pve_down(session, user_id, **kwargs):
        raise ProxmoxError("PVE down")

    monkeypatch.setattr(quota_service, "get_usage", _pve_down)
    with caplog.at_level(logging.ERROR, logger=quota_service.__name__):
        quota_service.check_quota_for_provision(
            None, _pending_request(user_id=USER_ID)
        )  # 不 raise
    assert any(record.levelno == logging.ERROR for record in caplog.records)

    def _db_down(session, user_id, **kwargs):
        raise RuntimeError("db query failed")

    monkeypatch.setattr(quota_service, "get_usage", _db_down)
    with pytest.raises(RuntimeError, match="db query failed"):
        quota_service.check_quota_for_provision(
            None, _pending_request(user_id=USER_ID)
        )


def test_check_quota_for_provision_propagates_quota_lookup_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """讀有效配額的錯誤也不該被包進 fail-open。"""
    def _boom(session, user_id):
        raise RuntimeError("quota lookup failed")

    monkeypatch.setattr(quota_service, "get_effective_quota", _boom)
    with pytest.raises(RuntimeError, match="quota lookup failed"):
        quota_service.check_quota_for_provision(
            None, _pending_request(user_id=USER_ID)
        )


def test_get_usage_counts_queued_and_running_clones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """範本克隆還沒建出 Resource 時也要佔配額，否則連續送出可繞過。"""
    monkeypatch.setattr(quota_service, "_owned_vmids", lambda session, user_id: [])
    template_id = uuid.uuid4()
    session = _SequencedSession(
        [
            [],  # 申請單
            [],  # 規格調整
            [
                _clone_record(
                    template_id=template_id,
                    payload={"cores": 2, "memory": 2048},
                ),
                _clone_record(
                    status=TaskRecordStatus.running,
                    template_id=template_id,
                    payload={},
                ),
            ],
            [_template_row(template_id)],
        ]
    )

    usage = quota_service.get_usage(
        session, USER_ID, cluster_resources=[]  # type: ignore[arg-type]
    )

    # 第一台用 payload 規格、第二台用範本預設規格，磁碟都用範本的 20 GB
    assert usage == QuotaUsage(cpu_cores=4, memory_mb=4096, disk_gb=40, instances=2)


def test_get_usage_ignores_finished_clones(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(quota_service, "_owned_vmids", lambda session, user_id: [])
    template_id = uuid.uuid4()
    session = _SequencedSession(
        [
            [],
            [],
            [
                _clone_record(
                    status=TaskRecordStatus.succeeded, template_id=template_id
                ),
                _clone_record(
                    status=TaskRecordStatus.failed, template_id=template_id
                ),
            ],
        ]
    )

    usage = quota_service.get_usage(
        session, USER_ID, cluster_resources=[]  # type: ignore[arg-type]
    )

    assert usage == QuotaUsage(cpu_cores=0, memory_mb=0, disk_gb=0, instances=0)


def test_get_usage_skips_clone_whose_allocated_vmid_is_already_owned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resource 寫入後、任務標成 succeeded 之前，機器已算在已擁有用量裡，
    克隆預約不得再算一次；還沒建好的克隆仍要計入。"""
    monkeypatch.setattr(quota_service, "_owned_vmids", lambda session, user_id: [101])
    template_id = uuid.uuid4()
    session = _SequencedSession(
        [
            [],  # 申請單
            [],  # 規格調整
            [
                _clone_record(
                    status=TaskRecordStatus.running,
                    template_id=template_id,
                    payload={"cores": 2, "memory": 2048, "allocated_vmid": 101},
                ),
                _clone_record(
                    template_id=template_id,
                    payload={"cores": 2, "memory": 2048, "allocated_vmid": 102},
                ),
            ],
            [_template_row(template_id)],
        ]
    )

    usage = quota_service.get_usage(
        session, USER_ID, cluster_resources=[]  # type: ignore[arg-type]
    )

    # 只剩第二台克隆的預約；台數 = 已擁有的 1 台 + 預約的 1 台
    assert usage == QuotaUsage(cpu_cores=2, memory_mb=2048, disk_gb=20, instances=2)


def test_get_usage_excludes_clone_task_by_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(quota_service, "_owned_vmids", lambda session, user_id: [])
    template_id = uuid.uuid4()
    first = _clone_record(template_id=template_id, payload={"cores": 2})
    session = _SequencedSession(
        [[], [], [first, _clone_record(template_id=template_id)], [_template_row(template_id)]]
    )

    usage = quota_service.get_usage(
        session,
        USER_ID,
        cluster_resources=[],
        exclude_clone_task_id=first.id,  # type: ignore[arg-type]
    )

    assert usage == QuotaUsage(cpu_cores=2, memory_mb=2048, disk_gb=20, instances=1)


def test_check_quota_blocks_when_pending_clones_fill_quota(
    monkeypatch: pytest.MonkeyPatch, stub_quota
) -> None:
    """配額 5 台：已排隊 5 台克隆時，再送一台要被擋。"""
    stub_quota()
    monkeypatch.setattr(quota_service, "_owned_vmids", lambda session, user_id: [])
    monkeypatch.setattr(
        quota_service.proxmox_service, "list_all_resources", lambda **_kw: []
    )
    template_id = uuid.uuid4()
    session = _SequencedSession(
        [
            [],
            [],
            [
                _clone_record(template_id=template_id, payload={"cores": 1})
                for _ in range(5)
            ],
            [_template_row(template_id)],
        ]
    )

    with pytest.raises(ConflictError):
        quota_service.check_quota(
            session, USER_ID, delta_instances=1  # type: ignore[arg-type]
        )


def test_get_usage_disk_rounds_up_partial_gib(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """執行中的 LXC maxdisk 會比 rootfs 略小，必須無條件進位而非捨去。"""
    monkeypatch.setattr(
        quota_service, "_owned_vmids", lambda session, user_id: [101, 102]
    )
    cluster = [
        {
            "vmid": 101,
            "maxcpu": 1,
            "maxmem": 0,
            "maxdisk": int(19.5 * 1024**3),
        },
        {
            "vmid": 102,
            "maxcpu": 1,
            "maxmem": 0,
            "maxdisk": int(7.8 * 1024**3),
        },
    ]

    usage = quota_service.get_usage(
        _FakeSession(), USER_ID, cluster_resources=cluster  # type: ignore[arg-type]
    )

    assert usage.disk_gb == 28


def test_check_quota_for_existing_resource_rounds_up_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        quota_service,
        "check_quota",
        lambda session, user_id, **kwargs: calls.append(kwargs),
    )

    quota_service.check_quota_for_existing_resource(
        None,
        USER_ID,
        {"maxcpu": 2, "maxmem": 2 * 1024**3, "maxdisk": int(19.5 * 1024**3)},
    )

    assert calls == [
        {
            "delta_cores": 2,
            "delta_memory_mb": 2048,
            "delta_disk_gb": 20,
            "delta_instances": 1,
        }
    ]


def test_check_quota_for_provision_only_counts_earlier_approved_requests(
    monkeypatch: pytest.MonkeyPatch, stub_quota
) -> None:
    """佈建時只計入比自己更早且已核准的單：後到的與待審核的不擋先到者，
    否則兩張同時送出的單會互相擋死。"""
    stub_quota()
    monkeypatch.setattr(quota_service, "_owned_vmids", lambda session, user_id: [101])
    monkeypatch.setattr(
        quota_service.proxmox_service,
        "list_all_resources",
        lambda **_kw: [{"vmid": 101, "maxcpu": 1, "maxmem": 0, "maxdisk": 0}],
    )
    now = datetime.now(UTC)
    self_request = _pending_request(
        user_id=USER_ID,
        cores=2,
        memory=1024,
        disk_size=20,
        status=VMRequestStatus.approved,
        created_at=now - timedelta(hours=1),
    )
    siblings = [
        _pending_request(
            user_id=USER_ID,
            cores=2,
            memory=1024,
            disk_size=20,
            status=VMRequestStatus.approved,
            created_at=now - timedelta(hours=2),
        ),
        _pending_request(
            user_id=USER_ID,
            cores=2,
            memory=1024,
            disk_size=20,
            status=VMRequestStatus.approved,
            created_at=now,
        ),
        _pending_request(
            user_id=USER_ID,
            cores=2,
            memory=1024,
            disk_size=20,
            status=VMRequestStatus.pending,
            created_at=now - timedelta(hours=3),
        ),
    ]
    session = _SequencedSession([siblings, [], []])

    # 只算 1 台既有機器 + 更早核准的那張：1 + 2 + 本張 2 = 5 核，沒超 8 核
    quota_service.check_quota_for_provision(session, self_request)  # type: ignore[arg-type]


def test_check_quota_for_provision_counts_earlier_approved_over_quota(
    monkeypatch: pytest.MonkeyPatch, stub_quota
) -> None:
    """更早核准的單已用掉配額時，後到的佈建仍要被擋（先到先得）。"""
    stub_quota()
    monkeypatch.setattr(quota_service, "_owned_vmids", lambda session, user_id: [])
    monkeypatch.setattr(
        quota_service.proxmox_service, "list_all_resources", lambda **_kw: []
    )
    now = datetime.now(UTC)
    self_request = _pending_request(
        user_id=USER_ID,
        cores=2,
        memory=1024,
        disk_size=20,
        status=VMRequestStatus.approved,
        created_at=now - timedelta(hours=1),
    )
    siblings = [
        _pending_request(
            user_id=USER_ID,
            cores=7,
            memory=1024,
            disk_size=20,
            status=VMRequestStatus.approved,
            created_at=now - timedelta(hours=2),
        )
    ]
    session = _SequencedSession([siblings, [], []])

    with pytest.raises(ConflictError):
        quota_service.check_quota_for_provision(session, self_request)  # type: ignore[arg-type]


def test_check_quota_for_provision_skips_quick_practice_requests(
    monkeypatch: pytest.MonkeyPatch, stub_quota
) -> None:
    """quick_template 申請單不擋：用量已滿也不查配額，否則整組會建到一半失敗。

    上限由同時一組、24 小時 3 次與叢集容量預檢管，不是個人配額。
    """
    stub_quota()
    calls: list = []

    def _over_quota_usage(session, user_id, **kwargs):
        calls.append((session, user_id))
        return QuotaUsage(cpu_cores=999, memory_mb=10**7, disk_gb=9999, instances=99)

    monkeypatch.setattr(quota_service, "get_usage", _over_quota_usage)
    request = _pending_request(
        user_id=USER_ID,
        request_kind="quick_template",
        cores=999,
        memory=10**7,
        disk_size=9999,
    )

    quota_service.check_quota_for_provision(None, request)  # 不 raise

    assert calls == []


def test_admin_effective_quota_is_unlimited_even_with_override(stub_quota) -> None:
    """管理員沒有配額：資料表裡殘留的個人配額與全域預設都不套用。"""
    stub_quota(
        user_quota=_quota_row(max_cpu_cores=1),
        global_quota=_quota_row(max_cpu_cores=2),
        admin=True,
    )
    assert quota_service.get_effective_quota(None, USER_ID) == NO_QUOTA


def _record_usage_call(calls: list) -> Callable:
    """管理員提早返回的替身：記下呼叫，之後斷言 calls == []。

    只拋 AssertionError 不夠：呼叫端若把查詢包在寬鬆的 except 裡，
    例外被吞掉、測試照樣通過。記錄呼叫才能證明真的沒有查用量。
    """

    def _get_usage(session, user_id, **kwargs):
        calls.append((session, user_id))
        raise AssertionError("管理員不受配額限制，不該查用量")

    return _get_usage


def test_check_quota_skips_admin(monkeypatch: pytest.MonkeyPatch, stub_quota) -> None:
    stub_quota(admin=True)
    calls: list = []
    monkeypatch.setattr(quota_service, "get_usage", _record_usage_call(calls))
    quota_service.check_quota(
        None, USER_ID, delta_cores=999, delta_memory_mb=10**7, delta_instances=99
    )
    assert calls == []


def test_check_quota_for_provision_skips_admin(
    monkeypatch: pytest.MonkeyPatch, stub_quota
) -> None:
    stub_quota(admin=True)
    calls: list = []
    monkeypatch.setattr(quota_service, "get_usage", _record_usage_call(calls))
    request = _pending_request(user_id=USER_ID, cores=999, memory=10**7)
    quota_service.check_quota_for_provision(None, request)
    assert calls == []


def test_check_quota_for_existing_resource_skips_admin(
    monkeypatch: pytest.MonkeyPatch, stub_quota
) -> None:
    """轉移擁有權給管理員時不檢查配額。"""
    stub_quota(admin=True)
    calls: list = []
    monkeypatch.setattr(quota_service, "get_usage", _record_usage_call(calls))
    quota_service.check_quota_for_existing_resource(
        None, USER_ID, {"maxcpu": 999, "maxmem": 10**15, "maxdisk": 10**15}
    )
    assert calls == []


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        (SimpleNamespace(role=UserRole.admin), True),
        (SimpleNamespace(role=UserRole.teacher), False),
        (SimpleNamespace(role=UserRole.student), False),
        (None, False),
    ],
)
def test_is_admin_user_reads_role(user: object, expected: bool) -> None:
    session = _FakeSession(existing=user)
    assert quota_service._is_admin_user(session, USER_ID) is expected  # type: ignore[arg-type]
