"""克隆隨機登入密碼與轉範本前 cloud-init 重設的單元測試。

- 克隆側：qemu 走 cipassword（cloud-init 首次開機套用）、LXC 開機後
  pct exec chpasswd（best-effort，失敗不記錄密碼）。
- 轉換側：run_convert_task / run_update_convert_task 關機前對運行中的
  qemu 母機執行 cloud-init clean + machine-id / host key 清理。
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
import requests
from proxmoxer.core import ResourceException

from app.infrastructure.proxmox import guest
from app.models import Resource, VMTemplate, VMTemplateStatus
from app.services.template import clone_service, template_service
from app.utils.login_password import PASSWORD_ALPHABET, PASSWORD_LENGTH

# ---------------------------------------------------------------------------
# generate_login_password
# ---------------------------------------------------------------------------


def test_generate_login_password_charset_and_length() -> None:
    for _ in range(50):
        password = clone_service.generate_login_password()
        assert len(password) == PASSWORD_LENGTH
        assert all(ch in PASSWORD_ALPHABET for ch in password)
        # 易混淆字元必須排除在字母表外
        assert not set("0O1lI") & set(password)


# ---------------------------------------------------------------------------
# _reconfigure_qemu：cipassword 必須寫入 config
# ---------------------------------------------------------------------------


def test_reconfigure_qemu_sets_cipassword(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_update_config(node: str, vmid: int, rtype: str, **params: Any) -> None:
        captured.update(params)

    monkeypatch.setattr(
        clone_service.proxmox_ops, "update_config", fake_update_config
    )
    # 改記憶體時要讀克隆機現況確認 balloon；這裡的母機沒有設 balloon
    monkeypatch.setattr(
        clone_service.proxmox_ops, "get_config", lambda *a, **kw: {}
    )
    monkeypatch.setattr(
        clone_service.proxmox_ops, "resize_disk", lambda *a, **kw: None
    )

    clone_service._reconfigure_qemu(
        node="pve1",
        vmid=200,
        hostname="stu-01",
        cores=2,
        memory=2048,
        disk=None,
        public_key="ssh-ed25519 AAAA test",
        login_password="Xy37abcdefgh",
        net_cfg={
            "bridge_name": "vmbr1",
            "prefix_len": 24,
            "gateway": "10.0.0.1",
        },
        allocated_ip="10.0.0.50",
    )

    assert captured["cipassword"] == "Xy37abcdefgh"
    assert captured["ciupgrade"] == 0


# ---------------------------------------------------------------------------
# _set_lxc_root_password：重試與失敗容忍
# ---------------------------------------------------------------------------


def test_set_lxc_root_password_retries_until_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clone_service.time, "sleep", lambda s: None)
    attempts: list[str] = []
    outcomes: list[Any] = [
        RuntimeError("container not running"),
        (1, "", "chpasswd: PAM failure"),
        (0, "", ""),
    ]

    stdins: list[str | None] = []

    def fake_exec_lxc(node: str, vmid: int, command: str, **kw: Any) -> Any:
        attempts.append(command)
        stdins.append(kw.get("stdin"))
        outcome = outcomes[len(attempts) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(guest, "exec_lxc", fake_exec_lxc)

    assert clone_service._set_lxc_root_password("pve1", 201, "abcd2345efgh")
    assert len(attempts) == 3
    assert "chpasswd" in attempts[0]
    # 密碼只能走 stdin，不得出現在指令列（節點上的 ps 看得到）
    assert "abcd2345efgh" not in attempts[0]
    assert stdins[0] == "root:abcd2345efgh\n"


def test_set_lxc_root_password_gives_up_and_returns_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clone_service.time, "sleep", lambda s: None)
    calls: list[int] = []

    def always_fail(node: str, vmid: int, command: str, **kw: Any) -> Any:
        calls.append(vmid)
        raise RuntimeError("no route to node")

    monkeypatch.setattr(guest, "exec_lxc", always_fail)

    assert not clone_service._set_lxc_root_password("pve1", 202, "abcd2345efgh")
    assert len(calls) == clone_service._LXC_PASSWORD_ATTEMPTS


def test_inject_lxc_platform_key_retries_until_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(clone_service.time, "sleep", lambda s: None)
    attempts: list[str] = []
    outcomes: list[Any] = [
        RuntimeError("container not running"),
        (1, "", "pct exec failed"),
        (0, "", ""),
    ]

    def fake_exec_lxc(node: str, vmid: int, command: str, **kw: Any) -> Any:
        attempts.append(command)
        outcome = outcomes[len(attempts) - 1]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(guest, "exec_lxc", fake_exec_lxc)

    assert clone_service.inject_lxc_platform_key(
        "pve1", 203, "ssh-ed25519 AAAA platform"
    )
    assert len(attempts) == 3
    assert "ssh-ed25519 AAAA platform" in attempts[0]
    assert "/root/.ssh/authorized_keys" in attempts[0]


# ---------------------------------------------------------------------------
# _reset_cloud_init_state
# ---------------------------------------------------------------------------


def test_reset_cloud_init_skips_lxc(monkeypatch: pytest.MonkeyPatch) -> None:
    # 記錄呼叫而不是只丟例外：進入 try 後的例外都會被吞成 False，
    # 只有「一個 PVE／guest 呼叫都沒有」才能證明 LXC 被跳過
    calls: list[str] = []

    def record(name: str, result: Any) -> Any:
        def _fake(*a: Any, **kw: Any) -> Any:
            calls.append(name)
            return result

        return _fake

    monkeypatch.setattr(
        template_service.proxmox_ops,
        "get_status",
        record("get_status", {"status": "stopped"}),
    )
    monkeypatch.setattr(
        template_service.proxmox_ops, "control", record("control", None)
    )
    monkeypatch.setattr(guest, "ping_qemu_agent", record("ping_qemu_agent", True))
    monkeypatch.setattr(guest, "get_osinfo_qemu", record("get_osinfo_qemu", {}))
    monkeypatch.setattr(guest, "exec_qemu", record("exec_qemu", (0, "", "")))

    assert template_service._reset_cloud_init_state("pve1", 300, "lxc") is False
    assert calls == []


def test_reset_cloud_init_boots_stopped_vm_and_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(template_service.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )
    actions: list[str] = []
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "control",
        lambda node, vmid, rtype, action: actions.append(action),
    )
    # 開機後 agent 第三次 ping 才起來
    pings: list[int] = []
    monkeypatch.setattr(
        guest,
        "ping_qemu_agent",
        lambda node, vmid: (pings.append(vmid), len(pings) >= 3)[1],
    )
    # 舊版 agent 不支援 get-osinfo → 走預設 /bin/sh 分支
    monkeypatch.setattr(guest, "get_osinfo_qemu", lambda node, vmid: None)
    executed: list[list[str]] = []
    monkeypatch.setattr(
        guest,
        "exec_qemu",
        lambda node, vmid, command, **kw: (executed.append(command), (0, "", ""))[1],
    )

    assert template_service._reset_cloud_init_state("pve1", 301, "qemu") is True
    assert actions == ["start"]
    assert len(pings) == 3
    assert len(executed) == 1


class _WaitClock:
    """可控的 monotonic／sleep：sleep 會把時間往前推。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _patch_wait_clock(monkeypatch: pytest.MonkeyPatch) -> _WaitClock:
    clock = _WaitClock()
    monkeypatch.setattr(template_service.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(template_service.time, "sleep", clock.sleep)
    return clock


def test_wait_for_guest_agent_retries_transient_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """第一次 ping 逾時、第二次回 True：等待不應因暫時錯誤就結束。"""
    clock = _patch_wait_clock(monkeypatch)
    calls: list[int] = []

    def ping(node: str, vmid: int) -> bool:
        calls.append(vmid)
        if len(calls) == 1:
            raise requests.exceptions.Timeout("timed out")
        return True

    monkeypatch.setattr(guest, "ping_qemu_agent", ping)

    assert template_service._wait_for_guest_agent("pve1", 306, 60.0) is True
    assert len(calls) == 2
    assert clock.sleeps == [template_service._POLL_INTERVAL_SECONDS]


def test_wait_for_guest_agent_forbidden_stops_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """403 是權限問題，重試沒用：第一次就往外拋，不等滿期限。"""
    clock = _patch_wait_clock(monkeypatch)
    calls: list[int] = []

    def ping(node: str, vmid: int) -> bool:
        calls.append(vmid)
        raise ResourceException(403, "Forbidden", "Permission denied")

    monkeypatch.setattr(guest, "ping_qemu_agent", ping)

    with pytest.raises(ResourceException):
        template_service._wait_for_guest_agent("pve1", 307, 60.0)
    assert len(calls) == 1
    assert clock.sleeps == []


def test_wait_for_guest_agent_raises_last_transient_error_on_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """期限到了最後一次仍是連線錯誤時拋出例外，不回 False 當成 agent 沒起來。"""
    clock = _patch_wait_clock(monkeypatch)
    monkeypatch.setattr(
        guest,
        "ping_qemu_agent",
        lambda node, vmid: (_ for _ in ()).throw(
            requests.exceptions.Timeout("timed out")
        ),
    )

    with pytest.raises(requests.exceptions.Timeout):
        template_service._wait_for_guest_agent("pve1", 308, 12.0)
    assert clock.sleeps


def test_reset_cloud_init_retries_transient_ping_then_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """開機等待途中 ping 逾時一次，之後回應時仍要執行重設。"""
    monkeypatch.setattr(template_service.time, "sleep", lambda s: None)
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )
    monkeypatch.setattr(
        template_service.proxmox_ops, "control", lambda *a: None
    )
    calls: list[int] = []

    def ping(node: str, vmid: int) -> bool:
        calls.append(vmid)
        if len(calls) == 1:
            raise requests.exceptions.Timeout("timed out")
        return True

    monkeypatch.setattr(guest, "ping_qemu_agent", ping)
    monkeypatch.setattr(guest, "get_osinfo_qemu", lambda node, vmid: {"id": "ubuntu"})
    executed: list[list[str]] = []
    monkeypatch.setattr(
        guest,
        "exec_qemu",
        lambda node, vmid, command, **kw: (executed.append(command), (0, "", ""))[1],
    )

    assert template_service._reset_cloud_init_state("pve1", 309, "qemu") is True
    assert len(calls) == 2
    assert len(executed) == 1


