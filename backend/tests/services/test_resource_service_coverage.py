"""補齊 app/services/resource/resource_service.py 的分支覆蓋（PVE／DB 一律以假物件替換）。"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.i18n import t
from app.domain.resource_markers import RESOURCE_DELETED_BY_USER_MARKER
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.models import (
    Resource,
    TeachingClassStatus,
    User,
    UserRole,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.vm_request import VMProvisioningStatus
from app.schemas import ResourcePublic
from app.services.network import (
    ip_management_service,
    nat_service,
    reverse_proxy_service,
)
from app.services.resource import (
    deletion_service,
    operation_lease_service,
    resource_service,
)
from app.services.template import clone_service

NOW = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class FakeSession:
    """依序回傳 exec 結果的假 session（沒有 begin_nested，_savepoint 退回 nullcontext）。"""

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

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="sqlite"))

    def add(self, obj):
        self.added.append(obj)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _db_resource(vmid: int = 100, **overrides) -> SimpleNamespace:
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
        "login_password_hash": None,
        "login_password_pending_encrypted": None,
        "login_password_pending_hash": None,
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


def _public(vmid: int | None = 100) -> ResourcePublic:
    return ResourcePublic(
        vmid=vmid, name="vm", status="running", node="pve1", type="qemu"
    )


def _patch_get_resource(monkeypatch, value):
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: value,
    )


def _policy(**overrides):
    base = {
        "practice_session_hours": 3,
        "practice_warning_minutes": 30,
        "expiry_warning_hours": 24,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _session_policy(*, session: Any) -> SimpleNamespace:
    return _policy()


# ---------------------------------------------------------------------------
# 開機時段
# ---------------------------------------------------------------------------


def test_enforce_start_window_not_started(monkeypatch) -> None:
    _patch_get_resource(monkeypatch, None)
    monkeypatch.setattr(
        resource_service,
        "start_window_state",
        lambda **kw: ("window_not_started", None, None),
    )
    with pytest.raises(BadRequestError):
        resource_service._enforce_start_window(session=FakeSession(), vmid=1)


# ---------------------------------------------------------------------------
# LXC 平台金鑰／登入密碼
# ---------------------------------------------------------------------------


def test_ensure_lxc_platform_key_sync_incomplete(monkeypatch) -> None:
    _patch_get_resource(monkeypatch, _db_resource(ssh_public_key="ssh-ed25519 AAA"))
    monkeypatch.setattr(clone_service, "inject_lxc_platform_key", lambda n, v, k: False)
    assert (
        resource_service.ensure_lxc_platform_key(
            session=FakeSession(), node="n", vmid=1
        )
        is False
    )


def test_ensure_lxc_platform_key_exception(monkeypatch) -> None:
    def boom(*, session, vmid):
        raise RuntimeError("db gone")

    monkeypatch.setattr(resource_service.resource_repo, "get_resource_by_vmid", boom)
    assert (
        resource_service.ensure_lxc_platform_key(
            session=FakeSession(), node="n", vmid=1
        )
        is False
    )


def test_ensure_lxc_login_password_missing_resource(monkeypatch) -> None:
    _patch_get_resource(monkeypatch, None)
    assert (
        resource_service.ensure_lxc_login_password(
            session=FakeSession(), node="n", vmid=1
        )
        is False
    )


def test_promote_pending_password_savepoint_failure_rolls_back() -> None:
    class _BrokenSession(FakeSession):
        is_active = False

        def begin_nested(self):
            raise RuntimeError("savepoint failed")

    session = _BrokenSession()
    resource = _db_resource(login_password_pending_hash="$6$x")
    assert (
        resource_service._promote_pending_login_password(
            session=session, resource=resource, vmid=1
        )
        is False
    )
    assert session.rollbacks == 1


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def test_ensure_utc_converts_aware_datetime() -> None:
    tz8 = timezone(timedelta(hours=8))
    value = datetime(2026, 1, 1, 8, 0, tzinfo=tz8)
    assert resource_service._ensure_utc(value) == datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    naive = datetime(2026, 1, 1, 8, 0)
    assert resource_service._ensure_utc(naive) == datetime(2026, 1, 1, 8, 0, tzinfo=UTC)


def test_placeholder_resource_status(monkeypatch) -> None:
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    failed = SimpleNamespace(
        provisioning_status=VMProvisioningStatus.failed,
        provisioning_error=None,
        start_at=None,
    )
    assert resource_service._placeholder_resource_status(failed) == "failed"
    scheduled = SimpleNamespace(
        provisioning_status=None,
        provisioning_error=None,
        start_at=NOW + timedelta(hours=1),
    )
    assert resource_service._placeholder_resource_status(scheduled) == "scheduled"
    now_req = SimpleNamespace(
        provisioning_status=None, provisioning_error=None, start_at=None
    )
    assert resource_service._placeholder_resource_status(now_req) == "provisioning"


def test_is_practice_resource_variants() -> None:
    rid = uuid.uuid4()
    db = _db_resource(request_id=rid)
    assert resource_service._is_practice_resource(FakeSession(), db, {rid}) is True
    assert (
        resource_service._is_practice_resource(FakeSession([[rid]]), db, None) is True
    )
    assert resource_service._is_practice_resource(FakeSession([[]]), db, None) is False


def test_public_urls_by_vmid_empty_and_rollback_failure(monkeypatch) -> None:
    assert resource_service.public_urls_by_vmid(FakeSession(), [None]) == {}

    def boom(session, vmids):
        raise RuntimeError("db broke")

    class _NoRollback(FakeSession):
        def rollback(self):
            raise RuntimeError("connection dead")

    monkeypatch.setattr(resource_service.rp_repo, "list_rules_by_vmids", boom)
    assert resource_service.public_urls_by_vmid(_NoRollback(), [1]) == {}


def test_teaching_display_names_unmatched_job_without_prefix() -> None:
    db = _db_resource(teaching_class_id=uuid.uuid4(), batch_job_id=uuid.uuid4())
    # nodes 查詢、jobs 查詢都回空
    session = FakeSession([[], []])
    assert (
        resource_service._teaching_display_names(session=session, db_resources=[db])
        == {}
    )


def test_prefetch_list_uses_matching_source_request(monkeypatch) -> None:
    rid = uuid.uuid4()
    db = _db_resource(vmid=100, request_id=rid)
    source = SimpleNamespace(id=rid, vmid=100)
    monkeypatch.setattr(
        resource_service.live_ip, "probe_live_ips", lambda entries, fn: {}
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "sync_ip_cache_many",
        lambda *, session, live_ips: {},
    )
    seen: dict[str, Any] = {}

    def latest(*, session, vmids, skip_closed):
        seen["vmids"] = vmids
        return {}

    monkeypatch.setattr(
        resource_service.vm_request_repo,
        "get_latest_approved_vm_requests_by_vmids",
        latest,
    )
    monkeypatch.setattr(
        resource_service, "_course_environment_names", lambda s, rows, tcs: {}
    )
    prefetch = resource_service._prefetch_list(
        FakeSession([[source]]), [({"vmid": 100}, db)]
    )
    assert prefetch.window_requests == {100: source}
    assert seen["vmids"] == []


def test_course_environment_names_skips_missing_vmid() -> None:
    rows = [_db_resource(vmid=None)]
    assert resource_service._course_environment_names(FakeSession(), rows, {}) == {}


def test_build_resource_public_quick_practice_source(monkeypatch) -> None:
    rid = uuid.uuid4()
    db = _db_resource(vmid=100, request_id=rid)
    prefetch = resource_service._ListPrefetch(
        source_requests={rid: SimpleNamespace(request_kind="quick_template")}
    )
    public = resource_service._build_resource_public(
        {"vmid": 100, "name": "vm", "status": "running"},
        db,
        "pve1",
        "qemu",
        FakeSession(),
        known_practice_ids=set(),
        public_urls={},
        display_names={},
        prefetch=prefetch,
    )
    assert public.can_extend is False
    assert public.machine_kind == "quick_practice"


# ---------------------------------------------------------------------------
# annotate_access_for_user / _mark_shared
# ---------------------------------------------------------------------------


@pytest.fixture
def access_env(monkeypatch):
    state: dict[str, Any] = {
        "db": None,
        "relation": None,
        "bypass": False,
        "share": None,
        "manage_error": False,
    }
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: state["db"],
    )
    monkeypatch.setattr(
        resource_service, "can_bypass_resource_ownership", lambda user: state["bypass"]
    )
    monkeypatch.setattr(
        resource_service, "list_owned_teaching_class_ids", lambda *, session, user: []
    )
    monkeypatch.setattr(
        resource_service.resource_kind,
        "class_relation_for",
        lambda db, *, viewer_id, owned_class_ids: state["relation"],
    )
    monkeypatch.setattr(
        resource_service.resource_kind,
        "user_display_names",
        lambda session, ids: dict.fromkeys(ids, "Owner Name"),
    )
    monkeypatch.setattr(
        resource_service.share_repo,
        "get_share",
        lambda *, session, vmid, user_id: state["share"],
    )

    def manage(*, session, user, vmid):
        if state["manage_error"]:
            raise PermissionDeniedError("no")

    monkeypatch.setattr(resource_service, "require_resource_management", manage)
    return state


def test_annotate_access_without_vmid(access_env) -> None:
    public = _public(vmid=None)
    assert (
        resource_service.annotate_access_for_user(
            session=FakeSession(), public=public, user=SimpleNamespace(id=uuid.uuid4())
        )
        is public
    )


@pytest.mark.parametrize(("bypass", "role"), [(True, "admin"), (False, "owner")])
def test_annotate_access_untracked(access_env, bypass, role) -> None:
    access_env["bypass"] = bypass
    public = resource_service.annotate_access_for_user(
        session=FakeSession(), public=_public(), user=SimpleNamespace(id=uuid.uuid4())
    )
    assert public.access_role == role


def test_annotate_access_owner_roles(access_env) -> None:
    user = SimpleNamespace(id=uuid.uuid4())
    access_env["db"] = _db_resource(user_id=user.id)
    public = resource_service.annotate_access_for_user(
        session=FakeSession(), public=_public(), user=user
    )
    assert public.access_role == "owner"
    assert public.can_manage is True
    assert public.owner_name is None

    access_env["db"] = _db_resource(user_id=user.id, allocation_scope="teaching_class")
    access_env["manage_error"] = True
    public = resource_service.annotate_access_for_user(
        session=FakeSession(), public=_public(), user=user
    )
    assert public.access_role == "class_member"
    assert public.can_manage is False


def test_annotate_access_teacher_admin_and_fallback(access_env) -> None:
    user = SimpleNamespace(id=uuid.uuid4())
    access_env["db"] = _db_resource()

    access_env["relation"] = "teacher"
    public = resource_service.annotate_access_for_user(
        session=FakeSession(), public=_public(), user=user
    )
    assert public.access_role == "class_teacher"
    assert public.owner_name == "Owner Name"

    access_env["relation"] = None
    access_env["bypass"] = True
    public = resource_service.annotate_access_for_user(
        session=FakeSession(), public=_public(), user=user
    )
    assert public.access_role == "admin"

    access_env["bypass"] = False
    public = resource_service.annotate_access_for_user(
        session=FakeSession(), public=_public(), user=user
    )
    assert public.access_role == "admin"


def test_annotate_access_shared(access_env) -> None:
    user = SimpleNamespace(id=uuid.uuid4())
    owner_id = uuid.uuid4()
    access_env["db"] = _db_resource(user_id=owner_id)
    access_env["share"] = object()
    owner = SimpleNamespace(email="o@example.com", full_name=None)
    public = resource_service.annotate_access_for_user(
        session=FakeSession(get_map={owner_id: owner}), public=_public(), user=user
    )
    assert public.access_role == "shared"
    assert public.machine_kind == "shared"
    assert public.can_manage is False
    assert public.owner_email == "o@example.com"
    assert public.owner_name == "o@example.com"

    # 擁有者帳號已不存在
    public = resource_service.annotate_access_for_user(
        session=FakeSession(), public=_public(), user=user
    )
    assert public.owner_email is None
    assert public.owner_name is None


# ---------------------------------------------------------------------------
# list_all / list_by_user
# ---------------------------------------------------------------------------


def test_list_all_wraps_errors(monkeypatch) -> None:
    def boom(**_kw):
        raise RuntimeError("pve down")

    monkeypatch.setattr(
        resource_service.proxmox_service, "list_all_resources_with_unreachable", boom
    )
    with pytest.raises(ProxmoxError):
        resource_service.list_all(session=FakeSession())


def test_list_by_user_wraps_errors(monkeypatch) -> None:
    def boom(*, session, user_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(resource_service.resource_repo, "get_resources_by_user", boom)
    with pytest.raises(ProxmoxError):
        resource_service.list_by_user(session=FakeSession(), user_id=uuid.uuid4())


def test_list_by_user_shared_taught_and_pending(monkeypatch) -> None:
    user_id = uuid.uuid4()
    student_id = uuid.uuid4()
    class_id = uuid.uuid4()
    owned = _db_resource(vmid=100, user_id=user_id)
    shared = _db_resource(vmid=200, user_id=uuid.uuid4())
    taught = _db_resource(
        vmid=300,
        user_id=student_id,
        teaching_class_id=class_id,
        allocation_scope="teaching_class",
    )

    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_user",
        lambda *, session, user_id: [owned],
    )
    monkeypatch.setattr(
        resource_service.share_repo,
        "list_shares_for_user",
        lambda *, session, user_id: [
            SimpleNamespace(resource_vmid=200),
            SimpleNamespace(resource_vmid=100),
        ],
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_vmids",
        lambda *, session, vmids: {200: shared} if 200 in vmids else {},
    )
    monkeypatch.setattr(
        resource_service,
        "list_teaching_class_ids_owned_by",
        lambda *, session, user_id: [class_id],
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_teaching_classes",
        lambda *, session, teaching_class_ids: [taught, owned, shared],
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
        resource_service.proxmox_service,
        "list_all_resources",
        lambda: [
            {"vmid": 900, "template": 1},
            {"vmid": 100, "node": "pve1", "type": "qemu"},
            {"vmid": 200, "node": "pve1", "type": "qemu"},
            {"vmid": 300, "node": "pve1", "type": "lxc"},
            {"vmid": 400, "node": "pve1", "type": "qemu"},
        ],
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
            vmid=r["vmid"], name="vm", status="running", node=node, type=vm_type
        ),
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "list_booting_vmids", lambda nodes: set()
    )
    monkeypatch.setattr(
        deletion_service, "list_active_for_vmids", lambda *, session, vmids: {}
    )

    pending = [
        SimpleNamespace(vmid=100, resource_warning=None),
        SimpleNamespace(vmid=None, resource_warning=RESOURCE_DELETED_BY_USER_MARKER),
    ]
    session = FakeSession([pending, []])
    result = {
        p.vmid: p
        for p in resource_service.list_by_user(session=session, user_id=user_id)
    }

    assert set(result) == {100, 200, 300}
    assert result[200].access_role == "shared"
    assert result[300].access_role == "class_teacher"
    assert result[300].class_relation == "teacher"
    assert result[300].can_manage is True
    assert result[300].owner_name == "Student"
    assert result[100].access_role == "owner"


# ---------------------------------------------------------------------------
# 刪除流程小步驟
# ---------------------------------------------------------------------------


def test_cancel_open_spec_change_requests_logs_count(monkeypatch, caplog) -> None:
    calls = []
    monkeypatch.setattr(
        resource_service.spec_request_repo,
        "cancel_open_spec_change_requests_for_vmid",
        lambda **kw: calls.append(kw) or 2,
    )
    with caplog.at_level(
        logging.INFO, logger="app.services.resource.resource_service"
    ):
        resource_service._cancel_open_spec_change_requests(
            session=FakeSession(), vmid=1, marker="m"
        )
    assert len(calls) == 1
    assert calls[0]["vmid"] == 1
    assert calls[0]["comment"] == "m"
    # 包在 savepoint 裡：自行 commit 會提早結束外層的刪除收尾交易
    assert calls[0]["commit"] is False
    # 刪除收尾連套用鎖定期內的申請也要作廢
    assert calls[0]["cancel_in_flight"] is True
    # cancel_in_flight 時鎖定期不影響作廢判斷，不用傳 lock_minutes
    assert "lock_minutes" not in calls[0]
    assert "Cancelled 2 open spec change request(s) for vmid=1" in caplog.text


def test_cancel_open_spec_change_requests_no_log_when_none_cancelled(
    monkeypatch, caplog
) -> None:
    monkeypatch.setattr(
        resource_service.spec_request_repo,
        "cancel_open_spec_change_requests_for_vmid",
        lambda **kw: 0,
    )
    with caplog.at_level(
        logging.INFO, logger="app.services.resource.resource_service"
    ):
        resource_service._cancel_open_spec_change_requests(
            session=FakeSession(), vmid=1, marker="m"
        )
    assert "Cancelled" not in caplog.text


def test_restore_linked_request_noop_and_restore_failure() -> None:
    session = FakeSession()
    resource_service.restore_linked_request(session=session, snapshot=None)
    assert session.commits == 0

    class _Broken(FakeSession):
        def rollback(self):
            raise RuntimeError("rollback failed")

    # 失敗只記 warning，不往外拋
    resource_service._restore_after_failed_delete(
        session=_Broken(), snapshot={"request": object()}, vmid=1
    )


def test_cleanup_after_resource_removed_all_steps_fail(monkeypatch) -> None:
    # Gateway 規則清理失敗時要中止：資源列與 IP 都還在，重試時才找得到
    # 規則再同步一次，不可刪列或釋放 IP。
    def boom(*a, **kw):
        raise RuntimeError("step failed")

    monkeypatch.setattr(
        reverse_proxy_service, "remove_reverse_proxy_rules_for_vmid", boom
    )
    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", boom)
    released = []
    monkeypatch.setattr(
        ip_management_service, "release_ip", lambda s, v: released.append(v)
    )
    monkeypatch.setattr(
        resource_service.spec_request_repo,
        "cancel_open_spec_change_requests_for_vmid",
        lambda **kw: 0,
    )
    deleted = []
    monkeypatch.setattr(
        resource_service.resource_repo,
        "delete_resource",
        lambda *, session, vmid: deleted.append(vmid),
    )
    monkeypatch.setattr(
        resource_service, "_mark_class_reclaimed_if_empty", lambda **kw: None
    )
    with pytest.raises(RuntimeError, match="step failed"):
        resource_service._cleanup_after_resource_removed(
            session=FakeSession(), vmid=5, teaching_class_id=None, marker="m"
        )
    assert deleted == []
    assert released == []


def test_cleanup_after_resource_removed_clears_batch_refs(monkeypatch) -> None:
    monkeypatch.setattr(
        reverse_proxy_service, "remove_reverse_proxy_rules_for_vmid", lambda s, v: None
    )
    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", lambda s, v: None)
    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    monkeypatch.setattr(
        resource_service.batch_provision_repo,
        "clear_task_vmid_references",
        lambda *, session, vmid, commit: 3,
    )
    monkeypatch.setattr(
        resource_service.spec_request_repo,
        "cancel_open_spec_change_requests_for_vmid",
        lambda **kw: 0,
    )
    monkeypatch.setattr(
        resource_service.resource_repo, "delete_resource", lambda *, session, vmid: None
    )
    reclaimed = []
    monkeypatch.setattr(
        resource_service,
        "_mark_class_reclaimed_if_empty",
        lambda *, session, teaching_class_id, late_join: reclaimed.append(
            (teaching_class_id, late_join)
        ),
    )
    resource_service._cleanup_after_resource_removed(
        session=FakeSession(), vmid=5, teaching_class_id=None, marker="m"
    )
    # 查不到資源列（假 session）就不是補加學生的機器
    assert reclaimed == [(None, False)]


def test_cleanup_ip_release_failure_aborts_before_row_delete(monkeypatch) -> None:
    # IP 釋放失敗時資源列還在，重試時才有機會釋放。
    monkeypatch.setattr(
        reverse_proxy_service, "remove_reverse_proxy_rules_for_vmid", lambda s, v: None
    )
    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", lambda s, v: None)

    def boom(s, v):
        raise RuntimeError("ip release failed")

    monkeypatch.setattr(ip_management_service, "release_ip", boom)
    deleted = []
    monkeypatch.setattr(
        resource_service.resource_repo,
        "delete_resource",
        lambda *, session, vmid: deleted.append(vmid),
    )
    with pytest.raises(RuntimeError, match="ip release failed"):
        resource_service._cleanup_after_resource_removed(
            session=FakeSession(), vmid=5, teaching_class_id=None, marker="m"
        )
    assert deleted == []


def test_mark_class_reclaimed_if_empty(monkeypatch) -> None:
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    # 沒有班級
    resource_service._mark_class_reclaimed_if_empty(
        session=FakeSession(), teaching_class_id=None
    )
    # 班級不存在
    missing = FakeSession()
    resource_service._mark_class_reclaimed_if_empty(
        session=missing, teaching_class_id=uuid.uuid4()
    )
    assert missing.commits == 0

    remaining: dict[str, list] = {"rows": [object()]}
    asked: list[bool] = []

    def class_machines(*, session, teaching_class_id, include_trashed=False):
        asked.append(include_trashed)
        return remaining["rows"]

    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resources_by_teaching_class",
        class_machines,
    )
    cid = uuid.uuid4()
    active = SimpleNamespace(
        status=TeachingClassStatus.active, updated_at=None, resources_reclaimed_at=None
    )
    session = FakeSession(get_map={cid: active})
    resource_service._mark_class_reclaimed_if_empty(
        session=session, teaching_class_id=cid
    )
    assert active.status == TeachingClassStatus.partial_failed
    assert active.resources_reclaimed_at is None
    assert session.commits == 1

    remaining["rows"] = []
    archived = SimpleNamespace(
        status=TeachingClassStatus.archived,
        updated_at=None,
        resources_reclaimed_at=None,
    )
    session = FakeSession(get_map={cid: archived})
    resource_service._mark_class_reclaimed_if_empty(
        session=session, teaching_class_id=cid
    )
    assert archived.status == TeachingClassStatus.archived
    assert archived.resources_reclaimed_at == NOW
    assert session.commits == 1
    # 資源回收桶裡的班級機器還在 PVE 上，也要算進「還沒回收完」
    assert asked == [True, True]

    # 未封存班級清空時不寫回收時間，舊版寫入的殘值也要清掉
    active_empty = SimpleNamespace(
        status=TeachingClassStatus.active,
        updated_at=None,
        resources_reclaimed_at=NOW,
    )
    session = FakeSession(get_map={cid: active_empty})
    resource_service._mark_class_reclaimed_if_empty(
        session=session, teaching_class_id=cid
    )
    assert active_empty.status == TeachingClassStatus.partial_failed
    assert active_empty.resources_reclaimed_at is None
    assert session.commits == 1


def test_ensure_stopped_before_delete_graceful_failure_falls_back(monkeypatch) -> None:
    actions = []

    def control(node, vmid, rtype, action):
        actions.append(action)
        if action == "shutdown":
            raise RuntimeError("agent missing")

    monkeypatch.setattr(resource_service.proxmox_service, "control", control)
    monkeypatch.setattr(resource_service, "_wait_until_stopped", lambda *a, **kw: True)
    with operation_lease_service.lease(FakeSession(), 1, "delete"):
        resource_service._ensure_stopped_before_delete("n", 1, "qemu", force=False)
    assert actions == ["shutdown", "stop"]


def test_hard_stop_rechecks_lease_after_takeover(monkeypatch) -> None:
    session = FakeSession()
    actions: list[str] = []

    with operation_lease_service.lease(session, 1, "delete") as owner:
        def control(node, vmid, rtype, action):
            actions.append(action)
            if action == "shutdown":
                operation_lease_service.release(session, 1, "delete", owner)
                assert operation_lease_service.acquire(
                    session, 1, "snapshot", "new-owner", 60
                )
                raise RuntimeError("agent missing")

        monkeypatch.setattr(resource_service.proxmox_service, "control", control)
        monkeypatch.setattr(
            resource_service, "_wait_until_stopped", lambda *a, **kw: True
        )
        try:
            with pytest.raises(ConflictError):
                resource_service._ensure_stopped_before_delete(
                    "n", 1, "qemu", force=False
                )
            assert actions == ["shutdown"]
        finally:
            operation_lease_service.release(session, 1, "snapshot", "new-owner")


def test_delete_lease_error_does_not_fall_back_to_hard_stop(monkeypatch) -> None:
    session = FakeSession()
    actions: list[str] = []
    real_ensure = operation_lease_service.ensure_current_owner
    calls = 0

    def fail_first_renewal(*args: Any, **kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("renewal failed", {}, Exception("db down"))
        real_ensure(*args, **kwargs)

    monkeypatch.setattr(
        operation_lease_service, "ensure_current_owner", fail_first_renewal
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action: actions.append(action),
    )
    monkeypatch.setattr(
        resource_service, "_wait_until_stopped", lambda *a, **kw: True
    )

    with operation_lease_service.lease(session, 1, "delete"):
        with pytest.raises(OperationalError, match="renewal failed"):
            resource_service._ensure_stopped_before_delete(
                "n", 1, "qemu", force=False
            )

    assert actions == []


def test_delete_unexpected_error_wrapped(monkeypatch) -> None:
    _patch_get_resource(monkeypatch, None)
    with pytest.raises(ProxmoxError):
        resource_service.delete(
            session=FakeSession(), vmid=1, resource_info={}, user_id=uuid.uuid4()
        )


def test_delete_skips_pve_delete_when_vm_already_gone(monkeypatch) -> None:
    # PVE 機器已刪、只剩資料庫收尾沒做完時，重試應直接走收尾，
    # 不可再對不存在的機器送刪除、不可還原申請單。
    _patch_get_resource(monkeypatch, None)
    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **kw: None
    )
    monkeypatch.setattr(
        resource_service, "_restore_after_failed_delete", lambda **kw: pytest.fail("不應還原申請單")
    )

    def get_status(*a, **k):
        raise ProxmoxError("VM not found")

    def find_resource(vmid, *, strict=False):
        assert strict is True
        raise NotFoundError(f"Resource {vmid} not found")

    deleted = []
    monkeypatch.setattr(resource_service.proxmox_service, "get_status", get_status)
    monkeypatch.setattr(resource_service.proxmox_service, "find_resource", find_resource)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "delete_resource",
        lambda *a, **k: deleted.append(a),
    )
    cleaned = []
    monkeypatch.setattr(
        resource_service,
        "_cleanup_after_resource_removed",
        lambda **kw: cleaned.append(kw),
    )
    monkeypatch.setattr(resource_service, "_purge_backups_best_effort", lambda **kw: None)
    audited = []
    monkeypatch.setattr(
        resource_service.audit_service, "log_action", lambda **kw: audited.append(kw)
    )

    result = resource_service.delete(
        session=FakeSession(),
        vmid=7,
        resource_info={"node": "n", "type": "qemu", "name": "vm", "status": "running"},
        user_id=uuid.uuid4(),
    )

    assert deleted == []
    assert cleaned and cleaned[0]["vmid"] == 7
    assert audited
    assert "deleted successfully" in result["message"]


def test_delete_falls_through_to_cleanup_when_delete_reports_vm_gone(monkeypatch) -> None:
    # 刪除送出後 PVE 回報機器已不存在（前一次已刪完）：嚴格確認後
    # 直接走收尾，不可還原申請單。
    _patch_get_resource(monkeypatch, None)
    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **kw: None
    )
    monkeypatch.setattr(
        resource_service, "_restore_after_failed_delete", lambda **kw: pytest.fail("不應還原申請單")
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "get_status", lambda *a, **k: {"status": "stopped"}
    )

    def find_resource(vmid, *, strict=False):
        raise NotFoundError(f"Resource {vmid} not found")

    def delete_resource(*a, **k):
        raise ProxmoxError("VM not found")

    monkeypatch.setattr(resource_service.proxmox_service, "find_resource", find_resource)
    monkeypatch.setattr(resource_service.proxmox_service, "delete_resource", delete_resource)
    cleaned = []
    monkeypatch.setattr(
        resource_service,
        "_cleanup_after_resource_removed",
        lambda **kw: cleaned.append(kw),
    )
    monkeypatch.setattr(resource_service, "_purge_backups_best_effort", lambda **kw: None)
    monkeypatch.setattr(resource_service.audit_service, "log_action", lambda **kw: None)

    result = resource_service.delete(
        session=FakeSession(),
        vmid=8,
        resource_info={"node": "n", "type": "qemu", "name": "vm"},
        user_id=uuid.uuid4(),
    )

    assert cleaned and cleaned[0]["vmid"] == 8
    assert "deleted successfully" in result["message"]


# ---------------------------------------------------------------------------
# config / control / stats / spec
# ---------------------------------------------------------------------------


def test_get_config_filters_and_wraps(monkeypatch) -> None:
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_config",
        lambda node, vmid, rtype: {
            "cores": 2,
            "scsi0": "local:vm-1-disk-0",
            "net0": "virtio=AA",
            "netx": "nope",
            "cipassword": "secret",
            "sshkeys": "k",
        },
    )
    cfg = resource_service.get_config(
        vmid=1, resource_info={"node": "n", "type": "qemu"}
    )
    assert cfg == {"cores": 2, "scsi0": "local:vm-1-disk-0", "net0": "virtio=AA"}

    with pytest.raises(ProxmoxError):
        resource_service.get_config(vmid=1, resource_info={})


def test_control_invalid_action() -> None:
    with pytest.raises(BadRequestError):
        resource_service.control(
            session=FakeSession(),
            vmid=1,
            action="explode",
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
        )


@pytest.fixture
def control_env(monkeypatch):
    calls: dict[str, list] = {"ssh": [], "auto": [], "audit": [], "fw": []}
    monkeypatch.setattr(resource_service, "_enforce_start_window", lambda **kw: None)
    monkeypatch.setattr(resource_service.proxmox_service, "control", lambda *a: None)
    monkeypatch.setattr(
        resource_service.guest_ssh_login,
        "schedule_after_start",
        lambda node, vmid, rtype: calls["ssh"].append(vmid),
    )
    monkeypatch.setattr(
        resource_service.firewall_service,
        "ensure_firewall_enabled",
        lambda node, vmid, rtype: calls["fw"].append(vmid),
    )
    monkeypatch.setattr(
        resource_service.firewall_service,
        "ensure_platform_ssh_rule",
        lambda session, node, vmid, rtype: calls["fw"].append(("ssh", vmid)),
    )
    monkeypatch.setattr(
        resource_service, "_set_auto_stop_for_user_start", lambda **kw: None
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "set_auto_stop",
        lambda **kw: calls["auto"].append(kw),
    )
    monkeypatch.setattr(
        resource_service.audit_service,
        "log_action",
        lambda **kw: calls["audit"].append(kw["action"]),
    )
    return calls


def test_control_start_qemu_schedules_guest_ssh(control_env) -> None:
    out = resource_service.control(
        session=FakeSession(),
        vmid=7,
        action="start",
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
    )
    assert out["message"] == "Resource 7 start"
    assert control_env["ssh"] == [7]
    assert control_env["fw"] == [7, ("ssh", 7)]
    assert control_env["audit"] == ["resource_start"]


@pytest.mark.parametrize("action", ["start", "reboot", "reset"])
def test_control_refuses_to_boot_template_source(
    monkeypatch, control_env, action: str
) -> None:
    # 平台範本的母機在 PVE 端是一般機器，開機會改到範本內容
    powered: list[tuple] = []
    monkeypatch.setattr(
        resource_service.proxmox_service, "control", lambda *a: powered.append(a)
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "platform_template_vmids", lambda: {213}
    )
    with pytest.raises(ConflictError):
        resource_service.control(
            session=FakeSession(),
            vmid=213,
            action=action,
            resource_info={"node": "n", "type": "lxc"},
            user_id=uuid.uuid4(),
        )
    assert powered == []


def test_control_still_stops_template_source(monkeypatch, control_env) -> None:
    # 被誤開的母機要能從平台關掉
    _patch_get_resource(monkeypatch, None)
    powered: list[tuple] = []
    monkeypatch.setattr(
        resource_service.proxmox_service, "control", lambda *a: powered.append(a)
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "platform_template_vmids", lambda: {213}
    )
    resource_service.control(
        session=FakeSession(),
        vmid=213,
        action="shutdown",
        resource_info={"node": "n", "type": "lxc"},
        user_id=uuid.uuid4(),
    )
    assert powered == [("n", 213, "lxc", "shutdown")]


def _isolated_session():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    return Session(engine)


@pytest.mark.parametrize("action", ["start", "reboot", "reset"])
def test_control_refuses_to_boot_converting_template(
    monkeypatch, control_env, action: str
) -> None:
    # 正在轉成範本的母機不在 platform_template_vmids（只認 ready／updating），
    # 但開機會讓 cloud-init 重新初始化，轉換任務卻會把範本標成 ready。
    session = _isolated_session()
    session.add(
        VMTemplate(
            pve_vmid=213,
            name="converting",
            node="n",
            resource_type="lxc",
            status=VMTemplateStatus.creating,
        )
    )
    session.commit()
    powered: list[tuple] = []
    monkeypatch.setattr(
        resource_service.proxmox_service, "control", lambda *a: powered.append(a)
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "platform_template_vmids", lambda: set()
    )
    with pytest.raises(ConflictError):
        resource_service.control(
            session=session,
            vmid=213,
            action=action,
            resource_info={"node": "n", "type": "lxc"},
            user_id=uuid.uuid4(),
        )
    assert powered == []


def test_control_still_stops_converting_template(monkeypatch, control_env) -> None:
    # 被誤開的轉換中母機要能從平台關掉
    session = _isolated_session()
    session.add(
        VMTemplate(
            pve_vmid=213,
            name="converting",
            node="n",
            resource_type="lxc",
            status=VMTemplateStatus.creating,
        )
    )
    session.commit()
    powered: list[tuple] = []
    monkeypatch.setattr(
        resource_service.proxmox_service, "control", lambda *a: powered.append(a)
    )
    monkeypatch.setattr(
        resource_service.proxmox_service, "platform_template_vmids", lambda: set()
    )
    resource_service.control(
        session=session,
        vmid=213,
        action="shutdown",
        resource_info={"node": "n", "type": "lxc"},
        user_id=uuid.uuid4(),
    )
    assert powered == [("n", 213, "lxc", "shutdown")]


def test_control_releases_read_transaction_before_pve(monkeypatch, control_env) -> None:
    # 等 PVE 任務期間外層交易不能抱著連線：租約的續約另開連線，
    # 整班同時開機時兩條連線會把 PgBouncer 的 server 連線占滿。
    session = _isolated_session()
    in_transaction_at_pve: list[bool] = []

    def record_control(*args):
        in_transaction_at_pve.append(session.in_transaction())

    monkeypatch.setattr(resource_service.proxmox_service, "control", record_control)
    monkeypatch.setattr(
        resource_service.proxmox_service, "platform_template_vmids", lambda: set()
    )
    resource_service.control(
        session=session,
        vmid=7,
        action="start",
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
    )
    assert in_transaction_at_pve == [False]


def test_ensure_lxc_platform_key_releases_read_transaction_before_ssh(
    monkeypatch,
) -> None:
    # 讀完金鑰後要先放掉外層交易再送 SSH，不要在等待期間抱著連線。
    session = _isolated_session()
    user = User(
        email="lxc-key@example.com", hashed_password="x", role=UserRole.student
    )
    session.add(user)
    session.commit()
    session.refresh(user)
    session.add(
        Resource(
            vmid=55,
            user_id=user.id,
            environment_type="lab",
            ssh_public_key="ssh-ed25519 AAAATEST",
            created_at=datetime.now(UTC),
        )
    )
    session.commit()
    in_transaction_at_ssh: list[bool] = []

    def record_sync(node, vmid, public_key):
        in_transaction_at_ssh.append(session.in_transaction())
        return True

    monkeypatch.setattr(
        clone_service, "inject_lxc_platform_key", record_sync
    )
    assert (
        resource_service.ensure_lxc_platform_key(
            session=session, node="n", vmid=55
        )
        is True
    )
    assert in_transaction_at_ssh == [False]


def test_control_unexpected_error_wrapped(monkeypatch, control_env) -> None:
    def boom(*a):
        raise RuntimeError("pve error: SQL [SELECT secret]")

    monkeypatch.setattr(resource_service.proxmox_service, "control", boom)
    with pytest.raises(ProxmoxError) as exc_info:
        resource_service.control(
            session=FakeSession(),
            vmid=7,
            action="stop",
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
        )
    # 例外原文（SQL／連線細節）不可外洩，改回在地化的通用訊息
    assert "pve error" not in exc_info.value.message
    assert "SELECT" not in exc_info.value.message
    assert exc_info.value.message == t(
        "resource.controlFailed",
        vmid=7,
        action=t("resource.action.stop"),
    )
    assert "stop" not in exc_info.value.message


def test_control_start_writes_auto_stop_before_pve_control(
    monkeypatch, control_env
) -> None:
    order: list[str] = []
    monkeypatch.setattr(
        resource_service,
        "_set_auto_stop_for_user_start",
        lambda **kw: order.append("auto_stop"),
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "control",
        lambda *a: order.append("pve"),
    )

    resource_service.control(
        session=FakeSession(),
        vmid=7,
        action="start",
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
    )

    # 期限必須在送出開機之前寫好，且只寫一次
    assert order == ["auto_stop", "pve"]


def test_control_start_timeout_keeps_pre_written_auto_stop(
    monkeypatch, control_env
) -> None:
    previous = datetime(2026, 10, 14, 15, 0, tzinfo=UTC)
    auto_writes: list[int] = []
    monkeypatch.setattr(
        resource_service,
        "_set_auto_stop_for_user_start",
        lambda **kw: auto_writes.append(1),
    )
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: SimpleNamespace(
            auto_stop_at=previous, auto_stop_reason="practice_quota"
        ),
    )

    def _timeout(*a):
        raise TimeoutError("PVE task did not finish within 300s")

    monkeypatch.setattr(resource_service.proxmox_service, "control", _timeout)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "running"},
    )

    with pytest.raises(ProxmoxError):
        resource_service.control(
            session=FakeSession(),
            vmid=7,
            action="start",
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
        )

    # 等待逾時但機器已在跑：開機前已寫好期限，且不能被還原掉
    assert auto_writes == [1]
    assert control_env["auto"] == []


def test_control_start_failure_restores_previous_auto_stop_when_stopped(
    monkeypatch, control_env
) -> None:
    previous = datetime(2026, 10, 14, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: SimpleNamespace(
            auto_stop_at=previous, auto_stop_reason="practice_quota"
        ),
    )

    def _rejected(*a):
        raise ProxmoxError("start rejected")

    monkeypatch.setattr(resource_service.proxmox_service, "control", _rejected)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )

    with pytest.raises(ProxmoxError, match="start rejected"):
        resource_service.control(
            session=FakeSession(),
            vmid=7,
            action="start",
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
        )

    assert len(control_env["auto"]) == 1
    assert control_env["auto"][0]["auto_stop_at"] == previous
    assert control_env["auto"][0]["auto_stop_reason"] == "practice_quota"


def test_control_start_timeout_keeps_auto_stop_even_when_status_stopped(
    monkeypatch, control_env
) -> None:
    # 逾時時任務可能還在 PVE 上跑，get_status 回 stopped 不能證明機器不會開起來
    previous = datetime(2026, 10, 14, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: SimpleNamespace(
            auto_stop_at=previous, auto_stop_reason="practice_quota"
        ),
    )

    def _timeout(*a):
        raise TimeoutError("PVE task did not finish within 300s")

    monkeypatch.setattr(resource_service.proxmox_service, "control", _timeout)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )

    with pytest.raises(ProxmoxError):
        resource_service.control(
            session=FakeSession(),
            vmid=7,
            action="start",
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
        )

    assert control_env["auto"] == []


def test_control_start_unresolved_keeps_auto_stop_even_when_status_stopped(
    monkeypatch, control_env
) -> None:
    # 有未結任務時同樣保留期限：任務可能隨後開機，事後才補寫就來不及了
    previous = datetime(2026, 10, 14, 15, 0, tzinfo=UTC)
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: SimpleNamespace(
            auto_stop_at=previous, auto_stop_reason="practice_quota"
        ),
    )
    monkeypatch.setattr(
        operation_lease_service, "has_unresolved_tasks", lambda: True
    )

    def _rejected(*a):
        raise ProxmoxError("start rejected")

    monkeypatch.setattr(resource_service.proxmox_service, "control", _rejected)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )

    with pytest.raises(ProxmoxError, match="start rejected"):
        resource_service.control(
            session=FakeSession(),
            vmid=7,
            action="start",
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
        )

    assert control_env["auto"] == []


def test_control_shutdown_keeps_practice_quota_auto_stop(
    monkeypatch, control_env
) -> None:
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: SimpleNamespace(auto_stop_reason="practice_quota"),
    )

    resource_service.control(
        session=FakeSession(),
        vmid=7,
        action="shutdown",
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
    )

    # guest 可能忽略 ACPI，送出關機不等於已停止，期限不可提早清掉
    assert control_env["auto"] == []


def test_control_shutdown_timeout_is_treated_as_submitted(
    monkeypatch, control_env
) -> None:
    """關機等到上限還在跑是「已送出」，不可回報失敗或清掉自動關機期限。"""

    def _still_running(*a):
        raise TimeoutError("PVE task did not finish within 10s")

    monkeypatch.setattr(resource_service.proxmox_service, "control", _still_running)

    out = resource_service.control(
        session=FakeSession(),
        vmid=7,
        action="shutdown",
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
    )

    assert out["message"] == "Resource 7 shutdown"
    assert control_env["auto"] == []
    assert control_env["audit"] == ["resource_shutdown"]


def test_control_stop_clears_practice_quota_auto_stop(
    monkeypatch, control_env
) -> None:
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda **kw: SimpleNamespace(auto_stop_reason="practice_quota"),
    )

    resource_service.control(
        session=FakeSession(),
        vmid=7,
        action="stop",
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
    )

    assert len(control_env["auto"]) == 1
    assert control_env["auto"][0]["auto_stop_at"] is None
    assert control_env["auto"][0]["auto_stop_reason"] is None


def test_control_app_error_passes_through_unwrapped(
    monkeypatch, control_env
) -> None:
    def _busy(*a):
        raise ConflictError("套用作業正在進行中")

    monkeypatch.setattr(resource_service.proxmox_service, "control", _busy)
    with pytest.raises(ConflictError, match="套用作業正在進行中"):
        resource_service.control(
            session=FakeSession(),
            vmid=7,
            action="stop",
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
        )


def test_get_current_stats(monkeypatch) -> None:
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {
            "cpu": 0.5,
            "maxcpu": 4,
            "mem": 1,
            "status": "running",
        },
    )
    stats = resource_service.get_current_stats(
        vmid=1, resource_info={"node": "n", "type": "qemu"}
    )
    assert stats["maxcpu"] == 4
    assert stats["status"] == "running"
    with pytest.raises(ProxmoxError):
        resource_service.get_current_stats(vmid=1, resource_info={})


def test_get_rrd_stats(monkeypatch) -> None:
    with pytest.raises(BadRequestError):
        resource_service.get_rrd_stats(vmid=1, resource_info={}, timeframe="decade")
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_rrd_data",
        lambda node, vmid, rtype, tf: [{"time": 1, "tf": tf}],
    )
    assert resource_service.get_rrd_stats(
        vmid=1, resource_info={"node": "n", "type": "qemu"}, timeframe="hour"
    ) == [{"time": 1, "tf": "hour"}]
    with pytest.raises(ProxmoxError):
        resource_service.get_rrd_stats(vmid=1, resource_info={}, timeframe="day")

    def bad_request(node, vmid, rtype, tf):
        raise BadRequestError("bad timeframe upstream")

    monkeypatch.setattr(resource_service.proxmox_service, "get_rrd_data", bad_request)
    with pytest.raises(BadRequestError):
        resource_service.get_rrd_stats(
            vmid=1, resource_info={"node": "n", "type": "qemu"}, timeframe="week"
        )


@pytest.fixture
def spec_env(monkeypatch):
    calls: dict[str, Any] = {
        "config": [],
        "resize": [],
        "audit": [],
        "current_specs": {"cpu": 2, "memory": 2048, "disk": 20},
        # 機器在 PVE 上的 config：direct_update_spec 靠它找要放大的開機磁碟
        "vm_config": {"scsi0": "local-lvm:vm-1-disk-0,size=20G"},
    }
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_current_specs",
        lambda *_args, **_kwargs: dict(calls["current_specs"]),
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "get_config",
        lambda node, vmid, rtype, *, current=False: calls["vm_config"],
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "update_config",
        lambda node, vmid, rtype, **kw: calls["config"].append(kw),
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "resize_disk",
        lambda node, vmid, rtype, disk, size: calls["resize"].append((disk, size)),
    )
    monkeypatch.setattr(
        resource_service.audit_service,
        "log_action",
        lambda **kw: calls["audit"].append(kw["details"]),
    )
    return calls


def test_direct_update_spec_all_fields_qemu(spec_env) -> None:
    out = resource_service.direct_update_spec(
        session=FakeSession(),
        vmid=1,
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
        cores=4,
        memory=2048,
        requested_disk=30,
    )
    assert spec_env["config"] == [{"cores": 4, "memory": 2048}]
    assert spec_env["resize"] == [("scsi0", "+10G")]
    assert "Disk: +10G" in out["message"]


def test_direct_update_spec_lowers_balloon_with_memory_when_balloon_exceeds_new_memory(
    spec_env,
) -> None:
    # balloon 大於新 memory 時 PVE 會拒絕整筆設定，必須和 memory
    # 放在同一筆 update_config 裡一併降到新 memory。
    spec_env["vm_config"] = {"balloon": "8192"}
    resource_service.direct_update_spec(
        session=FakeSession(),
        vmid=1,
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
        memory=2048,
    )
    assert spec_env["config"] == [{"memory": 2048, "balloon": 2048}]


def test_direct_update_spec_keeps_balloon_out_when_not_above_new_memory(
    spec_env,
) -> None:
    spec_env["vm_config"] = {"balloon": "1024"}
    resource_service.direct_update_spec(
        session=FakeSession(),
        vmid=1,
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
        memory=2048,
    )
    assert spec_env["config"] == [{"memory": 2048}]

    spec_env["config"].clear()
    spec_env["vm_config"] = {}
    resource_service.direct_update_spec(
        session=FakeSession(),
        vmid=1,
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
        memory=4096,
    )
    assert spec_env["config"] == [{"memory": 4096}]


def test_direct_update_spec_does_not_read_balloon_for_lxc(spec_env, monkeypatch) -> None:
    reads: list = []

    def counting_get_config(node, vmid, rtype, *, current=False):
        reads.append((node, vmid, rtype))
        return dict(spec_env["vm_config"])

    monkeypatch.setattr(
        resource_service.proxmox_service, "get_config", counting_get_config
    )
    resource_service.direct_update_spec(
        session=FakeSession(),
        vmid=1,
        resource_info={"node": "n", "type": "lxc"},
        user_id=uuid.uuid4(),
        memory=1024,
    )
    assert reads == []
    assert spec_env["config"] == [{"memory": 1024}]


def test_direct_update_spec_does_not_read_balloon_for_cpu_only(
    spec_env, monkeypatch
) -> None:
    reads: list = []

    def counting_get_config(node, vmid, rtype, *, current=False):
        reads.append((node, vmid, rtype))
        return dict(spec_env["vm_config"])

    monkeypatch.setattr(
        resource_service.proxmox_service, "get_config", counting_get_config
    )
    resource_service.direct_update_spec(
        session=FakeSession(),
        vmid=1,
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
        cores=4,
    )
    assert reads == []
    assert spec_env["config"] == [{"cores": 4}]


def test_direct_update_spec_balloon_read_failure_writes_nothing(
    spec_env, monkeypatch
) -> None:
    def failing_get_config(node, vmid, rtype, *, current=False):
        raise RuntimeError("PVE config unavailable")

    monkeypatch.setattr(
        resource_service.proxmox_service, "get_config", failing_get_config
    )
    with pytest.raises(ProxmoxError):
        resource_service.direct_update_spec(
            session=FakeSession(),
            vmid=1,
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
            cores=4,
            memory=1024,
        )
    assert spec_env["config"] == []
    assert spec_env["resize"] == []
    assert spec_env["audit"] == []


def test_direct_update_spec_resizes_the_boot_disk_when_it_is_not_scsi0(
    spec_env,
) -> None:
    # Windows 沒裝 VirtIO 驅動的機器：開機磁碟在 sata0，另掛驅動光碟
    spec_env["vm_config"] = {
        "sata0": "local-lvm:vm-1-disk-0,size=60G",
        "ide2": "local:iso/virtio-win.iso,media=cdrom",
    }
    spec_env["current_specs"]["disk"] = 60
    resource_service.direct_update_spec(
        session=FakeSession(),
        vmid=1,
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
        requested_disk=70,
    )
    assert spec_env["resize"] == [("sata0", "+10G")]


def test_direct_update_spec_rejects_vm_without_boot_disk_before_any_change(
    spec_env,
) -> None:
    spec_env["vm_config"] = {"cores": 2, "net0": "virtio=AA:BB:CC:DD:EE:FF"}
    with pytest.raises(ProxmoxError):
        resource_service.direct_update_spec(
            session=FakeSession(),
            vmid=1,
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
            cores=4,
            requested_disk=30,
        )
    assert spec_env["resize"] == []
    assert spec_env["config"] == []  # 找不到磁碟就整筆不做，不留下只改了 CPU 的機器
    assert spec_env["audit"] == []


def test_direct_update_spec_container_resizes_rootfs(spec_env) -> None:
    spec_env["vm_config"] = {"rootfs": "local-lvm:subvol-1-disk-0,size=8G"}
    spec_env["current_specs"]["disk"] = 8
    resource_service.direct_update_spec(
        session=FakeSession(),
        vmid=1,
        resource_info={"node": "n", "type": "lxc"},
        user_id=uuid.uuid4(),
        requested_disk=13,
    )
    assert spec_env["resize"] == [("rootfs", "+5G")]


def test_direct_update_spec_errors(spec_env) -> None:
    with pytest.raises(BadRequestError):
        resource_service.direct_update_spec(
            session=FakeSession(),
            vmid=1,
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
        )
    with pytest.raises(ProxmoxError):
        resource_service.direct_update_spec(
            session=FakeSession(),
            vmid=1,
            resource_info={},
            user_id=uuid.uuid4(),
            cores=1,
        )


def test_direct_update_spec_releases_allocation_lock_before_pve_ops(
    spec_env, monkeypatch
) -> None:
    # 容量分配鎖只護檢查開放申請那段：commit 放鎖必須發生在
    # update_config／resize_disk 之前。
    events: list[str] = []

    class _TrackingSession(FakeSession):
        def commit(self) -> None:
            events.append("commit")
            super().commit()

    monkeypatch.setattr(
        resource_service.pending_capacity,
        "lock_allocation",
        lambda session: events.append("lock"),
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "update_config",
        lambda node, vmid, rtype, **kw: events.append("update_config"),
    )
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "resize_disk",
        lambda node, vmid, rtype, disk, size: events.append("resize_disk"),
    )

    resource_service.direct_update_spec(
        session=_TrackingSession(),
        vmid=1,
        resource_info={"node": "n", "type": "qemu"},
        user_id=uuid.uuid4(),
        cores=4,
        requested_disk=30,
    )

    assert events.index("lock") < events.index("commit") < events.index("update_config")
    assert events.index("commit") < events.index("resize_disk")


def test_direct_update_spec_resize_failure_audits_partial_change(
    spec_env, monkeypatch
) -> None:
    # CPU／記憶體已寫入、磁碟放大失敗時，要先記部分生效的稽核，
    # 錯誤訊息也要說明已生效的部分。
    def boom_resize(node, vmid, rtype, disk, size):
        raise ProxmoxError("storage full")

    monkeypatch.setattr(resource_service.proxmox_service, "resize_disk", boom_resize)

    with pytest.raises(ProxmoxError) as exc_info:
        resource_service.direct_update_spec(
            session=FakeSession(),
            vmid=1,
            resource_info={"node": "n", "type": "qemu"},
            user_id=uuid.uuid4(),
            cores=4,
            memory=4096,
            requested_disk=30,
        )

    assert spec_env["config"] == [{"cores": 4, "memory": 4096}]
    assert len(spec_env["audit"]) == 1
    assert "partial" in spec_env["audit"][0]
    assert "CPU: 4 cores" in spec_env["audit"][0]
    # 使用者訊息的已生效清單要本地化，不可帶入英文 changes
    assert t("resource.specChange.cpu", cores=4) in exc_info.value.message
    assert "CPU: 4 cores" not in exc_info.value.message


# ---------------------------------------------------------------------------
# auto-stop / session
# ---------------------------------------------------------------------------


@pytest.fixture
def autostop_env(monkeypatch):
    state: dict[str, Any] = {"resource": None, "request": None, "in_window": False}
    calls: list[dict] = []
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(resource_service, "get_schedule_policy", _session_policy)
    monkeypatch.setattr(
        resource_service.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: state["resource"],
    )
    monkeypatch.setattr(
        resource_service.resource_repo, "set_auto_stop", lambda **kw: calls.append(kw)
    )
    monkeypatch.setattr(
        resource_service.vm_request_repo,
        "get_window_request_for_vmid",
        lambda *, session, vmid, source_request_id: state["request"],
    )
    monkeypatch.setattr(
        resource_service, "is_in_window", lambda start, end, now: state["in_window"]
    )
    return state, calls


def test_set_auto_stop_in_class_window(autostop_env) -> None:
    state, calls = autostop_env
    job_id = uuid.uuid4()
    state["resource"] = _db_resource(
        teaching_class_id=uuid.uuid4(), batch_job_id=job_id
    )
    state["in_window"] = True
    window_end = NOW + timedelta(hours=1)
    job = SimpleNamespace(next_window_start=NOW, next_window_end=window_end)
    resource_service._set_auto_stop_for_user_start(
        session=FakeSession(get_map={job_id: job}), vmid=1
    )
    assert calls == [
        {
            "session": calls[0]["session"],
            "vmid": 1,
            "auto_stop_at": window_end,
            "auto_stop_reason": "window_grace",
        }
    ]


def test_set_auto_stop_in_request_window_keeps_grace(autostop_env) -> None:
    state, calls = autostop_env
    state["request"] = SimpleNamespace(next_window_start=NOW, next_window_end=NOW)
    state["in_window"] = True
    resource_service._set_auto_stop_for_user_start(session=FakeSession(), vmid=1)
    assert calls == []


def test_set_auto_stop_outside_window_uses_practice_quota(autostop_env) -> None:
    state, calls = autostop_env
    state["resource"] = _db_resource(
        teaching_class_id=uuid.uuid4(), batch_job_id=uuid.uuid4()
    )
    resource_service._set_auto_stop_for_user_start(session=FakeSession(), vmid=1)
    assert calls[0]["auto_stop_reason"] == "practice_quota"
    assert calls[0]["auto_stop_at"] == NOW + timedelta(hours=3)


def test_set_auto_stop_clamps_practice_quota_to_approved_window_end(
    autostop_env,
) -> None:
    """核准時段只剩 30 分鐘時，練習時段的自動關機不能排到時段結束之後。"""
    state, calls = autostop_env
    state["request"] = SimpleNamespace(
        next_window_start=None,
        next_window_end=None,
        end_at=NOW + timedelta(minutes=30),
    )
    resource_service._set_auto_stop_for_user_start(session=FakeSession(), vmid=1)
    assert calls[0]["auto_stop_reason"] == "practice_quota"
    assert calls[0]["auto_stop_at"] == NOW + timedelta(minutes=30)


def test_set_auto_stop_ignores_window_end_of_closed_request(autostop_env) -> None:
    """來源申請單已結案（機器刪除標記）時，開機檢查放行，自動關機也不能用
    它的 end_at 夾住：那個時間可能已過，寫進去下一輪排程就會立刻關機。"""
    state, calls = autostop_env
    state["request"] = SimpleNamespace(
        next_window_start=None,
        next_window_end=None,
        end_at=NOW - timedelta(hours=1),
        resource_warning=RESOURCE_DELETED_BY_USER_MARKER,
    )
    resource_service._set_auto_stop_for_user_start(session=FakeSession(), vmid=1)
    assert calls[0]["auto_stop_reason"] == "practice_quota"
    assert calls[0]["auto_stop_at"] == NOW + timedelta(hours=3)


def test_set_auto_stop_keeps_practice_quota_when_window_end_is_farther(
    autostop_env,
) -> None:
    """核准時段比練習時段還長時，自動關機仍是現在加練習時數。"""
    state, calls = autostop_env
    state["request"] = SimpleNamespace(
        next_window_start=None,
        next_window_end=None,
        end_at=NOW + timedelta(hours=5),
    )
    resource_service._set_auto_stop_for_user_start(session=FakeSession(), vmid=1)
    assert calls[0]["auto_stop_reason"] == "practice_quota"
    assert calls[0]["auto_stop_at"] == NOW + timedelta(hours=3)


def test_set_auto_stop_skips_practice_quota_for_admin_or_teacher_owner(
    autostop_env,
) -> None:
    """練習時段只管學生：管理員／老師自己的機器手動開機不該被排 3 小時後自動關機
    （2026-11-06 ntub 實測：管理員共享給學生的機器開機後出現「練習時間用完」）。"""
    state, calls = autostop_env
    for role in ("admin", "teacher"):
        owner_id = uuid.uuid4()
        state["resource"] = _db_resource(user_id=owner_id)
        session = FakeSession(get_map={owner_id: SimpleNamespace(role=role)})
        resource_service._set_auto_stop_for_user_start(session=session, vmid=1)
    assert calls == []


def test_set_auto_stop_applies_practice_quota_for_student_owner(autostop_env) -> None:
    state, calls = autostop_env
    owner_id = uuid.uuid4()
    state["resource"] = _db_resource(user_id=owner_id)
    session = FakeSession(get_map={owner_id: SimpleNamespace(role="student")})
    resource_service._set_auto_stop_for_user_start(session=session, vmid=1)
    assert calls[0]["auto_stop_reason"] == "practice_quota"


def test_set_auto_stop_applies_practice_quota_to_a_teacher_taking_the_class(
    autostop_env,
) -> None:
    """課堂機看的是「在這個班是不是學生」，不是帳號角色：老師在別人班上修課時，
    分到的課堂機跟其他學生一樣有練習時段。"""
    state, calls = autostop_env
    member_id, class_id = uuid.uuid4(), uuid.uuid4()
    state["resource"] = _db_resource(user_id=member_id, teaching_class_id=class_id)
    session = FakeSession(
        get_map={
            member_id: SimpleNamespace(role="teacher"),
            class_id: SimpleNamespace(owner_id=uuid.uuid4()),
        }
    )
    resource_service._set_auto_stop_for_user_start(session=session, vmid=1)
    assert [call["auto_stop_reason"] for call in calls] == ["practice_quota"]


def test_set_auto_stop_skips_practice_quota_for_the_class_owners_own_machine(
    autostop_env,
) -> None:
    """開這個班的老師自己那一套（示範機）不排練習時段，判斷只看班級擁有者是誰。"""
    state, calls = autostop_env
    owner_id, class_id = uuid.uuid4(), uuid.uuid4()
    state["resource"] = _db_resource(user_id=owner_id, teaching_class_id=class_id)
    session = FakeSession(get_map={class_id: SimpleNamespace(owner_id=owner_id)})
    resource_service._set_auto_stop_for_user_start(session=session, vmid=1)
    assert calls == []


def test_extend_session_rejections(monkeypatch) -> None:
    user_id = uuid.uuid4()
    _patch_get_resource(monkeypatch, None)
    with pytest.raises(BadRequestError, match="not found"):
        resource_service.extend_session(session=FakeSession(), vmid=1, user_id=user_id)

    _patch_get_resource(monkeypatch, _db_resource(user_id=uuid.uuid4()))
    with pytest.raises(BadRequestError, match="owner"):
        resource_service.extend_session(session=FakeSession(), vmid=1, user_id=user_id)

    _patch_get_resource(
        monkeypatch, _db_resource(user_id=user_id, auto_stop_reason=None)
    )
    with pytest.raises(BadRequestError, match="automatic stop"):
        resource_service.extend_session(session=FakeSession(), vmid=1, user_id=user_id)


def _extend_env(monkeypatch, *, current_stop, window_end=None, reason="practice_quota"):
    """固定現在時間與政策，攔住 set_auto_stop／稽核，回傳保存的寫入。"""
    user_id = uuid.uuid4()
    saved = {}

    def set_auto_stop(**kwargs):
        saved.update(kwargs)

    _patch_get_resource(
        monkeypatch,
        _db_resource(
            user_id=user_id,
            auto_stop_at=current_stop,
            auto_stop_reason=reason,
        ),
    )
    monkeypatch.setattr(resource_service.resource_repo, "set_auto_stop", set_auto_stop)
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(resource_service, "get_schedule_policy", _session_policy)
    monkeypatch.setattr(
        resource_service.vm_request_repo,
        "get_window_request_for_vmid",
        lambda **_kwargs: (
            SimpleNamespace(end_at=window_end) if window_end is not None else None
        ),
    )
    monkeypatch.setattr(resource_service.audit_service, "log_action", lambda **_kw: None)
    return user_id, saved


def test_extend_session_clamps_to_approved_window_end(monkeypatch) -> None:
    """核准時段剩 2 小時時，延長只能加到 end_at，不能回報完整的 3 小時。"""
    user_id, saved = _extend_env(
        monkeypatch,
        current_stop=NOW + timedelta(minutes=30),
        window_end=NOW + timedelta(hours=2),
    )

    result = resource_service.extend_session(
        session=FakeSession(), vmid=100, user_id=user_id
    )

    assert result.auto_stop_at == NOW + timedelta(hours=2)
    assert result.extended_minutes == 90
    assert saved["auto_stop_at"] == NOW + timedelta(hours=2)


def test_extend_session_rejects_after_window_end(monkeypatch) -> None:
    """核准時段已結束時拒絕延長，要走延期申請。"""
    user_id, saved = _extend_env(
        monkeypatch,
        current_stop=NOW + timedelta(minutes=30),
        window_end=NOW - timedelta(hours=1),
    )

    with pytest.raises(BadRequestError) as exc_info:
        resource_service.extend_session(
            session=FakeSession(), vmid=100, user_id=user_id
        )
    assert exc_info.value.message == t("resource.session_extend_window_ended")
    assert saved == {}


def test_extend_session_caps_at_two_segments_from_now(monkeypatch) -> None:
    """沒有核准時段時，關機時間最多被推到現在加兩段練習時數。"""
    user_id, saved = _extend_env(
        monkeypatch, current_stop=NOW + timedelta(hours=5)
    )

    result = resource_service.extend_session(
        session=FakeSession(), vmid=100, user_id=user_id
    )

    assert result.auto_stop_at == NOW + timedelta(hours=6)
    assert result.extended_minutes == 60
    assert saved["auto_stop_at"] == NOW + timedelta(hours=6)


def test_extend_session_rejects_when_already_at_cap(monkeypatch) -> None:
    """關機時間已在上限時再延長只會被夾回原地，應該拒絕而不是假裝成功。"""
    user_id, saved = _extend_env(
        monkeypatch, current_stop=NOW + timedelta(hours=6)
    )

    with pytest.raises(BadRequestError) as exc_info:
        resource_service.extend_session(
            session=FakeSession(), vmid=100, user_id=user_id
        )
    assert exc_info.value.message == t("resource.session_extend_at_limit")
    assert saved == {}


def test_session_status_can_extend_respects_window_end(monkeypatch) -> None:
    """核准時段已結束時，window_grace 也不顯示可以延長。"""
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        resource_service.vm_request_repo,
        "get_window_request_for_vmid",
        lambda **_kwargs: SimpleNamespace(end_at=NOW - timedelta(hours=1)),
    )
    request_id = uuid.uuid4()
    status = resource_service._session_status(
        session=FakeSession(
            get_map={request_id: SimpleNamespace(request_kind="personal")}
        ),
        vmid=1,
        resource=_db_resource(
            request_id=request_id,
            auto_stop_at=NOW + timedelta(minutes=30),
            auto_stop_reason="window_grace",
        ),
        running=True,
        policy=_policy(),
    )
    assert status.can_extend is False


def test_session_status_can_extend_without_request_id_respects_window_end(
    monkeypatch,
) -> None:
    """沒有 request_id 時也要查核准時段：依 VMID 找得到的已過 end_at 仍不顯示可延長。"""
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        resource_service.vm_request_repo,
        "get_window_request_for_vmid",
        lambda **_kwargs: SimpleNamespace(end_at=NOW - timedelta(hours=1)),
    )
    status = resource_service._session_status(
        session=FakeSession(),
        vmid=1,
        resource=_db_resource(
            request_id=None,
            auto_stop_at=NOW + timedelta(minutes=30),
            auto_stop_reason="window_grace",
        ),
        running=True,
        policy=_policy(),
    )
    assert status.can_extend is False


def test_session_status_can_extend_respects_two_segment_cap(monkeypatch) -> None:
    """關機時間已在兩段上限時不顯示可以延長。"""
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        resource_service.vm_request_repo,
        "get_window_request_for_vmid",
        lambda **_kwargs: None,
    )
    status = resource_service._session_status(
        session=FakeSession(),
        vmid=1,
        resource=_db_resource(
            auto_stop_at=NOW + timedelta(hours=6),
            auto_stop_reason="practice_quota",
        ),
        running=True,
        policy=_policy(),
    )
    assert status.can_extend is False


def test_get_session_status_expiry_warning(monkeypatch) -> None:
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(resource_service, "get_schedule_policy", _session_policy)
    _patch_get_resource(monkeypatch, _db_resource(expiry_date=date(2026, 10, 15)))
    status = resource_service.get_session_status(
        session=FakeSession(), vmid=1, resource_info={"status": "running"}
    )
    assert status.warn_reason == "expiry"
    assert status.hours_until_expiry == 12
    assert status.should_warn is True


def test_get_session_status_takes_name_and_type_from_resource_info(monkeypatch) -> None:
    # 單台查詢已由依賴取得 PVE 資訊（find_resource），名稱與類型直接取用，
    # 不另外查 PVE；容器要回 lxc 而不是被當成 VM
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(resource_service, "get_schedule_policy", _session_policy)
    _patch_get_resource(monkeypatch, _db_resource())
    status = resource_service.get_session_status(
        session=FakeSession(),
        vmid=1,
        resource_info={"status": "running", "name": "lab-container-02", "type": "lxc"},
    )
    assert status.name == "lab-container-02"
    assert status.resource_type == "lxc"


def test_get_session_status_without_name_or_type_reports_none(monkeypatch) -> None:
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    monkeypatch.setattr(resource_service, "get_schedule_policy", _session_policy)
    _patch_get_resource(monkeypatch, _db_resource())
    status = resource_service.get_session_status(
        session=FakeSession(), vmid=1, resource_info={"status": "running"}
    )
    assert status.name is None
    assert status.resource_type is None


def test_session_status_unknown_resource_type_is_not_guessed(monkeypatch) -> None:
    # PVE 條目的 type 不是 qemu／lxc 時不猜類型，留 None 讓前端退回 VMID 顯示
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    status = resource_service._session_status(
        session=FakeSession(),
        vmid=1,
        resource=_db_resource(),
        running=True,
        policy=_policy(),
        name="",
        resource_type="vm",  # type: ignore[arg-type]
    )
    assert status.name is None
    assert status.resource_type is None


def test_session_status_no_warning(monkeypatch) -> None:
    monkeypatch.setattr(resource_service, "_utc_now", lambda: NOW)
    status = resource_service._session_status(
        session=FakeSession(),
        vmid=1,
        resource=_db_resource(expiry_date=date(2026, 12, 31)),
        running=True,
        policy=_policy(),
    )
    assert status.warn_reason is None
    assert status.should_warn is False


# ---------------------------------------------------------------------------
# batch_action
# ---------------------------------------------------------------------------


def test_batch_action_delete_control_and_errors(monkeypatch) -> None:
    def find(vmid):
        if vmid == 3:
            raise RuntimeError("not found")
        return {"node": "n", "type": "qemu"}

    monkeypatch.setattr(resource_service.proxmox_service, "find_resource", find)
    monkeypatch.setattr(
        resource_service, "require_resource_management", lambda **kw: None
    )
    monkeypatch.setattr(resource_service, "require_resource_use", lambda **kw: None)
    requested = []

    # 和單機刪除同一個入口：平台上登記的移到資源回收桶（1），
    # 平台沒登記的由管理員排進刪除佇列（4），找不到的照樣記成失敗（3）
    def request_deletion(*, session, user, vmid):
        if vmid == 3:
            raise RuntimeError("not found")
        requested.append(vmid)
        return SimpleNamespace(vmid=vmid, trashed=vmid == 1)

    monkeypatch.setattr(deletion_service, "request_deletion", request_deletion)
    controlled = []
    monkeypatch.setattr(
        resource_service,
        "control",
        lambda **kw: controlled.append((kw["vmid"], kw["action"])),
    )
    user = SimpleNamespace(id=uuid.uuid4())

    out = resource_service.batch_action(
        session=FakeSession(), vmids=[1, 4, 3], action="delete", user=user
    )
    assert requested == [1, 4]
    assert out.succeeded == 2
    assert out.failed == 1
    assert [r.message for r in out.results] == [
        "Resource 1 moved to recycle bin",
        "Resource 4 deletion queued",
        # 非 AppError 的例外回固定翻譯訊息，不把 SQLAlchemy 內部訊息漏給使用者
        t(
            "resource.batchActionFailed",
            vmid=3,
            action=t("resource.action.delete"),
        ),
    ]
    # 前端刪除提示的「復原」只還原真的進了回收桶的那幾台
    assert [r.trashed for r in out.results] == [True, False, False]

    out = resource_service.batch_action(
        session=FakeSession(), vmids=[2], action="start", user=user
    )
    assert controlled == [(2, "start")]
    assert out.results[0].message == "Resource 2 start succeeded"


def test_batch_action_rolls_back_after_db_error_and_hides_internal_message(
    monkeypatch,
) -> None:
    """第一台遇到資料庫錯誤後要 rollback，下一台才能繼續；內部訊息不外洩。"""
    internal = "Can't reconnect until invalid transaction is rolled back"

    def require_use(*, session, user, vmid):
        if vmid == 1:
            raise RuntimeError(internal)

    monkeypatch.setattr(resource_service, "require_resource_use", require_use)
    monkeypatch.setattr(
        resource_service.proxmox_service,
        "find_resource",
        lambda vmid: {"node": "n", "type": "qemu"},
    )
    controlled = []
    monkeypatch.setattr(
        resource_service,
        "control",
        lambda **kw: controlled.append((kw["vmid"], kw["action"])),
    )
    session = FakeSession()

    out = resource_service.batch_action(
        session=session,
        vmids=[1, 2],
        action="stop",
        user=SimpleNamespace(id=uuid.uuid4()),
    )

    assert session.rollbacks == 1
    assert out.results[0].success is False
    assert out.results[0].message == t(
        "resource.batchActionFailed",
        vmid=1,
        action=t("resource.action.stop"),
    )
    assert "batchActionFailed" not in out.results[0].message
    assert internal not in out.results[0].message
    assert controlled == [(2, "stop")]
    assert out.results[1].success is True
