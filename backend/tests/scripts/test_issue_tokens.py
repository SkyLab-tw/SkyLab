"""scripts/class-event/issue-tokens.py 的回歸測試。

只用假的 Session／user_repo 替身，不連資料庫；驗證簽發的 token 內容
（sub、ver、type、效期）、帳號不可用時的失敗與 stdout 保持為空，
以及 dry-run 時導師帳號不存在的例外處理。
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest

SCRIPT_PATH = (
    Path(__file__).resolve().parents[3] / "scripts/class-event/issue-tokens.py"
)
_spec = importlib.util.spec_from_file_location("issue_tokens", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
mod = importlib.util.module_from_spec(_spec)
sys.modules["issue_tokens"] = mod
_spec.loader.exec_module(mod)

from app.core import security  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.models import UserRole  # noqa: E402


def _fake_user(
    role,
    *,
    token_version=3,
    is_active=True,
    deleted_at=None,
    registration_status="approved",
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        role=role,
        is_active=is_active,
        deleted_at=deleted_at,
        registration_status=registration_status,
        token_version=token_version,
    )


class _FakeSession:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _run_main(
    monkeypatch,
    existing_by_email,
    *,
    dry_run=False,
    ttl="180",
    admin_email="admin@example.com",
    teacher_email="teacher@example.com",
):
    monkeypatch.setenv("SKYLAB_ADMIN_EMAIL", admin_email)
    monkeypatch.setenv("TEACHER_EMAIL", teacher_email)
    monkeypatch.setenv("DRY_RUN", "true" if dry_run else "false")
    if ttl is None:
        monkeypatch.delenv("TOKEN_TTL_MINUTES", raising=False)
    else:
        monkeypatch.setenv("TOKEN_TTL_MINUTES", ttl)

    def get_user_by_email(*, session, email):
        return existing_by_email.get(email.lower())

    monkeypatch.setattr(mod, "Session", lambda _engine: _FakeSession())
    monkeypatch.setattr(mod.user_repo, "get_user_by_email", get_user_by_email)
    return mod.main()


def _normal_accounts():
    return {
        "admin@example.com": _fake_user(UserRole.admin, token_version=3),
        "teacher@example.com": _fake_user(UserRole.teacher, token_version=5),
    }


def _decode(token):
    return jwt.decode(token, settings.SECRET_KEY, algorithms=[security.ALGORITHM])


def _parse_stdout(captured):
    lines = captured.out.splitlines()
    values = {}
    for line in lines:
        key, _, value = line.partition("=")
        values[key] = value
    return lines, values


def test_main_issues_both_tokens_with_correct_claims(monkeypatch, capsys):
    accounts = _normal_accounts()
    before = datetime.now(timezone.utc)
    code = _run_main(monkeypatch, accounts, ttl="180")
    after = datetime.now(timezone.utc)
    captured = capsys.readouterr()

    assert code == 0
    lines, values = _parse_stdout(captured)
    assert len(lines) == 2
    assert lines[0].startswith("SKYLAB_ADMIN_TOKEN=")
    assert lines[1].startswith("TEACHER_TOKEN=")
    assert set(values) == {"SKYLAB_ADMIN_TOKEN", "TEACHER_TOKEN"}

    for key, user in (
        ("SKYLAB_ADMIN_TOKEN", accounts["admin@example.com"]),
        ("TEACHER_TOKEN", accounts["teacher@example.com"]),
    ):
        payload = _decode(values[key])
        assert payload["sub"] == str(user.id)
        assert payload["ver"] == user.token_version
        assert payload["type"] == "access"
        # exp 約等於簽發後 TTL 分鐘（容忍簽發與解碼之間的幾秒誤差）
        assert (
            before.timestamp() + 180 * 60 - 10
            <= payload["exp"]
            <= (after.timestamp() + 180 * 60 + 10)
        )
        assert values[key] not in captured.err


def test_main_normalizes_email_case_and_whitespace(monkeypatch, capsys):
    code = _run_main(
        monkeypatch,
        _normal_accounts(),
        admin_email="  Admin@Example.com ",
        teacher_email="TEACHER@EXAMPLE.COM",
    )
    captured = capsys.readouterr()
    assert code == 0
    lines, _values = _parse_stdout(captured)
    assert len(lines) == 2


@pytest.mark.parametrize(
    "admin_user",
    [
        pytest.param(None, id="not-found"),
        pytest.param(
            _fake_user(UserRole.admin, deleted_at=datetime.now(timezone.utc)),
            id="deleted",
        ),
        pytest.param(_fake_user(UserRole.admin, is_active=False), id="inactive"),
        pytest.param(
            _fake_user(UserRole.admin, registration_status="pending_review"),
            id="unapproved",
        ),
        pytest.param(_fake_user(UserRole.teacher), id="wrong-role"),
    ],
)
def test_main_rejects_unusable_admin(monkeypatch, capsys, admin_user):
    accounts = _normal_accounts()
    if admin_user is None:
        accounts.pop("admin@example.com")
    else:
        accounts["admin@example.com"] = admin_user
    code = _run_main(monkeypatch, accounts)
    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert "admin@example.com" in captured.err


def test_main_dry_run_skips_missing_teacher(monkeypatch, capsys):
    accounts = _normal_accounts()
    accounts.pop("teacher@example.com")
    code = _run_main(monkeypatch, accounts, dry_run=True)
    captured = capsys.readouterr()
    assert code == 0
    lines, values = _parse_stdout(captured)
    assert len(lines) == 1
    assert lines[0].startswith("SKYLAB_ADMIN_TOKEN=")
    assert "TEACHER_TOKEN" not in values
    assert "teacher@example.com" in captured.err
    assert "找不到帳號" in captured.err


def test_main_non_dry_run_rejects_missing_teacher(monkeypatch, capsys):
    accounts = _normal_accounts()
    accounts.pop("teacher@example.com")
    code = _run_main(monkeypatch, accounts, dry_run=False)
    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert "teacher@example.com" in captured.err


def test_main_dry_run_rejects_existing_but_inactive_teacher(monkeypatch, capsys):
    accounts = _normal_accounts()
    accounts["teacher@example.com"] = _fake_user(UserRole.teacher, is_active=False)
    code = _run_main(monkeypatch, accounts, dry_run=True)
    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert "teacher@example.com" in captured.err
    assert "停用" in captured.err


@pytest.mark.parametrize("ttl", ["149", "721", "0", "abc"])
def test_main_rejects_invalid_ttl(monkeypatch, capsys, ttl):
    code = _run_main(monkeypatch, _normal_accounts(), ttl=ttl)
    captured = capsys.readouterr()
    assert code != 0
    assert captured.out == ""
    assert "TOKEN_TTL_MINUTES" in captured.err


@pytest.mark.parametrize("ttl", ["150", "720"])
def test_main_accepts_ttl_boundaries(monkeypatch, capsys, ttl):
    code = _run_main(monkeypatch, _normal_accounts(), ttl=ttl)
    captured = capsys.readouterr()
    assert code == 0
    lines, _values = _parse_stdout(captured)
    assert len(lines) == 2


def test_main_uses_default_ttl_when_unset(monkeypatch, capsys):
    accounts = _normal_accounts()
    before = datetime.now(timezone.utc)
    code = _run_main(monkeypatch, accounts, ttl=None)
    after = datetime.now(timezone.utc)
    captured = capsys.readouterr()
    assert code == 0
    _lines, values = _parse_stdout(captured)
    payload = _decode(values["SKYLAB_ADMIN_TOKEN"])
    assert (
        before.timestamp() + 180 * 60 - 10
        <= payload["exp"]
        <= (after.timestamp() + 180 * 60 + 10)
    )
