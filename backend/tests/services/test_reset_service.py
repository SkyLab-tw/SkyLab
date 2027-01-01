"""一鍵重置編排測試（mock PVE）。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError
from app.services.resource import reset_service

USER = SimpleNamespace(id=uuid.uuid4(), email="t@campus.edu")
INFO = {"node": "pve1", "type": "qemu"}


class _FakeSession:
    def add(self, obj) -> None:
        """測試替身：不需實作。"""

    def commit(self) -> None:
        """測試替身：不需實作。"""

    def rollback(self) -> None:
        """測試替身：不需實作。"""


class _FakeSessionCtx:
    def __init__(self, session) -> None:
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *exc) -> bool:
        return False


@pytest.fixture(autouse=True)
def no_audit(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(reset_service, "_audit_reset", lambda *a, **k: None)


@pytest.fixture()
def pve(monkeypatch: pytest.MonkeyPatch) -> dict:
    calls: dict = {
        "snapshots": [],
        "control": [],
        "rollback": [],
        "status": "running",
        "supported": True,
    }
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "has_snapshot_feature",
        lambda node, vmid, rtype: calls["supported"],
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "list_snapshots",
        lambda node, vmid, rtype: calls["snapshots"],
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "create_snapshot",
        lambda node, vmid, rtype, wait_timeout_seconds=None, **p: calls.setdefault(
            "created", []
        ).append(p.get("snapname")),
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": calls["status"]},
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action: calls["control"].append(action),
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "rollback_snapshot",
        lambda node, vmid, rtype, snapname: calls["rollback"].append(snapname),
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "find_resource",
        lambda vmid: {"vmid": vmid, "node": "pve1", "type": "qemu"},
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "get_config",
        lambda node, vmid, rtype, **_: {},
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "list_node_storages",
        lambda node: [],
    )
    monkeypatch.setattr(
        reset_service.audit_service, "log_action", lambda **kwargs: None
    )
    return calls


def test_start_reset_requires_init_snapshot(pve: dict) -> None:
    pve["snapshots"] = [{"name": "current"}]
    with pytest.raises(BadRequestError):
        reset_service.start_reset(
            _FakeSession(), vmid=101, resource_info=INFO, user=USER
        )


def test_run_reset_stops_rolls_back_and_restarts(pve: dict) -> None:
    pve["status"] = "running"
    reset_service._run_reset(101, "pve1", "qemu", USER.id)
    assert pve["control"] == ["stop", "start"]
    assert pve["rollback"] == [reset_service.INIT_SNAPSHOT_NAME]


def test_run_reset_lxc_syncs_platform_key_after_restart(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    sync_calls: list[tuple[str, int, str]] = []
    monkeypatch.setattr(
        reset_service,
        "_sync_lxc_platform_key_after_start",
        lambda node, vmid, rtype: sync_calls.append((node, vmid, rtype)),
    )

    reset_service._run_reset(102, "pve1", "lxc", USER.id)

    assert sync_calls == [("pve1", 102, "lxc")]
    assert pve["control"] == ["stop", "start"]


def test_run_reset_stopped_vm_stays_stopped(pve: dict) -> None:
    pve["status"] = "stopped"
    reset_service._run_reset(101, "pve1", "qemu", USER.id)
    assert pve["control"] == []
    assert pve["rollback"] == [reset_service.INIT_SNAPSHOT_NAME]


def test_create_init_snapshot_conflicts_when_exists(pve: dict) -> None:
    pve["snapshots"] = [{"name": reset_service.INIT_SNAPSHOT_NAME}]
    with pytest.raises(ConflictError):
        reset_service.create_init_snapshot(
            _FakeSession(), vmid=101, resource_info=INFO, user=USER
        )


def test_ensure_init_snapshot_swallow_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(reset_service.time, "sleep", sleeps.append)

    def _boom(vmid):
        raise RuntimeError("PVE down")

    monkeypatch.setattr(reset_service.proxmox_service, "find_resource", _boom)
    assert reset_service.ensure_init_snapshot(101) is False
    # 每次失敗（最後一次除外）都會等一段再重試
    assert len(sleeps) == reset_service.INIT_SNAPSHOT_ATTEMPTS - 1


def test_ensure_init_snapshot_retries_after_lock_timeout(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """qmstart 持鎖導致首次快照失敗時，重試後應成功。"""
    monkeypatch.setattr(reset_service.time, "sleep", lambda s: None)
    attempts: list[int] = []

    def _locked_then_ok(node, vmid, rtype, wait_timeout_seconds=None, **p):
        attempts.append(vmid)
        if len(attempts) == 1:
            raise RuntimeError("can't lock file - got timeout")

    monkeypatch.setattr(
        reset_service.proxmox_service, "create_snapshot", _locked_then_ok
    )
    assert reset_service.ensure_init_snapshot(101) is True
    assert len(attempts) == 2


# ---------------------------------------------------------------------------
# 機器當下不支援快照：重置與初始快照一律停用
# ---------------------------------------------------------------------------


def test_start_reset_rejected_when_snapshot_unsupported(pve: dict) -> None:
    """就算留有 skylab-init，也不讓重置入列。"""
    pve["supported"] = False
    pve["snapshots"] = [{"name": reset_service.INIT_SNAPSHOT_NAME}]
    with pytest.raises(ConflictError):
        reset_service.start_reset(
            _FakeSession(), vmid=101, resource_info=INFO, user=USER
        )


def test_create_init_snapshot_rejected_when_unsupported(pve: dict) -> None:
    pve["supported"] = False
    with pytest.raises(ConflictError):
        reset_service.create_init_snapshot(
            _FakeSession(), vmid=101, resource_info=INFO, user=USER
        )
    assert "created" not in pve


def test_ensure_init_snapshot_skips_without_retry_when_unsupported(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """storage 不支援快照時重試也沒用：直接放棄，不佔 provision 時間。"""
    sleeps: list[float] = []
    monkeypatch.setattr(reset_service.time, "sleep", sleeps.append)
    pve["supported"] = False

    assert reset_service.ensure_init_snapshot(101) is False
    assert sleeps == []
    assert "created" not in pve


# ---------------------------------------------------------------------------
# 重置後補回憑證與清除釘選的 host key
# ---------------------------------------------------------------------------


def test_run_reset_restores_credentials_before_start(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list = []
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action: events.append(("control", action)),
    )
    monkeypatch.setattr(
        reset_service,
        "_restore_recorded_credentials",
        lambda node, vmid, rtype, was_running: (
            events.append(("credentials", node, vmid, rtype, was_running)),
            "credential-warning",
        )[1],
    )
    monkeypatch.setattr(
        reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: events.append(("host_key", vmid)),
    )
    monkeypatch.setattr(
        reset_service,
        "_sync_lxc_platform_key_after_start",
        lambda node, vmid, rtype: events.append(("sync", node, vmid, rtype)),
    )

    warning = reset_service._run_reset(101, "pve1", "qemu", USER.id)

    assert warning == "credential-warning"
    assert events == [
        ("control", "stop"),
        ("credentials", "pve1", 101, "qemu", True),
        ("host_key", 101),
        ("control", "start"),
        ("sync", "pve1", 101, "qemu"),
    ]


def test_run_reset_stopped_vm_restores_credentials_without_starting(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    pve["status"] = "stopped"
    seen: list = []
    monkeypatch.setattr(
        reset_service,
        "_restore_recorded_credentials",
        lambda node, vmid, rtype, was_running: seen.append(
            ("credentials", vmid, rtype, was_running)
        ),
    )
    monkeypatch.setattr(
        reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: seen.append(("host_key", vmid)),
    )

    assert reset_service._run_reset(101, "pve1", "qemu", USER.id) is None
    assert seen == [("credentials", 101, "qemu", False), ("host_key", 101)]
    assert pve["control"] == []


def _fake_qemu_resource(**overrides):
    values = {
        "login_password_pending_encrypted": None,
        "login_password_pending_hash": None,
        "login_password_encrypted": None,
        "login_password_hash": None,
        "ssh_public_key": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_restore_qemu_recorded_credentials_writes_password_and_platform_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[dict] = []
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "get_config",
        lambda node, vmid, rtype: {
            "ostype": "l26",
            "sshkeys": quote("ssh-ed25519 AAAAOthers user", safe=""),
        },
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "update_config",
        lambda node, vmid, rtype, **params: updates.append(params),
    )
    resource = _fake_qemu_resource(
        login_password_hash="$6$salt$" + "a" * 86,
        ssh_public_key="ssh-ed25519 AAAAPUB platform",
    )

    assert (
        reset_service._restore_qemu_recorded_credentials("pve1", 101, resource) is None
    )
    assert updates == [
        {"cipassword": "$6$salt$" + "a" * 86},
        {
            "sshkeys": quote(
                "ssh-ed25519 AAAAOthers user\nssh-ed25519 AAAAPUB platform",
                safe="",
            )
        },
    ]


def test_restore_qemu_recorded_credentials_skips_duplicate_platform_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[dict] = []
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "get_config",
        lambda node, vmid, rtype: {
            "ostype": "l26",
            "sshkeys": quote("ssh-ed25519 AAAAPUB platform", safe=""),
        },
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "update_config",
        lambda node, vmid, rtype, **params: updates.append(params),
    )
    resource = _fake_qemu_resource(
        login_password_hash="$6$salt$" + "a" * 86,
        ssh_public_key="ssh-ed25519 AAAAPUB platform",
    )

    assert (
        reset_service._restore_qemu_recorded_credentials("pve1", 101, resource) is None
    )
    assert updates == [{"cipassword": "$6$salt$" + "a" * 86}]


def test_restore_qemu_recorded_credentials_windows_hash_only_warns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[dict] = []
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "get_config",
        lambda node, vmid, rtype: {"ostype": "w2k24"},
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "update_config",
        lambda node, vmid, rtype, **params: updates.append(params),
    )
    resource = _fake_qemu_resource(login_password_hash="$6$salt$" + "a" * 86)

    assert reset_service._restore_qemu_recorded_credentials("pve1", 101, resource) == t(
        "reset.credentials_not_restored"
    )
    # 雜湊寫不進 Windows 的 cipassword，不可把雜湊寫進去
    assert updates == []


def test_restore_qemu_recorded_credentials_no_recorded_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    def _get_config(*_args, **_kwargs):
        nonlocal called
        called = True
        return {}

    monkeypatch.setattr(reset_service.proxmox_service, "get_config", _get_config)

    assert (
        reset_service._restore_qemu_recorded_credentials(
            "pve1", 101, _fake_qemu_resource()
        )
        is None
    )
    assert called is False


def test_restore_recorded_credentials_dispatches_by_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    qemu_calls: list = []
    monkeypatch.setattr(
        reset_service,
        "_open_lease_session",
        lambda: _FakeSessionCtx(_FakeSession()),
    )
    monkeypatch.setattr(
        reset_service.resource_repo,
        "get_resource_by_vmid",
        lambda session, vmid: _fake_qemu_resource(),
    )
    monkeypatch.setattr(
        reset_service,
        "_restore_qemu_recorded_credentials",
        lambda node, vmid, resource: qemu_calls.append((node, vmid)) or "qemu-warning",
    )

    assert (
        reset_service._restore_recorded_credentials(
            "pve1", 101, "qemu", was_running=True
        )
        == "qemu-warning"
    )
    assert qemu_calls == [("pve1", 101)]
    # 執行中的 LXC 開機後由 _sync_lxc_platform_key_after_start 補
    assert (
        reset_service._restore_recorded_credentials(
            "pve1", 101, "lxc", was_running=True
        )
        is None
    )
    assert qemu_calls == [("pve1", 101)]


def test_restore_recorded_credentials_warns_when_database_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """讀不到資料庫記錄時要回傳警告，不可讓使用者以為憑證已恢復。"""
    monkeypatch.setattr(
        reset_service, "_open_lease_session", lambda: _FakeSessionCtx(_FakeSession())
    )

    def _boom(*_args, **_kwargs):
        raise RuntimeError("database down")

    monkeypatch.setattr(reset_service.resource_repo, "get_resource_by_vmid", _boom)
    assert (
        reset_service._restore_recorded_credentials(
            "pve1", 101, "qemu", was_running=True
        )
        is not None
    )
    assert (
        reset_service._restore_recorded_credentials(
            "pve1", 101, "lxc", was_running=False
        )
        is not None
    )


# ---------------------------------------------------------------------------
# 回滾失敗時把原本在跑的機器開回來
# ---------------------------------------------------------------------------


def test_run_reset_restarts_machine_when_rollback_fails(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _rollback(*_args, **_kwargs):
        raise RuntimeError("rollback failed")

    monkeypatch.setattr(reset_service.proxmox_service, "rollback_snapshot", _rollback)

    with pytest.raises(RuntimeError, match="rollback failed"):
        reset_service._run_reset(101, "pve1", "qemu", USER.id)
    assert pve["control"] == ["stop", "start"]


def test_run_reset_leaves_machine_stopped_when_rollback_times_out(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _rollback(*_args, **_kwargs):
        raise TimeoutError("wait timed out")

    monkeypatch.setattr(reset_service.proxmox_service, "rollback_snapshot", _rollback)

    with pytest.raises(TimeoutError, match="wait timed out"):
        reset_service._run_reset(101, "pve1", "qemu", USER.id)
    # 逾時時 PVE 的回滾任務可能還在跑、圍欄尚未解除，不可開機
    assert pve["control"] == ["stop"]


# ---------------------------------------------------------------------------
# 清除釘選的 SSH host key
# ---------------------------------------------------------------------------


def test_forget_ssh_host_key_after_rollback_uses_allocated_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forgotten: list[str] = []
    monkeypatch.setattr(
        reset_service,
        "_open_lease_session",
        lambda: _FakeSessionCtx(_FakeSession()),
    )
    monkeypatch.setattr(
        reset_service.resource_repo,
        "get_allocated_ip_address",
        lambda session, vmid: "10.10.0.50",
    )
    monkeypatch.setattr(
        reset_service.resource_repo,
        "get_cached_ip_address",
        lambda session, vmid: "10.10.0.99",
    )
    monkeypatch.setattr(
        reset_service, "forget_host_key", lambda ip: forgotten.append(ip)
    )

    reset_service.forget_ssh_host_key_after_rollback(101)
    assert forgotten == ["10.10.0.50"]


def test_forget_ssh_host_key_after_rollback_without_ip_is_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    forgotten: list[str] = []
    monkeypatch.setattr(
        reset_service,
        "_open_lease_session",
        lambda: _FakeSessionCtx(_FakeSession()),
    )
    monkeypatch.setattr(
        reset_service.resource_repo,
        "get_allocated_ip_address",
        lambda session, vmid: None,
    )
    monkeypatch.setattr(
        reset_service.resource_repo,
        "get_cached_ip_address",
        lambda session, vmid: None,
    )
    monkeypatch.setattr(
        reset_service, "forget_host_key", lambda ip: forgotten.append(ip)
    )

    reset_service.forget_ssh_host_key_after_rollback(101)
    assert forgotten == []


# ---------------------------------------------------------------------------
# rollback 後補回 CPU／記憶體與主磁碟大小
# ---------------------------------------------------------------------------


def _spec_stateful_pve(
    monkeypatch: pytest.MonkeyPatch,
    *,
    before: dict,
    after: dict,
    update_error: Exception | None = None,
) -> tuple[dict, list, list]:
    """rollback 把設定換成 after 的替身；回傳 (state, updates, resizes)。"""
    state = {"config": dict(before)}
    updates: list[dict] = []
    resizes: list[tuple[str, str]] = []

    def _get_config(node, vmid, rtype, **_kwargs):
        return dict(state["config"])

    def _update_config(node, vmid, rtype, **params):
        updates.append(dict(params))
        if update_error is not None:
            raise update_error
        state["config"].update(params)

    def _rollback(node, vmid, rtype, snapname):
        state["config"] = dict(after)

    monkeypatch.setattr(reset_service.proxmox_service, "get_config", _get_config)
    monkeypatch.setattr(reset_service.proxmox_service, "update_config", _update_config)
    monkeypatch.setattr(reset_service.proxmox_service, "rollback_snapshot", _rollback)
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "resize_disk",
        lambda node, vmid, rtype, disk, size: resizes.append((disk, size)),
    )
    monkeypatch.setattr(
        reset_service, "_restore_recorded_credentials", lambda *a, **k: None
    )
    monkeypatch.setattr(
        reset_service, "forget_ssh_host_key_after_rollback", lambda vmid: None
    )
    monkeypatch.setattr(
        reset_service, "_sync_lxc_platform_key_after_start", lambda *a: None
    )
    return state, updates, resizes


def test_run_reset_restores_cpu_memory_and_grows_disk_after_rollback(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """rollback 把調大過的規格換回建機時的樣子：重置後要寫回調大前的規格，
    磁碟只放大不縮小。"""
    pve["status"] = "running"
    _state, updates, resizes = _spec_stateful_pve(
        monkeypatch,
        before={
            "cores": 4,
            "sockets": 1,
            "memory": 8192,
            "scsi0": "local-lvm:vm-101-disk-0,size=64G",
        },
        after={
            "cores": 2,
            "sockets": 1,
            "memory": 2048,
            "scsi0": "local-lvm:vm-101-disk-0,size=32G",
        },
    )

    assert reset_service._run_reset(101, "pve1", "qemu", USER.id) is None
    assert updates == [{"cores": 4, "sockets": 1, "memory": 8192}]
    assert resizes == [("scsi0", "+32G")]
    assert pve["control"] == ["stop", "start"]


def test_run_reset_spec_restore_failure_warns_but_still_starts(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    pve["status"] = "running"
    _spec_stateful_pve(
        monkeypatch,
        before={"cores": 4, "sockets": 1, "memory": 8192},
        after={"cores": 2, "sockets": 1, "memory": 2048},
        update_error=RuntimeError("boom"),
    )

    warning = reset_service._run_reset(101, "pve1", "qemu", USER.id)

    assert warning == t("reset.spec_not_restored", error="boom")
    assert pve["control"] == ["stop", "start"]


# ---------------------------------------------------------------------------
# 原本關機的機器：rollback 後 onboot 寫回 0
# ---------------------------------------------------------------------------


def test_run_reset_stopped_vm_syncs_onboot_to_stop(pve: dict, monkeypatch) -> None:
    pve["status"] = "stopped"
    synced: list[tuple] = []
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "sync_onboot",
        lambda node, vmid, rtype, action: synced.append((node, vmid, rtype, action)),
    )

    reset_service._run_reset(101, "pve1", "qemu", USER.id)

    assert synced == [("pve1", 101, "qemu", "stop")]
    assert pve["control"] == []


# ---------------------------------------------------------------------------
# ZFS 上 skylab-init 不是最新快照：入列前與停機前都要擋
# ---------------------------------------------------------------------------


def test_has_newer_snapshot_than_init_uses_snaptime() -> None:
    assert reset_service._has_newer_snapshot_than_init(
        [
            {"name": "skylab-init", "snaptime": 100},
            {"name": "before-demo", "snaptime": 200},
            {"name": "current"},
        ]
    )
    assert not reset_service._has_newer_snapshot_than_init(
        [
            {"name": "skylab-init", "snaptime": 100},
            {"name": "current"},
        ]
    )
    # 沒有時間戳時依清單順序
    assert reset_service._has_newer_snapshot_than_init(
        [{"name": "skylab-init"}, {"name": "later"}]
    )
    assert not reset_service._has_newer_snapshot_than_init(
        [{"name": "older"}, {"name": "skylab-init"}]
    )


@pytest.mark.parametrize("storage_type", ["zfspool", "zfs"])
def test_init_snapshot_blocked_by_zfs_detects_newer_snapshot(
    monkeypatch: pytest.MonkeyPatch, storage_type: str
) -> None:
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "get_config",
        lambda *a, **k: {"scsi0": "local-zfs:vm-101-disk-0,size=32G"},
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "list_node_storages",
        lambda node: [{"storage": "local-zfs", "type": storage_type}],
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "list_snapshots",
        lambda *a: [
            {"name": "skylab-init", "snaptime": 100},
            {"name": "user-snap", "snaptime": 200},
        ],
    )
    assert reset_service._init_snapshot_blocked_by_zfs("pve1", 101, "qemu") is True

    monkeypatch.setattr(
        reset_service.proxmox_service,
        "list_node_storages",
        lambda node: [{"storage": "local-zfs", "type": "lvmthin"}],
    )
    assert reset_service._init_snapshot_blocked_by_zfs("pve1", 101, "qemu") is False


@pytest.mark.parametrize("storage_type", ["zfspool", "zfs"])
def test_start_reset_rejects_zfs_with_newer_snapshot(
    monkeypatch: pytest.MonkeyPatch, storage_type: str
) -> None:
    monkeypatch.setattr(reset_service, "require_snapshot_available", lambda *_: None)
    monkeypatch.setattr(reset_service, "_has_init_snapshot", lambda *_: True)
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "get_config",
        lambda *a, **k: {"scsi0": "local-zfs:vm-101-disk-0,size=32G"},
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "list_node_storages",
        lambda node: [{"storage": "local-zfs", "type": storage_type}],
    )
    monkeypatch.setattr(
        reset_service.proxmox_service,
        "list_snapshots",
        lambda *a: [
            {"name": "skylab-init", "snaptime": 100},
            {"name": "user-snap", "snaptime": 200},
        ],
    )

    with pytest.raises(ConflictError):
        reset_service.start_reset(
            _FakeSession(), vmid=101, resource_info=INFO, user=USER
        )


def test_run_reset_blocks_before_stopping_when_zfs_newer_snapshot(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    pve["status"] = "running"
    monkeypatch.setattr(reset_service, "_init_snapshot_blocked_by_zfs", lambda *_: True)

    with pytest.raises(ConflictError):
        reset_service._run_reset(101, "pve1", "qemu", USER.id)

    assert pve["control"] == []
    assert pve["rollback"] == []


def test_run_reset_releases_read_transaction_before_pve_prechecks(
    pve: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """挖礦檢查查完就放掉讀取交易，ZFS 檢查與規格擷取的 PVE 請求不可佔住連線。"""
    events: list[str] = []
    monkeypatch.setattr(
        reset_service.mining_guard,
        "ensure_start_allowed",
        lambda *args, **kwargs: events.append("mining_guard"),
    )
    monkeypatch.setattr(
        reset_service,
        "end_read_transaction",
        lambda session: events.append("end_read_transaction"),
    )
    monkeypatch.setattr(
        reset_service,
        "_init_snapshot_blocked_by_zfs",
        lambda *args: events.append("zfs_check") or False,
    )

    def _capture(*args):
        events.append("capture_spec")
        return {}, None

    monkeypatch.setattr(reset_service, "_capture_spec_before_rollback", _capture)

    reset_service._run_reset(101, "pve1", "qemu", USER.id)

    assert events == [
        "mining_guard",
        "end_read_transaction",
        "zfs_check",
        "capture_spec",
    ]


# ---------------------------------------------------------------------------
# 正在轉成範本／更新範本的母機不能重置
# ---------------------------------------------------------------------------


class _ExecResult:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return self._rows


class _TemplateCheckSession:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def exec(self, _stmt):
        return _ExecResult(self._rows)

    def rollback(self) -> None:
        """測試替身：不需實作。"""


def test_has_active_template_conversion_reads_template_rows() -> None:
    assert (
        reset_service._has_active_template_conversion(
            _TemplateCheckSession([object()]),
            101,  # type: ignore[arg-type]
        )
        is True
    )
    assert (
        reset_service._has_active_template_conversion(
            _TemplateCheckSession([]),
            101,  # type: ignore[arg-type]
        )
        is False
    )


def test_start_reset_rejects_during_template_conversion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reset_service, "require_snapshot_available", lambda *_: None)
    monkeypatch.setattr(reset_service, "_has_init_snapshot", lambda *_: True)
    monkeypatch.setattr(
        reset_service, "_init_snapshot_blocked_by_zfs", lambda *_: False
    )
    monkeypatch.setattr(
        reset_service, "_has_active_template_conversion", lambda *_: True
    )
    enqueued: list = []
    monkeypatch.setattr(
        reset_service,
        "enqueue_task_sync",
        lambda **kwargs: enqueued.append(kwargs) or SimpleNamespace(id=uuid.uuid4()),
    )

    with pytest.raises(ConflictError):
        reset_service.start_reset(
            _TemplateCheckSession([]),  # type: ignore[arg-type]
            vmid=101,
            resource_info=INFO,
            user=USER,
        )

    assert enqueued == []
