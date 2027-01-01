"""機器備份／還原：標記過濾、上限、互斥、任務編排與刪除清理（mock PVE）。"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.security import encrypt_value
from app.exceptions import ConflictError, NotFoundError, ProxmoxError
from app.models import TrashedBackup, VMTemplate
from app.models.task_record import TaskRecord, TaskRecordStatus
from app.services.resource import backup_service, reset_service
from app.utils.login_password import hash_login_password

# conftest 預設把 _refresh_restored_firewall 換成什麼都不做；測這一步的案例換回來
_REAL_REFRESH_RESTORED_FIREWALL = backup_service._refresh_restored_firewall

CREATED_AT = datetime(2026, 9, 1, 8, 0, tzinfo=timezone.utc)
TOKEN = int(CREATED_AT.timestamp())
USER = SimpleNamespace(id=uuid.uuid4(), email="s@campus.edu")
QEMU = {"node": "pve1", "type": "qemu"}
LXC = {"node": "pve1", "type": "lxc"}
STORAGE = "pbs-main"


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


class _Session:
    def __init__(
        self,
        records: list[TaskRecord] | None = None,
        trashed_volids: tuple[str, ...] = (),
    ) -> None:
        self.records = records or []
        self.trashed_volids = list(trashed_volids)
        self.added: list[Any] = []
        self.deleted: list[Any] = []
        self.rolled_back = False

    def exec(self, stmt: Any) -> Any:
        # 三種查詢：回收桶備份、進行中的任務，與是否正在轉成範本。
        # 轉成範本的查詢只看 source_vmid 是這台且狀態為 creating／updating
        # 的範本列；這個替身沒有種範本列，所以回傳空清單，不可把任務列
        # 當成範本列回傳（轉成範本會擋備份的行為有真實資料庫的測試覆蓋）。
        entity = stmt.column_descriptions[0]["entity"]
        if entity is TrashedBackup:
            rows: Any = self.trashed_volids
        elif entity is VMTemplate:
            rows = []
        else:
            rows = self.records
        return SimpleNamespace(all=lambda: rows)

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def delete(self, obj: Any) -> None:
        self.deleted.append(obj)

    def begin_nested(self) -> Any:
        from contextlib import nullcontext

        return nullcontext()

    def commit(self) -> None:
        """測試替身。"""

    def rollback(self) -> None:
        self.rolled_back = True


def _backup(volid: str, notes: str | None, ctime: int = 1_790_000_000) -> dict[str, Any]:
    item: dict[str, Any] = {
        "volid": volid,
        "vmid": 101,
        "ctime": ctime,
        "size": 1024,
        "format": "pbs-ct",
        "content": "backup",
    }
    if notes is not None:
        item["notes"] = notes
    return item


OWN_OLD = _backup(f"{STORAGE}:backup/ct/101/2026-09-10T00:00:00Z", f"skylab-backup:{TOKEN}", 100)
OWN_NEW = _backup(
    f"{STORAGE}:backup/ct/101/2026-09-20T00:00:00Z",
    f"skylab-backup:{TOKEN} | 升級前",
    200,
)
# 機構自己的排程備份：備註是機器名稱，沒有 SkyLab 標記
INSTITUTIONAL = _backup(f"{STORAGE}:backup/ct/101/2026-09-15T04:00:00Z", "code-server", 150)
# 同一個 VMID 的前一台機器留下的 SkyLab 備份（建立時間不同）
PREVIOUS_OWNER = _backup(
    f"{STORAGE}:backup/ct/101/2026-01-01T00:00:00Z", "skylab-backup:1700000000 | 舊主人", 50
)
NO_NOTES = _backup(f"{STORAGE}:backup/ct/101/2026-09-16T04:00:00Z", None, 160)


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "storage": STORAGE,
        "usable": True,
        "backups": [OWN_OLD, INSTITUTIONAL, OWN_NEW, PREVIOUS_OWNER, NO_NOTES],
        "snapshot_feature": False,
        "status": "running",
        "admin": False,
        "limit": 2,
        "created": [],
        "restored": [],
        "deleted": [],
        "control": [],
        "enqueued": [],
        "audits": [],
        "key_sync": [],
        "host_key_forgotten": [],
        "rootfs": "lvm-data:vm-101-disk-0,size=8G",
        "lxc_config": {"unprivileged": 1},
        "trashed": False,
    }
    pve = backup_service.proxmox_service

    def _usable(node: str, storage: str) -> bool:
        if isinstance(state["usable"], Exception):
            raise state["usable"]
        return bool(state["usable"])

    def _create(node: str, vmid: int, storage: str, **kwargs: Any) -> str:
        if isinstance(state.get("create_error"), Exception):
            raise state["create_error"]
        state["created"].append({"node": node, "vmid": vmid, "storage": storage, **kwargs})
        return "UPID:backup"

    def _restore(node: str, vmid: int, rtype: str, volid: str, **kwargs: Any) -> str:
        if isinstance(state.get("restore_error"), Exception):
            raise state["restore_error"]
        state["restored"].append({"vmid": vmid, "rtype": rtype, "volid": volid, **kwargs})
        return "UPID:restore"

    def _delete(node: str, storage: str, volid: str, **kwargs: Any) -> None:
        if volid in state.get("delete_fails", ()):
            raise RuntimeError("storage busy")
        state["deleted"].append(volid)

    def _enqueue(**kwargs: Any) -> Any:
        state["enqueued"].append(kwargs)
        return SimpleNamespace(id=uuid.uuid4())

    monkeypatch.setattr(
        backup_service,
        "get_proxmox_settings_for_node",
        lambda node: SimpleNamespace(backup_storage=state["storage"]),
    )
    monkeypatch.setattr(pve, "storage_accepts_backups", _usable)
    monkeypatch.setattr(pve, "list_backups", lambda node, storage, vmid: list(state["backups"]))
    def _has_snapshot_feature(node: str, vmid: int, rtype: str) -> bool:
        if isinstance(state["snapshot_feature"], Exception):
            raise state["snapshot_feature"]
        return bool(state["snapshot_feature"])

    monkeypatch.setattr(pve, "has_snapshot_feature", _has_snapshot_feature)
    monkeypatch.setattr(
        backup_service,
        "_is_in_recycle_bin",
        lambda *_args, **_kwargs: state["trashed"],
    )
    # 還原的未結挖礦事件檢查要查資料庫，這裡用假 session，預設沒有未結事件
    monkeypatch.setattr(
        backup_service.mining_repo, "has_current_open_incident", lambda **_kw: False
    )
    monkeypatch.setattr(pve, "create_backup", _create)
    monkeypatch.setattr(pve, "restore_backup", _restore)
    monkeypatch.setattr(pve, "delete_backup", _delete)
    monkeypatch.setattr(pve, "get_status", lambda node, vmid, rtype: {"status": state["status"]})
    monkeypatch.setattr(
        pve,
        "control",
        lambda node, vmid, rtype, action, **kw: state["control"].append(action),
    )
    monkeypatch.setattr(
        pve,
        "get_config",
        lambda node, vmid, rtype: {"rootfs": state["rootfs"], **state["lxc_config"]},
    )

    def _resource(**kw: Any) -> Any:
        if state.get("untracked"):
            return None
        return SimpleNamespace(vmid=kw["vmid"], created_at=CREATED_AT)

    monkeypatch.setattr(backup_service.resource_repo, "get_resource_by_vmid", _resource)
    # 永久刪除時機器本身可能也在回收桶裡，走看得到回收桶的那一支
    monkeypatch.setattr(
        backup_service.resource_repo, "get_resource_with_trashed", _resource
    )
    monkeypatch.setattr(pve, "find_resource", lambda vmid: {"vmid": vmid, **LXC})
    monkeypatch.setattr(
        backup_service.governance_repo,
        "get_governance_config",
        lambda **kw: SimpleNamespace(student_backup_max_count=state["limit"]),
    )
    monkeypatch.setattr(backup_service, "is_admin", lambda user: state["admin"])
    monkeypatch.setattr(backup_service, "enqueue_task_sync", _enqueue)
    monkeypatch.setattr(backup_service.audit_service, "log_action", lambda **kw: None)
    monkeypatch.setattr(
        backup_service,
        "_audit_task",
        lambda vmid, user_id, **kw: state["audits"].append(kw),
    )
    monkeypatch.setattr(
        reset_service,
        "_sync_lxc_platform_key_after_start",
        lambda node, vmid, rtype: state["key_sync"].append((vmid, rtype)),
    )
    monkeypatch.setattr(
        reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: state["host_key_forgotten"].append(vmid),
    )
    return state


# ─── 備註標記 ─────────────────────────────────────────────────────────────────


def test_notes_round_trip_with_and_without_description() -> None:
    assert backup_service.parse_notes(backup_service.build_notes(TOKEN, None)) == (TOKEN, None)
    assert backup_service.parse_notes(backup_service.build_notes(TOKEN, " 升級前 ")) == (
        TOKEN,
        "升級前",
    )


@pytest.mark.parametrize("notes", ["code-server", "", None, 123, "skylab-backup", "x skylab-backup:1"])
def test_parse_notes_rejects_backups_not_made_by_skylab(notes: object) -> None:
    assert backup_service.parse_notes(notes) is None


def test_description_cannot_inject_template_or_extra_lines() -> None:
    """notes-template 會展開 {{變數}} 與反斜線跳脫，換行會把標記擠到第二行以後。"""
    notes = backup_service.build_notes(TOKEN, "a\nskylab-backup:1 {{guestname}} \\n b")
    assert "\n" not in notes and "\\" not in notes and "{" not in notes
    assert backup_service.parse_notes(notes) == (TOKEN, "a skylab-backup:1 guestname n b")


def test_description_is_truncated() -> None:
    cleaned = backup_service.clean_description("x" * 500)
    assert cleaned is not None and len(cleaned) == backup_service.DESCRIPTION_MAX_LENGTH


# ─── 可用性 ───────────────────────────────────────────────────────────────────


def test_capability_not_configured(env: dict[str, Any]) -> None:
    env["storage"] = None
    result = backup_service.get_capability(
        session=_Session(), vmid=101, resource_info=QEMU, user=USER
    )
    assert result == {
        "available": False,
        "reason": "not_configured",
        "requires_shutdown": False,
        "max_count": None,
    }


def test_capability_storage_unavailable(env: dict[str, Any]) -> None:
    env["usable"] = False
    result = backup_service.get_capability(
        session=_Session(), vmid=101, resource_info=QEMU, user=USER
    )
    assert (result["available"], result["reason"]) == (False, "storage_unavailable")


def test_capability_unknown_when_check_fails(env: dict[str, Any]) -> None:
    env["usable"] = RuntimeError("PVE down")
    result = backup_service.get_capability(
        session=_Session(), vmid=101, resource_info=QEMU, user=USER
    )
    assert (result["available"], result["reason"]) == (False, "unknown")


def test_capability_vm_backs_up_online_and_reports_student_limit(env: dict[str, Any]) -> None:
    result = backup_service.get_capability(
        session=_Session(), vmid=101, resource_info=QEMU, user=USER
    )
    assert result == {
        "available": True,
        "reason": None,
        "requires_shutdown": False,
        "max_count": 2,
    }


def test_capability_lxc_without_snapshot_support_requires_shutdown(env: dict[str, Any]) -> None:
    result = backup_service.get_capability(
        session=_Session(), vmid=101, resource_info=LXC, user=USER
    )
    assert result["requires_shutdown"] is True


def test_capability_lxc_with_snapshot_support_backs_up_online(env: dict[str, Any]) -> None:
    env["snapshot_feature"] = True
    result = backup_service.get_capability(
        session=_Session(), vmid=101, resource_info=LXC, user=USER
    )
    assert result["requires_shutdown"] is False


def test_capability_unknown_when_snapshot_feature_check_fails(env: dict[str, Any]) -> None:
    """查詢快照能力失敗時不可宣稱需要關機或可線上備份，要回 unknown。"""
    env["snapshot_feature"] = RuntimeError("PVE down")
    result = backup_service.get_capability(
        session=_Session(), vmid=101, resource_info=LXC, user=USER
    )
    assert result == {
        "available": False,
        "reason": "unknown",
        "requires_shutdown": False,
        "max_count": None,
    }


def test_capability_admin_has_no_limit(env: dict[str, Any]) -> None:
    env["admin"] = True
    result = backup_service.get_capability(
        session=_Session(), vmid=101, resource_info=QEMU, user=USER
    )
    assert result["max_count"] is None


# ─── 清單 ─────────────────────────────────────────────────────────────────────


def test_list_only_shows_this_machines_skylab_backups_newest_first(env: dict[str, Any]) -> None:
    """機構的排程備份、沒備註的、以及同 VMID 前一台機器的備份都不能出現。"""
    result = backup_service.list_backups(session=_Session(), vmid=101, resource_info=LXC)
    assert [b["volid"] for b in result] == [OWN_NEW["volid"], OWN_OLD["volid"]]
    assert result[0]["description"] == "升級前"
    assert result[1]["description"] is None
    assert result[0]["created_at"] == 200 and result[0]["size"] == 1024


def test_list_rejected_when_not_configured(env: dict[str, Any]) -> None:
    env["storage"] = None
    with pytest.raises(ConflictError):
        backup_service.list_backups(session=_Session(), vmid=101, resource_info=LXC)


def test_list_rejected_for_untracked_machine(env: dict[str, Any]) -> None:
    env["untracked"] = True
    with pytest.raises(NotFoundError):
        backup_service.list_backups(session=_Session(), vmid=101, resource_info=LXC)


# ─── 建立備份（入列）──────────────────────────────────────────────────────────


def test_start_backup_enqueues_task_with_marker_notes(env: dict[str, Any]) -> None:
    env["limit"] = 3
    task_id = backup_service.start_backup(
        _Session(), vmid=101, resource_info=LXC, user=USER, description="升級前"
    )
    assert uuid.UUID(task_id)
    (call,) = env["enqueued"]
    assert call["task_type"] == backup_service.TASK_BACKUP
    assert call["user_id"] == USER.id
    assert call["payload"] == {
        "vmid": 101,
        "node": "pve1",
        "rtype": "lxc",
        "storage": STORAGE,
        "notes": f"skylab-backup:{TOKEN} | 升級前",
        "user_id": str(USER.id),
    }


def test_start_backup_rejected_at_limit(env: dict[str, Any]) -> None:
    """上限只算這台機器自己的 SkyLab 備份（這裡有 2 份、上限 2）。"""
    with pytest.raises(ConflictError):
        backup_service.start_backup(
            _Session(), vmid=101, resource_info=LXC, user=USER, description=None
        )
    assert env["enqueued"] == []


def test_start_backup_admin_ignores_limit(env: dict[str, Any]) -> None:
    env["admin"] = True
    backup_service.start_backup(
        _Session(), vmid=101, resource_info=LXC, user=USER, description=None
    )
    assert len(env["enqueued"]) == 1


@contextmanager
def _real_session_with_records(records: list[TaskRecord]) -> Iterator[Session]:
    """記憶體 SQLite 的真 Session：查詢會真的套用 task_type 與狀態條件，
    假 session 只看 entity、不看 WHERE 的問題不會出現在這裡。"""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(records)
        session.commit()
        yield session


@pytest.mark.parametrize(
    "task_type",
    [reset_service.TASK_RESET, backup_service.TASK_BACKUP, backup_service.TASK_RESTORE],
)
@pytest.mark.parametrize(
    "status", [TaskRecordStatus.queued, TaskRecordStatus.running]
)
def test_start_backup_rejected_while_another_machine_task_is_active(
    env: dict[str, Any], task_type: str, status: TaskRecordStatus
) -> None:
    env["limit"] = 5
    active = TaskRecord(
        task_type=task_type,
        user_id=uuid.uuid4(),
        payload={"vmid": 101},
        status=status,
    )
    with _real_session_with_records([active]) as session:
        with pytest.raises(ConflictError):
            backup_service.start_backup(
                session, vmid=101, resource_info=LXC, user=USER, description=None
            )
    assert env["enqueued"] == []


@pytest.mark.parametrize(
    "task_type",
    [reset_service.TASK_RESET, backup_service.TASK_BACKUP, backup_service.TASK_RESTORE],
)
@pytest.mark.parametrize(
    "status", [TaskRecordStatus.succeeded, TaskRecordStatus.failed]
)
def test_finished_machine_task_does_not_block_backup(
    env: dict[str, Any], task_type: str, status: TaskRecordStatus
) -> None:
    """已結束的任務不該擋下備份：狀態條件被拿掉時這裡會變紅。"""
    env["limit"] = 5
    finished = TaskRecord(
        task_type=task_type,
        user_id=uuid.uuid4(),
        payload={"vmid": 101},
        status=status,
    )
    with _real_session_with_records([finished]) as session:
        backup_service.start_backup(
            session, vmid=101, resource_info=LXC, user=USER, description=None
        )
    assert len(env["enqueued"]) == 1


def test_unrelated_task_type_does_not_block_backup(env: dict[str, Any]) -> None:
    """互斥清單外的任務類型（即使排隊中、同一台機器）不該擋下備份。"""
    env["limit"] = 5
    other = TaskRecord(
        task_type=backup_service.TASK_PURGE_BACKUPS_RETRY,
        user_id=uuid.uuid4(),
        payload={"vmid": 101},
        status=TaskRecordStatus.queued,
    )
    with _real_session_with_records([other]) as session:
        backup_service.start_backup(
            session, vmid=101, resource_info=LXC, user=USER, description=None
        )
    assert len(env["enqueued"]) == 1


def test_active_task_of_another_machine_does_not_block(env: dict[str, Any]) -> None:
    env["limit"] = 5
    other = TaskRecord(
        task_type=backup_service.TASK_BACKUP,
        user_id=uuid.uuid4(),
        payload={"vmid": 999},
        status=TaskRecordStatus.queued,
    )
    with _real_session_with_records([other]) as session:
        backup_service.start_backup(
            session, vmid=101, resource_info=LXC, user=USER, description=None
        )
    assert len(env["enqueued"]) == 1


def test_start_backup_rejected_when_not_configured(env: dict[str, Any]) -> None:
    env["storage"] = "  "
    with pytest.raises(ConflictError):
        backup_service.start_backup(
            _Session(), vmid=101, resource_info=LXC, user=USER, description=None
        )


def test_start_backup_reports_502_when_storage_check_fails(env: dict[str, Any]) -> None:
    env["usable"] = RuntimeError("PVE down")
    with pytest.raises(ProxmoxError):
        backup_service.start_backup(
            _Session(), vmid=101, resource_info=LXC, user=USER, description=None
        )
    assert env["enqueued"] == []


# ─── 還原（入列）──────────────────────────────────────────────────────────────


def test_start_restore_enqueues_owned_backup(env: dict[str, Any]) -> None:
    backup_service.start_restore(
        _Session(), vmid=101, resource_info=LXC, user=USER, volid=OWN_OLD["volid"]
    )
    (call,) = env["enqueued"]
    assert call["task_type"] == backup_service.TASK_RESTORE
    assert call["payload"] == {
        "vmid": 101,
        "node": "pve1",
        "rtype": "lxc",
        "volid": OWN_OLD["volid"],
        "user_id": str(USER.id),
    }


@pytest.mark.parametrize(
    "volid",
    [
        INSTITUTIONAL["volid"],
        PREVIOUS_OWNER["volid"],
        NO_NOTES["volid"],
        "pbs-main:backup/ct/999/2026-09-10T00:00:00Z",
        "../../qemu/101",
    ],
)
def test_start_restore_refuses_backups_that_are_not_this_machines(
    env: dict[str, Any], volid: str
) -> None:
    with pytest.raises(NotFoundError):
        backup_service.start_restore(
            _Session(), vmid=101, resource_info=LXC, user=USER, volid=volid
        )
    assert env["enqueued"] == []


# ─── 刪除 ─────────────────────────────────────────────────────────────────────


def test_delete_owned_backup(env: dict[str, Any]) -> None:
    session = _Session()
    result = backup_service.delete_backup(
        session=session, vmid=101, resource_info=LXC, user=USER, volid=OWN_NEW["volid"]
    )
    # 刪除是移到資源回收桶：PVE 上的檔案不動（30 天內可放回清單），
    # 只記下是哪一份；說明與建立時間一起抄下來，回收桶清單要顯示
    assert env["deleted"] == []
    (row,) = session.added
    assert isinstance(row, TrashedBackup)
    assert (row.resource_vmid, row.volid, row.description, row.trashed_by_id) == (
        101,
        OWN_NEW["volid"],
        "升級前",
        USER.id,
    )
    assert row.backup_created_at == datetime.fromtimestamp(200, tz=timezone.utc)
    # 回傳回收桶項目的 id：前端刪除提示的「復原」直接拿它還原
    assert result["trash_id"] == str(row.id)
    # 進了回收桶就從清單上消失
    listed = backup_service.list_backups(
        session=_Session(trashed_volids=(row.volid,)), vmid=101, resource_info=LXC
    )
    assert [b["volid"] for b in listed] == [OWN_OLD["volid"]]

    # 永久刪除才真的刪 PVE 上的檔案，並收掉回收桶裡的紀錄
    backup_service.purge_backup(session=session, row=row, actor_id=USER.id)
    assert env["deleted"] == [OWN_NEW["volid"]]
    assert session.deleted == [row]


@pytest.mark.parametrize(
    "volid", [INSTITUTIONAL["volid"], PREVIOUS_OWNER["volid"], "../../qemu/101"]
)
def test_delete_refuses_backups_that_are_not_this_machines(
    env: dict[str, Any], volid: str
) -> None:
    session = _Session()
    with pytest.raises(NotFoundError):
        backup_service.delete_backup(
            session=session, vmid=101, resource_info=LXC, user=USER, volid=volid
        )
    # 刪除只移到資源回收桶、不刪 PVE 檔案：拒絕時連回收桶紀錄都不該寫入
    assert session.added == []
    assert env["deleted"] == []


def test_delete_rejected_while_task_active(env: dict[str, Any]) -> None:
    """備份／還原進行中不能刪檔，免得刪到正在讀的檔案。

    移進回收桶不動檔案，所以照常可以；要擋的是永久刪除。
    """
    active = TaskRecord(
        task_type=backup_service.TASK_RESTORE,
        user_id=uuid.uuid4(),
        payload={"vmid": 101},
        status=TaskRecordStatus.queued,
    )
    session = _Session([active])
    backup_service.delete_backup(
        session=session,
        vmid=101,
        resource_info=LXC,
        user=USER,
        volid=OWN_NEW["volid"],
    )
    (row,) = session.added

    with pytest.raises(ConflictError):
        backup_service.purge_backup(session=session, row=row, actor_id=USER.id)
    assert env["deleted"] == []
    # 擋下來時回收桶裡的紀錄留著，任務跑完再刪
    assert session.deleted == []


def test_delete_backup_conflict_when_another_request_deleted_first(
    env: dict[str, Any],
) -> None:
    """兩個請求同時刪同一份：後 commit 的撞唯一約束，要回 404 而不是 500。"""
    from sqlalchemy.exc import IntegrityError

    class _ConflictSession(_Session):
        def __init__(self) -> None:
            super().__init__()
            self.rolled_back = False

        def commit(self) -> None:
            raise IntegrityError("INSERT", {}, Exception("duplicate key"))

    session = _ConflictSession()
    with pytest.raises(NotFoundError):
        backup_service.delete_backup(
            session=session,
            vmid=101,
            resource_info=LXC,
            user=USER,
            volid=OWN_NEW["volid"],
        )
    assert session.rolled_back is True


def test_purge_backup_uses_volid_storage_after_storage_changed(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """連線的 backup_storage 從 pbs-main 換成 nas2，舊檔案仍在 pbs-main 上。"""
    pve = backup_service.proxmox_service
    deleted: list[tuple[str, str]] = []

    def _delete(node: str, storage: str, volid: str, **_kw: Any) -> None:
        deleted.append((storage, volid))

    monkeypatch.setattr(pve, "delete_backup", _delete)
    env["storage"] = "nas2"
    session = _Session()
    row = TrashedBackup(
        resource_vmid=101,
        volid=OWN_NEW["volid"],
        trashed_by_id=USER.id,
    )
    backup_service.purge_backup(session=session, row=row, actor_id=USER.id)
    assert deleted == [(STORAGE, OWN_NEW["volid"])]
    assert session.deleted == [row]


def test_purge_backup_keeps_record_when_volid_storage_is_unusable(
    env: dict[str, Any],
) -> None:
    env["usable"] = False
    session = _Session()
    row = TrashedBackup(
        resource_vmid=101,
        volid=OWN_NEW["volid"],
        trashed_by_id=USER.id,
    )
    with pytest.raises(ConflictError):
        backup_service.purge_backup(session=session, row=row, actor_id=USER.id)
    assert session.deleted == []
    assert env["deleted"] == []


# ─── worker：備份 ─────────────────────────────────────────────────────────────


def _backup_payload(rtype: str) -> dict[str, Any]:
    return {
        "vmid": 101,
        "node": "pve1",
        "rtype": rtype,
        "storage": STORAGE,
        "notes": f"skylab-backup:{TOKEN}",
        "user_id": str(USER.id),
    }


def test_run_backup_vm_uses_online_snapshot_mode(env: dict[str, Any]) -> None:
    result = backup_service.run_backup_task(uuid.uuid4(), _backup_payload("qemu"))
    (call,) = env["created"]
    assert call["mode"] == "snapshot"
    assert call["storage"] == STORAGE
    assert call["notes"] == f"skylab-backup:{TOKEN}"
    assert result == {"vmid": 101, "mode": "snapshot"}
    assert env["audits"][-1]["ok"] is True


def test_run_backup_lxc_without_snapshot_support_uses_stop_mode(env: dict[str, Any]) -> None:
    backup_service.run_backup_task(uuid.uuid4(), _backup_payload("lxc"))
    assert env["created"][0]["mode"] == "stop"


def test_run_backup_lxc_with_snapshot_support_stays_online(env: dict[str, Any]) -> None:
    env["snapshot_feature"] = True
    backup_service.run_backup_task(uuid.uuid4(), _backup_payload("lxc"))
    assert env["created"][0]["mode"] == "snapshot"


def test_run_backup_failure_is_audited_and_reraised(env: dict[str, Any]) -> None:
    env["create_error"] = RuntimeError("vzdump failed")
    with pytest.raises(RuntimeError):
        backup_service.run_backup_task(uuid.uuid4(), _backup_payload("qemu"))
    assert env["audits"][-1]["ok"] is False


def test_run_backup_feature_check_failure_is_audited_and_reraised(
    env: dict[str, Any],
) -> None:
    """查詢快照能力失敗不可退回 stop 模式：任務失敗、寫稽核，且不建立備份。"""
    env["snapshot_feature"] = RuntimeError("feature API down")
    with pytest.raises(RuntimeError, match="feature API down"):
        backup_service.run_backup_task(uuid.uuid4(), _backup_payload("lxc"))
    assert env["created"] == []
    assert env["audits"][-1]["ok"] is False
    assert "feature API down" in env["audits"][-1]["detail"]


def test_run_backup_aborts_when_machine_is_in_recycle_bin(env: dict[str, Any]) -> None:
    env["trashed"] = True
    with pytest.raises(ConflictError):
        backup_service.run_backup_task(uuid.uuid4(), _backup_payload("qemu"))
    assert env["created"] == []
    assert env["audits"][-1]["ok"] is False


# ─── worker：還原 ─────────────────────────────────────────────────────────────


def _restore_payload(rtype: str) -> dict[str, Any]:
    return {
        "vmid": 101,
        "node": "pve1",
        "rtype": rtype,
        "volid": OWN_OLD["volid"],
        "user_id": str(USER.id),
    }


def test_run_restore_running_lxc_stops_restores_to_rootfs_storage_and_restarts(
    env: dict[str, Any],
) -> None:
    """LXC 還原不指定 storage 時 PVE 會放到 local、不指定 unprivileged 可能變特權容器。"""
    backup_service.run_restore_task(uuid.uuid4(), _restore_payload("lxc"))
    assert env["control"] == ["stop", "start"]
    assert env["restored"] == [
        {
            "vmid": 101,
            "rtype": "lxc",
            "volid": OWN_OLD["volid"],
            "storage": "lvm-data",
            "unprivileged": True,
            "wait_timeout_seconds": backup_service.RESTORE_WAIT_SECONDS,
        }
    ]
    assert env["key_sync"] == [(101, "lxc")]
    assert env["audits"][-1]["ok"] is True


def test_run_restore_stopped_vm_stays_stopped_and_keeps_original_storage(
    env: dict[str, Any],
) -> None:
    env["status"] = "stopped"
    backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert env["control"] == []
    assert env["restored"][0]["storage"] is None
    assert env["restored"][0]["unprivileged"] is None
    assert env["key_sync"] == []


def test_run_restore_privileged_lxc_stays_privileged(env: dict[str, Any]) -> None:
    env["lxc_config"] = {}
    backup_service.run_restore_task(uuid.uuid4(), _restore_payload("lxc"))
    assert env["restored"][0]["unprivileged"] is False


def test_run_restore_failure_tries_to_power_the_machine_back_on(env: dict[str, Any]) -> None:
    env["restore_error"] = RuntimeError("restore failed")
    with pytest.raises(RuntimeError):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert env["control"] == ["stop", "start"]
    assert env["audits"][-1]["ok"] is False


def test_run_restore_failure_on_stopped_machine_does_not_start_it(env: dict[str, Any]) -> None:
    env["status"] = "stopped"
    env["restore_error"] = RuntimeError("restore failed")
    with pytest.raises(RuntimeError):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert env["control"] == []


def test_run_restore_forgets_ssh_host_key_before_start(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """還原把磁碟換回備份當時的樣子：開機前要清掉釘選的舊 host key。"""
    events: list = []
    restore_backup = backup_service.proxmox_service.restore_backup

    def _restore_with_event(*args: Any, **kwargs: Any) -> Any:
        events.append(("restore",))
        return restore_backup(*args, **kwargs)

    monkeypatch.setattr(
        backup_service.proxmox_service, "restore_backup", _restore_with_event
    )
    monkeypatch.setattr(
        backup_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action, **kw: events.append(("control", action)),
    )
    monkeypatch.setattr(
        reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: events.append(("host_key", vmid)),
    )

    backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))

    assert events == [
        ("control", "stop"),
        ("restore",),
        ("host_key", 101),
        ("control", "start"),
    ]


def test_run_restore_failure_does_not_forget_ssh_host_key(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """PVE 還原任務失敗時磁碟沒有被換掉，不可清掉釘選的 host key。"""
    forgotten: list[int] = []
    monkeypatch.setattr(
        reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: forgotten.append(vmid),
    )
    env["restore_error"] = RuntimeError("restore failed")
    with pytest.raises(RuntimeError):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert forgotten == []
    assert env["control"] == ["stop", "start"]


def test_run_restore_aborts_when_machine_is_in_recycle_bin(env: dict[str, Any]) -> None:
    env["trashed"] = True
    with pytest.raises(ConflictError):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert env["restored"] == []
    assert env["control"] == []
    assert env["audits"][-1]["ok"] is False


def test_run_restore_keeps_current_cpu_and_memory_specs(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """還原前 2 核 2048MB、備份裡是 8 核 16384MB：還原後、開機前要寫回還原前的規格。"""
    pve = backup_service.proxmox_service
    current: dict[str, Any] = {"cores": 2, "sockets": 1, "memory": 2048}
    restored: dict[str, Any] = {"cores": 8, "sockets": 1, "memory": 16384}
    calls = {"get_config": 0}
    updates: list[dict[str, Any]] = []

    def _get_config(node: str, vmid: int, rtype: str, **_kw: Any) -> dict[str, Any]:
        calls["get_config"] += 1
        # 第一次是還原前的記下來，之後是還原後的現況（update_config 寫回後跟著變）
        return dict(current if calls["get_config"] == 1 else restored)

    def _update_config(node: str, vmid: int, rtype: str, **params: Any) -> None:
        updates.append(params)
        restored.update(params)

    monkeypatch.setattr(pve, "get_config", _get_config)
    monkeypatch.setattr(pve, "update_config", _update_config)
    result = backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert updates == [{"cores": 2, "sockets": 1, "memory": 2048}]
    assert env["control"] == ["stop", "start"]
    assert result == {"vmid": 101}


def test_run_restore_fails_without_starting_when_spec_writeback_fails(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    pve = backup_service.proxmox_service
    calls = {"get_config": 0}

    def _get_config(node: str, vmid: int, rtype: str, **_kw: Any) -> dict[str, Any]:
        calls["get_config"] += 1
        return {"cores": 2, "memory": 2048} if calls["get_config"] == 1 else {
            "cores": 8,
            "memory": 16384,
        }

    def _update_config(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("config write rejected")

    monkeypatch.setattr(pve, "get_config", _get_config)
    monkeypatch.setattr(pve, "update_config", _update_config)
    with pytest.raises(RuntimeError, match="config write rejected"):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    # 還原做了，但規格沒寫回：不可開起來
    assert env["control"] == ["stop"]
    assert env["audits"][-1]["ok"] is False


# ─── 任務中心顯示 ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("task_type", "kind", "title"),
    [
        (backup_service.TASK_BACKUP, "resource_backup", "備份：VMID 101"),
        (backup_service.TASK_RESTORE, "resource_restore", "還原備份：VMID 101"),
    ],
)
def test_backup_tasks_show_up_as_their_own_job_kind(
    task_type: str, kind: str, title: str
) -> None:
    """沒登記種類的 task_type 會被當成範本任務顯示。"""
    from app.services.jobs import jobs_service

    record = TaskRecord(
        task_type=task_type,
        user_id=uuid.uuid4(),
        payload={"vmid": 101},
        status=TaskRecordStatus.running,
        created_at=CREATED_AT,
    )
    job = jobs_service._task_record_to_job(record)

    assert job.kind.value == kind
    assert job.title == title
    assert set(jobs_service._FETCHERS) == set(jobs_service._DETAIL_FETCHERS)
    assert job.kind in jobs_service._FETCHERS


def test_queue_handlers_are_registered_for_both_tasks() -> None:
    from app.infrastructure.queue import registered_functions
    from app.services.resource import tasks  # noqa: F401  註冊 handler

    names = {getattr(fn, "name", None) for fn in registered_functions()}
    assert {backup_service.TASK_BACKUP, backup_service.TASK_RESTORE} <= names


# ─── 機器刪除時的清理 ─────────────────────────────────────────────────────────


def test_purge_removes_every_skylab_backup_but_never_institutional_ones(
    env: dict[str, Any],
) -> None:
    """機器已不存在：前一台留下的 SkyLab 備份也一併清，機構的備份不碰。"""
    removed = backup_service.purge_backups_for_removed_machine(node="pve1", vmid=101)
    assert removed == 3
    assert set(env["deleted"]) == {
        OWN_OLD["volid"],
        OWN_NEW["volid"],
        PREVIOUS_OWNER["volid"],
    }


def test_purge_continues_after_a_failed_delete(env: dict[str, Any]) -> None:
    env["delete_fails"] = {OWN_OLD["volid"]}
    removed = backup_service.purge_backups_for_removed_machine(node="pve1", vmid=101)
    assert removed == 2
    assert OWN_OLD["volid"] not in env["deleted"]


def test_purge_is_a_noop_without_backup_storage(env: dict[str, Any]) -> None:
    env["storage"] = None
    assert backup_service.purge_backups_for_removed_machine(node="pve1", vmid=101) == 0
    assert env["deleted"] == []


def test_purge_never_raises(env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(node: str, storage: str, vmid: int) -> list:
        raise RuntimeError("PVE down")

    monkeypatch.setattr(backup_service.proxmox_service, "list_backups", _boom)
    assert backup_service.purge_backups_for_removed_machine(node="pve1", vmid=101) == 0


def test_purge_removed_machine_also_cleans_trash_only_storages(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """目前設定是 nas2，但回收桶裡的 volid 指向舊的 nas1：兩邊都要清。"""
    pve = backup_service.proxmox_service
    env["storage"] = "nas2"
    old_backup = _backup("nas1:backup/ct/101/old", f"skylab-backup:{TOKEN}", 90)
    queried: list[str] = []

    def _list(node: str, storage: str, vmid: int) -> list[dict[str, Any]]:
        queried.append(storage)
        return [old_backup] if storage == "nas1" else [OWN_OLD, OWN_NEW]

    monkeypatch.setattr(pve, "list_backups", _list)
    session = _Session(trashed_volids=("nas1:backup/ct/101/old",))
    removed = backup_service.purge_backups_for_removed_machine(
        node="pve1", vmid=101, session=session  # type: ignore[arg-type]
    )
    assert removed == 3
    assert set(queried) == {"nas2", "nas1"}
    assert set(env["deleted"]) == {
        OWN_OLD["volid"],
        OWN_NEW["volid"],
        old_backup["volid"],
    }


def test_trashed_backup_storages_recovers_session_after_query_error() -> None:
    """查詢出錯時只回滾這一步：同一個 session 之後仍能查詢與 commit。

    查詢執行前把同樣的 (resource_vmid, volid) 預備進 session：查詢前的
    自動 flush 會撞唯一約束。PostgreSQL 上這種錯誤會把交易中止，之後的
    收尾步驟（作廢申請、標記已消耗、commit）全都會失敗，所以查詢要包在
    savepoint 裡。重複列要在查詢執行前才預備：begin_nested 建立 savepoint
    時會先 flush 預備中的變更，提早預備的話錯誤會在 savepoint 外就發生。
    """
    from sqlalchemy import event

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            TrashedBackup(resource_vmid=101, volid="nas1:backup/ct/101/old")
        )
        session.commit()

        added: list[bool] = []

        def _add_duplicate(orm_execute_state: Any) -> None:
            if added:
                return
            added.append(True)
            session.add(
                TrashedBackup(resource_vmid=101, volid="nas1:backup/ct/101/old")
            )

        event.listen(session, "do_orm_execute", _add_duplicate)
        try:
            assert backup_service._trashed_backup_storages(101, session) == set()
        finally:
            event.remove(session, "do_orm_execute", _add_duplicate)
        assert len(session.exec(select(TrashedBackup)).all()) == 1
        session.commit()


def test_purge_logs_error_when_listing_backups_fails(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """列不出清單時備份檔會留在儲存空間上：要記 ERROR，不要只當一般警告。"""

    def _boom(node: str, storage: str, vmid: int) -> list:
        raise RuntimeError("PVE down")

    monkeypatch.setattr(backup_service.proxmox_service, "list_backups", _boom)
    with caplog.at_level(logging.ERROR, logger="app.services.resource.backup_service"):
        assert backup_service.purge_backups_for_removed_machine(node="pve1", vmid=101) == 0
    assert any(
        record.levelno == logging.ERROR and "Could not list backups" in record.getMessage()
        for record in caplog.records
    )


def test_purge_logs_error_when_a_delete_fails(
    env: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    env["delete_fails"] = {OWN_OLD["volid"]}
    with caplog.at_level(logging.ERROR, logger="app.services.resource.backup_service"):
        removed = backup_service.purge_backups_for_removed_machine(node="pve1", vmid=101)
    assert removed == 2
    assert any(
        record.levelno == logging.ERROR and "Failed to purge backup" in record.getMessage()
        for record in caplog.records
    )


def test_purge_report_returns_failures_for_unlistable_storage(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """列不出清單時失敗清單要帶 storage，呼叫端才留得下待重試紀錄。"""
    def _boom(node: str, storage: str, vmid: int) -> list:
        raise RuntimeError("PVE down")

    monkeypatch.setattr(backup_service.proxmox_service, "list_backups", _boom)
    removed, failures = backup_service.purge_backups_for_removed_machine_report(
        node="pve1", vmid=101
    )
    assert removed == 0
    assert failures == [{"storage": STORAGE}]


def test_purge_report_returns_failures_for_failed_deletes(env: dict[str, Any]) -> None:
    env["delete_fails"] = {OWN_OLD["volid"]}
    removed, failures = backup_service.purge_backups_for_removed_machine_report(
        node="pve1", vmid=101
    )
    assert removed == 2
    assert failures == [{"storage": STORAGE, "volid": OWN_OLD["volid"]}]


def test_record_pending_backup_purge_creates_a_retry_record() -> None:
    session = _Session()
    record = backup_service.record_pending_backup_purge(
        session=session,
        node="pve1",
        vmid=101,
        user_id=USER.id,
        failures=[{"storage": STORAGE, "volid": "x"}],
    )
    assert record is not None
    assert record.task_type == backup_service.TASK_PURGE_BACKUPS_RETRY
    assert record.status == TaskRecordStatus.queued
    assert record.payload == {
        "node": "pve1",
        "vmid": 101,
        "failures": [{"storage": STORAGE, "volid": "x"}],
        "attempts": 0,
    }
    assert session.added == [record]


def test_record_pending_backup_purge_dedupes_existing_record() -> None:
    existing = TaskRecord(
        task_type=backup_service.TASK_PURGE_BACKUPS_RETRY,
        user_id=USER.id,
        payload={"node": "pve1", "vmid": 101, "failures": [], "attempts": 0},
        status=TaskRecordStatus.queued,
    )
    session = _Session(records=[existing])
    assert (
        backup_service.record_pending_backup_purge(
            session=session,
            node="pve1",
            vmid=101,
            user_id=USER.id,
            failures=[{"storage": STORAGE}],
        )
        is existing
    )
    assert session.added == []


def _retry_record(**overrides: Any) -> TaskRecord:
    values: dict[str, Any] = {
        "task_type": backup_service.TASK_PURGE_BACKUPS_RETRY,
        "user_id": USER.id,
        "payload": {"node": "pve1", "vmid": 101, "failures": [], "attempts": 0},
        "status": TaskRecordStatus.queued,
    }
    values.update(overrides)
    return TaskRecord(**values)


def test_retry_pending_backup_purge_marks_succeeded_when_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: (3, []),
    )
    record = _retry_record()
    assert backup_service.retry_pending_backup_purge(_Session(), record) is True
    assert record.status == TaskRecordStatus.succeeded
    assert record.result == {"removed": 3}


def test_retry_pending_backup_purge_keeps_queued_while_failures_remain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        backup_service,
        "purge_backups_for_removed_machine_report",
        lambda **kw: (1, [{"storage": STORAGE}]),
    )
    record = _retry_record()
    assert backup_service.retry_pending_backup_purge(_Session(), record) is False
    assert record.status == TaskRecordStatus.queued
    assert record.payload["attempts"] == 1
    assert record.payload["failures"] == [{"storage": STORAGE}]


def test_record_pending_backup_purge_stores_owner_token(env: dict[str, Any]) -> None:
    """重試時資源列已刪，標記要趁現在存下來，才分得出舊主人的備份。"""
    record = backup_service.record_pending_backup_purge(
        session=_Session(),
        node="pve1",
        vmid=101,
        user_id=USER.id,
        failures=[{"storage": STORAGE, "volid": "x"}],
    )
    assert record is not None
    assert record.payload["owner_token"] == TOKEN


def test_retry_only_deletes_the_failed_volid_after_vmid_reuse(
    env: dict[str, Any],
) -> None:
    """VMID 已配給新機器：重試只刪失敗清單記下的那一份，不刪新機器的備份。"""
    new_machine = _backup(
        f"{STORAGE}:backup/ct/101/2026-12-01T00:00:00Z", "skylab-backup:1999999999", 300
    )
    env["backups"] = [OWN_OLD, new_machine, OWN_NEW]
    record = _retry_record(
        payload={
            "node": "pve1",
            "vmid": 101,
            "failures": [{"storage": STORAGE, "volid": OWN_OLD["volid"]}],
            "attempts": 0,
        }
    )
    assert backup_service.retry_pending_backup_purge(_Session(), record) is True
    assert env["deleted"] == [OWN_OLD["volid"]]
    assert record.status == TaskRecordStatus.succeeded


def test_retry_storage_only_failure_filters_by_owner_token(
    env: dict[str, Any],
) -> None:
    """只有 storage 的失敗：同一個 storage 上新機器的備份要留著。"""
    new_machine = _backup(
        f"{STORAGE}:backup/ct/101/2026-12-01T00:00:00Z", "skylab-backup:1999999999", 300
    )
    env["backups"] = [OWN_OLD, new_machine]
    record = _retry_record(
        payload={
            "node": "pve1",
            "vmid": 101,
            "failures": [{"storage": STORAGE}],
            "attempts": 0,
            "owner_token": TOKEN,
        }
    )
    assert backup_service.retry_pending_backup_purge(_Session(), record) is True
    assert env["deleted"] == [OWN_OLD["volid"]]


def test_retry_cleans_old_storage_recorded_in_failures(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """目前設定已換成 nas2，但失敗的是舊 storage nas1：重試要清 nas1。"""
    old_backup = _backup("nas1:backup/ct/101/old", f"skylab-backup:{TOKEN}", 90)
    new_machine = _backup("nas2:backup/ct/101/new", "skylab-backup:1999999999", 91)
    queried: list[str] = []

    def _list(node: str, storage: str, vmid: int) -> list[dict[str, Any]]:
        queried.append(storage)
        return [old_backup] if storage == "nas1" else [new_machine]

    monkeypatch.setattr(backup_service.proxmox_service, "list_backups", _list)
    record = _retry_record(
        payload={
            "node": "pve1",
            "vmid": 101,
            "failures": [{"storage": "nas1"}],
            "attempts": 0,
            "owner_token": TOKEN,
        }
    )
    assert backup_service.retry_pending_backup_purge(_Session(), record) is True
    assert queried == ["nas1"]
    assert env["deleted"] == [old_backup["volid"]]


def test_retry_storage_only_failure_cleans_previous_owners_but_not_newer(
    env: dict[str, Any],
) -> None:
    """只有 storage 的失敗：標記小於等於被刪機器的才刪，新機器的備份留著。"""
    new_machine = _backup(
        f"{STORAGE}:backup/ct/101/2026-12-01T00:00:00Z", "skylab-backup:1999999999", 300
    )
    env["backups"] = [PREVIOUS_OWNER, OWN_OLD, new_machine]
    record = _retry_record(
        payload={
            "node": "pve1",
            "vmid": 101,
            "failures": [{"storage": STORAGE}],
            "attempts": 0,
            "owner_token": TOKEN,
        }
    )
    assert backup_service.retry_pending_backup_purge(_Session(), record) is True
    assert set(env["deleted"]) == {PREVIOUS_OWNER["volid"], OWN_OLD["volid"]}
    assert new_machine["volid"] not in env["deleted"]


def test_retry_keeps_queued_when_failed_old_storage_still_unlistable(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """失敗的 storage 是舊的 oldnas：重試只問 oldnas，列不出來就留在佇列。"""
    queried: list[str] = []

    def _boom(node: str, storage: str, vmid: int) -> list:
        queried.append(storage)
        raise RuntimeError("old storage offline")

    monkeypatch.setattr(backup_service.proxmox_service, "list_backups", _boom)
    record = _retry_record(
        payload={
            "node": "pve1",
            "vmid": 101,
            "failures": [{"storage": "oldnas"}],
            "attempts": 0,
            "owner_token": TOKEN,
        }
    )
    assert backup_service.retry_pending_backup_purge(_Session(), record) is False
    assert queried == ["oldnas"]
    assert record.status == TaskRecordStatus.queued
    assert record.payload["failures"] == [{"storage": "oldnas"}]


def test_purge_report_counts_unreadable_storage_setting_as_failure(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """讀不到連線的備份 storage 設定不可當成沒有失敗。"""

    def _boom(node: str) -> Any:
        raise RuntimeError("connection registry down")

    monkeypatch.setattr(backup_service, "get_proxmox_settings_for_node", _boom)
    removed, failures = backup_service.purge_backups_for_removed_machine_report(
        node="pve1", vmid=101
    )
    assert removed == 0
    assert failures == [{"storage": "", "recheck": "current"}]


def test_purge_report_logs_error_with_node_when_storage_setting_unreadable(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """讀不到備份 storage 設定要記 ERROR，且訊息帶得上 vmid 與 node。"""

    def _boom(node: str) -> Any:
        raise RuntimeError("connection registry down")

    monkeypatch.setattr(backup_service, "get_proxmox_settings_for_node", _boom)
    with caplog.at_level(logging.ERROR, logger="app.services.resource.backup_service"):
        removed, failures = backup_service.purge_backups_for_removed_machine_report(
            node="pve1", vmid=101
        )
    assert removed == 0
    assert failures == [{"storage": "", "recheck": "current"}]
    assert any(
        record.levelno == logging.ERROR
        and "Could not read backup storage setting" in record.getMessage()
        and "vmid=101" in record.getMessage()
        and "node=pve1" in record.getMessage()
        for record in caplog.records
    )


def test_unreadable_storage_setting_leaves_a_pending_purge_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """讀不到設定時呼叫端拿到的失敗要留得下待重試紀錄。"""

    def _boom(node: str) -> Any:
        raise RuntimeError("connection registry down")

    monkeypatch.setattr(backup_service, "get_proxmox_settings_for_node", _boom)
    _removed, failures = backup_service.purge_backups_for_removed_machine_report(
        node="pve1", vmid=101
    )
    record = backup_service.record_pending_backup_purge(
        session=_Session(),
        node="pve1",
        vmid=101,
        user_id=USER.id,
        failures=failures,
        owner_token=TOKEN,
    )
    assert record is not None
    assert record.payload["failures"] == [{"storage": "", "recheck": "current"}]
    assert record.payload["owner_token"] == TOKEN


def test_purge_report_has_no_failure_when_no_backup_storage_configured(
    env: dict[str, Any],
) -> None:
    """沒設定備份 storage 是正常情況，不是失敗，不可留待重試紀錄。"""
    env["storage"] = None
    removed, failures = backup_service.purge_backups_for_removed_machine_report(
        node="pve1", vmid=101
    )
    assert removed == 0
    assert failures == []


def test_record_pending_backup_purge_returns_none_without_failures() -> None:
    assert (
        backup_service.record_pending_backup_purge(
            session=_Session(),
            node="pve1",
            vmid=101,
            user_id=USER.id,
            failures=[],
        )
        is None
    )


def test_retry_rechecks_storage_setting_and_only_deletes_owner_backups(
    env: dict[str, Any],
) -> None:
    """重試時設定讀得到：清相符的舊備份，不碰 VMID 已被新機器沿用的備份。"""
    new_machine = _backup(
        f"{STORAGE}:backup/ct/101/2026-12-01T00:00:00Z", "skylab-backup:1999999999", 300
    )
    env["backups"] = [OWN_OLD, new_machine]
    record = _retry_record(
        payload={
            "node": "pve1",
            "vmid": 101,
            "failures": [{"storage": "", "recheck": "current"}],
            "attempts": 0,
            "owner_token": TOKEN,
        }
    )
    assert backup_service.retry_pending_backup_purge(_Session(), record) is True
    assert env["deleted"] == [OWN_OLD["volid"]]
    assert record.status == TaskRecordStatus.succeeded


def test_retry_keeps_queued_when_storage_setting_still_unreadable(
    env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """重試時設定還是讀不到：記 ERROR、維持失敗，不可當成清乾淨。"""

    def _boom(node: str) -> Any:
        raise RuntimeError("connection registry down")

    monkeypatch.setattr(backup_service, "get_proxmox_settings_for_node", _boom)
    record = _retry_record(
        payload={
            "node": "pve1",
            "vmid": 101,
            "failures": [{"storage": "", "recheck": "current"}],
            "attempts": 0,
            "owner_token": TOKEN,
        }
    )
    with caplog.at_level(logging.ERROR, logger="app.services.resource.backup_service"):
        assert backup_service.retry_pending_backup_purge(_Session(), record) is False
    assert record.status == TaskRecordStatus.queued
    assert record.payload["failures"] == [{"storage": "", "recheck": "current"}]
    assert record.payload["attempts"] == 1
    assert env["deleted"] == []
    assert any(
        record.levelno == logging.ERROR
        and "Could not re-read backup storage setting" in record.getMessage()
        and "node=pve1" in record.getMessage()
        for record in caplog.records
    )


def test_retry_succeeds_when_storage_setting_reads_none(env: dict[str, Any]) -> None:
    """重試時讀得到但沒設定備份 storage：沒有目前的 storage 可清，算處理完。"""
    env["storage"] = None
    record = _retry_record(
        payload={
            "node": "pve1",
            "vmid": 101,
            "failures": [{"storage": "", "recheck": "current"}],
            "attempts": 0,
            "owner_token": TOKEN,
        }
    )
    assert backup_service.retry_pending_backup_purge(_Session(), record) is True
    assert record.status == TaskRecordStatus.succeeded
    assert record.result == {"removed": 0}


def test_retry_without_owner_token_deletes_nothing_for_rechecked_storage(
    env: dict[str, Any],
) -> None:
    """沒有被刪機器的建立時間標記時，重查到的 storage 一份都不刪。"""
    record = _retry_record(
        payload={
            "node": "pve1",
            "vmid": 101,
            "failures": [{"storage": "", "recheck": "current"}],
            "attempts": 0,
        }
    )
    assert backup_service.retry_pending_backup_purge(_Session(), record) is False
    assert env["deleted"] == []
    assert record.payload["failures"] == [{"storage": STORAGE}]


def test_record_pending_backup_purge_uses_passed_owner_token() -> None:
    """呼叫端在資源列刪掉之前傳入的擁有者代碼要直接存進待重試紀錄。"""
    record = backup_service.record_pending_backup_purge(
        session=_Session(),
        node="pve1",
        vmid=101,
        user_id=USER.id,
        failures=[{"storage": STORAGE}],
        owner_token=12345,
    )
    assert record is not None
    assert record.payload["owner_token"] == 12345


# ─── 還原等待逾時 ────────────────────────────────────────────────────────────


def test_restore_wait_budget_fits_the_arq_job_timeout() -> None:
    """停機 + 還原 + 開機（租約等待預設上限 300 秒）要小於 arq 的 3600 秒。"""
    total = (
        backup_service.STOP_WAIT_SECONDS
        + backup_service.RESTORE_WAIT_SECONDS
        + 300
    )
    assert total < 3600


def test_run_restore_timeout_does_not_restart_and_reports_still_running(
    env: dict[str, Any]
) -> None:
    """還原等待逾時不代表還原失敗：PVE 任務照跑，不可開機，也不可當成失敗的還原。"""
    env["restore_error"] = TimeoutError("PVE task did not finish within 3000s")
    with pytest.raises(TimeoutError, match="還原"):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert env["control"] == ["stop"]
    assert env["audits"][-1]["ok"] is False
    assert "may still be running on PVE" in env["audits"][-1]["detail"]


def test_run_restore_timeout_on_stopped_machine_does_not_start_it(
    env: dict[str, Any]
) -> None:
    env["status"] = "stopped"
    env["restore_error"] = TimeoutError("PVE task did not finish within 3000s")
    with pytest.raises(TimeoutError):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert env["control"] == []


def test_run_restore_timeout_records_followup_on_the_fence(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """逾時時把還原前規格與電源狀態寫進圍欄，worker 結束後對帳才接得手。"""
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        backup_service.operation_lease_service,
        "record_restore_followup",
        lambda **kw: recorded.append(kw) or True,
    )
    env["restore_error"] = TimeoutError("PVE task did not finish within 3000s")
    with pytest.raises(TimeoutError):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert len(recorded) == 1
    followup = recorded[0]["followup"]
    assert recorded[0]["vmid"] == 101
    assert followup["volid"] == _restore_payload("qemu")["volid"]
    assert followup["was_running"] is True
    assert followup["rtype"] == "qemu"


def _followup_env(monkeypatch: pytest.MonkeyPatch, *, status: str = "stopped") -> dict:
    events: list[tuple] = []
    monkeypatch.setattr(
        backup_service.proxmox_service,
        "sync_onboot",
        lambda node, vmid, rtype, action: events.append(("sync_onboot", action)),
    )
    monkeypatch.setattr(
        backup_service,
        "_restore_spec_params",
        lambda node, vmid, rtype, saved: events.append(("specs", saved)),
    )
    monkeypatch.setattr(
        backup_service,
        "_restore_recorded_credentials",
        lambda node, vmid, rtype, was_running, **kw: events.append(
            ("credentials", was_running)
        )
        or None,
    )
    monkeypatch.setattr(
        reset_service,
        "restore_gpus_after_rollback",
        lambda node, vmid, rtype: events.append(("gpu", vmid)) or None,
    )
    monkeypatch.setattr(
        backup_service,
        "_refresh_restored_firewall",
        lambda node, vmid, rtype, *args, **kw: events.append(("firewall", vmid))
        or None,
    )
    monkeypatch.setattr(backup_service, "_start_blocked_for_followup", lambda *a, **kw: False)
    monkeypatch.setattr(
        backup_service.proxmox_service,
        "get_status",
        lambda node, vmid, rtype: {"status": status},
    )
    monkeypatch.setattr(
        backup_service.proxmox_service,
        "control",
        lambda node, vmid, rtype, action, **kw: events.append(("control", action)),
    )
    monkeypatch.setattr(
        reset_service,
        "_sync_lxc_platform_key_after_start",
        lambda node, vmid, rtype: events.append(("key_sync", vmid)),
    )
    monkeypatch.setattr(
        reset_service,
        "forget_ssh_host_key_after_rollback",
        lambda vmid: events.append(("host_key", vmid)),
    )
    monkeypatch.setattr(backup_service, "_audit_task", lambda *a, **kw: None)
    return {"events": events}


def test_complete_timed_out_restore_stopped_machine_only_syncs_onboot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原本關機的機器：收尾只對齊 onboot，不開機。"""
    state = _followup_env(monkeypatch)
    backup_service.complete_timed_out_restore(
        node="pve1",
        vmid=101,
        rtype="qemu",
        followup={
            "was_running": False,
            "saved_specs": {"cores": 2},
            "volid": "nas1:backup/vm/101/x",
        },
    )
    assert state["events"] == [
        ("sync_onboot", "stop"),
        ("specs", {"cores": 2}),
        ("credentials", False),
        ("gpu", 101),
        ("firewall", 101),
        ("host_key", 101),
    ]


