"""rotate_secret_key must cover every Fernet-encrypted column."""

from __future__ import annotations

import importlib
import json
import logging
import os
import stat
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine
from sqlmodel import Session, SQLModel

from app.core import security
from app.core.config import settings
from app.models import User
from app.models.task_record import TaskRecord
from scripts import rotate_secret_key as rsk
from tests.utils.user import create_random_user

# Registers every table on SQLModel.metadata (import for side effect only).
importlib.import_module("app.models")

# Encrypted columns whose names do not say so.
_UNNAMED_ENCRYPTED = {
    ("web_push_config", "vapid_private_key_pem"),
    ("vm_requests", "password"),
}


def test_encrypted_columns_cover_every_encrypted_model_field() -> None:
    expected = set(_UNNAMED_ENCRYPTED)
    for table in SQLModel.metadata.tables.values():
        for column in table.columns:
            if "encrypted" in column.name:
                expected.add((table.name, column.name))

    covered = {(c.table, c.column) for c in rsk.ENCRYPTED_COLUMNS}
    assert expected - covered == set()


def test_rotate_value_outcomes() -> None:
    old = security.derive_fernet("old-key")
    new = security.derive_fernet("new-key")

    outcome, value = rsk.rotate_value(
        old.encrypt(b"secret").decode(), old_fernet=old, new_fernet=new
    )
    assert outcome == "rotated"
    assert value is not None and new.decrypt(value.encode()) == b"secret"

    already = new.encrypt(b"secret").decode()
    assert rsk.rotate_value(already, old_fernet=old, new_fernet=new) == (
        "skipped",
        None,
    )

    lost = security.derive_fernet("other-key").encrypt(b"secret").decode()
    assert rsk.rotate_value(lost, old_fernet=old, new_fernet=new) == (
        "failed",
        None,
    )


def test_rotate_value_encrypts_legacy_plaintext_pem() -> None:
    old = security.derive_fernet("old-key")
    new = security.derive_fernet("new-key")
    pem = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"

    outcome, value = rsk.rotate_value(
        pem, old_fernet=old, new_fernet=new, legacy_plaintext_pem=True
    )

    assert outcome == "rotated"
    assert value is not None and new.decrypt(value.encode()).decode() == pem

    # Only the flagged column (web_push_config) may hold legacy plaintext.
    assert rsk.rotate_value(pem, old_fernet=old, new_fernet=new) == (
        "failed",
        None,
    )
    vapid = next(
        c for c in rsk.ENCRYPTED_COLUMNS if c.table == "web_push_config"
    )
    assert vapid.legacy_plaintext_pem


# The salt the re-encryption migration used before the 2026-05-22 rename.
# Pinned as a literal so a change to the constant in security.py is caught.
_LEGACY_SALT = b"campus-cloud-fernet-v1"


def test_rotate_value_rescues_legacy_salt_under_old_key() -> None:
    old = security.derive_fernet("old-key")
    new = security.derive_fernet("new-key")
    legacy_old = security.derive_fernet("old-key", salt=_LEGACY_SALT)
    legacy_new = security.derive_fernet("new-key", salt=_LEGACY_SALT)
    token = legacy_old.encrypt(b"secret").decode()

    # Without the legacy-salt fallback this value looks lost.
    assert rsk.rotate_value(token, old_fernet=old, new_fernet=new) == (
        "failed",
        None,
    )

    outcome, value = rsk.rotate_value(
        token,
        old_fernet=old,
        new_fernet=new,
        legacy_old_fernet=legacy_old,
        legacy_new_fernet=legacy_new,
    )
    assert outcome == "rotated"
    assert value is not None and new.decrypt(value.encode()) == b"secret"


def test_rotate_value_rotates_legacy_salt_under_new_key() -> None:
    # Already under the new SECRET_KEY but still on the legacy salt: the
    # current salt cannot open it, so it must be rewritten, not skipped.
    old = security.derive_fernet("old-key")
    new = security.derive_fernet("new-key")
    legacy_old = security.derive_fernet("old-key", salt=_LEGACY_SALT)
    legacy_new = security.derive_fernet("new-key", salt=_LEGACY_SALT)
    token = legacy_new.encrypt(b"secret").decode()

    outcome, value = rsk.rotate_value(
        token,
        old_fernet=old,
        new_fernet=new,
        legacy_old_fernet=legacy_old,
        legacy_new_fernet=legacy_new,
    )
    assert outcome == "rotated"
    assert value is not None and new.decrypt(value.encode()) == b"secret"


