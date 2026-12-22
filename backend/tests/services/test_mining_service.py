"""反挖礦處置管線測試（mock PVE / DB / email）。"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import BadRequestError, ProxmoxError
from app.infrastructure.proxmox import client as proxmox_client
from app.infrastructure.proxmox import operations
from app.models import AlertEvent, MiningIncident, MiningIncidentStatus
from app.services.proxmox import gpu_assignment_service
from app.services.security import mining_service

NOW = datetime(2026, 7, 4, 12, 0, 0, tzinfo=timezone.utc)


def _config(**overrides: object) -> SimpleNamespace:
    values: dict = {
        "mining_detection_enabled": True,
        "mining_cpu_threshold_percent": 90.0,
        "mining_window_hours": 6,
        "mining_scan_batch_size": 20,
        "mining_auto_suspend": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _incident(**overrides: object) -> SimpleNamespace:
    values: dict = {
        "id": uuid.uuid4(),
        "vmid": 101,
        "user_id": uuid.uuid4(),
        "node": "pve1",
        "resource_type": "qemu",
        "avg_cpu": 97.5,
        "window_hours": 6,
        "snapshot_name": None,
        "status": MiningIncidentStatus.detected,
        "detected_at": NOW,
        "suspended_at": None,
        "reviewed_by": None,
        "reviewed_at": None,
        "review_note": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _resource(**overrides: object) -> SimpleNamespace:
    values: dict = {
        "vmid": 101,
        "user_id": uuid.uuid4(),
        "mining_exempt": False,
        "mining_checked_at": None,
        "allocation_scope": "personal",
        "teaching_class_id": None,
        "request": None,
        "user": SimpleNamespace(email="stu@campus.edu", full_name="學生"),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _FakeSession:
    def __init__(self) -> None:
        self.added: list = []

    def add(self, obj: object) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def flush(self) -> None:
        pass

    def get(self, model: type, key: object) -> None:
        return None


@pytest.fixture()
def pve_calls(monkeypatch: pytest.MonkeyPatch) -> dict:
    """樁掉 PVE 與通知，記錄呼叫。"""
    calls: dict = {"snapshot": [], "control": [], "emails": [], "alerts": []}
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "create_snapshot",
        lambda node, vmid, rtype, wait_timeout_seconds=None, **p: calls[
            "snapshot"
        ].append((node, vmid, rtype, p.get("snapname"))),
    )
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action: calls["control"].append(
            (node, vmid, rtype, action)
        ),
    )
    monkeypatch.setattr(
        mining_service,
        "_notify_incident",
        lambda session, incident, resource, **_kw: calls["emails"].append(
            incident.vmid
        ),
    )
    monkeypatch.setattr(
        mining_service,
        "_create_alert_event",
        lambda session, incident, config, **_kw: calls["alerts"].append(
            incident.vmid
        ),
    )
    monkeypatch.setattr(
        mining_service.audit_service,
        "log_action",
        lambda **kwargs: None,
    )
    return calls


# ── respond_to_incident ──────────────────────────────────────────────────────


def test_respond_snapshot_then_suspend_qemu(pve_calls: dict) -> None:
    incident = _incident()
    mining_service.respond_to_incident(
        _FakeSession(), incident, _resource(), _config(), now=NOW
    )
    assert len(pve_calls["snapshot"]) == 1
    assert pve_calls["control"] == [("pve1", 101, "qemu", "suspend")]
    assert incident.status is MiningIncidentStatus.suspended
    assert incident.snapshot_name is not None
    assert incident.suspended_at == NOW
    assert pve_calls["alerts"] == [101]
    assert pve_calls["emails"] == [101]


def test_respond_snapshot_timeout_still_suspends(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _timeout(*args: object, **kwargs: object) -> None:
        raise TimeoutError("task timed out")

    monkeypatch.setattr(
        mining_service.proxmox_service, "create_snapshot", _timeout
    )
    incident = _incident()
    mining_service.respond_to_incident(
        _FakeSession(), incident, _resource(), _config(), now=NOW
    )
    assert incident.snapshot_name is None
    assert pve_calls["control"] == [("pve1", 101, "qemu", "suspend")]
    assert incident.status is MiningIncidentStatus.suspended


def test_snapshot_timeout_with_live_upid_never_blocks_suspend(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'mining-lease.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(mining_service, "engine", engine)
    monkeypatch.setattr(mining_service, "SNAPSHOT_WAIT_TIMEOUT_SECONDS", 0.01)

    api = MagicMock()
    resource_api = api.nodes.return_value.qemu.return_value
    resource_api.snapshot.post.return_value = "UPID:snapshot"
    resource_api.status.suspend.post.return_value = "UPID:suspend"

    def task_status(task_id: str) -> dict:
        if task_id == "UPID:snapshot":
            return {"status": "running"}
        return {"status": "stopped", "exitstatus": "OK"}

    api.nodes.return_value.tasks.side_effect = lambda task_id: SimpleNamespace(
        status=SimpleNamespace(get=lambda task_id=task_id: task_status(task_id))
    )
    monkeypatch.setattr(operations, "get_proxmox_api_for_node", lambda _node: api)
    monkeypatch.setattr(proxmox_client, "get_proxmox_api_for_node", lambda _node: api)
    monkeypatch.setattr(proxmox_client, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_settings",
        lambda _connection_id: SimpleNamespace(task_check_interval=0.001),
    )
    monkeypatch.setattr(
        mining_service.gpu_assignment_service,
        "attached_mapping_ids",
        lambda _vmid: [],
    )
    monkeypatch.setattr(mining_service, "_create_alert_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(mining_service, "_notify_incident", lambda *args, **kwargs: None)
    monkeypatch.setattr(mining_service.audit_service, "log_action", lambda **kwargs: None)

    # Do not let the legacy daemon watcher keep the test process alive.
    from app.services.resource import operation_lease_service as leases

    class _NoStartThread:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def start(self) -> None:
            pass

    monkeypatch.setattr(leases.threading, "Thread", _NoStartThread)
    incident = MiningIncident(
        vmid=101,
        user_id=uuid.uuid4(),
        node="pve1",
        resource_type="qemu",
        avg_cpu=97.5,
        window_hours=6,
        status=MiningIncidentStatus.detected,
        detected_at=NOW,
    )
    with Session(engine) as session:
        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )

    resource_api.status.suspend.post.assert_called_once_with()
    assert incident.status is MiningIncidentStatus.suspended


def test_respond_suspend_failure_stays_detected(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(*args: object) -> None:
        raise RuntimeError("PVE down")

    monkeypatch.setattr(mining_service.proxmox_service, "control", _fail)
    incident = _incident()
    mining_service.respond_to_incident(
        _FakeSession(), incident, _resource(), _config(), now=NOW
    )
    assert incident.status is MiningIncidentStatus.detected
    assert incident.suspended_at is None
    # 警告與通知仍送出
    assert pve_calls["alerts"] == [101]
    assert pve_calls["emails"] == [101]


def test_respond_lxc_uses_stop(pve_calls: dict) -> None:
    incident = _incident(resource_type="lxc")
    mining_service.respond_to_incident(
        _FakeSession(), incident, _resource(), _config(), now=NOW
    )
    assert pve_calls["control"] == [("pve1", 101, "lxc", "stop")]


def test_respond_class_machine_snapshots_but_never_suspends(
    pve_calls: dict,
) -> None:
    """課程機：存證與通知照做，但不暫停（整班課會停擺）。"""
    incident = _incident()
    mining_service.respond_to_incident(
        _FakeSession(),
        incident,
        _resource(allocation_scope="teaching_class"),
        _config(),
        now=NOW,
    )
    assert len(pve_calls["snapshot"]) == 1
    assert pve_calls["control"] == []
    assert incident.status is MiningIncidentStatus.detected
    assert pve_calls["alerts"] == [101]
    assert pve_calls["emails"] == [101]


def test_respond_gpu_machine_never_suspends(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """掛 GPU 的機器多半在跑訓練，暫停的代價遠大於誤放。"""
    _attached(monkeypatch, {101: ["h200-vgpu"]})
    incident = _incident()
    mining_service.respond_to_incident(
        _FakeSession(),
        incident,
        _resource(),
        _config(),
        now=NOW,
    )
    assert len(pve_calls["snapshot"]) == 1
    assert pve_calls["control"] == []
    assert incident.status is MiningIncidentStatus.detected


# ── 有沒有顯卡看 PVE 上實際掛的，不看開通它的申請單 ──────────────────────────


def _attached(
    monkeypatch: pytest.MonkeyPatch, by_vmid: dict[int, list[str]]
) -> list[int]:
    """PVE 上各台實際掛的顯卡；回傳被查過的 vmid。"""
    asked: list[int] = []

    def attached_mapping_ids(vmid: int) -> list[str]:
        asked.append(vmid)
        return list(by_vmid.get(vmid, []))

    monkeypatch.setattr(
        gpu_assignment_service, "attached_mapping_ids", attached_mapping_ids
    )
    return asked


def test_mining_protects_machine_with_card_added_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """建機時沒申請顯卡、事後才加的：申請單上沒有，PVE 上掛著就受保護。"""
    _attached(monkeypatch, {101: ["gpu0"]})
    resource = _resource(request=SimpleNamespace(gpu_mapping_id=None))

    assert mining_service._suspend_protected(resource, resource_type="qemu") == "gpu"


def test_mining_no_longer_protects_after_card_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """申請單記著顯卡、但卡已經拔掉：不再受保護。"""
    _attached(monkeypatch, {})
    resource = _resource(request=SimpleNamespace(gpu_mapping_id="gpu0"))

    assert mining_service._suspend_protected(resource, resource_type="qemu") is None


def test_mining_class_machine_is_protected_without_reading_pve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """課程機光看資料列就受保護，不去讀 PVE（也不受 PVE 讀不到影響）。"""
    asked = _attached(monkeypatch, {})

    for resource in (
        _resource(allocation_scope="teaching_class"),
        _resource(teaching_class_id=uuid.uuid4()),
    ):
        assert (
            mining_service._suspend_protected(resource, resource_type="qemu")
            == "class"
        )
    assert asked == []


def test_mining_lxc_has_no_cards_and_does_not_read_pve(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """LXC 不會掛顯卡：不去讀 PVE，照常自動停止（PVE 讀不到也不影響）。"""

    def unexpected(vmid: int) -> list[str]:
        raise AssertionError("LXC must not read the GPUs from PVE")

    monkeypatch.setattr(gpu_assignment_service, "attached_mapping_ids", unexpected)
    incident = _incident(resource_type="lxc")

    mining_service.respond_to_incident(
        _FakeSession(), incident, _resource(), _config(), now=NOW
    )

    assert pve_calls["control"] == [("pve1", 101, "lxc", "stop")]
    assert incident.status is MiningIncidentStatus.suspended


def test_respond_decides_protection_before_the_evidence_snapshot(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    def attached_mapping_ids(vmid: int) -> list[str]:
        order.append("gpus")
        return []

    def create_snapshot(*_args: object, **_kwargs: object) -> None:
        order.append("snapshot")

    monkeypatch.setattr(
        gpu_assignment_service, "attached_mapping_ids", attached_mapping_ids
    )
    monkeypatch.setattr(
        mining_service.proxmox_service, "create_snapshot", create_snapshot
    )

    mining_service.respond_to_incident(
        _FakeSession(), _incident(), _resource(), _config(), now=NOW
    )

    assert order == ["gpus", "snapshot"]


def test_respond_does_not_suspend_when_the_cards_cannot_be_read(
    pve_calls: dict,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """讀不到 PVE 上掛了哪些卡：不能確定有沒有顯卡，這一次不自動暫停（絕不當成
    沒掛卡而暫停）；存證、警告與通知照做，交給管理員判斷。"""

    def unreadable(vmid: int) -> list[str]:
        raise ProxmoxError("config unavailable")

    monkeypatch.setattr(gpu_assignment_service, "attached_mapping_ids", unreadable)
    incident = _incident()

    with caplog.at_level(logging.ERROR, logger=mining_service.__name__):
        mining_service.respond_to_incident(
            _FakeSession(), incident, _resource(), _config(), now=NOW
        )

    assert pve_calls["control"] == []
    assert incident.status is MiningIncidentStatus.detected
    assert incident.suspended_at is None
    assert len(pve_calls["snapshot"]) == 1
    assert incident.snapshot_name is not None
    assert pve_calls["alerts"] == [101]
    assert pve_calls["emails"] == [101]
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "101" in errors[0].getMessage()
    assert errors[0].exc_info is not None


# ── 警告與通知信：讀不到顯卡狀態時要寫出為什麼沒暫停 ─────────────────────────

_ALERT_TEXT = "疑似挖礦：VMID 101 過去 6 小時平均 CPU 97.5%，已觸發自動處置"


def _email_text(snapshot_name: str, done: str) -> str:
    """改這次之前的通知信內容（擁有者是 ``_resource`` 的「學生」）。"""
    return (
        "<p>系統偵測到 VMID 101（擁有者：學生）過去 6 小時平均 CPU 97.5%，"
        "疑似挖礦行為。</p>"
        f"<p>已執行：存證快照（{snapshot_name}）、{done}。</p>"
        "<p>請管理員至「資源監控 → 挖礦事件」確認後決定停權或解除。</p>"
    )


@pytest.fixture()
def notices(monkeypatch: pytest.MonkeyPatch) -> dict:
    """真的組警告與通知信；只換掉 PVE、稽核、收件人、連線查詢與寄信。"""
    from app.services.monitoring import alert_service

    captured: dict = {"control": [], "emails": []}
    monkeypatch.setattr(
        mining_service.proxmox_service, "create_snapshot", lambda *a, **k: None
    )
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action: captured["control"].append(action),
    )
    monkeypatch.setattr(mining_service.audit_service, "log_action", lambda **kw: None)
    monkeypatch.setattr(alert_service, "connection_id_for_node", lambda s, node: 1)
    monkeypatch.setattr(
        alert_service, "list_active_admin_emails", lambda s: ["admin@campus.edu"]
    )
    monkeypatch.setattr(mining_service, "_teacher_emails", lambda s, user_id: [])
    monkeypatch.setattr(
        mining_service,
        "send_email",
        lambda *, email_to, subject, html_content: captured["emails"].append(
            html_content
        ),
    )
    return captured


def _alert_messages(session: _FakeSession) -> list[str]:
    return [obj.message for obj in session.added if isinstance(obj, AlertEvent)]


@pytest.mark.parametrize(
    ("resource_fields", "attached", "done"),
    [
        ({}, [], "暫停 VM"),
        ({"allocation_scope": "teaching_class"}, [], "（未暫停）"),
        ({}, ["gpu0"], "（未暫停）"),
    ],
    ids=["ordinary", "class", "gpu"],
)
def test_alert_and_email_text_unchanged_for_ordinary_class_and_gpu_machines(
    notices: dict,
    monkeypatch: pytest.MonkeyPatch,
    resource_fields: dict,
    attached: list[str],
    done: str,
) -> None:
    _attached(monkeypatch, {101: attached})
    session = _FakeSession()
    incident = _incident()

    mining_service.respond_to_incident(
        session, incident, _resource(**resource_fields), _config(), now=NOW
    )

    assert _alert_messages(session) == [_ALERT_TEXT]
    assert notices["emails"] == [_email_text(incident.snapshot_name, done)]


def test_alert_and_email_say_the_cards_could_not_be_read(
    notices: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """讀不到顯卡狀態而沒暫停：管理員要看得出這台可能其實沒有顯卡、該人工確認。"""

    def unreadable(vmid: int) -> list[str]:
        raise ProxmoxError("config unavailable")

    monkeypatch.setattr(gpu_assignment_service, "attached_mapping_ids", unreadable)
    session = _FakeSession()
    incident = _incident()

    mining_service.respond_to_incident(
        session, incident, _resource(), _config(), now=NOW
    )

    note = "讀不到顯卡狀態，未自動暫停，請人工確認"
    assert notices["control"] == []
    assert _alert_messages(session) == [f"{_ALERT_TEXT}；{note}"]
    [html] = notices["emails"]
    assert f"<p>{note}。</p>" in html
    assert html.replace(f"<p>{note}。</p>", "") == _email_text(
        incident.snapshot_name, "（未暫停）"
    )


def test_respond_auto_suspend_disabled_only_alerts(pve_calls: dict) -> None:
    incident = _incident()
    mining_service.respond_to_incident(
        _FakeSession(),
        incident,
        _resource(),
        _config(mining_auto_suspend=False),
        now=NOW,
    )
    assert pve_calls["snapshot"] == []
    assert pve_calls["control"] == []
    assert incident.status is MiningIncidentStatus.detected
    assert pve_calls["alerts"] == [101]
    assert pve_calls["emails"] == [101]


# ── ban / dismiss ────────────────────────────────────────────────────────────


def _admin() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), email="admin@campus.edu")


def _patch_review_deps(
    monkeypatch: pytest.MonkeyPatch,
    incident: SimpleNamespace,
    *,
    owner_active: bool = True,
    in_recycle_bin: bool = False,
) -> dict:
    calls: dict = {"control": [], "audit": []}
    owner = SimpleNamespace(id=incident.user_id, is_active=owner_active)
    resource = _resource(vmid=incident.vmid, user_id=incident.user_id)
    monkeypatch.setattr(
        mining_service.mining_repo,
        "get_incident",
        lambda *, session, incident_id: incident,
    )
    monkeypatch.setattr(
        mining_service, "_get_user", lambda session, user_id: owner
    )
    monkeypatch.setattr(
        mining_service.resource_repo,
        "get_resource_by_vmid",
        lambda *, session, vmid: None if in_recycle_bin else resource,
    )
    monkeypatch.setattr(
        mining_service.resource_repo,
        "get_resource_with_trashed",
        lambda *, session, vmid: resource,
    )
    monkeypatch.setattr(
        mining_service.resource_repo,
        "is_resource_trashed",
        lambda *, session, vmid: in_recycle_bin,
    )
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action: calls["control"].append(action),
    )
    monkeypatch.setattr(
        mining_service.audit_service,
        "log_action",
        lambda **kwargs: calls["audit"].append(kwargs.get("action")),
    )
    calls["owner"] = owner
    calls["resource"] = resource
    return calls


def test_ban_deactivates_user(monkeypatch: pytest.MonkeyPatch) -> None:
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)
    result = mining_service.ban_incident(
        session=_FakeSession(), incident_id=incident.id, admin=_admin()
    )
    assert result.status is MiningIncidentStatus.banned
    assert calls["owner"].is_active is False
    assert result.reviewed_at is not None
    assert "mining_ban" in calls["audit"]


def test_ban_closed_incident_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    incident = _incident(status=MiningIncidentStatus.dismissed)
    _patch_review_deps(monkeypatch, incident)
    with pytest.raises(BadRequestError):
        mining_service.ban_incident(
            session=_FakeSession(), incident_id=incident.id, admin=_admin()
        )


def test_dismiss_resumes_and_sets_exempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)
    result, warnings = mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=True,
        note="教授的模型訓練",
    )
    assert result.status is MiningIncidentStatus.dismissed
    assert calls["control"] == ["resume"]          # qemu → resume
    assert calls["resource"].mining_exempt is True
    assert result.review_note == "教授的模型訓練"
    assert "mining_dismiss" in calls["audit"]
    assert warnings == []


def test_dismiss_leaves_a_machine_in_the_recycle_bin_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """擁有者把被暫停的機器刪到資源回收桶：解除事件只結案，不把它開起來。"""
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident, in_recycle_bin=True)
    result, warnings = mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=True,
        note="誤判",
    )
    assert result.status is MiningIncidentStatus.dismissed
    assert calls["control"] == []
    # 豁免照記：還原之後不該再被同一個誤判暫停
    assert calls["resource"].mining_exempt is True
    assert len(warnings) == 1
    assert "資源回收桶" in warnings[0]
    assert "資源回收桶" in (result.review_note or "")


def test_dismiss_records_resume_failure_in_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """恢復失敗不擋結案，但管理員要看得到「機器其實還停著」。"""
    incident = _incident(status=MiningIncidentStatus.suspended)
    _patch_review_deps(monkeypatch, incident)
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action: (_ for _ in ()).throw(
            RuntimeError("PVE down")
        ),
    )
    result, warnings = mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=False,
        note="誤判",
    )
    assert result.status is MiningIncidentStatus.dismissed
    assert "誤判" in (result.review_note or "")
    assert "恢復失敗" in (result.review_note or "")
    assert len(warnings) == 1
    assert warnings[0].startswith("恢復失敗")


def test_dismiss_deletes_evidence_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """誤判的存證沒有價值，結案時順手刪掉（失敗只記錄，不擋結案）。"""
    incident = _incident(
        status=MiningIncidentStatus.suspended, snapshot_name="mining-202607041200"
    )
    _patch_review_deps(monkeypatch, incident)
    deleted: list[tuple] = []
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "delete_snapshot",
        lambda node, vmid, rtype, snapname: deleted.append((vmid, snapname)),
    )
    mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=False,
        note=None,
    )
    assert deleted == [(101, "mining-202607041200")]


def test_dismiss_lxc_uses_start(monkeypatch: pytest.MonkeyPatch) -> None:
    incident = _incident(
        status=MiningIncidentStatus.suspended, resource_type="lxc"
    )
    calls = _patch_review_deps(monkeypatch, incident)
    mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=False,
        note=None,
    )
    assert calls["control"] == ["start"]


# ── 掃描游標推進 ─────────────────────────────────────────────────────────────


def test_scan_advances_cursor_even_on_rrd_failure(
    monkeypatch: pytest.MonkeyPatch, pve_calls: dict
) -> None:
    """抽 RRD 失敗的 VM，mining_checked_at 仍須推進（防輪替卡死）。"""
    session = _FakeSession()
    resource = _resource()
    config = _config()

    monkeypatch.setattr(
        mining_service,
        "_fetch_cpu_stats",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("RRD down")),
    )
    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: False,
    )

    mining_service._scan_one(
        session, resource, {"node": "pve1", "type": "qemu"}, config, now=NOW
    )
    assert resource.mining_checked_at == NOW


def test_scan_commits_incident_before_acting(
    monkeypatch: pytest.MonkeyPatch, pve_calls: dict
) -> None:
    """事件必須先 commit 再動作，commit 失敗才不會讓整組處置重放。"""

    class _CountingSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.commits = 0

        def commit(self) -> None:
            self.commits += 1

    session = _CountingSession()
    incident = _incident()
    commits_when_responding: list[int] = []

    monkeypatch.setattr(
        mining_service, "_fetch_cpu_stats", lambda *a, **k: (96.0, 1.0)
    )
    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: False,
    )
    monkeypatch.setattr(
        mining_service.mining_repo,
        "create_incident",
        lambda **kwargs: incident,
    )
    monkeypatch.setattr(
        mining_service,
        "respond_to_incident",
        lambda s, i, r, c, *, now: commits_when_responding.append(s.commits),
    )

    flagged = mining_service._scan_one(
        session, _resource(), {"node": "pve1", "type": "qemu"}, _config(), now=NOW
    )
    assert flagged is True
    assert commits_when_responding == [1]
    # 動作結果（快照名／暫停狀態）再寫回去一次
    assert session.commits == 2


def test_scan_advances_cursor_on_no_hit(
    monkeypatch: pytest.MonkeyPatch, pve_calls: dict
) -> None:
    """未命中閾值的 VM 也要推進游標，否則永遠佔住最舊清單。"""
    session = _FakeSession()
    resource = _resource()

    monkeypatch.setattr(
        mining_service, "_fetch_cpu_stats", lambda *a, **k: (30.0, 1.0)
    )
    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: False,
    )

    flagged = mining_service._scan_one(
        session, resource, {"node": "pve1", "type": "qemu"}, _config(), now=NOW
    )
    assert flagged is False
    assert resource.mining_checked_at == NOW
    assert pve_calls["control"] == []


def test_mining_suspend_fence_cannot_erase_snapshot_fence(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """The emergency continuation must not make an unresolved snapshot takeable."""
    import json
    from datetime import timedelta

    from app.models import ResourceOperationLease
    from app.repositories import resource_operation_lease as lease_repo
    from app.services.resource import operation_lease_service as leases

    engine = create_engine(
        f"sqlite:///{tmp_path / 'mining-fence.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(mining_service, "engine", engine)
    monkeypatch.setattr(mining_service, "SNAPSHOT_WAIT_TIMEOUT_SECONDS", 0.01)

    api = MagicMock()
    resource_api = api.nodes.return_value.qemu.return_value
    resource_api.snapshot.post.return_value = "UPID:snapshot"
    resource_api.status.suspend.post.return_value = "UPID:suspend"

    def task_status(task_id: str) -> dict:
        if task_id == "UPID:snapshot":
            return {"status": "running"}
        return {"status": "stopped", "exitstatus": "OK"}

    api.nodes.return_value.tasks.side_effect = lambda task_id: SimpleNamespace(
        status=SimpleNamespace(get=lambda task_id=task_id: task_status(task_id))
    )
    monkeypatch.setattr(operations, "get_proxmox_api_for_node", lambda _node: api)
    monkeypatch.setattr(proxmox_client, "get_proxmox_api_for_node", lambda _node: api)
    monkeypatch.setattr(proxmox_client, "get_connection_id_for_node", lambda _node: 1)
    monkeypatch.setattr(
        proxmox_client,
        "get_proxmox_settings",
        lambda _connection_id: SimpleNamespace(task_check_interval=0.001),
    )
    monkeypatch.setattr(
        mining_service.gpu_assignment_service,
        "attached_mapping_ids",
        lambda _vmid: [],
    )
    monkeypatch.setattr(mining_service, "_create_alert_event", lambda *args, **kwargs: None)
    monkeypatch.setattr(mining_service, "_notify_incident", lambda *args, **kwargs: None)
    monkeypatch.setattr(mining_service.audit_service, "log_action", lambda **kwargs: None)

    real_update = lease_repo.update_pending_tasks
    real_fallback = lease_repo.update_pending_tasks_for_owner

    def unknown_count(value: str) -> int:
        try:
            items = json.loads(value)
        except (TypeError, ValueError):
            return 0
        return sum(bool(item.get("unknown")) for item in items)

    def fail_snapshot_and_new_unknown_update(*args, **kwargs):
        updated = str(kwargs.get("updated") or "")
        expected = str(kwargs.get("expected") or "")
        if "UPID:snapshot" in updated:
            return False
        # Let the first pre-submission placeholder through.  For the later
        # suspend placeholder, force the owner-scoped fallback while leaving
        # known-UPID registration and completion writes available.
        if expected != "[]" and unknown_count(updated) > unknown_count(expected):
            return False
        return real_update(*args, **kwargs)

    def fail_snapshot_fallback(*args, **kwargs):
        if "UPID:snapshot" in str(kwargs.get("updated") or ""):
            return False
        return real_fallback(*args, **kwargs)

    monkeypatch.setattr(
        lease_repo, "update_pending_tasks", fail_snapshot_and_new_unknown_update
    )
    monkeypatch.setattr(
        lease_repo, "update_pending_tasks_for_owner", fail_snapshot_fallback
    )

    class _NoStartThread:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def start(self) -> None:
            pass

    monkeypatch.setattr(leases.threading, "Thread", _NoStartThread)
    incident = MiningIncident(
        vmid=101,
        user_id=uuid.uuid4(),
        node="pve1",
        resource_type="qemu",
        avg_cpu=97.5,
        window_hours=6,
        status=MiningIncidentStatus.detected,
        detected_at=NOW,
    )
    with Session(engine) as session:
        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )

    resource_api.status.suspend.post.assert_called_once_with()
    assert incident.status is MiningIncidentStatus.suspended

    # The snapshot registration failed durably, then the emergency suspend
    # used allow_unresolved=True.  Its placeholder/completion must not erase
    # the snapshot's unresolved fence or make the VM takeover-eligible.
    with Session(engine) as raw:
        row = raw.get(ResourceOperationLease, 101)
        assert row is not None
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        raw.add(row)
        raw.commit()
    with Session(engine) as other:
        assert leases.acquire(other, 101, "snapshot", "competitor", 60) is False
