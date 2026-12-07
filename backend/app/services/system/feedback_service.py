"""使用者回饋：送出（可附圖）、管理員清單、看附圖、標記已處理、刪除"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from fastapi import UploadFile
from sqlmodel import Session

from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError
from app.models.base import get_datetime_utc
from app.models.user_feedback import (
    USER_FEEDBACK_ATTACHMENT_MAX_BYTES,
    USER_FEEDBACK_MAX_ATTACHMENTS,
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
from app.utils.image_type import sniff_image_content_type

_READ_CHUNK_BYTES = 64 * 1024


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


def _to_public(
    feedback: UserFeedback, attachments: Sequence[tuple[uuid.UUID, str]]
) -> UserFeedbackPublic:
    return UserFeedbackPublic(
        id=feedback.id,
        user_id=feedback.user_id,
        user_email=feedback.user.email if feedback.user else None,
        user_full_name=feedback.user.full_name if feedback.user else None,
        category=feedback.category,
        content=feedback.content,
        attachments=[
            UserFeedbackAttachmentPublic(id=attachment_id, content_type=content_type)
            for attachment_id, content_type in attachments
        ],
        app_version=feedback.app_version,
        status=feedback.status,
        resolved_by_id=feedback.resolved_by_id,
        resolved_by_email=feedback.resolved_by.email if feedback.resolved_by else None,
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
    attachment = feedback_repo.get_attachment(
        session=session, feedback_id=feedback_id, attachment_id=attachment_id
    )
    if attachment is None:
        raise NotFoundError(t("feedback.attachment_not_found"))
    return attachment


def count_open(*, session: Session) -> int:
    return feedback_repo.count_open_feedback(session=session)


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


def delete(*, session: Session, feedback_id: uuid.UUID) -> None:
    """刪除回饋，附圖一起刪"""
    feedback = _get_or_404(session=session, feedback_id=feedback_id)
    feedback_repo.delete_feedback(session=session, feedback=feedback)
