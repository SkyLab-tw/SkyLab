"""回收桶：機器（VM／LXC）與機器的備份。"""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta, timezone

from sqlmodel import Session

from app.core.i18n import t
from app.models import Resource, TrashedBackup, User
from app.services.governance.lifecycle_policy import held_until
from app.services.recycle_bin.core import TrashKind
from app.services.recycle_bin.rows import RowTrashHandler
from app.services.resource import backup_service, deletion_service, machine_trash


class MachineHandler(RowTrashHandler[Resource]):
    """機器整台留在 PVE 上；還原不會自動開機，永久刪除走平常的刪除佇列。"""

    kind = TrashKind.resource
    model = Resource

    def parse_id(self, item_id: str) -> int:
        return int(item_id)

    def format_id(self, row: Resource) -> str:
        return str(row.vmid)

    def describe(self, session: Session, row: Resource) -> tuple[str, str | None]:
        vmid_label = f"VMID {row.vmid}"
        name = (row.trash_snapshot or {}).get("name") or vmid_label
        detail = vmid_label
        if row.trashed_by_id != row.user_id:
            # 替別人刪的（老師刪學生的課堂機、管理員刪使用者的機器）：標出是誰的
            owner = session.get(User, row.user_id)
            if owner is not None:
                detail = f"{vmid_label} · {owner.full_name or owner.email}"
        return str(name), detail

    def restore(self, session: Session, item_id: str, *, actor_id: uuid.UUID) -> None:
        # 先鎖住重讀確認還在回收桶裡（永久刪除用同一把列鎖）。還原
        # 內部讀設定時可能 commit 放鎖，所以 restore_machine_to_user
        # 還會在讀設定之後再鎖一次，那次才是最後的確認
        resource = machine_trash.lock_trashed_machine(
            session=session, resource=self._require(session, item_id)
        )
        machine_trash.restore_machine_to_user(session=session, resource=resource)

    def restore_notice(self, session: Session, item_id: str) -> str | None:
        """剛還原的機器如果不延期很快就會被永久刪除，要跟使用者說的話；其他的回 None。

        兩種情況：已經到期（重新給了一段寬限期），以及還沒到期、但剩的時間不夠反應
        （還原時補足到到期前通知的天數）。
        """
        row = session.get(Resource, self.parse_id(item_id))
        if row is None:
            return None
        now = datetime.now(timezone.utc)
        deadline = machine_trash.restored_deletion_deadline(
            session=session, resource=row, now=now
        )
        if deadline is None:
            return None
        expired = (
            held_until(
                expiry_date=row.expiry_date,
                scheduled_deletion_at=row.scheduled_deletion_at,
                now=now,
            )
            is not None
        )
        return t(
            "recycleBin.restoredExpired"
            if expired
            else "recycleBin.restoredExpiringSoon",
            expiry_date=row.expiry_date,
            days=math.ceil((deadline - now) / timedelta(days=1)),
        )

    def hard_delete(
        self, session: Session, row: Resource, *, actor_id: uuid.UUID | None
    ) -> None:
        deletion_service.purge_trashed_machine(
            session=session, resource=row, actor_id=actor_id
        )


class BackupHandler(RowTrashHandler[TrashedBackup]):
    """備份檔留在 PVE 的備份儲存上，``trashed_backups`` 記哪一份在回收桶。"""

    kind = TrashKind.backup
    model = TrashedBackup

    def describe(self, session: Session, row: TrashedBackup) -> tuple[str, str | None]:
        filename = row.volid.rsplit("/", 1)[-1]
        vmid_label = f"VMID {row.resource_vmid}"
        if row.description:
            return row.description, f"{vmid_label} · {filename}"
        return filename, vmid_label

    def restore(self, session: Session, item_id: str, *, actor_id: uuid.UUID) -> None:
        backup_service.restore_trashed_backup(session, self._require(session, item_id))
        session.flush()

    def hard_delete(
        self, session: Session, row: TrashedBackup, *, actor_id: uuid.UUID | None
    ) -> None:
        backup_service.purge_backup(session=session, row=row, actor_id=actor_id)


__all__ = ["BackupHandler", "MachineHandler"]
