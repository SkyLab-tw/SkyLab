"""lifecycle_service（TTL 漸進回收與閒置偵測 I/O 協調層）的分支覆蓋測試。"""

from __future__ import annotations

import smtplib
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.governance import lifecycle_service
from app.services.governance.lifecycle_policy import IdleAction, TtlAction
from app.services.resource import deletion_service

NOW = datetime(2026, 7, 10, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clear_email_backoff_state() -> Any:
    """寄信退避是模組層狀態：每個測試前後都清掉，避免互相干擾。"""
    lifecycle_service._email_backoff_until.clear()
    lifecycle_service._email_backoff_attempts.clear()
    lifecycle_service._email_connection_error_seen = False
    yield
    lifecycle_service._email_backoff_until.clear()
    lifecycle_service._email_backoff_attempts.clear()
    lifecycle_service._email_connection_error_seen = False


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def first(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeSession:
    def __init__(self, rows: list[Any] | None = None) -> None:
        self.rows = rows or []
        self.added: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        # 模擬批次載入後、重讀這台之前已被別的行程刪除的 vmid。
        self.missing_vmids: set[int] = set()

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def exec(self, stmt: Any) -> _Result:
        return _Result(self.rows)

    def get(self, model: Any, ident: Any, **kwargs: Any) -> Any:
        if ident in self.missing_vmids:
            return None
        for row in self.rows:
            if getattr(row, "vmid", None) == ident:
                return row
        return None

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.commits += 1

    def flush(self) -> None:
        return None

    def rollback(self) -> None:
        self.rollbacks += 1


def _resource(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "vmid": 101,
        "user_id": uuid.uuid4(),
        "user": SimpleNamespace(email="s@campus.edu"),
        "expiry_date": date(2026, 7, 9),
        "expiry_notified_at": None,
        "scheduled_deletion_at": None,
        "auto_stop_at": None,
        "auto_stop_reason": None,
        "idle_since": None,
        "idle_notified_at": None,
        "idle_checked_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _config(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "ttl_enabled": True,
        "expiry_warn_days": 7,
        "expiry_grace_delete_days": 7,
        "idle_detection_enabled": True,
        "idle_window_hours": 48,
        "idle_cpu_threshold_percent": 5.0,
        "idle_notify_after_hours": 12,
        "idle_grace_hours": 24,
        "idle_scan_batch_size": 10,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "emails": [],
        "auto_stops": [],
        "deletions": [],
        "resources": [],
        "config": _config(),
        "pve_map": {
            101: {
                "vmid": 101,
                "node": "pve1",
                "type": "qemu",
                "status": "running",
                "uptime": 100 * 3600,
            }
        },
        "session": _FakeSession(),
    }
    monkeypatch.setattr(lifecycle_service, "Session", lambda _engine: state["session"])
    monkeypatch.setattr(lifecycle_service, "_utc_now", lambda: NOW)

    def _fake_get(model: Any, ident: Any, **kwargs: Any) -> Any:
        # 逐台重讀時從目前的候選清單找；missing_vmids 模擬列已刪除。
        # 已消失的列讀 vmid 會拋錯，掃描時略過它（真實 session.get
        # 是以 PK 查資料庫，不會碰到其他列的物件）。
        if ident in state["session"].missing_vmids:
            return None
        for candidate in state["resources"]:
            try:
                candidate_vmid = getattr(candidate, "vmid", None)
            except Exception:
                continue
            if candidate_vmid == ident:
                return candidate
        return None

    state["session"].get = _fake_get
    monkeypatch.setattr(
        lifecycle_service.governance_repo,
        "get_governance_config",
        lambda session: state["config"],
    )
    monkeypatch.setattr(
        lifecycle_service.resource_repo,
        "list_resources_with_expiry",
        lambda session: state["resources"],
    )
    monkeypatch.setattr(
        lifecycle_service.resource_repo,
        "list_idle_scan_candidates",
        lambda **kw: state["resources"],
    )
    monkeypatch.setattr(
        lifecycle_service.resource_repo,
        "set_auto_stop",
        lambda **kw: state["auto_stops"].append(kw["auto_stop_reason"]),
    )
    monkeypatch.setattr(
        lifecycle_service.proxmox_service,
        "list_all_resources_by_vmid",
        lambda: state["pve_map"],
    )
    monkeypatch.setattr(
        lifecycle_service.proxmox_service,
        "list_all_resources_by_vmid_with_unreachable",
        lambda **_kw: (state["pve_map"], []),
    )
    monkeypatch.setattr(lifecycle_service, "_vmids_with_open_deletion", lambda s: set())
    monkeypatch.setattr(
        lifecycle_service, "_vmids_with_open_mining_incident", lambda s: set()
    )
    monkeypatch.setattr(
        lifecycle_service, "_lock_and_reload", lambda session, resource: resource
    )
    monkeypatch.setattr(
        lifecycle_service.proxmox_service,
        "find_resource",
        lambda vmid, **kw: state["pve_map"][vmid],
    )
    monkeypatch.setattr(
        lifecycle_service,
        "send_email",
        lambda **kw: state["emails"].append(kw["subject"]),
    )
    monkeypatch.setattr(
        deletion_service,
        "create_deletion_request",
        lambda **kw: state["deletions"].append(kw),
    )
    return state


# ─── 小工具函式 ────────────────────────────────────────────────────────────


def test_utc_now_is_timezone_aware() -> None:
    assert lifecycle_service._utc_now().tzinfo is not None


def test_send_owner_email_skips_without_email(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[Any] = []
    monkeypatch.setattr(lifecycle_service, "send_email", lambda **kw: sent.append(kw))
    assert (
        lifecycle_service._send_owner_email(_resource(user=None), "s", "h")  # type: ignore[arg-type]
        is True
    )
    assert sent == []


def test_send_owner_email_swallows_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(**kw: Any) -> None:
        raise RuntimeError("smtp down")

    monkeypatch.setattr(lifecycle_service, "send_email", boom)
    assert (
        lifecycle_service._send_owner_email(_resource(), "s", "h")  # type: ignore[arg-type]
        is False
    )
    assert "Failed to send lifecycle email" in caplog.text
    assert "smtp down" in caplog.text


def test_send_owner_email_disabled_counts_as_no_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def disabled(**kw: Any) -> None:
        raise AssertionError("no provided configuration for email variables")

    monkeypatch.setattr(lifecycle_service, "send_email", disabled)
    assert (
        lifecycle_service._send_owner_email(_resource(), "s", "h")  # type: ignore[arg-type]
        is True
    )


def test_vmids_with_open_deletion_skips_null() -> None:
    session = _FakeSession(rows=[101, None, "202"])
    assert lifecycle_service._vmids_with_open_deletion(session) == {101, 202}  # type: ignore[arg-type]


def test_uptime_seconds_variants() -> None:
    assert lifecycle_service._uptime_seconds({}) is None
    assert lifecycle_service._uptime_seconds({"uptime": "abc"}) is None
    assert lifecycle_service._uptime_seconds({"uptime": [1]}) is None
    assert lifecycle_service._uptime_seconds({"uptime": "42"}) == 42


def test_fetch_avg_cpu_without_node_returns_none() -> None:
    result = lifecycle_service._fetch_avg_cpu(
        _resource(),  # type: ignore[arg-type]
        {"type": "lxc"},
        window_hours=24,
        now=NOW,
    )
    assert result is None


def test_fetch_avg_cpu_rrd_failure_returns_none(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(*a: Any) -> None:
        raise RuntimeError("pve down")

    monkeypatch.setattr(lifecycle_service.proxmox_service, "get_rrd_data", boom)
    result = lifecycle_service._fetch_avg_cpu(
        _resource(),  # type: ignore[arg-type]
        {"node": "pve1", "type": "qemu"},
        window_hours=24,
        now=NOW,
    )
    assert result is None
    assert "Failed to fetch RRD" in caplog.text


def test_fetch_avg_cpu_averages_rrd(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    def fake_rrd(node: str, vmid: int, rtype: str, timeframe: str) -> list[Any]:
        calls.append((node, vmid, rtype, timeframe))
        # 25 小時前那筆在 24 小時視窗外、48 小時視窗內：兩種視窗的
        # 平均值不同，正好驗 window_hours 有正確傳進平均函式。
        return [
            {"time": int(NOW.timestamp()) - 600, "cpu": 0.5},
            {"time": int(NOW.timestamp()) - 25 * 3600, "cpu": 1.0},
        ]

    monkeypatch.setattr(lifecycle_service.proxmox_service, "get_rrd_data", fake_rrd)
    result = lifecycle_service._fetch_avg_cpu(
        _resource(),  # type: ignore[arg-type]
        {"node": "pve1", "type": "lxc"},
        window_hours=24,
        now=NOW,
    )
    assert result == 50.0
    assert calls[0] == ("pve1", 101, "lxc", "day")

    result = lifecycle_service._fetch_avg_cpu(
        _resource(),  # type: ignore[arg-type]
        {"node": "pve1", "type": "lxc"},
        window_hours=48,
        now=NOW,
    )
    assert result == 75.0
    assert calls[1] == ("pve1", 101, "lxc", "week")


# ─── _apply_ttl_* ──────────────────────────────────────────────────────────


def test_apply_ttl_stop_skips_when_already_scheduled_and_notified(
    env: dict[str, Any],
) -> None:
    resource = _resource(
        auto_stop_reason="ttl_expired", auto_stop_at=NOW, expiry_notified_at=NOW
    )
    lifecycle_service._apply_ttl_stop(_FakeSession(), resource, NOW)  # type: ignore[arg-type]
    assert env["auto_stops"] == []
    assert env["emails"] == []


def test_apply_ttl_stop_retries_email_when_scheduled_but_not_notified(
    env: dict[str, Any],
) -> None:
    # 上一輪已排關機但寄信失敗（expiry_notified_at 仍早於到期日）：
    # 不重排關機，但要重寄這封信，寄出後才寫通知時間。
    resource = _resource(
        auto_stop_reason="ttl_expired",
        auto_stop_at=NOW,
        expiry_notified_at=NOW - timedelta(days=2),
    )
    lifecycle_service._apply_ttl_stop(_FakeSession(), resource, NOW)  # type: ignore[arg-type]
    assert env["auto_stops"] == []
    assert len(env["emails"]) == 1
    assert resource.expiry_notified_at == NOW


def test_apply_ttl_stop_stopped_machine_sends_expired_notice_without_rescheduling(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 到期時機器已經停著：不排關機，信件要說已到期、寬限期後刪除，
    # 而不是說系統即將自動關機
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(lifecycle_service, "send_email", lambda **kw: sent.append(kw))
    resource = _resource(expiry_notified_at=None)
    lifecycle_service._apply_ttl_stop(  # type: ignore[arg-type]
        _FakeSession(), resource, NOW, is_running=False
    )
    assert env["auto_stops"] == []
    assert len(sent) == 1
    assert sent[0]["subject"] == "[SkyLab] 資源 VMID 101 已到期，將在寬限期後刪除"
    assert "目前已停止" in sent[0]["html_content"]
    assert "寬限期過後資源將被刪除" in sent[0]["html_content"]
    assert "將自動關機" not in sent[0]["html_content"]
    assert "即將自動關機" not in sent[0]["subject"]
    assert resource.expiry_notified_at == NOW


def test_ttl_lifecycle_stopped_expired_machine_gets_expired_notice(
    env: dict[str, Any],
) -> None:
    # 寬限期已過、還沒寄過這次到期的通知、機器已停著：走 stop 的通知
    # 路徑，但不排關機，刪除仍要等這封信寄出後的寬限期
    resource = _resource(expiry_date=date(2026, 7, 1), expiry_notified_at=None)
    env["resources"] = [resource]
    env["pve_map"] = {101: {"status": "stopped"}}
    assert lifecycle_service.process_ttl_lifecycle() == 1
    assert env["auto_stops"] == []
    assert env["emails"] == ["[SkyLab] 資源 VMID 101 已到期，將在寬限期後刪除"]
    assert resource.expiry_notified_at == NOW


def test_apply_ttl_warn_failure_does_not_mark_notified(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**kw: Any) -> None:
        raise RuntimeError("smtp down")

    monkeypatch.setattr(lifecycle_service, "send_email", boom)
    resource = _resource()
    lifecycle_service._apply_ttl_warn(_FakeSession(), resource, NOW)  # type: ignore[arg-type]
    assert resource.expiry_notified_at is None


def test_apply_ttl_stop_failure_does_not_mark_notified(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**kw: Any) -> None:
        raise RuntimeError("smtp down")

    monkeypatch.setattr(lifecycle_service, "send_email", boom)
    resource = _resource(expiry_notified_at=None)
    lifecycle_service._apply_ttl_stop(_FakeSession(), resource, NOW)  # type: ignore[arg-type]
    assert env["auto_stops"] == ["ttl_expired"]
    assert resource.expiry_notified_at is None


def test_ttl_warn_backoff_blocks_retry_until_delay_passes(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[Any] = []

    def boom(**kw: Any) -> None:
        attempts.append(kw)
        raise RuntimeError("smtp down")

    monkeypatch.setattr(lifecycle_service, "send_email", boom)
    resource = _resource()
    lifecycle_service._apply_ttl_warn(_FakeSession(), resource, NOW)  # type: ignore[arg-type]
    assert len(attempts) == 1
    assert resource.expiry_notified_at is None

    # 一分鐘後仍在退避期（第一次失敗等 15 分鐘）：不重寄
    lifecycle_service._apply_ttl_warn(  # type: ignore[arg-type]
        _FakeSession(), resource, NOW + timedelta(minutes=1)
    )
    assert len(attempts) == 1
    assert resource.expiry_notified_at is None

    # 退避時間過後重寄，成功才寫入通知時間
    def ok(**kw: Any) -> None:
        attempts.append(kw)

    monkeypatch.setattr(lifecycle_service, "send_email", ok)
    later = NOW + timedelta(minutes=16)
    lifecycle_service._apply_ttl_warn(_FakeSession(), resource, later)  # type: ignore[arg-type]
    assert len(attempts) == 2
    assert resource.expiry_notified_at == later


def test_ttl_warn_backoff_doubles_after_second_failure(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[Any] = []

    def boom(**kw: Any) -> None:
        attempts.append(kw)
        raise RuntimeError("smtp down")

    monkeypatch.setattr(lifecycle_service, "send_email", boom)
    resource = _resource()
    lifecycle_service._apply_ttl_warn(_FakeSession(), resource, NOW)  # type: ignore[arg-type]
    assert len(attempts) == 1

    # 第一次退避（15 分鐘）過後重試又失敗：下一次要等 30 分鐘
    lifecycle_service._apply_ttl_warn(  # type: ignore[arg-type]
        _FakeSession(), resource, NOW + timedelta(minutes=16)
    )
    assert len(attempts) == 2
    lifecycle_service._apply_ttl_warn(  # type: ignore[arg-type]
        _FakeSession(), resource, NOW + timedelta(minutes=31)
    )
    assert len(attempts) == 2
    lifecycle_service._apply_ttl_warn(  # type: ignore[arg-type]
        _FakeSession(), resource, NOW + timedelta(minutes=47)
    )
    assert len(attempts) == 3


def test_ttl_stop_backoff_still_schedules_stop_without_email(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[Any] = []

    def boom(**kw: Any) -> None:
        attempts.append(kw)
        raise RuntimeError("smtp down")

    monkeypatch.setattr(lifecycle_service, "send_email", boom)
    resource = _resource(expiry_notified_at=None)
    lifecycle_service._apply_ttl_stop(_FakeSession(), resource, NOW)  # type: ignore[arg-type]
    assert env["auto_stops"] == ["ttl_expired"]
    assert len(attempts) == 1
    assert resource.expiry_notified_at is None

    # 退避期間：關機排程照做（已排就不重排），但不再寄信也不寫通知時間
    resource.auto_stop_reason = "ttl_expired"
    resource.auto_stop_at = NOW
    lifecycle_service._apply_ttl_stop(  # type: ignore[arg-type]
        _FakeSession(), resource, NOW + timedelta(minutes=1)
    )
    assert env["auto_stops"] == ["ttl_expired"]
    assert len(attempts) == 1
    assert resource.expiry_notified_at is None


def test_ttl_round_stops_sending_after_connection_error(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _resource(vmid=101)
    second = _resource(vmid=102)
    env["resources"] = [first, second]
    monkeypatch.setattr(
        lifecycle_service, "decide_ttl_action", lambda **kw: TtlAction.warn
    )
    attempts: list[Any] = []

    def fail(**kw: Any) -> None:
        attempts.append(kw)
        raise OSError("connection refused")

    monkeypatch.setattr(lifecycle_service, "send_email", fail)
    assert lifecycle_service.process_ttl_lifecycle() == 2
    # 第一台連線失敗後，這一輪第二台不再嘗試寄信
    assert len(attempts) == 1
    assert first.expiry_notified_at is None
    assert second.expiry_notified_at is None


def test_ttl_round_continues_after_per_message_smtp_error(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # SMTPDataError 只跟這一封信有關（例如伺服器拒收內容），不是連線壞掉：
    # 這一台仍要退避並回報失敗，但下一台同一輪還要嘗試寄信。
    first = _resource(vmid=101)
    second = _resource(vmid=102)
    env["resources"] = [first, second]
    monkeypatch.setattr(
        lifecycle_service, "decide_ttl_action", lambda **kw: TtlAction.warn
    )
    attempts: list[Any] = []

    def fail_first_then_ok(**kw: Any) -> None:
        attempts.append(kw)
        if len(attempts) == 1:
            raise smtplib.SMTPDataError(451, b"try again later")

    monkeypatch.setattr(lifecycle_service, "send_email", fail_first_then_ok)
    assert lifecycle_service.process_ttl_lifecycle() == 2
    assert len(attempts) == 2
    assert first.expiry_notified_at is None
    assert second.expiry_notified_at == NOW
    assert lifecycle_service._email_connection_error_seen is False


def test_send_owner_email_smtp_connection_errors_flag_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _make_fail(exc_factory: Any) -> Any:
        def fail(**kw: Any) -> None:
            raise exc_factory()

        return fail

    for index, exc_factory in enumerate(
        (
            lambda: smtplib.SMTPServerDisconnected("connection dropped"),
            lambda: smtplib.SMTPConnectError(421, b"service not available"),
        )
    ):
        monkeypatch.setattr(lifecycle_service, "send_email", _make_fail(exc_factory))
        lifecycle_service._email_connection_error_seen = False
        assert (
            lifecycle_service._send_owner_email(  # type: ignore[arg-type]
                _resource(vmid=101 + index), "s", "h", NOW
            )
            is False
        )
        assert lifecycle_service._email_connection_error_seen is True


def test_send_owner_email_other_smtp_errors_do_not_flag_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(**kw: Any) -> None:
        raise smtplib.SMTPDataError(451, b"try again later")

    monkeypatch.setattr(lifecycle_service, "send_email", fail)
    lifecycle_service._email_connection_error_seen = False
    assert (
        lifecycle_service._send_owner_email(_resource(), "s", "h", NOW)  # type: ignore[arg-type]
        is False
    )
    assert lifecycle_service._email_connection_error_seen is False


def test_ttl_warn_recipients_refused_5xx_marks_notified(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(**kw: Any) -> None:
        raise smtplib.SMTPRecipientsRefused({"s@campus.edu": (550, b"User unknown")})

    monkeypatch.setattr(lifecycle_service, "send_email", refused)
    resource = _resource()
    lifecycle_service._apply_ttl_warn(_FakeSession(), resource, NOW)  # type: ignore[arg-type]
    assert resource.expiry_notified_at == NOW


def test_send_owner_email_recipients_refused_4xx_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(**kw: Any) -> None:
        raise smtplib.SMTPRecipientsRefused({"s@campus.edu": (450, b"Mailbox busy")})

    monkeypatch.setattr(lifecycle_service, "send_email", refused)
    assert (
        lifecycle_service._send_owner_email(_resource(), "s", "h", NOW)  # type: ignore[arg-type]
        is False
    )


def test_apply_idle_notify_failure_does_not_mark_notified(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(**kw: Any) -> None:
        raise RuntimeError("smtp down")

    monkeypatch.setattr(lifecycle_service, "send_email", boom)
    resource = _resource(idle_since=NOW - timedelta(hours=13))
    lifecycle_service._apply_idle_action(  # type: ignore[arg-type]
        _FakeSession(), resource, IdleAction.notify, NOW, grace_hours=24
    )
    assert resource.idle_notified_at is None


def test_apply_ttl_delete_missing_on_pve(env: dict[str, Any]) -> None:
    session = _FakeSession()
    resource = _resource()
    lifecycle_service._apply_ttl_delete(session, resource, NOW, None)  # type: ignore[arg-type]
    assert resource.scheduled_deletion_at == NOW
    assert env["deletions"] == []
    assert env["emails"] == []


# ─── process_ttl_lifecycle ─────────────────────────────────────────────────


def test_ttl_disabled_returns_zero(env: dict[str, Any]) -> None:
    env["config"] = _config(ttl_enabled=False)
    env["resources"] = [_resource()]
    assert lifecycle_service.process_ttl_lifecycle() == 0


def test_ttl_no_resources_returns_zero(env: dict[str, Any]) -> None:
    assert lifecycle_service.process_ttl_lifecycle() == 0


def test_ttl_dispatches_each_action(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    r_none = _resource(vmid=1, expiry_date=date(2026, 1, 1))
    r_warn = _resource(vmid=2, expiry_date=date(2026, 2, 1))
    r_delete = _resource(vmid=3, expiry_date=date(2026, 3, 1))
    r_stop = _resource(vmid=4, expiry_date=date(2026, 4, 1))
    r_mining = _resource(vmid=5, expiry_date=date(2026, 5, 1))
    env["resources"] = [r_none, r_warn, r_delete, r_stop, r_mining]
    env["pve_map"] = {
        3: {"name": "x", "node": "pve1", "type": "lxc"},
        4: {"status": "running"},
    }
    monkeypatch.setattr(
        lifecycle_service, "_vmids_with_open_mining_incident", lambda s: {5}
    )
    # 鎖列重讀後會再算一次，依 expiry_date 對應（初算與重算同一台）
    plan = {
        date(2026, 1, 1): TtlAction.none,
        date(2026, 2, 1): TtlAction.warn,
        date(2026, 3, 1): TtlAction.delete,
        date(2026, 4, 1): TtlAction.stop,
        date(2026, 5, 1): TtlAction.stop,
    }

    def fake_decide(**kw: Any) -> TtlAction:
        return plan[kw["expiry_date"]]

    monkeypatch.setattr(lifecycle_service, "decide_ttl_action", fake_decide)

    assert lifecycle_service.process_ttl_lifecycle() == 3
    assert r_warn.expiry_notified_at == NOW
    assert r_delete.scheduled_deletion_at == NOW
    assert len(env["deletions"]) == 1
    assert env["auto_stops"] == ["ttl_expired"]
    assert r_mining.expiry_notified_at is None
    assert env["session"].commits == 3


def test_ttl_action_failure_rolls_back_and_continues(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    env["resources"] = [_resource()]
    monkeypatch.setattr(
        lifecycle_service, "decide_ttl_action", lambda **kw: TtlAction.warn
    )

    def boom(*a: Any, **_kwargs: Any) -> None:
        raise RuntimeError("db write failed")

    monkeypatch.setattr(lifecycle_service, "_apply_ttl_warn", boom)

    assert lifecycle_service.process_ttl_lifecycle() == 0
    assert env["session"].rollbacks == 1


def test_lock_and_reload_locks_and_repopulates() -> None:
    class LockingSession:
        def __init__(self, resource: Any) -> None:
            self.resource = resource
            self.statement: Any = None

        def exec(self, statement: Any) -> _Result:
            self.statement = statement
            return _Result([self.resource])

    resource = _resource(vmid=42)
    session = LockingSession(resource)
    assert lifecycle_service._lock_and_reload(session, resource) is resource  # type: ignore[arg-type]
    compiled = str(session.statement.compile(compile_kwargs={"literal_binds": True}))
    assert "FOR UPDATE" in compiled
    assert "42" in compiled


def test_ttl_overflow_expiry_does_not_block_other_resources(
    env: dict[str, Any],
) -> None:
    bad = _resource(vmid=1, expiry_date=date(9999, 12, 31))
    good = _resource(vmid=2, expiry_date=date(2026, 7, 15))
    env["resources"] = [bad, good]
    assert lifecycle_service.process_ttl_lifecycle() == 1
    assert bad.expiry_notified_at is None
    assert good.expiry_notified_at == NOW


def test_ttl_reload_recomputes_after_extension(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 初算時已過寬限期，但鎖列重讀後到期日已被延期：不能再刪。
    resource = _resource(
        vmid=101,
        expiry_date=date(2026, 7, 1),
        expiry_notified_at=datetime(2026, 7, 2, tzinfo=timezone.utc),
    )
    env["resources"] = [resource]
    env["pve_map"] = {
        101: {"name": "x", "node": "pve1", "type": "qemu", "status": "stopped"}
    }

    def reload_and_extend(session: Any, res: Any) -> Any:
        res.expiry_date = date(2027, 7, 1)
        return res

    monkeypatch.setattr(lifecycle_service, "_lock_and_reload", reload_and_extend)
    assert lifecycle_service.process_ttl_lifecycle() == 0
    assert env["deletions"] == []
    assert resource.scheduled_deletion_at is None


def test_apply_ttl_delete_uses_verified_pve_identity(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    resource = _resource(vmid=101)
    monkeypatch.setattr(
        lifecycle_service.proxmox_service,
        "find_resource",
        lambda vmid, **kw: {"name": "verified", "node": "pve2", "type": "qemu"},
    )
    session = _FakeSession()
    lifecycle_service._apply_ttl_delete(  # type: ignore[arg-type]
        session, resource, NOW, {"name": "stale", "node": "pve1", "type": "lxc"}
    )
    assert env["deletions"][0]["resource_info"] == {
        "name": "verified",
        "node": "pve2",
        "type": "qemu",
    }
    assert resource.scheduled_deletion_at == NOW


def test_apply_ttl_delete_sets_scheduled_before_creating_request(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    resource = _resource(vmid=101)
    seen: list[Any] = []

    def capture(**kw: Any) -> None:
        seen.append(resource.scheduled_deletion_at)

    monkeypatch.setattr(
        lifecycle_service.proxmox_service,
        "find_resource",
        lambda vmid, **kw: {"name": "x", "node": "pve1", "type": "qemu"},
    )
    monkeypatch.setattr(deletion_service, "create_deletion_request", capture)
    lifecycle_service._apply_ttl_delete(  # type: ignore[arg-type]
        _FakeSession(), resource, NOW, {"node": "pve1", "type": "qemu"}
    )
    assert seen == [NOW]


def test_apply_ttl_delete_refuses_duplicate_vmid(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.exceptions import ProxmoxError

    def duplicate(vmid: int, **kw: Any) -> Any:
        raise ProxmoxError("VMID exists on multiple Proxmox connections")

    monkeypatch.setattr(lifecycle_service.proxmox_service, "find_resource", duplicate)
    resource = _resource(vmid=101)
    with pytest.raises(ProxmoxError):
        lifecycle_service._apply_ttl_delete(  # type: ignore[arg-type]
            _FakeSession(), resource, NOW, {"node": "pve1", "type": "qemu"}
        )
    assert env["deletions"] == []


def test_ttl_outer_failure_propagates(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(session: Any) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(
        lifecycle_service.governance_repo, "get_governance_config", boom
    )
    with pytest.raises(RuntimeError, match="db down"):
        lifecycle_service.process_ttl_lifecycle()


def test_ttl_delete_skipped_with_open_mining_incident(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 寬限期已過、刪除重試時間也到：有未結挖礦事件時 delete 同樣要跳過，
    # 不能排入 purge 刪除把存證快照一起刪掉。
    resource = _resource(
        vmid=101,
        expiry_date=date(2026, 3, 1),
        scheduled_deletion_at=NOW - timedelta(hours=25),
    )
    env["resources"] = [resource]
    env["pve_map"] = {
        101: {"name": "x", "node": "pve1", "type": "qemu", "status": "stopped"}
    }
    monkeypatch.setattr(
        lifecycle_service, "_vmids_with_open_mining_incident", lambda s: {101}
    )
    assert lifecycle_service.process_ttl_lifecycle() == 0
    assert env["deletions"] == []
    assert env["emails"] == []
    assert resource.scheduled_deletion_at == NOW - timedelta(hours=25)


def test_ttl_delete_skipped_after_reload_with_open_mining_incident(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 初算 warn、鎖列重讀後變成 delete：重算後的 delete 也要檢查未結事件。
    resource = _resource(vmid=101, expiry_date=date(2026, 3, 1))
    env["resources"] = [resource]
    env["pve_map"] = {
        101: {"name": "x", "node": "pve1", "type": "qemu", "status": "stopped"}
    }
    actions = iter([TtlAction.warn, TtlAction.delete])
    monkeypatch.setattr(
        lifecycle_service, "decide_ttl_action", lambda **kw: next(actions)
    )
    monkeypatch.setattr(
        lifecycle_service, "_vmids_with_open_mining_incident", lambda s: {101}
    )
    assert lifecycle_service.process_ttl_lifecycle() == 0
    assert env["deletions"] == []
    assert resource.expiry_notified_at is None


# ─── _apply_idle_action ────────────────────────────────────────────────────


def test_apply_idle_notify_with_idle_since(env: dict[str, Any]) -> None:
    resource = _resource(idle_since=NOW - timedelta(hours=13))
    lifecycle_service._apply_idle_action(  # type: ignore[arg-type]
        _FakeSession(), resource, IdleAction.notify, NOW, grace_hours=24
    )
    assert resource.idle_notified_at == NOW
    assert "疑似閒置" in env["emails"][0]


def test_apply_idle_stop_without_prior_notice_emails(env: dict[str, Any]) -> None:
    # 沒有通知時間戳（idle_stop_email_due 的 None 分支）→ 一定寄信
    resource = _resource(idle_since=NOW - timedelta(hours=30), idle_notified_at=None)
    lifecycle_service._apply_idle_action(  # type: ignore[arg-type]
        _FakeSession(), resource, IdleAction.stop, NOW, grace_hours=24
    )
    assert env["auto_stops"] == ["idle"]
    assert resource.idle_notified_at == NOW
    assert "將自動關機" in env["emails"][0]


def test_apply_idle_clear_resets_marks(env: dict[str, Any]) -> None:
    resource = _resource(idle_since=NOW, idle_notified_at=NOW)
    session = _FakeSession()
    lifecycle_service._apply_idle_action(  # type: ignore[arg-type]
        session, resource, IdleAction.clear, NOW, grace_hours=24
    )
    assert resource.idle_since is None
    assert resource.idle_notified_at is None
    assert session.added == [resource]


# ─── process_idle_detection ────────────────────────────────────────────────


def test_idle_disabled_returns_zero(env: dict[str, Any]) -> None:
    env["config"] = _config(idle_detection_enabled=False)
    assert lifecycle_service.process_idle_detection() == 0


def test_idle_disabled_clears_stale_marks(env: dict[str, Any]) -> None:
    # 停用期間沒有人看負載，舊標記不能留到重新開啟後直接排關機。
    resource = _resource(
        idle_since=NOW - timedelta(hours=30),
        idle_notified_at=NOW - timedelta(hours=18),
    )
    env["config"] = _config(idle_detection_enabled=False)
    env["session"].rows = [resource]
    assert lifecycle_service.process_idle_detection() == 0
    assert resource.idle_since is None
    assert resource.idle_notified_at is None
    assert env["session"].commits >= 1


def test_idle_skips_candidate_missing_on_pve_and_counts_actions(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = _resource(vmid=999)
    active = _resource(vmid=101)
    env["resources"] = [missing, active]
    monkeypatch.setattr(lifecycle_service, "_fetch_avg_cpu", lambda *a, **k: 1.0)
    monkeypatch.setattr(
        lifecycle_service, "decide_idle_action", lambda **kw: IdleAction.mark
    )

    assert lifecycle_service.process_idle_detection() == 1
    assert missing.idle_checked_at is None
    assert active.idle_since == NOW
    assert active.idle_checked_at == NOW


def test_idle_per_resource_failure_still_advances_cursor(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    resource = _resource()
    env["resources"] = [resource]

    def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("rrd parse")

    monkeypatch.setattr(lifecycle_service, "_fetch_avg_cpu", boom)

    assert lifecycle_service.process_idle_detection() == 0
    assert env["session"].rollbacks == 1
    assert resource.idle_checked_at == NOW


def test_idle_outer_failure_propagates(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> None:
        raise RuntimeError("pve down")

    monkeypatch.setattr(
        lifecycle_service.proxmox_service, "list_all_resources_by_vmid", boom
    )
    with pytest.raises(RuntimeError, match="pve down"):
        lifecycle_service.process_idle_detection()


def test_idle_round_stops_sending_after_connection_error(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 第一台連線失敗後，這一輪第二台不再嘗試寄信（否則每台都要等逾時）。
    # 上一輪殘留的連線錯誤旗標也要在這一輪開頭清掉，第一台仍須嘗試。
    first = _resource(vmid=101, idle_since=NOW - timedelta(hours=13))
    second = _resource(vmid=102, idle_since=NOW - timedelta(hours=13))
    env["resources"] = [first, second]
    env["pve_map"] = {
        101: {
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            "uptime": 100 * 3600,
        },
        102: {
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            "uptime": 100 * 3600,
        },
    }
    monkeypatch.setattr(lifecycle_service, "_fetch_avg_cpu", lambda *a, **k: 1.0)
    monkeypatch.setattr(
        lifecycle_service, "decide_idle_action", lambda **kw: IdleAction.notify
    )
    attempts: list[Any] = []

    def fail(**kw: Any) -> None:
        attempts.append(kw)
        raise OSError("connection refused")

    monkeypatch.setattr(lifecycle_service, "send_email", fail)
    lifecycle_service._email_connection_error_seen = True
    assert lifecycle_service.process_idle_detection() == 2
    assert len(attempts) == 1
    assert first.idle_notified_at is None
    assert second.idle_notified_at is None


def test_idle_round_stop_still_schedules_after_connection_error(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 連線錯誤只停寄信：第二台判 stop 時仍要排自動關機，但不重試寄信。
    first = _resource(vmid=101, idle_since=NOW - timedelta(hours=13))
    second = _resource(vmid=102, idle_since=NOW - timedelta(hours=30))
    env["resources"] = [first, second]
    env["pve_map"] = {
        101: {
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            "uptime": 100 * 3600,
        },
        102: {
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            "uptime": 100 * 3600,
        },
    }
    monkeypatch.setattr(lifecycle_service, "_fetch_avg_cpu", lambda *a, **k: 1.0)
    actions = iter([IdleAction.notify, IdleAction.stop])
    monkeypatch.setattr(
        lifecycle_service, "decide_idle_action", lambda **kw: next(actions)
    )
    attempts: list[Any] = []

    def fail(**kw: Any) -> None:
        attempts.append(kw)
        raise OSError("connection refused")

    monkeypatch.setattr(lifecycle_service, "send_email", fail)
    assert lifecycle_service.process_idle_detection() == 2
    assert len(attempts) == 1
    assert env["auto_stops"] == ["idle"]
    assert second.idle_notified_at is None


def test_ttl_missing_resource_in_batch_does_not_abort_batch(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """批次載入後某台被永久刪除：重讀查不到就跳過，後面的機器照樣處理。"""
    first = _resource(vmid=101)
    missing = _resource(vmid=102)
    last = _resource(vmid=103)
    env["resources"] = [first, missing, last]
    env["session"].missing_vmids = {102}
    monkeypatch.setattr(
        lifecycle_service, "decide_ttl_action", lambda **kw: TtlAction.warn
    )

    assert lifecycle_service.process_ttl_lifecycle() == 2
    assert first.expiry_notified_at == NOW
    assert missing.expiry_notified_at is None
    assert last.expiry_notified_at == NOW


class _VanishingResource:
    """模擬處理失敗、rollback 後該列已被刪除：再讀 vmid 就拋錯。"""

    def __init__(self, vmid: int) -> None:
        self._vmid = vmid
        self._dead = False
        self.expiry_date = date(2026, 7, 9)
        self.expiry_notified_at: Any = None
        self.scheduled_deletion_at: Any = None
        self.auto_stop_at: Any = None
        self.auto_stop_reason: Any = None
        self.user_id = uuid.uuid4()
        self.user = SimpleNamespace(email="s@campus.edu")

    @property
    def vmid(self) -> int:
        if self._dead:
            raise RuntimeError("ObjectDeletedError: row deleted")
        return self._vmid

    @vmid.setter
    def vmid(self, value: int) -> None:
        self._vmid = value


def test_ttl_failure_with_vanishing_resource_continues_batch(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一台處理失敗且 rollback 後物件已不可讀：例外處理用純值 vmid
    記日誌，第二台仍要處理，不能因讀 resource.vmid 再拋錯而整輪中斷。"""
    first = _VanishingResource(101)
    second = _resource(vmid=102)
    env["resources"] = [first, second]
    monkeypatch.setattr(
        lifecycle_service, "decide_ttl_action", lambda **kw: TtlAction.warn
    )

    def boom(session: Any, resource: Any, now: Any, **_kwargs: Any) -> None:
        if resource is first:
            first._dead = True
            raise RuntimeError("db write failed")
        resource.expiry_notified_at = now
        session.add(resource)

    monkeypatch.setattr(lifecycle_service, "_apply_ttl_warn", boom)

    assert lifecycle_service.process_ttl_lifecycle() == 1
    assert env["session"].rollbacks == 1
    assert second.expiry_notified_at == NOW


def test_idle_missing_resource_in_batch_does_not_abort_batch(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _resource(vmid=101)
    missing = _resource(vmid=102)
    last = _resource(vmid=103)
    env["resources"] = [first, missing, last]
    env["session"].missing_vmids = {102}
    env["pve_map"] = {
        101: {
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            "uptime": 100 * 3600,
        },
        102: {
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            "uptime": 100 * 3600,
        },
        103: {
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            "uptime": 100 * 3600,
        },
    }
    monkeypatch.setattr(lifecycle_service, "_fetch_avg_cpu", lambda *a, **k: 1.0)
    monkeypatch.setattr(
        lifecycle_service, "decide_idle_action", lambda **kw: IdleAction.mark
    )

    assert lifecycle_service.process_idle_detection() == 2
    assert first.idle_since == NOW
    assert missing.idle_since is None
    assert missing.idle_checked_at is None
    assert last.idle_since == NOW
    assert last.idle_checked_at == NOW


def test_idle_cursor_commit_failure_does_not_abort_batch(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """推進 idle_checked_at 的 commit 失敗（列已刪除）時，不可跳出
    逐台隔離：回滾並記 ERROR，後面的機器照樣處理。"""
    first = _resource(vmid=101)
    second = _resource(vmid=102)
    env["resources"] = [first, second]
    env["pve_map"] = {
        101: {
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            "uptime": 100 * 3600,
        },
        102: {
            "node": "pve1",
            "type": "qemu",
            "status": "running",
            "uptime": 100 * 3600,
        },
    }
    monkeypatch.setattr(lifecycle_service, "_fetch_avg_cpu", lambda *a, **k: 1.0)
    monkeypatch.setattr(
        lifecycle_service, "decide_idle_action", lambda **kw: IdleAction.mark
    )
    original_commit = env["session"].commit
    commit_calls = {"count": 0}

    def failing_once_commit() -> None:
        commit_calls["count"] += 1
        if commit_calls["count"] == 1:
            raise RuntimeError("StaleDataError: row deleted")
        original_commit()

    env["session"].commit = failing_once_commit

    assert lifecycle_service.process_idle_detection() == 2
    assert env["session"].rollbacks == 1
    assert second.idle_since == NOW
    assert second.idle_checked_at == NOW


def test_ttl_skips_machine_on_unreachable_connection(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """有連線沒答上來時，對照表裡沒有的機器不可寫 scheduled_deletion_at：
    沒列到不代表機器不在 PVE 上，這一輪直接略過，等連線恢復再判斷。"""
    resource = _resource(vmid=101)
    env["resources"] = [resource]
    env["pve_map"] = {}
    monkeypatch.setattr(
        lifecycle_service, "decide_ttl_action", lambda **kw: TtlAction.delete
    )
    monkeypatch.setattr(
        lifecycle_service.proxmox_service,
        "list_all_resources_by_vmid_with_unreachable",
        lambda **_kw: ({}, [2]),
    )

    assert lifecycle_service.process_ttl_lifecycle() == 0
    assert resource.scheduled_deletion_at is None
    assert env["deletions"] == []

    # 所有連線都答得上來時，沒列到的機器才走原本的陳舊紀錄處理
    monkeypatch.setattr(
        lifecycle_service.proxmox_service,
        "list_all_resources_by_vmid_with_unreachable",
        lambda **_kw: ({}, []),
    )
    assert lifecycle_service.process_ttl_lifecycle() == 1
    assert resource.scheduled_deletion_at == NOW
