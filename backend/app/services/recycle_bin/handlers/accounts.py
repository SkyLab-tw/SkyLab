"""回收桶：使用者帳號、使用者群組、意見回饋。"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlmodel import Session, col, select

from app.models import User, UserFeedback, UserGroup
from app.services.recycle_bin.core import TrashEntry, TrashKind, aware
from app.services.recycle_bin.rows import RowTrashHandler
from app.services.system import feedback_service
from app.services.user import avatar_service, user_group_service, user_service

_FEEDBACK_NAME_CHARS = 60


class UserGroupHandler(RowTrashHandler[UserGroup]):
    kind = TrashKind.user_group
    model = UserGroup

    def describe(self, session: Session, row: UserGroup) -> tuple[str, str | None]:
        return row.name, None

    def check_restore(self, session: Session, row: UserGroup) -> None:
        user_group_service.ensure_restorable(session, row)

    def hard_delete(
        self, session: Session, row: UserGroup, *, actor_id: uuid.UUID | None
    ) -> None:
        user_group_service.purge_group(session=session, group=row, actor_id=actor_id)


class FeedbackHandler(RowTrashHandler[UserFeedback]):
    kind = TrashKind.feedback
    model = UserFeedback

    def describe(self, session: Session, row: UserFeedback) -> tuple[str, str | None]:
        text = " ".join(row.content.split())
        name = (
            text
            if len(text) <= _FEEDBACK_NAME_CHARS
            else f"{text[:_FEEDBACK_NAME_CHARS]}…"
        )
        author = session.get(User, row.user_id) if row.user_id is not None else None
        return name, (author.full_name or author.email) if author is not None else None

    def hard_delete(
        self, session: Session, row: UserFeedback, *, actor_id: uuid.UUID | None
    ) -> None:
        feedback_service.purge(session=session, feedback=row)


class UserHandler:
    """使用者帳號。

    刪除帳號本來就只是標記（``deleted_at``），資料列一直留著，所以這一類不是
    「隱藏的資料列」：在回收桶裡＝``trashed_at`` 有值，代表 30 天內還能還原。
    離開回收桶（永久刪除、到期）只是拿掉這個記號，帳號維持已刪除。
    """

    kind = TrashKind.user

    def _entry(self, user: User) -> TrashEntry:
        assert user.trashed_at is not None
        return TrashEntry(
            kind=self.kind,
            item_id=str(user.id),
            name=user.full_name or user.email,
            detail=user.email if user.full_name else None,
            trashed_at=aware(user.trashed_at),
            trashed_by_id=user.trashed_by_id,
        )

    def _trashed(self, session: Session, item_id: str) -> User | None:
        try:
            ident = uuid.UUID(item_id)
        except (ValueError, TypeError):
            return None
        user = session.get(User, ident)
        if user is None or user.trashed_at is None or user.deleted_at is None:
            return None
        return user

    def _require(self, session: Session, item_id: str) -> User:
        from app.core.i18n import t
        from app.exceptions import NotFoundError

        user = self._trashed(session, item_id)
        if user is None:
            raise NotFoundError(t("recycleBin.itemNotFound"))
        return user

    def list_entries(
        self,
        session: Session,
        *,
        trashed_by: uuid.UUID | None = None,
        trashed_before: datetime | None = None,
    ) -> list[TrashEntry]:
        statement = select(User).where(col(User.trashed_at).is_not(None))
        if trashed_by is not None:
            statement = statement.where(User.trashed_by_id == trashed_by)
        if trashed_before is not None:
            statement = statement.where(col(User.trashed_at) <= trashed_before)
        rows = session.exec(statement.order_by(col(User.trashed_at).desc())).all()
        return [self._entry(user) for user in rows]

    def get_entry(self, session: Session, item_id: str) -> TrashEntry | None:
        user = self._trashed(session, item_id)
        return None if user is None else self._entry(user)

    def _lock_and_recheck(self, session: Session, user: User) -> None:
        """上鎖重新讀取後再確認還在回收桶。

        和刪除、更新共用 user 列鎖，免得和同時進行的帳號修改互相蓋掉。等鎖期間
        帳號可能已經被另一個請求還原或永久刪除：還原時 ``trash_was_active``
        已經被清成 None，照舊執行會把帳號寫成停用；永久刪除後照舊執行會把已
        刪除的帳號以停用狀態重新出現。所以重讀之後還要再檢查一次。
        """
        from app.core.i18n import t
        from app.exceptions import NotFoundError

        session.refresh(user, with_for_update={"key_share": True})
        if user.trashed_at is None or user.deleted_at is None:
            raise NotFoundError(t("recycleBin.itemNotFound"))

    def restore(self, session: Session, item_id: str, *, actor_id: uuid.UUID) -> None:
        user = self._require(session, item_id)
        self._lock_and_recheck(session, user)
        user_service.restore_deleted_user(session=session, user=user)
        session.flush()

    def restore_notice(self, session: Session, item_id: str) -> str | None:
        return None

    def purge(
        self, session: Session, item_id: str, *, actor_id: uuid.UUID | None
    ) -> None:
        user = self._require(session, item_id)
        self._lock_and_recheck(session, user)
        user_id = user.id
        user_service.forget_deleted_user(session=session, user=user, actor_id=actor_id)
        session.commit()
        # 不能再還原了，頭像檔才刪；先 commit，免得檔案刪了帳號卻還能還原
        avatar_service.delete_avatar_files(user_id)


__all__ = ["FeedbackHandler", "UserGroupHandler", "UserHandler"]
