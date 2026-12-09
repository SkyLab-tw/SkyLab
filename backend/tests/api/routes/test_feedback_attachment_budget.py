"""回報問題附圖的儲存量上限測試。

附圖存在主資料庫；Redis 節流（每小時 10 則）在 Redis 連不上或 REDIS_ENABLED=false 時
會放行，所以「每人滾動 24 小時」與「全站已存總量」兩道上限要以資料庫為準把關。
跟 test_feedback_routes 一樣：資料庫換成記憶體 SQLite（真的建表、走 repository 與
service），登入者直接注入，不需要 PostgreSQL 或 Redis。
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, func, select

import app.api.deps.rate_limit as rate_limit_deps
from app.api.deps.auth import get_current_user
from app.api.deps.database import get_db
from app.core.config import settings
from app.core.i18n import translate
from app.exceptions import AppError
from app.main import app
from app.models import (
    User,
    UserFeedback,
    UserFeedbackAttachment,
    UserFeedbackCategory,
    UserRole,
)
from app.models.base import get_datetime_utc
from app.repositories import user_feedback as feedback_repo
from app.schemas.user_feedback import UserFeedbackCreate
from app.services.system import feedback_service

BASE = f"{settings.API_V1_STR}/feedback"
RECYCLE_BIN = f"{settings.API_V1_STR}/recycle-bin"

# 檔頭是真的 PNG，補到剛好 100 bytes，上限的算術一看就懂
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 92
assert len(PNG) == 100

USER_LIMIT_KEY = "feedback.attachments_daily_limit"
SITE_LIMIT_KEY = "feedback.attachments_storage_full"


@pytest.fixture()
def session() -> Iterator[Session]:
    # TestClient 在別的執行緒處理請求：記憶體 SQLite 要鎖同一條連線，否則每條連線各一個空 DB
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as db:
        yield db


def _user(session: Session, email: str) -> User:
    user = User(
        id=uuid.uuid4(), email=email, hashed_password="x", role=UserRole.student
    )
    session.add(user)
    session.commit()
    return user


@pytest.fixture()
def student(session: Session) -> User:
    return _user(session, "student-budget@example.com")


@pytest.fixture()
def classmate(session: Session) -> User:
    return _user(session, "classmate-budget@example.com")


@pytest.fixture()
def api_client(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    """送出端點的 Redis 節流照常掛著，但拿不到 Redis：

    跟 REDIS_ENABLED=false 或 Redis 掛掉時一樣，節流直接放行，擋得住的只剩資料庫的上限。
    """

    async def no_redis() -> None:
        return None

    monkeypatch.setattr(rate_limit_deps, "get_redis", no_redis)
    app.dependency_overrides[get_db] = lambda: session
    yield TestClient(app)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def _login_as(user: User) -> None:
    app.dependency_overrides[get_current_user] = lambda: user


def _post(
    client: TestClient, *images: bytes, content: str = "按了建立機器之後畫面沒反應"
):
    files = [
        ("images", (f"shot-{index}.png", data, "image/png"))
        for index, data in enumerate(images)
    ]
    return client.post(
        f"{BASE}/", data={"category": "bug", "content": content}, files=files or None
    )


def _store_feedback(
    session: Session, user: User | None, *images: bytes, age: timedelta = timedelta()
) -> None:
    """直接寫進資料庫：模擬之前（或別人）已經存了多少附圖"""
    feedback = UserFeedback(
        user_id=user.id if user else None,
        category=UserFeedbackCategory.bug,
        content="之前送的回饋",
        created_at=get_datetime_utc() - age,
    )
    session.add(feedback)
    session.flush()
    for position, data in enumerate(images):
        session.add(
            UserFeedbackAttachment(
                feedback_id=feedback.id,
                position=position,
                content_type="image/png",
                data=data,
            )
        )
    session.commit()


def _counts(session: Session) -> tuple[int, int]:
    """(回饋則數, 附圖張數)"""
    session.expire_all()
    feedback = session.exec(select(func.count()).select_from(UserFeedback)).one()
    attachments = session.exec(
        select(func.count()).select_from(UserFeedbackAttachment)
    ).one()
    return feedback, attachments


def test_user_budget_allows_up_to_the_limit_and_rejects_beyond(
    api_client: TestClient,
    student: User,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feedback_service, "USER_FEEDBACK_USER_DAILY_ATTACHMENT_BYTES", 300
    )
    _login_as(student)

    assert _post(api_client, PNG, PNG).status_code == 201
    # 加上這次正好等於上限：還可以送
    assert _post(api_client, PNG).status_code == 201

    rejected = _post(api_client, PNG)

    assert rejected.status_code == 429
    assert rejected.json()["detail"] == translate(USER_LIMIT_KEY, "zh-TW", max_mb=0)
    # 整則退回：回饋本身也沒有存
    assert _counts(session) == (2, 3)

    # 拿掉附圖、只送文字照常可以
    assert _post(api_client).status_code == 201
    assert _counts(session) == (3, 3)


def test_user_budget_counts_only_own_images_from_the_last_24_hours(
    api_client: TestClient,
    student: User,
    classmate: User,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feedback_service, "USER_FEEDBACK_USER_DAILY_ATTACHMENT_BYTES", 300
    )
    # 自己 25 小時前存的、同學剛存的、帳號已刪的：都不算在這個人的 24 小時裡
    _store_feedback(session, student, PNG, PNG, PNG, age=timedelta(hours=25))
    _store_feedback(session, classmate, PNG, PNG, PNG)
    _store_feedback(session, None, PNG, PNG, PNG)
    # 自己 23 小時前存的算進去
    _store_feedback(session, student, PNG, age=timedelta(hours=23))
    _login_as(student)

    assert _post(api_client, PNG, PNG).status_code == 201
    assert _post(api_client, PNG).status_code == 429


def test_site_budget_rejects_images_but_text_only_feedback_still_goes_through(
    api_client: TestClient,
    student: User,
    classmate: User,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(feedback_service, "USER_FEEDBACK_TOTAL_ATTACHMENT_BYTES", 500)
    # 全站已經存了 400 bytes，都是別人的：這個人自己的 24 小時額度還完全沒用
    _store_feedback(session, classmate, PNG, PNG, PNG, PNG)
    _login_as(student)

    assert _post(api_client, PNG).status_code == 201

    with caplog.at_level(logging.ERROR, logger=feedback_service.__name__):
        rejected = _post(api_client, PNG)

    assert rejected.status_code == 409
    assert rejected.json()["detail"] == translate(SITE_LIMIT_KEY, "zh-TW")
    # 管理員要知道該清理了
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "500" in errors[0].getMessage()
    assert _counts(session) == (2, 5)

    assert _post(api_client).status_code == 201
    assert _counts(session) == (3, 5)


def test_admin_deleting_feedback_frees_site_budget(
    api_client: TestClient,
    student: User,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全站上限滿了以後，管理員把舊回饋永久刪除（附圖一起刪）就騰得出空間。

    按刪除只是移進資源回收桶：30 天內還能還原，附圖還在資料庫裡，照樣佔全站的量；
    要等回收桶的永久刪除才真的釋放。
    """
    monkeypatch.setattr(feedback_service, "USER_FEEDBACK_TOTAL_ATTACHMENT_BYTES", 300)
    _login_as(student)
    first = _post(api_client, PNG, PNG, PNG).json()
    assert _post(api_client, PNG).status_code == 409

    admin = _user(session, "admin-budget@example.com")
    admin.role = UserRole.admin
    session.add(admin)
    session.commit()
    _login_as(admin)
    assert api_client.delete(f"{BASE}/{first['id']}").status_code == 204

    _login_as(student)
    assert _post(api_client, PNG).status_code == 409

    _login_as(admin)
    purged = api_client.delete(f"{RECYCLE_BIN}/feedback/{first['id']}")
    assert purged.status_code == 200, purged.text

    _login_as(student)
    assert _post(api_client, PNG).status_code == 201


