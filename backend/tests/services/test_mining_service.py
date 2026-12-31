"""反挖礦處置管線測試（mock PVE / DB / email）。"""

from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.exceptions import (
    BadRequestError,
    ConflictError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.infrastructure.proxmox import client as proxmox_client
from app.infrastructure.proxmox import operations
from app.models import (
    AlertEvent,
    MiningIncident,
    MiningIncidentStatus,
    User,
    UserRole,
)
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
        "created_at": NOW - timedelta(days=3),
        "allocation_scope": "personal",
        "teaching_class_id": None,
        "request": None,
        "user": SimpleNamespace(email="stu@campus.edu", full_name="學生"),
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _EmptyResult:
    def first(self) -> None:
        return None

    def all(self) -> list:
        return []


def _noop_context():
    yield


class _FakeSession:
    def __init__(self) -> None:
        self.added: list = []

    def add(self, obj: object) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def in_transaction(self) -> bool:
        return False

    def refresh(self, obj: object) -> None:
        pass

    def flush(self) -> None:
        pass

    def get(self, model: type, key: object) -> None:
        return None

    def exec(self, *args: object, **kwargs: object) -> _EmptyResult:
        # 預設查不到任何列：告警去重查詢回空、待重試查詢回空
        return _EmptyResult()

    def execute(self, *args: object, **kwargs: object) -> None:
        return None

    @property
    def no_autoflush(self):
        return contextmanager(_noop_context)()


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
    # 等待逾時不代表任務失敗：PVE 端照跑，仍記錄快照名稱，
    # 否則之後完成的 mining-* 快照永遠不會被解除與自動清理找到
    assert incident.snapshot_name == "mining-202607041200"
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
        session.add(incident)
        session.commit()
        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )
        # 暫停後就 commit：這裡讀到的是資料庫裡的狀態
        assert incident.status is MiningIncidentStatus.suspended

    resource_api.status.suspend.post.assert_called_once_with()


def test_respond_suspend_failure_stays_detected(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _fail(*args: object) -> None:
        raise RuntimeError("PVE down")

    monkeypatch.setattr(mining_service.proxmox_service, "control", _fail)
    # 失敗後會讀回實際狀態確認：機器還在跑
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "get_status",
        lambda *_args: {"status": "running", "qmpstatus": "running"},
    )
    monkeypatch.setattr(mining_service, "HALT_CHECK_INTERVAL_SECONDS", 0.0)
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

    captured: dict = {"control": [], "emails": [], "subjects": []}
    monkeypatch.setattr(
        mining_service, "settings", SimpleNamespace(emails_enabled=True)
    )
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
    monkeypatch.setattr(
        mining_service, "_teacher_emails", lambda s, user_id, **_kw: []
    )
    def _send(*, email_to, subject, html_content):
        captured["subjects"].append(subject)
        captured["emails"].append(html_content)

    monkeypatch.setattr(mining_service, "send_email", _send)
    return captured


def _alert_messages(session: _FakeSession) -> list[str]:
    return [obj.message for obj in session.added if isinstance(obj, AlertEvent)]


@pytest.mark.parametrize(
    ("resource_fields", "attached", "done", "alert_text", "subject"),
    [
        (
            {},
            [],
            "暫停 VM",
            _ALERT_TEXT,
            "[SkyLab 安全] VMID 101 疑似挖礦，已自動處置",
        ),
        (
            {"allocation_scope": "teaching_class"},
            [],
            "（未暫停）",
            "疑似挖礦：VMID 101 過去 6 小時平均 CPU 97.5%，已存證，未自動暫停",
            "[SkyLab 安全] VMID 101 疑似挖礦，已存證未暫停",
        ),
        (
            {},
            ["gpu0"],
            "（未暫停）",
            "疑似挖礦：VMID 101 過去 6 小時平均 CPU 97.5%，已存證，未自動暫停",
            "[SkyLab 安全] VMID 101 疑似挖礦，已存證未暫停",
        ),
    ],
    ids=["ordinary", "class", "gpu"],
)
def test_alert_and_email_text_reflects_actual_action(
    notices: dict,
    monkeypatch: pytest.MonkeyPatch,
    resource_fields: dict,
    attached: list[str],
    done: str,
    alert_text: str,
    subject: str,
) -> None:
    _attached(monkeypatch, {101: attached})
    session = _FakeSession()
    incident = _incident()

    mining_service.respond_to_incident(
        session, incident, _resource(**resource_fields), _config(), now=NOW
    )

    assert _alert_messages(session) == [alert_text]
    assert notices["emails"] == [_email_text(incident.snapshot_name, done)]
    assert notices["subjects"] == [subject]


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
    assert _alert_messages(session) == [
        f"疑似挖礦：VMID 101 過去 6 小時平均 CPU 97.5%，已存證，未自動暫停；{note}"
    ]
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
    owner = SimpleNamespace(
        id=incident.user_id,
        is_active=owner_active,
        role=UserRole.student,
        token_version=0,
    )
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
        "find_resource",
        lambda vmid, **_kw: {
            "node": incident.node,
            "type": incident.resource_type,
            "vmid": vmid,
        },
    )
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action: calls["control"].append(action),
    )
    # 自動處置之後的樣子：VM 暫停中（``status`` 仍是 running），容器已停止
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "get_status",
        lambda _node, _vmid, rtype: (
            {"status": "running", "qmpstatus": "paused"}
            if rtype == "qemu"
            else {"status": "stopped"}
        ),
    )
    monkeypatch.setattr(
        mining_service.proxmox_service, "sync_onboot", lambda *_args: True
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
    assert calls["owner"].token_version == 1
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


def test_dismiss_leaves_a_template_mother_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """機器已轉成範本母機：解除事件只結案，不把它開起來。"""
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)
    monkeypatch.setattr(
        mining_service, "_is_platform_template_mother", lambda _s, _vmid: True
    )
    result, warnings = mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=False,
        note="誤判",
    )
    assert result.status is MiningIncidentStatus.dismissed
    assert calls["control"] == []
    assert len(warnings) == 1
    assert "範本" in warnings[0]
    assert "範本" in (result.review_note or "")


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
        session.add(incident)
        session.commit()
        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )
        # 暫停後就 commit：這裡讀到的是資料庫裡的狀態
        assert incident.status is MiningIncidentStatus.suspended

    resource_api.status.suspend.post.assert_called_once_with()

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


