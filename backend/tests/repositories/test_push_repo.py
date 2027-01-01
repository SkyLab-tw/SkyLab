"""Web Push repository：VAPID 金鑰 singleton 與訂閱 upsert／刪除（記憶體 SQLite，不碰共用庫）。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session

from app.core.security import decrypt_value
from app.models import User, UserRole, WebPushConfig
from app.repositories import push as push_repo
from app.repositories import push as repo
from app.repositories import user as user_repo
from app.schemas.user import UserCreate, UserUpdate
from tests.utils.sqlite import sqlite_engine


@pytest.fixture()
def db() -> Iterator[Session]:
    engine = sqlite_engine()
    with Session(engine) as session:
        yield session


def _create_user(session: Session) -> User:
    user = user_repo.create_user(
        session=session,
        user_create=UserCreate(
            email=f"user-{uuid.uuid4().hex[:8]}@example.com",
            password="strongpass123",
            role=UserRole.student,
        ),
    )
    session.commit()
    session.refresh(user)
    return user


def _subscribe(session: Session, user: User, endpoint: str, **kw: object) -> None:
    push_repo.upsert_subscription(
        session=session,
        user_id=user.id,
        endpoint=endpoint,
        p256dh=str(kw.get("p256dh", "P")),
        auth=str(kw.get("auth", "A")),
        user_agent=None,
        language=str(kw.get("language", "zh-TW")),
    )


def test_web_push_config_is_generated_once_and_reused(db: Session) -> None:
    first = push_repo.get_web_push_config(session=db)
    second = push_repo.get_web_push_config(session=db)
    assert first.id == 1
    assert first.vapid_public_key == second.vapid_public_key
    # 私鑰加密入庫；解密後才是 PEM
    assert not first.vapid_private_key_pem.startswith("-----BEGIN")
    pem = push_repo.get_vapid_private_key(session=db, config=first)
    assert pem.startswith("-----BEGIN PRIVATE KEY-----")
    assert first.subject.startswith(("mailto:", "https://"))


def test_upsert_moves_endpoint_to_new_user_and_resets_failures(db: Session) -> None:
    alice = _create_user(db)
    bob = _create_user(db)
    _subscribe(db, alice, "https://push.example/e1", language="en")
    sub = push_repo.get_subscription_by_endpoint(
        session=db, endpoint="https://push.example/e1"
    )
    assert sub is not None and sub.user_id == alice.id and sub.language == "en"

    sub.failure_count = 3
    db.add(sub)
    db.commit()

    # 同一台瀏覽器換帳號（p256dh/auth 相同）：endpoint 歸屬改到 bob，
    # 失敗計數歸零，不會多一筆
    _subscribe(db, bob, "https://push.example/e1", language="ja")
    moved = push_repo.get_subscription_by_endpoint(
        session=db, endpoint="https://push.example/e1"
    )
    assert moved is not None
    assert moved.id == sub.id
    assert moved.user_id == bob.id
    assert moved.language == "ja"
    assert moved.failure_count == 0
    assert push_repo.list_subscriptions_for_user(session=db, user_id=alice.id) == []
    assert push_repo.list_subscribed_user_ids(session=db) == [bob.id]

    # 金鑰不同的第三者拿同一個 endpoint 來註冊：不能直接搶走（舊列刪除、另建新列）
    carol = _create_user(db)
    _subscribe(db, carol, "https://push.example/e1", p256dh="P2", auth="A2")
    taken = push_repo.get_subscription_by_endpoint(
        session=db, endpoint="https://push.example/e1"
    )
    assert taken is not None
    assert taken.id != sub.id
    assert taken.user_id == carol.id
    assert push_repo.list_subscriptions_for_user(session=db, user_id=bob.id) == []


def test_delete_by_ids_and_subscribed_user_ids(db: Session) -> None:
    alice = _create_user(db)
    _subscribe(db, alice, "https://push.example/a")
    _subscribe(db, alice, "https://push.example/b")
    subs = push_repo.list_subscriptions_for_user(session=db, user_id=alice.id)
    assert len(subs) == 2
    assert push_repo.list_subscribed_user_ids(session=db) == [alice.id]

    removed = push_repo.delete_subscriptions_by_ids(session=db, ids=[subs[0].id])
    assert removed == 1
    remaining = push_repo.list_subscriptions_for_user(session=db, user_id=alice.id)
    assert [s.endpoint for s in remaining] == ["https://push.example/b"]
    assert push_repo.delete_subscriptions_by_ids(session=db, ids=[]) == 0

    push_repo.delete_subscription(session=db, subscription=remaining[0])
    assert push_repo.list_subscribed_user_ids(session=db) == []


def test_user_repo_update_deletes_subscriptions_only_when_token_version_bumps(
    db: Session,
) -> None:
    """repo 改密碼會把 token_version +1 並刪訂閱；只改姓名不刪。"""
    user = _create_user(db)
    _subscribe(db, user, "https://push.example/a1")

    user_repo.update_user(
        session=db, db_user=user, user_in=UserUpdate(full_name="New Name")
    )
    db.commit()
    assert len(push_repo.list_subscriptions_for_user(session=db, user_id=user.id)) == 1

    user_repo.update_user(
        session=db, db_user=user, user_in=UserUpdate(password="N3wPassw0rd!")
    )
    db.commit()
    assert push_repo.list_subscriptions_for_user(session=db, user_id=user.id) == []


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("https://skylab.example.com", "https://skylab.example.com"),
        ("http://localhost:5173", "mailto:admin@skylab.local"),
    ],
)
def test_default_subject_falls_back_to_frontend_host(
    monkeypatch: pytest.MonkeyPatch, host: str, expected: str
) -> None:
    monkeypatch.setattr(repo.settings, "EMAILS_FROM_EMAIL", None)
    monkeypatch.setattr(repo.settings, "FRONTEND_HOST", host)
    assert repo.default_vapid_subject() == expected


def test_plaintext_private_key_is_reencrypted_in_place(session: Session) -> None:
    config = repo.get_web_push_config(session=session)
    pem, _ = repo.generate_vapid_keys()
    config.vapid_private_key_pem = pem
    session.add(config)
    session.commit()

    assert repo.get_vapid_private_key(session=session, config=config) == pem
    session.refresh(config)
    assert not config.vapid_private_key_pem.startswith("-----BEGIN")
    assert decrypt_value(config.vapid_private_key_pem) == pem


def test_undecryptable_non_pem_key_is_reraised(session: Session) -> None:
    config = repo.get_web_push_config(session=session)
    config.vapid_private_key_pem = "garbage-not-pem"
    with pytest.raises(InvalidToken):
        repo.get_vapid_private_key(session=session, config=config)


class _RaceLosingPushSession:
    """模擬另一邊先插入 id=1：第一次 get 查不到、commit 撞主鍵、之後讀得到。"""

    def __init__(self, winner: WebPushConfig) -> None:
        self.winner = winner
        self.gets = 0
        self.added: list[object] = []
        self.rollbacks = 0

    def get(self, model: type, pk: object) -> object | None:
        self.gets += 1
        return None if self.gets == 1 else self.winner

    def add(self, obj: object) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        raise IntegrityError(
            "INSERT INTO web_push_config", {}, Exception("UNIQUE constraint failed")
        )

    def rollback(self) -> None:
        self.rollbacks += 1

    def refresh(self, obj: object) -> None:
        raise AssertionError("撞主鍵的插入不該 refresh")


def test_get_web_push_config_returns_winner_on_concurrent_insert() -> None:
    winner = WebPushConfig(
        id=1, vapid_private_key_pem="winner-secret", vapid_public_key="winner-key"
    )
    session = _RaceLosingPushSession(winner)

    config = repo.get_web_push_config(session=session)  # type: ignore[arg-type]

    assert config is winner
    assert config.vapid_public_key == "winner-key"
    assert session.rollbacks == 1
    assert len(session.added) == 1
    assert session.added[0].id == 1  # type: ignore[attr-defined]
