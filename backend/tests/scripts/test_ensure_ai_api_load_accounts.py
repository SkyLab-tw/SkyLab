"""A32：壓測用學生帳號腳本（隔離的資料庫）。"""

from __future__ import annotations

import os
import stat
import sys
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlmodel import Session, col, select

from app.api.deps.ai_api_key import get_current_user_by_ai_api_key
from app.models import (
    AIAPICredential,
    AIAPIRequest,
    AIAPIRequestStatus,
    AIAPIUsage,
    User,
    UserRole,
)
from scripts import ensure_ai_api_load_accounts as load_script
from scripts.ensure_ai_api_load_accounts import (
    cleanup_ai_api_load_accounts,
    ensure_ai_api_load_accounts,
    load_email,
)
from tests.scripts import test_ensure_ai_api_smoke_credential as smoke_tests

# 沿用 smoke 金鑰腳本測試的隔離 SQLite 與管理員
isolated_session = smoke_tests.isolated_session
owner = smoke_tests.owner


@pytest.fixture(autouse=True)
def fast_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(load_script, "get_password_hash", lambda _p: "unusable")


def _accounts(session: Session) -> list[User]:
    session.expire_all()
    return list(
        session.exec(
            select(User).where(col(User.email).startswith("ai-api-load-"))
        ).all()
    )


def _authenticates(session: Session, key: str) -> User | None:
    try:
        user, _credential = get_current_user_by_ai_api_key(
            session=session, authorization=f"Bearer {key}"
        )
    except HTTPException as error:
        assert error.status_code == 401
        return None
    return user


def test_creates_forty_plain_students_with_one_approved_key_each(
    isolated_session: Session,
    owner: User,
) -> None:
    keys = ensure_ai_api_load_accounts(isolated_session, count=40)

    accounts = _accounts(isolated_session)
    assert len(keys) == len(set(keys)) == 40
    assert sorted(user.email for user in accounts) == [
        load_email(number) for number in range(1, 41)
    ]
    assert all(user.role == UserRole.student for user in accounts)
    assert all(user.is_active and user.ai_rpm_override is None for user in accounts)
    for user in accounts:
        credentials = isolated_session.exec(
            select(AIAPICredential).where(AIAPICredential.user_id == user.id)
        ).all()
        requests = isolated_session.exec(
            select(AIAPIRequest).where(AIAPIRequest.user_id == user.id)
        ).all()
        assert len(credentials) == 1 and credentials[0].revoked_at is None
        assert [request.status for request in requests] == [AIAPIRequestStatus.approved]
    owners = [_authenticates(isolated_session, key) for key in keys]
    assert [user.email for user in owners if user] == [
        load_email(number) for number in range(1, 41)
    ]


def test_rerun_reuses_accounts_resets_overrides_and_revokes_old_keys(
    isolated_session: Session,
    owner: User,
) -> None:
    first = ensure_ai_api_load_accounts(isolated_session, count=3)
    account = _accounts(isolated_session)[0]
    account.ai_rpm_override = 5
    isolated_session.add(account)
    isolated_session.commit()

    second = ensure_ai_api_load_accounts(isolated_session, count=3)

    accounts = _accounts(isolated_session)
    assert len(accounts) == 3
    assert all(user.ai_rpm_override is None for user in accounts)
    assert all(_authenticates(isolated_session, key) is None for key in first)
    assert all(_authenticates(isolated_session, key) is not None for key in second)
    active = isolated_session.exec(
        select(AIAPICredential).where(col(AIAPICredential.revoked_at).is_(None))
    ).all()
    assert len(active) == 3


def test_cli_writes_a_private_dotenv_without_printing_keys(
    isolated_session: Session,
    owner: User,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    output = tmp_path / ".env.ai-api-load.local"
    monkeypatch.setattr(load_script, "engine", isolated_session.get_bind())
    monkeypatch.setattr(
        sys, "argv", ["load-accounts", "--count", "40", "--output", str(output)]
    )

    assert load_script.main() == 0

    lines = output.read_text(encoding="utf-8").splitlines()
    assert [line.split("=", 1)[0] for line in lines] == [
        f"CCAI_API_KEY_{number:02d}" for number in range(1, 41)
    ]
    keys = [line.split("=", 1)[1] for line in lines]
    assert all(key.startswith("ccai_") for key in keys)
    captured = capsys.readouterr()
    printed = captured.out + captured.err + caplog.text
    assert not any(key in printed for key in keys)
    if os.name != "nt":
        assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_cli_refuses_an_existing_output_before_creating_accounts(
    isolated_session: Session,
    owner: User,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    output = tmp_path / ".env.ai-api-load.local"
    output.write_text("preserve", encoding="utf-8")
    monkeypatch.setattr(load_script, "engine", isolated_session.get_bind())
    monkeypatch.setattr(sys, "argv", ["load-accounts", "--output", str(output)])

    with pytest.raises(FileExistsError):
        load_script.main()

    assert output.read_text(encoding="utf-8") == "preserve"
    assert _accounts(isolated_session) == []


@pytest.mark.parametrize("argv", [["--cleanup"], ["--output", "out.env"]])
def test_production_is_refused(
    isolated_session: Session,
    owner: User,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    argv: list[str],
) -> None:
    monkeypatch.setattr(load_script.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(load_script, "engine", isolated_session.get_bind())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["load-accounts", *argv])

    with pytest.raises(RuntimeError, match="production"):
        load_script.main()
    with pytest.raises(RuntimeError, match="production"):
        ensure_ai_api_load_accounts(isolated_session, count=1)
    with pytest.raises(RuntimeError, match="production"):
        cleanup_ai_api_load_accounts(isolated_session)

    assert not (tmp_path / "out.env").exists()
    assert _accounts(isolated_session) == []


def test_cleanup_removes_only_load_accounts_and_their_rows(
    isolated_session: Session,
    owner: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = ensure_ai_api_load_accounts(isolated_session, count=3)
    lookalike = User(
        email=f"ai-api-load-team-{uuid.uuid4().hex[:6]}@example.com",
        hashed_password="unusable",
        role=UserRole.student,
    )
    isolated_session.add(lookalike)
    isolated_session.commit()
    user = _authenticates(isolated_session, keys[0])
    assert user is not None
    credential = isolated_session.exec(
        select(AIAPICredential).where(AIAPICredential.user_id == user.id)
    ).one()
    isolated_session.add(
        AIAPIUsage(
            user_id=user.id,
            credential_id=credential.id,
            source="api_key",
            model_name="m",
            call_type="chat_completion",
            status="error",
            error_message="queue_timeout",
        )
    )
    isolated_session.commit()
    monkeypatch.setattr(load_script, "engine", isolated_session.get_bind())
    monkeypatch.setattr(sys, "argv", ["load-accounts", "--cleanup"])

    assert load_script.main() == 0

    remaining = _accounts(isolated_session)
    assert [user.email for user in remaining] == [lookalike.email]
    assert isolated_session.exec(select(AIAPICredential)).all() == []
    assert isolated_session.exec(select(AIAPIRequest)).all() == []
    assert isolated_session.exec(select(AIAPIUsage)).all() == []
    assert isolated_session.get(User, owner.id) is not None
    assert all(_authenticates(isolated_session, key) is None for key in keys)
