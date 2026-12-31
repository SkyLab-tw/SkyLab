"""Coverage tests for app.ai.pve_log.ssh_exec confirmation, probes and execution."""

import asyncio
import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, create_engine, select

from app.ai.pve_log import ssh_exec as ssh_mod
from app.ai.pve_log.guest_diagnostics import (
    ERROR_CODE_COMMAND_FAILED,
    ERROR_CODE_CONNECTION_FAILED,
    ERROR_CODE_PROBE_TIMEOUT,
    GuestProbe,
)
from app.ai.pve_log.schemas import SSHConfirmRequest, SSHExecRequest, SSHExecResult
from app.models import AuditLog, Resource, ResourceNetwork


@pytest.fixture(autouse=True)
def _fresh_stores(monkeypatch):
    monkeypatch.setattr(ssh_mod, "_pending_store", {})
    monkeypatch.setattr(ssh_mod, "_completed_store", {})


class _Session:
    def __init__(self) -> None:
        self.rollbacks = 0
        self.commits = 0
        self.expire_on_commit = True
        self.new: set = set()
        self.dirty: set = set()
        self.deleted: set = set()

    def in_transaction(self) -> bool:
        return True

    def commit(self) -> None:
        self.commits += 1

    def rollback(self) -> None:
        self.rollbacks += 1

    def __enter__(self) -> "_Session":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


class _FakeChannel:
    """paramiko channel 替身：stdout／stderr 共用同一條 channel。"""

    def __init__(self, out_chunks: list[Any], err_chunks: list[Any], exit_code: int = 0) -> None:
        self._out = bytearray()
        for chunk in out_chunks:
            self._out.extend(chunk.encode() if isinstance(chunk, str) else chunk)
        self._err = bytearray()
        for chunk in err_chunks:
            self._err.extend(chunk.encode() if isinstance(chunk, str) else chunk)
        self.exit_code = exit_code
        self.closed = False
        self.close_called = False

    @property
    def eof_received(self) -> bool:
        return not self._out and not self._err

    def recv_ready(self) -> bool:
        return bool(self._out)

    def recv(self, nbytes: int) -> bytes:
        data = bytes(self._out[:nbytes])
        del self._out[:nbytes]
        return data

    def recv_stderr_ready(self) -> bool:
        return bool(self._err)

    def recv_stderr(self, nbytes: int) -> bytes:
        data = bytes(self._err[:nbytes])
        del self._err[:nbytes]
        return data

    def exit_status_ready(self) -> bool:
        return not self._out and not self._err

    def recv_exit_status(self) -> int:
        return self.exit_code

    def close(self) -> None:
        self.closed = True
        self.close_called = True


class _Client:
    def __init__(self, outputs: dict[str, Any]) -> None:
        self.outputs = outputs
        self.closed = False
        self.last_channel: _FakeChannel | None = None

    def exec_command(self, command: str, timeout: int):
        del timeout
        value = self.outputs[command]
        if isinstance(value, Exception):
            raise value
        stdout, stderr, code = value
        channel = _FakeChannel(stdout, stderr, code)
        self.last_channel = channel
        return None, SimpleNamespace(channel=channel), SimpleNamespace(channel=channel)

    def close(self) -> None:
        self.closed = True


_PROBE_A = GuestProbe(name="a", command="cmd-a", max_output_bytes=100, exec_timeout=1)
_PROBE_B = GuestProbe(name="b", command="cmd-b", max_output_bytes=100, exec_timeout=1)
_PROBE_C = GuestProbe(name="c", command="cmd-c", max_output_bytes=100, exec_timeout=1)


# ── 稽核 ────────────────────────────────────────────────────────────────


