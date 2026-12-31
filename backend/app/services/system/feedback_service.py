"""使用者回饋：送出（可附圖）、管理員清單、看附圖、標記已處理、刪除"""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from fastapi import UploadFile
from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import AppError, BadRequestError, ConflictError, NotFoundError
from app.models.audit_log import AuditAction
from app.models.base import get_datetime_utc
from app.models.user_feedback import (
    USER_FEEDBACK_ATTACHMENT_MAX_BYTES,
    USER_FEEDBACK_MAX_ATTACHMENTS,
    USER_FEEDBACK_TOTAL_ATTACHMENT_BYTES,
    USER_FEEDBACK_USER_DAILY_ATTACHMENT_BYTES,
    UserFeedback,
    UserFeedbackAttachment,
    UserFeedbackCategory,
    UserFeedbackStatus,
)
from app.repositories import user_feedback as feedback_repo
from app.schemas.user_feedback import (
    UserFeedbackAttachmentPublic,
    UserFeedbackCreate,
    UserFeedbackPublic,
    UserFeedbacksPublic,
)
from app.services.recycle_bin.core import mark_trashed
from app.services.user import audit_service
from app.utils.image_type import sniff_image_content_type

logger = logging.getLogger(__name__)

_READ_CHUNK_BYTES = 64 * 1024
# 每人附圖上限是滾動視窗：看的是最近這段時間內送出的回饋
_USER_ATTACHMENT_WINDOW = timedelta(hours=24)


@dataclass(frozen=True)
class FeedbackImage:
    """檢查過的附圖：類型由檔頭判定，不是上傳端自稱的"""

    content_type: str
    data: bytes


async def _read_capped(file: UploadFile) -> bytes:
    """邊讀邊算大小，超過上限立刻中止，不把過大的檔案整個讀進記憶體"""
    buffer = bytearray()
    while chunk := await file.read(_READ_CHUNK_BYTES):
        buffer.extend(chunk)
        if len(buffer) > USER_FEEDBACK_ATTACHMENT_MAX_BYTES:
            raise BadRequestError(
                t(
                    "feedback.image_too_large",
                    max_mb=USER_FEEDBACK_ATTACHMENT_MAX_BYTES // (1024 * 1024),
                )
            )
    return bytes(buffer)


async def read_images(files: Sequence[UploadFile]) -> list[FeedbackImage]:
    """讀進上傳的附圖並檢查張數、大小與格式；任何一張不合就整則退回"""
    try:
        if len(files) > USER_FEEDBACK_MAX_ATTACHMENTS:
            raise BadRequestError(
                t("feedback.too_many_images", max=USER_FEEDBACK_MAX_ATTACHMENTS)
            )
        images: list[FeedbackImage] = []
        for file in files:
            data = await _read_capped(file)
            content_type = sniff_image_content_type(data)
            if content_type is None:
                raise BadRequestError(t("feedback.image_unsupported"))
            images.append(FeedbackImage(content_type=content_type, data=data))
        return images
    finally:
        for file in files:
            await file.close()


def _visible_user(user: Any) -> Any:
    """帳號已刪除（軟刪除只設 deleted_at、資料列照舊）時視為不存在。

    user 表不套回收桶自動過濾，關聯仍載得到已刪除的人；只看關聯是否存在
    會把已刪除帳號的姓名與信箱照樣回傳，前端「已刪除的帳號」標示永遠不會出現。
    """
    if user is None or getattr(user, "deleted_at", None) is not None:
        return None
    return user


