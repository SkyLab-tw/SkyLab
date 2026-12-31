"""克隆 fan-out：API 端入列（job id 去重）、worker 端名額滿時 Retry 重排。"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from arq.worker import Retry

from app.models import VMProvisioningStatus, VMRequestStatus
from app.services.scheduling import provision_pool
from app.services.vm import tasks as vm_tasks
from app.services.vm import vm_request_service


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


@pytest.fixture(autouse=True)
def _fresh_counter():
    provision_pool.reset_in_flight()
    yield
    provision_pool.reset_in_flight()


@pytest.fixture
def _stub_concurrency_and_defer(monkeypatch: pytest.MonkeyPatch) -> None:
    """不打資料庫：上限讀 2、未建好不重排；個別測試再覆寫。

    只給需要預設值的測試用，不可 autouse：直接測
    ``_current_provision_concurrency``／``_pending_provision_defer`` 的測試
    必須拿到真的函式，autouse 會把被測函式本身換成替身。
    """
    monkeypatch.setattr(provision_pool, "_current_provision_concurrency", lambda: 2)
    monkeypatch.setattr(provision_pool, "_pending_provision_defer", lambda _rid: None)


# ─── API 端：入列 ─────────────────────────────────────────────────────────────


def test_submit_provision_enqueues_with_stable_job_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []
    record = SimpleNamespace(id=uuid.uuid4())
    monkeypatch.setattr(
        provision_pool, "enqueue_task_sync", lambda **kw: calls.append(kw) or record
    )
    request_id, user_id = uuid.uuid4(), uuid.uuid4()

    result = provision_pool.submit_provision(
        object(),  # type: ignore[arg-type]
        request_id=request_id,
        user_id=user_id,
    )

    assert result is record
    assert calls[0]["task_type"] == provision_pool.TASK_PROVISION
    assert calls[0]["user_id"] == user_id
    # 上限不寫進 payload：worker 每次執行重讀 GovernanceConfig，
    # 管理員調低後排隊中的單才不會用入列時的舊值
    assert calls[0]["payload"] == {"request_id": str(request_id)}
    # 同一張單所有入列路徑共用這個 job id，排隊中／執行中不會再入列
    assert calls[0]["job_id"] == f"vm_request:{request_id}"


def test_submit_course_provision_passes_no_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """入列不需要併發上限：不查設定，也不把 concurrency 傳給 submit_provision。"""
    calls: list[tuple[Any, dict[str, Any]]] = []
    monkeypatch.setattr(
        provision_pool,
        "submit_provision",
        lambda session, **kw: calls.append((session, kw)),
    )
    session = object()
    request_id, user_id = uuid.uuid4(), uuid.uuid4()

    vm_request_service.submit_course_provision(
        session,  # type: ignore[arg-type]
        request_id=request_id,
        user_id=user_id,
    )

    assert calls == [(session, {"request_id": request_id, "user_id": user_id})]


async def test_provision_vm_request_ignores_legacy_concurrency_in_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """舊版入列的 payload 帶 concurrency 時，handler 不解析它直接忽略。

    舊值即使不是數字也不該讓任務失敗；併發上限由 run_provision_job
    每次執行重讀 GovernanceConfig。
    """
    seen: list[uuid.UUID] = []

    async def fake_run(request_id: uuid.UUID) -> dict[str, Any]:
        seen.append(request_id)
        return {"request_id": str(request_id), "started": True}

    monkeypatch.setattr(provision_pool, "run_provision_job", fake_run)
    request_id = uuid.uuid4()

    result = await vm_tasks.provision_vm_request(
        uuid.uuid4(),
        {"request_id": str(request_id), "concurrency": "not-a-number"},
    )

    assert result == {"request_id": str(request_id), "started": True}
    assert seen == [request_id]


# ─── worker 端：名額、結果 ────────────────────────────────────────────────────


async def test_worker_runs_when_slot_available(
    monkeypatch: pytest.MonkeyPatch, _stub_concurrency_and_defer: None
) -> None:
    seen: list[int] = []

    async def fake_execute(_request_id: uuid.UUID) -> bool:
        seen.append(provision_pool.in_flight_count())
        return True

    monkeypatch.setattr(provision_pool, "_execute_provision", fake_execute)
    monkeypatch.setattr(provision_pool, "_provisioning_failure", lambda _rid: None)

    result = await provision_pool.run_provision_job(uuid.uuid4())

    assert result["started"] is True
    assert seen == [1]  # 執行期間計數 +1
    assert provision_pool.in_flight_count() == 0  # 結束後歸還


async def test_worker_defers_with_retry_when_full(monkeypatch: pytest.MonkeyPatch) -> None:
    """名額滿時不佔 slot 等待，改丟 Retry 讓 arq 稍後重排。"""
    monkeypatch.setattr(provision_pool, "_current_provision_concurrency", lambda: 1)
    gate = asyncio.Event()
    started = asyncio.Event()

    async def slow_execute(_request_id: uuid.UUID) -> bool:
        started.set()
        await gate.wait()
        return True

    monkeypatch.setattr(provision_pool, "_execute_provision", slow_execute)
    monkeypatch.setattr(provision_pool, "_provisioning_failure", lambda _rid: None)

    running = asyncio.create_task(
        provision_pool.run_provision_job(uuid.uuid4())
    )
    await started.wait()

    with pytest.raises(Retry) as excinfo:
        await provision_pool.run_provision_job(uuid.uuid4())
    assert excinfo.value.defer_score == provision_pool.PROVISION_RETRY_DEFER_SECONDS * 1000
    assert provision_pool.in_flight_count() == 1  # 被擋下的那個沒有佔名額

    gate.set()
    _ = await running
    assert provision_pool.in_flight_count() == 0


async def test_worker_releases_slot_when_execute_raises(
    monkeypatch: pytest.MonkeyPatch, _stub_concurrency_and_defer: None
) -> None:
    async def boom(_request_id: uuid.UUID) -> bool:
        raise RuntimeError("pve down")

    monkeypatch.setattr(provision_pool, "_execute_provision", boom)

    with pytest.raises(RuntimeError, match="pve down"):
        await provision_pool.run_provision_job(uuid.uuid4())
    assert provision_pool.in_flight_count() == 0


async def test_worker_raises_when_request_ends_failed(
    monkeypatch: pytest.MonkeyPatch, _stub_concurrency_and_defer: None
) -> None:
    async def fake_execute(_request_id: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr(provision_pool, "_execute_provision", fake_execute)
    monkeypatch.setattr(
        provision_pool, "_provisioning_failure", lambda _rid: "clone exploded"
    )

    with pytest.raises(RuntimeError, match="clone exploded"):
        await provision_pool.run_provision_job(uuid.uuid4())


def test_provisioning_failure_reads_request_state(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.repositories import vm_request as vm_request_repo

    failed = SimpleNamespace(
        vmid=None,
        provisioning_status=VMProvisioningStatus.failed,
        provisioning_error="no space left",
    )
    monkeypatch.setattr(
        vm_request_repo, "get_vm_request_by_id", lambda **_kw: failed
    )

    class _Session:
        def __init__(self, _engine: Any) -> None:
            """測試替身。"""

        def __enter__(self) -> _Session:
            return self

        def __exit__(self, *_exc: Any) -> None:
            """測試替身。"""

    monkeypatch.setattr(provision_pool, "Session", _Session)

    assert provision_pool._provisioning_failure(uuid.uuid4()) == "no space left"

    failed.provisioning_status = VMProvisioningStatus.completed
    failed.vmid = 150
    assert provision_pool._provisioning_failure(uuid.uuid4()) is None


def test_provision_task_retry_budget_covers_long_waits() -> None:
    # 每次重排算一次 try；上限要遠大於大班級開機時可能的等待輪數
    assert (
        provision_pool.PROVISION_MAX_TRIES * provision_pool.PROVISION_RETRY_DEFER_SECONDS
        >= 24 * 3600
    )


async def test_worker_uses_fresh_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管理員調低上限後，排隊中的單不能用入列時的舊值搶到名額。"""
    monkeypatch.setattr(provision_pool, "_current_provision_concurrency", lambda: 1)
    gate = asyncio.Event()
    started = asyncio.Event()

    async def slow_execute(_request_id: uuid.UUID) -> bool:
        started.set()
        await gate.wait()
        return True

    monkeypatch.setattr(provision_pool, "_execute_provision", slow_execute)
    monkeypatch.setattr(provision_pool, "_provisioning_failure", lambda _rid: None)

    running = asyncio.create_task(
        provision_pool.run_provision_job(uuid.uuid4())
    )
    await started.wait()

    with pytest.raises(Retry):
        await provision_pool.run_provision_job(uuid.uuid4())

    gate.set()
    _ = await running
    assert provision_pool.in_flight_count() == 0