def test_complete_timed_out_restore_restarts_previously_running_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """原本在跑的機器：收尾做完才開機，並補 LXC 金鑰與密碼。"""
    state = _followup_env(monkeypatch, status="stopped")
    backup_service.complete_timed_out_restore(
        node="pve1",
        vmid=101,
        rtype="lxc",
        followup={"was_running": True, "saved_specs": {}, "volid": "v"},
    )
    assert state["events"] == [
        ("specs", {}),
        ("credentials", True),
        ("gpu", 101),
        ("firewall", 101),
        ("host_key", 101),
        ("control", "start"),
        ("key_sync", 101),
    ]


def test_complete_timed_out_restore_forgets_ssh_host_key_before_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """逾時收尾和正常還原一樣：開機前清掉釘選的舊 host key。"""
    state = _followup_env(monkeypatch, status="stopped")
    backup_service.complete_timed_out_restore(
        node="pve1",
        vmid=101,
        rtype="qemu",
        followup={"was_running": True, "saved_specs": {}, "volid": "v"},
    )
    events = state["events"]
    assert ("host_key", 101) in events
    assert events.index(("host_key", 101)) < events.index(("control", "start"))


def test_run_restore_stopped_machine_syncs_onboot_to_stop(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """原本關機的機器還原後，onboot 要對齊成 0，不要留備份當時的 1。"""
    env["status"] = "stopped"
    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        backup_service.proxmox_service,
        "sync_onboot",
        lambda node, vmid, rtype, action: calls.append((node, vmid, rtype, action)) or True,
    )
    backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert calls == [("pve1", 101, "qemu", "stop")]
    assert env["control"] == []


