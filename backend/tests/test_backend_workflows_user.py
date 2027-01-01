"""Split from tests/test_backend_workflows.py: user roles & template filtering.

Shared fixtures live in tests.ai.teacher_judge.helpers.
"""


import pytest
from sqlmodel import Session

from app.models import (
    UserRole,
)
from tests.utils.backend_workflows import create_workflow_user
from tests.utils.sqlite import sqlite_engine


@pytest.fixture()
def db() -> Session:
    engine = sqlite_engine()
    with Session(engine) as session:
        yield session


def test_user_role_teacher_is_treated_as_regular_user(db: Session) -> None:
    teacher = create_workflow_user(db, role=UserRole.teacher)

    assert teacher.role == UserRole.teacher
    assert teacher.is_superuser is False