def test_feedback_without_images_ignores_both_budgets(
    api_client: TestClient,
    student: User,
    session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feedback_service, "USER_FEEDBACK_USER_DAILY_ATTACHMENT_BYTES", 0
    )
    monkeypatch.setattr(feedback_service, "USER_FEEDBACK_TOTAL_ATTACHMENT_BYTES", 0)
    _store_feedback(session, student, PNG, PNG, PNG)
    _login_as(student)

    assert _post(api_client, PNG).status_code == 409
    for _ in range(3):
        assert _post(api_client).status_code == 201
    assert _counts(session) == (4, 3)


def test_budget_is_enforced_by_the_service_itself(
    session: Session, student: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """不經過路由（也就沒有 Redis 節流）直接呼叫 service，上限一樣擋得住"""
    monkeypatch.setattr(
        feedback_service, "USER_FEEDBACK_USER_DAILY_ATTACHMENT_BYTES", 150
    )
    feedback_in = UserFeedbackCreate(
        category=UserFeedbackCategory.bug, content="按鈕按了沒有反應"
    )
    image = feedback_service.FeedbackImage(content_type="image/png", data=PNG)

    feedback_service.create(
        session=session, feedback_in=feedback_in, user=student, images=[image]
    )
    with pytest.raises(AppError) as exc_info:
        feedback_service.create(
            session=session, feedback_in=feedback_in, user=student, images=[image]
        )

    assert exc_info.value.status_code == 429
    assert _counts(session) == (1, 1)


def test_budget_check_locks_the_user_before_reading_usage(
    session: Session, student: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """先拿鎖再加總：同一個人同時送好幾則時，後面的會看到前面剛存的"""
    calls: list[str] = []
    for name in (
        "lock_user_attachments",
        "sum_attachment_bytes",
        "sum_user_attachment_bytes_since",
    ):
        original = getattr(feedback_repo, name)

        def spy(*args, _name=name, _original=original, **kwargs):
            calls.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(feedback_repo, name, spy)
    feedback_in = UserFeedbackCreate(
        category=UserFeedbackCategory.bug, content="按鈕按了沒有反應"
    )
    image = feedback_service.FeedbackImage(content_type="image/png", data=PNG)

    feedback_service.create(session=session, feedback_in=feedback_in, user=student)
    assert calls == []

    feedback_service.create(
        session=session, feedback_in=feedback_in, user=student, images=[image]
    )
    assert calls[0] == "lock_user_attachments"
    assert sorted(calls[1:]) == [
        "sum_attachment_bytes",
        "sum_user_attachment_bytes_since",
    ]


class _RecordingSession:
    def __init__(self, dialect: str) -> None:
        self.dialect = dialect
        self.statements: list[tuple[str, dict]] = []

    def get_bind(self) -> SimpleNamespace:
        return SimpleNamespace(dialect=SimpleNamespace(name=self.dialect))

    def execute(self, statement, params=None) -> None:
        self.statements.append((str(statement), params))


def test_user_lock_is_a_transaction_level_advisory_lock_on_postgresql() -> None:
    user_id = uuid.uuid4()
    postgres = _RecordingSession("postgresql")
    feedback_repo.lock_user_attachments(session=postgres, user_id=user_id)  # type: ignore[arg-type]

    [(sql, params)] = postgres.statements
    # PgBouncer transaction pooling 底下只能用交易層級的鎖，交易結束自動放掉
    assert "pg_advisory_xact_lock" in sql
    assert str(user_id) in params.values()

    # 單元測試的 SQLite 沒有 advisory lock，直接略過
    sqlite = _RecordingSession("sqlite")
    feedback_repo.lock_user_attachments(session=sqlite, user_id=user_id)  # type: ignore[arg-type]
    assert sqlite.statements == []


@pytest.mark.parametrize("lang", ["zh-TW", "en", "ja"])
def test_budget_messages_are_translated(lang: str) -> None:
    # translate() 找不到會退回預設語系，所以直接讀該語系的檔案確認真的有翻
    path = Path(feedback_service.__file__).resolve().parents[2] / "locales" / lang
    catalog = json.loads((path / "feedback.json").read_text(encoding="utf-8"))
    assert catalog.get(USER_LIMIT_KEY)
    assert "{max_mb}" in catalog[USER_LIMIT_KEY]
    assert catalog.get(SITE_LIMIT_KEY)
