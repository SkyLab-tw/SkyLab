"""scripts/class-event/seed-accounts.py 的回歸測試。

只用假的 Session／user_repo 替身，不連資料庫；驗證既有帳號已刪除、
停用或註冊尚未核准時，不會被當成「沿用既有」而回傳 0。
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT_PATH = (
    Path(__file__).resolve().parents[3] / "scripts/class-event/seed-accounts.py"
)
_spec = importlib.util.spec_from_file_location("seed_accounts", SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
mod = importlib.util.module_from_spec(_spec)
sys.modules["seed_accounts"] = mod
_spec.loader.exec_module(mod)

from app.models import UserRole  # noqa: E402


def _fake_user(
    role,
    *,
    is_active=True,
    deleted_at=None,
    registration_status="approved",
):
    return SimpleNamespace(
        role=role,
        is_active=is_active,
        deleted_at=deleted_at,
        registration_status=registration_status,
    )


class _FakeSession:
    def __init__(self):
        self.commits = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def commit(self):
        self.commits += 1


def _run_main(monkeypatch, existing_by_email, *, dry_run=False):
    monkeypatch.setenv("STUDENT_COUNT", "2")
    monkeypatch.setenv("STUDENT_EMAIL_PATTERN", "student{n:03d}@example.com")
    monkeypatch.setenv("STUDENT_PASSWORD_PATTERN", "SeedPass{n:03d}!")
    monkeypatch.setenv("TEACHER_EMAIL", "teacher@example.com")
    monkeypatch.setenv("TEACHER_PASSWORD", "TeacherPass123!")
    monkeypatch.setenv("DRY_RUN", "true" if dry_run else "false")

    created = []
    audits = []

    def get_user_by_email(*, session, email):
        return existing_by_email.get(email.lower())

    def create_user(*, session, user_create):
        created.append(user_create.email)
        return SimpleNamespace(email=user_create.email)

    monkeypatch.setattr(mod, "Session", lambda _engine: _FakeSession())
    monkeypatch.setattr(mod.user_repo, "get_user_by_email", get_user_by_email)
    monkeypatch.setattr(mod.user_repo, "create_user", create_user)
    monkeypatch.setattr(
        mod.audit_service,
        "log_action",
        lambda **kwargs: audits.append(kwargs),
    )
    return mod.main(), created, audits


def test_main_flags_inactive_teacher_instead_of_reusing(monkeypatch, capsys):
    code, created, _audits = _run_main(
        monkeypatch,
        {"teacher@example.com": _fake_user(UserRole.teacher, is_active=False)},
    )
    captured = capsys.readouterr()
    assert code == 1
    # 停用的導師不建立、不沿用；學生仍照常建立
    assert "teacher@example.com" not in created
    assert created == ["student001@example.com", "student002@example.com"]
    assert "teacher@example.com" in captured.err
    assert "停用" in captured.err
    assert "沿用既有 0 個" in captured.out


def test_main_flags_deleted_student_instead_of_reusing(monkeypatch, capsys):
    code, created, _audits = _run_main(
        monkeypatch,
        {
            "teacher@example.com": _fake_user(UserRole.teacher),
            "student001@example.com": _fake_user(
                UserRole.student,
                is_active=False,
                deleted_at=datetime.now(timezone.utc),
            ),
            "student002@example.com": _fake_user(UserRole.student),
        },
    )
    captured = capsys.readouterr()
    assert code == 1
    assert created == []
    assert "student001@example.com" in captured.err
    assert "已刪除" in captured.err
    # 導師與啟用中的 student002 算沿用既有，已刪除的 student001 不算
    assert "沿用既有 2 個" in captured.out


def test_main_flags_unapproved_student_instead_of_reusing(monkeypatch, capsys):
    code, created, _audits = _run_main(
        monkeypatch,
        {
            "teacher@example.com": _fake_user(UserRole.teacher),
            "student001@example.com": _fake_user(
                UserRole.student, registration_status="pending_review"
            ),
        },
    )
    captured = capsys.readouterr()
    assert code == 1
    assert "student001@example.com" not in created
    assert "student001@example.com" in captured.err
    assert "pending_review" in captured.err


def test_main_flags_inactive_account_in_dry_run(monkeypatch, capsys):
    code, created, _audits = _run_main(
        monkeypatch,
        {"teacher@example.com": _fake_user(UserRole.teacher, is_active=False)},
        dry_run=True,
    )
    captured = capsys.readouterr()
    assert code == 1
    assert created == []
    assert "teacher@example.com" in captured.err
    assert "停用" in captured.err


def test_main_reuses_active_approved_accounts(monkeypatch, capsys):
    code, created, _audits = _run_main(
        monkeypatch,
        {
            "teacher@example.com": _fake_user(UserRole.teacher),
            "student001@example.com": _fake_user(UserRole.student),
            "student002@example.com": _fake_user(UserRole.student),
        },
    )
    captured = capsys.readouterr()
    assert code == 0
    assert created == []
    assert "沿用既有 3 個" in captured.out