def test_main_fix_legacy_salt_keeps_key_and_skips_env(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    captured: dict[str, object] = {}

    def _prepare_must_not_run(*_a: object, **_k: object) -> None:
        raise AssertionError("--fix-legacy-salt 不應更新 .env")

    monkeypatch.setattr(rsk, "prepare_env_update", _prepare_must_not_run)
    monkeypatch.setattr(rsk, "rotate", lambda **kwargs: (captured.update(kwargs), 0)[1])
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--fix-legacy-salt", "--old-key", "O" * 32],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        assert rsk.main() == 0
    assert captured["old_key"] == "O" * 32
    assert captured["new_key"] == "O" * 32
    assert "SECRET_KEY 未變" in caplog.text
    assert "docker compose up -d" not in caplog.text


def test_main_fix_legacy_salt_rejects_a_different_new_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "rotate",
            "--apply",
            "--fix-legacy-salt",
            "--old-key",
            "O" * 32,
            "--new-key",
            "N" * 32,
        ],
    )
    with pytest.raises(SystemExit):
        rsk.main()


def test_load_json_payload_accepts_json_and_legacy_text_columns() -> None:
    payload = {"login_password_enc": "x"}
    assert rsk._load_json_payload(payload) == payload
    assert rsk._load_json_payload(json.dumps(payload)) == payload
    assert rsk._load_json_payload("not json") is None
    assert rsk._load_json_payload("[1]") is None
    assert rsk._load_json_payload(None) is None


def test_json_assignment_casts_to_the_column_type() -> None:
    assert rsk._json_assignment("JSON") == "CAST(:value AS json)"
    assert rsk._json_assignment("JSONB") == "CAST(:value AS jsonb)"
    assert rsk._json_assignment("TEXT") == ":value"


