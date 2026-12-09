"""使用者回饋：任何登入者可送出（可附圖）；清單、附圖、處理狀態與刪除只給管理員"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from app.api.deps import AdminUser, CurrentUser, SessionDep
from app.api.deps.rate_limit import rate_limit_by_user
from app.models.user_feedback import UserFeedbackCategory, UserFeedbackStatus
from app.schemas.user_feedback import (
    UserFeedbackCreate,
    UserFeedbackPublic,
    UserFeedbacksPublic,
    UserFeedbackStatusUpdate,
)
from app.services.system import feedback_service
from app.utils.image_type import IMAGE_EXTENSIONS

router = APIRouter(prefix="/feedback", tags=["feedback"])

# 同一個人一小時最多送 10 則：擋住誤觸連點與灌水，正常使用碰不到
submit_rate_limit = rate_limit_by_user(scope="feedback", limit=10, window_seconds=3600)


@router.post(
    "/",
    response_model=UserFeedbackPublic,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(submit_rate_limit)],
)
async def submit_feedback(
    session: SessionDep,
    current_user: CurrentUser,
    category: Annotated[UserFeedbackCategory, Form()],
    content: Annotated[str, Form(description="回饋內容，5 到 2000 個字")],
    app_version: Annotated[str | None, Form()] = None,
    images: Annotated[
        list[UploadFile] | None,
        File(description="附圖：最多 3 張，每張 5 MB 以內的 PNG／JPEG／WebP／GIF"),
    ] = None,
):
    """送出回饋。multipart/form-data：文字欄位之外，附圖用重複的 ``images`` 檔案欄位。"""
    try:
        feedback_in = UserFeedbackCreate(
            category=category, content=content, app_version=app_version
        )
    except ValidationError as exc:
        # 跟 FastAPI 自己驗證 body 失敗時同一種 422，欄位位置補上 body
        raise RequestValidationError(
            [
                {**error, "loc": ("body", *error["loc"])}
                for error in exc.errors(include_url=False, include_context=False)
            ]
        ) from exc
    # 讀上傳檔留在 event loop（UploadFile 的 async read）；同步的 DB 寫入丟到 worker thread
    uploads = await feedback_service.read_images(images or [])
    return await run_in_threadpool(
        feedback_service.create,
        session=session,
        feedback_in=feedback_in,
        user=current_user,
        images=uploads,
    )


@router.get("/", response_model=UserFeedbacksPublic)
def list_feedback(
    session: SessionDep,
    current_user: AdminUser,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    status: UserFeedbackStatus | None = None,
    category: UserFeedbackCategory | None = None,
):
    return feedback_service.list_all(
        session=session, skip=skip, limit=limit, status=status, category=category
    )


@router.get(
    "/{feedback_id}/attachments/{attachment_id}",
    response_class=Response,
    responses={200: {"content": {"image/*": {}}}},
)
def get_feedback_attachment(
    feedback_id: uuid.UUID,
    attachment_id: uuid.UUID,
    session: SessionDep,
    current_user: AdminUser,
) -> Response:
    """附圖的圖片內容（管理員）。截圖可能拍到別的資料，所以要帶登入憑證、也不讓瀏覽器快取。"""
    attachment = feedback_service.get_attachment(
        session=session, feedback_id=feedback_id, attachment_id=attachment_id
    )
    extension = IMAGE_EXTENSIONS.get(attachment.content_type, "")
    return Response(
        content=attachment.data,
        media_type=attachment.content_type,
        # 類型是伺服器依檔頭判定的；全站的安全標頭已經帶 X-Content-Type-Options: nosniff，
        # 瀏覽器不會自己再猜成別的
        headers={
            "Cache-Control": "private, no-store",
            "Content-Disposition": (
                f'inline; filename="feedback-{attachment.id}{extension}"'
            ),
        },
    )


@router.patch("/{feedback_id}", response_model=UserFeedbackPublic)
def update_feedback_status(
    feedback_id: uuid.UUID,
    update: UserFeedbackStatusUpdate,
    session: SessionDep,
    current_user: AdminUser,
):
    return feedback_service.update_status(
        session=session,
        feedback_id=feedback_id,
        status=update.status,
        reviewer=current_user,
    )


@router.delete("/{feedback_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_feedback(
    feedback_id: uuid.UUID,
    session: SessionDep,
    current_user: AdminUser,
):
    feedback_service.delete(
        session=session, feedback_id=feedback_id, actor_id=current_user.id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