async def test_worker_proceeds_when_fresh_limit_allows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目前上限是 2 時，已佔一格仍可再跑一格。"""
    monkeypatch.setattr(provision_pool, "_current_provision_concurrency", lambda: 2)
    gate = asyncio.Event()
    started = asyncio.Event()
    calls = 0

    async def slow_execute(_request_id: uuid.UUID) -> bool:
        nonlocal calls
        calls += 1
        # 只讓第一個呼叫卡在 gate 佔住一格；第二個呼叫要能直接跑完，
        # 否則它也等 gate，而 gate.set() 又要等它回傳，會永遠等下去。
        # 正式程式上限 2 本來就允許併發兩格，_execute_provision 是真的
        # 非同步函式，不會像這個假函式一樣等同一個事件。
        if calls == 1:
            started.set()
            await gate.wait()
        return True

    monkeypatch.setattr(provision_pool, "_execute_provision", slow_execute)
    monkeypatch.setattr(provision_pool, "_provisioning_failure", lambda _rid: None)

    running = asyncio.create_task(
        provision_pool.run_provision_job(uuid.uuid4())
    )
    await started.wait()

    # wait_for 讓回歸時快速失敗而不是卡住整套測試
    result = await asyncio.wait_for(
        provision_pool.run_provision_job(uuid.uuid4()), timeout=10
    )
    assert result["started"] is True

    gate.set()
    _ = await running


async def test_worker_defers_when_still_running_without_vmid(
    monkeypatch: pytest.MonkeyPatch, _stub_concurrency_and_defer: None
) -> None:
    """重跑時上一輪還沒寫回 vmid：不能當成功，要 Retry 延後到 stale 點。"""
    async def fake_execute(_request_id: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr(provision_pool, "_execute_provision", fake_execute)
    monkeypatch.setattr(provision_pool, "_provisioning_failure", lambda _rid: None)
    monkeypatch.setattr(provision_pool, "_pending_provision_defer", lambda _rid: 1200)

    with pytest.raises(Retry) as excinfo:
        await provision_pool.run_provision_job(uuid.uuid4())
    assert excinfo.value.defer_score == 1200 * 1000
    assert provision_pool.in_flight_count() == 0


async def test_worker_returns_started_false_when_not_pending(
    monkeypatch: pytest.MonkeyPatch, _stub_concurrency_and_defer: None
) -> None:
    """started=False 但申請單已不是 running（例如已核准外狀態）時照舊回傳。"""
    async def fake_execute(_request_id: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr(provision_pool, "_execute_provision", fake_execute)
    monkeypatch.setattr(provision_pool, "_provisioning_failure", lambda _rid: None)
    monkeypatch.setattr(provision_pool, "_pending_provision_defer", lambda _rid: None)

    result = await provision_pool.run_provision_job(uuid.uuid4())
    assert result["started"] is False


def test_current_provision_concurrency_reads_governance_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.repositories import governance as governance_repo

    class _Session:
        def __init__(self, _engine: Any) -> None:
            """測試替身。"""

        def __enter__(self) -> _Session:
            return self

        def __exit__(self, *_exc: Any) -> None:
            """測試替身。"""

    monkeypatch.setattr(provision_pool, "Session", _Session)
    monkeypatch.setattr(
        governance_repo,
        "get_governance_config",
        lambda **_kw: SimpleNamespace(provision_max_concurrency=3),
    )
    assert provision_pool._current_provision_concurrency() == 3

    # 設定值不合法時至少留一格，不可把所有 clone 擋死
    monkeypatch.setattr(
        governance_repo,
        "get_governance_config",
        lambda **_kw: SimpleNamespace(provision_max_concurrency=0),
    )
    assert provision_pool._current_provision_concurrency() == 1


def _stub_pending_request(monkeypatch: pytest.MonkeyPatch, request: Any) -> None:
    from app.repositories import vm_request as vm_request_repo

    class _Session:
        def __init__(self, _engine: Any) -> None:
            """測試替身。"""

        def __enter__(self) -> _Session:
            return self

        def __exit__(self, *_exc: Any) -> None:
            """測試替身。"""

    monkeypatch.setattr(
        vm_request_repo, "get_vm_request_by_id", lambda **_kw: request
    )
    monkeypatch.setattr(provision_pool, "Session", _Session)


def test_pending_provision_defer_waits_until_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    _stub_pending_request(
        monkeypatch,
        SimpleNamespace(
            status=VMRequestStatus.approved,
            provisioning_status=VMProvisioningStatus.running,
            vmid=None,
            provisioning_started_at=datetime.now(UTC) - timedelta(minutes=10),
        ),
    )
    defer = provision_pool._pending_provision_defer(uuid.uuid4())
    assert defer is not None
    assert 1190 <= defer <= 1210  # 30 分鐘 stale 點減去已過的 10 分鐘


def test_pending_provision_defer_short_when_already_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    _stub_pending_request(
        monkeypatch,
        SimpleNamespace(
            status=VMRequestStatus.approved,
            provisioning_status=VMProvisioningStatus.running,
            vmid=None,
            provisioning_started_at=datetime.now(UTC) - timedelta(minutes=40),
        ),
    )
    assert (
        provision_pool._pending_provision_defer(uuid.uuid4())
        == provision_pool.PROVISION_RETRY_DEFER_SECONDS
    )


def test_pending_provision_defer_none_when_not_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC, datetime

    # 已有 vmid：建好了，不用再跑
    _stub_pending_request(
        monkeypatch,
        SimpleNamespace(
            status=VMRequestStatus.approved,
            provisioning_status=VMProvisioningStatus.running,
            vmid=150,
            provisioning_started_at=datetime.now(UTC),
        ),
    )
    assert provision_pool._pending_provision_defer(uuid.uuid4()) is None

    # 不是 running：這次執行已處理完或失敗，不重排
    _stub_pending_request(
        monkeypatch,
        SimpleNamespace(
            status=VMRequestStatus.approved,
            provisioning_status=VMProvisioningStatus.completed,
            vmid=None,
            provisioning_started_at=datetime.now(UTC),
        ),
    )
    assert provision_pool._pending_provision_defer(uuid.uuid4()) is None

    # 查無此單：不重排
    _stub_pending_request(monkeypatch, None)
    assert provision_pool._pending_provision_defer(uuid.uuid4()) is None


def test_pending_provision_defer_short_when_no_start_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_pending_request(
        monkeypatch,
        SimpleNamespace(
            status=VMRequestStatus.approved,
            provisioning_status=VMProvisioningStatus.running,
            vmid=None,
            provisioning_started_at=None,
        ),
    )
    assert (
        provision_pool._pending_provision_defer(uuid.uuid4())
        == provision_pool.PROVISION_RETRY_DEFER_SECONDS
    )


@pytest.mark.parametrize(
    "status", [VMRequestStatus.expired, VMRequestStatus.cancelled]
)
def test_pending_provision_defer_none_when_no_longer_approved(
    monkeypatch: pytest.MonkeyPatch, status: VMRequestStatus
) -> None:
    """申請單已過期或取消時，即使仍是 running 且無 vmid 也不重排，
    否則 job 會重排到 PROVISION_MAX_TRIES 次才被消耗。"""
    from datetime import UTC, datetime, timedelta

    _stub_pending_request(
        monkeypatch,
        SimpleNamespace(
            status=status,
            provisioning_status=VMProvisioningStatus.running,
            vmid=None,
            provisioning_started_at=datetime.now(UTC) - timedelta(minutes=45),
        ),
    )
    assert provision_pool._pending_provision_defer(uuid.uuid4()) is None


@pytest.mark.parametrize(
    "status", [VMRequestStatus.expired, VMRequestStatus.cancelled]
)
async def test_worker_returns_started_false_when_request_no_longer_approved(
    monkeypatch: pytest.MonkeyPatch, status: VMRequestStatus
) -> None:
    """_execute_provision 回 False 且申請單已非核准時，直接回 started=False，
    不拋 Retry（用真的 _pending_provision_defer 判斷，不換替身）。"""
    from datetime import UTC, datetime, timedelta

    _stub_pending_request(
        monkeypatch,
        SimpleNamespace(
            status=status,
            provisioning_status=VMProvisioningStatus.running,
            vmid=None,
            provisioning_started_at=datetime.now(UTC) - timedelta(minutes=45),
        ),
    )
    monkeypatch.setattr(provision_pool, "_current_provision_concurrency", lambda: 2)

    async def fake_execute(_request_id: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr(provision_pool, "_execute_provision", fake_execute)

    result = await provision_pool.run_provision_job(uuid.uuid4())
    assert result["started"] is False
    assert provision_pool.in_flight_count() == 0
