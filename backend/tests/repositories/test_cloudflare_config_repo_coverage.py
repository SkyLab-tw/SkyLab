"""app.repositories.cloudflare_config 的建立／更新／驗證／解密覆蓋（記憶體 SQLite）。"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import AppError
from app.repositories import cloudflare_config as repo


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def test_upsert_creates_then_updates_and_verifies(session: Session) -> None:
    assert repo.get_cloudflare_config(session) is None

    created = repo.upsert_cloudflare_config(
        session,
        account_id="  acct  ",
        api_token="token-1",
        default_dns_target_type=" A ",
        default_dns_target_value=" 1.2.3.4 ",
    )
    assert created.account_id == "acct"
    assert created.default_dns_target_type == "A"
    assert created.default_dns_target_value == "1.2.3.4"
    assert repo.get_decrypted_api_token(created) == "token-1"

    updated = repo.upsert_cloudflare_config(
        session, account_id=None, api_token="token-2"
    )
    assert updated.id == created.id
    assert updated.account_id == ""
    assert updated.default_dns_target_type == ""
    assert repo.get_decrypted_api_token(updated) == "token-2"

    assert updated.last_verified_at is None
    verified = repo.mark_cloudflare_config_verified(session, updated)
    assert verified.last_verified_at is not None


def test_upsert_clears_verified_at_when_token_or_account_changes(
    session: Session,
) -> None:
    """換 Token 或帳號後舊的驗證時間不該被當成新憑證驗證過；只改 DNS 目標保留。"""
    config = repo.upsert_cloudflare_config(
        session,
        account_id="acct-1",
        api_token="token-1",
        default_dns_target_type="A",
        default_dns_target_value="1.2.3.4",
    )
    verified = repo.mark_cloudflare_config_verified(session, config)
    assert verified.last_verified_at is not None

    # 只改預設 DNS 目標：Token 與帳號沒變，驗證時間保留
    same = repo.upsert_cloudflare_config(
        session,
        account_id="acct-1",
        api_token="token-1",
        default_dns_target_type="A",
        default_dns_target_value="5.6.7.8",
    )
    assert same.last_verified_at is not None

    # 換 Token：驗證時間清掉
    changed_token = repo.upsert_cloudflare_config(
        session, account_id="acct-1", api_token="token-2"
    )
    assert changed_token.last_verified_at is None

    verified = repo.mark_cloudflare_config_verified(session, changed_token)
    assert verified.last_verified_at is not None

    # 只換帳號：驗證時間清掉
    changed_account = repo.upsert_cloudflare_config(
        session, account_id="acct-2", api_token="token-2"
    )
    assert changed_account.last_verified_at is None


def test_decrypt_failure_raises_app_error(session: Session) -> None:
    config = repo.upsert_cloudflare_config(session, account_id="a", api_token="t")
    config.encrypted_api_token = "not-a-fernet-token"
    with pytest.raises(AppError) as exc:
        repo.get_decrypted_api_token(config)
    assert exc.value.status_code == 400
