"""app.services.monitoring.system_health_service：探測、快取、系統告警 tick 與 /metrics 收集。"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.core import metrics
from app.infrastructure.proxmox import client as proxmox_client
from app.models import AlertEvent, AlertMetric, AlertScope, TaskRecordStatus
from app.repositories import gateway_config as gw_repo
from app.repositories import proxmox_connection as connection_repo
from app.services.monitoring import (
    heartbeat_service,
    system_health_service,
)

shs = system_health_service


def _comp(name: str, status: str, latency_ms: float | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "label": name,
        "status": status,
        "latency_ms": latency_ms,
        "detail": None,
    }


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return self.rows


class _FakeSession:
    """取代 ``Session(engine)`` 的假 session：記錄 add／commit／refresh／expunge。"""

    def __init__(self, exec_results: list[list[Any]] | None = None) -> None:
        self.exec_results = list(exec_results or [])
        self.added: list[Any] = []
        self.refreshed: list[Any] = []
        self.expunged: list[Any] = []
        self.commits = 0

    def __call__(self, _engine: Any) -> _FakeSession:
        return self

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def exec(self, _stmt: Any) -> _FakeResult:
        return _FakeResult(self.exec_results.pop(0))

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.commits += 1

    def refresh(self, obj: Any) -> None:
        self.refreshed.append(obj)

    def expunge(self, obj: Any) -> None:
        self.expunged.append(obj)


@pytest.fixture(autouse=True)
def _reset_caches(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(shs._PveCache, "expires_at", 0.0)
    monkeypatch.setattr(shs._PveCache, "components", [])
    shs.reset_gateway_cache()
    shs.reset_ai_cache()
    shs.reset_alert_state()
    yield
    shs.reset_gateway_cache()
    shs.reset_ai_cache()
    shs.reset_alert_state()


# ─── 基本探測 ──────────────────────────────────────────────────────────────


def test_check_redis_disabled_ok_and_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shs, "get_sync_redis", lambda: None)
    assert shs.check_redis()["status"] == "disabled"

    monkeypatch.setattr(
        shs, "get_sync_redis", lambda: SimpleNamespace(ping=lambda: True)
    )
    ok = shs.check_redis()
    assert ok["status"] == "ok"
    assert ok["latency_ms"] is not None

    def broken_ping():
        raise TimeoutError

    monkeypatch.setattr(
        shs, "get_sync_redis", lambda: SimpleNamespace(ping=broken_ping)
    )
    down = shs.check_redis()
    assert down == _comp("redis", "down") | {"label": "Redis", "detail": "timeout"}


def test_check_worker_unknown_when_pipeline_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenRedis:
        def pipeline(self, transaction=False):
            raise ConnectionError("gone")

    monkeypatch.setattr(shs, "get_sync_redis", lambda: BrokenRedis())
    worker = shs.check_worker(redis_ok=True)
    assert worker["status"] == "unknown"
    assert "ConnectionError" in worker["detail"]


# ─── PVE ───────────────────────────────────────────────────────────────────


def test_list_pve_connections_skips_unsaved(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    monkeypatch.setattr(shs, "Session", session)
    seen: dict[str, Any] = {}

    def fake_get_all(sess, enabled_only=False):
        seen["session"] = sess
        seen["enabled_only"] = enabled_only
        return [SimpleNamespace(id=1, name="lab"), SimpleNamespace(id=None, name="new")]

    monkeypatch.setattr(connection_repo, "get_all_connections", fake_get_all)
    assert shs._list_pve_connections() == [(1, "lab")]
    assert seen == {"session": session, "enabled_only": True}


def test_probe_pve_connection_calls_version(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def fake_api(connection_id: int):
        calls.append(connection_id)
        return SimpleNamespace(version=SimpleNamespace(get=lambda: {"version": "8"}))

    monkeypatch.setattr(proxmox_client, "get_proxmox_api", fake_api)
    shs._probe_pve_connection(5)
    assert calls == [5]


def test_check_pve_probes_each_connection_and_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        shs, "_list_pve_connections", lambda: [(1, "lab"), (2, "broken")]
    )

    def fake_probe(connection_id: int) -> None:
        if connection_id == 2:
            raise ConnectionError("refused")

    monkeypatch.setattr(shs, "_probe_pve_connection", fake_probe)
    components = shs.check_pve()
    assert [(c["name"], c["status"]) for c in components] == [
        ("pve:1", "ok"),
        ("pve:2", "down"),
    ]
    assert components[0]["label"] == "Proxmox VE · lab"
    assert components[1]["detail"] == "ConnectionError: refused"
    assert shs.cached_pve_components() == components

    # 快取期間不再探測
    monkeypatch.setattr(
        shs, "_list_pve_connections", lambda: pytest.fail("should use cache")
    )
    assert shs.check_pve() == components


def test_check_pve_disabled_and_listing_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shs, "_list_pve_connections", lambda: [])
    disabled = shs.check_pve(use_cache=False)
    assert [(c["name"], c["status"], c["detail"]) for c in disabled] == [
        ("pve", "disabled", "not configured")
    ]

    def broken() -> list[tuple[int, str]]:
        raise RuntimeError("db gone")

    monkeypatch.setattr(shs, "_list_pve_connections", broken)
    unknown = shs.check_pve(use_cache=False)
    assert [(c["name"], c["status"]) for c in unknown] == [("pve", "unknown")]
    assert unknown[0]["detail"] == "RuntimeError: db gone"


def test_check_pve_probes_connections_in_parallel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        shs, "_list_pve_connections", lambda: [(1, "a"), (2, "b"), (3, "c")]
    )
    lock = threading.Lock()
    in_flight = 0
    peak = 0

    def slow_probe(connection_id: int) -> None:
        nonlocal in_flight, peak
        with lock:
            in_flight += 1
            peak = max(peak, in_flight)
        time.sleep(0.3)
        with lock:
            in_flight -= 1

    monkeypatch.setattr(shs, "_probe_pve_connection", slow_probe)
    started = time.monotonic()
    components = shs.check_pve(use_cache=False)
    elapsed = time.monotonic() - started

    # 三條連線同時在探測（依序會是 0.9 秒以上）
    assert peak == 3
    assert elapsed < 0.6
    assert [(c["name"], c["status"]) for c in components] == [
        ("pve:1", "ok"),
        ("pve:2", "ok"),
        ("pve:3", "ok"),
    ]


def test_check_pve_hung_connection_times_out_without_blocking_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shs, "PVE_PROBE_TIMEOUT_SECONDS", 0.15)
    monkeypatch.setattr(
        shs, "_list_pve_connections", lambda: [(1, "fast"), (2, "hung")]
    )

    def probe(connection_id: int) -> None:
        if connection_id == 2:
            time.sleep(2)

    monkeypatch.setattr(shs, "_probe_pve_connection", probe)
    started = time.monotonic()
    components = shs.check_pve(use_cache=False)

    # 卡住的連線逾時後不等它結束，其他連線照常回報
    assert time.monotonic() - started < 1.5
    assert [(c["name"], c["status"], c["detail"]) for c in components] == [
        ("pve:1", "ok", None),
        ("pve:2", "down", "timeout"),
    ]


# ─── Gateway ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "config",
    [
        None,
        SimpleNamespace(host="", encrypted_private_key="k"),
        SimpleNamespace(host="gw", encrypted_private_key=""),
    ],
)
def test_load_gateway_config_returns_none_when_incomplete(
    monkeypatch: pytest.MonkeyPatch, config: Any
) -> None:
    session = _FakeSession()
    monkeypatch.setattr(shs, "Session", session)
    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: config)
    assert shs._load_gateway_config() is None
    assert session.expunged == []


def test_load_gateway_config_expunges_complete_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession()
    config = SimpleNamespace(host="gw.example.com", encrypted_private_key="enc")
    monkeypatch.setattr(shs, "Session", session)
    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: config)
    assert shs._load_gateway_config() is config
    assert session.expunged == [config]


def test_exec_timeout_client_forwards_other_attributes() -> None:
    inner = SimpleNamespace(
        transport="t", exec_command=lambda cmd, timeout=None: (cmd, timeout)
    )
    wrapped = shs._ExecTimeoutClient(inner, 7)
    assert wrapped.transport == "t"
    assert wrapped.exec_command("ls") == ("ls", 7)
    assert wrapped.exec_command("ls", timeout=2) == ("ls", 2)


def test_check_gateway_unknown_when_config_load_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken() -> Any:
        raise RuntimeError("db gone")

    monkeypatch.setattr(shs, "_load_gateway_config", broken)
    result = shs.check_gateway(use_cache=False)
    assert [(c["name"], c["status"], c["detail"]) for c in result] == [
        ("gateway", "unknown", "RuntimeError: db gone")
    ]
    # 失敗不寫快取
    assert shs.cached_gateway_components() == []


# ─── 彙總 ──────────────────────────────────────────────────────────────────


def test_collect_components_orders_every_check(monkeypatch: pytest.MonkeyPatch) -> None:
    worker_args: list[bool] = []
    monkeypatch.setattr(shs, "check_database", lambda: _comp("database", "ok"))
    monkeypatch.setattr(shs, "check_redis", lambda: _comp("redis", "down"))

    def fake_worker(*, redis_ok: bool) -> dict[str, Any]:
        worker_args.append(redis_ok)
        return _comp("worker", "unknown")

    monkeypatch.setattr(shs, "check_worker", fake_worker)
    monkeypatch.setattr(shs, "check_pve", lambda: [_comp("pve:1", "ok")])
    monkeypatch.setattr(shs, "check_gateway", lambda: [_comp("gateway", "disabled")])
    monkeypatch.setattr(shs, "check_ai", lambda: [_comp("ai_gateway", "ok")])
    names = [c["name"] for c in shs.collect_components()]
    assert names == ["database", "redis", "worker", "pve:1", "gateway", "ai_gateway"]
    assert worker_args == [False]


# ─── 系統告警 ──────────────────────────────────────────────────────────────


def test_send_system_alert_emails_sends_each_alert_and_survives_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.utils as app_utils

    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(shs, "settings", SimpleNamespace(emails_enabled=True))

    def fake_send(*, email_to: str, subject: str, html_content: str) -> None:
        if email_to == "bad@example.com":
            raise RuntimeError("smtp down")
        # 只記錄、不在這裡斷言：_send_system_alert_emails 會把寄信例外
        # （含 AssertionError）一併記錄並繼續寄下一封，內容錯誤必須在
        # 函式返回後由測試本體檢查，才不會被吞掉。
        sent.append((email_to, subject, html_content))

    monkeypatch.setattr(app_utils, "send_email", fake_send)
    alert = AlertEvent(
        scope=AlertScope.system,
        target="component:worker",
        metric=AlertMetric.health,
        value=0,
        threshold=1,
        message="worker down",
        created_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
    )
    second_alert = AlertEvent(
        scope=AlertScope.system,
        target="component:redis",
        metric=AlertMetric.health,
        value=0,
        threshold=1,
        message="redis down",
        created_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
    )
    shs._send_system_alert_emails(
        ["bad@example.com", "a@example.com"],
        [
            shs._system_alert_email_payload(alert),
            shs._system_alert_email_payload(second_alert),
        ],
    )
    assert [(email_to, subject) for email_to, subject, _html in sent] == [
        ("a@example.com", "[SkyLab 系統告警] component:worker"),
        ("a@example.com", "[SkyLab 系統告警] component:redis"),
    ]
    assert "component:worker" in sent[0][2]
    assert "component:redis" in sent[1][2]


def _gov_config(**overrides: Any) -> SimpleNamespace:
    base = {
        "alerts_enabled": True,
        "alert_check_interval_seconds": 60,
        "alert_cooldown_minutes": 30,
        "alert_email_enabled": True,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _patch_alert_tick(
    monkeypatch: pytest.MonkeyPatch,
    *,
    config: SimpleNamespace,
    components: list[dict[str, Any]],
    open_alerts: list[Any],
    recent: list[Any],
) -> _FakeSession:
    session = _FakeSession()
    monkeypatch.setattr(shs, "Session", session)
    monkeypatch.setattr(
        shs.governance_repo, "get_governance_config", lambda *, session: config
    )
    monkeypatch.setattr(
        shs.governance_repo, "get_open_system_alerts", lambda *, session: open_alerts
    )
    monkeypatch.setattr(
        shs.governance_repo, "get_system_alerts_since", lambda *, session, since: recent
    )
    monkeypatch.setattr(shs, "check_ai", lambda: [])
    monkeypatch.setattr(shs, "check_gateway", lambda: [])
    monkeypatch.setattr(shs, "check_pve", lambda: [])
    monkeypatch.setattr(shs, "collect_components", lambda: components)
    monkeypatch.setattr(
        heartbeat_service,
        "snapshot",
        lambda: heartbeat_service.HeartbeatSnapshot(
            loops=[], tasks=[], source="memory"
        ),
    )
    return session


def test_process_alerts_disabled_returns_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_alert_tick(
        monkeypatch,
        config=_gov_config(alerts_enabled=False),
        components=[],
        open_alerts=[],
        recent=[],
    )
    assert shs.process_system_health_alerts() == 0


def test_process_alerts_disabled_still_resolves_open_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 關閉警告仍要解除已恢復的告警，不可凍結在進行中；但不新建告警。
    stale_open = SimpleNamespace(target="component:redis", resolved_at=None)
    session = _patch_alert_tick(
        monkeypatch,
        config=_gov_config(alerts_enabled=False),
        components=[],
        open_alerts=[stale_open],
        recent=[],
    )
    assert shs.process_system_health_alerts() == 0
    assert stale_open.resolved_at is not None
    assert session.added == [stale_open]
    assert session.commits == 1


def test_process_alerts_disabled_does_not_create_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 連續出現已確認的問題在關閉期間只評估解除，不建立新告警。
    session = _patch_alert_tick(
        monkeypatch,
        config=_gov_config(alerts_enabled=False),
        components=[
            {
                "name": "worker",
                "label": "Worker",
                "status": "down",
                "detail": "no heartbeat",
            }
        ],
        open_alerts=[],
        recent=[],
    )
    shs._alert_state.streaks = {"component:worker": 1}
    assert shs.process_system_health_alerts() == 0
    assert [obj for obj in session.added if isinstance(obj, AlertEvent)] == []
    assert session.commits == 0


def test_process_alerts_disabled_still_refreshes_dependency_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 關閉警告時仍要刷新 AI／Gateway／PVE 的探測快取，讓 /metrics
    # 不會一直顯示舊狀態，但不建立任何 AlertEvent。
    session = _patch_alert_tick(
        monkeypatch,
        config=_gov_config(alerts_enabled=False),
        components=[],
        open_alerts=[],
        recent=[],
    )
    calls: list[str] = []

    def _record(name: str) -> Any:
        def _probe() -> list[dict[str, Any]]:
            calls.append(name)
            return []

        return _probe

    monkeypatch.setattr(shs, "check_ai", _record("ai"))
    monkeypatch.setattr(shs, "check_gateway", _record("gateway"))
    monkeypatch.setattr(shs, "check_pve", _record("pve"))
    assert shs.process_system_health_alerts() == 0
    assert calls == ["ai", "gateway", "pve"]
    assert session.added == []
    assert session.commits == 0


def test_process_alerts_within_interval_still_refreshes_dependency_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 檢查間隔設 3600 秒時，間隔內的下一輪仍要刷新探測快取，
    # 但告警評估（collect_components）仍受間隔節流。
    session = _patch_alert_tick(
        monkeypatch,
        config=_gov_config(alert_check_interval_seconds=3600),
        components=[],
        open_alerts=[],
        recent=[],
    )
    calls: list[str] = []

    def _record(name: str) -> Any:
        def _probe() -> list[dict[str, Any]]:
            calls.append(name)
            return []

        return _probe

    monkeypatch.setattr(shs, "check_ai", _record("ai"))
    monkeypatch.setattr(shs, "check_gateway", _record("gateway"))
    monkeypatch.setattr(shs, "check_pve", _record("pve"))
    monkeypatch.setattr(shs.time, "monotonic", lambda: 1010.0)
    shs._alert_state.last_run_monotonic = 1000.0
    monkeypatch.setattr(shs, "collect_components", lambda: pytest.fail("throttled"))
    assert shs.process_system_health_alerts() == 0
    assert calls == ["ai", "gateway", "pve"]
    assert shs.process_system_health_alerts() == 0
    assert calls == ["ai", "gateway", "pve", "ai", "gateway", "pve"]
    assert session.added == []
    assert session.commits == 0


def test_process_alerts_throttled_within_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_alert_tick(
        monkeypatch, config=_gov_config(), components=[], open_alerts=[], recent=[]
    )
    monkeypatch.setattr(shs.time, "monotonic", lambda: 1000.0)
    shs._alert_state.last_run_monotonic = 990.0
    monkeypatch.setattr(shs, "collect_components", lambda: pytest.fail("throttled"))
    assert shs.process_system_health_alerts() == 0


def test_process_alerts_creates_resolves_and_notifies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(timezone.utc)
    stale_open = SimpleNamespace(target="component:redis", resolved_at=None)
    still_open = SimpleNamespace(target="component:pve:9", resolved_at=None)
    recent = [
        SimpleNamespace(
            target="component:pve:9", created_at=now - timedelta(minutes=5)
        ),
        SimpleNamespace(
            target="component:pve:9", created_at=now - timedelta(minutes=10)
        ),
    ]
    session = _patch_alert_tick(
        monkeypatch,
        config=_gov_config(),
        components=[
            {
                "name": "worker",
                "label": "Worker",
                "status": "down",
                "detail": "no heartbeat",
            },
            {
                "name": "pve:9",
                "label": "Proxmox VE · x",
                "status": "down",
                "detail": "refused",
            },
        ],
        open_alerts=[stale_open, still_open],
        recent=recent,
    )
    # 前一輪已看過一次 → 這輪確認
    shs._alert_state.streaks = {"component:worker": 1, "component:pve:9": 1}
    # 寄信在 Session 關閉後用純資料進行，不再呼叫 _notify_admins
    notified: list[list[str]] = []
    monkeypatch.setattr(
        "app.services.monitoring.alert_service.list_active_admin_emails",
        lambda _s: ["admin@example.com"],
    )
    monkeypatch.setattr(
        shs,
        "_send_system_alert_emails",
        lambda emails, payloads: notified.append([p.target for p in payloads]),
    )

    assert shs.process_system_health_alerts() == 1
    created = [obj for obj in session.added if isinstance(obj, AlertEvent)]
    assert [e.target for e in created] == ["component:worker"]
    assert created[0].scope == AlertScope.system
    assert stale_open.resolved_at is not None
    assert still_open.resolved_at is None
    assert session.commits == 1
    assert notified == [["component:worker"]]


# ─── /metrics ──────────────────────────────────────────────────────────────


def test_task_record_counts_maps_statuses(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession(
        exec_results=[
            [(TaskRecordStatus.queued, 3), ("running", 1)],
            [(TaskRecordStatus.failed, 2), (TaskRecordStatus.succeeded, 9)],
        ]
    )
    monkeypatch.setattr(shs, "Session", session)
    assert shs._task_record_counts() == {
        "queued": 3,
        "running": 1,
        "failed_24h": 2,
        "succeeded_24h": 9,
    }


def test_collect_metrics_updates_gauges(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shs, "check_database", lambda: _comp("database", "ok", 12.0))
    monkeypatch.setattr(shs, "check_redis", lambda: _comp("redis", "ok"))
    monkeypatch.setattr(
        shs, "check_worker", lambda *, redis_ok: _comp("worker", "down")
    )
    monkeypatch.setattr(
        shs, "cached_pve_components", lambda: [_comp("pve:1", "unknown")]
    )
    monkeypatch.setattr(
        shs, "cached_gateway_components", lambda: [_comp("gateway", "attention")]
    )
    monkeypatch.setattr(shs, "cached_ai_components", lambda: [])
    monkeypatch.setattr(
        shs, "get_sync_redis", lambda: SimpleNamespace(zcard=lambda _q: 4)
    )
    monkeypatch.setattr(
        shs, "_task_record_counts", lambda: {"queued": 2, "running": 0, "failed_24h": 1}
    )
    shs.collect_metrics()

    def gauge(g: Any, **labels: str) -> float:
        return g.labels(**labels)._value.get()

    assert gauge(metrics.DEPENDENCY_UP, component="database") == 1
    assert gauge(metrics.DEPENDENCY_UP, component="worker") == 0
    assert gauge(metrics.DEPENDENCY_UP, component="gateway") == 1
    assert gauge(metrics.DEPENDENCY_LATENCY, component="database") == pytest.approx(
        0.012
    )
    assert gauge(metrics.QUEUE_JOBS, queue=shs.QUEUE_NAME) == 4
    assert gauge(metrics.TASK_RECORDS, status="queued") == 2
    assert gauge(metrics.TASK_RECORDS, status="failed_24h") == 1


def test_collect_metrics_survives_probe_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(shs, "check_database", lambda: _comp("database", "ok"))
    monkeypatch.setattr(shs, "check_redis", lambda: _comp("redis", "ok"))
    monkeypatch.setattr(shs, "check_worker", lambda *, redis_ok: _comp("worker", "ok"))
    monkeypatch.setattr(shs, "cached_pve_components", lambda: [])
    monkeypatch.setattr(shs, "cached_gateway_components", lambda: [])
    monkeypatch.setattr(shs, "cached_ai_components", lambda: [])

    def broken_zcard(_q: str) -> int:
        raise ConnectionError("redis gone")

    def broken_counts() -> dict[str, int]:
        raise RuntimeError("db gone")

    monkeypatch.setattr(
        shs, "get_sync_redis", lambda: SimpleNamespace(zcard=broken_zcard)
    )
    monkeypatch.setattr(shs, "_task_record_counts", broken_counts)
    shs.collect_metrics()  # 不拋例外


def _sample(name: str, **labels: str) -> float | None:
    return metrics.REGISTRY.get_sample_value(name, labels)


def test_collect_metrics_clears_stale_series_when_redis_goes_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 掛掉、worker 變 unknown 時，上一輪的 UP／延遲／佇列不能留著。"""
    monkeypatch.setattr(shs, "check_database", lambda: _comp("database", "ok", 12.0))
    monkeypatch.setattr(shs, "check_redis", lambda: _comp("redis", "ok", 5.0))
    monkeypatch.setattr(
        shs, "check_worker", lambda *, redis_ok: _comp("worker", "ok", 8.0)
    )
    monkeypatch.setattr(shs, "cached_pve_components", lambda: [])
    monkeypatch.setattr(shs, "cached_gateway_components", lambda: [])
    monkeypatch.setattr(shs, "cached_ai_components", lambda: [])
    monkeypatch.setattr(
        shs, "get_sync_redis", lambda: SimpleNamespace(zcard=lambda _q: 3)
    )
    monkeypatch.setattr(
        shs,
        "_task_record_counts",
        lambda: {"queued": 1, "running": 1, "failed_24h": 0, "succeeded_24h": 0},
    )
    shs.collect_metrics()
    assert _sample("skylab_dependency_up", component="worker") == 1.0
    assert _sample(
        "skylab_dependency_latency_seconds", component="worker"
    ) == pytest.approx(0.008)
    assert _sample("skylab_queue_jobs", queue=shs.QUEUE_NAME) == 2.0

    # Redis 掛掉：worker 查不到（unknown），redis 本身 down 沒有延遲
    monkeypatch.setattr(shs, "check_redis", lambda: _comp("redis", "down"))
    monkeypatch.setattr(
        shs, "check_worker", lambda *, redis_ok: _comp("worker", "unknown")
    )
    shs.collect_metrics()
    assert _sample("skylab_dependency_up", component="redis") == 0.0
    assert _sample("skylab_dependency_up", component="worker") is None
    assert _sample("skylab_dependency_latency_seconds", component="worker") is None
    assert _sample("skylab_dependency_latency_seconds", component="redis") is None
    assert _sample("skylab_queue_jobs", queue=shs.QUEUE_NAME) is None
    # DB 還活著，任務紀錄仍應更新
    assert _sample("skylab_task_records", status="queued") == 1.0


