"""app/services/template/clone_service.py 剩餘分支的單元測試（in-memory SQLite，mock PVE／網路）。"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import BadRequestError, NotFoundError
from app.models import TaskRecord, User, VMTemplate, VMTemplateStatus
from app.services.proxmox import provisioning_service
from app.services.template import clone_service as cs

TEMPLATE_VMID = 800
NEW_VMID = 4321
# run_clone_task 執行時會確認擁有者帳號還在；eng fixture 預先建好這個帳號
OWNER_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
NET_CFG = {"prefix_len": 24, "gateway": "10.0.0.1", "dns_servers": "1.1.1.1"}


def _raise(exc: Exception):
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise exc

    return _boom


@pytest.fixture()
def eng(monkeypatch: pytest.MonkeyPatch) -> Engine:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            User(
                id=OWNER_ID,
                email="owner@example.com",
                hashed_password="x",
            )
        )
        session.commit()
    monkeypatch.setattr(cs, "engine", engine)
    monkeypatch.setattr(cs, "report_progress", lambda *a: None)
    return engine


def _template(engine: Engine, **overrides: Any) -> VMTemplate:
    values: dict[str, Any] = {
        "pve_vmid": TEMPLATE_VMID,
        "name": "ubuntu-lab",
        "node": "pve1",
        "resource_type": "qemu",
        "status": VMTemplateStatus.ready,
        "default_cores": 2,
        "default_memory": 2048,
        "default_disk": 20,
    }
    values.update(overrides)
    with Session(engine) as session:
        template = VMTemplate(**values)
        session.add(template)
        session.commit()
        session.refresh(template)
        return template


# ---------------------------------------------------------------------------
# clone_with_fallback／重配置／LXC 輔助
# ---------------------------------------------------------------------------


def test_clone_with_fallback_tolerates_cleanup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def clone_vm(node: str, vmid: int, *, full: int, **kw: Any) -> None:
        calls.append(full)
        if full == 0:
            raise RuntimeError("linked clone unsupported on this storage")

    monkeypatch.setattr(
        cs, "get_proxmox_settings_for_node", lambda node: SimpleNamespace(pool_name="p")
    )
    monkeypatch.setattr(cs.proxmox_ops, "clone_vm", clone_vm)
    monkeypatch.setattr(
        cs.proxmox_ops, "find_resource", lambda vmid: {"vmid": vmid, "template": 1}
    )
    monkeypatch.setattr(
        provisioning_service,
        "cleanup_provisioned_resource",
        _raise(RuntimeError("cleanup failed")),
    )
    mode = cs.clone_with_fallback(
        node="pve1",
        template_vmid=TEMPLATE_VMID,
        new_vmid=NEW_VMID,
        hostname="h",
        resource_type="qemu",
    )
    assert mode == "full"
    assert calls == [0, 1]


def test_reconfigure_qemu_sets_dns_and_grows_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[dict[str, Any]] = []
    grows: list[dict[str, Any]] = []
    monkeypatch.setattr(cs.nic_config, "qemu_net0", lambda cfg: "virtio,bridge=vmbr0")
    monkeypatch.setattr(
        cs.proxmox_ops,
        "update_config",
        lambda node, vmid, rtype, **kw: updates.append(kw),
    )
    monkeypatch.setattr(cs, "_grow_qemu_boot_disk", lambda **kw: grows.append(kw))
    cs._reconfigure_qemu(
        node="pve1",
        vmid=NEW_VMID,
        hostname="h",
        cores=None,
        memory=None,
        disk=40,
        public_key="ssh-ed25519 AAAA",
        login_password=None,
        net_cfg=NET_CFG,
        allocated_ip="10.0.0.5",
    )
    assert updates[0]["nameserver"] == "1.1.1.1"
    assert "cipassword" not in updates[0]
    assert "cores" not in updates[0]
    assert "sockets" not in updates[0]
    assert grows == [{"node": "pve1", "vmid": NEW_VMID, "disk_gb": 40}]


def test_reconfigure_qemu_writes_sockets_one_for_total_cores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # M-538：cores 是總 vCPU 數，PVE 的 cores 是每個 socket 的核心數；
    # 範本 sockets=2 時只寫 cores=8 會變成 16 個 vCPU
    updates: list[dict[str, Any]] = []
    monkeypatch.setattr(cs.nic_config, "qemu_net0", lambda cfg: "virtio,bridge=vmbr0")
    monkeypatch.setattr(
        cs.proxmox_ops,
        "update_config",
        lambda node, vmid, rtype, **kw: updates.append(kw),
    )
    cs._reconfigure_qemu(
        node="pve1",
        vmid=NEW_VMID,
        hostname="h",
        cores=8,
        memory=None,
        disk=None,
        public_key="ssh-ed25519 AAAA",
        login_password=None,
        net_cfg=NET_CFG,
        allocated_ip="10.0.0.5",
    )
    assert updates[0]["cores"] == 8
    assert updates[0]["sockets"] == 1


@pytest.mark.parametrize(
    ("balloon", "memory", "expected_balloon"),
    [
        # L-1377：範本 balloon 高於新的 memory 時一併降下來，PVE 才不會整筆拒絕
        ("4096", 2048, 2048),
        (8192, 2048, 2048),
        # balloon 不高於新的 memory 時不動它
        ("1024", 2048, None),
        (2048, 2048, None),
        # 沒設 balloon 時不寫這個鍵
        (None, 2048, None),
        # 讀不到數值時不猜
        ("not-a-number", 2048, None),
    ],
)
def test_reconfigure_qemu_clamps_balloon_above_new_memory(
    monkeypatch: pytest.MonkeyPatch,
    balloon: Any,
    memory: int,
    expected_balloon: int | None,
) -> None:
    updates: list[dict[str, Any]] = []
    monkeypatch.setattr(cs.nic_config, "qemu_net0", lambda cfg: "virtio,bridge=vmbr0")
    monkeypatch.setattr(
        cs.proxmox_ops,
        "get_config",
        lambda node, vmid, rtype: {"balloon": balloon} if balloon is not None else {},
    )
    monkeypatch.setattr(
        cs.proxmox_ops,
        "update_config",
        lambda node, vmid, rtype, **kw: updates.append(kw),
    )
    cs._reconfigure_qemu(
        node="pve1",
        vmid=NEW_VMID,
        hostname="h",
        cores=None,
        memory=memory,
        disk=None,
        public_key="ssh-ed25519 AAAA",
        login_password=None,
        net_cfg=NET_CFG,
        allocated_ip="10.0.0.5",
    )
    assert updates[0]["memory"] == memory
    if expected_balloon is None:
        assert "balloon" not in updates[0]
    else:
        assert updates[0]["balloon"] == expected_balloon


def test_grow_qemu_boot_disk_without_boot_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cs.proxmox_ops, "get_config", lambda *a: {"net0": "virtio"})
    monkeypatch.setattr(
        cs.proxmox_ops, "resize_disk", _raise(AssertionError("must not resize"))
    )
    cs._grow_qemu_boot_disk(node="pve1", vmid=NEW_VMID, disk_gb=40)


def test_reconfigure_lxc(monkeypatch: pytest.MonkeyPatch) -> None:
    updates: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        cs.nic_config, "lxc_net0", lambda cfg, ip: f"name=eth0,ip={ip}/24"
    )
    monkeypatch.setattr(
        cs.proxmox_ops,
        "update_config",
        lambda node, vmid, rtype, **kw: updates.append((rtype, kw)),
    )
    cs._reconfigure_lxc(
        node="pve1",
        vmid=NEW_VMID,
        hostname="ct",
        cores=2,
        memory=1024,
        net_cfg=NET_CFG,
        allocated_ip="10.0.0.6",
    )
    cs._reconfigure_lxc(
        node="pve1",
        vmid=NEW_VMID,
        hostname="ct",
        cores=None,
        memory=None,
        net_cfg={},
        allocated_ip="10.0.0.6",
    )
    assert updates[0] == (
        "lxc",
        {
            "hostname": "ct",
            "net0": "name=eth0,ip=10.0.0.6/24",
            "cores": 2,
            "memory": 1024,
            "nameserver": "1.1.1.1",
        },
    )
    assert updates[1] == (
        "lxc",
        {"hostname": "ct", "net0": "name=eth0,ip=10.0.0.6/24"},
    )


def test_reconfigure_lxc_grows_rootfs_when_disk_larger_than_template(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # M-308：LXC 克隆出來的 rootfs 是範本大小，節點要大於範本時開機前要放大
    resizes: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        cs.nic_config, "lxc_net0", lambda cfg, ip: f"name=eth0,ip={ip}/24"
    )
    monkeypatch.setattr(cs.proxmox_ops, "update_config", lambda *a, **kw: None)
    monkeypatch.setattr(
        cs.proxmox_ops,
        "get_config",
        lambda node, vmid, rtype: {"rootfs": "local-lvm:vm-4321-disk-0,size=8G"},
    )
    monkeypatch.setattr(
        cs.proxmox_ops,
        "resize_disk",
        lambda node, vmid, rtype, key, size: resizes.append((node, vmid, rtype, key, size)),
    )
    cs._reconfigure_lxc(
        node="pve1",
        vmid=NEW_VMID,
        hostname="ct",
        cores=None,
        memory=None,
        disk=30,
        net_cfg={},
        allocated_ip="10.0.0.6",
    )
    assert resizes == [("pve1", NEW_VMID, "lxc", "rootfs", "30G")]


def test_reconfigure_lxc_does_not_shrink_rootfs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # M-308：要求的磁碟不大於現況時不動 rootfs（PVE 也不接受縮小）
    monkeypatch.setattr(
        cs.nic_config, "lxc_net0", lambda cfg, ip: f"name=eth0,ip={ip}/24"
    )
    monkeypatch.setattr(cs.proxmox_ops, "update_config", lambda *a, **kw: None)
    monkeypatch.setattr(
        cs.proxmox_ops,
        "get_config",
        lambda node, vmid, rtype: {"rootfs": "local-lvm:vm-4321-disk-0,size=30G"},
    )
    monkeypatch.setattr(
        cs.proxmox_ops, "resize_disk", _raise(AssertionError("must not resize"))
    )
    cs._reconfigure_lxc(
        node="pve1",
        vmid=NEW_VMID,
        hostname="ct",
        cores=None,
        memory=None,
        disk=8,
        net_cfg={},
        allocated_ip="10.0.0.6",
    )
    cs._reconfigure_lxc(
        node="pve1",
        vmid=NEW_VMID,
        hostname="ct",
        cores=None,
        memory=None,
        net_cfg={},
        allocated_ip="10.0.0.6",
    )


def test_inject_lxc_platform_key_blank_key() -> None:
    assert cs._inject_lxc_platform_key("pve1", NEW_VMID, "   ") is False


def test_exec_lxc_with_retry_logs_string_vmid(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # L-645：vmid 常是字串，日誌用 %d 會格式化失敗、整則 warning 遺失
    from app.infrastructure.proxmox import guest

    monkeypatch.setattr(cs.time, "sleep", lambda s: None)
    monkeypatch.setattr(guest, "exec_lxc", lambda *a, **kw: (1, "", "boom"))
    with caplog.at_level("WARNING", logger=cs.__name__):
        assert (
            cs._exec_lxc_with_retry(
                "pve1", "4321", "true", what="set root password"  # type: ignore[arg-type]
            )
            is False
        )
    assert "Failed to set root password for CT 4321: boom" in caplog.text


def test_lxc_platform_key_script_guards_trailing_newline_and_exit_code() -> None:
    # M-305／L-646：附加前要補檔尾換行；寫入失敗不能被後面的 chmod 蓋過去
    script = cs._lxc_platform_key_script(
        "ssh-ed25519 AAAA platform", login_script="true"
    )
    assert 'tail -c 1 /root/.ssh/authorized_keys' in script
    assert "} && chmod 600 /root/.ssh/authorized_keys" in script
    assert "; chmod" not in script
    assert script.index("grep -qxF") < script.index("chmod 600")


_SH = shutil.which("sh")
needs_sh = pytest.mark.skipif(_SH is None, reason="needs a POSIX sh")


def _run_key_script(home: Path, existing: str | None) -> subprocess.CompletedProcess[str]:
    ssh_dir = home / ".ssh"
    if existing is not None:
        ssh_dir.mkdir(parents=True)
        (ssh_dir / "authorized_keys").write_bytes(existing.encode())
    script = cs._lxc_platform_key_script(
        "ssh-ed25519 BBBB platform", home=home.as_posix(), login_script="true"
    )
    return subprocess.run(
        [_SH or "sh", "-c", script], capture_output=True, text=True
    )


@needs_sh
def test_lxc_platform_key_script_separates_key_after_missing_newline(
    tmp_path: Path,
) -> None:
    # M-305：原檔檔尾沒有換行時，新公鑰必須落在自己的行上
    result = _run_key_script(tmp_path, "ssh-ed25519 AAAA teacher@pc")
    assert result.returncode == 0, result.stderr
    lines = (tmp_path / ".ssh" / "authorized_keys").read_text().splitlines()
    assert lines == ["ssh-ed25519 AAAA teacher@pc", "ssh-ed25519 BBBB platform"]


@needs_sh
def test_lxc_platform_key_script_keeps_single_trailing_newline(tmp_path: Path) -> None:
    result = _run_key_script(tmp_path, "ssh-ed25519 AAAA teacher@pc\n")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".ssh" / "authorized_keys").read_bytes() == (
        b"ssh-ed25519 AAAA teacher@pc\nssh-ed25519 BBBB platform\n"
    )


@needs_sh
def test_lxc_platform_key_script_does_not_duplicate_existing_key(
    tmp_path: Path,
) -> None:
    result = _run_key_script(tmp_path, "ssh-ed25519 BBBB platform\n")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".ssh" / "authorized_keys").read_bytes() == (
        b"ssh-ed25519 BBBB platform\n"
    )


@pytest.mark.skipif(
    sys.platform == "win32", reason="NTFS 不依 Unix 權限位元擋寫入"
)
@needs_sh
def test_lxc_platform_key_script_fails_when_append_is_not_writable(
    tmp_path: Path,
) -> None:
    # L-646：檔案存在但唯讀時，printf 失敗必須讓整支腳本失敗，
    # 而不是由後面的 chmod 成功把結束碼蓋掉
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir(parents=True)
    auth_keys = ssh_dir / "authorized_keys"
    auth_keys.write_bytes(b"ssh-ed25519 AAAA teacher@pc\n")
    auth_keys.chmod(0o444)
    try:
        script = cs._lxc_platform_key_script(
            "ssh-ed25519 BBBB platform",
            home=tmp_path.as_posix(),
            login_script="true",
        )
        result = subprocess.run(
            [_SH or "sh", "-c", script], capture_output=True, text=True
        )
        assert result.returncode != 0
        assert auth_keys.read_bytes() == b"ssh-ed25519 AAAA teacher@pc\n"
        assert auth_keys.stat().st_mode & 0o777 == 0o444
    finally:
        auth_keys.chmod(0o644)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, None), ("", None), ("2026-12-31", date(2026, 12, 31)), ("nope", None)],
)
def test_parse_expiry(raw: Any, expected: date | None) -> None:
    assert cs._parse_expiry(raw) == expected


# ---------------------------------------------------------------------------
# run_clone_task
# ---------------------------------------------------------------------------


@contextmanager
def _no_lock():
    yield


@pytest.fixture()
def stubs(eng: Engine, monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    calls: dict[str, list] = {
        "control": [],
        "update_config": [],
        "reconfigure_qemu": [],
        "reconfigure_lxc": [],
        "set_password": [],
        "inject_key": [],
        "schedule": [],
        "create_resource": [],
        "link_ip": [],
        "release_ip": [],
        "delete_rule": [],
        "cleanup": [],
        "scrub": [],
        "get_config": [],
    }
    monkeypatch.setattr(cs.proxmox_ops, "vmid_allocation_lock", _no_lock)
    # run_clone_task 建機前會複查配額，這裡的測試不驗配額，stub 掉避免打真 PVE
    monkeypatch.setattr(cs.quota_service, "check_quota", lambda *a, **kw: None)

    def get_config(node: str, vmid: int, rtype: str) -> dict[str, Any]:
        calls["get_config"].append((node, vmid, rtype))
        return {"machine": "pc-q35-9.0+pve1"}

    monkeypatch.setattr(cs.proxmox_ops, "get_config", get_config)
    monkeypatch.setattr(
        provisioning_service, "allocate_free_vmid", lambda session: NEW_VMID
    )
    monkeypatch.setattr(
        provisioning_service,
        "_build_gpu_hostpci",
        lambda mapping, profile, node=None, **_kw: f"mapping={mapping},mdev={profile}",
    )
    monkeypatch.setattr(
        provisioning_service,
        "cleanup_failed_resource",
        lambda _node, vmid, _rtype: calls["cleanup"].append(vmid) or True,
    )
    ip = cs.ip_management_service
    monkeypatch.setattr(ip, "get_network_config_for_vm", lambda session: NET_CFG)
    monkeypatch.setattr(
        ip,
        "allocate_ip",
        lambda session, vmid, purpose, reservation_key=None: "10.0.0.9",
    )
    monkeypatch.setattr(
        ip,
        "link_ip_to_resource",
        lambda session, vmid, reservation_key=None: calls["link_ip"].append(vmid),
    )
    monkeypatch.setattr(
        ip,
        "release_ip",
        lambda session, vmid, **kw: calls["release_ip"].append((vmid, kw)),
    )
    monkeypatch.setattr(cs, "clone_with_fallback", lambda **kw: "linked")
    monkeypatch.setattr(
        cs, "generate_ed25519_keypair", lambda: ("PRIVATE-PEM", "ssh-ed25519 AAAA")
    )
    monkeypatch.setattr(cs, "encrypt_value", lambda value: f"enc:{value}")
    monkeypatch.setattr(cs, "decrypt_value", lambda value: value.removeprefix("enc:"))
    monkeypatch.setattr(cs, "hash_login_password", lambda value: f"$6$hash-{value}")
    monkeypatch.setattr(cs, "generate_login_password", lambda: "Random123")
    monkeypatch.setattr(
        cs, "_reconfigure_qemu", lambda **kw: calls["reconfigure_qemu"].append(kw)
    )
    monkeypatch.setattr(
        cs, "_reconfigure_lxc", lambda **kw: calls["reconfigure_lxc"].append(kw)
    )
    monkeypatch.setattr(
        cs.proxmox_ops,
        "update_config",
        lambda node, vmid, rtype, **kw: calls["update_config"].append(kw),
    )
    monkeypatch.setattr(
        cs.proxmox_ops,
        "control",
        lambda node, vmid, rtype, action: calls["control"].append((rtype, action)),
    )
    monkeypatch.setattr(
        cs.firewall_service,
        "setup_default_rules",
        lambda node, vmid, rtype, *, applies_cloud_init: None,
    )
    monkeypatch.setattr(
        cs.firewall_service,
        "get_vm_firewall_rules",
        lambda node, vmid, rtype: [],
    )
    monkeypatch.setattr(
        cs.firewall_service,
        "delete_rule_by_pos",
        lambda node, vmid, rtype, pos: calls["delete_rule"].append(pos),
    )
    monkeypatch.setattr(
        cs.guest_ssh_login,
        "schedule_after_start",
        lambda node, vmid, rtype: calls["schedule"].append(vmid),
    )

    def set_password(node: str, vmid: int, pw: str, *, hashed: bool = False) -> bool:
        calls["set_password"].append((pw, hashed))
        return True

    monkeypatch.setattr(cs, "_set_lxc_root_password", set_password)
    monkeypatch.setattr(
        cs,
        "_inject_lxc_platform_key",
        lambda node, vmid, key: calls["inject_key"].append(key) or True,
    )
    monkeypatch.setattr(cs, "get_connection_id_for_node", lambda node: 3)
    monkeypatch.setattr(
        cs.resource_repo,
        "create_resource",
        lambda **kw: calls["create_resource"].append(kw),
    )
    return calls


def _payload(template: VMTemplate, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "template_id": str(template.id),
        "user_id": str(OWNER_ID),
        "hostname": "lab-01",
    }
    payload.update(overrides)
    return payload


def test_run_clone_task_template_missing(eng: Engine) -> None:
    with pytest.raises(NotFoundError):
        cs.run_clone_task(
            uuid.uuid4(),
            {
                "template_id": str(uuid.uuid4()),
                "user_id": str(uuid.uuid4()),
                "hostname": "x",
            },
        )


def _set_owner(eng: Engine, **changes: Any) -> None:
    with Session(eng) as session:
        owner = session.get(User, OWNER_ID)
        assert owner is not None
        for field, value in changes.items():
            setattr(owner, field, value)
        session.add(owner)
        session.commit()


def test_run_clone_task_rejects_inactive_owner(
    eng: Engine, stubs: dict[str, list]
) -> None:
    # L-1378：入列後帳號被停用時，克隆不能替他建機器
    template = _template(eng)
    _set_owner(eng, is_active=False)
    with pytest.raises(NotFoundError):
        cs.run_clone_task(uuid.uuid4(), _payload(template))
    assert stubs["reconfigure_qemu"] == []
    assert stubs["create_resource"] == []


def test_run_clone_task_rejects_deleted_owner(
    eng: Engine, stubs: dict[str, list]
) -> None:
    template = _template(eng)
    # 刪除帳號時 is_active 一定同時改成 False（資料表約束）
    _set_owner(
        eng,
        deleted_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
        is_active=False,
    )
    with pytest.raises(NotFoundError):
        cs.run_clone_task(uuid.uuid4(), _payload(template))
    assert stubs["create_resource"] == []


def test_run_clone_task_rechecks_owner_before_writing_resource(
    eng: Engine, stubs: dict[str, list], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 建機期間帳號被停用時，寫入 Resource 前的第二次檢查要擋下並回滾
    template = _template(eng)

    def deactivate_during_reconfigure(**kw: Any) -> None:
        _set_owner(eng, is_active=False)

    monkeypatch.setattr(cs, "_reconfigure_qemu", deactivate_during_reconfigure)
    with pytest.raises(NotFoundError):
        cs.run_clone_task(uuid.uuid4(), _payload(template))
    assert stubs["create_resource"] == []


def test_run_clone_task_allows_unregistered_owner(
    eng: Engine, stubs: dict[str, list]
) -> None:
    # 老師先把還沒註冊的學生加進班級名單時，平台留下的待註冊帳號
    # is_active 是 False，但機器照常建好等學生註冊後接手
    template = _template(eng)
    _set_owner(
        eng, is_active=False, registration_status="pending_email", deleted_at=None
    )
    result = cs.run_clone_task(uuid.uuid4(), _payload(template))
    assert result["vmid"] == NEW_VMID
    assert len(stubs["create_resource"]) == 1


def test_run_clone_task_rejects_inactive_approved_owner(
    eng: Engine, stubs: dict[str, list]
) -> None:
    # 停用的正式帳號不是待註冊例外，克隆仍要擋下
    template = _template(eng)
    _set_owner(eng, is_active=False, registration_status="approved")
    with pytest.raises(NotFoundError):
        cs.run_clone_task(uuid.uuid4(), _payload(template))
    assert stubs["reconfigure_qemu"] == []
    assert stubs["create_resource"] == []


def test_run_clone_task_rejects_deleted_unregistered_owner(
    eng: Engine, stubs: dict[str, list]
) -> None:
    # 待註冊狀態的帳號一旦被刪除就不再是例外
    template = _template(eng)
    _set_owner(
        eng,
        is_active=False,
        registration_status="pending_email",
        deleted_at=datetime(2026, 12, 31, tzinfo=timezone.utc),
    )
    with pytest.raises(NotFoundError):
        cs.run_clone_task(uuid.uuid4(), _payload(template))
    assert stubs["create_resource"] == []


@pytest.mark.parametrize(
    ("changes", "raises"),
    [
        ({}, False),
        ({"is_active": False}, True),
        (
            {
                "deleted_at": datetime(2026, 12, 31, tzinfo=timezone.utc),
                "is_active": False,
            },
            True,
        ),
        # 待註冊帳號停用中但還沒被刪除，放行
        ({"is_active": False, "registration_status": "pending_email"}, False),
        # 待註冊狀態的帳號被刪除後不再放行
        (
            {
                "is_active": False,
                "registration_status": "pending_email",
                "deleted_at": datetime(2026, 12, 31, tzinfo=timezone.utc),
            },
            True,
        ),
    ],
)
def test_ensure_clone_owner_active(
    eng: Engine, changes: dict[str, Any], raises: bool
) -> None:
    if changes:
        _set_owner(eng, **changes)
    with Session(eng) as session:
        if raises:
            with pytest.raises(NotFoundError):
                cs._ensure_clone_owner_active(session, OWNER_ID)
        else:
            cs._ensure_clone_owner_active(session, OWNER_ID)


def test_ensure_clone_owner_active_rejects_missing_owner(eng: Engine) -> None:
    with Session(eng) as session:
        with pytest.raises(NotFoundError):
            cs._ensure_clone_owner_active(session, uuid.uuid4())


def test_run_clone_task_qemu_custom_hash_with_gpu(
    eng: Engine, stubs: dict[str, list], monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(eng)
    scrubbed: list[uuid.UUID] = []
    monkeypatch.setattr(cs, "_scrub_task_password", scrubbed.append)
    batch_id = uuid.uuid4()
    task_id = uuid.uuid4()

    result = cs.run_clone_task(
        task_id,
        _payload(
            template,
            login_password_hash="$6$abc$def",
            gpu_mapping_id="gpu-a",
            gpu_mdev_profile="nvidia-1",
            batch_job_id=str(batch_id),
            environment_type="課程",
            expiry_date="2026-12-31",
        ),
    )

    assert result == {
        "vmid": NEW_VMID,
        "clone_mode": "linked",
        "ip": "10.0.0.9",
        "hostname": "lab-01",
        "login_password_set": True,
    }
    reconfigure = stubs["reconfigure_qemu"][0]
    assert reconfigure["login_password"] == "$6$abc$def"
    assert (reconfigure["cores"], reconfigure["memory"], reconfigure["disk"]) == (
        2,
        2048,
        20,
    )
    # 克隆出來的機器是 q35 → 掛 GPU 時啟用 PCIe；機型讀的是新機器不是範本
    assert stubs["update_config"] == [
        {"hostpci0": "mapping=gpu-a,mdev=nvidia-1,pcie=1"}
    ]
    assert stubs["get_config"] == [("pve1", NEW_VMID, "qemu")]
    assert stubs["control"] == [("qemu", "start")]
    assert stubs["schedule"] == [NEW_VMID]
    created = stubs["create_resource"][0]
    assert created["login_password_hash"] == "$6$abc$def"
    assert created["login_password_encrypted"] is None
    assert created["login_password_pending_hash"] is None
    assert created["batch_job_id"] == batch_id
    assert created["environment_type"] == "課程"
    assert created["expiry_date"] == date(2026, 12, 31)
    assert created["connection_id"] == 3
    assert created["ssh_private_key_encrypted"] == "enc:PRIVATE-PEM"
    assert stubs["link_ip"] == [NEW_VMID]
    assert scrubbed == [task_id]


def test_run_clone_task_qemu_windows_plaintext_not_started(
    eng: Engine, stubs: dict[str, list], monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(eng)
    gpu_without_profile: list[Any] = []
    monkeypatch.setattr(
        provisioning_service,
        "_build_gpu_hostpci",
        lambda mapping, profile, node=None, **_kw: (
            gpu_without_profile.append(profile) or "m"
        ),
    )
    monkeypatch.setattr(cs, "_scrub_task_password", lambda task_id: None)

    result = cs.run_clone_task(
        uuid.uuid4(),
        _payload(
            template,
            login_password_enc="enc:Win-Pass1",
            start=False,
            cores=4,
            gpu_mapping_id="gpu-a",
        ),
    )

    assert result["login_password_set"] is True
    assert stubs["reconfigure_qemu"][0]["login_password"] == "Win-Pass1"
    assert stubs["reconfigure_qemu"][0]["cores"] == 4
    assert gpu_without_profile == [None]
    assert stubs["control"] == []
    created = stubs["create_resource"][0]
    assert created["login_password_hash"] == "$6$hash-Win-Pass1"
    assert created["environment_type"] == "範本 ubuntu-lab"


def test_run_clone_task_lxc_generated_password(
    eng: Engine, stubs: dict[str, list]
) -> None:
    template = _template(eng, resource_type="lxc")

    result = cs.run_clone_task(uuid.uuid4(), _payload(template))

    assert result["login_password_set"] is True
    assert stubs["reconfigure_lxc"][0]["hostname"] == "lab-01"
    assert stubs["control"] == [("lxc", "start")]
    assert stubs["set_password"] == [("Random123", False)]
    assert stubs["inject_key"] == ["ssh-ed25519 AAAA"]
    created = stubs["create_resource"][0]
    assert created["login_password_encrypted"] == "enc:Random123"
    assert created["login_password_pending_encrypted"] is None


def test_run_clone_task_lxc_not_started_keeps_password_pending(
    eng: Engine, stubs: dict[str, list]
) -> None:
    template = _template(eng, resource_type="lxc")

    result = cs.run_clone_task(uuid.uuid4(), _payload(template, start=False))

    assert result["login_password_set"] is False
    assert stubs["control"] == []
    assert stubs["set_password"] == []
    created = stubs["create_resource"][0]
    assert created["login_password_encrypted"] is None
    assert created["login_password_pending_encrypted"] == "enc:Random123"


def test_run_clone_task_rolls_back_after_partial_setup(
    eng: Engine, stubs: dict[str, list], monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(eng)

    def setup_default_rules(
        node: str, vmid: int, rtype: str, *, applies_cloud_init: bool | None
    ) -> None:
        raise RuntimeError("firewall api down")

    def delete_rule(node: str, vmid: int, rtype: str, pos: int) -> None:
        stubs["delete_rule"].append(pos)
        if pos == 2:
            raise RuntimeError("rule locked")

    monkeypatch.setattr(cs.firewall_service, "setup_default_rules", setup_default_rules)
    monkeypatch.setattr(
        cs.firewall_service,
        "get_vm_firewall_rules",
        lambda node, vmid, rtype: [{"pos": 1}, {"pos": 2}, {"comment": "no pos"}],
    )
    monkeypatch.setattr(cs.firewall_service, "delete_rule_by_pos", delete_rule)

    with pytest.raises(RuntimeError, match="firewall api down"):
        cs.run_clone_task(
            uuid.uuid4(), _payload(template, ip_reservation_key="class:1")
        )

    assert stubs["release_ip"] == [
        (NEW_VMID, {"restore_reservation": True, "reservation_key": "class:1"})
    ]
    assert stubs["delete_rule"] == [2, 1]
    assert stubs["cleanup"] == [NEW_VMID]
    assert stubs["create_resource"] == []


def test_run_clone_task_clone_and_cleanup_stay_leased(
    eng: Engine, stubs: dict[str, list], monkeypatch: pytest.MonkeyPatch
) -> None:
    template = _template(eng)
    owners: list[object] = []
    monkeypatch.setattr(
        cs,
        "clone_with_fallback",
        lambda **_kwargs: owners.append(cs.operation_lease_service.current_owner())
        or "linked",
    )

    def cleanup(_node: str, _vmid: int, _rtype: str) -> bool:
        owners.append(cs.operation_lease_service.current_owner())
        return True

    monkeypatch.setattr(provisioning_service, "cleanup_failed_resource", cleanup)
    monkeypatch.setattr(
        cs.firewall_service,
        "setup_default_rules",
        _raise(RuntimeError("firewall api down")),
    )

    with pytest.raises(RuntimeError, match="firewall api down"):
        cs.run_clone_task(uuid.uuid4(), _payload(template))

    assert len(owners) == 2
    assert all(owner is not None for owner in owners)


def test_run_clone_task_rollback_failures_are_logged(
    eng: Engine,
    stubs: dict[str, list],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 半成品已確認清除、但釋放 IP 失敗時要記 ERROR 並把 IP 留給對帳，
    # 不能只靠原例外往外拋就宣稱回滾失敗被記錄
    template = _template(eng)
    monkeypatch.setattr(
        cs.firewall_service,
        "setup_default_rules",
        _raise(RuntimeError("firewall api down")),
    )
    monkeypatch.setattr(
        provisioning_service, "undo_failed_creation", lambda *a, **kw: True
    )
    monkeypatch.setattr(
        cs.ip_management_service, "release_ip", _raise(RuntimeError("db gone"))
    )
    left_for_reconciliation: list[tuple[int, str]] = []
    monkeypatch.setattr(
        provisioning_service,
        "leave_ip_to_reconciliation",
        lambda vmid, node="": left_for_reconciliation.append((vmid, node)),
    )

    with caplog.at_level(logging.ERROR, logger=cs.__name__):
        with pytest.raises(RuntimeError, match="firewall api down"):
            cs.run_clone_task(uuid.uuid4(), _payload(template))

    assert "Failed to release the IP of VMID 4321" in caplog.text
    assert left_for_reconciliation == [(NEW_VMID, "pve1")]


def test_undo_failed_creation_logs_rollback_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # 半成品清理本身失敗時也要記 ERROR 並回 False，IP 才留得住等對帳
    monkeypatch.setattr(
        provisioning_service.operation_lease_service,
        "has_unresolved_tasks",
        lambda: False,
    )
    monkeypatch.setattr(
        provisioning_service,
        "_rollback_created_resource",
        _raise(RuntimeError("pve gone")),
    )

    with caplog.at_level(logging.ERROR, logger=provisioning_service.__name__):
        assert (
            provisioning_service.undo_failed_creation(
                "pve1", NEW_VMID, "qemu", name="lab-01", created=True
            )
            is False
        )

    assert "Failed to roll back qemu 4321" in caplog.text


def test_run_clone_task_releases_allocation_lock_before_clone_and_leases_first(
    eng: Engine, stubs: dict[str, list], monkeypatch: pytest.MonkeyPatch
) -> None:
    # M-306／M-539：配號鎖只保護配號、拿租約與配 IP，複製時已放開；
    # 租約要在 IP 配發提交前就取得，提交後被殺掉時對帳才找得到這筆。
    template = _template(eng)
    lock_held = {"value": False}

    @contextmanager
    def tracking_lock():
        lock_held["value"] = True
        try:
            yield
        finally:
            lock_held["value"] = False

    monkeypatch.setattr(cs.proxmox_ops, "vmid_allocation_lock", tracking_lock)
    seen: dict[str, Any] = {}

    def fake_clone_to_node(**kw: Any) -> tuple[str, str]:
        seen["lock_held"] = lock_held["value"]
        seen["lease_owner"] = cs.operation_lease_service.current_owner()
        return "linked", "pve1"

    monkeypatch.setattr(cs, "clone_to_node", fake_clone_to_node)

    def allocate_ip(session: Any, vmid: int, purpose: str, **kw: Any) -> str:
        seen["lease_at_allocate"] = cs.operation_lease_service.current_owner()
        return "10.0.0.9"

    monkeypatch.setattr(cs.ip_management_service, "allocate_ip", allocate_ip)

    cs.run_clone_task(uuid.uuid4(), _payload(template))

    assert seen["lock_held"] is False
    assert seen["lease_owner"] is not None
    assert seen["lease_at_allocate"] is not None


def test_run_clone_task_lxc_passes_disk_to_reconfigure(
    eng: Engine, stubs: dict[str, list]
) -> None:
    # M-308：run_clone_task 要把 disk 帶進 LXC 重配置
    template = _template(eng, resource_type="lxc")
    cs.run_clone_task(uuid.uuid4(), _payload(template, disk=30))
    assert stubs["reconfigure_lxc"][0]["disk"] == 30


def test_record_allocated_vmid_writes_task_payload(eng: Engine) -> None:
    # M-539：IP 提交後把配到的 VMID 寫進任務紀錄
    with Session(eng) as session:
        record = TaskRecord(
            task_type=cs.TASK_CLONE,
            user_id=uuid.uuid4(),
            payload={"hostname": "lab-01"},
        )
        session.add(record)
        session.commit()
        task_id = record.id

    cs._record_allocated_vmid(task_id, NEW_VMID, "pve1")
    cs._record_allocated_vmid(uuid.uuid4(), NEW_VMID, "pve1")  # 紀錄不存在直接略過

    with Session(eng) as session:
        payload = session.get(TaskRecord, task_id).payload
    assert payload == {
        "hostname": "lab-01",
        "allocated_vmid": NEW_VMID,
        "allocated_node": "pve1",
    }


def test_attach_gpu_under_allocation_lock_checks_before_writing(
    eng: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    # L-647：檢查名額與寫入 hostpci0 必須在同一把容量分配鎖內
    from app.services.proxmox import gpu_service
    from app.services.vm import pending_capacity

    events: list[str] = []
    monkeypatch.setattr(
        pending_capacity, "lock_allocation", lambda session: events.append("lock")
    )
    monkeypatch.setattr(
        provisioning_service,
        "build_gpu_hostpci_for_vm",
        lambda node, vmid, mapping, profile: events.append("build")
        or "mapping=gpu-a",
    )
    monkeypatch.setattr(
        cs.proxmox_ops,
        "update_config",
        lambda node, vmid, rtype, **kw: events.append("update"),
    )
    monkeypatch.setattr(
        gpu_service, "invalidate_caches", lambda: events.append("invalidate")
    )

    cs._attach_gpu_under_allocation_lock(
        node="pve1", vmid=NEW_VMID, gpu_mapping_id="gpu-a", gpu_mdev_profile=None
    )

    assert events == ["lock", "build", "update", "invalidate"]


def test_attach_gpu_under_allocation_lock_skips_write_when_check_fails(
    eng: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.vm import pending_capacity

    updates: list[Any] = []
    monkeypatch.setattr(pending_capacity, "lock_allocation", lambda session: None)
    monkeypatch.setattr(
        provisioning_service,
        "build_gpu_hostpci_for_vm",
        _raise(RuntimeError("no quota")),
    )
    monkeypatch.setattr(
        cs.proxmox_ops,
        "update_config",
        lambda node, vmid, rtype, **kw: updates.append(kw),
    )

    with pytest.raises(RuntimeError, match="no quota"):
        cs._attach_gpu_under_allocation_lock(
            node="pve1", vmid=NEW_VMID, gpu_mapping_id="gpu-a", gpu_mdev_profile=None
        )
    assert updates == []


def _gpu_detail(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "capacity_count": 1,
        "used_count": 0,
        "profiles": [],
        "mdev_status": "passthrough",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_ensure_gpu_slots_for_batch_rejects_count_above_free_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # L-647：入列前先確認名額夠開 count 台
    from app.services.proxmox import gpu_assignment_service, gpu_service

    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        lambda mapping_id, node=None: _gpu_detail(),
    )
    monkeypatch.setattr(
        gpu_assignment_service, "reserved_total", lambda *a, **kw: 0
    )
    monkeypatch.setattr(cs, "get_connection_id_for_node", lambda node: 3)
    with pytest.raises(BadRequestError, match="不足以一次開"):
        cs._ensure_gpu_slots_for_batch(
            mapping_id="gpu-a", node="pve1", count=2, mdev_profile=None
        )
    cs._ensure_gpu_slots_for_batch(
        mapping_id="gpu-a", node="pve1", count=1, mdev_profile=None
    )


def test_ensure_gpu_slots_for_batch_skips_mdev_mappings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # vGPU 卡的名額是 profile 層級的，入列前不以實體卡數判斷
    from app.services.proxmox import gpu_service

    monkeypatch.setattr(
        gpu_service,
        "get_gpu_mapping",
        _raise(AssertionError("must not read mapping for mdev")),
    )
    cs._ensure_gpu_slots_for_batch(
        mapping_id="gpu-a", node="pve1", count=3, mdev_profile="nvidia-1"
    )


# ---------------------------------------------------------------------------
# _scrub_task_password
# ---------------------------------------------------------------------------


def test_scrub_task_password_clears_secrets(eng: Engine) -> None:
    with Session(eng) as session:
        record = TaskRecord(
            task_type=cs.TASK_CLONE,
            user_id=uuid.uuid4(),
            payload={
                "hostname": "lab-01",
                "login_password_enc": "enc:x",
                "login_password_hash": "$6$y",
            },
        )
        session.add(record)
        session.commit()
        task_id = record.id

    cs._scrub_task_password(task_id)
    cs._scrub_task_password(uuid.uuid4())  # 紀錄不存在直接略過

    with Session(eng) as session:
        payload = session.get(TaskRecord, task_id).payload
    assert payload == {
        "hostname": "lab-01",
        "login_password_enc": None,
        "login_password_hash": None,
    }


def test_scrub_task_password_failure_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cs, "Session", _raise(RuntimeError("db down")))
    cs._scrub_task_password(uuid.uuid4())
    assert "Failed to scrub login password" in caplog.text