def test_audit_written_and_failures_rolled_back(monkeypatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        ssh_mod.audit_service, "log_action", lambda **kwargs: calls.append(kwargs)
    )
    session = _Session()
    kwargs = dict(
        session=session,
        requester_id=None,
        vmid=101,
        ssh_user="root",
        command="ls",
        confirmed=True,
        outcome="ok",
    )
    ssh_mod._log_ssh_audit(blocked=True, **kwargs)
    ssh_mod._log_ssh_audit(blocked=False, **kwargs)
    assert [c["action"] for c in calls] == ["ai_ssh_exec_blocked", "ai_ssh_exec"]

    def broken(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(ssh_mod.audit_service, "log_action", broken)
    ssh_mod._log_ssh_audit(blocked=False, **kwargs)
    assert session.rollbacks == 1


# ── pending / completed stores ──────────────────────────────────────────


def test_store_helpers_and_expiry(monkeypatch) -> None:
    assert ssh_mod.bind_pending_tool_call("missing", "call-1") is False
    req = SSHExecRequest(vmid=1, command="ls")
    token = ssh_mod._store_pending(req)
    assert ssh_mod.bind_pending_tool_call(token, "") is False
    assert ssh_mod.bind_pending_tool_call(token, "call-1") is True

    assert ssh_mod.consume_completed_confirmation("missing") is None
    entry = ssh_mod._pop_pending(token)
    ssh_mod._store_completed(token, entry=entry, result=SSHExecResult(vmid=1))
    assert ssh_mod.find_completed_confirmation_by_tool_call("call-1")["token"] == token
    assert ssh_mod.find_completed_confirmation_by_tool_call("other") is None
    assert ssh_mod.consume_completed_confirmation(token)["consumed"] is True
    assert ssh_mod.consume_completed_confirmation(token) is None

    ssh_mod._store_pending(req)
    real_monotonic = ssh_mod.time.monotonic
    monkeypatch.setattr(
        ssh_mod.time, "monotonic", lambda: real_monotonic() + ssh_mod._PENDING_TTL + 5
    )
    ssh_mod._cleanup_expired()
    assert ssh_mod._pending_store == {}
    assert ssh_mod._completed_store == {}


# ── 讀取與 probe 批次 ────────────────────────────────────────────────────


def test_collect_interleaved_keeps_partial_chunk_and_drains_rest() -> None:
    channel = _FakeChannel([b"abcdef", b"gh", b"ij"], [], exit_code=0)
    out, out_truncated, err, err_truncated = ssh_mod._collect_interleaved(
        SimpleNamespace(channel=channel),
        SimpleNamespace(channel=channel),
        max_bytes=4,
        deadline=ssh_mod.time.monotonic() + 5,
    )
    assert (out, out_truncated) == ("abcd", True)
    assert (err, err_truncated) == ("", False)


def test_collect_interleaved_decodes_utf8_split_across_chunks() -> None:
    # 中（e4 b8 ad）與文（e6 96 87）分別切在兩個 chunk 之間：
    # 逐塊 decode 會變成 U+FFFD，累積位元組後一次解碼應完整還原。
    channel = _FakeChannel([b"\xe4\xb8", b"\xad\xe6\x96\x87"], [], exit_code=0)
    out, out_truncated, err, err_truncated = ssh_mod._collect_interleaved(
        SimpleNamespace(channel=channel),
        SimpleNamespace(channel=channel),
        max_bytes=64,
        deadline=ssh_mod.time.monotonic() + 5,
    )
    assert (out, out_truncated) == ("中文", False)
    assert (err, err_truncated) == ("", False)


def test_collect_interleaved_reads_both_streams_and_truncates() -> None:
    channel = _FakeChannel([b"abcdef", b"gh"], [b"err!"], exit_code=0)
    out, out_trunc, err, err_trunc = ssh_mod._collect_interleaved(
        SimpleNamespace(channel=channel),
        SimpleNamespace(channel=channel),
        max_bytes=4,
        deadline=ssh_mod.time.monotonic() + 5,
    )
    assert (out, out_trunc) == ("abcd", True)
    assert (err, err_trunc) == ("err!", False)
    assert channel.close_called is False


class _EndlessChannel:
    """持續輸出、永不 EOF 的 channel（ping／yes 的模擬）。"""

    def __init__(self) -> None:
        self.closed = False

    @property
    def eof_received(self) -> bool:
        return False

    def recv_ready(self) -> bool:
        return True

    def recv(self, _nbytes: int) -> bytes:
        return b"x"

    def recv_stderr_ready(self) -> bool:
        return False

    def recv_stderr(self, _nbytes: int) -> bytes:
        return b""

    def exit_status_ready(self) -> bool:
        return False

    def close(self) -> None:
        self.closed = True


def test_collect_interleaved_enforces_total_deadline() -> None:
    channel = _EndlessChannel()
    with pytest.raises(TimeoutError):
        ssh_mod._collect_interleaved(
            SimpleNamespace(channel=channel),
            SimpleNamespace(channel=channel),
            max_bytes=1024,
            deadline=ssh_mod.time.monotonic() + 0.05,
        )
    assert channel.closed is True


def test_ssh_exec_sync_raises_timeout_on_continuous_output(monkeypatch) -> None:
    class _Client:
        def __init__(self) -> None:
            self.channel = _EndlessChannel()
            self.closed = False

        def exec_command(self, *_args, **_kwargs):
            return (
                None,
                SimpleNamespace(channel=self.channel),
                SimpleNamespace(channel=self.channel),
            )

        def close(self) -> None:
            self.closed = True

    client = _Client()
    monkeypatch.setattr(ssh_mod, "create_key_client", lambda *_a, **_k: client)
    with pytest.raises(ssh_mod._SSHCommandTimeoutError):
        ssh_mod._ssh_exec_sync("10.0.0.1", 22, "root", "key", "ping 8.8.8.8", 1)
    assert client.channel.closed is True
    assert client.closed is True


def test_probe_root_login_refusal_is_error_not_partial(monkeypatch) -> None:
    client = _Client(
        {
            "cmd-a": (
                [b'Please login as the user "student" rather than the user "root".\n'],
                [],
                1,
            )
        }
    )
    monkeypatch.setattr(ssh_mod, "create_key_client", lambda *_a, **_k: client)
    results = ssh_mod._run_probe_batch_sync(
        "10.0.0.1",
        "key",
        (_PROBE_A,),
        connect_timeout=5,
        ssh_user="root",
        ssh_port=22,
    )
    assert results["a"].error_code == ERROR_CODE_COMMAND_FAILED
    assert results["a"].stdout == ""


def test_probe_batch_handles_success_timeout_and_failure(monkeypatch) -> None:
    client = _Client(
        {
            "cmd-a": ([b"out"], [b"err"], 3),
            "cmd-b": TimeoutError(),
            "cmd-c": OSError("boom"),
        }
    )
    monkeypatch.setattr(ssh_mod, "create_key_client", lambda *_a, **_k: client)
    results = ssh_mod._run_probe_batch_sync(
        "10.0.0.1",
        "key",
        (_PROBE_A, _PROBE_B, _PROBE_C),
        connect_timeout=5,
        ssh_user="root",
        ssh_port=22,
    )
    assert results["a"].exit_code == 3
    assert results["a"].stdout == "out"
    assert results["a"].stderr == "err"
    assert results["b"].error_code == ERROR_CODE_PROBE_TIMEOUT
    assert results["c"].error_code == ERROR_CODE_COMMAND_FAILED
    assert client.closed is True


async def test_run_guest_probe_batch_paths(monkeypatch) -> None:
    with pytest.raises(ValueError):
        await ssh_mod.run_guest_probe_batch(5, (_PROBE_A,), allowed_vmids={6})

    # session=None：憑證解析失敗
    failed = await ssh_mod.run_guest_probe_batch(5, (_PROBE_A,))
    assert failed["a"].error_code == ssh_mod.ERROR_CODE_RESOLVE_FAILED

    async def resolved(_vmid, *, session):
        del session
        return "10.0.0.5", "key"

    monkeypatch.setattr(ssh_mod, "_resolve_vm_credentials", resolved)
    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: "root")
    client = _Client({"cmd-a": ([b"ok"], [], 0)})
    monkeypatch.setattr(ssh_mod, "create_key_client", lambda *_a, **_k: client)
    ok = await ssh_mod.run_guest_probe_batch(5, (_PROBE_A,), allowed_vmids={5})
    assert ok["a"].stdout == "ok"

    def refuse(*_a, **_k):
        raise OSError("refused")

    monkeypatch.setattr(ssh_mod, "create_key_client", refuse)
    down = await ssh_mod.run_guest_probe_batch(5, (_PROBE_A,))
    assert down["a"].error_code == ERROR_CODE_CONNECTION_FAILED