def test_collect_metrics_clears_task_records_when_database_goes_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """資料庫掛掉時，任務紀錄與佇列積壓的舊樣本都要清掉。"""
    monkeypatch.setattr(shs, "check_database", lambda: _comp("database", "ok"))
    monkeypatch.setattr(shs, "check_redis", lambda: _comp("redis", "ok"))
    monkeypatch.setattr(shs, "check_worker", lambda *, redis_ok: _comp("worker", "ok"))
    monkeypatch.setattr(shs, "cached_pve_components", lambda: [])
    monkeypatch.setattr(shs, "cached_gateway_components", lambda: [])
    monkeypatch.setattr(shs, "cached_ai_components", lambda: [])
    monkeypatch.setattr(
        shs, "get_sync_redis", lambda: SimpleNamespace(zcard=lambda _q: 5)
    )
    monkeypatch.setattr(
        shs,
        "_task_record_counts",
        lambda: {"queued": 2, "running": 1, "failed_24h": 1, "succeeded_24h": 3},
    )
    shs.collect_metrics()
    assert _sample("skylab_task_records", status="queued") == 2.0
    assert _sample("skylab_queue_jobs", queue=shs.QUEUE_NAME) == 4.0

    monkeypatch.setattr(shs, "check_database", lambda: _comp("database", "down"))
    shs.collect_metrics()
    for status in ("queued", "running", "failed_24h", "succeeded_24h"):
        assert _sample("skylab_task_records", status=status) is None
    assert _sample("skylab_queue_jobs", queue=shs.QUEUE_NAME) is None


