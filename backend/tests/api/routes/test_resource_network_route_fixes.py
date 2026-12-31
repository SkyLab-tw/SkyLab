"""稽核修正的路由回歸測試（基礎設施／資源／網路路由）。

以 dependency override + monkeypatch 隔離 DB 與 PVE：這些案例只驗證路由層
的判斷順序與參數約束，不需要真實資料庫或 Proxmox。
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.deps.auth import get_current_active_superuser, get_current_user
from app.api.deps.database import get_db
from app.api.routes import batch_provision as batch_provision_route
from app.api.routes import proxmox_config as proxmox_config_route
from app.api.routes import reverse_proxy as reverse_proxy_route
from app.api.routes import templates as templates_route
from app.core.config import settings
from app.exceptions import (
    BadRequestError,
    NotFoundError,
    PermissionDeniedError,
)
from app.infrastructure import proxmox as proxmox_infra
from app.infrastructure.proxmox import operations as proxmox_operations
from app.main import app
from app.models import (
    ResourceQuota,
    TeachingClass,
    TemplateAttachment,
    User,
    UserRole,
)
from app.schemas import SpecChangeRequestsPublic
from app.services.resource import deletion_service
from app.services.user import audit_service
from tests.utils.pve_cluster import FakeClusterApi

API = settings.API_V1_STR


class _FakeSession:
    """只提供路由會碰到的最小介面。"""

    def __init__(self, objects: dict[type, Any] | None = None) -> None:
        self.objects = objects or {}
        self.exec_rows: list[Any] = []
        # 依序回傳的查詢結果（每次 exec 取出第一筆）；設了就優先於 exec_rows，
        # 用來區分同一流程裡多次查詢各自的回傳（例如先查 DB 記錄、再查 PVE 交集）。
        self.exec_results: list[list[Any]] = []
        self.committed = False

    def get(self, model: type, _key: Any) -> Any:
        return self.objects.get(model)

    def exec(self, _stmt: Any) -> Any:
        if self.exec_results:
            rows = list(self.exec_results.pop(0))
        else:
            rows = list(self.exec_rows)
        return SimpleNamespace(all=lambda: list(rows))

    def add(self, _obj: Any) -> None:
        return None

    def commit(self) -> None:
        self.committed = True

    def refresh(self, _obj: Any) -> None:
        return None

    def rollback(self) -> None:
        return None


def _user(*, superuser: bool = False) -> User:
    return User(
        id=uuid.uuid4(),
        email=f"b2-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="x",
        role=UserRole.admin if superuser else UserRole.student,
    )


@pytest.fixture()
def api_client() -> Iterator[TestClient]:
    """不進入 lifespan 的 client（避免連 Redis / 啟動排程器）。"""
    yield TestClient(app)


@pytest.fixture()
def fake_session() -> Iterator[_FakeSession]:
    session = _FakeSession()
    app.dependency_overrides[get_db] = lambda: session
    yield session
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture()
def as_user(fake_session: _FakeSession) -> Iterator[User]:
    user = _user()
    app.dependency_overrides[get_current_user] = lambda: user
    yield user
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture()
def as_admin(fake_session: _FakeSession) -> Iterator[User]:
    admin = _user(superuser=True)
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[get_current_active_superuser] = lambda: admin
    yield admin
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_current_active_superuser, None)


@pytest.fixture(autouse=True)
def _silence_audit(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        audit_service, "log_action", lambda **kwargs: calls.append(kwargs)
    )
    return calls


# ---------------------------------------------------------------------------
# DELETE /resources/{vmid} 不可在連線停用／斷線時清掉活機器的 DB 記錄
# ---------------------------------------------------------------------------


@pytest.fixture()
def orphan_delete_setup(
    monkeypatch: pytest.MonkeyPatch, as_user: User
) -> dict[str, Any]:
    state: dict[str, Any] = {"orphan_calls": [], "clients": {}}
    monkeypatch.setattr(
        deletion_service.resource_repo,
        "get_resource_by_vmid",
        # 個人機器：班級與快速練習的機器不能單台刪除，走不到孤兒清理
        lambda **_kw: SimpleNamespace(
            vmid=205,
            user_id=as_user.id,
            allocation_scope="personal",
            teaching_class_id=None,
            request_id=None,
        ),
    )
    monkeypatch.setattr(
        deletion_service, "can_bypass_resource_ownership", lambda _u: False
    )
    monkeypatch.setattr(
        deletion_service, "require_resource_management", lambda **_kw: None
    )

    def _not_found(vmid: int) -> dict:
        raise NotFoundError(f"Resource {vmid} not found")

    monkeypatch.setattr(deletion_service.proxmox_service, "find_resource", _not_found)
    monkeypatch.setattr(
        deletion_service.proxmox_connection_repo,
        "get_all_connections",
        lambda _session: [
            SimpleNamespace(id=1, enabled=True),
            SimpleNamespace(id=2, enabled=False),
        ],
    )
    # 逐連線查詢走 operations.find_vmid_on_connections → list_connection_vms
    # → operations.get_proxmox_api，換成假 client。
    def _api(cid: int | None) -> FakeClusterApi:
        return FakeClusterApi(state["clients"][cid])

    monkeypatch.setattr(deletion_service.proxmox_service, "get_proxmox_api", _api)
    monkeypatch.setattr(
        deletion_service.resource_service,
        "delete_orphan_db_record",
        lambda **kw: state["orphan_calls"].append(kw),
    )
    return state


def test_delete_keeps_db_record_when_a_connection_is_unreachable(
    api_client: TestClient, orphan_delete_setup: dict[str, Any]
) -> None:
    orphan_delete_setup["clients"] = {1: [], 2: RuntimeError("connection refused")}

    response = api_client.delete(f"{API}/resources/205")

    assert response.status_code == 502
    assert orphan_delete_setup["orphan_calls"] == []
    # 訊息必須是翻譯過的文字，不能退回成 i18n key 本身
    assert not response.json()["detail"].startswith("resource.")


def test_delete_keeps_db_record_when_vm_is_on_disabled_connection(
    api_client: TestClient, orphan_delete_setup: dict[str, Any]
) -> None:
    # 連線 2 已停用（find_resource 看不到），但機器其實還在上面
    orphan_delete_setup["clients"] = {
        1: [],
        2: [{"vmid": 205, "node": "n2", "type": "qemu"}],
    }

    response = api_client.delete(f"{API}/resources/205")

    assert response.status_code == 409
    assert orphan_delete_setup["orphan_calls"] == []
    # 訊息必須是翻譯過的文字，不能退回成 i18n key 本身
    assert not response.json()["detail"].startswith("resource.")


def test_delete_cleans_orphan_only_when_every_connection_confirms_absence(
    api_client: TestClient, orphan_delete_setup: dict[str, Any]
) -> None:
    orphan_delete_setup["clients"] = {1: [{"vmid": 101}], 2: []}

    response = api_client.delete(f"{API}/resources/205")

    assert response.status_code == 202
    assert response.json()["status"] == "completed"
    assert len(orphan_delete_setup["orphan_calls"]) == 1


# ---------------------------------------------------------------------------
# 刪除 PVE 連線前要直接詢問該連線本身（含停用中、連不上）
# ---------------------------------------------------------------------------


@pytest.fixture()
def connection_delete_setup(
    monkeypatch: pytest.MonkeyPatch, as_admin: User, fake_session: _FakeSession
) -> dict[str, Any]:
    state: dict[str, Any] = {"deleted": [], "client": [], "queried": []}
    conn = SimpleNamespace(
        id=7, name="lab-b", host="10.0.0.2", is_default=False, enabled=False
    )
    other = SimpleNamespace(id=1, name="lab-a", host="10.0.0.1", is_default=True)
    monkeypatch.setattr(
        proxmox_config_route.proxmox_connection_repo,
        "get_connection",
        lambda _s, cid: conn if cid == 7 else None,
    )
    monkeypatch.setattr(
        proxmox_config_route.proxmox_connection_repo,
        "get_all_connections",
        lambda _s, **_kw: [other, conn],
    )
    monkeypatch.setattr(
        proxmox_config_route.proxmox_connection_repo,
        "delete_connection",
        lambda _s, cid: state["deleted"].append(cid),
    )
    monkeypatch.setattr(
        proxmox_config_route.proxmox_node_repo,
        "get_all_nodes",
        lambda _s, **_kw: [SimpleNamespace(name="n1", host="10.0.0.11")],
    )
    monkeypatch.setattr(
        proxmox_config_route.proxmox_storage_repo,
        "upsert_storages",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(
        proxmox_config_route, "invalidate_proxmox_client", lambda *_a, **_kw: None
    )

    def _api(cid: int) -> FakeClusterApi:
        state["queried"].append(cid)
        return FakeClusterApi(state["client"])

    # 路由經 operations.list_connection_vms 查詢，operations 自己匯入的
    # get_proxmox_api 才是實際呼叫點；套件層級的名稱一併換掉，涵蓋路由內
    # 直接 import 的寫法。
    monkeypatch.setattr(proxmox_operations, "get_proxmox_api", _api)
    monkeypatch.setattr(proxmox_infra, "get_proxmox_api", _api)
    return state


def test_delete_disabled_connection_with_resources_is_blocked(
    api_client: TestClient,
    connection_delete_setup: dict[str, Any],
    fake_session: _FakeSession,
) -> None:
    # DB 沒有任何記錄（舊資料沒有 connection_id）：只能靠直接詢問該連線的 PVE
    # 清單與 resources 表取交集才擋得住。依序回傳：查 connection_id 記錄、查範本
    # 母機、PVE 交集，後者才命中 301。
    connection_delete_setup["client"] = [{"vmid": 301, "node": "n1"}]
    fake_session.exec_results = [[], [], [301]]

    response = api_client.delete(f"{API}/proxmox-config/connections/7")

    assert response.status_code == 400
    assert "301" in response.json()["detail"]
    assert connection_delete_setup["queried"] == [7]
    assert connection_delete_setup["deleted"] == []


def test_delete_blocked_by_db_record_when_pve_lists_nothing(
    api_client: TestClient,
    connection_delete_setup: dict[str, Any],
    fake_session: _FakeSession,
) -> None:
    # PVE 清單是空的，但 DB 已記下這台機器屬於該連線：只靠 DB 記錄也要擋下。
    connection_delete_setup["client"] = []
    fake_session.exec_results = [[301], []]

    response = api_client.delete(f"{API}/proxmox-config/connections/7")

    assert response.status_code == 400
    assert "301" in response.json()["detail"]
    assert connection_delete_setup["queried"] == [7]
    assert connection_delete_setup["deleted"] == []


def test_delete_unreachable_connection_is_blocked(
    api_client: TestClient, connection_delete_setup: dict[str, Any]
) -> None:
    connection_delete_setup["client"] = RuntimeError("timed out")

    response = api_client.delete(f"{API}/proxmox-config/connections/7")

    # 503（不是「確認仍有機器」的 400）：前端據此才提供強制刪除
    assert response.status_code == 503
    assert not response.json()["detail"].startswith("proxmoxConfig.")
    assert connection_delete_setup["deleted"] == []


def test_force_delete_unreachable_connection_is_audited(
    api_client: TestClient,
    connection_delete_setup: dict[str, Any],
    _silence_audit: list[dict[str, Any]],
) -> None:
    connection_delete_setup["client"] = RuntimeError("timed out")

    response = api_client.delete(
        f"{API}/proxmox-config/connections/7", params={"force": "true"}
    )

    assert response.status_code == 200
    assert connection_delete_setup["deleted"] == [7]
    assert "forced" in _silence_audit[-1]["details"]


def test_force_does_not_bypass_confirmed_resources(
    api_client: TestClient,
    connection_delete_setup: dict[str, Any],
    fake_session: _FakeSession,
) -> None:
    # DB 沒有記錄、只靠 PVE 交集確認到機器時，force 也不能繞過確認。
    connection_delete_setup["client"] = [{"vmid": 301, "node": "n1"}]
    fake_session.exec_results = [[], [], [301]]

    response = api_client.delete(
        f"{API}/proxmox-config/connections/7", params={"force": "true"}
    )

    assert response.status_code == 400
    assert connection_delete_setup["deleted"] == []


# ---------------------------------------------------------------------------
# 更新反向代理規則要先驗證，驗證失敗不可撤下原本正常的規則
# ---------------------------------------------------------------------------


@pytest.fixture()
def rp_update_setup(
    monkeypatch: pytest.MonkeyPatch, as_user: User
) -> dict[str, Any]:
    state: dict[str, Any] = {"unpublished": [], "replaced": [], "published": []}
    rule = SimpleNamespace(
        id=uuid.uuid4(), vmid=120, internal_port=8080, domain="a.example.edu"
    )
    state["rule"] = rule
    monkeypatch.setattr(reverse_proxy_route.rp_repo, "get_rule", lambda _s, _id: rule)
    monkeypatch.setattr(
        reverse_proxy_route, "check_firewall_access", lambda **_kw: None
    )
    monkeypatch.setattr(
        reverse_proxy_route.cloudflare_service,
        "get_zone",
        lambda **_kw: SimpleNamespace(name="example.edu"),
    )
    monkeypatch.setattr(
        reverse_proxy_route.reverse_proxy_service,
        "assert_domain_available",
        lambda *_a, **_kw: None,
    )
    fw = reverse_proxy_route.firewall_service
    monkeypatch.setattr(
        fw, "unpublish_vm_service", lambda *a: state["unpublished"].append(a)
    )
    monkeypatch.setattr(
        fw, "replace_vm_service", lambda *a: state["replaced"].append(a)
    )
    monkeypatch.setattr(
        fw, "publish_vm_service", lambda *a: state["published"].append(a)
    )
    monkeypatch.setattr(fw, "list_vm_published_services", lambda *_a: [])
    monkeypatch.setattr(fw, "_get_publishable_vm_ip", lambda *_a: "10.0.0.9")
    return state


def _rp_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "vmid": 120,
        "zone_id": "zone-1",
        "hostname_prefix": "b",
        "internal_port": 8080,
        "enable_https": True,
    }
    body.update(overrides)
    return body


def test_update_rule_to_taken_domain_keeps_existing_rule(
    api_client: TestClient,
    rp_update_setup: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _taken(*_a: Any, **_kw: Any) -> None:
        raise BadRequestError("b.example.edu is taken")

    monkeypatch.setattr(
        reverse_proxy_route.reverse_proxy_service, "assert_domain_available", _taken
    )

    response = api_client.put(
        f"{API}/reverse-proxy/rules/{rp_update_setup['rule'].id}", json=_rp_body()
    )

    assert response.status_code == 400
    assert rp_update_setup["unpublished"] == []
    assert rp_update_setup["replaced"] == []


def test_update_rule_with_unknown_zone_keeps_existing_rule(
    api_client: TestClient,
    rp_update_setup: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_zone(**_kw: Any) -> None:
        raise NotFoundError("zone not found")

    monkeypatch.setattr(reverse_proxy_route.cloudflare_service, "get_zone", _no_zone)

    response = api_client.put(
        f"{API}/reverse-proxy/rules/{rp_update_setup['rule'].id}", json=_rp_body()
    )

    assert response.status_code == 404
    assert rp_update_setup["unpublished"] == []
    assert rp_update_setup["replaced"] == []


def test_update_rule_to_vm_without_ip_keeps_existing_rule(
    api_client: TestClient,
    rp_update_setup: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        reverse_proxy_route.firewall_service, "_get_publishable_vm_ip", lambda *_a: None
    )

    response = api_client.put(
        f"{API}/reverse-proxy/rules/{rp_update_setup['rule'].id}",
        json=_rp_body(vmid=121),
    )

    assert response.status_code == 400
    assert rp_update_setup["unpublished"] == []


def test_update_rule_same_vm_uses_validated_replace(
    api_client: TestClient, rp_update_setup: dict[str, Any]
) -> None:
    response = api_client.put(
        f"{API}/reverse-proxy/rules/{rp_update_setup['rule'].id}",
        json=_rp_body(internal_port=9090),
    )

    assert response.status_code == 200
    assert rp_update_setup["unpublished"] == []
    (vmid, current, replacement, _session), = rp_update_setup["replaced"]
    assert vmid == 120
    assert (current.port, current.protocol) == (8080, "tcp")
    assert replacement.port == 9090
    assert replacement.mode == "domain"
    assert replacement.domain == "b.example.edu"


# ---------------------------------------------------------------------------
# 附件上傳先驗權限、只讀上限 +1 bytes
# ---------------------------------------------------------------------------


@pytest.fixture()
def attachment_setup(
    monkeypatch: pytest.MonkeyPatch, as_user: User
) -> dict[str, Any]:
    state: dict[str, Any] = {"added": []}
    template = SimpleNamespace(id=uuid.uuid4(), owner_id=as_user.id)
    state["template"] = template
    monkeypatch.setattr(
        templates_route.template_service, "get_or_404", lambda _s, _id: template
    )
    monkeypatch.setattr(
        templates_route.template_service, "_require_owner", lambda _u, _t: None
    )
    monkeypatch.setattr(templates_route.template_files, "ATTACHMENT_MAX_BYTES", 10)

    def _add(**kw: Any) -> TemplateAttachment:
        state["added"].append(kw)
        return TemplateAttachment(
            template_id=template.id,
            filename=kw["filename"],
            content_type=kw["content_type"],
            size_bytes=len(kw["data"]),
        )

    monkeypatch.setattr(templates_route.template_service, "add_attachment", _add)
    return state


def test_attachment_upload_by_non_owner_is_rejected_before_storing(
    api_client: TestClient,
    attachment_setup: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _deny(_u: Any, _t: Any) -> None:
        raise PermissionDeniedError("not owner")

    monkeypatch.setattr(templates_route.template_service, "_require_owner", _deny)

    response = api_client.post(
        f"{API}/templates/{attachment_setup['template'].id}/attachments",
        files={"file": ("manual.txt", b"hello", "text/plain")},
    )

    assert response.status_code == 403
    assert attachment_setup["added"] == []


def test_attachment_upload_over_limit_is_rejected(
    api_client: TestClient, attachment_setup: dict[str, Any]
) -> None:
    response = api_client.post(
        f"{API}/templates/{attachment_setup['template'].id}/attachments",
        files={"file": ("manual.txt", b"x" * 25, "text/plain")},
    )

    assert response.status_code == 400
    assert attachment_setup["added"] == []


def test_attachment_upload_at_limit_succeeds(
    api_client: TestClient, attachment_setup: dict[str, Any]
) -> None:
    response = api_client.post(
        f"{API}/templates/{attachment_setup['template'].id}/attachments",
        files={"file": ("manual.txt", b"x" * 10, "text/plain")},
    )

    assert response.status_code == 200
    assert response.json()["size_bytes"] == 10
    assert len(attachment_setup["added"][0]["data"]) == 10


class _RecordingFile:
    """記錄每次 read 的參數、行為照真檔案：帶 size 只回前 size bytes。"""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self.read_calls: list[int | None] = []

    def read(self, size: int | None = None) -> bytes:
        self.read_calls.append(size)
        if size is None or size < 0:
            return self._data
        return self._data[:size]


def _upload_of(fake_file: _RecordingFile) -> SimpleNamespace:
    return SimpleNamespace(
        file=fake_file, filename="manual.txt", content_type="text/plain"
    )


def test_attachment_upload_over_limit_reads_only_cap_plus_one(
    attachment_setup: dict[str, Any], fake_session: _FakeSession, as_user: User
) -> None:
    # 超限也要只讀上限 +1 bytes 一次，整檔讀進記憶體就回不去了。
    fake_file = _RecordingFile(b"x" * 25)

    with pytest.raises(BadRequestError):
        templates_route.upload_template_attachment(
            session=fake_session,
            current_user=as_user,
            template_id=attachment_setup["template"].id,
            file=_upload_of(fake_file),
        )

    assert fake_file.read_calls == [11]
    assert attachment_setup["added"] == []


def test_attachment_upload_at_limit_reads_only_cap_plus_one(
    attachment_setup: dict[str, Any], fake_session: _FakeSession, as_user: User
) -> None:
    fake_file = _RecordingFile(b"x" * 10)

    result = templates_route.upload_template_attachment(
        session=fake_session,
        current_user=as_user,
        template_id=attachment_setup["template"].id,
        file=_upload_of(fake_file),
    )

    assert fake_file.read_calls == [11]
    assert result.size_bytes == 10
    assert len(attachment_setup["added"][0]["data"]) == 10


def test_attachment_upload_by_non_owner_reads_nothing(
    attachment_setup: dict[str, Any],
    fake_session: _FakeSession,
    as_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 權限檢查在讀檔之前：非擁有者的上傳連檔案都不該被讀。
    def _deny(_u: Any, _t: Any) -> None:
        raise PermissionDeniedError("not owner")

    monkeypatch.setattr(templates_route.template_service, "_require_owner", _deny)
    fake_file = _RecordingFile(b"hello")

    with pytest.raises(PermissionDeniedError):
        templates_route.upload_template_attachment(
            session=fake_session,
            current_user=as_user,
            template_id=attachment_setup["template"].id,
            file=_upload_of(fake_file),
        )

    assert fake_file.read_calls == []
    assert attachment_setup["added"] == []


# ---------------------------------------------------------------------------
# 規格變更清單的 skip/limit 要有界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query", ["skip=-1", "limit=-1", "limit=0", "limit=1000"]
)
def test_spec_change_list_rejects_out_of_range_paging(
    api_client: TestClient, as_admin: User, query: str
) -> None:
    assert api_client.get(f"{API}/spec-change-requests/my?{query}").status_code == 422
    assert api_client.get(f"{API}/spec-change-requests/?{query}").status_code == 422


def test_spec_change_list_default_paging_still_works(
    api_client: TestClient, as_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.routes import spec_change_requests as scr_route

    seen: dict[str, Any] = {}

    def _list(**kw: Any) -> SpecChangeRequestsPublic:
        seen.update(kw)
        return SpecChangeRequestsPublic(data=[], count=0)

    monkeypatch.setattr(scr_route.spec_change_service, "list_by_user", _list)

    response = api_client.get(f"{API}/spec-change-requests/my?limit=100")

    assert response.status_code == 200
    assert (seen["skip"], seen["limit"]) == (0, 100)


# ---------------------------------------------------------------------------
# PUT /quotas/{id} 明確送 null 不可寫進 NOT NULL 欄位
# ---------------------------------------------------------------------------


def test_update_quota_ignores_explicit_null(
    api_client: TestClient, as_admin: User, fake_session: _FakeSession
) -> None:
    quota = ResourceQuota(
        user_id=uuid.uuid4(),
        max_cpu_cores=8,
        max_memory_mb=16384,
        max_disk_gb=100,
        max_instances=5,
    )
    fake_session.objects[ResourceQuota] = quota

    response = api_client.put(
        f"{API}/quotas/{quota.id}",
        json={"max_cpu_cores": None, "max_instances": 3},
    )

    assert response.status_code == 200
    assert quota.max_cpu_cores == 8
    assert quota.max_instances == 3
    assert response.json()["max_cpu_cores"] == 8


# ---------------------------------------------------------------------------
# 非正規的時區字串要回 400 而不是 500
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["../etc", "/etc/localtime", "Not/AZone"])
def test_invalid_timezone_maps_to_bad_request(value: str) -> None:
    from app.services.vm import vm_request_availability_service as svc

    with pytest.raises(BadRequestError):
        svc._resolve_timezone(value)


# ---------------------------------------------------------------------------
# recurrence-preview 的 count 要有上限
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("count", [0, 51, 100000000])
def test_recurrence_preview_rejects_out_of_range_count(
    api_client: TestClient, as_admin: User, count: int
) -> None:
    response = api_client.get(
        f"{API}/batch-provision/{uuid.uuid4()}/recurrence-preview?count={count}"
    )
    assert response.status_code == 422


def test_recurrence_preview_default_count_still_works(
    api_client: TestClient,
    as_admin: User,
    fake_session: _FakeSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 不帶 count：預設值 5 要一路傳到 upcoming_boot_windows，班級要有時段
    # 資料才走得到那一行（班級查不到會提早回空的 windows）。
    teaching_class = SimpleNamespace(
        id=uuid.uuid4(),
        start_date=date(2026, 12, 1),
        end_date=date(2027, 1, 31),
        timezone="UTC",
        boot_lead_minutes=10,
        shutdown_grace_minutes=30,
    )
    fake_session.objects[TeachingClass] = teaching_class
    monkeypatch.setattr(
        batch_provision_route.bp_repo,
        "get_job",
        lambda **_kw: SimpleNamespace(teaching_class_id=teaching_class.id),
    )
    monkeypatch.setattr(
        batch_provision_route.class_schedule_service,
        "list_slots",
        lambda _session, _class_id: [],
    )
    seen: dict[str, Any] = {}

    def _preview(**kw: Any) -> list:
        seen.update(kw)
        return []

    monkeypatch.setattr(
        batch_provision_route.class_schedule, "upcoming_boot_windows", _preview
    )

    response = api_client.get(f"{API}/batch-provision/{uuid.uuid4()}/recurrence-preview")

    assert response.status_code == 200
    assert response.json() == {"windows": []}
    assert seen["count"] == 5
