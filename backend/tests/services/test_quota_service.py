"""配額 I/O 層測試（mock DB 查詢與 PVE）。"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from app.exceptions import ConflictError, ProxmoxError
from app.models import (
    QuotaConfig,
    TaskRecordStatus,
    UserRole,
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


def test_get_global_quota_creates_row_when_missing() -> None:
    session = _FakeSession(existing=None)

    config = quota_service.get_global_quota(session)  # type: ignore[arg-type]

    assert isinstance(config, QuotaConfig)
    assert config.id == 1
    assert config.max_cpu_cores == DEFAULT_QUOTA.max_cpu_cores
    assert session.added == [config]
    assert session.commits == 1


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


def test_update_global_quota_ignores_unknown_and_none_values() -> None:
    existing = QuotaConfig(id=1, max_cpu_cores=8)
    session = _FakeSession(existing=existing)

    updated = quota_service.update_global_quota(
        session,  # type: ignore[arg-type]
        {"max_cpu_cores": None, "bogus_field": 999},
    )

    assert updated.max_cpu_cores == 8
    assert not hasattr(updated, "bogus_field")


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