def _patch_guest_audit(monkeypatch, calls: list[dict]) -> _Session:
    """稽核寫入改走假的短交易 session，log_action 模擬 repository 的 commit。"""
    audit_session = _Session()

    def fake_log_action(**kwargs):
        calls.append(kwargs)
        kwargs["session"].commit()
        return None

    monkeypatch.setattr(ssh_mod.audit_service, "log_action", fake_log_action)
    monkeypatch.setattr(ssh_mod, "Session", lambda *_a, **_k: audit_session)
    return audit_session


async def test_guest_probe_batch_audits_once_via_own_short_transaction(
    monkeypatch,
) -> None:
    async def resolved(_vmid, *, session):
        del session
        return "10.0.0.5", "key"

    monkeypatch.setattr(ssh_mod, "_resolve_vm_credentials", resolved)
    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: "student")
    client = _Client(
        {
            "cmd-a": ([b"sensitive-journal-content"], [], 0),
            "cmd-b": ([b"partial"], [], 1),
        }
    )
    monkeypatch.setattr(ssh_mod, "create_key_client", lambda *_a, **_k: client)
    calls: list[dict] = []
    audit_session = _patch_guest_audit(monkeypatch, calls)
    caller_session = _Session()
    requester_id = uuid.uuid4()
    results = await ssh_mod.run_guest_probe_batch(
        5,
        (_PROBE_A, _PROBE_B),
        session=caller_session,
        allowed_vmids={5},
        requester_id=requester_id,
    )
    assert results["a"].stdout == "sensitive-journal-content"
    assert results["b"].exit_code == 1
    assert len(calls) == 1
    call = calls[0]
    assert call["action"] == "ai_guest_diagnostic"
    assert call["user_id"] == requester_id
    assert call["vmid"] == 5
    assert call["session"] is audit_session
    assert call["session"] is not caller_session
    # 稽核只用自己的短交易提交，呼叫端 session 不得被 commit 或 rollback。
    assert audit_session.commits == 1
    assert caller_session.commits == 0
    assert caller_session.rollbacks == 0
    details = call["details"]
    assert "vmid=5" in details
    assert "ssh_user=student" in details
    assert "outcome=partial" in details
    assert "probes=a,b" in details
    assert "a:ok" in details
    assert "b:exit_code=1" in details
    # 輸出內容與憑證不進稽核。
    assert "sensitive-journal-content" not in details
    assert "key" not in details


