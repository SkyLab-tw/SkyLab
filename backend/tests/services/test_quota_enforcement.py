"""配額執法點測試：超限時 create/review 應在寫入前被 409 擋下。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.exceptions import ConflictError
from app.services.vm import spec_change_service, vm_request_service


def test_vm_request_create_blocked_by_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(session, user_id, **kwargs):
        raise ConflictError("配額不足")

    monkeypatch.setattr(
        vm_request_service.quota_service, "check_quota", _deny
    )
    request_in = SimpleNamespace(
        resource_type="lxc",
        requested_mode="manual",
        ostemplate="local:vztmpl/x.tar.zst",
        cores=2,
        memory=2048,
        rootfs_size=8,
        disk_size=None,
        mode="scheduled",
    )
    user = SimpleNamespace(id=uuid.uuid4(), email="stu@campus.edu")
    with pytest.raises(ConflictError):
        vm_request_service.create(session=None, request_in=request_in, user=user)


def test_spec_change_review_blocked_by_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    db_request = SimpleNamespace(
        id=uuid.uuid4(),
        vmid=101,
        resource_vmid=101,  # 機器還在；None 代表已刪除、核准前就會被擋
        user_id=uuid.uuid4(),
        status=spec_change_service.SpecChangeRequestStatus.pending,
        requested_cpu=8,
        current_cpu=2,
        requested_memory=None,
        current_memory=2048,
        requested_disk=None,
        current_disk=20,
    )
    monkeypatch.setattr(
        spec_change_service.spec_request_repo,
        "get_spec_change_request_by_id",
        lambda **kwargs: db_request,
    )
    # 核准前會用 Proxmox 實際值刷新「目前規格」快照，再算配額增量
    monkeypatch.setattr(
        spec_change_service,
        "proxmox_service",
        SimpleNamespace(
            find_resource=lambda vmid: {"node": "pve1", "type": "qemu", "vmid": vmid},
            get_current_specs=lambda *a, **k: {"cpu": 2, "memory": 2048, "disk": 20},
        ),
    )
    monkeypatch.setattr(
        spec_change_service.spec_request_repo,
        "update_spec_change_current_specs",
        lambda **kwargs: db_request,
    )

    def _deny(session, user_id, **kwargs):
        raise ConflictError("配額不足")

    monkeypatch.setattr(spec_change_service.quota_service, "check_quota", _deny)
    monkeypatch.setattr(
        spec_change_service.pending_capacity, "lock_allocation", lambda _s: None
    )
    monkeypatch.setattr(
        spec_change_service.resource_repo,
        "is_resource_trashed",
        lambda *, session, vmid: False,
    )
    # 核准前先擋課堂／快速練習的固定規格機器：假 session 沒有 exec，
    # 替身回傳 None（個人機器、沒有固定規格），讓流程走到配額檢查。
    monkeypatch.setattr(
        spec_change_service.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: None,
    )
    review_data = SimpleNamespace(
        status=spec_change_service.SpecChangeRequestStatus.approved,
        review_comment=None,
    )
    reviewer = SimpleNamespace(id=uuid.uuid4(), email="admin@campus.edu")

    class _S:
        def rollback(self) -> None:
            """測試替身：不需實作。"""

    with pytest.raises(ConflictError):
        spec_change_service.review(
            session=_S(), request_id=db_request.id, review_data=review_data,
            reviewer=reviewer,
        )
