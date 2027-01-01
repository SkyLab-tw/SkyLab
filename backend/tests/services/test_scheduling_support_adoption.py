"""接手既有機器（adopt）的比對條件測試（mock DB / PVE）。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.exceptions import ProxmoxError
from app.services.scheduling import support as scheduling_support


class _FakeSession:
    """只要能回「已被其他申請單認領的 vmid 清單」與 IP 配發查詢即可。"""

    def __init__(
        self,
        claimed: list[int] | None = None,
        *,
        has_planned_ip: bool = True,
    ) -> None:
        self.claimed = claimed or []
        self.has_planned_ip = has_planned_ip

    def exec(self, statement: Any) -> Any:
        rows = [SimpleNamespace(vmid=vmid) for vmid in self.claimed]
        return SimpleNamespace(
            all=lambda: rows,
            first=lambda: SimpleNamespace() if self.has_planned_ip else None,
        )


def _request(**overrides: Any) -> SimpleNamespace:
    values: dict = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "hostname": "lab-01",
        "resource_type": "vm",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.fixture()
def pve(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    resources: list[dict] = [
        {"vmid": 301, "type": "qemu", "name": "lab-01", "node": "pve1"},
    ]
    monkeypatch.setattr(
        scheduling_support.proxmox_service,
        "list_all_resources",
        lambda **_kw: resources,
    )
    monkeypatch.setattr(
        scheduling_support.resource_repo, "trashed_vmids", lambda *, session: set()
    )
    return resources


def _patch_tracked(
    monkeypatch: pytest.MonkeyPatch,
    owner_id: uuid.UUID | None,
    request_id: uuid.UUID | None = None,
) -> None:
    """把這個 VMID 的資源列釘住；``owner_id`` 為 None 代表沒有資源列。"""
    monkeypatch.setattr(
        scheduling_support.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: (
            None
            if owner_id is None
            else SimpleNamespace(user_id=owner_id, request_id=request_id)
        ),
    )


def test_refuses_machine_owned_by_someone_else(
    monkeypatch: pytest.MonkeyPatch, pve: list[dict]
) -> None:
    """同名機器已經有主人時絕不認領 —— 否則等於把別人的機器連同資料換主。"""
    _patch_tracked(monkeypatch, uuid.uuid4(), request_id=uuid.uuid4())
    assert (
        scheduling_support.find_existing_resource_for_request(
            session=_FakeSession(), request=_request()
        )
        is None
    )


def test_resource_type_must_match(
    monkeypatch: pytest.MonkeyPatch, pve: list[dict]
) -> None:
    _patch_tracked(monkeypatch, None)
    assert (
        scheduling_support.find_existing_resource_for_request(
            session=_FakeSession(), request=_request(resource_type="lxc")
        )
        is None
    )


def test_blank_hostname_never_adopts(
    monkeypatch: pytest.MonkeyPatch, pve: list[dict]
) -> None:
    _patch_tracked(monkeypatch, None)
    assert (
        scheduling_support.find_existing_resource_for_request(
            session=_FakeSession(), request=_request(hostname="")
        )
        is None
    )


def test_machine_claimed_by_another_request_is_skipped(
    monkeypatch: pytest.MonkeyPatch, pve: list[dict]
) -> None:
    _patch_tracked(monkeypatch, None)
    assert (
        scheduling_support.find_existing_resource_for_request(
            session=_FakeSession(claimed=[301]), request=_request()
        )
        is None
    )


def test_machine_in_the_recycle_bin_is_never_adopted(
    monkeypatch: pytest.MonkeyPatch, pve: list[dict]
) -> None:
    """回收桶裡的機器資源列查不到，看起來像沒有主人，但不能被別的申請單認領。"""
    _patch_tracked(monkeypatch, None)
    monkeypatch.setattr(
        scheduling_support.resource_repo, "trashed_vmids", lambda *, session: {301}
    )
    assert (
        scheduling_support.find_existing_resource_for_request(
            session=_FakeSession(), request=_request()
        )
        is None
    )


def test_partial_connection_failure_raises_unavailable(
    monkeypatch: pytest.MonkeyPatch, pve: list[dict]
) -> None:
    """有連線列不出機器時不可回 None：呼叫端會把 None 當成「沒有可認領的
    機器」直接重新建機，連線恢復後那台半成品就沒人管了。"""

    def unavailable(**_kw) -> list[dict]:
        raise ProxmoxError("Proxmox is unavailable")

    monkeypatch.setattr(
        scheduling_support.proxmox_service, "list_all_resources", unavailable
    )
    with pytest.raises(scheduling_support.ProxmoxConnectionUnavailableError):
        scheduling_support.find_existing_resource_for_request(
            session=_FakeSession(), request=_request()
        )