async def test_guest_probe_batch_audits_resolve_and_connection_failures(
    monkeypatch,
) -> None:
    async def resolved(_vmid, *, session):
        del session
        return "10.0.0.5", "key"

    def broken_user(_vmid):
        raise RuntimeError("no ciuser")

    calls: list[dict] = []
    _patch_guest_audit(monkeypatch, calls)
    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", broken_user)
    requester_id = uuid.uuid4()
    failed = await ssh_mod.run_guest_probe_batch(
        5, (_PROBE_A,), session=_Session(), requester_id=requester_id
    )
    assert failed["a"].error_code == ssh_mod.ERROR_CODE_RESOLVE_FAILED
    assert len(calls) == 1
    assert calls[0]["user_id"] == requester_id
    assert "outcome=failed" in calls[0]["details"]
    assert "a:resolveFailed" in calls[0]["details"]

    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: "root")
    monkeypatch.setattr(ssh_mod, "_resolve_vm_credentials", resolved)

    def refuse(*_a, **_k):
        raise OSError("refused")

    monkeypatch.setattr(ssh_mod, "create_key_client", refuse)
    down = await ssh_mod.run_guest_probe_batch(
        5, (_PROBE_A,), session=_Session(), requester_id=requester_id
    )
    assert down["a"].error_code == ERROR_CODE_CONNECTION_FAILED
    assert len(calls) == 2
    assert "outcome=failed" in calls[1]["details"]
    assert "a:connectionFailed" in calls[1]["details"]


async def test_guest_probe_batch_audit_failure_keeps_results(
    monkeypatch, caplog
) -> None:
    async def resolved(_vmid, *, session):
        del session
        return "10.0.0.5", "key"

    monkeypatch.setattr(ssh_mod, "_resolve_vm_credentials", resolved)
    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: "root")
    client = _Client({"cmd-a": ([b"ok"], [], 0)})
    monkeypatch.setattr(ssh_mod, "create_key_client", lambda *_a, **_k: client)

    def broken(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(ssh_mod.audit_service, "log_action", broken)
    audit_session = _Session()
    monkeypatch.setattr(ssh_mod, "Session", lambda *_a, **_k: audit_session)
    with caplog.at_level("ERROR", logger="app.ai.pve_log.ssh_exec"):
        results = await ssh_mod.run_guest_probe_batch(
            5, (_PROBE_A,), session=_Session(), requester_id=uuid.uuid4()
        )
    assert results["a"].stdout == "ok"
    assert audit_session.rollbacks == 1
    assert audit_session.commits == 0
    assert "Guest 診斷稽核寫入失敗" in caplog.text


async def test_guest_probe_batch_cancellation_writes_cancelled_audit(
    monkeypatch,
) -> None:
    async def resolved(_vmid, *, session):
        del session
        return "10.0.0.5", "key"

    monkeypatch.setattr(ssh_mod, "_resolve_vm_credentials", resolved)
    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: "student")

    def slow_batch(*_args, **_kwargs):
        time.sleep(0.5)
        return {}

    monkeypatch.setattr(ssh_mod, "_run_probe_batch_sync", slow_batch)
    calls: list[dict] = []
    _patch_guest_audit(monkeypatch, calls)
    requester_id = uuid.uuid4()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            ssh_mod.run_guest_probe_batch(
                5,
                (_PROBE_A, _PROBE_B),
                session=_Session(),
                requester_id=requester_id,
            ),
            0.1,
        )
    assert len(calls) >= 1
    call = calls[-1]
    assert call["action"] == "ai_guest_diagnostic"
    assert call["user_id"] == requester_id
    assert call["vmid"] == 5
    assert "outcome=cancelled" in call["details"]
    assert "vmid=5" in call["details"]
    assert "ssh_user=student" in call["details"]
    assert "probes=a,b" in call["details"]


def test_resolve_guest_ssh_user_uses_ciuser_for_qemu_and_root_for_lxc(
    monkeypatch,
) -> None:
    def find_resource(vmid):
        return {
            101: {"type": "qemu", "node": "pve"},
            102: {"type": "lxc", "node": "pve"},
        }[vmid]

    def get_config(node, vmid, resource_type):
        assert (node, vmid, resource_type) == ("pve", 101, "qemu")
        return {"ciuser": "student"}

    monkeypatch.setattr(ssh_mod.proxmox_service, "find_resource", find_resource)
    monkeypatch.setattr(ssh_mod.proxmox_service, "get_config", get_config)
    assert ssh_mod._resolve_guest_ssh_user(101) == "student"
    assert ssh_mod._resolve_guest_ssh_user(102) == "root"


def test_resolve_guest_ssh_user_without_ciuser_raises(monkeypatch) -> None:
    monkeypatch.setattr(
        ssh_mod.proxmox_service,
        "find_resource",
        lambda _vmid: {"type": "qemu", "node": "pve"},
    )
    monkeypatch.setattr(
        ssh_mod.proxmox_service, "get_config", lambda *_a: {}
    )
    with pytest.raises(RuntimeError):
        ssh_mod._resolve_guest_ssh_user(101)


def test_probe_command_for_user_adds_sudo_only_for_privileged_non_root() -> None:
    privileged = GuestProbe("svc", "systemctl list-units", 1024, 10, True)
    plain = GuestProbe("ps", "ps aux", 1024, 10)
    assert (
        ssh_mod._probe_command_for_user(privileged, "student")
        == "sudo -n -- systemctl list-units"
    )
    assert ssh_mod._probe_command_for_user(privileged, "root") == "systemctl list-units"
    assert ssh_mod._probe_command_for_user(plain, "student") == "ps aux"


