"""替申請單建機時，最後一個 vGPU 名額要掛得上去，也不能搶走別人的。

正在建的那張申請已核准、還沒記下 VMID，會出現在「還沒建機的申請」裡；名額檢查
又把它要的卡當成這次要掛的。不排除自己就會算兩次，最後一個名額永遠建不出來。

``free_slots_by_node``、申請單的查詢、顯卡調整的預留與用量掃描都是真的；只換掉
PVE（``tests/utils/pve_gpu``）與建機的其他步驟，資料庫是記憶體 SQLite。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.core.i18n import t
from app.exceptions import ProxmoxError
from app.models import (
    IpAllocation,
    ResourceOperationLease,
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
    SubnetConfig,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.repositories import resource as resource_repo
from app.repositories import vm_request as vm_request_repo
from app.services.network import ip_management_service
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service
from app.services.proxmox import provisioning_service as svc
from app.services.proxmox.gpu_assignment_service import GpuSpec
from app.services.template import clone_service
from tests.utils.pve_gpu import FakeConnection, FakePciMappings, install_connections

NOW = datetime(2026, 12, 20, 1, 0, tzinfo=UTC)
PROFILE = "nvidia-1443"
VMID = 900
# 「已無可用額度」的訊息，去掉後面的張數；讀不到 PVE 之類的錯誤不算
NO_SLOT = re.escape(
    t(
        "provisioning.gpu_no_available_quota", mapping_id="h200", used=0, capacity=0
    ).partition("(")[0]
)


def _h200_node(*, max_instances: int, vfs: int = 4) -> FakeConnection:
    """a1 上一張 H200：``vfs`` 個 VF，規格最多建 ``max_instances`` 台。"""
    paths = [f"0000:15:00.{index}" for index in range(vfs)]
    return FakeConnection(
        id=1,
        is_default=True,
        nodes=("a1",),
        mappings=FakePciMappings(
            [
                {
                    "id": "h200",
                    "description": "NVIDIA H200 NVL",
                    "map": [
                        f"id=10de:233b,iommugroup=7,node=a1,path={path}"
                        for path in paths
                    ],
                }
            ]
        ),
        mdev={
            ("a1", path): [
                {
                    "type": PROFILE,
                    "name": "NVIDIA H200-70C",
                    "description": (
                        f"class=Compute\nmax-instances={max_instances}\n"
                        "framebuffer-size=71680MiB"
                    ),
                    "available": 1,
                }
            ]
            for path in paths
        },
        vms={VMID: ("a1", {"machine": "q35"})},
    )


@pytest.fixture()
def session(monkeypatch: pytest.MonkeyPatch) -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(gas, "engine", engine)
    with Session(engine) as s:
        yield s


@pytest.fixture(autouse=True)
def pm(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock = MagicMock()
    mock.get_config.return_value = {"machine": "q35"}
    mock.get_status.return_value = {"status": "stopped"}
    mock.find_vm_template.return_value = {"node": "a1", "vmid": 9000}
    monkeypatch.setattr(svc, "proxmox_service", mock)
    monkeypatch.setattr(svc, "_utc_now", lambda: NOW)
    return mock


def _request(
    session: Session,
    *,
    starts: timedelta = timedelta(minutes=-1),
    ends: timedelta | None = timedelta(hours=4),
    profile: str | None = PROFILE,
    **fields: Any,
) -> VMRequest:
    """已核准、輪到或還沒輪到建機的申請。"""
    request = VMRequest(
        user_id=uuid.uuid4(),
        reason="deep learning course",
        resource_type="vm",
        hostname="gpu-vm",
        username="student",
        template_id=9000,
        disk_size=40,
        gpu_mapping_id="h200",
        gpu_mdev_profile=profile,
        status=VMRequestStatus.approved,
        provisioning_status=VMProvisioningStatus.running,
        assigned_node="a1",
        start_at=NOW + starts,
        end_at=None if ends is None else NOW + ends,
        created_at=NOW - timedelta(days=1),
        **fields,
    )
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


def _hostpci_for(request: VMRequest) -> str:
    """和 ``execute_provision`` 一樣的呼叫。"""
    return svc.build_gpu_hostpci_for_vm(
        "a1",
        VMID,
        "h200",
        request.gpu_mdev_profile,
        vm_request_id=request.id,
        occupied_until=request.end_at,
    )


# ---------------------------------------------------------------- 自己那張申請


@pytest.mark.parametrize("profile", [PROFILE, None], ids=["explicit", "auto"])
@pytest.mark.parametrize(
    ("max_instances", "vfs"), [(1, 4), (4, 1)], ids=["by-profile", "by-vf"]
)
def test_request_gets_the_only_free_slot(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    profile: str | None,
    max_instances: int,
    vfs: int,
) -> None:
    install_connections(monkeypatch, _h200_node(max_instances=max_instances, vfs=vfs))
    request = _request(session, profile=profile)

    assert _hostpci_for(request) == f"mapping=h200,mdev={PROFILE},pcie=1"


def test_slot_promised_to_a_request_is_not_given_to_others(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """排除的只有自己：別人的申請、沒有申請單的克隆都還是看得到這個預約。"""
    install_connections(monkeypatch, _h200_node(max_instances=1))
    first = _request(session)
    second = _request(session)

    for request in (first, second):
        with pytest.raises(ProxmoxError, match=NO_SLOT):
            _hostpci_for(request)
    # 直接建立與範本克隆不帶申請單
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        svc.build_gpu_hostpci_for_vm("a1", VMID, "h200", PROFILE)


def test_both_requests_fit_when_there_are_two_slots(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    install_connections(monkeypatch, _h200_node(max_instances=2))
    for request in (_request(session), _request(session)):
        assert PROFILE in _hostpci_for(request)


def test_used_up_card_is_still_refused(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """名額真的被 PVE 上的機器用掉時，排除自己不會變成放行。"""
    node = _h200_node(max_instances=1)
    node.vms[100] = ("a1", {"hostpci0": f"mapping=h200,mdev={PROFILE}"})
    install_connections(monkeypatch, node)

    with pytest.raises(ProxmoxError, match=NO_SLOT):
        _hostpci_for(_request(session))


# ---------------------------------------------------------------- 佔用時段


def test_only_requests_overlapping_the_real_window_compete(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    install_connections(monkeypatch, _h200_node(max_instances=1))
    mine = _request(session, ends=timedelta(hours=4))
    # 我的結束之後才開始的預約不衝突
    later = _request(session, starts=timedelta(hours=4), ends=timedelta(hours=8))
    assert PROFILE in _hostpci_for(mine)

    # 我的時段內就開始的會衝突
    later.start_at = NOW + timedelta(hours=3)
    session.add(later)
    session.commit()
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        _hostpci_for(mine)


def test_open_ended_request_competes_with_every_later_reservation(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    install_connections(monkeypatch, _h200_node(max_instances=1))
    mine = _request(session, ends=None)
    assert PROFILE in _hostpci_for(mine)

    _request(session, starts=timedelta(days=300), ends=timedelta(days=301))
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        _hostpci_for(mine)


@pytest.mark.parametrize(
    ("occupied_until", "days"),
    [
        (None, 3650),
        (NOW - timedelta(minutes=1), 3650),
        (NOW + timedelta(days=2), 2),
        # SQLite 與舊資料可能是 naive，視為 UTC
        ((NOW + timedelta(days=2)).replace(tzinfo=None), 2),
    ],
    ids=["open-ended", "already-over", "aware", "naive"],
)
def test_occupancy_window_starts_now(
    occupied_until: datetime | None, days: int
) -> None:
    assert svc._gpu_occupancy_window(occupied_until) == (
        NOW,
        NOW + timedelta(days=days),
    )


# ---------------------------------------------------------------- 兩種申請的 id


def test_spec_change_and_vm_request_exclusions_do_not_mix(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """``exclude_request_id`` 只排除顯卡調整，``exclude_vm_request_id`` 只排除新機申請。"""
    node = _h200_node(max_instances=2)
    node.vms[150] = ("a1", {"machine": "q35"})
    install_connections(monkeypatch, node)
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                150: {"vmid": 150, "node": "a1", "type": "qemu"}
            }
        ),
    )
    request = _request(session)
    change = SpecChangeRequest(
        vmid=150,
        resource_vmid=150,
        user_id=uuid.uuid4(),
        change_type=SpecChangeType.gpu,
        reason="Need a GPU for the deep learning course",
        status=SpecChangeRequestStatus.approved,
        created_at=NOW,
    )
    change.gpus = [
        SpecChangeRequestGpu(
            request_id=change.id,
            side=SpecChangeGpuSide.requested.value,
            position=0,
            mapping_id="h200",
            mdev_profile=PROFILE,
        )
    ]
    session.add(change)
    session.commit()

    def left(**excluded: uuid.UUID) -> int:
        """兩個名額扣掉新機申請、顯卡調整與這一張。"""
        return _left_for_one_more(session, **excluded)

    assert left() == -1
    assert left(exclude_vm_request_id=request.id) == 0
    assert left(exclude_request_id=change.id) == 0
    assert left(exclude_vm_request_id=request.id, exclude_request_id=change.id) == 1
    # 帶錯位置的 id 不會排除到任何東西
    assert left(exclude_vm_request_id=change.id, exclude_request_id=request.id) == -1

    # 建機檢查只排除自己那張申請，已答應給顯卡調整的名額仍然算
    assert PROFILE in _hostpci_for(request)
    _request(session)
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        _hostpci_for(request)


# ---------------------------------------------------------------- 整條建機流程


@pytest.fixture()
def build(monkeypatch: pytest.MonkeyPatch, pm: MagicMock):
    """``plan_provision`` → ``execute_provision``，和排程的 coordinator 同樣的順序；
    IP 是真的配發。建完還沒記下 VMID，那一步見 ``_record``。"""
    monkeypatch.setattr(svc, "firewall_service", MagicMock())
    monkeypatch.setattr(svc, "guest_ssh_login", MagicMock())
    monkeypatch.setattr(svc, "generate_ed25519_keypair", lambda: ("PRIVATE", "ssh-x"))
    monkeypatch.setattr(svc, "_resolve_managed_storage", lambda **_kw: "local-lvm")
    monkeypatch.setattr(svc, "_resize_clone_disk_if_needed", lambda *_a: None)
    monkeypatch.setattr(clone_service, "clone_with_fallback", lambda **_kw: None)
    monkeypatch.setattr(
        svc,
        "get_proxmox_settings_for_node",
        lambda _node: SimpleNamespace(pool_name="skylab"),
    )
    monkeypatch.setattr(
        svc,
        "vm_request_placement_service",
        SimpleNamespace(
            _to_placement_request=lambda _request: object(),
            DEFAULT_PLACEMENT_STRATEGY="priority_dominant_share",
        ),
    )
    monkeypatch.setattr(
        svc,
        "_select_request_placement",
        lambda **_kw: SimpleNamespace(
            node="a1", strategy="balanced", plan=SimpleNamespace(feasible=True)
        ),
    )

    def run(session: Session, request: VMRequest, *, vmid: int) -> str:
        monkeypatch.setattr(svc, "allocate_free_vmid", lambda _session: vmid)
        if session.get(SubnetConfig, 1) is None:
            session.add(
                SubnetConfig(
                    cidr="10.0.0.0/24",
                    gateway="10.0.0.1",
                    bridge_name="vmbr1",
                    gateway_vm_ip="10.0.0.2",
                )
            )
        plan = svc.plan_provision(session=session, db_request=request)
        session.commit()
        assert svc.execute_provision(plan) == (vmid, "a1")
        return pm.update_config.call_args.kwargs["hostpci0"]

    return run


@pytest.fixture()
def pve(monkeypatch: pytest.MonkeyPatch, build, pm: MagicMock):
    """讓建機的 clone 與寫設定真的落到 PVE 替身上。剛建好的機器節點還沒回報，清單上
    沒有名稱與狀態。"""

    def install(connection: FakeConnection) -> FakeConnection:
        connection.vms.clear()
        install_connections(monkeypatch, connection)

        def clone(*, node: str, new_vmid: int, hostname: str, **_kw: Any) -> None:
            connection.vms[new_vmid] = (node, {"name": hostname, "machine": "q35"})
            connection.unreported.add(new_vmid)

        def update_config(node: str, vmid: int, _type: str, **config: Any) -> None:
            assert connection.vms[vmid][0] == node
            connection.vms[vmid][1].update(config)

        monkeypatch.setattr(clone_service, "clone_with_fallback", clone)
        pm.update_config.side_effect = update_config
        return connection

    return install


def _record(session: Session, request: VMRequest, vmid: int) -> None:
    """機器建好之後寫回結果，和 coordinator 的 phase 3 同一組寫入、同一個交易。"""
    resource_repo.create_resource(
        session=session,
        vmid=vmid,
        user_id=request.user_id,
        environment_type="Custom",
        request_id=request.id,
        commit=False,
    )
    assert ip_management_service.link_ip_to_resource(session, vmid)
    vm_request_repo.update_vm_request_provisioning(
        session=session,
        db_request=request,
        vmid=vmid,
        assigned_node="a1",
        actual_node="a1",
        provisioning_status=VMProvisioningStatus.completed,
    )


def _left_for_one_more(session: Session, **options: Any) -> int:
    """再掛一張 ``PROFILE`` 之後的餘數，負的是放不下。沒有申請單的呼叫端看到的數字。"""
    return gas.free_slots_by_node(
        "h200",
        session=session,
        node="a1",
        vmid=-1,
        window=(NOW, NOW + timedelta(hours=4)),
        requested=[GpuSpec("h200", PROFILE)],
        **options,
    )["a1"]


def test_plan_carries_the_request_and_its_end_to_the_gpu_check(
    monkeypatch: pytest.MonkeyPatch, session: Session, build
) -> None:
    install_connections(monkeypatch, _h200_node(max_instances=1))
    request = _request(session, ends=timedelta(hours=4))
    # 不重疊的預約：只有申請單的時段真的一路帶到名額檢查才不會被它擋下
    _request(session, starts=timedelta(hours=5), ends=timedelta(hours=9))

    assert build(session, request, vmid=VMID) == f"mapping=h200,mdev={PROFILE},pcie=1"


def _hostpci_of(connection: FakeConnection) -> dict[int, str]:
    return {
        vmid: config["hostpci0"]
        for vmid, (_node, config) in connection.vms.items()
        if "hostpci0" in config
    }


def test_recorded_build_is_seen_through_the_pve_usage(
    session: Session, build, pve
) -> None:
    """第一台記下 VMID 之後就不算「還沒建機」了；後面的要從 PVE 的用量看到它掛的
    卡，不能讀掛卡前的用量快取。"""
    connection = pve(_h200_node(max_instances=1))
    first = _request(session)
    build(session, first, vmid=VMID)
    _record(session, first, VMID)

    # 顯卡調整與申請表單直接讀快取
    assert _left_for_one_more(session) == -1
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        build(session, _request(session), vmid=VMID + 1)
    assert list(_hostpci_of(connection)) == [VMID]


def test_check_reads_the_usage_pve_has_now(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """範本克隆或別的行程掛上的卡不會清掉這個行程的快取，掛卡前的檢查要重新讀。"""
    connection = _h200_node(max_instances=1)
    install_connections(monkeypatch, connection)
    assert _left_for_one_more(session) == 0

    connection.vms[100] = ("a1", {"hostpci0": f"mapping=h200,mdev={PROFILE}"})
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        svc.build_gpu_hostpci_for_vm("a1", VMID, "h200", PROFILE)


def test_build_finished_by_another_process_during_the_check_is_seen(
    monkeypatch: pytest.MonkeyPatch, session: Session, pve
) -> None:
    """別的行程在讀完 mapping、還沒讀申請單時掛好卡並記下 VMID：申請單裡已經沒有它，
    這個行程剛存的用量裡也還沒有。用量要在讀完申請單之後重新掃描。"""
    connection = pve(_h200_node(max_instances=1))
    connection.vms[VMID] = ("a1", {"machine": "q35"})
    other = _request(session)
    mine = _request(session)
    session.add(IpAllocation(ip_address="10.0.0.50", purpose="vm", vmid=500))
    session.commit()
    read_requests = (
        gas.vm_request_repo.get_unprovisioned_gpu_requests_overlapping_window
    )
    finished = []

    def other_process_finishes_first(**kwargs: Any) -> list[VMRequest]:
        if not finished:
            finished.append(500)
            # 別的行程清的是它自己的快取
            connection.vms[500] = (
                "a1",
                {"name": "gpu-vm", "hostpci0": f"mapping=h200,mdev={PROFILE}"},
            )
            _record(session, other, 500)
        return read_requests(**kwargs)

    monkeypatch.setattr(
        gas.vm_request_repo,
        "get_unprovisioned_gpu_requests_overlapping_window",
        other_process_finishes_first,
    )
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        _hostpci_for(mine)
    assert finished == [500]


def test_scan_overtaken_by_an_attach_is_not_cached(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """掃描要好幾秒；中途才掛上的卡這次沒看到，不可把這份舊結果留給之後的人用。"""
    connection = _h200_node(max_instances=1)
    install_connections(monkeypatch, connection)
    scan_vms = gpu_service._scan_usage_map

    def overtaken() -> gpu_service.UsageScan:
        scan = scan_vms()
        connection.vms[100] = ("a1", {"hostpci0": f"mapping=h200,mdev={PROFILE}"})
        gpu_service.invalidate_caches()
        return scan

    monkeypatch.setattr(gpu_service, "_scan_usage_map", overtaken)
    assert gpu_service.usage_scan("a1").usage == {}
    monkeypatch.setattr(gpu_service, "_scan_usage_map", scan_vms)
    assert [item.vmid for item in gpu_service.usage_scan("a1").usage["h200"]] == [100]


# ---------------------------------------------------------------- 同時在建的別台


@pytest.mark.parametrize("profile", [PROFILE, None], ids=["explicit", "auto"])
def test_parallel_builds_fill_the_card(
    session: Session, build, pve, profile: str | None
) -> None:
    """worker 同時建好幾台，核准時名額剛好夠：前面的掛好卡、還沒記下 VMID 時，後面的
    就要算名額了。三張申請的主機名稱還都一樣。"""
    connection = pve(_h200_node(max_instances=3))
    requests = [_request(session, profile=profile) for _ in range(3)]

    for offset, request in enumerate(requests):
        build(session, request, vmid=VMID + offset)

    assert all(request.vmid is None for request in requests)
    assert _hostpci_of(connection) == {
        VMID + offset: f"mapping=h200,mdev={PROFILE},pcie=1" for offset in range(3)
    }


def test_attached_card_still_takes_its_own_slot(session: Session, build, pve) -> None:
    """只去掉重複的那一份：掛上的卡佔一個名額，還沒掛上的申請也還要預留。"""
    pve(_h200_node(max_instances=2))
    first = _request(session)
    build(session, first, vmid=VMID)
    assert _left_for_one_more(session) == 0

    second = _request(session)
    assert _left_for_one_more(session) == -1
    assert _left_for_one_more(session, exclude_vm_request_id=second.id) == 0

    # 再多一張同名的申請，就真的不夠了
    _request(session)
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        build(session, second, vmid=VMID + 1)


def test_only_slot_taken_by_a_build_in_progress_is_refused(
    session: Session, build, pve
) -> None:
    connection = pve(_h200_node(max_instances=1))
    build(session, _request(session), vmid=VMID)

    with pytest.raises(ProxmoxError, match=NO_SLOT):
        build(session, _request(session), vmid=VMID + 1)
    assert list(_hostpci_of(connection)) == [VMID]


SMALL_PROFILE = "nvidia-1442"


def _mixed_node() -> FakeConnection:
    """同一張 H200，140 GB 可以切成 70 GB 或 35 GB 兩種規格。"""
    connection = _h200_node(max_instances=2, vfs=8)
    for profiles in connection.mdev.values():
        profiles.append(
            {
                "type": SMALL_PROFILE,
                "name": "NVIDIA H200-35C",
                "description": (
                    "class=Compute\nmax-instances=4\nframebuffer-size=35840MiB"
                ),
                "available": 1,
            }
        )
    return connection


def test_card_memory_of_a_build_in_progress_is_not_free(
    session: Session, build, pve
) -> None:
    """用量只算開機中機器的顯存。在建的還沒開機，顯存也已經是它的。"""
    pve(_mixed_node())
    build(session, _request(session), vmid=VMID)
    small = _request(session, profile=SMALL_PROFILE)
    assert SMALL_PROFILE in build(session, small, vmid=VMID + 1)

    # 70 + 35 之後只剩 35 GB
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        build(session, _request(session), vmid=VMID + 2)


def test_builds_with_different_profiles_are_told_apart(
    session: Session, build, pve
) -> None:
    """沒指定規格的申請配得上任何規格的機器，不可把指定規格的那張要的那台先拿走。"""
    pve(_mixed_node())
    auto = _request(session, profile=None, starts=timedelta(minutes=-9))
    explicit = _request(session)
    build(session, explicit, vmid=VMID)
    # 自動挑最小的規格
    assert SMALL_PROFILE in build(session, auto, vmid=VMID + 1)

    # 70 + 35 之後剛好還放得下一張 35 GB 的
    small = _request(session, profile=SMALL_PROFILE)
    assert SMALL_PROFILE in build(session, small, vmid=VMID + 2)


# ---------------------------------------------------------------- 沒指定規格的申請

# H200 NVL 的 time-sliced 規格（取四種）：(類型, 名稱, 最多幾台, 顯存 MiB)
H200_CATALOG = (
    ("nvidia-1435", "NVIDIA H200-4C", 32, 4096),
    ("nvidia-1442", "NVIDIA H200-35C", 4, 35840),
    ("nvidia-1443", "NVIDIA H200-70C", 2, 71680),
    ("nvidia-1444", "NVIDIA H200-141C", 1, 144384),
)
SMALLEST, QUARTER, HALF, WHOLE = (item[0] for item in H200_CATALOG)


def _whole_card_node() -> FakeConnection:
    """a1 上一張空的 H200：32 個 VF，規格從 4 GB 到整張卡都有。"""
    connection = _h200_node(max_instances=2, vfs=32)
    _only_creatable(connection, SMALLEST, QUARTER, HALF, WHOLE)
    return connection


def _only_creatable(connection: FakeConnection, *mdev_types: str) -> None:
    """驅動只回報現在還建得出來的規格。"""
    for path in connection.mdev:
        connection.mdev[path] = [
            {
                "type": mdev_type,
                "name": name,
                "description": (
                    f"class=Compute\nmax-instances={max_instances}\n"
                    f"framebuffer-size={vram_mb}MiB"
                ),
                "available": 1,
            }
            for mdev_type, name, max_instances, vram_mb in H200_CATALOG
            if mdev_type in mdev_types
        ]


def test_auto_requests_do_not_block_each_other_on_an_empty_card(
    session: Session, build, pve
) -> None:
    """目錄裡最大的規格就是整張卡。拿它替沒指定規格的申請預留的話，兩張申請會互相
    擋住，整張卡空著也一台都建不出來。"""
    connection = pve(_whole_card_node())
    requests = [_request(session, profile=None) for _ in range(3)]

    for offset, request in enumerate(requests):
        build(session, request, vmid=VMID + offset)

    assert _hostpci_of(connection) == {
        VMID + offset: f"mapping=h200,mdev={SMALLEST},pcie=1" for offset in range(3)
    }


def test_later_auto_request_leaves_the_card_usable(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """兩小時後才開始、沒指定規格的申請，只佔它會拿到的那一份。"""
    install_connections(monkeypatch, _whole_card_node())
    _request(session, profile=None, starts=timedelta(hours=2), ends=timedelta(hours=9))
    mine = _request(session, profile=SMALLEST)

    assert SMALLEST in _hostpci_for(mine)
    # 直接建立與範本克隆沒有申請單，走同一個檢查
    assert HALF in svc.build_gpu_hostpci_for_vm("a1", VMID, "h200", HALF)


def test_auto_request_still_keeps_its_share_of_the_card(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """預留得比較少，不是不預留：要拿走整張卡的申請仍然會被擋下。"""
    install_connections(monkeypatch, _whole_card_node())
    whole = _request(session, profile=WHOLE)
    assert WHOLE in _hostpci_for(whole)

    _request(session, profile=None)
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        _hostpci_for(whole)


def test_auto_request_is_promised_a_profile_the_card_can_still_create(
    monkeypatch: pytest.MonkeyPatch, session: Session
) -> None:
    """卡上已經有 35 GB 的機器、驅動只再給 35 GB 的規格時，沒指定規格的申請拿到的也
    是 35 GB，要照這個大小預留，不是目錄裡最小的 4 GB。"""
    connection = _whole_card_node()
    install_connections(monkeypatch, connection)
    # 先讀過一次完整的規格清單：平台記得所有規格，之後才分得出哪些還建得出來
    gpu_service.get_gpu_mapping("h200", node="a1")
    connection.vms[100] = ("a1", {"hostpci0": f"mapping=h200,mdev={QUARTER}"})
    _only_creatable(connection, QUARTER)
    mine = _request(session, profile=QUARTER)

    _request(session, profile=None)
    _request(session, profile=None)
    # 已用 1 份、別人 2 份、自己 1 份，剛好四份
    assert QUARTER in _hostpci_for(mine)

    _request(session, profile=None)
    with pytest.raises(ProxmoxError, match=NO_SLOT):
        _hostpci_for(mine)


@pytest.mark.parametrize(
    ("owner", "counted_once"),
    [
        ("request-build", True),
        ("request-build-with-lease", True),
        ("made-by-hand", False),
        ("registered", False),
        ("in-recycle-bin", False),
        ("direct-create", False),
        ("other-name", False),
        ("other-profile", False),
    ],
)
def test_only_the_requests_own_machine_replaces_its_reservation(
    session: Session, pve, owner: str, counted_once: bool
) -> None:
    """PVE 上有一台同名、掛著同一張卡的機器。只有確定是替那張申請建的才抵掉它的
    預留；不是的話，那張申請的名額還是要留著。"""
    connection = pve(_mixed_node())
    profile = SMALL_PROFILE if owner == "other-profile" else PROFILE
    connection.vms[500] = (
        "a1",
        {
            "name": "someone-else" if owner == "other-name" else "gpu-vm",
            "hostpci0": f"mapping=h200,mdev={profile}",
        },
    )
    if owner != "made-by-hand":
        # 平台建的機器在登記成資源之前，IP 配發都還沒連結
        session.add(IpAllocation(ip_address="10.0.0.50", purpose="vm", vmid=500))
    if owner in ("registered", "in-recycle-bin"):
        resource = resource_repo.create_resource(
            session=session, vmid=500, user_id=uuid.uuid4(), environment_type="Custom"
        )
        if owner == "in-recycle-bin":
            resource.trashed_at = NOW
    if owner in ("request-build-with-lease", "direct-create"):
        session.add(
            ResourceOperationLease(
                vmid=500,
                operation="provision_vm" if owner == "direct-create" else "provision",
                owner=str(uuid.uuid4()),
                expires_at=NOW + timedelta(hours=1),
            )
        )
    session.commit()
    _request(session)
    mine = _request(session)

    if counted_once:
        assert PROFILE in _hostpci_for(mine)
    else:
        with pytest.raises(ProxmoxError, match=NO_SLOT):
            _hostpci_for(mine)


@pytest.mark.parametrize("attached_before", [True, False])
def test_build_recorded_in_the_middle_of_the_check_is_counted_once(
    monkeypatch: pytest.MonkeyPatch, session: Session, pve, attached_before: bool
) -> None:
    """讀申請單和掃描用量之間隔了好幾秒，別台剛好在中間記下 VMID：不可算成兩份，
    也不可兩邊都漏掉。"""
    connection = pve(_h200_node(max_instances=2))
    other = _request(session)
    session.add(IpAllocation(ip_address="10.0.0.50", purpose="vm", vmid=500))
    session.commit()
    connection.vms[500] = ("a1", {"name": "gpu-vm"})

    def attach() -> None:
        connection.vms[500][1]["hostpci0"] = f"mapping=h200,mdev={PROFILE}"
        gpu_service.invalidate_caches()

    if attached_before:
        attach()
    pending = [other.id]

    def finishes_after(read):
        """另一台在第一個讀取做完之後才建好；哪個讀取在前面由程式決定。"""

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            result = read(*args, **kwargs)
            if pending:
                request_id = pending.pop()
                if not attached_before:
                    attach()
                with Session(session.get_bind()) as finish:
                    request = finish.get(VMRequest, request_id)
                    assert request is not None
                    _record(finish, request, 500)
            return result

        return wrapped

    for module, name in (
        (gas.vm_request_repo, "get_unprovisioned_gpu_requests_overlapping_window"),
        (gpu_service, "_scan_usage_map"),
    ):
        monkeypatch.setattr(module, name, finishes_after(getattr(module, name)))

    with Session(session.get_bind()) as checking:
        assert _left_for_one_more(checking) == 0
    assert pending == []