def test_find_env_file_rejects_missing_file_or_key_line(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        rsk.find_env_file(str(tmp_path / "missing.env"))

    no_key = tmp_path / "no_key.env"
    no_key.write_text("DOMAIN=example.com\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        rsk.find_env_file(str(no_key))

    ok = tmp_path / "ok.env"
    ok.write_text("SECRET_KEY=old\n", encoding="utf-8")
    assert rsk.find_env_file(str(ok)) == ok


def test_write_secret_key_keeps_other_lines_and_literal_backslashes(
    tmp_path: Path,
) -> None:
    env = tmp_path / ".env"
    env.write_text("DOMAIN=x\nSECRET_KEY=old\nOTHER=y\n", encoding="utf-8")

    rsk.write_secret_key(env, r"new\1key\g<0>")

    assert env.read_text(encoding="utf-8") == (
        "DOMAIN=x\nSECRET_KEY=new\\1key\\g<0>\nOTHER=y\n"
    )
    assert (tmp_path / ".env.bak").read_text(encoding="utf-8").count("old") == 1


@pytest.mark.skipif(os.name == "nt", reason="POSIX 權限位元在 Windows 上不適用")
def test_write_secret_key_backup_not_wider_than_original(
    tmp_path: Path,
) -> None:
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")
    env.chmod(0o640)

    rsk.write_secret_key(env, "new-key-1234567890")

    backup_mode = stat.S_IMODE((tmp_path / ".env.bak").stat().st_mode)
    assert backup_mode & ~0o640 == 0
    assert backup_mode == 0o600


def test_prepare_env_update_stages_without_touching_original(
    tmp_path: Path,
) -> None:
    env = tmp_path / ".env"
    env.write_text("DOMAIN=x\nSECRET_KEY=old\n", encoding="utf-8")

    staged = rsk.prepare_env_update(env, "new-key-1234567890")

    assert staged != env
    assert env.read_text(encoding="utf-8") == "DOMAIN=x\nSECRET_KEY=old\n"
    assert staged.read_text(encoding="utf-8") == "DOMAIN=x\nSECRET_KEY=new-key-1234567890\n"
    assert (tmp_path / ".env.bak").read_text(encoding="utf-8").count("old") == 1

    rsk.commit_env_update(staged, env)
    assert env.read_text(encoding="utf-8") == "DOMAIN=x\nSECRET_KEY=new-key-1234567890\n"
    assert not staged.exists()


def test_find_env_file_rejects_unwritable_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")
    monkeypatch.setattr(os, "access", lambda *args, **kwargs: False)
    with pytest.raises(SystemExit):
        rsk.find_env_file(str(env))


@pytest.mark.parametrize(
    "bad_key",
    [
        "Ab$cdEfGhIjKlMnOpQrStUvWxYz012345",
        "key with spaces 123456789012345678",
        "key#withhash12345678901234567890",
        "key'withquote1234567890123456789",
        "key.with.dot.1234567890123456789",
    ],
)
def test_validate_new_key_rejects_compose_special_characters(bad_key: str) -> None:
    with pytest.raises(SystemExit):
        rsk.validate_new_key(bad_key)


def test_validate_new_key_accepts_token_urlsafe_charset() -> None:
    assert rsk.validate_new_key("Abc-123_xyz0123456789Abc-123_xyz") is None


def test_main_rejects_unsafe_new_key_before_rotating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _rotate_must_not_run(**kwargs: object) -> int:
        raise AssertionError("rotate 必須在金鑰驗證之後才呼叫")

    monkeypatch.setattr(rsk, "rotate", _rotate_must_not_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--skip-env-update", "--new-key", "Ab$cdEf" * 6],
    )
    with pytest.raises(SystemExit):
        rsk.main()


def test_row_lock_clause_only_for_postgresql() -> None:
    assert rsk._row_lock_clause(True) == " FOR UPDATE"
    assert rsk._row_lock_clause(False) == ""


class _RecordingResult:
    def all(self) -> list[object]:
        return []


class _RecordingTransaction:
    def __init__(self, conn: _RecordingConnection) -> None:
        self._conn = conn

    def commit(self) -> None:
        self._conn.events.append("commit")

    def rollback(self) -> None:
        self._conn.events.append("rollback")


class _RecordingConnection:
    """A connection that records the SQL it is asked to run."""

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.events: list[str] = []

    def begin(self) -> _RecordingTransaction:
        return _RecordingTransaction(self)

    def execute(self, stmt: object, _params: object = None) -> _RecordingResult:
        self.statements.append(str(stmt))
        return _RecordingResult()


class _FakeConnectContext:
    def __init__(self, conn: _RecordingConnection) -> None:
        self._conn = conn

    def __enter__(self) -> _RecordingConnection:
        return self._conn

    def __exit__(self, *exc: object) -> bool:
        return False


class _PostgresqlLikeEngine:
    """An engine whose dialect claims PostgreSQL, without a database."""

    def __init__(self, conn: _RecordingConnection) -> None:
        from types import SimpleNamespace

        self._conn = conn
        self.dialect = SimpleNamespace(name="postgresql")

    def connect(self) -> _FakeConnectContext:
        return _FakeConnectContext(self._conn)


class _OneTableInspector:
    def get_table_names(self) -> list[str]:
        return ["user"]

    def get_columns(self, _table: str) -> list[dict[str, object]]:
        return [{"name": "totp_secret_encrypted"}]


def _run_against_recording_engine(
    monkeypatch: pytest.MonkeyPatch, *, apply: bool
) -> _RecordingConnection:
    conn = _RecordingConnection()
    monkeypatch.setattr(rsk, "engine", _PostgresqlLikeEngine(conn))
    monkeypatch.setattr(rsk, "inspect", lambda _engine: _OneTableInspector())
    monkeypatch.setattr(
        rsk,
        "ENCRYPTED_COLUMNS",
        (rsk.EncryptedColumn("user", "id", "totp_secret_encrypted"),),
    )
    monkeypatch.setattr(rsk, "ENCRYPTED_JSON_FIELDS", ())
    assert (
        rsk.rotate(
            new_key="new-key-1234567890",
            apply=apply,
            skip_undecryptable=False,
            old_key="old-key-1234567890",
        )
        == 0
    )
    return conn


def test_preview_takes_no_write_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    # A preview only reads and rolls back; blocking writers with
    # LOCK TABLE / FOR UPDATE would be pure cost.
    conn = _run_against_recording_engine(monkeypatch, apply=False)
    assert not any("LOCK TABLE" in stmt for stmt in conn.statements)
    assert not any("FOR UPDATE" in stmt for stmt in conn.statements)
    assert conn.events == ["rollback"]


def test_apply_takes_write_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    conn = _run_against_recording_engine(monkeypatch, apply=True)
    assert any("LOCK TABLE" in stmt for stmt in conn.statements)
    assert any("FOR UPDATE" in stmt for stmt in conn.statements)
    assert conn.events == ["commit"]


def test_main_stages_env_before_rotating_and_commits_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")
    calls: list[str] = []
    staged = tmp_path / "staged.env"
    staged.write_text("SECRET_KEY=new\n", encoding="utf-8")
    monkeypatch.setattr(rsk, "prepare_env_update", lambda *_a, **_k: (calls.append("prepare"), staged)[1])
    monkeypatch.setattr(rsk, "rotate", lambda **_k: (calls.append("rotate"), 0)[1])
    monkeypatch.setattr(rsk, "commit_env_update", lambda *_a, **_k: calls.append("commit"))
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--env-file", str(env), "--new-key", "N" * 32],
    )
    assert rsk.main() == 0
    assert calls == ["prepare", "rotate", "commit"]


def test_main_reports_staged_file_without_key_when_env_commit_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")
    monkeypatch.setattr(rsk, "rotate", lambda **_k: 0)

    def _commit_fails(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(rsk, "commit_env_update", _commit_fails)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--env-file", str(env), "--new-key", "K" * 32],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        assert rsk.main() == 1
    # The staged file is the only copy of the new .env: it must be kept
    # and its location reported, not deleted on a failed commit.  The
    # key itself lives in that file, so it must not also be printed.
    assert "K" * 32 not in caplog.text
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"
    assert (tmp_path / ".env.rotate-tmp").exists()
    assert ".rotate-tmp" in caplog.text


def test_main_passes_old_key_through_and_warns_about_recreate(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict[str, object] = {}
    monkeypatch.setattr(rsk, "rotate", lambda **kwargs: (captured.update(kwargs), 0)[1])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "rotate",
            "--apply",
            "--skip-env-update",
            "--old-key",
            "O" * 32,
            "--new-key",
            "N" * 32,
        ],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        assert rsk.main() == 0
    assert captured["old_key"] == "O" * 32
    assert captured["new_key"] == "N" * 32
    assert "docker compose up -d backend worker" in caplog.text
    assert "/opt/skylab/.env" in caplog.text
    # The only copy of the new key goes to stdout once, never to the log.
    assert "SECRET_KEY=" + "N" * 32 in capsys.readouterr().out
    assert "N" * 32 not in caplog.text


def test_main_rescue_run_with_new_key_already_current(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # .env already holds the new key; only rows written with the old key
    # remain to be re-encrypted, so the run must not be rejected as
    # "new and old are the same".
    captured: dict[str, object] = {}
    monkeypatch.setattr(settings, "SECRET_KEY", "N" * 32)
    monkeypatch.setattr(rsk, "rotate", lambda **kwargs: (captured.update(kwargs), 0)[1])
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "rotate",
            "--apply",
            "--skip-env-update",
            "--old-key",
            "O" * 32,
            "--new-key",
            "N" * 32,
        ],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        assert rsk.main() == 0
    assert captured["old_key"] == "O" * 32
    assert captured["new_key"] == "N" * 32
    assert "SECRET_KEY 未變，已補救用舊金鑰寫入的列" in caplog.text
    assert "docker compose up -d" not in caplog.text


def test_main_rescue_run_skips_env_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Without --skip-env-update a rescue run must still not stage or
    # commit .env: that would overwrite .env.bak, the only copy still
    # holding the old key.
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=" + "N" * 32 + "\n", encoding="utf-8")

    def _prepare_must_not_run(*_a: object, **_k: object) -> None:
        raise AssertionError("補救執行不應更新 .env")

    def _commit_must_not_run(*_a: object, **_k: object) -> None:
        raise AssertionError("補救執行不應提交 .env")

    monkeypatch.setattr(rsk, "prepare_env_update", _prepare_must_not_run)
    monkeypatch.setattr(rsk, "commit_env_update", _commit_must_not_run)
    monkeypatch.setattr(rsk, "rotate", lambda **_k: 0)
    monkeypatch.setattr(settings, "SECRET_KEY", "N" * 32)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "rotate",
            "--apply",
            "--env-file",
            str(env),
            "--old-key",
            "O" * 32,
            "--new-key",
            "N" * 32,
        ],
    )
    assert rsk.main() == 0
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=" + "N" * 32 + "\n"
    assert not (tmp_path / ".env.bak").exists()
    assert not (tmp_path / ".env.rotate-tmp").exists()