def test_run_probe_batch_sync_uses_sudo_for_ciuser(monkeypatch) -> None:
    probe = GuestProbe("svc", "systemctl list-units", 1024, 10, True)
    client = _Client({"sudo -n -- systemctl list-units": ([b"ok"], [], 0)})
    monkeypatch.setattr(ssh_mod, "create_key_client", lambda *_a, **_k: client)
    results = ssh_mod._run_probe_batch_sync(
        "10.0.0.1",
        "key",
        (probe,),
        connect_timeout=5,
        ssh_user="student",
        ssh_port=22,
    )
    assert results["svc"].stdout == "ok"


async def test_run_guest_probe_batch_user_resolution_failure_is_resolve_failed(
    monkeypatch,
) -> None:
    def broken(_vmid):
        raise RuntimeError("no ciuser")

    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", broken)
    failed = await ssh_mod.run_guest_probe_batch(5, (_PROBE_A,))
    assert failed["a"].error_code == ssh_mod.ERROR_CODE_RESOLVE_FAILED


async def test_do_exec_resolves_ciuser_when_using_default_user(monkeypatch) -> None:
    _patch_exec(monkeypatch, {"ls": ([b"ok"], [], 0)})
    monkeypatch.setattr(
        ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: "student"
    )
    result = await ssh_mod._do_exec(SSHExecRequest(vmid=1, command="ls"))
    assert result.exit_code == 0
    assert result.ssh_user == "student"


async def test_do_exec_timeout_reports_not_finished_not_no_output(
    monkeypatch,
) -> None:
    outcomes = _patch_exec(monkeypatch, {})

    def raise_timeout(*_args, **_kwargs):
        raise ssh_mod._SSHCommandTimeoutError()

    monkeypatch.setattr(ssh_mod, "_ssh_exec_sync", raise_timeout)
    result = await ssh_mod._do_exec(SSHExecRequest(vmid=1, command="ping 8.8.8.8"))
    assert result.exit_code == -1
    assert result.error
    assert "沒有任何輸出" not in result.error
    assert "沒有執行完" in result.error
    assert outcomes[-1] == "host=10.0.0.7 timeout"


# ── VM 連線資訊解析 ──────────────────────────────────────────────────────


def test_lookup_live_ip_swallows_proxmox_errors(monkeypatch) -> None:
    def broken(_vmid):
        raise RuntimeError("pve down")

    monkeypatch.setattr(ssh_mod.proxmox_service, "find_resource", broken)
    assert ssh_mod._lookup_live_ip(101) is None


def test_cache_live_ip_rolls_back_on_failure(monkeypatch) -> None:
    def broken(**_kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(ssh_mod.resource_repo, "update_ip_address", broken)
    session = _Session()
    monkeypatch.setattr(ssh_mod, "Session", lambda *_a, **_k: session)
    ssh_mod._cache_live_ip(101, "10.0.0.9")
    assert session.rollbacks == 1
    assert session.commits == 0


def test_cache_live_ip_commits_on_success(monkeypatch) -> None:
    # update_ip_address 只 flush：不 commit 的話請求結束就回滾，快取等於沒寫。
    # 快取寫入用獨立短交易，不碰呼叫端 session。
    monkeypatch.setattr(ssh_mod.resource_repo, "update_ip_address", lambda **_k: None)
    session = _Session()
    monkeypatch.setattr(ssh_mod, "Session", lambda *_a, **_k: session)
    ssh_mod._cache_live_ip(101, "10.0.0.9")
    assert session.commits == 1
    assert session.rollbacks == 0


def test_resolve_vm_info_sync_ends_read_transaction(monkeypatch) -> None:
    monkeypatch.setattr(
        ssh_mod.resource_repo,
        "get_resource_by_vmid",
        lambda **_k: SimpleNamespace(ssh_private_key_encrypted="encrypted"),
    )
    monkeypatch.setattr(
        ssh_mod.resource_repo, "get_cached_ip_address", lambda **_k: "10.0.0.2"
    )
    monkeypatch.setattr(ssh_mod, "decrypt_value", lambda _v: "PRIVATE_KEY")
    session = _Session()
    assert ssh_mod._resolve_vm_info_sync(session, 101) == ("10.0.0.2", "PRIVATE_KEY")
    # 取完 host／金鑰就結束讀取交易，SSH 等待期間不佔住連線。
    assert session.commits >= 1


async def test_resolve_vm_info_requires_resource_and_key(monkeypatch) -> None:
    monkeypatch.setattr(
        ssh_mod.resource_repo, "get_resource_by_vmid", lambda **_k: None
    )
    with pytest.raises(RuntimeError):
        await ssh_mod._resolve_vm_info_from_db(_Session(), 101)

    monkeypatch.setattr(
        ssh_mod.resource_repo,
        "get_resource_by_vmid",
        lambda **_k: SimpleNamespace(ssh_private_key_encrypted=None),
    )
    monkeypatch.setattr(
        ssh_mod.resource_repo, "get_cached_ip_address", lambda **_k: "10.0.0.2"
    )
    with pytest.raises(RuntimeError):
        await ssh_mod._resolve_vm_info_from_db(_Session(), 101)


# ── ssh_exec / confirm_exec / _do_exec ──────────────────────────────────


def _patch_exec(monkeypatch, outputs: dict[str, Any]) -> list[str]:
    async def resolved(_vmid, *, session):
        del session
        return "10.0.0.7", "key"

    outcomes: list[str] = []
    monkeypatch.setattr(ssh_mod, "_resolve_vm_credentials", resolved)
    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: "root")
    monkeypatch.setattr(
        ssh_mod, "_log_ssh_audit", lambda **kwargs: outcomes.append(kwargs["outcome"])
    )
    monkeypatch.setattr(
        ssh_mod, "create_key_client", lambda *_a, **_k: _Client(outputs)
    )
    return outcomes


