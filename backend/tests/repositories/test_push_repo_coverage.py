"""app.repositories.push 的 VAPID subject 與舊版明文私鑰遷移分支覆蓋（記憶體 SQLite）。"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from cryptography.fernet import InvalidToken
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, SQLModel, create_engine

from app.core.security import decrypt_value
from app.models import WebPushConfig
from app.repositories import push as repo


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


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
