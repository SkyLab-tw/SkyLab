"""Split from tests/test_backend_workflows.py: user roles & template filtering.

Shared fixtures live in tests.ai.teacher_judge.helpers.
"""

from datetime import datetime, timezone

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import (
    BadRequestError,
)
from app.models import (
    Resource,
    User,
    UserRole,
)
from app.repositories import user as user_repo
from app.schemas import (
    UserCreate,
)
from app.services.user import user_service


@pytest.fixture()
def db() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _create_user(
    session: Session,
    *,
    is_superuser: bool = False,
    role: UserRole | None = None,
) -> User:
    user = user_repo.create_user(
        session=session,
        user_create=UserCreate(
            email=f"{'admin' if is_superuser else 'user'}-{datetime.now(timezone.utc).timestamp()}@example.com",
            password="strongpass123",
            role=role or (UserRole.admin if is_superuser else UserRole.student),
        ),
    )
    session.commit()
    session.refresh(user)
    return user


def test_user_role_teacher_is_treated_as_regular_user(db: Session) -> None:
    teacher = _create_user(db, role=UserRole.teacher)

    assert teacher.role == UserRole.teacher
    assert teacher.is_superuser is False


def test_delete_user_rejects_owned_resources(db: Session) -> None:
    owner = _create_user(db)
    admin = _create_user(db, is_superuser=True)
    db.add(
        Resource(
            vmid=999,
            user_id=owner.id,
            environment_type="Owned VM",
            created_at=datetime.now(timezone.utc),
        )
    )
    db.commit()

    with pytest.raises(BadRequestError):
        user_service.delete_user(session=db, user_id=owner.id, current_user=admin)

    # 軟刪除後資料列永遠留著，單看「讀得到」恆真；要從資料庫重新讀，
    # 確認被擋下時帳號沒被停用、也沒被標記刪除（資源檢查若移到寫入之後
    # 才拋錯，這裡會抓到）
    db.expire_all()
    refreshed = db.get(User, owner.id)
    assert refreshed is not None
    assert refreshed.deleted_at is None
    assert refreshed.trashed_at is None
    assert refreshed.is_active is True