async def test_ssh_exec_guard_block_and_direct_execution(monkeypatch) -> None:
    outcomes = _patch_exec(monkeypatch, {"echo hi": ([b"hi\n"], [b""], 0)})
    blocked = await ssh_mod.ssh_exec(SSHExecRequest(vmid=1, command="rm -rf /"))
    assert blocked.blocked is True
    assert outcomes[0].startswith("guard:")

    result = await ssh_mod.ssh_exec(SSHExecRequest(vmid=1, command="echo hi"))
    assert result.exit_code == 0
    assert result.stdout == "hi\n"
    assert result.host == "10.0.0.7"
    assert outcomes[-1] == "host=10.0.0.7 exit_code=0"


async def test_do_exec_writes_started_before_ssh(monkeypatch) -> None:
    outcomes = _patch_exec(monkeypatch, {"ls": ([b"ok"], [], 0)})
    events: list[str] = []

    def _client(*_a, **_k):
        events.append("ssh_connect")
        return _Client({"ls": ([b"ok"], [], 0)})

    monkeypatch.setattr(ssh_mod, "create_key_client", _client)
    # 把稽核與連線建立的順序記在同一條時間軸上。
    original_audit = ssh_mod._log_ssh_audit

    def _audit(**kwargs):
        outcomes.append(kwargs["outcome"])
        if kwargs["outcome"].endswith("started"):
            events.append("audit_started")

    monkeypatch.setattr(ssh_mod, "_log_ssh_audit", _audit)
    del original_audit
    result = await ssh_mod._do_exec(SSHExecRequest(vmid=1, command="ls"))
    assert result.exit_code == 0
    assert events == ["audit_started", "ssh_connect"]
    assert outcomes == ["host=10.0.0.7 started", "host=10.0.0.7 exit_code=0"]


async def test_do_exec_rejects_out_of_scope_vmid(monkeypatch) -> None:
    outcomes = _patch_exec(monkeypatch, {})
    result = await ssh_mod._do_exec(
        SSHExecRequest(vmid=9, command="ls"), allowed_vmids={1}
    )
    assert result.blocked is True
    assert outcomes == ["scope_restricted"]


async def test_confirm_exec_token_validation() -> None:
    missing = await ssh_mod.confirm_exec(SSHConfirmRequest(approved=True))
    assert missing.error
    invalid = await ssh_mod.confirm_exec(SSHConfirmRequest(token="nope", approved=True))
    assert invalid.error

    token = ssh_mod._store_pending(
        SSHExecRequest(vmid=1, command="ls"), requester_id=uuid.uuid4()
    )
    mismatch = await ssh_mod.confirm_exec(
        SSHConfirmRequest(token=token, approved=True), requester_id=uuid.uuid4()
    )
    assert mismatch.error
    assert token in ssh_mod._pending_store


async def test_confirm_exec_token_consumed_concurrently(monkeypatch) -> None:
    token = ssh_mod._store_pending(SSHExecRequest(vmid=1, command="ls"))
    monkeypatch.setattr(ssh_mod, "_pop_pending", lambda _token: None)
    result = await ssh_mod.confirm_exec(
        SSHConfirmRequest(confirm_token=token, approved=True)
    )
    assert result.error


async def test_confirm_exec_rejection_and_overrides(monkeypatch) -> None:
    outcomes = _patch_exec(monkeypatch, {"uptime": ([b"up"], [], 0)})

    rejected_token = ssh_mod._store_pending(SSHExecRequest(vmid=1, command="ls"))
    rejected = await ssh_mod.confirm_exec(
        SSHConfirmRequest(token=rejected_token, approved=False)
    )
    assert rejected.error
    assert ssh_mod._completed_store[rejected_token]["result"]["error"]

    blocked_token = ssh_mod._store_pending(SSHExecRequest(vmid=1, command="ls"))
    blocked = await ssh_mod.confirm_exec(
        SSHConfirmRequest(token=blocked_token, approved=True, command="reboot")
    )
    assert blocked.blocked is True
    assert blocked.command == "reboot"

    override_token = ssh_mod._store_pending(SSHExecRequest(vmid=1, command="ls"))
    override = await ssh_mod.confirm_exec(
        SSHConfirmRequest(token=override_token, approved=True, command=" uptime ")
    )
    assert override.command == "uptime"
    assert override.stdout == "up"
    # 覆寫指令實際執行前先寫 started，結束後再寫結果。
    assert outcomes == [
        "user_rejected",
        outcomes[1],
        "host=10.0.0.7 started",
        "host=10.0.0.7 exit_code=0",
    ]
    assert outcomes[1].startswith("guard:")


