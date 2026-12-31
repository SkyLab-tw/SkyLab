"""app.services.monitoring.alert_service：取樣邊界、重複樣本、Email 失敗、確認告警與 tick 早退路徑。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.exceptions import ProxmoxError
from app.models import AlertEvent, AlertMetric, AlertScope
from app.services.monitoring import alert_service
from app.services.monitoring.alert_service import (
    MetricSample,
    collect_samples,
    evaluate,
    inactive_vm_targets,
)

NOW = datetime(2026, 7, 4, 12, 0, 0, tzinfo=timezone.utc)


class FakeConfig:
    alerts_enabled = True
    alert_cpu_threshold = 90.0
    alert_memory_threshold = 90.0
    alert_disk_threshold = 90.0
    alert_cooldown_minutes = 30
    alert_check_interval_seconds = 60


def _session_config(*, session: Any) -> FakeConfig:
    return FakeConfig()


class _FakeSession:
    def __call__(self, _engine: Any) -> _FakeSession:
        return self

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None


@pytest.fixture(autouse=True)
def _reset_tick(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(alert_service._tick_state, "last_run_monotonic", None)


def test_collect_samples_skips_nameless_node_and_vmidless_resource() -> None:
    samples = collect_samples(
        [{"node": "", "cpu": 0.5}],
        [{"vmid": None, "status": "running", "cpu": 0.5}],
    )
    assert samples == []


def test_inactive_vm_targets_ignores_resources_without_vmid() -> None:
    result = inactive_vm_targets(
        [{"vmid": None, "status": "running"}],
        {(None, "100")},
        complete=True,
    )
    assert result == {(None, "100")}


def test_evaluate_duplicate_samples_open_one_alert() -> None:
    sample = MetricSample(scope="node", target="pve1", metric="cpu", value=95.0)
    decision = evaluate([sample, sample], [], FakeConfig(), NOW)
    assert decision.new_alerts == [sample]


def _alert(connection_id: int | None = None) -> AlertEvent:
    return AlertEvent(
        scope=AlertScope.vm,
        connection_id=connection_id,
        target="100",
        metric=AlertMetric.cpu,
        value=95.0,
        threshold=90.0,
        message="vm 100 cpu",
        created_at=NOW,
    )


def _node_alert(connection_id: int | None = None) -> AlertEvent:
    return AlertEvent(
        scope=AlertScope.node,
        connection_id=connection_id,
        target="pve3",
        metric=AlertMetric.disk,
        value=95.0,
        threshold=90.0,
        message="node pve3 disk",
        created_at=NOW,
    )


def test_send_alert_emails_logs_failed_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        alert_service, "settings", SimpleNamespace(emails_enabled=True)
    )
    sent: list[tuple[str, str]] = []

    def fake_send(*, email_to: str, subject: str, html_content: str) -> None:
        if email_to == "bad@example.com":
            raise RuntimeError("smtp down")
        sent.append((email_to, subject))

    exceptions: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(alert_service, "send_email", fake_send)
    # logger.exception 會附上例外內容與 traceback，否則寄信失敗的原因查不出來
    monkeypatch.setattr(
        alert_service.logger,
        "exception",
        lambda msg, *a, **k: exceptions.append((msg, a)),
    )
    # 失敗的收件人放第一位：寄信迴圈不可因第一封失敗就停下，
    # 後面的收件人仍要收到信。
    alert_service._send_alert_emails(
        ["bad@example.com", "ok@example.com"],
        [alert_service._alert_email_payload(_alert(1), {1: "lab"})],
    )
    assert sent == [("ok@example.com", "[SkyLab 警告] 100 cpu 95%（lab）")]
    assert exceptions == [
        ("Failed to send alert email to %s for %s/%s", ("bad@example.com", "100", "cpu"))
    ]


def test_send_alert_emails_skips_when_email_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        alert_service, "settings", SimpleNamespace(emails_enabled=False)
    )
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(alert_service, "send_email", lambda **kw: sent.append(kw))
    errors: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(
        alert_service.logger, "error", lambda msg, *a, **k: errors.append((msg, a))
    )
    alert_service._send_alert_emails(
        ["admin@example.com"],
        [alert_service._alert_email_payload(_alert(1), {})],
    )
    assert sent == []
    assert len(errors) == 1
    assert "not configured" in errors[0][0]


def test_send_alert_emails_escapes_html(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        alert_service, "settings", SimpleNamespace(emails_enabled=True)
    )
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(alert_service, "send_email", lambda **kw: sent.append(kw))
    alert = AlertEvent(
        scope=AlertScope.vm,
        target="100<b>",
        metric=AlertMetric.cpu,
        value=95.0,
        threshold=90.0,
        message="<script>alert(1)</script> & boom",
        created_at=NOW,
    )
    alert_service._send_alert_emails(
        ["admin@example.com"],
        [alert_service._alert_email_payload(alert, {})],
    )
    assert len(sent) == 1
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; boom" in sent[0]["html_content"]
    assert "100&lt;b&gt;" in sent[0]["html_content"]
    assert "<script>" not in sent[0]["html_content"]


def test_acknowledge_alert_returns_public(monkeypatch: pytest.MonkeyPatch) -> None:
    alert = _alert()
    user_id = uuid.uuid4()
    seen: dict[str, Any] = {}

    def fake_ack(
        *, session: Any, alert_id: uuid.UUID, user_id: uuid.UUID
    ) -> AlertEvent:
        seen.update(alert_id=alert_id, user_id=user_id)
        return alert

    monkeypatch.setattr(alert_service.governance_repo, "acknowledge_alert", fake_ack)
    public = alert_service.acknowledge_alert(
        object(), alert_id=alert.id, user_id=user_id
    )  # type: ignore[arg-type]
    assert public.id == alert.id
    assert public.connection_name is None
    assert seen == {"alert_id": alert.id, "user_id": user_id}


def _make_tracking_session(state: dict[str, Any]) -> type:
    """記錄開著幾個 Session 與 add 過的物件；Session(engine) 每次回新實例。"""

    class _TrackingSession:
        def __init__(self, _engine: Any) -> None:
            pass

        def __enter__(self) -> _TrackingSession:
            state["open"] = int(state.get("open", 0)) + 1
            return self

        def __exit__(self, *exc: Any) -> None:
            state["open"] = int(state.get("open", 0)) - 1
            return None

        def add(self, obj: Any) -> None:
            state.setdefault("added", []).append(obj)

        def commit(self) -> None:
            return None

        def refresh(self, obj: Any) -> None:
            return None

    return _TrackingSession


def _stub_tick_io(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any],
    *,
    config: FakeConfig,
    resources: list[dict[str, Any]],
    open_alerts: list[AlertEvent],
    enabled_connections: list[Any] | None = None,
    snapshot_error: Exception | None = None,
    mining_vmids: set[str] | None = None,
) -> None:
    monkeypatch.setattr(alert_service, "Session", _make_tracking_session(state))
    monkeypatch.setattr(
        alert_service.governance_repo,
        "get_governance_config",
        lambda *, session: config,
    )
    # 預設有一條啟用中的連線；傳 enabled_connections=[] 時代表全部停用或刪除
    if enabled_connections is None:
        enabled_connections = [SimpleNamespace(id=1)]
    monkeypatch.setattr(
        alert_service.proxmox_connection_repo,
        "get_all_connections",
        lambda _session, *, enabled_only=False: list(enabled_connections),
    )
    monkeypatch.setattr(alert_service, "node_connection_ids", lambda _s: {})
    monkeypatch.setattr(
        alert_service,
        "_open_mining_targets",
        lambda _s: set(mining_vmids or set()),
    )
    monkeypatch.setattr(
        alert_service, "_alerts_for_evaluation", lambda _s, *, since: open_alerts
    )
    monkeypatch.setattr(
        alert_service.governance_repo,
        "get_open_alerts",
        lambda *, session: open_alerts,
    )
    monkeypatch.setattr(
        alert_service, "list_active_admin_emails", lambda _s: ["admin@example.com"]
    )
    monkeypatch.setattr(alert_service, "_connection_names", lambda _s: {})

    def fake_snapshot() -> SimpleNamespace:
        state["open_at_collect"] = state["open"]
        if snapshot_error is not None:
            raise snapshot_error
        return SimpleNamespace(
            nodes=[], resources=resources, failed_connections=0
        )

    monkeypatch.setattr(
        alert_service.proxmox_service, "collect_monitoring_snapshot", fake_snapshot
    )


def test_process_resource_alerts_disabled_still_resolves_open_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {"open": 0, "added": []}
    config = FakeConfig()
    config.alerts_enabled = False
    open_alert = _alert()
    _stub_tick_io(
        monkeypatch,
        state,
        config=config,
        # CPU 已回落到閾值 − 遲滯以下：關閉警告仍要解除，不可凍結在進行中
        resources=[
            {"vmid": 100, "status": "running", "cpu": 0.05, "mem": 1, "maxmem": 100}
        ],
        open_alerts=[open_alert],
    )
    assert alert_service.process_resource_alerts() == 0
    assert open_alert.resolved_at is not None
    assert state["added"] == [open_alert]
    assert state["open_at_collect"] == 0


def test_process_resource_alerts_disabled_does_not_create_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {"open": 0, "added": []}
    config = FakeConfig()
    config.alerts_enabled = False
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(alert_service, "send_email", lambda **kw: sent.append(kw))
    _stub_tick_io(
        monkeypatch,
        state,
        config=config,
        resources=[
            {"vmid": 100, "status": "running", "cpu": 0.99, "mem": 1, "maxmem": 100}
        ],
        open_alerts=[],
    )
    assert alert_service.process_resource_alerts() == 0
    assert state["added"] == []
    assert sent == []


def test_process_resource_alerts_releases_session_before_pve_and_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state: dict[str, Any] = {"open": 0, "added": []}
    sent: list[dict[str, Any]] = []

    def fake_send(**kw: Any) -> None:
        state["open_at_send"] = state["open"]
        sent.append(kw)

    monkeypatch.setattr(alert_service, "send_email", fake_send)
    monkeypatch.setattr(
        alert_service, "settings", SimpleNamespace(emails_enabled=True)
    )
    _stub_tick_io(
        monkeypatch,
        state,
        config=FakeConfig(),
        resources=[
            {"vmid": 100, "status": "running", "cpu": 0.99, "mem": 1, "maxmem": 100}
        ],
        open_alerts=[],
    )
    assert alert_service.process_resource_alerts() == 1
    assert len(state["added"]) == 1
    assert state["open_at_collect"] == 0
    assert len(sent) == 1
    assert state["open_at_send"] == 0


def test_process_resource_alerts_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alert_service, "Session", _FakeSession())
    monkeypatch.setattr(
        alert_service.governance_repo,
        "get_governance_config",
        _session_config,
    )
    monkeypatch.setattr(
        alert_service, "time", SimpleNamespace(monotonic=lambda: 1000.0)
    )
    monkeypatch.setattr(alert_service._tick_state, "last_run_monotonic", 990.0)
    monkeypatch.setattr(
        alert_service.proxmox_service,
        "collect_monitoring_snapshot",
        lambda: pytest.fail("throttled"),
    )
    assert alert_service.process_resource_alerts() == 0


def test_process_resource_alerts_propagates_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 例外不可吞掉回 0：runner 看不到失敗，心跳就會一直記成成功
    monkeypatch.setattr(alert_service, "Session", _FakeSession())

    def broken(*, session: Any) -> Any:
        raise RuntimeError("db gone")

    monkeypatch.setattr(alert_service.governance_repo, "get_governance_config", broken)
    with pytest.raises(RuntimeError, match="db gone"):
        alert_service.process_resource_alerts()


def test_process_resource_alerts_no_enabled_connections_resolves_node_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 全部連線都停用或刪除時不應呼叫會拋錯的快照收集，改用空快照解除
    # 節點已不在任何啟用連線回報的告警
    state: dict[str, Any] = {"open": 0, "added": []}
    open_alert = _node_alert()
    _stub_tick_io(
        monkeypatch,
        state,
        config=FakeConfig(),
        resources=[],
        open_alerts=[open_alert],
        enabled_connections=[],
    )
    assert alert_service.process_resource_alerts() == 0
    assert open_alert.resolved_at is not None
    assert "open_at_collect" not in state


def test_process_resource_alerts_no_enabled_connections_keeps_mining_vm_alert_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 沒有啟用連線時，未結案挖礦事件的 VM 告警仍要留給管理員審核，不可解除
    state: dict[str, Any] = {"open": 0, "added": []}
    open_alert = _alert()
    _stub_tick_io(
        monkeypatch,
        state,
        config=FakeConfig(),
        resources=[],
        open_alerts=[open_alert],
        enabled_connections=[],
        mining_vmids={"100"},
    )
    assert alert_service.process_resource_alerts() == 0
    assert open_alert.resolved_at is None
    assert "open_at_collect" not in state


def test_process_resource_alerts_enabled_connection_snapshot_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 有啟用連線但全部連不上時維持現狀：例外往外傳，不解除任何告警
    state: dict[str, Any] = {"open": 0, "added": []}
    open_alert = _node_alert()
    _stub_tick_io(
        monkeypatch,
        state,
        config=FakeConfig(),
        resources=[],
        open_alerts=[open_alert],
        enabled_connections=[SimpleNamespace(id=1)],
        snapshot_error=ProxmoxError("no enabled connections"),
    )
    with pytest.raises(ProxmoxError, match="no enabled connections"):
        alert_service.process_resource_alerts()
    assert open_alert.resolved_at is None
