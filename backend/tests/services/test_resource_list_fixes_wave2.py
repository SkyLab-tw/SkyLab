"""本輪 resource_service 清單／刪除還原修正的回歸測試。

涵蓋：班級非 active 的開機訊息走翻譯、刪除失敗還原重試與錯誤附加、
管理員清單的刪除中覆蓋、PVE 沒列到的既有機器補成 unknown、
ProxmoxError 退路補上共享與任教機器、本地組裝錯誤不誤記成 Proxmox 斷線。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.core.i18n import t
from app.exceptions import BadRequestError, ProxmoxError
from app.models import TeachingClassStatus
from app.schemas import ResourcePublic
from app.services.resource import deletion_service, resource_service

# ---------------------------------------------------------------------------
# 共用假件
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class FakeSession:
    def __init__(self, exec_results=(), get_map=None):
        self._exec = list(exec_results)
        self._get = get_map or {}
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0

    def exec(self, _stmt):
        return _Result(self._exec.pop(0) if self._exec else [])

    def get(self, _model, key):
        return self._get.get(key)

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _db_resource(vmid: int, **overrides) -> SimpleNamespace:
    base = {
        "vmid": vmid,
        "request_id": None,
        "environment_type": None,
        "os_info": None,
        "guest_os": None,
        "expiry_date": None,
        "template_id": None,
        "batch_job_id": None,
        "ssh_public_key": None,
        "login_password_encrypted": None,
        "idle_since": None,
        "auto_stop_at": None,
        "auto_stop_reason": None,
        "scheduled_deletion_at": None,
        "mining_exempt": False,
        "teaching_class_id": None,
        "allocation_scope": "personal",
        "control_policy": "owner",
        "user_id": uuid.uuid4(),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _patch_list_common(monkeypatch, *, owned, shared, taught, class_id):
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_user",
        lambda *, session, user_id: owned,
    )
    monkeypatch.setattr(
        resource_service.share_repo,
        "list_shares_for_user",
        lambda *, session, user_id: [
            SimpleNamespace(resource_vmid=row.vmid) for row in shared
        ],
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_vmids",
        lambda *, session, vmids: {row.vmid: row for row in shared},
    )
    monkeypatch.setattr(
        resource_service,
        "list_teaching_class_ids_owned_by",
        lambda *, session, user_id: [class_id] if taught else [],
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_teaching_classes",
        lambda *, session, teaching_class_ids: taught,
    )
    monkeypatch.setattr(
        resource_service.resource_kind,
        "user_display_names",
        lambda session, ids: dict.fromkeys(ids, "Student"),
    )
    monkeypatch.setattr(
        resource_service.resource_kind, "practice_request_ids", lambda session: set()
    )
    monkeypatch.setattr(resource_service, "public_urls_by_vmid", lambda s, v: {})
    monkeypatch.setattr(
        resource_service, "_teaching_display_names", lambda *, session, db_resources: {}
    )
    monkeypatch.setattr(resource_service, "end_read_transaction", lambda s: None)
    monkeypatch.setattr(
        resource_service,
        "_prefetch_list",
        lambda s, pairs: resource_service._ListPrefetch(),
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "list_booting_vmids", lambda nodes: set()
    )
    monkeypatch.setattr(
        deletion_service, "list_active_for_vmids", lambda *, session, vmids: {}
    )


# ---------------------------------------------------------------------------
# 班級非 active 時訊息走翻譯，不再寫死英文的「no longer active」
# ---------------------------------------------------------------------------


def test_enforce_start_window_inactive_class_uses_translated_message(monkeypatch):
    class_id = uuid.uuid4()
    teaching_class = SimpleNamespace(status=TeachingClassStatus.partial_failed)
    session = FakeSession(get_map={class_id: teaching_class})
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: SimpleNamespace(teaching_class_id=class_id),
    )

    with pytest.raises(BadRequestError) as exc:
        resource_service._enforce_start_window(session=session, vmid=101)

    assert exc.value.message == t("resource.teaching_class_not_active")
    assert "no longer active" not in exc.value.message


# ---------------------------------------------------------------------------
# 刪除失敗還原
# ---------------------------------------------------------------------------


class _FreshSession:
    """_new_session 的替身：get 回一張新的申請單物件，可當 context manager。"""

    def __init__(self, fresh_request):
        self.fresh_request = fresh_request
        self.added: list[Any] = []
        self.commits = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, _model, key):
        return self.fresh_request if key == self.fresh_request.id else None

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1


def _snapshot():
    return {
        "request": SimpleNamespace(
            id=uuid.uuid4(),
            provisioning_status="failed",
            provisioning_error="marker",
            resource_warning="marker",
            review_comment="marker",
        ),
        "provisioning_status": "running",
        "provisioning_error": None,
        "resource_warning": None,
        "review_comment": None,
    }


def test_restore_after_failed_delete_retries_with_fresh_session(monkeypatch):
    snapshot = _snapshot()
    fresh_request = SimpleNamespace(
        id=snapshot["request"].id,
        provisioning_status="failed",
        provisioning_error="marker",
        resource_warning="marker",
        review_comment="marker",
    )
    fresh_session = _FreshSession(fresh_request)
    monkeypatch.setattr(resource_service, "_new_session", lambda: fresh_session)

    def boom(*, session, snapshot):
        raise RuntimeError("connection lost")

    monkeypatch.setattr(resource_service, "restore_linked_request", boom)

    assert (
        resource_service._restore_after_failed_delete(
            session=FakeSession(), snapshot=snapshot, vmid=101
        )
        is True
    )
    assert fresh_request.provisioning_status == "running"
    assert fresh_request.resource_warning is None
    assert fresh_session.commits == 1


def test_restore_after_failed_delete_returns_false_when_retry_fails(
    monkeypatch, caplog
):
    snapshot = _snapshot()
    monkeypatch.setattr(
        resource_service,
        "restore_linked_request",
        lambda **_: (_ for _ in ()).throw(RuntimeError("db down")),
    )

    class _BrokenFresh:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, _model, _key):
            raise RuntimeError("still down")

    monkeypatch.setattr(resource_service, "_new_session", _BrokenFresh)
    with caplog.at_level("ERROR", logger="app.services.resource.resource_service"):
        assert (
            resource_service._restore_after_failed_delete(
                session=FakeSession(), snapshot=snapshot, vmid=101
            )
            is False
        )
    assert "Failed to restore linked request" in caplog.text


def test_delete_appends_restore_failure_to_proxmox_error(monkeypatch):
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: None,
    )
    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **_: _snapshot()
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_status",
        lambda *a: {"status": "stopped"},
    )

    def delete_boom(*a, **k):
        raise ProxmoxError("pve gone")

    monkeypatch.setattr(
        resource_service.proxmox_service, "delete_resource", delete_boom
    )
    monkeypatch.setattr(
        resource_service, "_restore_after_failed_delete", lambda **_: False
    )

    with pytest.raises(ProxmoxError) as exc:
        resource_service.delete(
            session=MagicMock(),
            vmid=302,
            resource_info={"node": "pve1", "type": "qemu", "name": "vm"},
            user_id=uuid.uuid4(),
        )

    assert "pve gone" in exc.value.message
    assert t("resource.deleteRequestNotRestored") in exc.value.message


def test_delete_appends_restore_failure_to_resource_exception(monkeypatch):
    """PVE 以 HTTP 錯誤拒絕刪除時拋的是 ResourceException，不是 ProxmoxError。

    還原也失敗時，往外拋的錯誤仍要帶上申請單沒還原的說明，不能被外層
    轉成通用的刪除失敗訊息而看不到這件事。
    """
    from proxmoxer.core import ResourceException

    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: None,
    )
    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **_: _snapshot()
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_status",
        lambda *a: {"status": "stopped"},
    )

    def delete_boom(*a, **k):
        raise ResourceException(
            500, "Internal", "can't remove VM - protection mode enabled"
        )

    monkeypatch.setattr(
        resource_service.proxmox_service, "delete_resource", delete_boom
    )
    monkeypatch.setattr(
        resource_service, "_restore_after_failed_delete", lambda **_: False
    )

    with pytest.raises(ProxmoxError) as exc:
        resource_service.delete(
            session=MagicMock(),
            vmid=302,
            resource_info={"node": "pve1", "type": "qemu", "name": "vm"},
            user_id=uuid.uuid4(),
        )

    assert exc.value.message == (
        f"{t('resource.deleteFailed', vmid=302)} "
        f"{t('resource.deleteRequestNotRestored')}"
    )


# ---------------------------------------------------------------------------
# 管理員清單的刪除中覆蓋
# ---------------------------------------------------------------------------


class _EntitySession:
    def __init__(self, rows):
        self.rows = rows

    def exec(self, stmt):
        descriptions = getattr(stmt, "column_descriptions", None) or []
        entity = descriptions[0].get("entity") if descriptions else None
        return _Result(list(self.rows.get(entity, [])))

    def get(self, model, key):
        return None

    def rollback(self):
        pass


def test_list_all_overlays_deleting(monkeypatch):
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "list_all_resources_with_unreachable",
        lambda **_kw: (
            [
                {
                    "vmid": 100,
                    "type": "qemu",
                    "node": "pve1",
                    "name": "vm100",
                    "status": "running",
                }
            ],
            [],
        ),
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "platform_template_vmids", lambda: set()
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "list_booting_vmids", lambda nodes: set()
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_vmids",
        lambda *, session, vmids: {},
    )
    monkeypatch.setattr(
        resource_service.resource_repo, "trashed_vmids", lambda *, session: set()
    )
    monkeypatch.setattr(
        resource_service,
        "_prefetch_list",
        lambda s, pairs: resource_service._ListPrefetch(),
    )
    monkeypatch.setattr(
        resource_service,
        "_build_resource_public",
        lambda r, db, node, vm_type, session, *a, **kw: ResourcePublic(
            vmid=r["vmid"], name="vm100", status="running", node=node, type=vm_type
        ),
    )
    monkeypatch.setattr(
        deletion_service,
        "list_active_for_vmids",
        lambda *, session, vmids: {100: SimpleNamespace(vmid=100)},
    )

    result = resource_service.list_all(session=_EntitySession({}))

    assert [(item.vmid, item.status, item.can_control) for item in result] == [
        (100, "deleting", False)
    ]


# ---------------------------------------------------------------------------
# PVE 清單沒列到的既有機器補成 unknown，不變佔位列也不消失
# ---------------------------------------------------------------------------


def test_list_by_user_missing_machine_becomes_unknown_not_placeholder(monkeypatch):
    user_id = uuid.uuid4()
    owned = _db_resource(100, user_id=user_id)
    _patch_list_common(monkeypatch, owned=[owned], shared=[], taught=[], class_id=None)
    monkeypatch.setattr(
        resource_service.proxmox_service, "list_all_resources", lambda: []
    )
    pending = [SimpleNamespace(vmid=100, resource_warning=None)]
    session = FakeSession([pending, []])

    result = resource_service.list_by_user(session=session, user_id=user_id)

    assert [(item.vmid, item.status, item.is_placeholder) for item in result] == [
        (100, "unknown", False)
    ]


def test_list_by_user_missing_class_machine_still_listed(monkeypatch):
    user_id = uuid.uuid4()
    class_id = uuid.uuid4()
    taught = _db_resource(
        300,
        user_id=uuid.uuid4(),
        teaching_class_id=class_id,
        allocation_scope="teaching_class",
    )
    _patch_list_common(
        monkeypatch, owned=[], shared=[], taught=[taught], class_id=class_id
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "list_all_resources", lambda: []
    )
    session = FakeSession([[], []])

    result = resource_service.list_by_user(session=session, user_id=user_id)

    assert [(item.vmid, item.status, item.access_role) for item in result] == [
        (300, "unknown", "class_teacher")
    ]


# ---------------------------------------------------------------------------
# ProxmoxError 退路補上共享與任教機器；本地組裝錯誤不吞
# ---------------------------------------------------------------------------


def test_list_by_user_proxmox_error_keeps_shared_and_taught(monkeypatch):
    user_id = uuid.uuid4()
    class_id = uuid.uuid4()
    owned = _db_resource(100, user_id=user_id)
    shared = _db_resource(200, user_id=uuid.uuid4())
    taught = _db_resource(
        300,
        user_id=uuid.uuid4(),
        teaching_class_id=class_id,
        allocation_scope="teaching_class",
    )
    _patch_list_common(
        monkeypatch, owned=[owned], shared=[shared], taught=[taught], class_id=class_id
    )

    def unavailable():
        raise ProxmoxError("unavailable")

    monkeypatch.setattr(
        resource_service.proxmox_service, "list_all_resources", unavailable
    )
    session = FakeSession([[], []])

    result = {
        item.vmid: item
        for item in resource_service.list_by_user(session=session, user_id=user_id)
    }

    assert set(result) == {100, 200, 300}
    assert all(item.status == "unknown" for item in result.values())
    assert result[200].access_role == "shared"
    assert result[300].access_role == "class_teacher"


def test_list_by_user_local_assembly_error_propagates_as_proxmox_error(
    monkeypatch, caplog
):
    user_id = uuid.uuid4()
    owned = _db_resource(100, user_id=user_id)
    _patch_list_common(monkeypatch, owned=[owned], shared=[], taught=[], class_id=None)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "list_all_resources",
        lambda: [{"vmid": 100, "node": "pve1", "type": "qemu"}],
    )

    def boom(*a, **kw):
        raise TypeError("bad local data")

    monkeypatch.setattr(resource_service, "_build_resource_public", boom)
    session = FakeSession([[], []])

    # 本地組裝錯誤不外洩內部細節：使用者只看到通用 i18n 訊息，
    # 原因（連同堆疊）保留在 ERROR 日誌裡。
    with (
        caplog.at_level("ERROR", logger="app.services.resource.resource_service"),
        pytest.raises(ProxmoxError) as exc,
    ):
        resource_service.list_by_user(session=session, user_id=user_id)

    assert exc.value.message == t("resource.listForUserFailed")
    assert "bad local data" in caplog.text
    assert "Failed to get user resources" in caplog.text


def test_list_by_user_partial_connection_failure_keeps_healthy_and_marks_missing(
    monkeypatch,
):
    """一條連線斷線時：健康叢集的機器維持 running，斷線連線上的機器補 unknown。"""
    user_id = uuid.uuid4()
    owned = [
        _db_resource(100, user_id=user_id),
        _db_resource(200, user_id=user_id),
    ]
    _patch_list_common(monkeypatch, owned=owned, shared=[], taught=[], class_id=None)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "list_all_resources",
        lambda: [{"vmid": 100, "node": "pve1", "type": "qemu", "status": "running"}],
    )
    monkeypatch.setattr(
        resource_service,
        "_build_resource_public",
        lambda r, db, node, vm_type, session, *a, **kw: ResourcePublic(
            vmid=r["vmid"], name="vm100", status="running", node=node, type=vm_type
        ),
    )
    session = FakeSession([[], []])

    result = {
        item.vmid: item
        for item in resource_service.list_by_user(session=session, user_id=user_id)
    }

    assert set(result) == {100, 200}
    assert result[100].status == "running"
    assert result[100].can_control is True
    assert result[200].status == "unknown"
    assert result[200].can_control is False


def test_list_all_unreachable_connection_marks_db_only_machines_unknown(monkeypatch):
    """管理員清單有一條連線沒答上來時，資料庫有列但清單沒有的機器補 unknown。"""
    owner = uuid.uuid4()
    live_row = _db_resource(100, user_id=owner)
    missing_row = _db_resource(200, user_id=owner)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "list_all_resources_with_unreachable",
        lambda **_kw: (
            [
                {
                    "vmid": 100,
                    "type": "qemu",
                    "node": "pve1",
                    "name": "vm100",
                    "status": "running",
                }
            ],
            [2],
        ),
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "platform_template_vmids", lambda: set()
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "list_booting_vmids", lambda nodes: set()
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_vmids",
        lambda *, session, vmids: {100: live_row},
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_all_resources",
        lambda *, session: [live_row, missing_row],
    )
    monkeypatch.setattr(
        resource_service.resource_repo, "trashed_vmids", lambda *, session: set()
    )
    monkeypatch.setattr(
        resource_service,
        "_prefetch_list",
        lambda s, pairs: resource_service._ListPrefetch(),
    )
    monkeypatch.setattr(
        resource_service,
        "_build_resource_public",
        lambda r, db, node, vm_type, session, *a, **kw: ResourcePublic(
            vmid=r["vmid"], name="vm100", status="running", node=node, type=vm_type
        ),
    )
    monkeypatch.setattr(
        deletion_service,
        "list_active_for_vmids",
        lambda *, session, vmids: {},
    )

    result = resource_service.list_all(session=_EntitySession({}))

    by_vmid = {item.vmid: item for item in result}
    assert set(by_vmid) == {100, 200}
    assert by_vmid[100].status == "running"
    assert by_vmid[200].status == "unknown"
    assert by_vmid[200].can_control is False
    assert by_vmid[200].is_placeholder is False