def _to_public(
    feedback: UserFeedback, attachments: Sequence[tuple[uuid.UUID, str]]
) -> UserFeedbackPublic:
    sender = _visible_user(feedback.user)
    resolver = _visible_user(feedback.resolved_by)
    return UserFeedbackPublic(
        id=feedback.id,
        user_id=feedback.user_id,
        user_email=sender.email if sender else None,
        user_full_name=sender.full_name if sender else None,
        category=feedback.category,
        content=feedback.content,
        attachments=[
            UserFeedbackAttachmentPublic(id=attachment_id, content_type=content_type)
            for attachment_id, content_type in attachments
        ],
        app_version=feedback.app_version,
        status=feedback.status,
        resolved_by_id=feedback.resolved_by_id,
        resolved_by_email=resolver.email if resolver else None,
        resolved_at=feedback.resolved_at,
        created_at=feedback.created_at,
    )


def _get_or_404(*, session: Session, feedback_id: uuid.UUID) -> UserFeedback:
    feedback = feedback_repo.get_feedback(session=session, feedback_id=feedback_id)
    if feedback is None:
        raise NotFoundError(t("feedback.not_found"))
    return feedback


def _public_or_404(*, session: Session, feedback_id: uuid.UUID) -> UserFeedbackPublic:
    """重新查一次再組回應：帶得到送出者／處理人的名字與附圖清單"""
    feedback = _get_or_404(session=session, feedback_id=feedback_id)
    refs = feedback_repo.list_attachment_refs(
        session=session, feedback_ids=[feedback.id]
    )
    return _to_public(feedback, refs.get(feedback.id, []))


def _check_attachment_budget(
    *, session: Session, user_id: uuid.UUID, incoming_bytes: int
) -> None:
    """附圖寫進主資料庫前的儲存量把關：全站已存總量、這個人最近 24 小時。

    送出端點的 Redis 節流在 Redis 連不上或 REDIS_ENABLED=false 時會放行，所以儲存量
    只靠這裡、以資料庫為準。先拿這個人的交易層級鎖再加總：同一個人同時送好幾則時會
    排隊，後面的看得到前面剛存的，不會一起穿過上限；鎖跟著這筆交易，到
    ``create_feedback`` 的 commit（或被退回時 session 關閉）才放掉。不同人之間不互鎖，
    全站總量最多被同一刻送出的幾則超過一點，當作軟上限。

    先看全站：空間滿了時「晚點再試」沒有用，要告訴送出的人先不附圖。
    """
    feedback_repo.lock_user_attachments(session=session, user_id=user_id)
    stored = feedback_repo.sum_attachment_bytes(session=session)
    if stored + incoming_bytes > USER_FEEDBACK_TOTAL_ATTACHMENT_BYTES:
        logger.error(
            "Feedback image storage is full: %s bytes stored + %s incoming exceeds "
            "the %s-byte limit; refused images from user %s. Delete old feedback on "
            "the User Feedback page (/feedback), then delete it permanently from the "
            "recycle bin (/recycle-bin) to free space",
            stored,
            incoming_bytes,
            USER_FEEDBACK_TOTAL_ATTACHMENT_BYTES,
            user_id,
        )
        raise ConflictError(t("feedback.attachments_storage_full"))
    used = feedback_repo.sum_user_attachment_bytes_since(
        session=session,
        user_id=user_id,
        since=get_datetime_utc() - _USER_ATTACHMENT_WINDOW,
    )
    if used + incoming_bytes > USER_FEEDBACK_USER_DAILY_ATTACHMENT_BYTES:
        # 跟 Redis 節流同一種 429：是「這段時間送太多」，過一陣子就會再有額度
        raise AppError(
            t(
                "feedback.attachments_daily_limit",
                max_mb=USER_FEEDBACK_USER_DAILY_ATTACHMENT_BYTES // (1024 * 1024),
            ),
            429,
        )


