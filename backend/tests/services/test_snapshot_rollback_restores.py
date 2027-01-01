"""快照回滾後的補回：CPU／記憶體規格、LXC 登入密碼、含記憶體狀態的時段檢查。

PVE 用替身（回滾會把設定換回快照當時的樣子）；資料庫是記憶體 SQLite，
不使用 conftest 的 ``db`` fixture，所以不需要 PostgreSQL。
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

import app.models  # noqa: F401  (create_all 要看得到全部的表)
from app.exceptions import BadRequestError
from app.models import (
    Resource,
    TeachingClass,
    TeachingClassStatus,
    User,
    UserRole,
    VMRequest,
    VMRequestStatus,
)
from app.services.network import snapshot_service
from app.services.resource import resource_service

NODE = "pve-a"
VMID = 150


class FakePve:
    """回滾把設定換回 ``snapshot_config``，電源狀態依快照有沒有記憶體狀態而定。"""

    def __init__(
        self,
        *,
        config: dict[str, Any] | None = None,
        snapshot_config: dict[str, Any] | None = None,
        snapshots: list[dict[str, Any]] | None = None,
        status: str = "stopped",
        snapshot_has_memory: bool = False,
    ) -> None:
        self.config = dict(config or {})
        self.snapshot_config = dict(snapshot_config or {})
        self.snapshots = list(snapshots or [])
        self.status = status
        self.snapshot_has_memory = snapshot_has_memory
        self.rolled_back: list[str] = []
        self.host_key_forgotten: list[int] = []
        self.updates: list[dict[str, Any]] = []
        self.update_error: Exception | None = None
        self.resizes: list[tuple[str, str]] = []
        self.onboot_calls: list[str] = []
        self.resize_error: Exception | None = None

    def list_snapshots(self, *_args: Any) -> list[dict[str, Any]]:
        return list(self.snapshots)

    def get_config(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return dict(self.config)

    def update_config(self, *_args: Any, **params: Any) -> None:
        self.updates.append(dict(params))
        if self.update_error is not None:
            raise self.update_error
        for key in str(params.get("delete", "")).split(","):
            if key:
                self.config.pop(key, None)
        for key, value in params.items():
            if key != "delete":
                self.config[key] = value

    def get_status(self, *_args: Any) -> dict[str, Any]:
        return {"status": self.status}

    def rollback_snapshot(
        self, _node: str, _vmid: int, _rtype: str, snapname: str
    ) -> str:
        self.rolled_back.append(snapname)
        self.config = dict(self.snapshot_config)
        self.status = "running" if self.snapshot_has_memory else "stopped"
        return "UPID:rollback"

    def main_disk(
        self, config: dict[str, Any], resource_type: str
    ) -> tuple[str, str] | None:
        if resource_type == "lxc":
            return ("rootfs", str(config["rootfs"])) if config.get("rootfs") else None
        for key in ("scsi0", "virtio0", "sata0", "ide0", "ide2"):
            if key in config:
                return key, str(config[key])
        return None

    def resize_disk(
        self, _node: str, _vmid: int, _rtype: str, disk: str, size: str
    ) -> str:
        self.resizes.append((disk, size))
        if self.resize_error is not None:
            raise self.resize_error
        current = str(self.config.get(disk, ""))
        match = re.search(r"size=(\d+(?:\.\d+)?)([KMGT]?)", current)
        assert match is not None
        factor = {"": 1.0, "K": 1 / 1024**2, "M": 1 / 1024, "G": 1.0, "T": 1024.0}[
            match.group(2).upper()
        ]
        new_gb = float(match.group(1)) * factor + float(size.lstrip("+")[:-1])
        self.config[disk] = re.sub(
            r"size=[^,\)]+", f"size={int(new_gb)}G", current, count=1
        )
        return "UPID:resize"

    def sync_onboot(self, _node: str, _vmid: int, _rtype: str, action: str) -> bool:
        self.onboot_calls.append(action)
        self.config["onboot"] = 0 if action == "stop" else 1
        return True


@pytest.fixture
def pve(monkeypatch: pytest.MonkeyPatch) -> FakePve:
    fake = FakePve()
    monkeypatch.setattr(snapshot_service, "proxmox_service", fake)
    monkeypatch.setattr(
        snapshot_service, "require_snapshot_available", lambda *_a: None
    )
    monkeypatch.setattr(
        snapshot_service.audit_service, "log_action", lambda **_kwargs: None
    )
    monkeypatch.setattr(
        snapshot_service.reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: fake.host_key_forgotten.append(vmid),
    )
    # 顯卡恢復不是這裡要測的（conftest 預設已換掉 restore_intended_gpus）
    return fake


@pytest.fixture
def engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return engine


@pytest.fixture
def session(engine) -> Iterator[Session]:
    with Session(engine) as s:
        yield s


def _rollback(
    *, session: Any, rtype: str = "qemu", snapname: str = "before"
) -> dict[str, Any]:
    return snapshot_service.rollback_snapshot(
        session=session,
        vmid=VMID,
        snapname=snapname,
        resource_info={"vmid": VMID, "node": NODE, "type": rtype},
        user_id=uuid.uuid4(),
    )


# ─── 回滾後把 CPU／記憶體規格寫回回滾前 ───────────────────────────────


def test_qemu_rollback_restores_pre_rollback_cpu_and_memory(pve: FakePve) -> None:
    """8 核調成 2 核後回滾舊快照：機器不能偷偷變回 8 核。"""
    pve.config = {"cores": 2, "sockets": 1, "memory": 2048}
    pve.snapshot_config = {"cores": 8, "sockets": 1, "memory": 8192}

    result = _rollback(session=object())

    assert pve.rolled_back == ["before"]
    # 回滾後停在關機，onboot 也一併寫回 0
    assert pve.config == {"cores": 2, "sockets": 1, "memory": 2048, "onboot": 0}
    # cores 要寫回時 sockets 也要一起送，免得 update_config 把它正規化成 1
    assert pve.updates == [{"cores": 2, "sockets": 1, "memory": 2048}]
    assert result["warning"] is None


def test_rollback_forgets_ssh_host_key_after_rollback(
    pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回滾把磁碟換回快照當時的樣子：PVE 回滾成功後清掉釘選的舊 host key。"""
    events: list[tuple] = []
    original_rollback = pve.rollback_snapshot

    def _rollback_with_event(node: str, vmid: int, rtype: str, snapname: str) -> str:
        events.append(("rollback", snapname))
        return original_rollback(node, vmid, rtype, snapname)

    monkeypatch.setattr(pve, "rollback_snapshot", _rollback_with_event)
    monkeypatch.setattr(
        snapshot_service.reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: events.append(("host_key", vmid)),
    )

    _rollback(session=object())

    assert events == [("rollback", "before"), ("host_key", VMID)]