def test_main_rejects_same_old_and_new_key_without_fix_legacy_salt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _rotate_must_not_run(**_kwargs: object) -> int:
        raise AssertionError("舊金鑰與新金鑰相同時不應輪替")

    monkeypatch.setattr(settings, "SECRET_KEY", "S" * 32)
    monkeypatch.setattr(rsk, "rotate", _rotate_must_not_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "rotate",
            "--apply",
            "--skip-env-update",
            "--old-key",
            "O" * 32,
            "--new-key",
            "O" * 32,
        ],
    )
    with pytest.raises(SystemExit):
        rsk.main()


def test_rotate_with_explicit_old_and_new_keys_on_sqlite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A rescue run against a real (SQLite) engine: one row under the old
    # key and one already under the new key must both end up decryptable
    # with the new key, with no rows lost.
    old_key = "old-secret-key-for-rotation-test"
    new_key = "new-secret-key-for-rotation-test"
    old_fernet = security.derive_fernet(old_key)
    new_fernet = security.derive_fernet(new_key)
    engine = create_engine("sqlite://")
    metadata = MetaData()
    users = Table(
        "user",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("totp_secret_encrypted", String, nullable=True),
    )
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            users.insert(),
            [
                {
                    "id": 1,
                    "totp_secret_encrypted": old_fernet.encrypt(b"old-secret").decode(),
                },
                {
                    "id": 2,
                    "totp_secret_encrypted": new_fernet.encrypt(b"new-secret").decode(),
                },
            ],
        )
    monkeypatch.setattr(rsk, "engine", engine)
    assert (
        rsk.rotate(
            new_key=new_key,
            apply=True,
            skip_undecryptable=False,
            old_key=old_key,
        )
        == 0
    )
    with engine.connect() as conn:
        rows = list(conn.execute(users.select().order_by(users.c.id)))
    assert new_fernet.decrypt(rows[0][1].encode()) == b"old-secret"
    assert new_fernet.decrypt(rows[1][1].encode()) == b"new-secret"


