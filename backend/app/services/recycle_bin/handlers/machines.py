"""回收桶：機器（VM／LXC）與機器的備份。"""

from __future__ import annotations

import uuid

from sqlmodel import Session

from app.models import Resource, TrashedBackup, User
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
        machine_trash.restore_machine(
            session=session, resource=self._require(session, item_id)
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
