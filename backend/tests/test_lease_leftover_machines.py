# ruff: noqa: F811  (pytest fixtures 從另一個測試檔借來)
"""租約因例外結束時留下的回收紀錄，以及誰會來處理它。

* 租約層的保證：不管呼叫端有沒有、能不能清理，這次建出來的機器都有紀錄。
* 排程定期結清這些紀錄，不必等下一次有人建機。
* 還沒結清之前，申請單不能把那台機器認領走。
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack, nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from proxmoxer.core import ResourceException
from sqlalchemy import Engine
from sqlmodel import Session, col, select

from app.exceptions import PveTaskFailedError
from app.infrastructure.proxmox import operations
from app.models import IpAllocation, Resource, VMProvisioningStatus, VMRequest
from app.services.resource import deletion_service, quota_service, reset_service
from app.services.resource import operation_lease_service as leases
from app.services.scheduling import coordinator
from app.services.scheduling import support as scheduling_support
from tests.test_resource_operation_lease_recovery import (  # noqa: F401
    NODE,
    TEMPLATE,
    VMID,
    FakePve,
    _acquire,
    _clone,
    _elapse,
    _fences,
    _insert_lease,
    _ip_vmid,
    _Killed,
    _left_behind,
    _register,
    _reserve_ip,
    _row,
    _running_request,
    _settle,
    _user,
    empty_database,
    engine,
    pve,
)

pytestmark = pytest.mark.real_operation_lease

DAY = 24 * 3600


class _CreationError(Exception):
    pass


def _with_statement(engine: Engine, body: Callable[[], None]) -> None:
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            body()


def _exit_stack(engine: Engine, body: Callable[[], None]) -> None:
    """建機流程的寫法：租約在 finally 裡關，那時不會把例外傳給它。"""
    stack = ExitStack()
    with Session(engine) as session:
        try:
            stack.enter_context(leases.lease(session, VMID, "provision"))
            body()
        finally:
            stack.close()


HOLDERS = pytest.mark.parametrize("hold", [_with_statement, _exit_stack])


# ─── 租約層的保證 ──────────────────────────────────────────────────────────


@HOLDERS
@pytest.mark.parametrize("status", ["stopped", "running"])
def test_machine_is_on_record_when_an_exception_ends_the_lease(
    engine: Engine, pve: FakePve, hold: Callable[..., None], status: str
) -> None:
    """呼叫端什麼收尾都沒做：機器照樣找得回來，不管它開機了沒。"""
    _reserve_ip(engine)

    def fail_after_the_clone() -> None:
        _clone()
        pve.guests[VMID]["status"] = status
        raise _CreationError

    with pytest.raises(_CreationError):
        hold(engine, fail_after_the_clone)

    fences = _fences(engine)
    assert [fence["creates"]["name"] for fence in fences] == ["student-vm"]
    assert fences[0]["abandoned"] is True
    assert fences[0]["context_active"] is False
    row = _row(engine)
    assert row is not None
    assert row.expires_at.replace(tzinfo=UTC) <= datetime.now(UTC)

    for _round in range(4):
        if _row(engine) is not None:
            _elapse(engine, DAY)
        _settle(engine)
    assert VMID not in pve.guests
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


@HOLDERS
def test_confirmed_deletion_leaves_no_record(
    engine: Engine, pve: FakePve, hold: Callable[..., None]
) -> None:
    def fail_and_clean_up() -> None:
        _clone()
        operations.delete_resource(NODE, VMID, "qemu", purge=1)
        raise _CreationError

    with pytest.raises(_CreationError):
        hold(engine, fail_and_clean_up)
    assert _row(engine) is None


@HOLDERS
def test_deleting_the_first_attempt_does_not_cover_the_second(
    engine: Engine, pve: FakePve, hold: Callable[..., None]
) -> None:
    """清掉殘骸之後再建一次：先前那次刪除證明不了第二台也不在了。"""

    def fail_after_the_second_clone() -> None:
        _clone()
        operations.delete_resource(NODE, VMID, "qemu", purge=1)
        _clone()
        raise _CreationError

    with pytest.raises(_CreationError):
        hold(engine, fail_after_the_second_clone)
    assert len(_fences(engine)) == 1
    assert VMID in pve.guests


@HOLDERS
def test_operation_that_handled_its_own_error_leaves_no_record(
    engine: Engine, pve: FakePve, hold: Callable[..., None]
) -> None:
    def recover() -> None:
        _clone()
        try:
            raise _CreationError
        except _CreationError:
            pass

    hold(engine, recover)
    assert VMID in pve.guests
    assert _row(engine) is None


@HOLDERS
def test_lease_taken_while_handling_another_error_is_not_interrupted(
    engine: Engine, pve: FakePve, hold: Callable[..., None]
) -> None:
    """在別的 except 裡建機成功（換節點重來）：外面那個例外不是這次的失敗。"""
    try:
        raise _CreationError
    except _CreationError:
        hold(engine, _clone)
    assert VMID in pve.guests
    assert _row(engine) is None


def test_failed_creation_never_leads_to_the_removal_of_a_running_machine(
    engine: Engine, pve: FakePve
) -> None:
    """PVE 回報建立失敗的機器不會被開機；同名又開著的一定是別人弄的。"""
    _reserve_ip(engine)
    pve.hold.add("qmclone")

    def fail_leaving_the_machine() -> None:
        for upid, task in pve.tasks.items():
            if "exitstatus" not in task:
                task["effect"]()
                pve.finish(upid, "clone failed")

    def clone() -> None:
        with operations.task_poll_hook(fail_leaving_the_machine):
            _clone()

    with pytest.raises(PveTaskFailedError):
        _with_statement(engine, clone)
    assert [bool(fence.get("abandoned")) for fence in _fences(engine)] == [False]

    pve.guests[VMID]["status"] = "running"
    _elapse(engine, DAY)
    _settle(engine)
    assert pve.guests[VMID]["status"] == "running"
    assert pve.called("qmstop") == []
    assert _ip_vmid(engine) == VMID


def test_registered_machine_is_free_again_after_a_late_error(
    engine: Engine, pve: FakePve
) -> None:
    """登記完才出錯：機器是使用者的，不刪，下一個操作也不用等。"""
    with Session(engine) as session:
        user_id = _user(session).id

    def fail_after_registering() -> None:
        _clone()
        _register(engine, VMID, user_id)
        raise _CreationError

    with pytest.raises(_CreationError):
        _with_statement(engine, fail_after_registering)
    assert _acquire(engine) is True
    assert VMID in pve.guests


def test_operation_on_an_existing_machine_leaves_no_record(
    engine: Engine, pve: FakePve
) -> None:
    pve.add_guest(VMID, "student-vm")

    def fail_after_a_snapshot() -> None:
        operations.create_snapshot(NODE, VMID, "qemu", snapname="before")
        raise _CreationError

    with pytest.raises(_CreationError):
        _with_statement(engine, fail_after_a_snapshot)
    assert _row(engine) is None


# ─── PVE 的機器清單落後現況 ────────────────────────────────────────────────


def _clone_then_fail() -> None:
    _clone()
    raise _CreationError


@pytest.mark.parametrize("listed", [f"VM {VMID}", "previous-machine"])
def test_new_machine_is_recognized_before_pve_lists_its_name(
    engine: Engine, pve: FakePve, listed: str
) -> None:
    """剛複製完就失敗、馬上有人結清：清單上還是占位名稱，或同號前一台的名稱。"""
    _reserve_ip(engine)
    pve.listed_as[VMID] = {"name": listed}
    with pytest.raises(_CreationError):
        _with_statement(engine, _clone_then_fail)

    _settle(engine)
    assert VMID not in pve.guests
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_running_machine_is_stopped_first_even_if_listed_as_stopped(
    engine: Engine, pve: FakePve
) -> None:
    def fail_after_power_on() -> None:
        _clone()
        operations.control(NODE, VMID, "qemu", "start")
        raise _CreationError

    pve.listed_as[VMID] = {"status": "stopped"}
    with pytest.raises(_CreationError):
        _with_statement(engine, fail_after_power_on)
    _settle(engine)
    assert pve.called("qmstop") == [VMID]
    assert pve.guests[VMID]["status"] == "stopped"


def test_machine_is_not_deleted_for_the_name_of_its_predecessor(
    engine: Engine, pve: FakePve
) -> None:
    """清單還列著我們那台的名稱，號碼其實已經是別人剛建的機器。"""
    _left_behind(engine, pve, name="someone-elses")
    pve.listed_as[VMID] = {"name": "student-vm"}
    _settle(engine)
    assert VMID in pve.guests
    assert pve.called("destroy") == []


def test_record_is_kept_while_the_node_does_not_answer(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """清單答得出來、節點答不出來：名稱沒有確認過，不能照清單上的判斷。"""

    def no_route(*_args: object, **_kwargs: object) -> None:
        raise ResourceException(595, "No route to host", "")

    _reserve_ip(engine)
    _left_behind(engine, pve)
    pve.listed_as[VMID] = {"name": f"VM {VMID}"}
    with monkeypatch.context() as offline:
        offline.setattr(operations, "get_config", no_route)
        _settle(engine)
    assert _fences(engine)
    assert _ip_vmid(engine) == VMID

    _settle(engine)
    assert VMID not in pve.guests


# ─── PVE 沒收乾淨的空殼 ────────────────────────────────────────────────────


def _left_a_remnant(engine: Engine, pve: FakePve, lock: str) -> None:
    """只剩上著鎖、沒有名稱的設定檔；PVE 的清單用占位名稱代替。"""
    _reserve_ip(engine)
    _left_behind(engine, pve, name=f"VM {VMID}")
    pve.guests[VMID]["config"] = {"lock": lock}


@pytest.mark.parametrize("lock", ["clone", "create", "destroyed"])
def test_remnant_keeps_its_record_until_somebody_removes_it(
    engine: Engine, pve: FakePve, lock: str
) -> None:
    """看不出是誰的就不刪，但也不能丟掉紀錄：那樣 IP 就再也沒有人放。"""
    _left_a_remnant(engine, pve, lock)
    for _round in range(3):
        _elapse(engine, DAY)
        _settle(engine)
    assert VMID in pve.guests
    assert pve.called("destroy") == []
    assert _ip_vmid(engine) == VMID

    del pve.guests[VMID]
    _settle(engine)
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_remnant_that_turns_out_to_be_somebody_elses_is_left_alone(
    engine: Engine, pve: FakePve
) -> None:
    """別人正在用同一個號碼建機器，建完就有名稱了。"""
    _left_a_remnant(engine, pve, "clone")
    _settle(engine)
    assert _fences(engine)

    pve.guests[VMID].update(name="someone-elses", config={"name": "someone-elses"})
    _settle(engine)
    assert VMID in pve.guests
    assert pve.called("destroy") == []
    assert _row(engine) is None


def test_machine_without_a_name_is_not_a_remnant(engine: Engine, pve: FakePve) -> None:
    """在 PVE 上手動建的機器可以沒有名稱；沒有鎖就是一台建好的機器。"""
    _left_a_remnant(engine, pve, "clone")
    del pve.guests[VMID]["config"]["lock"]
    _settle(engine)
    assert VMID in pve.guests
    assert pve.called("destroy") == []
    assert _row(engine) is None


# ─── 排程定期結清 ──────────────────────────────────────────────────────────


@pytest.fixture
def scheduler_clock(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    clock = SimpleNamespace(now=50.0)
    monkeypatch.setattr(
        deletion_service.peer_rule_cleanup, "settle_released_ips", lambda _s: None
    )
    monkeypatch.setattr(coordinator, "engine", engine)
    monkeypatch.setattr(coordinator, "_next_lease_settle_at", 0.0)
    monkeypatch.setattr(
        coordinator, "time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    return clock


def test_scheduler_settles_leftovers_without_waiting_for_the_next_creation(
    engine: Engine, pve: FakePve, scheduler_clock: SimpleNamespace
) -> None:
    _reserve_ip(engine)
    _left_behind(engine, pve)
    coordinator.process_pending_deletions_task()
    assert VMID not in pve.guests

    # 每分鐘一輪，不必每一輪都問 PVE
    scheduler_clock.now += 240
    coordinator.process_pending_deletions_task()
    assert _ip_vmid(engine) == VMID

    scheduler_clock.now += 60
    coordinator.process_pending_deletions_task()
    assert _ip_vmid(engine) is None
    assert _row(engine) is None


def test_scheduler_settles_leftovers_even_when_the_deletion_queue_is_broken(
    engine: Engine,
    pve: FakePve,
    scheduler_clock: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_session: Session) -> None:
        raise RuntimeError("queue is broken")

    monkeypatch.setattr(deletion_service, "process_pending_deletions", broken)
    _left_behind(engine, pve)
    assert coordinator.process_pending_deletions_task() == 0
    assert VMID not in pve.guests


def test_scheduler_does_not_ask_pve_when_nothing_was_left(
    engine: Engine,
    pve: FakePve,
    scheduler_clock: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected(*_args: object) -> None:
        raise AssertionError("asked PVE")

    # 正在建的機器：租約有效，不是殘留
    _insert_lease(engine, [], expired_for=-600)
    monkeypatch.setattr(operations, "get_proxmox_api", unexpected)
    monkeypatch.setattr(operations, "get_proxmox_api_for_node", unexpected)
    coordinator.process_pending_deletions_task()
    assert _row(engine) is not None


# ─── 認領 ──────────────────────────────────────────────────────────────────


@pytest.fixture
def adoptable(
    engine: Engine, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], int | None]:
    """申請單現在認領得到哪一台；其他條件（同名、同型別、沒主人）都符合。

    佈建中的申請單 plan 成功時已配過 IP，認領才認得它是這張單的半成品；
    沒有這筆配發的同名機器會被當成未登記的基礎設施機器擋下。
    """

    def list_all_resources(*, require_complete: bool = False) -> list[dict[str, Any]]:
        # 認領要看完整清單：部分連線列不出來時不可把沒列到的機器當成不存在
        assert require_complete is True
        return [dict(guest) for guest in pve.guests.values()]

    monkeypatch.setattr(
        scheduling_support.proxmox_service,
        "list_all_resources",
        list_all_resources,
    )
    _reserve_ip(engine)
    request_id = _running_request(engine)

    def find() -> int | None:
        with Session(engine) as session:
            request = session.get(VMRequest, request_id)
            assert request is not None
            found = scheduling_support.find_existing_resource_for_request(
                session=session, request=request
            )
        return None if found is None else int(found["vmid"])

    return find


def test_machine_waiting_for_removal_is_not_adopted(
    engine: Engine, pve: FakePve, adoptable: Callable[[], int | None]
) -> None:
    _left_behind(engine, pve)
    assert adoptable() is None


def test_machine_is_not_adopted_between_the_verdict_and_the_deletion(
    engine: Engine,
    pve: FakePve,
    adoptable: Callable[[], int | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """對帳已經判定沒人認領、還沒送出刪除：這時認領會留下指向空機器的資源列。"""
    found: list[int | None] = []
    submit = operations.submit_abandoned_guest_removal

    def adopt_first(*args: Any, **kwargs: Any) -> str:
        found.append(adoptable())
        return submit(*args, **kwargs)

    monkeypatch.setattr(operations, "submit_abandoned_guest_removal", adopt_first)
    _left_behind(engine, pve)
    _settle(engine)
    assert found == [None]
    assert VMID not in pve.guests


def test_machine_can_be_adopted_once_its_record_is_settled(
    engine: Engine, pve: FakePve, adoptable: Callable[[], int | None]
) -> None:
    """不是平台開的機器對帳不刪、只解除圍欄：之後申請單可以把它認回去。"""
    _left_behind(engine, pve, status="running")
    assert adoptable() is None
    _settle(engine)
    assert _row(engine) is None
    assert adoptable() == VMID


@pytest.mark.parametrize("settled_first", [True, False], ids=["settled", "unsettled"])
def test_interrupted_request_ends_up_with_exactly_one_machine(
    engine: Engine,
    pve: FakePve,
    monkeypatch: pytest.MonkeyPatch,
    settled_first: bool,
) -> None:
    """開機後、登記前被砍：排程另建一台，舊的那台和它的 IP 不留下。

    兩種順序都要對：接手時舊的已經收掉，或舊的還在、之後才收掉。
    """
    request_id = _running_request(engine)
    vmids = iter([VMID, VMID + 1])
    killing = pytest.MonkeyPatch()

    def plan(*, session: Session, db_request: VMRequest) -> dict[str, Any]:
        vmid = next(vmids)
        session.add(IpAllocation(ip_address=f"10.0.0.{vmid}", purpose="vm", vmid=vmid))
        return {
            "vmid": vmid,
            "resource_type": "qemu",
            "hostname": db_request.hostname,
            "placement_strategy": "test",
        }

    def execute(plan: dict[str, Any]) -> tuple[int, str]:
        _clone(plan["vmid"])
        operations.control(NODE, plan["vmid"], "qemu", "start")
        if plan["vmid"] == VMID:
            # 測試裡的 finally 照樣會跑，讓它寫不到資料庫，留下和被砍時一樣的紀錄
            killing.setattr(leases, "_update_pending_for_vmid", lambda *_, **__: True)
            killing.setattr(leases, "release", lambda *_, **__: None)
            raise _Killed
        return plan["vmid"], NODE

    monkeypatch.setattr(coordinator, "engine", engine)
    monkeypatch.setattr(coordinator, "get_connection_id_for_node", lambda _node: None)
    monkeypatch.setattr(
        coordinator.proxmox_service,
        "vmid_allocation_lock",
        lambda db_engine: nullcontext(),
    )
    monkeypatch.setattr(
        scheduling_support.proxmox_service,
        "list_all_resources",
        lambda **_: [dict(guest) for guest in pve.guests.values()],
    )
    monkeypatch.setattr(coordinator.provisioning_service, "plan_provision", plan)
    monkeypatch.setattr(coordinator.provisioning_service, "execute_provision", execute)
    monkeypatch.setattr(quota_service, "check_quota_for_provision", lambda *_: None)
    monkeypatch.setattr(reset_service, "ensure_init_snapshot", lambda _vmid: None)

    with Session(engine) as session:
        request = session.get(VMRequest, request_id)
        assert request is not None
        try:
            with pytest.raises(_Killed):
                coordinator._provision_new_resource(session=session, request=request)
        finally:
            killing.undo()
    assert pve.guests[VMID]["status"] == "running"

    def settle() -> None:
        # 關機、刪除、確認機器不在了再放 IP，各一輪
        for _ in range(3):
            _elapse(engine, DAY)
            _settle(engine)

    with Session(engine) as session:
        request = session.get(VMRequest, request_id)
        assert request is not None and request.vmid is None
        assert request.provisioning_status == VMProvisioningStatus.running
        request.provisioning_started_at = datetime.now(UTC) - timedelta(minutes=31)
        session.add(request)
        session.commit()
        if settled_first:
            settle()
        built = coordinator._adopt_or_provision_due_request(
            session=session, request=request
        )
    assert built is not None and built[0] == VMID + 1
    if not settled_first:
        assert pve.guests[VMID]["status"] == "running"
        settle()

    assert set(pve.guests) == {TEMPLATE, VMID + 1}
    assert pve.guests[VMID + 1]["status"] == "running"
    with Session(engine) as session:
        in_use = select(IpAllocation.vmid).where(col(IpAllocation.vmid).is_not(None))
        assert session.exec(in_use).all() == [VMID + 1]
        assert session.exec(select(Resource.vmid)).all() == [VMID + 1]
        request = session.get(VMRequest, request_id)
        assert request is not None and request.vmid == VMID + 1
        assert request.provisioning_status == VMProvisioningStatus.completed


def test_machine_under_an_active_operation_is_not_adopted(
    engine: Engine, pve: FakePve, adoptable: Callable[[], int | None]
) -> None:
    pve.add_guest(VMID, "student-vm")
    assert adoptable() == VMID
    with Session(engine) as session:
        with leases.lease(session, VMID, "provision"):
            assert adoptable() is None
    assert adoptable() == VMID


def test_deletion_that_keeps_failing_keeps_the_machine_out_of_reach(
    engine: Engine, pve: FakePve, adoptable: Callable[[], int | None]
) -> None:
    pve.fail_with["destroy"] = ResourceException(500, "error", "storage is busy")
    _left_behind(engine, pve)
    _settle(engine)
    assert VMID in pve.guests
    assert adoptable() is None