def test_collect_metrics_removes_disappeared_components(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """這一輪沒出現的元件（例如 LiteLLM 停掉後消失的模型）要清掉舊 gauge。"""
    monkeypatch.setattr(shs, "check_database", lambda: _comp("database", "ok"))
    monkeypatch.setattr(shs, "check_redis", lambda: _comp("redis", "disabled"))
    monkeypatch.setattr(
        shs, "check_worker", lambda *, redis_ok: _comp("worker", "disabled")
    )
    monkeypatch.setattr(shs, "cached_pve_components", lambda: [])
    monkeypatch.setattr(shs, "cached_gateway_components", lambda: [])
    monkeypatch.setattr(shs, "get_sync_redis", lambda: None)
    monkeypatch.setattr(shs, "_task_record_counts", lambda: {})
    monkeypatch.setattr(
        shs,
        "cached_ai_components",
        lambda: [
            _comp("ai_gateway", "ok"),
            _comp("ai_model:gone", "ok"),
            _comp("ai_model:kept", "ok"),
            _comp("ai_model:waiting", "pending"),
        ],
    )
    shs.collect_metrics()
    assert _sample("skylab_dependency_up", component="ai_model:gone") == 1.0
    assert _sample("skylab_dependency_up", component="ai_model:waiting") is None

    # LiteLLM 連不到：清單只剩 ai_gateway down，模型 gauge 不能停在 1
    monkeypatch.setattr(
        shs, "cached_ai_components", lambda: [_comp("ai_gateway", "down")]
    )
    shs.collect_metrics()
    assert _sample("skylab_dependency_up", component="ai_gateway") == 0.0
    assert _sample("skylab_dependency_up", component="ai_model:gone") is None
    assert _sample("skylab_dependency_up", component="ai_model:kept") is None


def test_collect_metrics_queue_jobs_excludes_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """zcard 含執行中的任務，積壓要扣掉 running；Retry 延後的仍算等待中。"""
    state = {"zcard": 20, "running": 8}

    def counts() -> dict[str, int]:
        return {
            "queued": 12,
            "running": state["running"],
            "failed_24h": 0,
            "succeeded_24h": 0,
        }

    monkeypatch.setattr(shs, "check_database", lambda: _comp("database", "ok"))
    monkeypatch.setattr(shs, "check_redis", lambda: _comp("redis", "ok"))
    monkeypatch.setattr(shs, "check_worker", lambda *, redis_ok: _comp("worker", "ok"))
    monkeypatch.setattr(shs, "cached_pve_components", lambda: [])
    monkeypatch.setattr(shs, "cached_gateway_components", lambda: [])
    monkeypatch.setattr(shs, "cached_ai_components", lambda: [])
    monkeypatch.setattr(
        shs,
        "get_sync_redis",
        lambda: SimpleNamespace(zcard=lambda _q: state["zcard"]),
    )
    monkeypatch.setattr(shs, "_task_record_counts", counts)
    shs.collect_metrics()
    assert _sample("skylab_queue_jobs", queue=shs.QUEUE_NAME) == 12.0

    # 執行中比佇列總數還多時不能出現負值
    state.update(zcard=3, running=8)
    shs.collect_metrics()
    assert _sample("skylab_queue_jobs", queue=shs.QUEUE_NAME) == 0.0