# ── 租約衝突：告警與通知不能消失，下一輪重掃重試 ──────────────────────────


@contextmanager
def _busy_lease(*args: object, **kwargs: object):
    raise ConflictError("machine busy")


def test_respond_lease_conflict_still_alerts_and_notifies(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """拿不到租約時存證與暫停做不了，但告警與通知仍要送出，並註明未暫停。"""
    monkeypatch.setattr(
        mining_service.operation_lease_service, "lease", _busy_lease
    )
    incident = _incident()
    mining_service.respond_to_incident(
        _FakeSession(), incident, _resource(), _config(), now=NOW
    )
    assert incident.status is MiningIncidentStatus.detected
    assert incident.snapshot_name is None
    assert pve_calls["snapshot"] == []
    assert pve_calls["control"] == []
    assert pve_calls["alerts"] == [101]
    assert pve_calls["emails"] == [101]


def test_respond_lease_conflict_dedupes_existing_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已送過告警的事件，重試時不重複寄信。"""
    monkeypatch.setattr(
        mining_service.operation_lease_service, "lease", _busy_lease
    )
    notified: list[int] = []

    def _alert(session: object, incident: object, config: object, **_kw: object) -> bool:
        return False  # 已有告警

    monkeypatch.setattr(mining_service, "_create_alert_event", _alert)
    monkeypatch.setattr(
        mining_service,
        "_notify_incident",
        lambda *_a, **_k: notified.append(1),
    )
    mining_service.respond_to_incident(
        _FakeSession(), _incident(), _resource(), _config(), now=NOW
    )
    assert notified == []


def test_scan_retries_pending_incident(monkeypatch: pytest.MonkeyPatch) -> None:
    """有未結案事件時，若處置沒完成（detected 且沒拍存證），重掃要重跑處置。"""

    class _RowsResult:
        def __init__(self, rows: list) -> None:
            self._rows = rows

        def all(self) -> list:
            return self._rows

        def first(self) -> object | None:
            return self._rows[0] if self._rows else None

    class _PendingSession(_FakeSession):
        def __init__(self, rows: list) -> None:
            super().__init__()
            self._rows = rows

        def exec(self, *args: object, **kwargs: object) -> _RowsResult:
            return _RowsResult(self._rows)

    pending = _incident()
    retried: list[object] = []
    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: True,
    )
    monkeypatch.setattr(
        mining_service,
        "respond_to_incident",
        lambda s, i, r, c, *, now: retried.append(i),
    )
    resource = _resource(user_id=pending.user_id)
    flagged = mining_service._scan_one(
        _PendingSession([pending]),
        resource,
        {"node": "pve1", "type": "qemu"},
        _config(),
        now=NOW,
    )
    assert flagged is False
    assert retried == [pending]
    assert resource.mining_checked_at == NOW


def test_pending_incident_retries_halt_only_and_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """已拍快照但仍是 detected 的事件（暫停失敗）也要重試，只補做暫停；
    自動暫停未開啟時不重跑。"""
    class _RowsResult:
        def __init__(self, rows: list) -> None:
            self._rows = rows

        def all(self) -> list:
            return self._rows

    class _RowSession(_FakeSession):
        def __init__(self, rows: list) -> None:
            super().__init__()
            self._rows = rows

        def exec(self, *args: object, **kwargs: object) -> _RowsResult:
            return _RowsResult(self._rows)

    done = _incident(snapshot_name="mining-202607041200")
    pending = _incident()
    assert mining_service._pending_detected_incident(
        _RowSession([done, pending]), 101, config=_config()
    ) is done
    assert (
        mining_service._pending_detected_incident(
            _RowSession([done]), 101, config=_config()
        )
        is done
    )
    assert (
        mining_service._pending_detected_incident(
            _RowSession([pending]), 101, config=_config(mining_auto_suspend=False)
        )
        is None
    )


# ── 存證快照逾時：任務已送出，仍記錄名稱 ──────────────────────────────────


def test_snapshot_evidence_timeout_records_name_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _timeout(*args: object, **kwargs: object) -> None:
        raise TimeoutError("task timed out")

    monkeypatch.setattr(
        mining_service.proxmox_service, "create_snapshot", _timeout
    )
    assert mining_service._snapshot_evidence(_incident(), now=NOW) == (
        "mining-202607041200",
        True,
    )


def test_snapshot_evidence_submission_failure_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("PVE down")

    monkeypatch.setattr(mining_service.proxmox_service, "create_snapshot", _fail)
    assert mining_service._snapshot_evidence(_incident(), now=NOW) == (None, False)


def test_email_marks_timed_out_snapshot_as_unknown(
    notices: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    _attached(monkeypatch, {101: []})

    def _timeout(*args: object, **kwargs: object) -> None:
        raise TimeoutError("task timed out")

    monkeypatch.setattr(
        mining_service.proxmox_service, "create_snapshot", _timeout
    )
    incident = _incident()
    mining_service.respond_to_incident(
        _FakeSession(), incident, _resource(), _config(), now=NOW
    )
    assert incident.snapshot_name == "mining-202607041200"
    assert incident.status is MiningIncidentStatus.suspended
    assert "存證快照（mining-202607041200，完成狀態未知）" in notices["emails"][0]


# ── 通知文字：依實際結果 ──────────────────────────────────────────────────


def test_respond_auto_suspend_disabled_says_not_attempted(notices: dict) -> None:
    session = _FakeSession()
    incident = _incident()
    mining_service.respond_to_incident(
        session,
        incident,
        _resource(),
        _config(mining_auto_suspend=False),
        now=NOW,
    )
    assert _alert_messages(session) == [
        "疑似挖礦：VMID 101 過去 6 小時平均 CPU 97.5%，未啟用自動處置，僅通知"
    ]
    assert notices["subjects"] == [
        "[SkyLab 安全] VMID 101 疑似挖礦，未啟用自動處置"
    ]
    assert "存證快照（未嘗試）" in notices["emails"][0]
    assert "（未暫停：未啟用自動處置）" in notices["emails"][0]


def test_respond_lease_conflict_notification_says_deferred(
    notices: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mining_service.operation_lease_service, "lease", _busy_lease
    )
    session = _FakeSession()
    incident = _incident()
    mining_service.respond_to_incident(
        session, incident, _resource(), _config(), now=NOW
    )
    assert _alert_messages(session) == [
        "疑似挖礦：VMID 101 過去 6 小時平均 CPU 97.5%，機器忙碌，處置延後，未暫停"
    ]
    assert notices["subjects"] == [
        "[SkyLab 安全] VMID 101 疑似挖礦，處置延後未暫停"
    ]
    assert "存證快照（未嘗試）" in notices["emails"][0]
    assert "（未暫停：機器忙碌，處置延後）" in notices["emails"][0]


def test_create_alert_event_dedupes_by_incident() -> None:
    class _DedupSession(_FakeSession):
        def exec(self, *args: object, **kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(first=lambda: object())

    session = _DedupSession()
    created = mining_service._create_alert_event(
        session, _incident(), _config()  # type: ignore[arg-type]
    )
    assert created is False
    assert session.added == []


# ── 解除備註：失敗原因不能被截掉 ──────────────────────────────────────────


def test_append_review_note_preserves_failure_reason_over_long_note() -> None:
    result = mining_service._append_review_note("備註" * 512, "恢復失敗：PVE down")
    assert len(result) <= 1024
    assert result.endswith(" | 恢復失敗：PVE down")
    assert "恢復失敗：PVE down" in result


def test_append_review_note_without_note_keeps_extra() -> None:
    assert mining_service._append_review_note(None, "存證快照刪除失敗：busy") == (
        "存證快照刪除失敗：busy"
    )


# ── M-530：快照逾時鎖著機器時先等鎖解除、重試只補做暫停 ────────────────────


def test_respond_existing_snapshot_skips_snapshot_but_halts(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """重試時快照名已記下：不重拍，只補做暫停。"""
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "get_config",
        lambda *_args, **_kwargs: {},
    )
    incident = _incident(snapshot_name="mining-202607041200")
    mining_service.respond_to_incident(
        _FakeSession(), incident, _resource(), _config(), now=NOW
    )
    assert pve_calls["snapshot"] == []
    assert pve_calls["control"] == [("pve1", 101, "qemu", "suspend")]
    assert incident.status is MiningIncidentStatus.suspended


def test_respond_snapshot_timeout_waits_for_lock_before_halt(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快照逾時後 PVE 還鎖著機器：等鎖解除才送暫停，不撞鎖。"""
    monkeypatch.setattr(mining_service, "SNAPSHOT_LOCK_WAIT_INTERVAL_SECONDS", 0.0)

    def _timeout(*args: object, **kwargs: object) -> None:
        raise TimeoutError("task timed out")

    monkeypatch.setattr(
        mining_service.proxmox_service, "create_snapshot", _timeout
    )
    locks = [{"lock": "snapshot"}, {"lock": "snapshot"}, {}]
    seen: list[bool] = []

    def _get_config(*_args: object, **_kwargs: object) -> dict:
        seen.append(True)
        return locks.pop(0) if locks else {}

    monkeypatch.setattr(mining_service.proxmox_service, "get_config", _get_config)
    incident = _incident()
    mining_service.respond_to_incident(
        _FakeSession(), incident, _resource(), _config(), now=NOW
    )
    assert len(seen) == 3
    assert pve_calls["control"] == [("pve1", 101, "qemu", "suspend")]
    assert incident.status is MiningIncidentStatus.suspended


# ── M-531：暫停與快照名稱要在警告與通知之前落地 ─────────────────────────────


def test_respond_commits_snapshot_name_before_halt(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _CountingSession(_FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self.commits = 0

        def commit(self) -> None:
            self.commits += 1

    session = _CountingSession()
    incident = _incident()
    at_halt: list[tuple[str | None, int]] = []

    def _control(node, vmid, rtype, action):
        at_halt.append((incident.snapshot_name, session.commits))
        return True

    monkeypatch.setattr(mining_service.proxmox_service, "control", _control)
    mining_service.respond_to_incident(
        session, incident, _resource(), _config(), now=NOW
    )
    assert at_halt and at_halt[0][0] is not None
    assert at_halt[0][1] >= 1


def test_respond_notify_failure_keeps_suspended_committed(
    pve_calls: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """通知拋錯時，暫停狀態已 commit，不會被回滾成 detected。"""
    incident = _incident()
    committed_statuses: list[MiningIncidentStatus] = []

    class _RecordingSession(_FakeSession):
        def commit(self) -> None:
            committed_statuses.append(incident.status)

    session = _RecordingSession()
    statuses_at_alert: list[MiningIncidentStatus] = []

    def _create_alert(*_args: object, **_kwargs: object) -> bool:
        # 建立告警之前，暫停狀態就必須已經 commit 一次：
        # 只在告警之後才落地，告警或通知中途失敗仍可能把狀態回滾。
        statuses_at_alert.extend(committed_statuses)
        return True

    def _notify(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("smtp down")

    monkeypatch.setattr(mining_service, "_create_alert_event", _create_alert)
    monkeypatch.setattr(mining_service, "_notify_incident", _notify)
    with pytest.raises(RuntimeError, match="smtp down"):
        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )
    assert incident.status is MiningIncidentStatus.suspended
    assert MiningIncidentStatus.suspended in committed_statuses
    assert MiningIncidentStatus.suspended in statuses_at_alert


# ── L-637：對未暫停的 detected 事件停權也要停機 ────────────────────────────


def test_ban_requires_machine_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    """停權也要先取得這台機器的租約：拿不到時不結案、不停權帳號。"""
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)

    @contextmanager
    def _busy_lease(*args: object, **kwargs: object):
        raise ConflictError("machine busy")

    monkeypatch.setattr(mining_service.operation_lease_service, "lease", _busy_lease)
    with pytest.raises(ConflictError):
        mining_service.ban_incident(
            session=_FakeSession(), incident_id=incident.id, admin=_admin()
        )
    assert incident.status is MiningIncidentStatus.suspended
    assert calls["owner"].is_active is True


def test_ban_detected_halts_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    incident = _incident(status=MiningIncidentStatus.detected)
    calls = _patch_review_deps(monkeypatch, incident)
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "get_status",
        lambda *_args: {"status": "running", "qmpstatus": "running"},
    )
    result = mining_service.ban_incident(
        session=_FakeSession(), incident_id=incident.id, admin=_admin()
    )
    assert result.status is MiningIncidentStatus.banned
    assert calls["control"] == ["suspend"]
    assert result.suspended_at is not None
    assert calls["owner"].is_active is False


def test_ban_detected_halt_failure_records_note_but_still_bans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident = _incident(status=MiningIncidentStatus.detected)
    calls = _patch_review_deps(monkeypatch, incident)
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "control",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("PVE down")),
    )
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "get_status",
        lambda *_args: {"status": "running", "qmpstatus": "running"},
    )
    monkeypatch.setattr(mining_service, "HALT_CHECK_INTERVAL_SECONDS", 0.0)
    result = mining_service.ban_incident(
        session=_FakeSession(), incident_id=incident.id, admin=_admin()
    )
    assert result.status is MiningIncidentStatus.banned
    assert calls["owner"].is_active is False
    assert "仍在執行" in (result.review_note or "")


