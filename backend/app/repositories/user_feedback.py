"""使用者回饋資料存取"""

import uuid
from collections.abc import Sequence

from sqlalchemy import delete, func
from sqlalchemy.orm import selectinload
from sqlmodel import Session, col, select

from app.models.user_feedback import (
    UserFeedback,
    UserFeedbackAttachment,
    UserFeedbackCategory,
    UserFeedbackStatus,
)


def create_feedback(
    *,
    session: Session,
    feedback: UserFeedback,
    attachments: Sequence[UserFeedbackAttachment] = (),
) -> UserFeedback:
    """回饋與附圖同一筆交易寫入：圖沒存成功就整則不算送出"""
    session.add(feedback)
    # 兩張表之間沒有 ORM 關聯，flush 順序不保證；先把回饋寫進去，附圖的外鍵才對得上
    session.flush()
    for attachment in attachments:
        session.add(attachment)
    session.commit()
    session.refresh(feedback)
    return feedback


def get_feedback(*, session: Session, feedback_id: uuid.UUID) -> UserFeedback | None:
    statement = (
        select(UserFeedback)
        .options(selectinload(UserFeedback.user))
        .options(selectinload(UserFeedback.resolved_by))
        .where(UserFeedback.id == feedback_id)
    )
    return session.exec(statement).first()


def list_feedback(
    *,
    session: Session,
    skip: int = 0,
    limit: int = 100,
    status: UserFeedbackStatus | None = None,
    category: UserFeedbackCategory | None = None,
) -> tuple[list[UserFeedback], int]:
    """管理員清單：新到舊，可依狀態、類型篩選；回傳當頁與總數"""
    filters = []
    if status is not None:
        filters.append(UserFeedback.status == status)
    if category is not None:
        filters.append(UserFeedback.category == category)

    count_statement = select(func.count()).select_from(UserFeedback)
    for f in filters:
        count_statement = count_statement.where(f)
    count = session.exec(count_statement).one()

    statement = (
        select(UserFeedback)
        .options(selectinload(UserFeedback.user))
        .options(selectinload(UserFeedback.resolved_by))
        .order_by(UserFeedback.created_at.desc())
    )
    for f in filters:
        statement = statement.where(f)
    statement = statement.offset(skip).limit(limit)
    return list(session.exec(statement).all()), count


def list_attachment_refs(
    *, session: Session, feedback_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[tuple[uuid.UUID, str]]]:
    """每則回饋的附圖 ``(id, content_type)``，依 position 排好。

    只選這幾個欄位、不載入整個物件：圖片內容一張可以到幾 MB，列清單時不能跟著讀出來。
    """
    if not feedback_ids:
        return {}
    statement = (
        select(
            UserFeedbackAttachment.feedback_id,
            UserFeedbackAttachment.id,
            UserFeedbackAttachment.content_type,
        )
        .where(col(UserFeedbackAttachment.feedback_id).in_(feedback_ids))
        .order_by(
            col(UserFeedbackAttachment.feedback_id),
            col(UserFeedbackAttachment.position),
        )
    )
    refs: dict[uuid.UUID, list[tuple[uuid.UUID, str]]] = {}
    for feedback_id, attachment_id, content_type in session.exec(statement).all():
        refs.setdefault(feedback_id, []).append((attachment_id, content_type))
    return refs


def get_attachment(
    *, session: Session, feedback_id: uuid.UUID, attachment_id: uuid.UUID
) -> UserFeedbackAttachment | None:
    """單張附圖（含圖片內容）；兩個 id 要對得上，不能拿別則回饋的網址讀"""
    statement = select(UserFeedbackAttachment).where(
        UserFeedbackAttachment.id == attachment_id,
        UserFeedbackAttachment.feedback_id == feedback_id,
    )
    return session.exec(statement).first()


def count_open_feedback(*, session: Session) -> int:
    statement = (
        select(func.count())
        .select_from(UserFeedback)
        .where(UserFeedback.status == UserFeedbackStatus.open)
    )
    return session.exec(statement).one()


def save_feedback(*, session: Session, feedback: UserFeedback) -> UserFeedback:
    session.add(feedback)
    session.commit()
    session.refresh(feedback)
    return feedback


def delete_feedback(*, session: Session, feedback: UserFeedback) -> None:
    # 資料庫的 ON DELETE CASCADE 也會刪附圖；這裡明確先刪，不依賴外鍵有沒有被強制執行
    session.exec(
        delete(UserFeedbackAttachment).where(
            col(UserFeedbackAttachment.feedback_id) == feedback.id
        )
    )
    session.delete(feedback)
    session.commit()
