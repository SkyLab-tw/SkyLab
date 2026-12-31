"""snapshot_cleanup_service（快照自動清理掃描）的分支覆蓋測試。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest

from app.repositories import governance as governance_repo
from app.services.governance import snapshot_cleanup_service as svc

NOW = datetime(2026, 7, 4, 12, 0, tzinfo=timezone.utc)


def _ts(days_ago: int) -> int:
    return int((NOW - timedelta(days=days_ago)).timestamp())


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, rows: list[Any] | None = None, *, fail: bool = False) -> None:
        self.rows = rows or []
        self.fail = fail
        self.statements: list[Any] = []
        self.commits = 0
        self.rollbacks = 0
        # 模擬批次載入後、處理到這台之前已被別的行程刪除的 vmid。
        self.missing_vmids: set[int] = set()

    def __enter__(self) -> _FakeSession:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def exec(self, stmt: Any) -> _Result:
        self.statements.append(stmt)
        if self.fail:
            raise RuntimeError("query failed")
        return _Result(self.rows)

    def get(self, model: Any, ident: Any, **kwargs: Any) -> Any:
        if ident in self.missing_vmids:
            return None
        return SimpleNamespace(vmid=ident)

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1


@pytest.fixture(autouse=True)
def _isolate_cursor() -> Any:
    # _cursor 是模組層級狀態，前面測試（本檔或別的檔案）留下的位置
    # 不可帶進下一個測試；測試前後都歸零，不還原進來的舊值。
    svc._reset_cursor()
    yield
    svc._reset_cursor()


# ─── 小工具函式 ────────────────────────────────────────────────────────────


def test_utc_now_is_aware() -> None:
    assert svc._utc_now().tzinfo is not None


def test_get_config_reads_governance_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = object()
    monkeypatch.setattr(
        governance_repo, "get_governance_config", lambda session: sentinel
    )
    assert svc._get_config(object()) is sentinel  # type: ignore[arg-type]


def test_list_scan_batch_queries_after_cursor() -> None:
    rows = [SimpleNamespace(vmid=5)]
    session = _FakeSession(rows)
    assert svc._list_scan_batch(session, 3, 20) == rows  # type: ignore[arg-type]
    sql = str(session.statements[0])
    assert "vmid >" in sql
    assert "LIMIT" in sql


def test_closed_mining_snapshots_query_failure_propagates() -> None:
    # 查詢失敗不可吞掉回空 dict：主 session 的交易會留在中止狀態，
    # 呼叫端必須收到例外才能 rollback 並整台略過。
    session = _FakeSession(fail=True)
    with pytest.raises(RuntimeError, match="query failed"):
        svc._closed_mining_snapshots(session, 101)  # type: ignore[arg-type]


def test_closed_mining_snapshots_maps_closed_times() -> None:
    reviewed = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
    detected_naive = datetime(2026, 5, 1, 0, 0)
    rows = [
        SimpleNamespace(snapshot_name=None, reviewed_at=reviewed, detected_at=None),
        SimpleNamespace(snapshot_name="mining-a", reviewed_at=None, detected_at=None),
        SimpleNamespace(
            snapshot_name="mining-b", reviewed_at=reviewed, detected_at=None
        ),
        SimpleNamespace(
            snapshot_name="mining-c", reviewed_at=None, detected_at=detected_naive
        ),
    ]
    result = svc._closed_mining_snapshots(_FakeSession(rows), 101)  # type: ignore[arg-type]
    assert result == {
        "mining-b": reviewed,
        "mining-c": detected_naive.replace(tzinfo=timezone.utc),
    }


# ─── _audit_and_notify ─────────────────────────────────────────────────────


def test_audit_and_notify_without_owner_email(monkeypatch: pytest.MonkeyPatch) -> None:
    logged: list[dict[str, Any]] = []
    mails: list[dict[str, Any]] = []
    monkeypatch.setattr(svc.audit_service, "log_action", lambda **kw: logged.append(kw))
    monkeypatch.setattr(svc, "send_email", lambda **kw: mails.append(kw))

    svc._audit_and_notify(object(), SimpleNamespace(vmid=1, user=None), "old", 7)  # type: ignore[arg-type]
    svc._audit_and_notify(  # type: ignore[arg-type]
        object(), SimpleNamespace(vmid=2, user=SimpleNamespace(email="")), "old", 7
    )

    assert len(logged) == 2
    assert mails == []


def test_audit_and_notify_swallows_email_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(svc.audit_service, "log_action", lambda **kw: None)

    def boom(**kw: Any) -> None:
        raise RuntimeError("smtp down")

    monkeypatch.setattr(svc, "send_email", boom)
    resource = SimpleNamespace(vmid=101, user=SimpleNamespace(email="s@campus.edu"))

    svc._audit_and_notify(object(), resource, "old", 7)  # type: ignore[arg-type]

    assert "Failed to send snapshot cleanup email" in caplog.text
    # 失敗原因要能從 log 看出來，不能只記一則沒有例外內容的警告
    assert "smtp down" in caplog.text
    assert "s@campus.edu" in caplog.text


# ─── process_snapshot_cleanup ──────────────────────────────────────────────


@pytest.fixture()
def harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    svc._reset_cursor()
    state: dict[str, Any] = {
        "session": _FakeSession(),
        "batch": [],
        "pve_map": {},
        "snapshots": {},
        "deleted": [],
        "audits": [],
        "closed": {},
        "closed_calls": 0,
    }
    monkeypatch.setattr(svc, "Session", lambda _engine: state["session"])
    monkeypatch.setattr(svc, "_utc_now", lambda: NOW)
    monkeypatch.setattr(
        svc,
        "_get_config",
        lambda session: SimpleNamespace(
            snapshot_cleanup_enabled=True, snapshot_retention_days=7
        ),
    )
    monkeypatch.setattr(
        svc, "_list_scan_batch", lambda session, cursor, limit: state["batch"]
    )
    monkeypatch.setattr(
        svc.proxmox_service, "list_all_resources_by_vmid", lambda: state["pve_map"]
    )

    def list_snapshots(node: str, vmid: int, rtype: str) -> list[dict[str, Any]]:
        value = state["snapshots"][vmid]
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(svc.proxmox_service, "list_snapshots", list_snapshots)
    monkeypatch.setattr(
        svc.proxmox_service,
        "delete_snapshot",
        lambda node, vmid, rtype, name: state["deleted"].append((vmid, rtype, name)),
    )

    def closed(session: Any, vmid: int) -> dict[str, datetime]:
        state["closed_calls"] += 1
        return state["closed"]

    monkeypatch.setattr(svc, "_closed_mining_snapshots", closed)
    monkeypatch.setattr(
        svc,
        "_audit_and_notify",
        lambda session, resource, name, days, *, evidence=False: state["audits"].append(
            (resource.vmid, name, days, evidence)
        ),
    )
    return state


def test_empty_batch_resets_cursor(harness: dict[str, Any]) -> None:
    svc._cursor.vmid = 500
    assert svc.process_snapshot_cleanup() == 0
    assert svc._cursor.vmid == 0


def test_loop_handles_missing_failing_and_eligible(harness: dict[str, Any]) -> None:
    harness["batch"] = [
        SimpleNamespace(vmid=101),  # PVE 上不存在 → 跳過
        SimpleNamespace(vmid=102),  # 列快照失敗 → rollback，繼續下一台
        SimpleNamespace(vmid=103),  # lxc，有一般與存證快照
    ]
    harness["pve_map"] = {
        102: {"node": "pve1", "type": "qemu"},
        103: {"node": "pve2", "type": "lxc"},
    }
    harness["snapshots"] = {
        102: RuntimeError("pve timeout"),
        103: [
            {"name": "old", "snaptime": _ts(10)},
            {"name": "fresh", "snaptime": _ts(1)},
            {"name": "skylab-init", "snaptime": _ts(30)},
            {"name": "mining-202605010000", "snaptime": _ts(60)},
            {"name": "mining-202606010000", "snaptime": _ts(40)},
        ],
    }
    harness["closed"] = {"mining-202605010000": NOW - timedelta(days=40)}

    assert svc.process_snapshot_cleanup() == 2

    assert svc._cursor.vmid == 103
    assert harness["deleted"] == [
        (103, "lxc", "old"),
        (103, "lxc", "mining-202605010000"),
    ]
    assert harness["audits"] == [
        (103, "old", 7, False),
        (103, "mining-202605010000", svc.MINING_EVIDENCE_RETENTION_DAYS, True),
    ]
    # 存證事件只查一次（同台多個 mining-* 快照共用）
    assert harness["closed_calls"] == 1
    assert harness["session"].rollbacks == 1
    assert harness["session"].commits == 2


def test_outer_failure_propagates(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """整輪失敗要往外拋，讓排程心跳記成失敗，不能回 0 假裝成功。"""

    def boom(session: Any) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(svc, "_get_config", boom)
    with pytest.raises(RuntimeError, match="db down"):
        svc.process_snapshot_cleanup()


def test_mining_query_failure_skips_whole_machine(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """查結案事件失敗時，這台一個快照都不能刪（連後面的一般快照），
    並且下一台照樣處理。"""
    harness["batch"] = [SimpleNamespace(vmid=101), SimpleNamespace(vmid=102)]
    harness["pve_map"] = {
        101: {"node": "pve1", "type": "qemu"},
        102: {"node": "pve1", "type": "qemu"},
    }
    # 一般快照排在存證快照前面：若查結案事件延到遇到 mining-* 才查，
    # 101 的一般快照會先被刪掉，之後查詢失敗才 rollback。
    harness["snapshots"] = {
        101: [
            {"name": "old", "snaptime": _ts(10)},
            {"name": "mining-202605010000", "snaptime": _ts(60)},
        ],
        102: [{"name": "old", "snaptime": _ts(10)}],
    }

    def boom(session: Any, vmid: int) -> dict[str, datetime]:
        if vmid == 101:
            raise RuntimeError("statement timeout")
        return {}

    monkeypatch.setattr(svc, "_closed_mining_snapshots", boom)

    assert svc.process_snapshot_cleanup() == 1
    assert harness["deleted"] == [(102, "qemu", "old")]
    assert harness["audits"] == [(102, "old", 7, False)]
    assert harness["session"].rollbacks == 1


def test_max_deletions_per_tick_stops_and_keeps_cursor(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    harness["batch"] = [SimpleNamespace(vmid=101), SimpleNamespace(vmid=102)]
    harness["pve_map"] = {
        101: {"node": "pve1", "type": "qemu"},
        102: {"node": "pve1", "type": "qemu"},
    }
    harness["snapshots"] = {
        101: [
            {"name": f"old-{i}", "snaptime": _ts(10)} for i in range(3)
        ],
        102: [{"name": "old", "snaptime": _ts(10)}],
    }
    monkeypatch.setattr(svc, "SNAPSHOT_CLEANUP_MAX_DELETIONS_PER_TICK", 2)
    svc._cursor.vmid = 0

    assert svc.process_snapshot_cleanup() == 2
    assert harness["deleted"] == [(101, "qemu", "old-0"), (101, "qemu", "old-1")]
    # 這台還沒掃完，游標不能移到批次末尾，下輪要重掃 101。
    assert svc._cursor.vmid == 0


def test_time_budget_stops_tick(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    harness["batch"] = [SimpleNamespace(vmid=101)]
    harness["pve_map"] = {101: {"node": "pve1", "type": "qemu"}}
    harness["snapshots"] = {
        101: [
            {"name": f"old-{i}", "snaptime": _ts(10)} for i in range(3)
        ],
    }
    # 起始與第一次檢查在預算內，第二次刪之前的檢查已超過預算。
    readings = iter([0.0, 0.0, 0.0, 1000.0, 1000.0, 1000.0])
    monkeypatch.setattr(
        svc, "_monotonic_now", lambda: next(readings, 1000.0)
    )

    assert svc.process_snapshot_cleanup() == 1
    assert harness["deleted"] == [(101, "qemu", "old-0")]
    assert svc._cursor.vmid == 0


def _install_cursor_filtered_batch(
    monkeypatch: pytest.MonkeyPatch, all_resources: list[Any]
) -> None:
    """依游標過濾的批次替身：只回 vmid > cursor 的機器。"""

    def filtered(session: Any, cursor: int, limit: int) -> list[Any]:
        return [r for r in all_resources if r.vmid > cursor][:limit]

    monkeypatch.setattr(svc, "_list_scan_batch", filtered)


def test_failing_last_machine_does_not_block_rescan(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    all_resources = [
        SimpleNamespace(vmid=101),
        SimpleNamespace(vmid=102),
        SimpleNamespace(vmid=103),
    ]
    _install_cursor_filtered_batch(monkeypatch, all_resources)
    harness["pve_map"] = {
        101: {"node": "pve1", "type": "qemu"},
        102: {"node": "pve1", "type": "qemu"},
        103: {"node": "pve1", "type": "qemu"},
    }
    harness["snapshots"] = {
        101: [{"name": "old", "snaptime": _ts(10)}],
        102: [{"name": "old", "snaptime": _ts(10)}],
        103: RuntimeError("node offline"),
    }

    assert svc.process_snapshot_cleanup() == 2
    assert svc._cursor.vmid == 103
    # 掃完一輪後批次為空，游標歸零；下輪 101、102 會再次被掃到，
    # 而不是每輪都只重掃持續失敗的 103。
    assert svc.process_snapshot_cleanup() == 0
    assert svc._cursor.vmid == 0
    assert svc.process_snapshot_cleanup() == 2
    assert harness["deleted"] == [
        (101, "qemu", "old"),
        (102, "qemu", "old"),
        (101, "qemu", "old"),
        (102, "qemu", "old"),
    ]
    assert svc._cursor.vmid == 103


def test_first_machine_failure_over_budget_next_tick_starts_after_it(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    all_resources = [SimpleNamespace(vmid=101), SimpleNamespace(vmid=102)]
    _install_cursor_filtered_batch(monkeypatch, all_resources)
    harness["pve_map"] = {
        101: {"node": "pve1", "type": "qemu"},
        102: {"node": "pve1", "type": "qemu"},
    }
    harness["snapshots"] = {
        101: RuntimeError("pve timeout"),
        102: [{"name": "old", "snaptime": _ts(10)}],
    }
    # 第一輪：起始與第一台檢查在預算內，失敗後檢查第二台時已超過
    # 預算，停在本輪；第二輪：從 102 開始，刪前檢查也在預算內。
    readings = iter([0.0, 0.0, 1000.0, 2000.0, 2000.0, 2000.0])
    monkeypatch.setattr(svc, "_monotonic_now", lambda: next(readings, 2000.0))

    assert svc.process_snapshot_cleanup() == 0
    assert harness["deleted"] == []
    assert svc._cursor.vmid == 101
    assert svc.process_snapshot_cleanup() == 1
    assert harness["deleted"] == [(102, "qemu", "old")]
    assert svc._cursor.vmid == 102


class _DeletedAfterCommit:
    """模擬批次載入後、第一次 commit 後才被別的行程永久刪除的列：
    commit 後再讀 vmid 就拋 ObjectDeletedError。"""

    def __init__(self, session: _FakeSession, vmid: int) -> None:
        self._session = session
        self._vmid = vmid

    @property
    def vmid(self) -> int:
        if self._session.commits > 0:
            raise RuntimeError("ObjectDeletedError: row deleted")
        return self._vmid


def test_missing_resource_in_batch_does_not_abort_batch(
    harness: dict[str, Any],
) -> None:
    """批次載入後某台被永久刪除：重讀查不到就跳過，後面的機器照樣掃。"""
    harness["batch"] = [
        SimpleNamespace(vmid=101),
        _DeletedAfterCommit(harness["session"], 102),
        SimpleNamespace(vmid=103),
    ]
    harness["pve_map"] = {
        101: {"node": "pve1", "type": "qemu"},
        102: {"node": "pve1", "type": "qemu"},
        103: {"node": "pve1", "type": "qemu"},
    }
    harness["snapshots"] = {
        101: [{"name": "old", "snaptime": _ts(10)}],
        103: [{"name": "old", "snaptime": _ts(10)}],
    }
    harness["session"].missing_vmids = {102}

    assert svc.process_snapshot_cleanup() == 2
    assert harness["deleted"] == [(101, "qemu", "old"), (103, "qemu", "old")]
    assert svc._cursor.vmid == 103
