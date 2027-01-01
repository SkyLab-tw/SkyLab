"""guest_ssh_login：sshd 設定腳本的實際行為，以及 QEMU 背景套用流程。"""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import requests
from proxmoxer.core import ResourceException

from app.infrastructure.proxmox import guest
from app.services.resource import guest_ssh_login
from app.services.resource import guest_ssh_login as svc
from app.services.template import clone_service

_SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(_SH is None, reason="needs a POSIX sh")


def _run(root: Path) -> None:
    script = guest_ssh_login.ssh_login_script(root=root.as_posix(), reload=False)
    result = subprocess.run([_SH or "sh", "-c", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def _ssh_dir(root: Path, config: str) -> Path:
    ssh = root / "etc" / "ssh"
    ssh.mkdir(parents=True)
    (ssh / "sshd_config").write_text(config, newline="\n")
    return ssh


@needs_sh
def test_writes_drop_in_when_config_includes_directory(tmp_path: Path) -> None:
    original = (
        "Include /etc/ssh/sshd_config.d/*.conf\n"
        "#PermitRootLogin prohibit-password\n"
    )
    ssh = _ssh_dir(tmp_path, original)

    _run(tmp_path)

    drop_in = (ssh / "sshd_config.d" / "00-skylab-login.conf").read_text()
    assert "PermitRootLogin yes" in drop_in
    assert "PasswordAuthentication yes" in drop_in
    assert (ssh / "sshd_config").read_text() == original
    assert (ssh / ".skylab-ssh-login").exists()


@needs_sh
def test_prepends_to_config_without_include(tmp_path: Path) -> None:
    ssh = _ssh_dir(tmp_path, "PermitRootLogin prohibit-password\nPasswordAuthentication no\n")

    _run(tmp_path)

    lines = (ssh / "sshd_config").read_text().splitlines()
    settings = [line for line in lines if not line.startswith("#")]
    # sshd 取第一次出現的值：平台設定要排在原本的設定前面
    assert settings[:2] == ["PermitRootLogin yes", "PasswordAuthentication yes"]
    assert "PasswordAuthentication no" in lines
    assert not (ssh / "sshd_config.skylab").exists()
    assert not (ssh / "sshd_config.d").exists()


@needs_sh
def test_runs_only_once_so_user_changes_are_kept(tmp_path: Path) -> None:
    ssh = _ssh_dir(tmp_path, "Include /etc/ssh/sshd_config.d/*.conf\n")
    _run(tmp_path)
    drop_in = ssh / "sshd_config.d" / "00-skylab-login.conf"
    drop_in.unlink()

    _run(tmp_path)

    assert not drop_in.exists()


@needs_sh
def test_without_sshd_does_nothing(tmp_path: Path) -> None:
    _run(tmp_path)

    assert not (tmp_path / "etc").exists()


def test_lxc_key_sync_also_opens_ssh_login(monkeypatch: pytest.MonkeyPatch) -> None:
    commands: list[str] = []
    monkeypatch.setattr(
        guest,
        "exec_lxc",
        lambda node, vmid, command, **kw: commands.append(command) or (0, "", ""),
    )

    assert clone_service.inject_lxc_platform_key("pve1", 300, "ssh-ed25519 AAAA k")
    assert "00-skylab-login.conf" in commands[0]
    assert "/root/.ssh/authorized_keys" in commands[0]


def _fake_qemu(
    monkeypatch: pytest.MonkeyPatch, *, agent: str = "1", osid: str = "ubuntu"
) -> list[list[str]]:
    executed: list[list[str]] = []
    monkeypatch.setattr(
        guest_ssh_login.proxmox_ops, "get_config", lambda *a, **k: {"agent": agent}
    )
    monkeypatch.setattr(guest_ssh_login.guest, "ping_qemu_agent", lambda n, v: True)
    monkeypatch.setattr(
        guest_ssh_login.guest, "get_osinfo_qemu", lambda n, v: {"id": osid}
    )

    def fake_exec(node: str, vmid: int, command: list[str], **kw: Any) -> Any:
        executed.append(command)
        return 0, "", ""

    monkeypatch.setattr(guest_ssh_login.guest, "exec_qemu", fake_exec)
    return executed


def test_qemu_runs_script_after_cloud_init(monkeypatch: pytest.MonkeyPatch) -> None:
    executed = _fake_qemu(monkeypatch, agent="1,fstrim_cloned_disks=1")

    assert guest_ssh_login.enable_qemu_ssh_login("pve1", 400)
    command = executed[0][2]
    assert command.index("cloud-init status --wait") < command.index("00-skylab-login.conf")


@pytest.mark.parametrize(
    ("agent", "osid"), [("0", "ubuntu"), ("", "ubuntu"), ("1", "mswindows")]
)
def test_qemu_skips_without_agent_or_on_windows(
    monkeypatch: pytest.MonkeyPatch, agent: str, osid: str
) -> None:
    executed = _fake_qemu(monkeypatch, agent=agent, osid=osid)

    assert not guest_ssh_login.enable_qemu_ssh_login("pve1", 401)
    assert executed == []


def test_qemu_agent_errors_do_not_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_qemu(monkeypatch)

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("agent gone")

    monkeypatch.setattr(guest_ssh_login.guest, "exec_qemu", boom)

    assert not guest_ssh_login.enable_qemu_ssh_login("pve1", 402)


def test_schedule_only_for_qemu_and_not_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[tuple[Any, ...]] = []

    class FakeThread:
        def __init__(self, *, target: Any, args: tuple[Any, ...], **kw: Any) -> None:
            self.args = args

        def start(self) -> None:
            started.append(self.args)

    monkeypatch.setattr(guest_ssh_login.threading, "Thread", FakeThread)
    guest_ssh_login._pending.clear()

    guest_ssh_login.schedule_after_start("pve1", 500, "lxc")
    guest_ssh_login.schedule_after_start("pve1", 501, "qemu")
    guest_ssh_login.schedule_after_start("pve1", 501, "qemu")

    assert started == [("pve1", 501)]
    guest_ssh_login._pending.clear()


def _fresh_module() -> ModuleType:
    """Load an independent copy of the module.

    tests/conftest.py replaces ``_run_qemu`` on the imported module with a no-op;
    a fresh copy (same source file, so coverage still counts it) keeps the real
    implementation without undoing the global fixture.
    """
    spec = importlib.util.find_spec("app.services.resource.guest_ssh_login")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_wait_for_agent_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)
    monkeypatch.setattr(svc.guest, "ping_qemu_agent", lambda _n, _v: False)
    assert svc._wait_for_agent("pve1", 400, 12.0) is False
    assert len(clock.sleeps) == 3


def test_wait_for_agent_retries_transient_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一次 ping 逾時、第二次回 True：等待不應因暫時錯誤就結束。"""
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)
    calls: list[int] = []

    def ping(_n: str, _v: int) -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise requests.exceptions.Timeout("timed out")
        return True

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", ping)

    assert svc._wait_for_agent("pve1", 400, 12.0) is True
    assert len(calls) == 2
    assert clock.sleeps == [svc._QEMU_POLL_SECONDS]


def test_wait_for_agent_forbidden_stops_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """403 是權限問題，重試沒用：第一次就往外拋，不等滿期限。"""
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)
    calls: list[int] = []

    def ping(_n: str, _v: int) -> bool:
        calls.append(1)
        raise ResourceException(403, "Forbidden", "Permission denied")

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", ping)

    with pytest.raises(ResourceException):
        svc._wait_for_agent("pve1", 400, 12.0)
    assert len(calls) == 1
    assert clock.sleeps == []


def test_wait_for_agent_raises_last_transient_error_on_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """期限到了最後一次仍是連線錯誤時拋出例外，不回 False 當成 agent 沒起來。"""
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)

    def ping(_n: str, _v: int) -> bool:
        raise requests.exceptions.Timeout("timed out")

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", ping)

    with pytest.raises(requests.exceptions.Timeout):
        svc._wait_for_agent("pve1", 400, 12.0)
    assert clock.sleeps


def test_enable_retries_transient_ping_then_sets_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """等待途中 ping 逾時一次，之後回應時仍要執行 SSH 登入設定。"""
    clock = _Clock()
    monkeypatch.setattr(svc, "time", clock)
    monkeypatch.setattr(
        svc.proxmox_ops, "get_config", lambda *_a: {"agent": "enabled=1"}
    )
    calls: list[int] = []

    def ping(_n: str, _v: int) -> bool:
        calls.append(1)
        if len(calls) == 1:
            raise requests.exceptions.Timeout("timed out")
        return True

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", ping)
    monkeypatch.setattr(svc.guest, "get_osinfo_qemu", lambda _n, _v: {"id": "ubuntu"})
    executed: list[Any] = []
    monkeypatch.setattr(
        svc.guest,
        "exec_qemu",
        lambda *_a, **_k: (executed.append(1), (0, "", ""))[1],
    )

    assert svc.enable_qemu_ssh_login("pve1", 400) is True
    assert len(calls) == 2
    assert len(executed) == 1


def test_enable_skips_when_agent_never_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        svc.proxmox_ops, "get_config", lambda *_a: {"agent": "enabled=1"}
    )
    monkeypatch.setattr(svc, "_wait_for_agent", lambda _n, _v, _t: False)
    executed: list[Any] = []
    monkeypatch.setattr(svc.guest, "exec_qemu", lambda *a, **k: executed.append(a))
    assert svc.enable_qemu_ssh_login("pve1", 400) is False
    assert executed == []


def test_enable_reports_non_zero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(svc.proxmox_ops, "get_config", lambda *_a: {"agent": "1"})
    monkeypatch.setattr(svc, "_wait_for_agent", lambda _n, _v, _t: True)
    monkeypatch.setattr(svc.guest, "get_osinfo_qemu", lambda _n, _v: None)
    monkeypatch.setattr(
        svc.guest,
        "exec_qemu",
        lambda *_a, **_k: (1, "", "guest-exec is disabled\n"),
    )
    assert svc.enable_qemu_ssh_login("pve1", 400) is False


def test_run_qemu_success_clears_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _fresh_module()
    seen: list[tuple[str, int]] = []
    monkeypatch.setattr(
        mod, "enable_qemu_ssh_login", lambda n, v: seen.append((n, v)) or True
    )
    mod._pending.add(("pve1", 402))
    mod._run_qemu("pve1", 402)
    assert seen == [("pve1", 402)]
    assert mod._pending == set()


def test_schedule_thread_start_failure_releases_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _BrokenThread:
        def __init__(self, **_kw: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(svc, "threading", SimpleNamespace(Thread=_BrokenThread))
    svc._pending.clear()
    svc.schedule_after_start("pve1", 404, "qemu")
    assert svc._pending == set()