# ── M-289／L-1368：停權和一般停用同一套保護，token 也要作廢 ──────────────────


def test_ban_rejects_deactivating_self(monkeypatch: pytest.MonkeyPatch) -> None:
    """管理員停權自己的事件：擋下，事件維持未結案、帳號仍啟用。"""
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)
    calls["owner"].role = UserRole.admin
    with pytest.raises(PermissionDeniedError):
        mining_service.ban_incident(
            session=_FakeSession(),
            incident_id=incident.id,
            admin=SimpleNamespace(id=incident.user_id),
        )
    assert incident.status is MiningIncidentStatus.suspended
    assert calls["owner"].is_active is True
    assert calls["owner"].token_version == 0


class _CountSession(_FakeSession):
    def __init__(self, other_admins: int) -> None:
        super().__init__()
        self._other_admins = other_admins

    def exec(self, *args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            one=lambda: self._other_admins, all=lambda: [], first=lambda: None
        )


def test_ban_rejects_removing_last_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)
    calls["owner"].role = UserRole.admin
    with pytest.raises(BadRequestError):
        mining_service.ban_incident(
            session=_CountSession(0), incident_id=incident.id, admin=_admin()
        )
    assert incident.status is MiningIncidentStatus.suspended
    assert calls["owner"].is_active is True
    assert calls["owner"].token_version == 0