def test_reset_cloud_init_stopped_vm_agent_never_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(template_service.time, "sleep", lambda s: None)
    # 讓等待迴圈只跑幾次就逾時
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr(
        template_service.time, "monotonic", lambda: float(next(clock))
    )
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "get_status",
        lambda node, vmid, rtype: {"status": "stopped"},
    )
    actions: list[str] = []
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "control",
        lambda node, vmid, rtype, action: actions.append(action),
    )
    monkeypatch.setattr(guest, "ping_qemu_agent", lambda node, vmid: False)

    # 記錄呼叫而不是只丟例外：exec_qemu 丟的例外一樣會被吞成 False，
    # 只有呼叫次數為零才能證明 agent 沒起來時沒有執行指令
    executed: list[list[str]] = []
    osinfo_calls: list[int] = []
    monkeypatch.setattr(
        guest,
        "exec_qemu",
        lambda node, vmid, command, **kw: (executed.append(command), (0, "", ""))[1],
    )
    monkeypatch.setattr(
        guest,
        "get_osinfo_qemu",
        lambda node, vmid: osinfo_calls.append(vmid) or {},
    )

    assert template_service._reset_cloud_init_state("pve1", 305, "qemu") is False
    assert actions == ["start"]
    assert executed == []
    assert osinfo_calls == []