# ── 真實 Session：SSH 執行期間不佔住讀取交易 ────────────────────────────


def _real_session_for_ssh(
    *, vmid: int = 101, cached_ip: str | None = "10.0.0.7"
) -> Session:
    """隔離的 SQLite session，只建 Resource／ResourceNetwork／AuditLog 三張表。"""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Resource.__table__.create(engine, checkfirst=True)
    ResourceNetwork.__table__.create(engine, checkfirst=True)
    AuditLog.__table__.create(engine, checkfirst=True)
    session = Session(engine)
    session.add(
        Resource(
            vmid=vmid,
            user_id=uuid.uuid4(),
            environment_type="vm",
            ssh_private_key_encrypted="encrypted",
            created_at=datetime.now(timezone.utc),
        )
    )
    if cached_ip is not None:
        session.add(ResourceNetwork(resource_vmid=vmid, ip_address=cached_ip))
    session.commit()
    return session


def _patch_ssh_exec_sync_with_real_session(
    monkeypatch: pytest.MonkeyPatch, session: Session, observed: dict[str, Any]
) -> None:
    """替身 SSH：先記下當下的交易狀態，再確認 started 稽核已經查得到。"""

    def fake_ssh_exec_sync(
        host: str, port: int, username: str, private_key_pem: str, command: str, timeout: int
    ) -> tuple[int, str, str]:
        del host, port, username, private_key_pem, command, timeout
        observed["in_transaction"] = session.in_transaction()
        rows = session.exec(select(AuditLog).where(AuditLog.vmid == 101)).all()
        observed["started_visible"] = any("started" in row.details for row in rows)
        return 0, "ok\n", ""

    monkeypatch.setattr(ssh_mod, "_ssh_exec_sync", fake_ssh_exec_sync)


async def test_do_exec_releases_session_during_ssh_with_real_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _real_session_for_ssh()
    try:
        monkeypatch.setattr(ssh_mod, "decrypt_value", lambda _value: "PRIVATE_KEY")
        observed: dict[str, Any] = {}
        _patch_ssh_exec_sync_with_real_session(monkeypatch, session, observed)
        result = await ssh_mod._do_exec(
            SSHExecRequest(vmid=101, command="ls", ssh_user="student"),
            session=session,
        )
        assert result.exit_code == 0
        assert result.host == "10.0.0.7"
        # started 稽核寫入後交易必須結束，SSH 執行期間連線不該 idle in transaction；
        # 而且 started 那筆此時就已提交、查得到。
        assert observed["in_transaction"] is False
        assert observed["started_visible"] is True
    finally:
        session.close()


async def test_confirm_exec_approved_releases_session_during_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _real_session_for_ssh()
    try:
        monkeypatch.setattr(ssh_mod, "decrypt_value", lambda _value: "PRIVATE_KEY")
        observed: dict[str, Any] = {}
        _patch_ssh_exec_sync_with_real_session(monkeypatch, session, observed)
        token = ssh_mod._store_pending(
            SSHExecRequest(vmid=101, command="ls", ssh_user="student")
        )
        result = await ssh_mod.confirm_exec(
            SSHConfirmRequest(token=token, approved=True), session=session
        )
        assert result.exit_code == 0
        assert observed["in_transaction"] is False
        assert observed["started_visible"] is True
    finally:
        session.close()


def test_resolve_vm_info_sync_ends_read_transaction_before_live_ip_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _real_session_for_ssh(cached_ip=None)
    try:
        monkeypatch.setattr(ssh_mod, "decrypt_value", lambda _value: "PRIVATE_KEY")

        def fake_lookup_live_ip(vmid: int) -> str:
            # 即時 IP 查詢可能數秒：讀取交易必須已結束，_cache_live_ip 才不會
            # 在同一時刻再佔第二條連線。
            assert session.in_transaction() is False
            assert vmid == 101
            return "10.0.0.9"

        cached: list[tuple[int, str]] = []
        monkeypatch.setattr(ssh_mod, "_lookup_live_ip", fake_lookup_live_ip)
        monkeypatch.setattr(
            ssh_mod, "_cache_live_ip", lambda vmid, ip: cached.append((vmid, ip))
        )
        assert ssh_mod._resolve_vm_info_sync(session, 101) == (
            "10.0.0.9",
            "PRIVATE_KEY",
        )
        assert cached == [(101, "10.0.0.9")]
    finally:
        session.close()


# ── 待確認帳號與實際登入帳號一致 ────────────────────────────────────────


async def test_pending_resolves_default_user_before_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: "student"
    )
    monkeypatch.setattr(ssh_mod, "_log_ssh_audit", lambda **_kwargs: None)

    result = await ssh_mod.ssh_exec(
        SSHExecRequest(vmid=101, command="ls", require_confirm=True)
    )

    assert result.pending is True
    assert result.ssh_user == "student"
    assert result.confirm_token
    entry = ssh_mod._pending_store[result.confirm_token]
    assert entry["request"].ssh_user == "student"
    assert entry["requested_ssh_user"] == "root"
    assert entry["ssh_user_auto_resolved"] is True


