"""寄信失敗不能讓已完成的帳號操作變成 500。

2026-11-06 ntub 正式站實測：SMTP 送信失敗時，管理員「新增使用者」回 500 但帳號其實已建立
（再按一次變 409），「忘記密碼」也回 500。寄不出信只能記 ERROR，不能把請求整個弄壞。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import settings
from app.models import UserRole
from app.schemas.user import UserCreate
from app.services.user import auth_service, user_service


def _smtp_down(**_kwargs) -> None:
    raise ConnectionRefusedError("smtp down")


@pytest.fixture
def smtp_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.test")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "noreply@example.test")


def _error_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


class _ReadTransactionSession:
    """模擬寄信前 end_read_transaction 看得到的 session 狀態。

    帳號已 commit、refresh 又開了一段讀取交易：寄信前要先把這段交易結束，
    才能在 SMTP 慢時不佔著連線。假 session 要如實回報「在交易中、沒有未
    送出的變更」，並記錄 commit 次數。
    """

    def __init__(self) -> None:
        self.new: set[Any] = set()
        self.dirty: set[Any] = set()
        self.deleted: set[Any] = set()
        self.expire_on_commit = True
        self.commits = 0

    def in_transaction(self) -> bool:
        return True

    def commit(self) -> None:
        self.commits += 1


def test_create_user_returns_created_user_when_welcome_mail_fails(
    smtp_on, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    created = SimpleNamespace(
        id=uuid.uuid4(), email="qa.student@example.com", role=UserRole.student
    )
    session = _ReadTransactionSession()
    monkeypatch.setattr(
        user_service.user_repo, "get_user_by_email", lambda *, session, email: None
    )
    monkeypatch.setattr(
        user_service.user_repo,
        "create_user",
        lambda *, session, user_create: created,
    )
    monkeypatch.setattr(user_service.audit_service, "log_action", lambda **kw: None)
    monkeypatch.setattr(user_service, "_commit_and_refresh", lambda session, user: user)
    monkeypatch.setattr(user_service, "send_email", _smtp_down)

    with caplog.at_level(logging.ERROR):
        user = user_service.create_user(
            session=session,  # type: ignore[arg-type]
            user_in=UserCreate(
                email="qa.student@example.com",
                password="Valid!Pass123",
                role=UserRole.student,
            ),
            current_user_id=uuid.uuid4(),
        )

    assert user is created
    # 寄信前要先結束 refresh 開的讀取交易，寄信期間才不佔著連線。
    assert session.commits == 1
    assert session.expire_on_commit is True
    errors = _error_records(caplog)
    assert errors, "寄信失敗必須記 ERROR，不能無聲吞掉"
    assert any("qa.student@example.com" in r.getMessage() for r in errors)


def _wait_for(predicate: Any, timeout: float = 3.0) -> bool:
    """背景執行緒寄信是異步的：輪詢等到條件成立或逾時。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_recover_password_logs_instead_of_raising_when_mail_fails(
    smtp_on, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    user = SimpleNamespace(
        id=uuid.uuid4(),
        email="qa.student@example.com",
        auth_source="local",
        token_version=1,
        deleted_at=None,
        is_active=True,
    )
    monkeypatch.setattr(
        auth_service.user_repo, "get_user_by_email", lambda *, session, email: user
    )
    monkeypatch.setattr(auth_service.audit_service, "log_action", lambda **kw: None)
    monkeypatch.setattr(
        auth_service, "generate_password_reset_token", lambda **kw: "reset-token"
    )
    monkeypatch.setattr(
        auth_service,
        "generate_reset_password_email",
        lambda **kw: SimpleNamespace(subject="reset", html_content="<p>reset</p>"),
    )
    monkeypatch.setattr(auth_service, "send_email", _smtp_down)

    with caplog.at_level(logging.ERROR):
        auth_service.recover_password(
            session=object(),  # type: ignore[arg-type]
            email="qa.student@example.com",
        )
        # 寄信在背景執行緒，ERROR 要等它跑完才會出現
        found = _wait_for(
            lambda: any(
                "qa.student@example.com" in r.getMessage()
                for r in _error_records(caplog)
            )
        )

    assert found, "寄信失敗必須記 ERROR，不能無聲吞掉"


def test_recover_password_returns_before_slow_email_send(
    smtp_on, monkeypatch: pytest.MonkeyPatch
) -> None:
    """寄信丟到背景執行緒：回應時間不能隨 SMTP 耗時而變，否則未登入者可以
    依回應時間判斷信箱是否有啟用中的帳號（帳號枚舉）。"""
    user = SimpleNamespace(
        id=uuid.uuid4(),
        email="qa.student@example.com",
        auth_source="local",
        token_version=1,
        deleted_at=None,
        is_active=True,
    )
    release = threading.Event()
    sent: list[dict[str, Any]] = []

    def slow_send_email(**kwargs: Any) -> None:
        release.wait(timeout=5)
        sent.append(kwargs)

    monkeypatch.setattr(
        auth_service.user_repo, "get_user_by_email", lambda *, session, email: user
    )
    monkeypatch.setattr(auth_service.audit_service, "log_action", lambda **kw: None)
    monkeypatch.setattr(
        auth_service, "generate_password_reset_token", lambda **kw: "reset-token"
    )
    monkeypatch.setattr(
        auth_service,
        "generate_reset_password_email",
        lambda **kw: SimpleNamespace(subject="reset", html_content="<p>reset</p>"),
    )
    monkeypatch.setattr(auth_service, "send_email", slow_send_email)

    # 寄信還卡在等待時 recover_password 就要先回來
    auth_service.recover_password(
        session=object(),  # type: ignore[arg-type]
        email="qa.student@example.com",
    )
    assert sent == []
    release.set()
    assert _wait_for(lambda: bool(sent)), "背景執行緒應完成寄信"
    assert sent[0]["email_to"] == "qa.student@example.com"


def test_recover_password_sends_no_email_for_inactive_account(
    smtp_on, monkeypatch: pytest.MonkeyPatch
) -> None:
    """待註冊／停用的帳號點重設連結只會被擋下（auth.inactiveUser），
    不寄重設信，改走註冊；回應與稽核維持相同形狀。"""
    sent: list[dict[str, Any]] = []
    user = SimpleNamespace(
        id=uuid.uuid4(),
        email="pending.student@example.com",
        auth_source="local",
        token_version=1,
        deleted_at=None,
        is_active=False,
    )
    monkeypatch.setattr(
        auth_service.user_repo, "get_user_by_email", lambda *, session, email: user
    )
    monkeypatch.setattr(auth_service.audit_service, "log_action", lambda **kw: None)
    monkeypatch.setattr(
        auth_service, "send_email", lambda **kwargs: sent.append(kwargs)
    )

    auth_service.recover_password(
        session=object(),  # type: ignore[arg-type]
        email="pending.student@example.com",
    )

    # 非啟用帳號不啟動寄信執行緒，呼叫回來時就確定沒寄
    assert sent == []