def test_reset_cloud_init_runs_script_on_running_vm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "get_status",
        lambda node, vmid, rtype: {"status": "running"},
    )
    monkeypatch.setattr(
        guest, "get_osinfo_qemu", lambda node, vmid: {"id": "ubuntu"}
    )
    executed: list[list[str]] = []
    monkeypatch.setattr(
        guest,
        "exec_qemu",
        lambda node, vmid, command, **kw: (executed.append(command), (0, "", ""))[1],
    )

    assert template_service._reset_cloud_init_state("pve1", 302, "qemu") is True
    assert len(executed) == 1
    assert executed[0][0] == "/bin/sh"
    script = executed[0][-1]
    assert "cloud-init clean" in script
    assert "/etc/machine-id" in script
    assert "ssh_host_" in script


def test_reset_cloud_init_windows_uses_cloudbase_reset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "get_status",
        lambda node, vmid, rtype: {"status": "running"},
    )
    monkeypatch.setattr(
        guest,
        "get_osinfo_qemu",
        lambda node, vmid: {"id": "mswindows", "name": "Microsoft Windows"},
    )
    executed: list[list[str]] = []
    monkeypatch.setattr(
        guest,
        "exec_qemu",
        lambda node, vmid, command, **kw: (executed.append(command), (0, "", ""))[1],
    )

    assert template_service._reset_cloud_init_state("pve1", 304, "qemu") is True
    assert len(executed) == 1
    command = executed[0]
    assert command[0] == "powershell.exe"
    script = command[-1]
    assert "Cloudbase Solutions\\Cloudbase-Init" in script
    assert "ssh_host_" in script
    # 雙引號會被 qemu-ga 的命令列跳脫弄壞，腳本必須只用單引號
    assert '"' not in script