def test_ban_admin_allowed_when_other_admin_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)
    calls["owner"].role = UserRole.admin
    result = mining_service.ban_incident(
        session=_CountSession(1), incident_id=incident.id, admin=_admin()
    )
    assert result.status is MiningIncidentStatus.banned
    assert calls["owner"].is_active is False
    assert calls["owner"].token_version == 1


def test_ban_already_inactive_owner_does_not_bump_token_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident, owner_active=False)
    result = mining_service.ban_incident(
        session=_FakeSession(), incident_id=incident.id, admin=_admin()
    )
    assert result.status is MiningIncidentStatus.banned
    assert calls["owner"].is_active is False
    assert calls["owner"].token_version == 0


def test_ban_deletes_push_subscriptions_when_token_version_bumped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """停權作廢既有登入時，推播訂閱也要刪。"""
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)
    deleted: list[uuid.UUID] = []
    monkeypatch.setattr(
        mining_service.push_repo,
        "delete_subscriptions_for_user",
        lambda *, session, user_id: deleted.append(user_id),
    )

    mining_service.ban_incident(
        session=_FakeSession(), incident_id=incident.id, admin=_admin()
    )

    assert deleted == [calls["owner"].id]


def test_ban_keeps_push_subscriptions_when_already_inactive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已停用的帳號 token_version 不變，不該刪訂閱。"""
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident, owner_active=False)
    deleted: list[uuid.UUID] = []
    monkeypatch.setattr(
        mining_service.push_repo,
        "delete_subscriptions_for_user",
        lambda *, session, user_id: deleted.append(user_id),
    )

    mining_service.ban_incident(
        session=_FakeSession(), incident_id=incident.id, admin=_admin()
    )

    assert deleted == []


# ── M-290：結案之後只用結案後的樣本判定 ─────────────────────────────────────


class _RowsSession(_FakeSession):
    def __init__(self, rows: list) -> None:
        super().__init__()
        self._rows = rows

    def exec(self, *args: object, **kwargs: object) -> SimpleNamespace:
        rows = self._rows
        return SimpleNamespace(
            all=lambda: rows, first=lambda: rows[0] if rows else None
        )


def test_scan_ignores_samples_before_latest_review(monkeypatch: pytest.MonkeyPatch) -> None:
    """結案前的高 CPU 樣本不能再判一次：只有結案後的一點，覆蓋率不足。"""
    reviewed_at = NOW - timedelta(minutes=30)
    prior = _incident(
        status=MiningIncidentStatus.dismissed,
        reviewed_at=reviewed_at,
        detected_at=NOW - timedelta(hours=1),
    )
    resource = _resource(user_id=prior.user_id)
    rrd = [
        {"time": (NOW - timedelta(minutes=30 * i)).timestamp(), "cpu": 0.95}
        for i in range(12)
    ]
    created: list[dict] = []

    def _create_incident(**kwargs: object) -> SimpleNamespace:
        created.append(kwargs)
        return _incident()

    monkeypatch.setattr(
        mining_service.proxmox_service, "get_rrd_data", lambda *_a, **_k: rrd
    )
    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: False,
    )
    monkeypatch.setattr(mining_service.mining_repo, "create_incident", _create_incident)
    monkeypatch.setattr(
        mining_service.audit_service, "log_action", lambda **kwargs: None
    )
    monkeypatch.setattr(
        mining_service, "respond_to_incident", lambda *args, **kwargs: None
    )
    flagged = mining_service._scan_one(
        _RowsSession([prior]),
        resource,
        {"node": "pve1", "type": "qemu"},
        _config(),
        now=NOW,
    )
    assert flagged is False
    assert created == []
    assert resource.mining_checked_at == NOW


def test_scan_without_prior_review_flags_same_samples(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """沒有結案過的事件時，同一份高 CPU 樣本會命中：證明上面那份樣本本身成立。"""
    resource = _resource()
    rrd = [
        {"time": (NOW - timedelta(minutes=30 * i)).timestamp(), "cpu": 0.95}
        for i in range(12)
    ]
    created: list[dict] = []

    def _create_incident(**kwargs: object) -> SimpleNamespace:
        created.append(kwargs)
        return _incident()

    monkeypatch.setattr(
        mining_service.proxmox_service, "get_rrd_data", lambda *_a, **_k: rrd
    )
    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: False,
    )
    monkeypatch.setattr(mining_service.mining_repo, "create_incident", _create_incident)
    monkeypatch.setattr(
        mining_service.audit_service, "log_action", lambda **kwargs: None
    )
    monkeypatch.setattr(
        mining_service, "respond_to_incident", lambda *args, **kwargs: None
    )
    flagged = mining_service._scan_one(
        _RowsSession([]),
        resource,
        {"node": "pve1", "type": "qemu"},
        _config(),
        now=NOW,
    )
    assert flagged is True
    assert len(created) == 1
    assert resource.mining_checked_at == NOW


def test_fetch_cpu_stats_filters_by_since(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list] = []

    def capture(rrd, *, window_hours, now):
        seen.append(list(rrd))
        return (90.0, 1.0)

    monkeypatch.setattr(mining_service, "cpu_stats", capture)
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "get_rrd_data",
        lambda *_a, **_k: [
            {"time": (NOW - timedelta(hours=2)).timestamp(), "cpu": 0.99},
            {"time": (NOW - timedelta(minutes=30)).timestamp(), "cpu": 0.99},
            {"time": NOW.timestamp(), "cpu": 0.5},
        ],
    )
    result = mining_service._fetch_cpu_stats(
        SimpleNamespace(vmid=7),
        {"node": "pve1", "type": "qemu"},
        window_hours=6,
        now=NOW,
        since=NOW - timedelta(hours=1),
    )
    assert result == (90.0, 1.0)
    assert [point["cpu"] for point in seen[0]] == [0.99, 0.5]


# ── M-291：VMID 被新機器沿用時，舊事件不碰新機器 ─────────────────────────────


def test_dismiss_stale_incident_only_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """新機器建立時間晚於事件偵測：只結案，不恢復、不設豁免。"""
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)
    calls["resource"].created_at = NOW + timedelta(hours=1)
    result, warnings = mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=True,
        note="誤判",
    )
    assert result.status is MiningIncidentStatus.dismissed
    assert calls["control"] == []
    assert calls["resource"].mining_exempt is False
    assert any("僅結案" in warning for warning in warnings)


def test_ban_stale_incident_does_not_halt_new_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident = _incident(status=MiningIncidentStatus.detected)
    calls = _patch_review_deps(monkeypatch, incident)
    calls["resource"].created_at = NOW + timedelta(hours=1)
    result = mining_service.ban_incident(
        session=_FakeSession(), incident_id=incident.id, admin=_admin()
    )
    assert result.status is MiningIncidentStatus.banned
    assert calls["control"] == []
    assert calls["owner"].is_active is False


def test_scan_stale_open_incident_does_not_block_new_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pending = _incident()
    retried: list[object] = []
    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: True,
    )
    monkeypatch.setattr(
        mining_service,
        "respond_to_incident",
        lambda s, i, r, c, *, now: retried.append(i),
    )
    monkeypatch.setattr(
        mining_service, "_fetch_cpu_stats", lambda *a, **k: (30.0, 1.0)
    )
    # 新機器建立時間晚於舊事件偵測：VMID 已被沿用，舊事件不擋新機器
    resource = _resource(created_at=pending.detected_at + timedelta(hours=1))
    flagged = mining_service._scan_one(
        _RowsSession([pending]),
        resource,
        {"node": "pve1", "type": "qemu"},
        _config(),
        now=NOW,
    )
    assert flagged is False
    assert retried == []
    assert resource.mining_checked_at == NOW


def test_dismiss_after_ownership_transfer_still_resumes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一台機器轉移給別人（建立時間早於事件）：解除仍恢復並可設豁免。"""
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)
    calls["resource"].user_id = uuid.uuid4()
    assert calls["resource"].user_id != incident.user_id
    assert calls["resource"].created_at < incident.detected_at
    result, warnings = mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=True,
        note="誤判",
    )
    assert result.status is MiningIncidentStatus.dismissed
    assert calls["control"] == ["resume"]
    assert calls["resource"].mining_exempt is True
    assert warnings == []


