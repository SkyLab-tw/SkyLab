"""已核准、還沒套用的顯卡調整佔的名額，扣進既有的容量帳本與顯卡可用數。

- 新機選點與可用時段月曆：``request_external_load``＋``subtract_from_capacities``
  扣掉節點的 ``allocatable_gpu_slots``。
- 申請表單（``/gpu/options``）與 AI 範本推薦的顯卡可用數。
- 建機與範本克隆掛顯卡前的最後檢查（``provisioning_service._build_gpu_hostpci``）。
- 班級容量預檢與規格調整的節點檢查也把顯卡調整算進帳本。

PVE 一律用替身；要資料庫的用記憶體 SQLite（不用 conftest 的 ``db``）。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlmodel import Session

from app.api.routes import gpu as gpu_route
from app.core.i18n import t
from app.exceptions import ProxmoxError
from app.models import (
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
)
from app.schemas.gpu import GPUSummary
from app.services.proxmox import gpu_assignment_service as gas
from app.services.proxmox import gpu_service, provisioning_service

GIB = 1024**3
START = datetime(2026, 12, 20, 1, 0, tzinfo=UTC)
REASON = "Need a GPU for the deep learning course"

# 模組載入時（conftest 的 autouse fixture 還沒跑）拿到的是真的函式
_REAL_RESERVED_TOTAL = gas.reserved_total


@pytest.fixture()
def pve(monkeypatch: pytest.MonkeyPatch) -> None:
    """假的 PVE：VMID 150 在 pve-a 上，還沒掛任何顯卡。"""
    monkeypatch.setattr(
        gas,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources_by_vmid=lambda: {
                150: {
                    "vmid": 150,
                    "node": "pve-a",
                    "type": "qemu",
                    "maxcpu": 4,
                    "maxmem": 8 * GIB,
                    "maxdisk": 32 * GIB,
                }
            }
        ),
    )
    monkeypatch.setattr(gpu_service, "mappings_by_vmid", lambda: {})


def _approved_gpu_change(session: Session) -> SpecChangeRequest:
    """150 要在原節點多掛一張 gpu0，已核准、還沒套用。"""
    request = SpecChangeRequest(
        vmid=150,
        resource_vmid=150,
        user_id=uuid.uuid4(),
        change_type=SpecChangeType.gpu,
        reason=REASON,
        status=SpecChangeRequestStatus.approved,
        created_at=START - timedelta(days=1),
    )
    request.gpus = [
        SpecChangeRequestGpu(
            request_id=request.id,
            side=SpecChangeGpuSide.requested.value,
            position=0,
            mapping_id="gpu0",
            mdev_profile=None,
        )
    ]
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


def _gpu0_options(node: str | None = None) -> list[GPUSummary]:
    return [
        GPUSummary(
            mapping_id="gpu0",
            device_count=2,
            capacity_count=2,
            used_count=0,
            available_count=2,
        )
    ]


# ------------------------------------------------------- provisioning check


@pytest.mark.real_gpu_reservations
def test_build_gpu_hostpci_rejects_when_reservation_takes_last_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 標了 real_gpu_reservations：conftest 沒有換掉 reserved_total
    assert gas.reserved_total is _REAL_RESERVED_TOTAL
    detail = SimpleNamespace(
        available_count=1,
        used_count=1,
        capacity_count=2,
        profiles=[],
        has_mdev=False,
    )
    mapping_calls: list[str | None] = []

    def get_gpu_mapping(mapping_id: str, *, node: str | None = None):
        assert mapping_id == "gpu0"
        mapping_calls.append(node)
        if node is None:
            raise AssertionError("node-blind mapping lookup")
        return detail

    monkeypatch.setattr(
        provisioning_service,
        "gpu_service",
        SimpleNamespace(
            is_valid_mapping_id=lambda _m: True,
            get_gpu_mapping=get_gpu_mapping,
            invalidate_caches=lambda: None,
        ),
    )
    monkeypatch.setattr(
        provisioning_service, "get_connection_id_for_node", lambda _node: 1
    )
    asked: list[tuple[str, str | None, int | None]] = []
    reserved_value = 1

    def reserved_total(
        mapping_id: str, *, node: str | None = None, connection_id: int | None = None
    ) -> int:
        asked.append((mapping_id, node, connection_id))
        return reserved_value

    monkeypatch.setattr(gas, "reserved_total", reserved_total)

    with pytest.raises(ProxmoxError) as exc:
        provisioning_service._build_gpu_hostpci("gpu0", None, node="a1")

    # 訊息的已用數含預留（PVE 已用 1＋預留 1），才看得出是被預留擋下
    assert exc.value.message == t(
        "provisioning.gpu_no_available_quota", mapping_id="gpu0", used=2, capacity=2
    )
    assert asked == [("gpu0", "a1", 1)]
    assert mapping_calls == ["a1"]

    # 已用＋預留超過容量時，訊息的已用數以容量為上限
    reserved_value = 5
    with pytest.raises(ProxmoxError) as exc:
        provisioning_service._build_gpu_hostpci("gpu0", None, node="a1")
    assert exc.value.message == t(
        "provisioning.gpu_no_available_quota", mapping_id="gpu0", used=2, capacity=2
    )
    assert asked == [("gpu0", "a1", 1)] * 2

    # 沒有預留時同一張卡照常可以掛
    reserved_value = 0
    assert provisioning_service._build_gpu_hostpci("gpu0", None, node="a1") == "mapping=gpu0"
    assert asked == [("gpu0", "a1", 1)] * 3
    assert mapping_calls == ["a1"] * 3


def test_template_gpu_fallback_uses_template_node_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mapping_calls: list[str | None] = []

    def get_gpu_mapping(mapping_id: str, *, node: str | None = None):
        assert mapping_id == "gpu0"
        mapping_calls.append(node)
        return SimpleNamespace(
            maps=[SimpleNamespace(node=node or "pve-a")]
        )

    monkeypatch.setattr(
        provisioning_service,
        "gpu_service",
        SimpleNamespace(get_gpu_mapping=get_gpu_mapping),
    )

    assert (
        provisioning_service._template_node_accepts_gpu(
            {"gpu_mapping_id": "gpu0"}, "pve-b"
        )
        is True
    )
    assert mapping_calls == ["pve-b"]


# ------------------------------------------------------- GPU options lists


@pytest.mark.parametrize(
    ("start_at", "end_at"),
    [(None, None), (START, None)],
    ids=["no-window", "start-only-not-open-ended"],
)
def test_gpu_options_route_without_window_subtracts_pending_changes(
    monkeypatch: pytest.MonkeyPatch,
    session: Session,
    pve: None,
    start_at: datetime | None,
    end_at: datetime | None,
) -> None:
    """顯卡調整核准就佔住名額、沒有時段：還沒選時段時看到的可用數也要扣。"""
    monkeypatch.setattr(gpu_service, "list_gpu_options", _gpu0_options)

    def counts() -> list[tuple[int, int]]:
        options = gpu_route.list_gpu_options(
            current_user=SimpleNamespace(id=uuid.uuid4()),
            session=session,
            start_at=start_at,
            end_at=end_at,
            node=None,
        )
        return [(option.used_count, option.available_count) for option in options]

    assert counts() == [(0, 2)]
    _approved_gpu_change(session)
    # 已用與可用一起調整
    assert counts() == [(1, 1)]