def test_reset_cloud_init_tolerates_agent_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "get_status",
        lambda node, vmid, rtype: {"status": "running"},
    )

    def agent_down(*a: Any, **kw: Any) -> None:
        raise RuntimeError("guest agent not responding")

    monkeypatch.setattr(guest, "get_osinfo_qemu", lambda node, vmid: None)
    monkeypatch.setattr(guest, "exec_qemu", agent_down)
    assert template_service._reset_cloud_init_state("pve1", 303, "qemu") is False


# ---------------------------------------------------------------------------
# run_convert_task 串接：重設在關機之前
# ---------------------------------------------------------------------------


class FakeSession:
    def __init__(self, objects: dict[tuple[type, Any], Any]) -> None:
        self.objects = objects
        self.deleted: list[Any] = []

    def __enter__(self) -> FakeSession:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def get(self, model: type, key: Any, **_kwargs: Any) -> Any:
        return self.objects.get((model, key))

    def delete(self, obj: Any) -> None:
        self.deleted.append(obj)

    def add(self, obj: Any) -> None:
        pass

    def flush(self) -> None:
        pass

    def begin_nested(self) -> Any:
        from contextlib import nullcontext

        return nullcontext()

    def commit(self) -> None:
        pass


def test_run_convert_task_resets_cloud_init_before_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template_id = uuid.uuid4()
    template = SimpleNamespace(
        status=VMTemplateStatus.creating, error_message=None, owner_id=None
    )
    fake_session = FakeSession({(VMTemplate, template_id): template, (Resource, 400): None})
    monkeypatch.setattr(template_service, "Session", lambda engine: fake_session)
    monkeypatch.setattr(template_service, "report_progress", lambda *a: None)
    monkeypatch.setattr(template_service.template_repo, "touch", lambda **kw: None)

    order: list[str] = []
    monkeypatch.setattr(
        template_service,
        "_reset_cloud_init_state",
        lambda node, vmid, rtype: (order.append("reset"), True)[1],
    )
    monkeypatch.setattr(
        template_service,
        "_ensure_stopped",
        lambda node, vmid, rtype: order.append("stop"),
    )
    monkeypatch.setattr(
        template_service,
        "_strip_hostpci_for_convert",
        lambda node, vmid, rtype: (order.append("strip"), True)[1],
    )
    monkeypatch.setattr(
        template_service, "_detect_template_disk_gb", lambda *a: None
    )
    monkeypatch.setattr(
        template_service.proxmox_ops,
        "protect_template_guest",
        lambda *a: order.append("protect"),
    )
    # 收尾另外清備份與作廢規格申請，這個測試只看 cloud-init 重設的順序
    monkeypatch.setattr(template_service, "_purge_backups_best_effort", lambda **kw: None)
    monkeypatch.setattr(
        template_service, "_cancel_open_spec_change_requests", lambda *a, **kw: None
    )

    from app.services.network import (
        ip_management_service,
        nat_service,
        reverse_proxy_service,
    )
    from app.services.resource import resource_service

    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **kw: None
    )
    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    monkeypatch.setattr(
        nat_service, "remove_nat_rules_for_vmid", lambda s, v: None
    )
    monkeypatch.setattr(
        reverse_proxy_service,
        "remove_reverse_proxy_rules_for_vmid",
        lambda s, v: None,
    )

    result = template_service.run_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(template_id),
            "pve_vmid": 400,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    assert order == ["reset", "stop", "strip", "protect"]
    assert result == {"vmid": 400, "cloud_init_reset": True}
    assert template.status == VMTemplateStatus.ready
# ---------------------------------------------------------------------------
# run_convert_task 收尾：釋放母機 IP 與 NAT 規則
# ---------------------------------------------------------------------------