def test_ban_after_ownership_transfer_still_halts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一台機器轉移給別人：對 detected 事件停權仍要停機。"""
    incident = _incident(status=MiningIncidentStatus.detected)
    calls = _patch_review_deps(monkeypatch, incident)
    calls["resource"].user_id = uuid.uuid4()
    assert calls["resource"].user_id != incident.user_id
    assert calls["resource"].created_at < incident.detected_at
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "get_status",
        lambda *_args: {"status": "running", "qmpstatus": "running"},
    )
    result = mining_service.ban_incident(
        session=_FakeSession(), incident_id=incident.id, admin=_admin()
    )
    assert result.status is MiningIncidentStatus.banned
    assert calls["control"] == ["suspend"]
    assert calls["owner"].is_active is False


# ── L-1369：恢復與刪快照用機器目前所在的節點 ────────────────────────────────


def test_dismiss_uses_current_node_for_resume_and_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident = _incident(
        status=MiningIncidentStatus.suspended, snapshot_name="mining-202607041200"
    )
    calls = _patch_review_deps(monkeypatch, incident)
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "find_resource",
        lambda vmid, **_kw: {"node": "pve2", "type": "qemu", "vmid": vmid},
    )
    controls: list[tuple] = []
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action: controls.append((node, vmid, action)),
    )
    deleted: list[tuple] = []
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "delete_snapshot",
        lambda node, vmid, rtype, snapname: deleted.append((node, vmid, snapname)),
    )
    mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=False,
        note=None,
    )
    assert controls == [("pve2", 101, "resume")]
    assert deleted == [("pve2", 101, "mining-202607041200")]


def test_dismiss_node_lookup_failure_does_not_use_stale_node(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident = _incident(status=MiningIncidentStatus.suspended)
    calls = _patch_review_deps(monkeypatch, incident)

    def _not_found(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("PVE lookup failed")

    monkeypatch.setattr(mining_service.proxmox_service, "find_resource", _not_found)
    result, warnings = mining_service.dismiss_incident(
        session=_FakeSession(),
        incident_id=incident.id,
        admin=_admin(),
        exempt=False,
        note=None,
    )
    assert result.status is MiningIncidentStatus.dismissed
    assert calls["control"] == []
    assert any("查不到機器目前所在的節點" in warning for warning in warnings)


# ── 重試處置：豁免、節點更新、取得租約後的重讀、延後後成功 ───────────────────


def test_scan_does_not_retry_pending_incident_for_exempt_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """豁免機器已有 detected 事件：重掃不重跑處置，游標照樣推進。"""

    class _RowsResult:
        def __init__(self, rows: list) -> None:
            self._rows = rows

        def all(self) -> list:
            return self._rows

        def first(self) -> object | None:
            return self._rows[0] if self._rows else None

    class _PendingSession(_FakeSession):
        def __init__(self, rows: list) -> None:
            super().__init__()
            self._rows = rows

        def exec(self, *args: object, **kwargs: object) -> _RowsResult:
            return _RowsResult(self._rows)

    pending = _incident()
    retried: list[object] = []
    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: True,
    )
    monkeypatch.setattr(
        mining_service,
        "respond_to_incident",
        lambda s, i, r, c, *, now: retried.append(i),
    )
    resource = _resource(user_id=pending.user_id, mining_exempt=True)
    flagged = mining_service._scan_one(
        _PendingSession([pending]),
        resource,
        {"node": "pve1", "type": "qemu"},
        _config(),
        now=NOW,
    )
    assert flagged is False
    assert retried == []
    assert resource.mining_checked_at == NOW


def test_scan_fallback_retry_skips_exempt_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """查詢沒回列的舊重跑路徑：豁免機器一樣不重跑處置。"""
    pending = _incident()
    retried: list[object] = []
    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: True,
    )
    monkeypatch.setattr(
        mining_service, "_open_incidents_for_vmid", lambda session, vmid: []
    )
    monkeypatch.setattr(
        mining_service,
        "_pending_detected_incident",
        lambda session, vmid, *, config: pending,
    )
    monkeypatch.setattr(
        mining_service,
        "respond_to_incident",
        lambda s, i, r, c, *, now: retried.append(i),
    )
    resource = _resource(user_id=pending.user_id, mining_exempt=True)
    flagged = mining_service._scan_one(
        _FakeSession(),
        resource,
        {"node": "pve1", "type": "qemu"},
        _config(),
        now=NOW,
    )
    assert flagged is False
    assert retried == []
    assert resource.mining_checked_at == NOW


def test_scan_refreshes_pending_node_before_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """重試前以這輪掃描看到的節點更新事件；沒看到節點時不動。"""

    class _RowsResult:
        def __init__(self, rows: list) -> None:
            self._rows = rows

        def all(self) -> list:
            return self._rows

        def first(self) -> object | None:
            return self._rows[0] if self._rows else None

    class _PendingSession(_FakeSession):
        def __init__(self, rows: list) -> None:
            super().__init__()
            self._rows = rows

        def exec(self, *args: object, **kwargs: object) -> _RowsResult:
            return _RowsResult(self._rows)

    monkeypatch.setattr(
        mining_service.mining_repo,
        "has_open_incident",
        lambda *, session, vmid: True,
    )
    seen_nodes: list[str] = []

    def _respond(s: object, i: object, r: object, c: object, *, now: object) -> None:
        seen_nodes.append(i.node)  # type: ignore[attr-defined]

    monkeypatch.setattr(mining_service, "respond_to_incident", _respond)
    moved = _incident(node="pve-old")
    mining_service._scan_one(
        _PendingSession([moved]),
        _resource(user_id=moved.user_id),
        {"node": "pve2", "type": "qemu"},
        _config(),
        now=NOW,
    )
    assert moved.node == "pve2"
    assert seen_nodes == ["pve2"]

    stayed = _incident(node="pve-old")
    mining_service._scan_one(
        _PendingSession([stayed]),
        _resource(user_id=stayed.user_id),
        {"type": "qemu"},
        _config(),
        now=NOW,
    )
    assert stayed.node == "pve-old"
    assert seen_nodes == ["pve2", "pve-old"]


def _retry_engine(tmp_path, monkeypatch: pytest.MonkeyPatch):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'mining-retry.db'}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(mining_service, "engine", engine)
    return engine


def _retry_incident() -> MiningIncident:
    return MiningIncident(
        vmid=101,
        user_id=uuid.uuid4(),
        node="pve1",
        resource_type="qemu",
        avg_cpu=97.5,
        window_hours=6,
        status=MiningIncidentStatus.detected,
        detected_at=NOW,
    )


def test_respond_skips_incident_closed_while_waiting_for_lease(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """取得租約之前管理員已結案：重讀後狀態不是 detected，不拍存證、不暫停。"""
    engine = _retry_engine(tmp_path, monkeypatch)
    incident = _retry_incident()
    with Session(engine) as session:
        session.add(incident)
        session.commit()

        @contextmanager
        def dismissing_lease(*args: object, **kwargs: object):
            with Session(engine) as other:
                row = other.get(MiningIncident, incident.id)
                assert row is not None
                row.status = MiningIncidentStatus.dismissed
                other.add(row)
                other.commit()
            yield

        monkeypatch.setattr(
            mining_service.operation_lease_service, "lease", dismissing_lease
        )
        controls: list[tuple] = []
        snapshots: list[tuple] = []
        monkeypatch.setattr(
            mining_service.proxmox_service,
            "control",
            lambda *args: controls.append(args),
        )
        monkeypatch.setattr(
            mining_service.proxmox_service,
            "create_snapshot",
            lambda *args, **kwargs: snapshots.append(args),
        )

        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )

        assert controls == []
        assert snapshots == []
        assert incident.status is MiningIncidentStatus.dismissed


def test_respond_retry_after_deferred_updates_alert_and_notifies(
    monkeypatch: pytest.MonkeyPatch, tmp_path, notices: dict
) -> None:
    """第一次租約衝突、第二次成功：共寄兩封，第二封是已自動處置；
    告警只有一筆，訊息改成已觸發自動處置。"""
    engine = _retry_engine(tmp_path, monkeypatch)
    real_lease = mining_service.operation_lease_service.lease
    remaining_failures = [1]

    @contextmanager
    def flaky_lease(*args: object, **kwargs: object):
        if remaining_failures[0] > 0:
            remaining_failures[0] -= 1
            raise ConflictError("machine busy")
        with real_lease(*args, **kwargs):
            yield

    monkeypatch.setattr(mining_service.operation_lease_service, "lease", flaky_lease)
    incident = _retry_incident()
    with Session(engine) as session:
        session.add(incident)
        session.commit()
        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )
        assert incident.status is MiningIncidentStatus.detected
        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )
        assert incident.status is MiningIncidentStatus.suspended

    assert notices["control"] == ["suspend"]
    assert len(notices["subjects"]) == 2
    assert "處置延後" in notices["subjects"][0]
    assert "已自動處置" in notices["subjects"][1]
    with Session(engine) as session:
        alerts = session.exec(select(AlertEvent)).all()
    assert len(alerts) == 1
    assert "已觸發自動處置" in alerts[0].message
    assert "機器忙碌" not in alerts[0].message


def test_respond_retry_still_busy_does_not_notify_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path, notices: dict
) -> None:
    """第二次仍拿不到租約：不重寄信，告警訊息維持處置延後。"""
    engine = _retry_engine(tmp_path, monkeypatch)
    real_lease = mining_service.operation_lease_service.lease
    remaining_failures = [2]

    @contextmanager
    def flaky_lease(*args: object, **kwargs: object):
        if remaining_failures[0] > 0:
            remaining_failures[0] -= 1
            raise ConflictError("machine busy")
        with real_lease(*args, **kwargs):
            yield

    monkeypatch.setattr(mining_service.operation_lease_service, "lease", flaky_lease)
    incident = _retry_incident()
    with Session(engine) as session:
        session.add(incident)
        session.commit()
        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )
        mining_service.respond_to_incident(
            session, incident, _resource(), _config(), now=NOW
        )
        assert incident.status is MiningIncidentStatus.detected

    assert notices["control"] == []
    assert notices["subjects"] == [
        "[SkyLab 安全] VMID 101 疑似挖礦，處置延後未暫停"
    ]
    with Session(engine) as session:
        alerts = session.exec(select(AlertEvent)).all()
    assert len(alerts) == 1
    assert "機器忙碌，處置延後，未暫停" in alerts[0].message


# ── 取得租約後重讀：另一位管理員已結案時不能覆蓋 ─────────────────────────────


def _review_race_setup(tmp_path, monkeypatch: pytest.MonkeyPatch, name: str):
    """建立 suspended 事件與擁有者，回傳 (engine, incident_id)。"""
    engine = create_engine(
        f"sqlite:///{tmp_path / name}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    owner = User(
        email="owner@campus.edu",
        hashed_password="hashed",
        role=UserRole.student,
    )
    incident = MiningIncident(
        vmid=101,
        user_id=owner.id,
        node="pve1",
        resource_type="qemu",
        avg_cpu=97.5,
        window_hours=6,
        status=MiningIncidentStatus.suspended,
        detected_at=NOW,
    )
    incident_id = incident.id
    with Session(engine) as session:
        session.add(owner)
        session.add(incident)
        session.commit()
    return engine, incident_id


def _closing_lease(engine, incident_id, closed_status):
    @contextmanager
    def lease(*args: object, **kwargs: object):
        # 取得租約之前，另一位管理員已用另一個 Session 結案並釋放租約
        with Session(engine) as other:
            row = other.get(MiningIncident, incident_id)
            assert row is not None
            row.status = closed_status
            other.add(row)
            other.commit()
        yield

    return lease


def test_ban_rechecks_incident_after_lease_when_already_dismissed(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """等租約期間事件已被解除：停權要擋下，不停權帳號、不覆蓋結案狀態。"""
    engine, incident_id = _review_race_setup(
        tmp_path, monkeypatch, "mining-ban-race.db"
    )
    controls: list[tuple] = []
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "control",
        lambda *args: controls.append(args),
    )
    monkeypatch.setattr(
        mining_service.operation_lease_service,
        "lease",
        _closing_lease(engine, incident_id, MiningIncidentStatus.dismissed),
    )
    with Session(engine) as session:
        with pytest.raises(BadRequestError):
            mining_service.ban_incident(
                session=session, incident_id=incident_id, admin=_admin()
            )
    assert controls == []
    with Session(engine) as session:
        assert (
            session.get(MiningIncident, incident_id).status  # type: ignore[union-attr]
            is MiningIncidentStatus.dismissed
        )
        owner = session.exec(
            select(User).where(User.email == "owner@campus.edu")
        ).first()
        assert owner is not None
        assert owner.is_active is True


def test_dismiss_rechecks_incident_after_lease_when_already_banned(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """等租約期間事件已被停權：解除要擋下，不恢復機器、不覆蓋結案狀態。"""
    engine, incident_id = _review_race_setup(
        tmp_path, monkeypatch, "mining-dismiss-race.db"
    )
    controls: list[tuple] = []
    deleted: list[tuple] = []
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "control",
        lambda *args: controls.append(args),
    )
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "find_resource",
        lambda vmid, **_kw: {"node": "pve1", "type": "qemu", "vmid": vmid},
    )
    monkeypatch.setattr(
        mining_service.proxmox_service,
        "delete_snapshot",
        lambda *args: deleted.append(args),
    )
    monkeypatch.setattr(
        mining_service.operation_lease_service,
        "lease",
        _closing_lease(engine, incident_id, MiningIncidentStatus.banned),
    )
    with Session(engine) as session:
        with pytest.raises(BadRequestError):
            mining_service.dismiss_incident(
                session=session,
                incident_id=incident_id,
                admin=_admin(),
                exempt=False,
                note=None,
            )
    assert controls == []
    assert deleted == []
    with Session(engine) as session:
        assert (
            session.get(MiningIncident, incident_id).status  # type: ignore[union-attr]
            is MiningIncidentStatus.banned
        )