def test_main_logs_and_reraises_when_rotate_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")

    def _rotate_raises(**_kwargs: object) -> int:
        raise RuntimeError("database unreachable")

    monkeypatch.setattr(rsk, "rotate", _rotate_raises)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--env-file", str(env), "--new-key", "N" * 32],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(RuntimeError, match="database unreachable"):
            rsk.main()
    assert ".env 未變更" in caplog.text
    assert ".rotate-tmp" in caplog.text
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"
    # The staged file is left in place and reported, not silently kept
    # or deleted without telling the operator.
    assert (tmp_path / ".env.rotate-tmp").exists()


def test_main_commit_uncertain_with_staged_file_hides_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # With a staged .env the new key already has a home on disk, so the
    # uncertain-commit report must point at the file, not print the value.
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")

    def _rotate_commit_uncertain(**_kwargs: object) -> int:
        raise rsk.CommitUncertainError("提交交易時發生錯誤") from RuntimeError(
            "connection dropped during commit"
        )

    monkeypatch.setattr(rsk, "rotate", _rotate_commit_uncertain)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--env-file", str(env), "--new-key", "K" * 32],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(rsk.CommitUncertainError):
            rsk.main()
    assert "K" * 32 not in caplog.text
    assert "確認方法" in caplog.text
    assert ".rotate-tmp" in caplog.text
    assert (tmp_path / ".env.rotate-tmp").exists()
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"


