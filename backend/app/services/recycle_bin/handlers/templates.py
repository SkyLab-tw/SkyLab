"""回收桶：範本與範本附件。"""

from __future__ import annotations

import uuid

from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import ConflictError, NotFoundError
from app.models import TemplateAttachment, VMTemplate, VMTemplateStatus
from app.models.trash import get_with_trashed
from app.services.recycle_bin.core import TrashKind
from app.services.recycle_bin.rows import RowTrashHandler
from app.services.template import template_service


class TemplateHandler(RowTrashHandler[VMTemplate]):
    """範本的母機留在 PVE 上；永久刪除才排進 PVE 的刪除工作。"""

    kind = TrashKind.template
    model = VMTemplate

    def describe(self, session: Session, row: VMTemplate) -> tuple[str, str | None]:
        return row.name, f"VMID {row.pve_vmid}"

    def check_restore(self, session: Session, row: VMTemplate) -> None:
        if row.status == VMTemplateStatus.deleted:
            raise NotFoundError(t("recycleBin.itemNotFound"))
        if template_service._has_active_task(
            session, row.id, (template_service.TASK_DELETE,)
        ):
            raise ConflictError(t("template.deleteInProgress"))

    def hard_delete(
        self, session: Session, row: VMTemplate, *, actor_id: uuid.UUID | None
    ) -> None:
        template_service.purge_template(
            session=session, template=row, actor_id=actor_id
        )


class TemplateAttachmentHandler(RowTrashHandler[TemplateAttachment]):
    kind = TrashKind.template_attachment
    model = TemplateAttachment

    def describe(
        self, session: Session, row: TemplateAttachment
    ) -> tuple[str, str | None]:
        template = get_with_trashed(session, VMTemplate, row.template_id)
        return row.filename, template.name if template is not None else None

    def check_restore(self, session: Session, row: TemplateAttachment) -> None:
        template_service.ensure_attachment_restorable(session, row)

    def hard_delete(
        self, session: Session, row: TemplateAttachment, *, actor_id: uuid.UUID | None
    ) -> None:
        template_service.purge_attachment(session, row)


__all__ = ["TemplateAttachmentHandler", "TemplateHandler"]