def test_rollback_failure_does_not_forget_ssh_host_key(
    pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PVE 回滾任務失敗時磁碟沒有被換掉，不可清掉釘選的 host key。"""

    def _failing_rollback(*_args: Any, **_kwargs: Any) -> str:
        raise RuntimeError("rollback failed")

    monkeypatch.setattr(pve, "rollback_snapshot", _failing_rollback)
    forgotten: list[int] = []
    monkeypatch.setattr(
        snapshot_service.reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: forgotten.append(vmid),
    )

    with pytest.raises(RuntimeError, match="rollback failed"):
        _rollback(session=object())

    assert forgotten == []


def test_qemu_rollback_restores_sockets_too(pve: FakePve) -> None:
    pve.config = {"cores": 2, "sockets": 2, "memory": 4096}
    pve.snapshot_config = {"cores": 4, "sockets": 1, "memory": 4096}

    _rollback(session=object())

    assert pve.config == {"cores": 2, "sockets": 2, "memory": 4096, "onboot": 0}


def test_qemu_rollback_same_sockets_still_sends_sockets_with_cores(
    pve: FakePve,
) -> None:
    """回滾前 cores=2、sockets=2，快照 cores=4、sockets=2：只有 cores 不同，
    也要把 sockets 一起送，否則 update_config 會把 sockets 正規化成 1，
    總 vCPU 從 4 變成 2。"""
    pve.config = {"cores": 2, "sockets": 2, "memory": 4096}
    pve.snapshot_config = {"cores": 4, "sockets": 2, "memory": 4096}

    result = _rollback(session=object())

    assert pve.updates == [{"cores": 2, "sockets": 2}]
    assert pve.config == {"cores": 2, "sockets": 2, "memory": 4096, "onboot": 0}
    assert result["warning"] is None


def test_lxc_rollback_restores_cpus_and_memory(pve: FakePve) -> None:
    pve.config = {"cpus": 2, "memory": 1024}
    pve.snapshot_config = {"cpus": 1, "memory": 512}

    _rollback(session=object(), rtype="lxc")

    assert pve.config == {"cpus": 2, "memory": 1024, "onboot": 0}
    assert pve.updates == [{"cpus": 2, "memory": 1024}]


def test_rollback_with_unchanged_spec_writes_nothing(pve: FakePve) -> None:
    pve.config = {"cores": 2, "sockets": 1, "memory": 2048}
    pve.snapshot_config = {"cores": 2, "sockets": 1, "memory": 2048}

    result = _rollback(session=object())

    assert pve.updates == []
    assert result["warning"] is None


def test_spec_restore_failure_warns_but_rollback_succeeds(pve: FakePve) -> None:
    pve.config = {"cores": 2, "sockets": 1, "memory": 2048}
    pve.snapshot_config = {"cores": 8, "sockets": 1, "memory": 8192}
    pve.update_error = RuntimeError("config locked")

    result = _rollback(session=object())

    assert pve.rolled_back == ["before"]
    assert result["warning"] is not None
    assert "config locked" in result["warning"]


def test_qemu_rollback_resizes_shrunken_disk_back(pve: FakePve) -> None:
    """回滾前 32G、快照當時 16G：磁碟要只放大撐回 32G，不能留在 16G。"""
    pve.config = {
        "cores": 2,
        "sockets": 1,
        "memory": 2048,
        "scsi0": "local-lvm:vm-150-disk-0,size=32G",
    }
    pve.snapshot_config = {
        "cores": 8,
        "sockets": 1,
        "memory": 8192,
        "scsi0": "local-lvm:vm-150-disk-0,size=16G",
    }

    result = _rollback(session=object())

    assert pve.resizes == [("scsi0", "+16G")]
    assert "size=32G" in pve.config["scsi0"]
    assert result["warning"] is None


def test_qemu_rollback_never_shrinks_disk(pve: FakePve) -> None:
    pve.config = {
        "cores": 2,
        "sockets": 1,
        "memory": 2048,
        "scsi0": "local-lvm:vm-150-disk-0,size=16G",
    }
    pve.snapshot_config = {
        "cores": 8,
        "sockets": 1,
        "memory": 8192,
        "scsi0": "local-lvm:vm-150-disk-0,size=32G",
    }

    _rollback(session=object())

    assert pve.resizes == []
    assert "size=32G" in pve.config["scsi0"]


def test_lxc_rollback_resizes_rootfs_back(pve: FakePve) -> None:
    pve.config = {"cpus": 2, "memory": 1024, "rootfs": "local-lvm:ct-150,size=20G"}
    pve.snapshot_config = {
        "cpus": 1,
        "memory": 512,
        "rootfs": "local-lvm:ct-150,size=10G",
    }

    _rollback(session=object(), rtype="lxc")

    assert pve.resizes == [("rootfs", "+10G")]
    assert "size=20G" in pve.config["rootfs"]


def test_disk_resize_failure_warns_but_rollback_succeeds(pve: FakePve) -> None:
    pve.config = {
        "cores": 2,
        "sockets": 1,
        "memory": 2048,
        "scsi0": "local-lvm:vm-150-disk-0,size=32G",
    }
    pve.snapshot_config = {
        "cores": 8,
        "sockets": 1,
        "memory": 8192,
        "scsi0": "local-lvm:vm-150-disk-0,size=16G",
    }
    pve.resize_error = RuntimeError("disk locked")

    result = _rollback(session=object())

    assert pve.rolled_back == ["before"]
    assert result["warning"] is not None
    assert "disk locked" in result["warning"]


def test_stopped_rollback_syncs_onboot_back_to_zero(pve: FakePve) -> None:
    """快照拍時 onboot=1，回滾後機器停在關機：onboot 不能留在 1。"""
    pve.config = {"cores": 2, "sockets": 1, "memory": 2048, "onboot": 0}
    pve.snapshot_config = {"cores": 2, "sockets": 1, "memory": 2048, "onboot": 1}

    _rollback(session=object())

    assert pve.onboot_calls == ["stop"]
    assert pve.config["onboot"] == 0


def test_running_rollback_keeps_onboot(pve: FakePve) -> None:
    """含記憶體狀態的回滾機器回滾後是執行中，不動 onboot。"""
    pve.config = {"cores": 2, "sockets": 1, "memory": 2048, "onboot": 1}
    pve.snapshot_config = {"cores": 2, "sockets": 1, "memory": 2048, "onboot": 1}
    pve.snapshot_has_memory = True

    _rollback(session=object())

    assert pve.onboot_calls == []
    assert pve.config["onboot"] == 1


# ─── 含記憶體狀態的回滾要檢查使用時段 ─────────────────────────────────


def _seed_owner(session: Session) -> User:
    user = User(email="owner@example.com", hashed_password="x", role=UserRole.student)
    session.add(user)
    session.commit()
    session.refresh(user)
    session.add(
        Resource(
            vmid=VMID,
            user_id=user.id,
            environment_type="lab",
            created_at=datetime.now(UTC),
        )
    )
    session.commit()
    return user


def _seed_request(session: Session, user: User, *, end_at: datetime) -> None:
    now = datetime.now(UTC)
    session.add(
        VMRequest(
            user_id=user.id,
            reason="test",
            resource_type="vm",
            hostname="student-machine",
            cores=2,
            memory=2048,
            status=VMRequestStatus.approved,
            vmid=VMID,
            start_at=now - timedelta(hours=1),
            end_at=end_at,
            created_at=now,
        )
    )
    session.commit()


def test_vmstate_rollback_blocked_after_window_ended(
    session: Session, pve: FakePve
) -> None:
    user = _seed_owner(session)
    _seed_request(session, user, end_at=datetime.now(UTC) - timedelta(hours=1))
    pve.snapshots = [{"name": "before", "vmstate": 1}]

    with pytest.raises(BadRequestError):
        _rollback(session=session)

    assert pve.rolled_back == []


def test_plain_rollback_allowed_after_window_ended(
    session: Session, pve: FakePve
) -> None:
    """沒有記憶體狀態的回滾機器停在關機，不受時段限制。"""
    user = _seed_owner(session)
    _seed_request(session, user, end_at=datetime.now(UTC) - timedelta(hours=1))
    pve.snapshots = [{"name": "before", "vmstate": 0}]

    _rollback(session=session)

    assert pve.rolled_back == ["before"]


def test_vmstate_rollback_blocked_when_class_not_active(
    session: Session, pve: FakePve
) -> None:
    user = _seed_owner(session)
    teaching_class = TeachingClass(
        owner_id=user.id,
        name="Linux",
        code="cls-snapshot",
        term="115-1",
        start_date=datetime.now(UTC).date() - timedelta(days=30),
        end_date=datetime.now(UTC).date() + timedelta(days=30),
        status=TeachingClassStatus.archived,
    )
    session.add(teaching_class)
    session.commit()
    resource = session.get(Resource, VMID)
    assert resource is not None
    resource.teaching_class_id = teaching_class.id
    session.add(resource)
    session.commit()
    pve.snapshots = [{"name": "before", "vmstate": 1}]

    with pytest.raises(BadRequestError):
        _rollback(session=session)

    assert pve.rolled_back == []


# ─── LXC 回滾後補回登入密碼 ──────────────────────────────────────────


def _seed_lxc_resource(session: Session, **fields: Any) -> Resource:
    user = User(email="lxc@example.com", hashed_password="x", role=UserRole.student)
    session.add(user)
    session.commit()
    session.refresh(user)
    resource = Resource(
        vmid=VMID,
        user_id=user.id,
        environment_type="lab",
        created_at=datetime.now(UTC),
        **fields,
    )
    session.add(resource)
    session.commit()
    return resource


def test_stopped_lxc_rollback_queues_recorded_password_for_next_start(
    session: Session, pve: FakePve
) -> None:
    _seed_lxc_resource(session, login_password_encrypted="enc-recorded")
    pve.status = "stopped"

    result = _rollback(session=session, rtype="lxc")

    assert result["warning"] is None
    session.expire_all()
    resource = session.get(Resource, VMID)
    assert resource is not None
    assert resource.login_password_pending_encrypted == "enc-recorded"
    assert resource.login_password_encrypted == "enc-recorded"


def test_stopped_lxc_rollback_keeps_existing_pending_password(
    session: Session, pve: FakePve
) -> None:
    _seed_lxc_resource(
        session,
        login_password_hash="$6$recorded",
        login_password_pending_hash="$6$pending",
    )
    pve.status = "stopped"

    _rollback(session=session, rtype="lxc")

    session.expire_all()
    resource = session.get(Resource, VMID)
    assert resource is not None
    assert resource.login_password_pending_hash == "$6$pending"
    assert resource.login_password_hash == "$6$recorded"


def test_running_lxc_rollback_reapplies_recorded_password(
    session: Session, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_lxc_resource(session, login_password_encrypted="enc-recorded")
    pve.snapshot_has_memory = True
    calls: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_platform_key",
        lambda **kwargs: calls.append(("key", kwargs)) or True,
    )
    monkeypatch.setattr(
        resource_service,
        "ensure_lxc_login_password",
        lambda **kwargs: calls.append(("password", kwargs)) or True,
    )

    result = _rollback(session=session, rtype="lxc")

    assert result["warning"] is None
    assert [name for name, _kwargs in calls] == ["key", "password"]
    assert calls[1][1]["reapply_recorded"] is True
    session.expire_all()
    resource = session.get(Resource, VMID)
    assert resource is not None
    assert resource.login_password_pending_encrypted is None


def test_running_lxc_rollback_warns_when_password_sync_fails(
    session: Session, pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_lxc_resource(session, login_password_encrypted="enc-recorded")
    pve.snapshot_has_memory = True
    monkeypatch.setattr(
        resource_service, "ensure_lxc_platform_key", lambda **_kwargs: True
    )
    monkeypatch.setattr(
        resource_service, "ensure_lxc_login_password", lambda **_kwargs: False
    )

    result = _rollback(session=session, rtype="lxc")

    assert result["warning"] is not None