def test_main_prints_staged_file_and_reraises_on_keyboard_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Ctrl+C raises KeyboardInterrupt, which `except Exception` does not
    # catch: the staged .env must still be reported and left in place.
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")

    def _rotate_interrupted(**_kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(rsk, "rotate", _rotate_interrupted)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--env-file", str(env), "--new-key", "N" * 32],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(KeyboardInterrupt):
            rsk.main()
    assert ".rotate-tmp" in caplog.text
    assert ".env.bak" in caplog.text
    assert "未生效" not in caplog.text
    assert "確認方法" in caplog.text
    assert "N" * 32 not in caplog.text
    assert (tmp_path / ".env.rotate-tmp").exists()
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"


def test_main_keyboard_interrupt_without_staged_file_prints_key(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # With --skip-env-update there is no staged .env, so an interrupt
    # during COMMIT leaves the only copy of the new key in memory: it
    # must be printed together with how to tell whether the database
    # committed, instead of ending silently.
    def _rotate_interrupted(**_kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(rsk, "rotate", _rotate_interrupted)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--skip-env-update", "--new-key", "N" * 32],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(KeyboardInterrupt):
            rsk.main()
    assert "輪替被中斷，無法確定資料庫是否已提交。" in caplog.text
    assert "確認方法" in caplog.text
    # The only copy of the new key goes to stdout once, never to the log.
    assert "SECRET_KEY=" + "N" * 32 in capsys.readouterr().out
    assert "N" * 32 not in caplog.text


def test_main_keyboard_interrupt_in_preview_does_not_print_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A preview writes nothing, so an interrupt there must not print
    # the new key: nothing has been committed under it.
    def _rotate_interrupted(**_kwargs: object) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(rsk, "rotate", _rotate_interrupted)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--skip-env-update", "--new-key", "N" * 32],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(KeyboardInterrupt):
            rsk.main()
    assert "N" * 32 not in caplog.text


def test_main_commit_uncertain_prints_new_key_and_reraises(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _rotate_commit_uncertain(**_kwargs: object) -> int:
        raise rsk.CommitUncertainError("提交交易時發生錯誤") from RuntimeError(
            "connection dropped during commit"
        )

    monkeypatch.setattr(rsk, "rotate", _rotate_commit_uncertain)
    monkeypatch.setattr(rsk.secrets, "token_urlsafe", lambda _n: "K" * 48)
    monkeypatch.setattr(
        sys, "argv", ["rotate", "--apply", "--skip-env-update"]
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(rsk.CommitUncertainError):
            rsk.main()
    # Without --env-file there is no staged file holding the key, so
    # the generated key itself must be printed; claiming the database
    # was not committed would be wrong when COMMIT may have landed.
    # The key goes to stdout once, never to the log.
    assert "SECRET_KEY=" + "K" * 48 in capsys.readouterr().out
    assert "K" * 48 not in caplog.text
    assert "無法確定資料庫是否已提交" in caplog.text
    assert "資料庫未提交" not in caplog.text


def test_rotate_commit_failure_raises_commit_uncertain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_key = "old-secret-key-for-commit-test"
    new_key = "new-secret-key-for-commit-test"
    old_fernet = security.derive_fernet(old_key)
    engine = create_engine("sqlite://")
    metadata = MetaData()
    users = Table(
        "user",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("totp_secret_encrypted", String, nullable=True),
    )
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(
            users.insert(),
            [
                {
                    "id": 1,
                    "totp_secret_encrypted": old_fernet.encrypt(b"old-secret").decode(),
                }
            ],
        )
    monkeypatch.setattr(rsk, "engine", engine)
    monkeypatch.setattr(
        rsk,
        "ENCRYPTED_COLUMNS",
        (rsk.EncryptedColumn("user", "id", "totp_secret_encrypted"),),
    )

    from sqlalchemy.engine.base import Transaction

    def _commit_fails(self: object) -> None:
        raise RuntimeError("connection dropped during commit")

    monkeypatch.setattr(Transaction, "commit", _commit_fails)
    with pytest.raises(rsk.CommitUncertainError) as exc_info:
        rsk.rotate(
            new_key=new_key,
            apply=True,
            skip_undecryptable=False,
            old_key=old_key,
        )
    assert isinstance(exc_info.value.__cause__, RuntimeError)


def test_prepare_env_update_refuses_to_overwrite_leftover_staged_file(
    tmp_path: Path,
) -> None:
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")
    staged = tmp_path / ".env.rotate-tmp"
    staged.write_text("SECRET_KEY=only-copy-of-new-key\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="上次未完成"):
        rsk.prepare_env_update(env, "new-key-1234567890")

    assert staged.read_text(encoding="utf-8") == "SECRET_KEY=only-copy-of-new-key\n"
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"
    assert not (tmp_path / ".env.bak").exists()


@pytest.mark.skipif(os.name == "nt", reason="符號連結在 Windows 上不適用")
def test_write_secret_key_preserves_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real.env"
    real.write_text("DOMAIN=x\nSECRET_KEY=old\n", encoding="utf-8")
    link = tmp_path / ".env"
    link.symlink_to(real)

    rsk.write_secret_key(link, "new-key-1234567890")

    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == (
        "DOMAIN=x\nSECRET_KEY=new-key-1234567890\n"
    )
    assert link.read_text(encoding="utf-8") == real.read_text(encoding="utf-8")


@pytest.mark.skipif(os.name == "nt", reason="POSIX 擁有者在 Windows 上不適用")
def test_prepare_env_update_aborts_when_chown_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")

    def _chown_fails(*_a: object, **_k: object) -> None:
        raise OSError("permission denied")

    monkeypatch.setattr(os, "chown", _chown_fails)
    with pytest.raises(SystemExit, match="擁有者"):
        rsk.prepare_env_update(env, "new-key-1234567890")
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX 擁有者在 Windows 上不適用")
def test_prepare_env_update_reports_leftovers_when_staged_chown_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The backup is written first and the staged file second; failing
    # the staged chown leaves both on disk.  The abort must name both
    # paths (and no key value) before re-raising.
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")
    calls = {"count": 0}

    def _chown_fails_on_second(*_a: object, **_k: object) -> None:
        calls["count"] += 1
        if calls["count"] >= 2:
            raise OSError("permission denied")

    monkeypatch.setattr(os, "chown", _chown_fails_on_second)
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(SystemExit, match="擁有者"):
            rsk.prepare_env_update(env, "new-key-1234567890")
    assert ".env.bak" in caplog.text
    assert ".env.rotate-tmp" in caplog.text
    assert "new-key-1234567890" not in caplog.text
    assert (tmp_path / ".env.bak").exists()
    assert (tmp_path / ".env.rotate-tmp").exists()
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"


def test_prepare_env_update_reports_leftovers_when_write_aborts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Cross-platform equivalent of a chown abort: the second write
    # (the staged file) raises after creating the file, so both the
    # backup and the staged file are left behind.
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")
    original_write = rsk._write_file_with_mode
    calls = {"count": 0}

    def _write_fails_on_second(
        path: Path, content: str, mode: int, *, owner: object = None
    ) -> None:
        calls["count"] += 1
        if calls["count"] >= 2:
            path.write_text(content, encoding="utf-8")
            raise SystemExit("無法將擁有者改回")
        original_write(path, content, mode, owner=owner)  # type: ignore[arg-type]

    monkeypatch.setattr(rsk, "_write_file_with_mode", _write_fails_on_second)
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(SystemExit, match="擁有者"):
            rsk.prepare_env_update(env, "new-key-1234567890")
    assert ".env.bak" in caplog.text
    assert ".env.rotate-tmp" in caplog.text
    assert "new-key-1234567890" not in caplog.text
    assert (tmp_path / ".env.bak").exists()
    assert (tmp_path / ".env.rotate-tmp").exists()
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"


def test_main_reports_leftovers_and_reraises_when_prepare_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The second write (the staged file) is interrupted after creating
    # the file, so both the backup and the staged file are left behind
    # by the real prepare_env_update; main must only let the
    # KeyboardInterrupt through, without rotating.
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")
    original_write = rsk._write_file_with_mode
    calls = {"count": 0}

    def _write_interrupted_on_second(
        path: Path, content: str, mode: int, *, owner: object = None
    ) -> None:
        calls["count"] += 1
        if calls["count"] >= 2:
            path.write_text(content, encoding="utf-8")
            raise KeyboardInterrupt
        original_write(path, content, mode, owner=owner)  # type: ignore[arg-type]

    def _rotate_must_not_run(**_kwargs: object) -> int:
        raise AssertionError("staging 中斷後不應輪替")

    monkeypatch.setattr(rsk, "_write_file_with_mode", _write_interrupted_on_second)
    monkeypatch.setattr(rsk, "rotate", _rotate_must_not_run)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--env-file", str(env), "--new-key", "N" * 32],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(KeyboardInterrupt):
            rsk.main()
    assert ".env.bak" in caplog.text
    assert ".env.rotate-tmp" in caplog.text
    assert "N" * 32 not in caplog.text
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"


@pytest.mark.skipif(os.name == "nt", reason="POSIX 擁有者在 Windows 上不適用")
def test_main_reports_leftovers_when_staging_chown_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env = tmp_path / ".env"
    env.write_text("SECRET_KEY=old\n", encoding="utf-8")
    calls = {"count": 0}

    def _chown_fails_on_second(*_a: object, **_k: object) -> None:
        calls["count"] += 1
        if calls["count"] >= 2:
            raise OSError("permission denied")

    monkeypatch.setattr(os, "chown", _chown_fails_on_second)
    monkeypatch.setattr(
        sys,
        "argv",
        ["rotate", "--apply", "--env-file", str(env), "--new-key", "K" * 32],
    )
    with caplog.at_level(logging.INFO, logger="rotate_secret_key"):
        with pytest.raises(SystemExit, match="擁有者"):
            rsk.main()
    assert ".env.bak" in caplog.text
    assert ".env.rotate-tmp" in caplog.text
    assert "K" * 32 not in caplog.text
    assert env.read_text(encoding="utf-8") == "SECRET_KEY=old\n"


def test_write_secret_key_replaces_every_secret_key_line(tmp_path: Path) -> None:
    # dotenv / Compose 以最後一行為準；只改第一行會讓舊金鑰繼續生效。
    env = tmp_path / ".env"
    env.write_text(
        "SECRET_KEY=changethis\nDOMAIN=x\nSECRET_KEY=old\n", encoding="utf-8"
    )

    rsk.write_secret_key(env, "new-key")

    assert env.read_text(encoding="utf-8") == (
        "SECRET_KEY=new-key\nDOMAIN=x\nSECRET_KEY=new-key\n"
    )


class _FakeRestoreSession:
    """只實作還原驗證用得到的 ``expire_all`` 與 ``get`` 的假 session。"""

    def __init__(
        self, rows: dict[tuple[object, object], object]
    ) -> None:
        self._rows = rows

    def expire_all(self) -> None:
        pass

    def get(self, model: object, pk: object) -> object | None:
        return self._rows.get((model, pk))


def _assert_restored_rows(
    db: Session,
    *,
    user_id: uuid.UUID,
    record_id: uuid.UUID,
    totp_secret: str,
    login_password: str,
    hostname: str,
) -> None:
    """輪替回原金鑰後，重讀資料列並以目前設定的金鑰解開，確認還原真的生效。

    呼叫前 settings.SECRET_KEY 必須已還原、Fernet 快取已清除，否則
    decrypt_value 會沿用舊快取，驗證不到資料列是否還留在新金鑰下。
    """
    db.expire_all()
    user_row = db.get(User, user_id)
    assert user_row is not None and user_row.totp_secret_encrypted
    assert security.decrypt_value(user_row.totp_secret_encrypted) == totp_secret
    task_row = db.get(TaskRecord, record_id)
    assert task_row is not None
    payload = task_row.payload
    assert isinstance(payload, dict)
    assert payload["hostname"] == hostname
    assert security.decrypt_value(payload["login_password_enc"]) == login_password


def test_restored_rows_assertion_accepts_original_key_ciphertext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    original_key = "restore-check-original-key"
    user_id = uuid.uuid4()
    record_id = uuid.uuid4()
    original = security.derive_fernet(original_key)
    fake = _FakeRestoreSession(
        {
            (User, user_id): SimpleNamespace(
                totp_secret_encrypted=original.encrypt(b"JBSWY3DPEHPK3PXP").decode()
            ),
            (TaskRecord, record_id): SimpleNamespace(
                payload={
                    "hostname": "h",
                    "login_password_enc": original.encrypt(b"pw").decode(),
                }
            ),
        }
    )
    monkeypatch.setattr(settings, "SECRET_KEY", original_key)
    security._get_fernet.cache_clear()
    security._get_legacy_fernet.cache_clear()
    try:
        _assert_restored_rows(
            fake,  # type: ignore[arg-type]
            user_id=user_id,
            record_id=record_id,
            totp_secret="JBSWY3DPEHPK3PXP",
            login_password="pw",
            hostname="h",
        )
    finally:
        security._get_fernet.cache_clear()
        security._get_legacy_fernet.cache_clear()


def test_restored_rows_assertion_rejects_new_key_ciphertext(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from cryptography.fernet import InvalidToken

    user_id = uuid.uuid4()
    record_id = uuid.uuid4()
    new = security.derive_fernet("restore-check-new-key")
    fake = _FakeRestoreSession(
        {
            (User, user_id): SimpleNamespace(
                totp_secret_encrypted=new.encrypt(b"JBSWY3DPEHPK3PXP").decode()
            ),
            (TaskRecord, record_id): SimpleNamespace(
                payload={
                    "hostname": "h",
                    "login_password_enc": new.encrypt(b"pw").decode(),
                }
            ),
        }
    )
    monkeypatch.setattr(settings, "SECRET_KEY", "restore-check-original-key")
    security._get_fernet.cache_clear()
    security._get_legacy_fernet.cache_clear()
    try:
        with pytest.raises(InvalidToken):
            _assert_restored_rows(
                fake,  # type: ignore[arg-type]
                user_id=user_id,
                record_id=record_id,
                totp_secret="JBSWY3DPEHPK3PXP",
                login_password="pw",
                hostname="h",
            )
    finally:
        security._get_fernet.cache_clear()
        security._get_legacy_fernet.cache_clear()


def test_rotate_round_trip_on_user_table_and_task_payload(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``user`` is a reserved word: the generated SQL must quote it."""
    user = create_random_user(db)
    user.totp_secret_encrypted = security.encrypt_value("JBSWY3DPEHPK3PXP")
    db.add(user)
    record = TaskRecord(
        id=uuid.uuid4(),
        task_type="b16_rotate_test",
        user_id=user.id,
        payload={"hostname": "h", "login_password_enc": security.encrypt_value("pw")},
    )
    db.add(record)
    db.commit()

    monkeypatch.setattr(
        rsk,
        "ENCRYPTED_COLUMNS",
        (rsk.EncryptedColumn("user", "id", "totp_secret_encrypted"),),
    )
    original_key = settings.SECRET_KEY
    new_key = "test-rotated-secret-key"
    new_fernet = security.derive_fernet(new_key)

    try:
        assert rsk.rotate(new_key=new_key, apply=True, skip_undecryptable=True) == 0

        db.expire_all()
        user_row = db.get(type(user), user.id)
        assert user_row is not None and user_row.totp_secret_encrypted
        assert (
            new_fernet.decrypt(user_row.totp_secret_encrypted.encode()).decode()
            == "JBSWY3DPEHPK3PXP"
        )
        task_row = db.get(TaskRecord, record.id)
        assert task_row is not None
        # task_records.payload is a json column (dbm06): it must stay an object.
        payload = task_row.payload
        assert isinstance(payload, dict)
        assert payload["hostname"] == "h"
        assert new_fernet.decrypt(payload["login_password_enc"].encode()) == b"pw"
    finally:
        # Rotate back so the rest of the suite still decrypts with the test key.
        try:
            monkeypatch.setattr(settings, "SECRET_KEY", new_key)
            assert (
                rsk.rotate(
                    new_key=original_key, apply=True, skip_undecryptable=True
                )
                == 0
            )
        finally:
            monkeypatch.setattr(settings, "SECRET_KEY", original_key)
            # decrypt_value 沿用 lru_cache 的 Fernet；不清除的話會解到舊金鑰的
            # 快取，驗證不到還原是否真的生效。
            security._get_fernet.cache_clear()
            security._get_legacy_fernet.cache_clear()
            try:
                # 刪除測試資料之前先重讀並以原金鑰解開：若還原被略過，資料列
                # 仍留在新金鑰下，這裡會失敗，而不是留給後續測試才爆出。
                _assert_restored_rows(
                    db,
                    user_id=user.id,
                    record_id=record.id,
                    totp_secret="JBSWY3DPEHPK3PXP",
                    login_password="pw",
                    hostname="h",
                )
            finally:
                db.expire_all()
                task_row = db.get(TaskRecord, record.id)
                if task_row is not None:
                    db.delete(task_row)
                user_row = db.get(type(user), user.id)
                if user_row is not None:
                    db.delete(user_row)
                db.commit()