def _convert_task_stubs(
    monkeypatch: pytest.MonkeyPatch, fake_session: FakeSession
) -> None:
    """run_convert_task 的共用 stub：PVE 操作全 no-op、DB 換 FakeSession。"""
    monkeypatch.setattr(template_service, "Session", lambda engine: fake_session)
    monkeypatch.setattr(template_service, "report_progress", lambda *a: None)
    monkeypatch.setattr(template_service.template_repo, "touch", lambda **kw: None)
    monkeypatch.setattr(
        template_service, "_reset_cloud_init_state", lambda *a: False
    )
    monkeypatch.setattr(template_service, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(
        template_service, "_strip_hostpci_for_convert", lambda *a: True
    )
    monkeypatch.setattr(
        template_service, "_detect_template_disk_gb", lambda *a: None
    )
    monkeypatch.setattr(
        template_service.proxmox_ops, "protect_template_guest", lambda *a: None
    )
    # 收尾另外清備份與作廢規格申請，這些測試只看 IP／NAT 收尾
    monkeypatch.setattr(template_service, "_purge_backups_best_effort", lambda **kw: None)
    monkeypatch.setattr(
        template_service, "_cancel_open_spec_change_requests", lambda *a, **kw: None
    )

    from app.services.network import reverse_proxy_service
    from app.services.resource import resource_service

    monkeypatch.setattr(
        reverse_proxy_service,
        "remove_reverse_proxy_rules_for_vmid",
        lambda s, v: None,
    )
    monkeypatch.setattr(
        resource_service, "mark_linked_request_consumed", lambda **kw: None
    )


def test_run_convert_task_releases_ip_and_nat_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template_id = uuid.uuid4()
    template = SimpleNamespace(
        status=VMTemplateStatus.creating, error_message=None, owner_id=None
    )
    fake_session = FakeSession(
        {(VMTemplate, template_id): template, (Resource, 400): None}
    )
    _convert_task_stubs(monkeypatch, fake_session)

    from app.services.network import ip_management_service, nat_service

    released: list[tuple[Any, int]] = []
    nat_removed: list[tuple[Any, int]] = []
    monkeypatch.setattr(
        ip_management_service,
        "release_ip",
        lambda session, vmid: released.append((session, vmid)),
    )
    monkeypatch.setattr(
        nat_service,
        "remove_nat_rules_for_vmid",
        lambda session, vmid: nat_removed.append((session, vmid)),
    )

    template_service.run_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(template_id),
            "pve_vmid": 400,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    # 與刪 Resource 同一個 session、同一個 vmid
    assert released == [(fake_session, 400)]
    assert nat_removed == [(fake_session, 400)]


def test_run_convert_task_network_cleanup_is_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    template_id = uuid.uuid4()
    template = SimpleNamespace(
        status=VMTemplateStatus.creating, error_message=None, owner_id=None
    )
    fake_session = FakeSession(
        {(VMTemplate, template_id): template, (Resource, 401): None}
    )
    _convert_task_stubs(monkeypatch, fake_session)

    from app.services.network import ip_management_service, nat_service

    def boom(session: Any, vmid: int) -> None:
        raise RuntimeError("gateway unreachable")

    monkeypatch.setattr(ip_management_service, "release_ip", boom)
    nat_removed: list[int] = []
    monkeypatch.setattr(
        nat_service,
        "remove_nat_rules_for_vmid",
        lambda session, vmid: nat_removed.append(vmid),
    )

    result = template_service.run_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(template_id),
            "pve_vmid": 401,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    # IP 釋放失敗記 ERROR 並寫進任務結果的 warning：任務照樣完成、NAT 清理照跑
    assert result["vmid"] == 401
    assert template.status == VMTemplateStatus.ready
    assert "warning" in result
    assert nat_removed == [401]


def test_run_convert_task_release_ip_db_error_still_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用真的 SQLAlchemy session：release_ip 在資料庫層出錯時收尾照樣完成。

    替身的 release_ip 寫一筆違反 ``ip_address`` 唯一約束的列並 flush，
    錯誤發生在同一個交易裡；收尾必須只回滾釋放 IP 這一步，
    範本照樣變 ready、機器資料列刪掉、連結的申請單標成已使用。
    """
    from datetime import datetime, timezone

    from sqlalchemy.pool import StaticPool
    from sqlmodel import Session, SQLModel, create_engine, select

    from app.core.i18n import t
    from app.domain.resource_markers import RESOURCE_CONVERTED_TO_TEMPLATE_MARKER
    from app.models import IpAllocation, VMRequest, VMRequestStatus
    from app.models.vm_request import VMProvisioningStatus

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    monkeypatch.setattr(template_service, "engine", engine)
    monkeypatch.setattr(template_service, "report_progress", lambda *a: None)
    monkeypatch.setattr(template_service, "_recheck_held_machine", lambda *a: None)
    monkeypatch.setattr(template_service, "_reset_cloud_init_state", lambda *a: True)
    monkeypatch.setattr(template_service, "_probe_guest_cloud_init", lambda *a: True)
    monkeypatch.setattr(template_service, "_ensure_stopped", lambda *a: None)
    monkeypatch.setattr(template_service, "_strip_hostpci_for_convert", lambda *a: True)
    monkeypatch.setattr(template_service, "_detect_template_disk_gb", lambda *a: None)
    monkeypatch.setattr(template_service, "_detect_password_settable", lambda *a: None)
    monkeypatch.setattr(
        template_service.proxmox_ops, "protect_template_guest", lambda *a: None
    )
    monkeypatch.setattr(template_service, "_withdraw_published_routes", lambda vmid: None)
    monkeypatch.setattr(template_service, "_purge_backups_best_effort", lambda **kw: None)
    monkeypatch.setattr(
        template_service, "_cancel_open_spec_change_requests", lambda *a, **kw: None
    )

    vmid = 404
    user_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    with Session(engine) as seed:
        template = VMTemplate(
            pve_vmid=vmid,
            name="real-session-convert",
            owner_id=None,
            node="pve1",
            resource_type="qemu",
            status=VMTemplateStatus.creating,
        )
        request = VMRequest(
            user_id=user_id,
            reason="lab",
            resource_type="vm",
            hostname="lab-01",
            vmid=vmid,
            status=VMRequestStatus.approved,
            provisioning_status=VMProvisioningStatus.completed,
            created_at=now,
        )
        resource = Resource(
            vmid=vmid,
            request_id=request.id,
            user_id=user_id,
            environment_type="Custom",
            created_at=now,
        )
        seed.add(template)
        seed.add(request)
        seed.add(resource)
        seed.add(
            IpAllocation(
                ip_address="10.0.0.44",
                purpose="assigned",
                vmid=vmid,
                resource_vmid=vmid,
            )
        )
        seed.commit()
        template_id = template.id
        request_id = request.id

    from app.services.network import ip_management_service

    def release_ip_db_error(session: Any, vmid: int) -> None:
        # 違反唯一約束的 flush：錯誤發生在資料庫層，不是呼叫前先丟例外
        session.add(
            IpAllocation(ip_address="10.0.0.44", purpose="assigned", vmid=vmid)
        )
        session.flush()

    monkeypatch.setattr(ip_management_service, "release_ip", release_ip_db_error)

    result = template_service.run_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(template_id),
            "pve_vmid": vmid,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    assert result["vmid"] == vmid
    assert result["cloud_init_reset"] is True
    assert t("template.ipReleaseFailed", vmid=vmid) in result.get("warning", "")
    with Session(engine) as check:
        stored_template = check.get(VMTemplate, template_id)
        assert stored_template is not None
        assert stored_template.status == VMTemplateStatus.ready
        assert check.get(Resource, vmid) is None
        stored_request = check.get(VMRequest, request_id)
        assert stored_request is not None
        assert stored_request.provisioning_status == VMProvisioningStatus.failed
        assert (
            stored_request.resource_warning
            == RESOURCE_CONVERTED_TO_TEMPLATE_MARKER
        )
        # 壞掉的那筆寫入被回滾，原本的 IP 分配列還在
        allocations = check.exec(
            select(IpAllocation).where(IpAllocation.ip_address == "10.0.0.44")
        ).all()
        assert len(allocations) == 1
        assert allocations[0].purpose == "assigned"


def test_run_convert_task_warns_when_cloud_init_and_hostpci_not_cleaned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L-652：cloud-init 未重設、直通裝置未移除不阻擋轉換，但要寫進
    任務結果的 warning 與範本的 error_message。"""
    from app.core.i18n import t

    template_id = uuid.uuid4()
    template = SimpleNamespace(
        status=VMTemplateStatus.creating, error_message=None, owner_id=None
    )
    fake_session = FakeSession(
        {(VMTemplate, template_id): template, (Resource, 402): None}
    )
    _convert_task_stubs(monkeypatch, fake_session)
    monkeypatch.setattr(
        template_service, "_reset_cloud_init_state", lambda *a: False
    )
    monkeypatch.setattr(
        template_service, "_strip_hostpci_for_convert", lambda *a: False
    )

    from app.services.network import ip_management_service, nat_service

    monkeypatch.setattr(ip_management_service, "release_ip", lambda s, v: None)
    monkeypatch.setattr(
        nat_service, "remove_nat_rules_for_vmid", lambda s, v: None
    )

    result = template_service.run_convert_task(
        uuid.uuid4(),
        {
            "template_id": str(template_id),
            "pve_vmid": 402,
            "resource_type": "qemu",
            "node": "pve1",
        },
    )

    assert template.status == VMTemplateStatus.ready
    assert t("template.cloudInitResetFailed") in (template.error_message or "")
    assert t("template.hostpciStripFailed") in (template.error_message or "")
    assert t("template.cloudInitResetFailed") in result["warning"]
    assert t("template.hostpciStripFailed") in result["warning"]


def test_run_convert_task_nat_failure_keeps_ip_and_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-318／M-319：撤 NAT 失敗時任務失敗、IP 不釋放、Resource 不刪，
    範本標 failed 讓擁有者重試；NAT 一定在 release_ip 之前。"""
    template_id = uuid.uuid4()
    template = SimpleNamespace(
        status=VMTemplateStatus.creating, error_message=None, owner_id=None
    )
    resource = SimpleNamespace(vmid=403)
    fake_session = FakeSession(
        {(VMTemplate, template_id): template, (Resource, 403): resource}
    )
    _convert_task_stubs(monkeypatch, fake_session)

    from app.services.network import ip_management_service, nat_service

    released: list[int] = []
    monkeypatch.setattr(
        ip_management_service,
        "release_ip",
        lambda s, v: released.append(v),
    )

    def nat_boom(session: Any, vmid: int) -> None:
        raise RuntimeError("gateway unreachable")

    monkeypatch.setattr(nat_service, "remove_nat_rules_for_vmid", nat_boom)
    failed: list[tuple] = []
    monkeypatch.setattr(
        template_service,
        "_set_template_error",
        lambda tid, error, **kw: failed.append((tid, error, kw)),
    )

    with pytest.raises(RuntimeError, match="gateway unreachable"):
        template_service.run_convert_task(
            uuid.uuid4(),
            {
                "template_id": str(template_id),
                "pve_vmid": 403,
                "resource_type": "qemu",
                "node": "pve1",
            },
        )

    assert released == []
    assert fake_session.deleted == []
    assert failed and failed[0][0] == template_id
    assert failed[0][2].get("status") == VMTemplateStatus.failed


# ---------------------------------------------------------------------------
# execute_provision（lxc_clone）：使用者自訂密碼必須於啟動後套用；
# Course Lab（apply_login_password=False）沿用範本內建帳密
# ---------------------------------------------------------------------------


def _lxc_clone_plan(**overrides: Any) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "vmid": 300,
        "target_node": "pve1",
        "resource_type": "lxc",
        "hostname": "quick-01",
        "lxc_clone": True,
        "template_id": 9000,
        "template_node": "pve1",
        "target_storage": "local-lvm",
        "cores": 2,
        "memory": 2048,
        "password": "MyCustomPw1",
        "ssh_public_key": "ssh-ed25519 AAAA platform",
        "start_immediately": True,
        "allocated_ip": "10.0.0.60",
        "net_cfg": {
            "bridge_name": "vmbr1",
            "prefix_len": 24,
            "gateway": "10.0.0.1",
        },
    }
    plan.update(overrides)
    return plan


@pytest.fixture()
def _patched_lxc_clone_provision(
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    from app.services.proxmox import provisioning_service

    calls: dict[str, Any] = {
        "set_password": [],
        "set_password_hashed": [],
        "inject_key": [],
        "control": [],
    }

    def _fake_set_password(
        node: str, vmid: int, password: str, *, hashed: bool = False
    ) -> bool:
        calls["set_password"].append((node, vmid, password))
        calls["set_password_hashed"].append(hashed)
        return True

    monkeypatch.setattr(
        provisioning_service,
        "get_proxmox_settings_for_node",
        lambda node: SimpleNamespace(pool_name="skylab"),
    )
    monkeypatch.setattr(
        clone_service, "clone_with_fallback", lambda **kw: "linked"
    )
    monkeypatch.setattr(clone_service, "_set_lxc_root_password", _fake_set_password)
    monkeypatch.setattr(
        clone_service,
        "inject_lxc_platform_key",
        lambda node, vmid, public_key: calls["inject_key"].append(
            (node, vmid, public_key)
        )
        or True,
    )
    monkeypatch.setattr(
        provisioning_service.proxmox_service,
        "update_config",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        provisioning_service.proxmox_service,
        "control",
        lambda *a: calls["control"].append(a),
    )
    monkeypatch.setattr(
        provisioning_service.firewall_service,
        "setup_default_rules",
        lambda *a, **kw: None,
    )
    return calls


def test_execute_provision_lxc_clone_applies_custom_password(
    _patched_lxc_clone_provision: dict[str, Any],
) -> None:
    from app.services.proxmox import provisioning_service

    plan = _lxc_clone_plan()
    vmid, node = provisioning_service.execute_provision(plan)

    assert (vmid, node) == (300, "pve1")
    assert _patched_lxc_clone_provision["set_password"] == [
        ("pve1", 300, "MyCustomPw1")
    ]
    assert plan["login_password_applied"] is True
    assert provisioning_service.applied_login_password_encrypted(plan)
    assert _patched_lxc_clone_provision["inject_key"] == [
        ("pve1", 300, "ssh-ed25519 AAAA platform")
    ]


def test_execute_provision_lxc_clone_writes_a_custom_password_as_a_hash(
    _patched_lxc_clone_provision: dict[str, Any],
) -> None:
    """申請人自訂的密碼在 plan 裡只有雜湊：原樣寫進容器，建完也不留可還原的副本。"""
    from app.services.proxmox import provisioning_service
    from app.utils.login_password import hash_login_password

    crypt_hash = hash_login_password("Typed12345")
    plan = _lxc_clone_plan(
        password=None, password_hash=crypt_hash, password_custom=True
    )
    provisioning_service.execute_provision(plan)

    assert _patched_lxc_clone_provision["set_password"] == [
        ("pve1", 300, crypt_hash)
    ]
    assert _patched_lxc_clone_provision["set_password_hashed"] == [True]
    assert plan["login_password_applied"] is True
    assert provisioning_service.applied_login_password_encrypted(plan) is None
    assert provisioning_service.applied_login_password_hash(plan) == crypt_hash


def test_execute_provision_lxc_clone_no_start_keeps_custom_hash_pending(
    _patched_lxc_clone_provision: dict[str, Any],
) -> None:
    from app.services.proxmox import provisioning_service
    from app.utils.login_password import hash_login_password

    crypt_hash = hash_login_password("Typed12345")
    plan = _lxc_clone_plan(
        password=None,
        password_hash=crypt_hash,
        password_custom=True,
        start_immediately=False,
    )
    provisioning_service.execute_provision(plan)

    assert _patched_lxc_clone_provision["set_password"] == []
    assert provisioning_service.applied_login_password_hash(plan) is None
    assert provisioning_service.pending_login_password_hash(plan) == crypt_hash
    assert provisioning_service.pending_login_password_encrypted(plan) is None


def test_execute_provision_lxc_clone_course_keeps_template_credentials(
    _patched_lxc_clone_provision: dict[str, Any],
) -> None:
    from app.services.proxmox import provisioning_service

    # Course Lab：申請單不帶密碼（None），沿用範本內烘焙的憑證
    plan = _lxc_clone_plan(password=None)
    provisioning_service.execute_provision(plan)

    assert _patched_lxc_clone_provision["set_password"] == []
    assert plan["login_password_applied"] is False
    assert provisioning_service.applied_login_password_encrypted(plan) is None
    assert _patched_lxc_clone_provision["inject_key"] == [
        ("pve1", 300, "ssh-ed25519 AAAA platform")
    ]


def test_execute_provision_lxc_clone_no_start_skips_password(
    _patched_lxc_clone_provision: dict[str, Any],
) -> None:
    from app.services.proxmox import provisioning_service

    plan = _lxc_clone_plan(start_immediately=False)
    provisioning_service.execute_provision(plan)

    # 未啟動無法 pct exec，不得誤呼叫（憑證沿用範本，僅記 warning）
    assert _patched_lxc_clone_provision["set_password"] == []
    assert _patched_lxc_clone_provision["inject_key"] == []
    assert _patched_lxc_clone_provision["control"] == []
    # 沒套用就不能存進憑證卡片，否則會顯示一組登不進去的密碼
    assert plan["login_password_applied"] is False
    assert provisioning_service.applied_login_password_encrypted(plan) is None