# ─── 還原後補回已記錄的憑證 ──────────────────────────────────────────────────


class _FakeLeaseSession:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.committed = False
        self.rolled_back = False

    def __enter__(self) -> _FakeLeaseSession:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True


def _credential_resource(**overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "login_password_pending_encrypted": None,
        "login_password_pending_hash": None,
        "login_password_encrypted": None,
        "login_password_hash": None,
        "ssh_public_key": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _restore_credentials(
    monkeypatch: pytest.MonkeyPatch,
    resource: SimpleNamespace,
    *,
    rtype: str = "qemu",
    was_running: bool = True,
    config: dict[str, Any] | None = None,
    update_error: Exception | None = None,
) -> tuple[str | None, _FakeLeaseSession, list[dict[str, Any]]]:
    session = _FakeLeaseSession()
    updates: list[dict[str, Any]] = []

    def _update_config(node: str, vmid: int, rtype_: str, **params: Any) -> None:
        if update_error is not None:
            raise update_error
        updates.append(params)

    monkeypatch.setattr(backup_service, "_open_lease_session", lambda: session)
    monkeypatch.setattr(
        backup_service.resource_repo,
        "get_resource_by_vmid",
        lambda **_kw: resource,
    )
    monkeypatch.setattr(
        backup_service.proxmox_service,
        "get_config",
        lambda *_args, **_kw: dict(config or {}),
    )
    monkeypatch.setattr(backup_service.proxmox_service, "update_config", _update_config)
    result = backup_service._restore_recorded_credentials(
        "pve1", 101, rtype, was_running=was_running  # type: ignore[arg-type]
    )
    return result, session, updates


def test_restore_recorded_credentials_qemu_writes_password_and_platform_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """備份之後重設過密碼、換過平台金鑰：還原後要寫回資料庫記錄的那組。"""
    result, _session, updates = _restore_credentials(
        monkeypatch,
        _credential_resource(
            login_password_encrypted=encrypt_value("Abc12345xy"),
            ssh_public_key="ssh-ed25519 AAAAplatform",
        ),
        config={"sshkeys": quote("ssh-ed25519 AAAAuser", safe="")},
    )
    assert result is None
    assert updates == [
        {"cipassword": "Abc12345xy"},
        {"sshkeys": quote("ssh-ed25519 AAAAuser\nssh-ed25519 AAAAplatform", safe="")},
    ]


def test_restore_recorded_credentials_qemu_writes_custom_password_hash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    digest = hash_login_password("Custom123!")
    result, _session, updates = _restore_credentials(
        monkeypatch, _credential_resource(login_password_hash=digest)
    )
    assert result is None
    assert updates == [{"cipassword": digest}]


def test_restore_recorded_credentials_qemu_windows_hash_is_not_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows 只收明文密碼：只有雜湊時不可把雜湊寫進 cipassword。"""
    result, _session, updates = _restore_credentials(
        monkeypatch,
        _credential_resource(login_password_hash=hash_login_password("Custom123!")),
        config={"ostype": "win11"},
    )
    assert result is not None
    assert updates == []


def test_restore_recorded_credentials_qemu_keeps_existing_platform_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _session, updates = _restore_credentials(
        monkeypatch,
        _credential_resource(
            login_password_encrypted=encrypt_value("Abc12345xy"),
            ssh_public_key="ssh-ed25519 AAAAplatform",
        ),
        config={"sshkeys": quote("ssh-ed25519 AAAAplatform", safe="")},
    )
    assert result is None
    assert updates == [{"cipassword": "Abc12345xy"}]


def test_restore_recorded_credentials_qemu_warns_when_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _session, _updates = _restore_credentials(
        monkeypatch,
        _credential_resource(login_password_encrypted=encrypt_value("Abc12345xy")),
        update_error=RuntimeError("PVE down"),
    )
    assert result is not None


def test_restore_recorded_credentials_lxc_stopped_queues_recorded_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """關機中的 LXC 還原後：已記錄的密碼複製到待套用欄位，下次開機補寫。"""
    recorded = encrypt_value("Abc12345xy")
    resource = _credential_resource(login_password_encrypted=recorded)
    result, session, _updates = _restore_credentials(
        monkeypatch, resource, rtype="lxc", was_running=False
    )
    assert result is None
    assert resource.login_password_pending_encrypted == recorded
    assert resource.login_password_pending_hash is None
    assert session.committed is True


def test_restore_recorded_credentials_lxc_running_is_left_to_start_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """執行中還原的 LXC 由開機後的同步補金鑰與密碼，這裡不查資料庫。"""

    def _boom() -> Any:
        raise AssertionError("_open_lease_session 不該被呼叫")

    monkeypatch.setattr(backup_service, "_open_lease_session", _boom)
    assert (
        backup_service._restore_recorded_credentials(
            "pve1", 101, "lxc", was_running=True
        )
        is None
    )


def test_restore_recorded_credentials_warns_when_database_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """讀不到資料庫記錄時要回傳警告，不可讓使用者以為憑證已恢復。"""
    monkeypatch.setattr(backup_service, "_open_lease_session", lambda: _FakeLeaseSession())

    def _boom(**_kw: Any) -> Any:
        raise RuntimeError("database down")

    monkeypatch.setattr(backup_service.resource_repo, "get_resource_by_vmid", _boom)
    assert (
        backup_service._restore_recorded_credentials(
            "pve1", 101, "qemu", was_running=True
        )
        is not None
    )
    assert (
        backup_service._restore_recorded_credentials(
            "pve1", 101, "lxc", was_running=False
        )
        is not None
    )


def test_restore_recorded_credentials_lxc_stopped_keeps_existing_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = _credential_resource(
        login_password_encrypted=encrypt_value("Abc12345xy"),
        login_password_pending_hash="$6$salt$hash",
    )
    result, session, _updates = _restore_credentials(
        monkeypatch, resource, rtype="lxc", was_running=False
    )
    assert result is None
    assert resource.login_password_pending_hash == "$6$salt$hash"
    assert session.committed is False


# ─── 還原後防火牆同步 ────────────────────────────────────────────────────────


def test_sync_restored_subnet_rules_applies_current_blocks_ssh_and_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.network import firewall_service

    calls: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        firewall_service,
        "_load_subnet_settings",
        lambda: (["10.9.0.0/24"], "10.10.0.2", "10.10.0.10"),
    )
    monkeypatch.setattr(
        firewall_service,
        "_apply_extra_block_rules",
        lambda node, vmid, rtype, blocks: calls.append(("blocks", blocks)) or {"errors": []},
    )
    monkeypatch.setattr(
        firewall_service,
        "_apply_platform_ssh_rule",
        lambda node, vmid, rtype, platform_ip: calls.append(("ssh", platform_ip)),
    )
    monkeypatch.setattr(
        firewall_service,
        "_apply_gateway_full_access_rule",
        lambda node, vmid, rtype, gateway_ip: calls.append(("gateway", gateway_ip)),
    )
    assert backup_service._sync_restored_subnet_rules("pve1", 101, "qemu") is None
    assert calls == [
        ("blocks", ["10.9.0.0/24"]),
        ("ssh", "10.10.0.10"),
        ("gateway", "10.10.0.2"),
    ]


def test_sync_restored_subnet_rules_warns_when_gateway_sync_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.network import firewall_service

    monkeypatch.setattr(
        firewall_service,
        "_load_subnet_settings",
        lambda: (["10.9.0.0/24"], "10.10.0.2", "10.10.0.10"),
    )
    monkeypatch.setattr(
        firewall_service,
        "_apply_extra_block_rules",
        lambda *_args: {"errors": []},
    )
    monkeypatch.setattr(
        firewall_service, "_apply_platform_ssh_rule", lambda *_args: "skipped"
    )

    def boom(*_args: Any) -> str:
        raise RuntimeError("gateway boom")

    monkeypatch.setattr(
        firewall_service, "_apply_gateway_full_access_rule", boom
    )
    result = backup_service._sync_restored_subnet_rules("pve1", 101, "qemu")
    assert result is not None and "gateway boom" in result


def test_sync_restored_subnet_rules_warns_when_blocks_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.network import firewall_service

    calls: list[str] = []
    monkeypatch.setattr(
        firewall_service,
        "_load_subnet_settings",
        lambda: (["10.9.0.0/24"], None, None),
    )
    monkeypatch.setattr(
        firewall_service,
        "_apply_extra_block_rules",
        lambda *_args: {"errors": [{"vmid": 101, "error": "rules.get failed"}]},
    )
    monkeypatch.setattr(
        firewall_service,
        "_apply_platform_ssh_rule",
        lambda *_args: calls.append("ssh") or "skipped",
    )
    monkeypatch.setattr(
        firewall_service,
        "_apply_gateway_full_access_rule",
        lambda *_args: calls.append("gateway") or "skipped",
    )
    result = backup_service._sync_restored_subnet_rules("pve1", 101, "qemu")
    assert result is not None and "rules.get failed" in result
    # 封鎖網段有錯誤時，後面的 SSH 與 Gateway 規則仍要套回來。
    assert calls == ["ssh", "gateway"]


def test_sync_restored_subnet_rules_continues_after_each_step_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.network import firewall_service

    calls: list[str] = []
    monkeypatch.setattr(
        firewall_service,
        "_load_subnet_settings",
        lambda: (["10.9.0.0/24"], "10.10.0.2", "10.10.0.10"),
    )

    def blocks_boom(*_args: Any) -> dict[str, Any]:
        calls.append("blocks")
        raise RuntimeError("blocks boom")

    def ssh_boom(*_args: Any) -> str:
        calls.append("ssh")
        raise RuntimeError("ssh boom")

    monkeypatch.setattr(firewall_service, "_apply_extra_block_rules", blocks_boom)
    monkeypatch.setattr(firewall_service, "_apply_platform_ssh_rule", ssh_boom)
    monkeypatch.setattr(
        firewall_service,
        "_apply_gateway_full_access_rule",
        lambda *_args: calls.append("gateway") or "skipped",
    )
    result = backup_service._sync_restored_subnet_rules("pve1", 101, "qemu")
    assert calls == ["blocks", "ssh", "gateway"]
    assert result is not None
    assert "blocks boom" in result
    assert "ssh boom" in result


def test_restore_published_service_rules_creates_missing_gateway_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.repositories import nat_rule as nat_repo
    from app.repositories import reverse_proxy as rp_repo
    from app.services.network import firewall_service

    created: list[dict[str, Any]] = []
    monkeypatch.setattr(backup_service, "Session", lambda *_args, **_kw: _FakeLeaseSession())
    monkeypatch.setattr(
        rp_repo,
        "list_rules_by_vmid",
        lambda _session, _vmid: [
            SimpleNamespace(internal_port=80),
            SimpleNamespace(internal_port=443),
        ],
    )
    monkeypatch.setattr(
        nat_repo,
        "list_rules_by_vmid",
        lambda _session, _vmid: [SimpleNamespace(internal_port=8080, protocol="udp")],
    )
    monkeypatch.setattr(
        firewall_service,
        "list_vm_firewall_rules_strict",
        lambda *_args: [{"comment": "SkyLab:gateway->101:80/tcp"}],
    )
    monkeypatch.setattr(
        firewall_service,
        "create_rule",
        lambda *args, **_kwargs: created.append(args[3]),
    )
    assert (
        backup_service._restore_published_service_rules("pve1", 101, "qemu") is None
    )
    assert {rule["comment"] for rule in created} == {
        "SkyLab:gateway->101:443/tcp",
        "SkyLab:gateway->101:8080/udp",
    }
    assert all(rule["type"] == "in" and rule["action"] == "ACCEPT" for rule in created)


def test_refresh_restored_firewall_combines_all_warnings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.network import (
        firewall_service,
        peer_rule_cleanup,
        removed_uplink,
    )

    monkeypatch.setattr(
        backup_service,
        "_refresh_restored_firewall",
        _REAL_REFRESH_RESTORED_FIREWALL,
    )
    monkeypatch.setattr(removed_uplink, "ensure_restored_machine", lambda *_args: True)
    monkeypatch.setattr(peer_rule_cleanup, "clean_restored_machine", lambda *_args: None)
    monkeypatch.setattr(firewall_service, "ensure_firewall_enabled", lambda *_args: True)
    monkeypatch.setattr(
        backup_service, "_sync_restored_subnet_rules", lambda *_args: "block-warning"
    )
    monkeypatch.setattr(
        backup_service,
        "_restore_published_service_rules",
        lambda *_args: "published-warning",
    )
    assert backup_service._refresh_restored_firewall("pve1", 101, "qemu") == (
        "block-warning\npublished-warning"
    )


# ─── 還原前防火牆快照 ────────────────────────────────────────────────────────


class _FakeFirewallState:
    """模擬 PVE 防火牆規則表：建立插在最上面、digest 隨整份規則表變。"""

    def __init__(self, rules: list[dict[str, Any]]) -> None:
        self.rules = [dict(rule) for rule in rules]

    def digest(self) -> str:
        text = repr([(sorted(rule.items())) for rule in self.rules])
        return "d" + str(sum(ord(char) for char in text))

    def listed(self) -> list[dict[str, Any]]:
        listed: list[dict[str, Any]] = []
        for index, rule in enumerate(self.rules):
            shown = {**rule, "pos": index, "digest": self.digest()}
            # 照真的 PVE：來源或目的是單一 IP 的規則，讀回來會多一個
            # 依位址推算的 ipversion（網段、CIDR 不算單一 IP）。
            for address_field in ("source", "dest"):
                value = rule.get(address_field)
                if isinstance(value, str):
                    try:
                        shown["ipversion"] = ipaddress.ip_address(value).version
                    except ValueError:
                        continue
                    break
            listed.append(shown)
        return listed


class _FakeFirewallRule:
    def __init__(self, state: _FakeFirewallState, pos: int) -> None:
        self._state = state
        self._pos = pos

    def delete(self, digest: str | None = None) -> None:
        if digest != self._state.digest():
            raise RuntimeError("digest mismatch")
        del self._state.rules[self._pos]

    def put(self, moveto: int | None = None, digest: str | None = None, **_kw: Any) -> None:
        if digest != self._state.digest():
            raise RuntimeError("digest mismatch")
        if moveto is None:
            return
        rule = self._state.rules.pop(self._pos)
        self._state.rules.insert(min(moveto, len(self._state.rules)), rule)


class _FakeFirewallRules:
    def __init__(self, state: _FakeFirewallState) -> None:
        self._state = state

    def get(self) -> list[dict[str, Any]]:
        return self._state.listed()

    def post(self, **fields: Any) -> None:
        # 照真的 PVE：新增規則的 API 不接受讀取時附上的欄位，值為 None
        # 的欄位也不該送。
        for forbidden in ("ipversion", "pos", "digest", "errors"):
            if forbidden in fields:
                raise RuntimeError(f"property {forbidden} is not defined in schema")
        if any(value is None for value in fields.values()):
            raise RuntimeError("None value is not defined in schema")
        self._state.rules.insert(0, dict(fields))

    def __call__(self, pos: int) -> _FakeFirewallRule:
        return _FakeFirewallRule(self._state, pos)


def _patch_firewall_state(
    monkeypatch: pytest.MonkeyPatch, state: _FakeFirewallState
) -> None:
    from app.services.network import firewall_service

    rules = _FakeFirewallRules(state)
    monkeypatch.setattr(
        firewall_service, "_firewall_api", lambda *_args: SimpleNamespace(rules=rules)
    )
    monkeypatch.setattr(
        firewall_service,
        "list_vm_firewall_rules_strict",
        lambda *_args: state.listed(),
    )


def test_restore_firewall_snapshot_removes_extra_and_restores_missing_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """還原前沒有的 SkyLab 入站規則要刪、還原前有而還原後不見的要補回，順序與還原前一致。"""
    custom = {
        "type": "in",
        "action": "ACCEPT",
        "source": "10.0.0.9",
        "proto": "tcp",
        "dport": "443",
        "enable": 1,
        "comment": "custom-https",
    }
    outgoing = {
        "type": "out",
        "action": "ACCEPT",
        "dest": "10.0.0.0/8",
        "enable": 1,
        "comment": "out-to-lan",
    }
    revived = {
        "type": "in",
        "action": "ACCEPT",
        "source": "10.0.0.102",
        "dest": "10.0.0.101",
        "proto": "tcp",
        "dport": "22",
        "enable": 1,
        "comment": "SkyLab:102->101:22/tcp",
    }
    state = _FakeFirewallState([revived, outgoing])
    _patch_firewall_state(monkeypatch, state)
    assert (
        backup_service._restore_firewall_snapshot("pve1", 101, "qemu", [custom, outgoing])
        is None
    )
    assert [rule["comment"] for rule in state.rules] == ["custom-https", "out-to-lan"]


def test_restore_firewall_snapshot_restores_removed_sky_lab_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """備份裡有、還原前已撤掉的入站規則還原後必須被刪掉。"""
    kept = {
        "type": "out",
        "action": "ACCEPT",
        "dest": "10.0.0.0/8",
        "enable": 1,
        "comment": "out-to-lan",
    }
    revived = {
        "type": "in",
        "action": "ACCEPT",
        "source": "10.0.0.102",
        "dest": "10.0.0.101",
        "proto": "tcp",
        "dport": "22",
        "enable": 1,
        "comment": "SkyLab:102->101:22/tcp",
    }
    state = _FakeFirewallState([revived, kept])
    _patch_firewall_state(monkeypatch, state)
    # 還原前的規則只有 kept：備份帶回來的 SkyLab 入站規則要刪掉
    assert backup_service._restore_firewall_snapshot("pve1", 101, "qemu", [kept]) is None
    assert [rule["comment"] for rule in state.rules] == ["out-to-lan"]


def test_capture_then_restore_firewall_snapshot_restores_ip_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """還原前記下的 IP 規則（讀回來帶 ipversion）要能補回來，否則只留警告。

    先真的用 _capture_pre_restore_firewall_rules 記下含
    SkyLab:102->101:22/tcp 的規則，再把規則表清空模擬還原把規則換掉，
    換回時要回傳 None 且規則（含 IP 來源與目的）補回原順序。
    """
    peer = {
        "type": "in",
        "action": "ACCEPT",
        "source": "10.0.0.102",
        "dest": "10.0.0.101",
        "proto": "tcp",
        "dport": "22",
        "enable": 1,
        "comment": "SkyLab:102->101:22/tcp",
    }
    outgoing = {
        "type": "out",
        "action": "ACCEPT",
        "dest": "10.0.0.0/8",
        "enable": 1,
        "comment": "out-to-lan",
    }
    state = _FakeFirewallState([peer, outgoing])
    _patch_firewall_state(monkeypatch, state)

    captured, warning = backup_service._capture_pre_restore_firewall_rules(
        "pve1", 101, "qemu"
    )
    assert warning is None
    assert captured == [peer, outgoing]
    # 記下的內容不可帶 PVE 讀取時附上的欄位，否則補回時 PVE 會拒收
    assert all(
        "ipversion" not in rule and "pos" not in rule and "digest" not in rule
        for rule in captured or []
    )

    # 還原把規則表整份換掉（這裡以清空代表）：換回要補回全部且不留警告
    state.rules.clear()
    assert (
        backup_service._restore_firewall_snapshot("pve1", 101, "qemu", captured or [])
        is None
    )
    assert state.rules == [peer, outgoing]


def test_restore_firewall_snapshot_filters_volatile_fields_from_desired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """desired 自帶 ipversion／pos／digest／errors 與 None 欄位時也要能補回。

    逾時收尾用的規則可能來自升版前寫進圍欄的 JSON：送出 POST 前要先
    濾掉這些欄位，否則 PVE 會回 400 並留下警告。
    """
    desired = {
        "type": "in",
        "action": "ACCEPT",
        "source": "10.0.0.102",
        "dest": "10.0.0.101",
        "proto": "tcp",
        "dport": "22",
        "enable": 1,
        "comment": "SkyLab:102->101:22/tcp",
        "ipversion": 4,
        "pos": 0,
        "digest": "stale",
        "errors": "stale",
        "log": None,
    }
    state = _FakeFirewallState([])
    _patch_firewall_state(monkeypatch, state)
    assert (
        backup_service._restore_firewall_snapshot("pve1", 101, "qemu", [desired])
        is None
    )
    assert state.rules == [
        {key: value for key, value in desired.items() if key not in {
            "ipversion", "pos", "digest", "errors", "log",
        }}
    ]


def test_capture_pre_restore_firewall_rules_warns_when_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """還原前讀不到規則不可猜：回傳警告，呼叫端照舊流程還原。"""
    from app.services.network import firewall_service

    def _boom(*_args: Any) -> list:
        raise RuntimeError("PVE down")

    monkeypatch.setattr(firewall_service, "list_vm_firewall_rules_strict", _boom)
    rules, warning = backup_service._capture_pre_restore_firewall_rules(
        "pve1", 101, "qemu"
    )
    assert rules is None
    assert warning is not None


def test_run_restore_timeout_records_pre_restore_firewall_rules(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """逾時收尾要帶還原前的防火牆規則，否則收尾換不回規則表。"""
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        backup_service.operation_lease_service,
        "record_restore_followup",
        lambda **kw: recorded.append(kw) or True,
    )
    monkeypatch.setattr(
        backup_service,
        "_capture_pre_restore_firewall_rules",
        lambda node, vmid, rtype: (
            [{"type": "in", "action": "ACCEPT", "comment": "kept"}],
            None,
        ),
    )
    env["restore_error"] = TimeoutError("PVE task did not finish within 3000s")
    with pytest.raises(TimeoutError):
        backup_service.run_restore_task(uuid.uuid4(), _restore_payload("qemu"))
    assert recorded[0]["followup"]["pre_restore_rules"] == [
        {"type": "in", "action": "ACCEPT", "comment": "kept"}
    ]
    assert recorded[0]["followup"]["pre_restore_warning"] is None