def create(
    *,
    session: Session,
    feedback_in: UserFeedbackCreate,
    user: Any,
    images: Sequence[FeedbackImage] = (),
) -> UserFeedbackPublic:
    # read_images 已經擋過張數；這裡再擋一次，直接呼叫 service 的人也繞不過
    if len(images) > USER_FEEDBACK_MAX_ATTACHMENTS:
        raise BadRequestError(
            t("feedback.too_many_images", max=USER_FEEDBACK_MAX_ATTACHMENTS)
        )
    # 純文字的回報不佔附圖空間，兩個上限都不看，也不拿鎖
    if images:
        _check_attachment_budget(
            session=session,
            user_id=user.id,
            incoming_bytes=sum(len(image.data) for image in images),
        )
    feedback = UserFeedback(
        user_id=user.id,
        category=feedback_in.category,
        content=feedback_in.content,
        app_version=feedback_in.app_version or None,
        status=UserFeedbackStatus.open,
        created_at=get_datetime_utc(),
    )
    attachments = [
        UserFeedbackAttachment(
            feedback_id=feedback.id,
            position=position,
            content_type=image.content_type,
            data=image.data,
        )
        for position, image in enumerate(images)
    ]
    feedback = feedback_repo.create_feedback(
        session=session, feedback=feedback, attachments=attachments
    )
    return _public_or_404(session=session, feedback_id=feedback.id)


def list_all(
    *,
    session: Session,
    skip: int = 0,
    limit: int = 100,
    status: UserFeedbackStatus | None = None,
    category: UserFeedbackCategory | None = None,
) -> UserFeedbacksPublic:
    rows, count = feedback_repo.list_feedback(
        session=session, skip=skip, limit=limit, status=status, category=category
    )
    refs = feedback_repo.list_attachment_refs(
        session=session, feedback_ids=[row.id for row in rows]
    )
    return UserFeedbacksPublic(
        data=[_to_public(row, refs.get(row.id, [])) for row in rows], count=count
    )


def get_attachment(
    *, session: Session, feedback_id: uuid.UUID, attachment_id: uuid.UUID
) -> UserFeedbackAttachment:
    """單張附圖（含圖片內容）；回饋或附圖不存在都是 404"""
    # 附圖查詢不經過回饋那張表：先確認回饋本身還看得到（不在資源回收桶裡）
    _get_or_404(session=session, feedback_id=feedback_id)
    attachment = feedback_repo.get_attachment(
        session=session, feedback_id=feedback_id, attachment_id=attachment_id
    )
    if attachment is None:
        raise NotFoundError(t("feedback.attachment_not_found"))
    return attachment


def update_status(
    *,
    session: Session,
    feedback_id: uuid.UUID,
    status: UserFeedbackStatus,
    reviewer: Any,
) -> UserFeedbackPublic:
    """標記已處理（記下是誰、何時）；改回 open 時清掉處理紀錄"""
    feedback = _get_or_404(session=session, feedback_id=feedback_id)
    feedback.status = status
    if status == UserFeedbackStatus.resolved:
        feedback.resolved_by_id = reviewer.id
        feedback.resolved_at = get_datetime_utc()
    else:
        feedback.resolved_by_id = None
        feedback.resolved_at = None
    feedback_repo.save_feedback(session=session, feedback=feedback)
    return _public_or_404(session=session, feedback_id=feedback_id)


def delete(*, session: Session, feedback_id: uuid.UUID, actor_id: uuid.UUID) -> None:
    """管理員按刪除：回饋連同附圖移到資源回收桶，30 天內可還原。

    附圖仍佔全站的儲存量，要到永久刪除才會騰出空間。
    """
    feedback = _get_or_404(session=session, feedback_id=feedback_id)
    mark_trashed(feedback, actor_id=actor_id)
    session.add(feedback)
    audit_service.log_action(
        session=session,
        user_id=actor_id,
        action=AuditAction.recycle_bin_trash,
        details=f"Moved user feedback {feedback.id} to the recycle bin",
        commit=False,
    )
    session.commit()


def purge(*, session: Session, feedback: UserFeedback) -> None:
    """真正刪除回饋，附圖一起刪（回收桶的永久刪除與到期清除）"""
    feedback_repo.delete_feedback(session=session, feedback=feedback)
