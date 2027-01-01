"""feedback_service._to_public：已刪除帳號（軟刪除，資料列照舊）的身分遮罩。"""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

from app.models.user import User
from app.models.user_feedback import UserFeedbackCategory, UserFeedbackStatus
from app.services.system import feedback_service


def _user(*, email, full_name, deleted_at=None):
    return User(
        email=email,
        hashed_password="x",
        full_name=full_name,
        deleted_at=deleted_at,
    )


def _feedback(*, user=None, resolved_by=None):
    return SimpleNamespace(
        id=uuid.uuid4(),
        user_id=user.id if user is not None else None,
        user=user,
        category=UserFeedbackCategory.bug,
        content="畫面打不開",
        app_version=None,
        status=UserFeedbackStatus.resolved
        if resolved_by is not None
        else UserFeedbackStatus.open,
        resolved_by_id=resolved_by.id if resolved_by is not None else None,
        resolved_by=resolved_by,
        resolved_at=None,
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def test_to_public_hides_deleted_sender():
    deleted_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    sender = _user(
        email="gone@example.com", full_name="已刪除的人", deleted_at=deleted_at
    )
    public = feedback_service._to_public(_feedback(user=sender), [])
    assert public.user_email is None
    assert public.user_full_name is None
    # 前端以 user_email 是否為空顯示「已刪除的帳號」，user_id 不影響該標示
    assert public.user_id == sender.id


def test_to_public_shows_active_sender():
    sender = _user(email="active@example.com", full_name="在職的人")
    public = feedback_service._to_public(_feedback(user=sender), [])
    assert public.user_email == "active@example.com"
    assert public.user_full_name == "在職的人"


def test_to_public_without_sender():
    public = feedback_service._to_public(_feedback(), [])
    assert public.user_email is None
    assert public.user_full_name is None
    assert public.user_id is None


def test_to_public_hides_deleted_resolver():
    deleted_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    resolver = _user(
        email="admin-gone@example.com",
        full_name="已刪除的管理員",
        deleted_at=deleted_at,
    )
    public = feedback_service._to_public(_feedback(resolved_by=resolver), [])
    assert public.resolved_by_email is None
