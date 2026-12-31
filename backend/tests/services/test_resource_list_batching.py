"""資源清單頁（/resources/my、管理員 /resources）不能逐台串行查 PVE 與 DB。

回歸背景：每台機器依序做 guest agent 查 IP（關機的也查）、get_resource_by_vmid、
IP 快取讀寫、最新核准申請單、來源申請單、班級，50 台約 350 次 DB 查詢加 50 次
串行 PVE 呼叫；頁面還每 30 秒（開機中每 5 秒）重抓一次。
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any

import pytest

from app.models import TeachingClassStatus
from app.services.resource import deletion_service, resource_service


def _db_resource(
    vmid: int,
    *,
    request_id: uuid.UUID | None = None,
    teaching_class_id: uuid.UUID | None = None,
    allocation_scope: str = "personal",
) -> SimpleNamespace:
    return SimpleNamespace(
        vmid=vmid,
        request_id=request_id,
        environment_type=None,
        os_info=None,
        guest_os=None,
        expiry_date=None,
        template_id=None,
        batch_job_id=None,
        ssh_public_key=None,
        login_password_encrypted=None,
        idle_since=None,
        auto_stop_at=None,
        auto_stop_reason=None,
        scheduled_deletion_at=None,
        mining_exempt=False,
        teaching_class_id=teaching_class_id,
        allocation_scope=allocation_scope,
        control_policy="owner",
        user_id=uuid.uuid4(),
    )


class _CountingSession:
    """記錄 exec／get 次數的假 session：班級與來源申請單的批次查詢

    回傳對應的假列，其他查詢回空。``get`` 一律回 None，所以逐台
    ``session.get`` 的退路不會被資料掩蓋，只能靠呼叫次數抓到。
    """

    def __init__(
        self,
        *,
        teaching_classes: Iterable[Any],
        source_requests: Iterable[Any],
    ) -> None:
        self._teaching_classes = list(teaching_classes)
        self._source_requests = list(source_requests)
        self.exec_calls = 0
        self.get_calls: list[tuple[Any, Any]] = []
        self._source_served = False

    def exec(self, stmt: Any) -> SimpleNamespace:
        self.exec_calls += 1
        try:
            sql = str(stmt).lower()
        except Exception:
            sql = ""
        if "teaching_classes" in sql:
            rows = self._teaching_classes
        elif "vm_requests" in sql and not self._source_served:
            # 第一個查 vm_requests 的是 _prefetch_list 的來源申請單批次查詢；
            # 之後查 vm_requests 的佔位列查詢一律回空。
            self._source_served = True
            rows = self._source_requests
        else:
            rows = []
        return SimpleNamespace(
            all=lambda rows=rows: list(rows),
            first=lambda rows=rows: rows[0] if rows else None,
        )

    def get(self, model: Any, key: Any) -> None:
        self.get_calls.append((model, key))
        return None

    def rollback(self) -> None:
        return None


def _session() -> SimpleNamespace:
    return SimpleNamespace(
        exec=lambda stmt: SimpleNamespace(all=lambda: [], first=lambda: None),
        get=lambda model, key: None,
        rollback=lambda: None,
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    calls: dict[str, Any] = {
        "ip": [],
        "by_vmids": [],
        "windows": [],
        "teaching_classes": {},
        "source_requests": {},
    }

    def install(
        pve: list[dict[str, Any]], *, class_vmids: Iterable[int] = ()
    ) -> dict[str, Any]:
        class_set = set(class_vmids)
        rows: dict[int, Any] = {}
        for entry in pve:
            vmid = entry["vmid"]
            if vmid in class_set:
                # 班級機同時帶來源申請單與班級，各自給不同的 id：
                # 批次查詢要一次取回所有 id，不能逐台查。
                class_id = uuid.uuid4()
                request_id = uuid.uuid4()
                calls["teaching_classes"][class_id] = SimpleNamespace(
                    id=class_id,
                    name=f"班級-{vmid}",
                    status=TeachingClassStatus.active,
                    course_version_id=None,
                )
                calls["source_requests"][request_id] = SimpleNamespace(
                    id=request_id,
                    vmid=vmid,
                    request_kind="personal",
                    start_at=None,
                    end_at=None,
                    resource_warning=None,
                    user_id=uuid.uuid4(),
                )
                rows[vmid] = _db_resource(
                    vmid,
                    request_id=request_id,
                    teaching_class_id=class_id,
                    allocation_scope="teaching_class",
                )
            else:
                rows[vmid] = _db_resource(vmid)
        monkeypatch.setattr(
            resource_service.proxmox_service,
            "list_all_resources_with_unreachable",
            lambda **_kw: (pve, []),
        )

        def get_ip(node: str, vmid: int, vm_type: str) -> str:
            calls["ip"].append(vmid)
            return f"10.0.2.{vmid % 250}"

        monkeypatch.setattr(resource_service.proxmox_service, "get_ip_address", get_ip)

        def by_vmids(*, session: Any, vmids: Any) -> dict[int, Any]:
            calls["by_vmids"].append(sorted(vmids))
            return {vmid: rows[vmid] for vmid in vmids if vmid in rows}

        monkeypatch.setattr(
            resource_service.resource_repo, "get_resources_by_vmids", by_vmids
        )

        def get_one(*, session: Any, vmid: int) -> Any:
            raise AssertionError("清單頁不應逐台 get_resource_by_vmid")

        monkeypatch.setattr(
            resource_service.resource_repo, "get_resource_by_vmid", get_one
        )
        monkeypatch.setattr(
            resource_service.resource_repo,
            "sync_ip_cache_many",
            lambda *, session, live_ips: {
                vmid: ip or f"cached-{vmid}" for vmid, ip in live_ips.items()
            },
        )

        def windows(
            *, session: Any, vmids: Any, skip_closed: bool = False
        ) -> dict[int, Any]:
            # 查使用時段：已結案（機器刪除／轉範本）的申請不能算
            assert skip_closed is True
            calls["windows"].append(sorted(vmids))
            return {}

        monkeypatch.setattr(
            resource_service.vm_request_repo,
            "get_latest_approved_vm_requests_by_vmids",
            windows,
        )

        def one_window(*, session: Any, vmid: int) -> Any:
            raise AssertionError("清單頁不應逐台查最新核准申請單")

        monkeypatch.setattr(
            resource_service.vm_request_repo,
            "get_latest_approved_vm_request_by_vmid",
            one_window,
        )
        monkeypatch.setattr(
            resource_service.rp_repo, "list_rules_by_vmids", lambda session, vmids: []
        )
        monkeypatch.setattr(
            resource_service.resource_kind, "practice_request_ids", lambda session: set()
        )
        monkeypatch.setattr(
            resource_service.resource_kind,
            "user_display_names",
            lambda session, ids: {},
        )
        monkeypatch.setattr(
            deletion_service, "list_active_for_vmids", lambda *, session, vmids: {}
        )
        return calls

    return install


def _vm(vmid: int, status: str = "running") -> dict[str, Any]:
    return {"vmid": vmid, "type": "qemu", "node": "pve1", "name": f"vm{vmid}", "status": status}


def test_admin_list_batches_db_lookups(env) -> None:
    vmids = list(range(100, 150))
    calls = env([_vm(v) for v in vmids])

    result = resource_service.list_all(session=_session())  # type: ignore[arg-type]

    assert [r.vmid for r in result] == vmids
    assert calls["by_vmids"] == [vmids]
    assert calls["windows"] == [vmids]
    assert sorted(calls["ip"]) == vmids


def test_admin_list_hides_template_source_machines(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 舊的 PVE 範本看旗標；平台範本的母機在 PVE 端是一般機器，看 DB
    legacy = {**_vm(900, status="stopped"), "template": 1}
    platform = _vm(213, status="stopped")
    calls = env([_vm(100), legacy, platform])
    monkeypatch.setattr(
        resource_service.proxmox_service, "platform_template_vmids", lambda: {213}
    )

    result = resource_service.list_all(session=_session())  # type: ignore[arg-type]

    assert [r.vmid for r in result] == [100]
    assert calls["by_vmids"] == [[100]]


def test_stopped_vms_skip_the_live_ip_query(env) -> None:
    calls = env([_vm(100), _vm(101, status="stopped")])

    result = resource_service.list_all(session=_session())  # type: ignore[arg-type]

    assert calls["ip"] == [100]
    ips = {r.vmid: r.ip_address for r in result}
    assert ips == {100: "10.0.2.100", 101: "cached-101"}


def test_live_ip_queries_run_in_parallel(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env([_vm(100), _vm(101)])
    barrier = threading.Barrier(2, timeout=5)

    def get_ip(node: str, vmid: int, vm_type: str) -> str:
        barrier.wait()  # 串行執行時第一台會卡在這裡逾時
        return f"10.0.2.{vmid}"

    monkeypatch.setattr(resource_service.proxmox_service, "get_ip_address", get_ip)

    result = resource_service.list_all(session=_session())  # type: ignore[arg-type]

    assert {r.ip_address for r in result} == {"10.0.2.100", "10.0.2.101"}


def test_admin_list_batches_class_and_source_lookups(env) -> None:
    # 半數機器是班級機（同時有來源申請單與班級）：班級與來源申請單
    # 都要一次批次查好，逐台 session.get 會讓查詢數跟機器數一起漲。
    vmids = list(range(100, 150))
    class_vmids = set(vmids[:25])
    calls = env([_vm(v) for v in vmids], class_vmids=class_vmids)
    session = _CountingSession(
        teaching_classes=calls["teaching_classes"].values(),
        source_requests=calls["source_requests"].values(),
    )

    result = resource_service.list_all(session=session)  # type: ignore[arg-type]

    by_vmid = {r.vmid: r for r in result}
    for vmid in class_vmids:
        assert by_vmid[vmid].teaching_class_name == f"班級-{vmid}"
        assert by_vmid[vmid].machine_kind == "teaching_class"
        assert by_vmid[vmid].can_control is True
    # 班級機不走使用時段的批次查詢，只查個人機
    assert calls["windows"] == [sorted(set(vmids) - class_vmids)]
    assert session.get_calls == []

    single_calls = env([_vm(100)], class_vmids={100})
    single_session = _CountingSession(
        teaching_classes=single_calls["teaching_classes"].values(),
        source_requests=single_calls["source_requests"].values(),
    )
    single_result = resource_service.list_all(session=single_session)  # type: ignore[arg-type]

    assert single_result[0].teaching_class_name == "班級-100"
    assert single_session.get_calls == []
    # 50 台與 1 台的 exec 次數相同：班級與來源申請單各只查一次
    assert single_session.exec_calls == session.exec_calls