async def test_pending_keeps_explicit_user_without_resolving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_resolve(_vmid: int) -> str:
        raise AssertionError("明確指定的帳號不該重新解析")

    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", fail_resolve)
    monkeypatch.setattr(ssh_mod, "_log_ssh_audit", lambda **_kwargs: None)

    result = await ssh_mod.ssh_exec(
        SSHExecRequest(
            vmid=101, command="ls", ssh_user="alice", require_confirm=True
        )
    )

    assert result.pending is True
    assert result.ssh_user == "alice"
    entry = ssh_mod._pending_store[result.confirm_token]
    assert entry["ssh_user_auto_resolved"] is False


async def test_pending_resolution_failure_does_not_store_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_vmid: int) -> str:
        raise RuntimeError("no ciuser")

    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", broken)
    monkeypatch.setattr(ssh_mod, "_log_ssh_audit", lambda **_kwargs: None)

    result = await ssh_mod.ssh_exec(
        SSHExecRequest(vmid=101, command="ls", require_confirm=True)
    )

    assert result.pending is False
    assert result.confirm_token is None
    assert result.error == "no ciuser"
    assert ssh_mod._pending_store == {}


async def test_confirm_with_changed_user_does_not_execute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current_user = {"name": "student"}
    monkeypatch.setattr(
        ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: current_user["name"]
    )
    monkeypatch.setattr(ssh_mod, "_log_ssh_audit", lambda **_kwargs: None)
    monkeypatch.setattr(
        ssh_mod,
        "_ssh_exec_sync",
        lambda *_a, **_k: (_ for _ in ()).throw(
            AssertionError("帳號已變更時不該執行指令")
        ),
    )

    pending = await ssh_mod.ssh_exec(
        SSHExecRequest(vmid=101, command="ls", require_confirm=True)
    )
    assert pending.ssh_user == "student"

    current_user["name"] = "other"
    result = await ssh_mod.confirm_exec(
        SSHConfirmRequest(token=pending.confirm_token, approved=True)
    )

    assert result.exit_code is None
    assert result.error == ssh_mod.t("pveLog.sshUserChangedReconfirm")
    assert result.ssh_user == "student"


async def test_confirm_with_same_resolved_user_executes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ssh_mod, "_resolve_guest_ssh_user", lambda _vmid: "student"
    )

    async def resolved(_vmid: int, *, session: Any) -> tuple[str, str]:
        del session
        return "10.0.0.7", "key"

    monkeypatch.setattr(ssh_mod, "_resolve_vm_credentials", resolved)
    monkeypatch.setattr(ssh_mod, "_log_ssh_audit", lambda **_kwargs: None)
    seen_usernames: list[str] = []

    def client_factory(
        host: str, port: int, username: str, _key: str, *, timeout: int
    ) -> _Client:
        del host, port, _key, timeout
        seen_usernames.append(username)
        return _Client({"ls": ([b"ok"], [], 0)})

    monkeypatch.setattr(ssh_mod, "create_key_client", client_factory)

    pending = await ssh_mod.ssh_exec(
        SSHExecRequest(vmid=101, command="ls", require_confirm=True)
    )
    result = await ssh_mod.confirm_exec(
        SSHConfirmRequest(token=pending.confirm_token, approved=True)
    )

    assert result.exit_code == 0
    assert result.ssh_user == "student"
    assert seen_usernames == ["student"]


async def test_confirm_does_not_reresolve_default_resolved_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 解析出的帳號仍等於預設帳號（LXC 的 root）時，確認通過後
    # 執行不得再解析一次，否則可能換成確認過以外的帳號。
    resolved_users = iter(["root", "root", "other"])
    resolve_calls: list[int] = []

    def resolve(_vmid: int) -> str:
        resolve_calls.append(_vmid)
        return next(resolved_users)

    monkeypatch.setattr(ssh_mod, "_resolve_guest_ssh_user", resolve)

    async def resolved(_vmid: int, *, session: Any) -> tuple[str, str]:
        del session
        return "10.0.0.7", "key"

    monkeypatch.setattr(ssh_mod, "_resolve_vm_credentials", resolved)
    monkeypatch.setattr(ssh_mod, "_log_ssh_audit", lambda **_kwargs: None)
    seen_usernames: list[str] = []

    def client_factory(
        host: str, port: int, username: str, _key: str, *, timeout: int
    ) -> _Client:
        del host, port, _key, timeout
        seen_usernames.append(username)
        return _Client({"ls": ([b"ok"], [], 0)})

    monkeypatch.setattr(ssh_mod, "create_key_client", client_factory)

    pending = await ssh_mod.ssh_exec(
        SSHExecRequest(vmid=101, command="ls", require_confirm=True)
    )
    assert pending.ssh_user == "root"
    result = await ssh_mod.confirm_exec(
        SSHConfirmRequest(token=pending.confirm_token, approved=True)
    )

    assert result.exit_code == 0
    assert result.ssh_user == "root"
    assert seen_usernames == ["root"]
    # 只解析待確認與確認重新比對兩次，不多解析一次。
    assert len(resolve_calls) == 2
