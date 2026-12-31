from html import unescape
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

import pytest

from app.core.config import settings
from app.core.security import get_password_hash
from app.exceptions import BadRequestError
from app.models import User
from app.schemas.user import UserUpdateMe
from app.services.user import user_service


def test_email_change_updates_only_after_verification_and_rejects_replay() -> None:
    user = User(email="old@example.com", hashed_password=get_password_hash("Str0ng!Passw0rd"))
    session = Mock()
    session.get.return_value = user
    sent = []

    with (
        patch("app.services.user.user_service.send_email", side_effect=lambda **kw: sent.append(kw)),
        patch("app.services.user.user_service.user_repo.get_user_by_email", return_value=None),
        patch("app.services.user.user_service.audit_service.log_action") as log_action,
        patch("app.repositories.push.delete_subscriptions_for_user"),
        patch.object(settings, "SMTP_HOST", "smtp.example.com"),
        patch.object(settings, "EMAILS_FROM_EMAIL", "sender@example.com"),
    ):
        with pytest.raises(BadRequestError):
            user_service.update_me(
                session=session,
                current_user=user,
                user_in=UserUpdateMe(email="new@example.com"),
            )
        user_service.request_email_change(
            session=session,
            current_user=user,
            email="new@example.com",
            current_password="Str0ng!Passw0rd",
        )
        assert user.email == "old@example.com"
        # 先寄舊信箱的申請通知、再寄新信箱的驗證連結
        assert sent[0]["email_to"] == "old@example.com"
        assert sent[1]["email_to"] == "new@example.com"

        link = unescape(sent[1]["html_content"].split('href="')[1].split('"')[0])
        token = parse_qs(urlparse(link).fragment)["token"][0]
        user_service.confirm_email_change_from_link(session=session, token=token)
        assert user.email == "new@example.com"
        # 完成變更也要通知舊信箱，第三封信寄給舊信箱
        assert sent[2]["email_to"] == "old@example.com"
        session.commit.assert_called_once()
        assert log_action.call_args.kwargs["action"] == "user_update"

        with pytest.raises(BadRequestError):
            user_service.confirm_email_change_from_link(session=session, token=token)


def test_confirm_email_change_from_link_tolerates_completion_notice_failure() -> None:
    # 完成通知寄不出去時，信箱已經 commit，不能把請求變成錯誤讓使用者
    # 以為沒換成功（重試又因 token_version 已加一而回連結無效）
    user = User(email="old@example.com", hashed_password=get_password_hash("Str0ng!Passw0rd"))
    session = Mock()
    session.get.return_value = user
    sent = []
    failing = {"active": False}

    def send(**kw):
        if failing["active"]:
            raise ConnectionRefusedError("smtp down")
        sent.append(kw)

    with (
        patch("app.services.user.user_service.send_email", side_effect=send),
        patch("app.services.user.user_service.user_repo.get_user_by_email", return_value=None),
        patch("app.services.user.user_service.audit_service.log_action"),
        patch("app.repositories.push.delete_subscriptions_for_user"),
        patch.object(settings, "SMTP_HOST", "smtp.example.com"),
        patch.object(settings, "EMAILS_FROM_EMAIL", "sender@example.com"),
    ):
        user_service.request_email_change(
            session=session,
            current_user=user,
            email="new@example.com",
            current_password="Str0ng!Passw0rd",
        )
        link = unescape(sent[1]["html_content"].split('href="')[1].split('"')[0])
        token = parse_qs(urlparse(link).fragment)["token"][0]
        initial_version = user.token_version
        failing["active"] = True
        user_service.confirm_email_change_from_link(session=session, token=token)
        assert user.email == "new@example.com"
        assert user.token_version == initial_version + 1


def test_request_email_change_does_not_send_link_when_old_notice_fails() -> None:
    # 舊信箱的申請通知寄不出去時，不可再寄驗證連結：主人沒被通知前，
    # 新信箱不該有機會完成變更
    user = User(email="old@example.com", hashed_password=get_password_hash("Str0ng!Passw0rd"))
    session = Mock()
    attempts = []

    def send(**kw):
        attempts.append(kw)
        raise ConnectionRefusedError("smtp down")

    with (
        patch("app.services.user.user_service.send_email", side_effect=send),
        patch("app.services.user.user_service.user_repo.get_user_by_email", return_value=None),
        patch.object(settings, "SMTP_HOST", "smtp.example.com"),
        patch.object(settings, "EMAILS_FROM_EMAIL", "sender@example.com"),
    ):
        with pytest.raises(ConnectionRefusedError):
            user_service.request_email_change(
                session=session,
                current_user=user,
                email="new@example.com",
                current_password="Str0ng!Passw0rd",
            )
    assert len(attempts) == 1
    assert attempts[0]["email_to"] == "old@example.com"
    assert user.email == "old@example.com"


def test_email_change_token_cannot_be_replayed_after_email_changed_back() -> None:
    # 確認成功時 token_version 遞增：即使信箱之後被改回原值，舊連結的
    # old_email 再次相符也因 ver 不符而無法重放（L-664）。
    user = User(email="old@example.com", hashed_password=get_password_hash("Str0ng!Passw0rd"))
    session = Mock()
    session.get.return_value = user
    sent = []

    with (
        patch("app.services.user.user_service.send_email", side_effect=lambda **kw: sent.append(kw)),
        patch("app.services.user.user_service.user_repo.get_user_by_email", return_value=None),
        patch("app.services.user.user_service.audit_service.log_action"),
        patch("app.repositories.push.delete_subscriptions_for_user"),
        patch.object(settings, "SMTP_HOST", "smtp.example.com"),
        patch.object(settings, "EMAILS_FROM_EMAIL", "sender@example.com"),
    ):
        user_service.request_email_change(
            session=session,
            current_user=user,
            email="new@example.com",
            current_password="Str0ng!Passw0rd",
        )
        link = unescape(sent[1]["html_content"].split('href="')[1].split('"')[0])
        token = parse_qs(urlparse(link).fragment)["token"][0]
        initial_version = user.token_version

        user_service.confirm_email_change_from_link(session=session, token=token)
        assert user.email == "new@example.com"
        assert user.token_version == initial_version + 1

        # 模擬使用者（或管理員）把信箱改回原值，攻擊者再點同一條舊連結
        user.email = "old@example.com"
        with pytest.raises(BadRequestError):
            user_service.confirm_email_change_from_link(session=session, token=token)
        assert user.email == "old@example.com"


def test_request_email_change_link_puts_token_in_fragment() -> None:
    # token 放 # 後面不會送到伺服器，不會寫進 nginx access log 或
    # Referer；放查詢字串會讓未完成的換信箱 token 明文留在日誌裡
    user = User(email="old@example.com", hashed_password=get_password_hash("Str0ng!Passw0rd"))
    session = Mock()
    sent = []

    with (
        patch("app.services.user.user_service.send_email", side_effect=lambda **kw: sent.append(kw)),
        patch("app.services.user.user_service.user_repo.get_user_by_email", return_value=None),
        patch.object(settings, "SMTP_HOST", "smtp.example.com"),
        patch.object(settings, "EMAILS_FROM_EMAIL", "sender@example.com"),
    ):
        user_service.request_email_change(
            session=session,
            current_user=user,
            email="new@example.com",
            current_password="Str0ng!Passw0rd",
        )

    link = unescape(sent[1]["html_content"].split('href="')[1].split('"')[0])
    parsed = urlparse(link)
    assert parsed.path == "/verify-email-change"
    assert parsed.query == ""
    assert "#token=" in link
    assert "?token=" not in link
    assert parse_qs(parsed.fragment)["token"][0]
