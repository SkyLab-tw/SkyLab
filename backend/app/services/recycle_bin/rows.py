"""資料列型回收桶項目的共用骨架。

大部分類別都是「一張資料表的一列」：列出、找單筆、還原時拿掉標記的寫法都一樣，
各類只要說明三件事：怎麼顯示（``describe``）、能不能放回去（``check_restore``）、
真正刪除怎麼做（``hard_delete``，呼叫該功能原本的刪除程式）。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Generic, TypeVar

from sqlmodel import Session, col, select

from app.models.trash import get_with_trashed, with_trashed
from app.services.recycle_bin.core import (
    TrashEntry,
    TrashKind,
    aware,
    clear_trashed,
)

M = TypeVar("M")


class RowTrashHandler(Generic[M]):
    kind: TrashKind
    model: type[M]

    # ── 各類自己實作 ────────────────────────────────────────────────────────

    def describe(self, session: Session, row: M) -> tuple[str, str | None]:
        """回傳 (名稱, 補充說明)。"""
        raise NotImplementedError

    def check_restore(self, session: Session, row: M) -> None:
        """放不回去就拋 ConflictError；預設沒有限制。"""

    def after_restore(self, session: Session, row: M) -> None:
        """標記拿掉之後、commit 之前要一起做的事；預設沒有。"""

    def hard_delete(
        self, session: Session, row: M, *, actor_id: uuid.UUID | None
    ) -> None:
        """真正刪除（自己 commit）。進來時這一列仍帶著回收桶標記。"""
        raise NotImplementedError

    def parse_id(self, item_id: str) -> Any:
        return uuid.UUID(item_id)

    def format_id(self, row: M) -> str:
        return str(row.id)  # type: ignore[attr-defined]

    # ── 共用 ────────────────────────────────────────────────────────────────

    def trashed_row(self, session: Session, item_id: str) -> M | None:
        try:
            ident = self.parse_id(item_id)
        except (ValueError, TypeError):
            return None
        row = get_with_trashed(session, self.model, ident)
        if row is None or row.trashed_at is None:  # type: ignore[attr-defined]
            return None
        return row

    def _entry(self, session: Session, row: M) -> TrashEntry:
        name, detail = self.describe(session, row)
        return TrashEntry(
            kind=self.kind,
            item_id=self.format_id(row),
            name=name,
            detail=detail,
            trashed_at=aware(row.trashed_at),  # type: ignore[attr-defined]
            trashed_by_id=row.trashed_by_id,  # type: ignore[attr-defined]
        )

    def list_entries(
        self,
        session: Session,
        *,
        trashed_by: uuid.UUID | None = None,
        trashed_before: datetime | None = None,
    ) -> list[TrashEntry]:
        trashed_at = col(self.model.trashed_at)  # type: ignore[attr-defined]
        statement = select(self.model).where(trashed_at.is_not(None))
        if trashed_by is not None:
            statement = statement.where(
                col(self.model.trashed_by_id) == trashed_by  # type: ignore[attr-defined]
            )
        if trashed_before is not None:
            statement = statement.where(trashed_at <= trashed_before)
        rows = session.exec(with_trashed(statement.order_by(trashed_at.desc()))).all()
        return [self._entry(session, row) for row in rows]

    def get_entry(self, session: Session, item_id: str) -> TrashEntry | None:
        row = self.trashed_row(session, item_id)
        return None if row is None else self._entry(session, row)

    def restore(self, session: Session, item_id: str, *, actor_id: uuid.UUID) -> None:
        row = self._require(session, item_id)
        self.check_restore(session, row)
        clear_trashed(row)
        session.add(row)
        self.after_restore(session, row)
        session.flush()

    def restore_notice(self, session: Session, item_id: str) -> str | None:
        """還原並提交之後，要另外提醒使用者去處理的事；預設沒有。"""
        return None

    def purge(
        self, session: Session, item_id: str, *, actor_id: uuid.UUID | None
    ) -> None:
        self.hard_delete(session, self._require(session, item_id), actor_id=actor_id)

    def _require(self, session: Session, item_id: str) -> M:
        from app.core.i18n import t
        from app.exceptions import NotFoundError

        row = self.trashed_row(session, item_id)
        if row is None:
            raise NotFoundError(t("recycleBin.itemNotFound"))
        return row


__all__ = ["RowTrashHandler"]
