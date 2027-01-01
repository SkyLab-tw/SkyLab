"""Rotate SECRET_KEY without losing the secrets encrypted under the old one.

SECRET_KEY does double duty in this project.  It signs JWTs -- rotating it just
forces everyone to log in again -- but ``app.core.security._get_fernet`` also
derives a Fernet key from it via PBKDF2, and that key encrypts credentials at
rest: Proxmox and LDAP passwords, the gateway SSH private key, the Cloudflare
API token, AI API credentials, per-resource SSH keys and login passwords, TOTP
secrets, the Web Push VAPID private key, pending VM request passwords and the
login passwords queued in clone task payloads.

Changing SECRET_KEY on its own therefore makes every one of those values
permanently undecryptable.  Losing the Proxmox passwords alone stops the
platform from talking to Proxmox at all.

This script re-encrypts each value: decrypt with the old key, encrypt with the
new one, all inside a single transaction.  Rows that fail to decrypt are
reported and left untouched rather than silently corrupted.

Usage
-----
Preview what would change (no writes, no .env edit)::

    python -m scripts.rotate_secret_key

Rotate for real, generating a new key and updating .env::

    python -m scripts.rotate_secret_key --apply

Rotate to a key you supply yourself::

    python -m scripts.rotate_secret_key --apply --new-key "<value>"

Stop the backend and the worker first.  Running services keep encrypting
with the old key (cached in memory) and write ciphertext the new key cannot
decrypt; on PostgreSQL this script locks the affected tables for the
duration of the run, but rows written after it commits are not covered.
Prefer a one-off container over ``docker compose exec`` into a running one::

    docker compose run --rm backend python -m scripts.rotate_secret_key --apply --skip-env-update

Inside the backend container the project .env is not mounted; run it there
with ``--skip-env-update`` (the new key is printed for you to put in .env
yourself), or point ``--env-file`` at the right file.  The .env is checked
and a staged replacement is prepared before the database is touched.

If rows written with the old key slip through anyway, rescue them with a
second run that names both keys explicitly::

    python -m scripts.rotate_secret_key --apply --old-key "<old>" --new-key "<new>"

A value that decrypts under neither the old nor the new key was encrypted under
some earlier key and is already unrecoverable.  The run aborts on those by
default; pass ``--skip-undecryptable`` to rotate everything else and leave them
as they are.

Legacy salt
-----------
The re-encryption migration once derived its Fernet key with the salt
``campus-cloud-fernet-v1`` before that salt was renamed to
``SkyLab-fernet-v1``.  Databases upgraded in between keep ciphertext under
the old salt, which the current salt cannot open.  A normal rotation
already tries the legacy salt when the current one fails and rewrites
such values under the new key, so no special step is needed there.  To
repair those values without changing SECRET_KEY (no .env edit, no
container recreation), run::

    python -m scripts.rotate_secret_key --apply --fix-legacy-salt

After a successful run, recreate the backend and the worker with
``docker compose up -d backend worker``.  ``docker compose restart`` reuses
the old containers and their environment, so it would keep using the old
key.  Every issued access and refresh token stops validating, so all users
must log in again.  On hosts deployed by GitHub Actions
(``deploy-pve-test.yml``), also write the new key into ``/opt/skylab/.env``:
each deployment copies that file over the checkout's .env.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import secrets
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import inspect, text

from app.core.config import settings
from app.core.db import engine
from app.core.security import _LEGACY_FERNET_SALT, derive_fernet

logger = logging.getLogger("rotate_secret_key")


class CommitUncertainError(RuntimeError):
    """``transaction.commit()`` itself raised, so the database may have committed.

    Distinct from failures before commit, which leave the database
    untouched.  A caller must not claim either state when this is raised.
    """


@dataclass(frozen=True)
class EncryptedColumn:
    table: str
    pk: str
    column: str
    # The column may still hold a legacy unencrypted PEM (web_push_config
    # stored the VAPID key in plaintext before it was encrypted at rest).
    legacy_plaintext_pem: bool = False


# Every column written through app.core.security.encrypt_value.
# tests/scripts/test_rotate_secret_key.py guards that new encrypted model
# columns get added here.
ENCRYPTED_COLUMNS: tuple[EncryptedColumn, ...] = (
    # dbw02 起已刪除；保留給尚未升級的環境（腳本會跳過不存在的欄位）
    EncryptedColumn("proxmox_config", "id", "encrypted_password"),
    EncryptedColumn("proxmox_connections", "id", "encrypted_password"),
    EncryptedColumn("ldap_config", "id", "encrypted_bind_password"),
    EncryptedColumn("gateway_config", "id", "encrypted_private_key"),
    EncryptedColumn("cloudflare_config", "id", "encrypted_api_token"),
    EncryptedColumn("ai_api_credentials", "id", "api_key_encrypted"),
    EncryptedColumn("resources", "vmid", "ssh_private_key_encrypted"),
    EncryptedColumn("resources", "vmid", "login_password_encrypted"),
    EncryptedColumn("resources", "vmid", "login_password_pending_encrypted"),
    EncryptedColumn("user", "id", "totp_secret_encrypted"),
    EncryptedColumn(
        "web_push_config", "id", "vapid_private_key_pem", legacy_plaintext_pem=True
    ),
    EncryptedColumn("vm_requests", "id", "password"),
)

# Fernet ciphertext embedded in a JSON column (json since dbm06, text before):
# TaskRecord.payload["login_password_enc"] (services/template/clone_service).
ENCRYPTED_JSON_FIELDS: tuple[EncryptedColumn, ...] = (
    EncryptedColumn("task_records", "id", "payload"),
)
_JSON_FIELD_KEY = "login_password_enc"

# In a column flagged legacy_plaintext_pem, a value neither key can decrypt but
# that looks like a PEM is legacy plaintext; encrypt it under the new key
# instead of treating it as lost.
_PLAINTEXT_PEM_MARKER = "-----BEGIN"


def _quote(identifier: str) -> str:
    # ``user`` is a reserved word in PostgreSQL, so every identifier is quoted.
    return '"' + identifier.replace('"', '""') + '"'


def _decrypt_or_none(fernet: Fernet, value: str) -> bytes | None:
    try:
        return fernet.decrypt(value.encode())
    except (InvalidToken, ValueError):
        return None


def rotate_value(
    value: str,
    *,
    old_fernet: Fernet,
    new_fernet: Fernet,
    legacy_plaintext_pem: bool = False,
    legacy_old_fernet: Fernet | None = None,
    legacy_new_fernet: Fernet | None = None,
) -> tuple[str, str | None]:
    """Re-encrypt one stored value.

    Returns ``(outcome, new_value)`` where outcome is ``"rotated"`` (new_value
    holds the new ciphertext), ``"skipped"`` (already under the new key) or
    ``"failed"`` (neither key decrypts it; leave it untouched).

    The legacy-salt Fernets cover ciphertext written while the salt was
    still ``campus-cloud-fernet-v1``: such a value decrypts only under the
    legacy salt, so it is re-encrypted under ``new_fernet`` (current salt)
    instead of being reported as lost.  A value already under the new key
    but still on the legacy salt is rotated too -- only a current-salt
    value counts as ``"skipped"``.
    """
    plain = _decrypt_or_none(old_fernet, value)
    if plain is not None:
        return "rotated", new_fernet.encrypt(plain).decode()
    if legacy_old_fernet is not None:
        plain = _decrypt_or_none(legacy_old_fernet, value)
        if plain is not None:
            return "rotated", new_fernet.encrypt(plain).decode()
    if _decrypt_or_none(new_fernet, value) is not None:
        return "skipped", None
    if legacy_new_fernet is not None:
        plain = _decrypt_or_none(legacy_new_fernet, value)
        if plain is not None:
            return "rotated", new_fernet.encrypt(plain).decode()
    # Already rotated, or written under a different key. Leave it alone --
    # overwriting would destroy the only copy.
    if legacy_plaintext_pem and value.startswith(_PLAINTEXT_PEM_MARKER):
        return "rotated", new_fernet.encrypt(value.encode()).decode()
    return "failed", None


def _load_json_payload(value: object) -> dict[str, Any] | None:
    """Return the payload as a dict, whether the column is json or legacy text.

    A json column comes back already parsed by the driver; a text column (an
    environment not yet upgraded past dbm06) comes back as the encoded string.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def _json_assignment(column_type: str) -> str:
    """SQL expression that assigns the ``:value`` JSON string to the column."""
    upper = column_type.upper()
    if upper == "JSONB":
        return "CAST(:value AS jsonb)"
    if upper == "JSON":
        return "CAST(:value AS json)"
    return ":value"


_SECRET_KEY_LINE = re.compile(r"^SECRET_KEY=.*$", re.MULTILINE)
# Same floor app.core.config warns about outside ENVIRONMENT=local.
_MIN_KEY_LENGTH = 32


def find_env_file(explicit: str | None = None) -> Path:
    """Locate the .env to update and make sure it has a SECRET_KEY line.

    Called before touching the database: rotating the stored values and then
    failing to update .env would leave every credential unreadable after the
    next restart.
    """
    env_path = (
        Path(explicit) if explicit else Path(__file__).resolve().parents[2] / ".env"
    )
    # Resolve a symlink to the real file: os.replace through the link would
    # replace the link itself, and the staged replacement must sit beside
    # the real file so its ownership can be preserved.
    env_path = env_path.resolve()
    if not env_path.exists():
        raise SystemExit(
            f"找不到 .env：{env_path}。用 --env-file 指定路徑；在容器內執行"
            "（.env 沒有掛進容器）時改用 --skip-env-update，完成後自行更新 .env。"
        )
    if not _SECRET_KEY_LINE.search(env_path.read_text(encoding="utf-8")):
        raise SystemExit(f"在 {env_path} 中找不到 SECRET_KEY= 這一行")
    if not os.access(env_path, os.W_OK) or not os.access(env_path.parent, os.W_OK):
        raise SystemExit(
            f"{env_path} 或其所在目錄不可寫；先修正權限再輪替，"
            "否則資料庫改完金鑰後 .env 無法更新。"
        )
    return env_path


def _write_file_with_mode(
    path: Path, content: str, mode: int, *, owner: tuple[int, int] | None = None
) -> None:
    """Write ``content`` to ``path`` and leave it with exactly ``mode``.

    ``os.open``'s mode only applies when the file is created, so chmod
    afterwards to cover a pre-existing file (e.g. an old .bak).  The mode is
    only enforced on POSIX; Windows has no equivalent permission bits.

    On POSIX, ``owner`` (the uid/gid of the file being replaced) is restored
    afterwards: a fresh staged file would otherwise take the process's
    uid/gid, so a root-run rotation of a deployment-owned ``.env`` would
    leave a root-owned file the deployment account cannot read.  A failed
    chown aborts staging, before the database is touched.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
        handle.write(content)
    if os.name != "nt":
        os.chmod(path, mode)
        if owner is not None:
            try:
                os.chown(path, owner[0], owner[1])
            except OSError as exc:
                raise SystemExit(
                    f"無法將 {path} 的擁有者改回 {owner[0]}:{owner[1]}（{exc}）；"
                    "先修正權限再輪替，否則資料庫改完金鑰後 .env 無法由原擁有者讀取。"
                ) from exc


def _report_leftover_env_files(env_path: Path) -> None:
    """Report any staged/backup .env files left behind by an aborted run.

    Only paths are reported, never file contents: both files may hold
    secrets, including the only copy of a new key.
    """
    for suffix in (".bak", ".rotate-tmp"):
        candidate = env_path.with_name(env_path.name + suffix)
        if candidate.exists():
            logger.error(
                "留下的檔案 %s 仍保留，請檢查後手動處理。", candidate
            )


def _log_backup_if_left(env_path: Path | None) -> None:
    if env_path is None:
        return
    backup = env_path.with_name(env_path.name + ".bak")
    if backup.exists():
        logger.error("備份檔 %s 也仍保留，請檢查後手動處理。", backup)


def _log_commit_uncertain_check(staged_env: Path | None) -> None:
    """Tell the operator how to tell whether the database committed.

    The check never prints a key value: with a staged .env the key lives
    in that file, and without one the caller writes the value to stdout
    itself after this message.
    """
    if staged_env is not None:
        logger.error(
            "確認方法：先不要修改 .env；用原金鑰執行預覽（不加 --apply），"
            "若預覽回報無法解密的值，表示資料庫已提交，"
            "請把暫存檔裡的 SECRET_KEY 寫進 .env；"
            "若沒有，表示未提交，可移除暫存檔後重新執行。"
        )
    else:
        logger.error(
            "確認方法：先不要修改 .env；用原金鑰執行預覽（不加 --apply），"
            "若預覽回報無法解密的值，表示資料庫已提交，"
            "請把 .env 的 SECRET_KEY 改成下面這個值："
        )


def _print_secret_key_once(new_key: str) -> None:
    """Write the only remaining copy of the new key to stdout, once.

    The key must not go through the logger: logging output can be
    collected by the host or Sentry.  The warning itself is logged
    without the value, so the operator still sees why the next stdout
    line is present.
    """
    logger.warning(
        "下面這行只在終端機 stdout 輸出一次，請立刻複製到安全位置；"
        "不要把這行寫進日誌、聊天紀錄或版控。"
    )
    sys.stdout.write(f"SECRET_KEY={new_key}\n")
    sys.stdout.flush()


def prepare_env_update(env_path: Path, new_key: str) -> Path:
    """Stage the new .env (plus a backup) without touching the original.

    Returns the staged file in the same directory.  Preparing this before
    the database is rotated means a failure here leaves the database
    untouched, and :func:`commit_env_update` is then a same-directory
    ``os.replace``.
    """
    # Resolve a symlink here too, so callers that bypass find_env_file
    # (e.g. write_secret_key) still replace the real file, not the link.
    env_path = env_path.resolve()
    staged = env_path.with_name(env_path.name + ".rotate-tmp")
    if staged.exists():
        # A leftover staged file may hold the only copy of a new key
        # from an interrupted rotation.  Overwriting it would destroy
        # that copy before anyone knows whether the database committed.
        raise SystemExit(
            f"發現上次未完成輪替留下的暫存檔 {staged}；它可能含有唯一的"
            "新金鑰，請先確認資料庫是否已提交，確認後自行移除該檔再重新執行，"
            "不可直接覆蓋。"
        )
    original = env_path.read_text(encoding="utf-8")
    if not _SECRET_KEY_LINE.search(original):
        raise SystemExit(f"在 {env_path} 中找不到 SECRET_KEY= 這一行")
    original_stat = env_path.stat()
    original_mode = stat.S_IMODE(original_stat.st_mode)
    owner = (
        (original_stat.st_uid, original_stat.st_gid) if os.name != "nt" else None
    )
    backup = env_path.with_name(env_path.name + ".bak")
    try:
        # Never wider than the original: the backup holds every other secret.
        _write_file_with_mode(
            backup, original, original_mode & 0o600 or 0o600, owner=owner
        )
        # A callable replacement: a user-supplied key may contain backslashes.
        # Replace every SECRET_KEY line: dotenv and Compose use the last one, so
        # updating only the first would leave the old key in effect.
        updated = _SECRET_KEY_LINE.sub(lambda _: f"SECRET_KEY={new_key}", original)
        _write_file_with_mode(staged, updated, original_mode, owner=owner)
    except (KeyboardInterrupt, SystemExit, Exception):
        # Aborting here (e.g. a chown failure) leaves the backup and/or
        # the staged file on disk, possibly holding the only copy of a
        # new key.  Name what was left before re-raising, without
        # printing any key or other secret.
        _report_leftover_env_files(env_path)
        raise
    return staged


def commit_env_update(staged: Path, env_path: Path) -> None:
    """Atomically move a staged .env prepared by :func:`prepare_env_update`."""
    # Resolve here as well: replacing through a symlink would replace
    # the link itself instead of the real file it points to.
    env_path = env_path.resolve()
    os.replace(staged, env_path)
    logger.info("已更新 %s", env_path.name)
    logger.warning(
        "原檔備份於 %s（含舊金鑰與其他密碼）；確認無誤後請刪除備份。",
        env_path.with_name(env_path.name + ".bak").name,
    )


def write_secret_key(env_path: Path, new_key: str) -> None:
    """Replace the SECRET_KEY line in .env, preserving everything else."""
    commit_env_update(prepare_env_update(env_path, new_key), env_path)


# Compose expands $VAR in unquoted .env values and treats " #" as a comment,
# while the database encrypts the raw string: a key with such characters
# would be read back truncated.  secrets.token_urlsafe only emits these.
_NEW_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]+")


def validate_new_key(new_key: str) -> None:
    if not _NEW_KEY_PATTERN.fullmatch(new_key):
        raise SystemExit(
            "新的 SECRET_KEY 只能包含英數字、連字號與底線；"
            "其他字元（例如 $、空白、#、引號）在 Docker Compose 讀取 .env 時會被"
            "展開或截斷，讓服務讀到的金鑰和加密用的不同。"
        )


def _row_lock_clause(take_lock: bool) -> str:
    # FOR UPDATE locks each row until commit/rollback, so a concurrent
    # writer cannot slip a change in between the SELECT and the UPDATE.
    return " FOR UPDATE" if take_lock else ""


def rotate(
    *,
    new_key: str,
    apply: bool,
    skip_undecryptable: bool,
    old_key: str | None = None,
) -> int:
    old_key_value = old_key if old_key is not None else settings.SECRET_KEY
    old_fernet = derive_fernet(old_key_value)
    new_fernet = derive_fernet(new_key)
    # Same keys under the pre-rename salt, so ciphertext from databases
    # upgraded before the rename is rescued instead of reported lost.
    legacy_old_fernet = derive_fernet(old_key_value, salt=_LEGACY_FERNET_SALT)
    legacy_new_fernet = derive_fernet(new_key, salt=_LEGACY_FERNET_SALT)
    inspector = inspect(engine)
    existing_tables = set(inspector.get_table_names())

    rotated = skipped = failed = 0

    def column_exists(spec: EncryptedColumn) -> bool:
        if spec.table not in existing_tables:
            logger.info("略過 %s.%s（資料表不存在）", spec.table, spec.column)
            return False
        columns = {c["name"] for c in inspector.get_columns(spec.table)}
        if spec.column not in columns:
            logger.info("略過 %s.%s（欄位不存在）", spec.table, spec.column)
            return False
        return True

    def json_column_type(spec: EncryptedColumn) -> str:
        for c in inspector.get_columns(spec.table):
            if c["name"] == spec.column:
                return str(c["type"])
        return ""

    def tally(outcome: str, spec: EncryptedColumn, pk: object) -> None:
        nonlocal rotated, skipped, failed
        if outcome == "rotated":
            rotated += 1
        elif outcome == "skipped":
            skipped += 1
            logger.info(
                "已是新金鑰加密，略過：%s.%s pk=%s", spec.table, spec.column, pk
            )
        else:
            failed += 1
            logger.error(
                "無法用舊金鑰解密：%s.%s pk=%s（已略過，未修改）",
                spec.table, spec.column, pk,
            )

    # An explicit transaction so a preview writes nothing and a real run is
    # all-or-nothing: a partially rotated table would be unrecoverable.
    with engine.connect() as conn:
        transaction = conn.begin()
        is_postgresql = engine.dialect.name == "postgresql"
        # Only a real run blocks writers.  A preview rolls back and only
        # reads, so taking write locks would stop other sessions from
        # writing these tables for the duration of a read-only pass.
        lock_rows = apply and is_postgresql
        if lock_rows:
            # SHARE ROW EXCLUSIVE conflicts with the ROW EXCLUSIVE lock a
            # write takes, so no other session can write these tables until
            # we commit or roll back.
            lock_tables = sorted(
                {
                    spec.table
                    for spec in (*ENCRYPTED_COLUMNS, *ENCRYPTED_JSON_FIELDS)
                    if spec.table in existing_tables
                }
            )
            for table in lock_tables:
                conn.execute(
                    text(f"LOCK TABLE {_quote(table)} IN SHARE ROW EXCLUSIVE MODE")
                )
        for spec in ENCRYPTED_COLUMNS:
            if not column_exists(spec):
                continue
            table, pk_col, col = (
                _quote(spec.table), _quote(spec.pk), _quote(spec.column)
            )
            rows = conn.execute(
                text(
                    f"SELECT {pk_col} AS pk, {col} AS value FROM {table} "
                    f"WHERE {col} IS NOT NULL AND {col} <> ''"
                    f"{_row_lock_clause(lock_rows)}"
                )
            ).all()

            for row in rows:
                outcome, new_value = rotate_value(
                    row.value,
                    old_fernet=old_fernet,
                    new_fernet=new_fernet,
                    legacy_plaintext_pem=spec.legacy_plaintext_pem,
                    legacy_old_fernet=legacy_old_fernet,
                    legacy_new_fernet=legacy_new_fernet,
                )
                tally(outcome, spec, row.pk)
                if apply and new_value is not None:
                    # Compare against the value just read: never overwrite a
                    # value that changed after the SELECT.
                    conn.execute(
                        text(
                            f"UPDATE {table} SET {col} = :value "
                            f"WHERE {pk_col} = :pk AND {col} = :old_value"
                        ),
                        {"value": new_value, "pk": row.pk, "old_value": row.value},
                    )

            logger.info("%s.%s：%d 筆", spec.table, spec.column, len(rows))

        for spec in ENCRYPTED_JSON_FIELDS:
            if not column_exists(spec):
                continue
            table, pk_col, col = (
                _quote(spec.table), _quote(spec.pk), _quote(spec.column)
            )
            # dbm06 起是 json 型別（之前是 text）：json 沒有 LIKE 運算子，
            # 先轉成 text 再比對；寫回時也要轉回欄位原本的型別。
            new_value_sql = _json_assignment(json_column_type(spec))
            rows = conn.execute(
                text(
                    f"SELECT {pk_col} AS pk, {col} AS value FROM {table} "
                    f"WHERE CAST({col} AS text) LIKE :needle"
                    f"{_row_lock_clause(lock_rows)}"
                ),
                {"needle": f'%"{_JSON_FIELD_KEY}"%'},
            ).all()

            count = 0
            for row in rows:
                payload = _load_json_payload(row.value)
                if payload is None:
                    continue
                enc = payload.get(_JSON_FIELD_KEY)
                if not isinstance(enc, str) or not enc:
                    continue
                count += 1
                outcome, new_value = rotate_value(
                    enc,
                    old_fernet=old_fernet,
                    new_fernet=new_fernet,
                    legacy_old_fernet=legacy_old_fernet,
                    legacy_new_fernet=legacy_new_fernet,
                )
                tally(outcome, spec, row.pk)
                if apply and new_value is not None:
                    payload[_JSON_FIELD_KEY] = new_value
                    # Legacy text columns come back as the raw string, so the
                    # guard can compare it exactly; a parsed json column is
                    # covered by FOR UPDATE instead.
                    if isinstance(row.value, str):
                        guard_sql = f" AND CAST({col} AS text) = :old_value"
                        params: dict[str, Any] = {
                            "value": json.dumps(payload),
                            "pk": row.pk,
                            "old_value": row.value,
                        }
                    else:
                        guard_sql = ""
                        params = {"value": json.dumps(payload), "pk": row.pk}
                    conn.execute(
                        text(
                            f"UPDATE {table} SET {col} = {new_value_sql} "
                            f"WHERE {pk_col} = :pk{guard_sql}"
                        ),
                        params,
                    )

            logger.info(
                "%s.%s[%s]：%d 筆", spec.table, spec.column, _JSON_FIELD_KEY, count
            )

        if apply and (not failed or skip_undecryptable):
            try:
                transaction.commit()
            except Exception as exc:
                # COMMIT may have reached the database before the
                # connection dropped, so the new ciphertext may already
                # be durable.  Report it as uncertain instead of
                # letting the caller claim the database is unchanged.
                raise CommitUncertainError(
                    "提交交易時發生錯誤，無法確定資料庫是否已提交"
                ) from exc
        else:
            transaction.rollback()

    verb = "已重新加密" if apply else "可重新加密"
    logger.info("─" * 56)
    logger.info("%s %d 筆；略過 %d 筆；失敗 %d 筆", verb, rotated, skipped, failed)

    if failed and not skip_undecryptable:
        logger.error(
            "有 %d 筆無法用舊金鑰解密；資料庫已回滾，.env 未變更。"
            "請先確認目前的 SECRET_KEY 正確；若確認這些值本來就已失效，"
            "加上 --skip-undecryptable 可略過它們繼續輪替。",
            failed,
        )
        return 1
    if failed:
        logger.warning(
            "已略過 %d 筆無法解密的值（維持原樣，仍然無法使用）。", failed
        )
    return 0


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="實際寫入資料庫並更新 .env；未指定時只做預覽",
    )
    parser.add_argument(
        "--new-key",
        default=None,
        help="指定新的 SECRET_KEY；未指定時自動產生",
    )
    parser.add_argument(
        "--old-key",
        default=None,
        help="用哪把舊金鑰解密；預設用目前的 SECRET_KEY。"
        "輪替後仍有舊金鑰寫入的列時，用 --old-key <舊金鑰> --new-key <新金鑰> 再跑一次補救",
    )
    parser.add_argument(
        "--fix-legacy-salt",
        action="store_true",
        help="只把舊 salt（campus-cloud-fernet-v1）加密的密文改寫成目前的 salt；"
        "SECRET_KEY 不變，不更新 .env，也不必重建容器。--old-key 指定要解密的金鑰，"
        "預設用目前的 SECRET_KEY",
    )
    parser.add_argument(
        "--skip-undecryptable",
        action="store_true",
        help="遇到舊金鑰也解不開的值時，略過它們而非中止（那些值本來就已失效）",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="要更新的 .env 路徑；預設為專案根目錄的 .env",
    )
    parser.add_argument(
        "--skip-env-update",
        action="store_true",
        help="不改 .env（例如在容器內執行、.env 不在容器裡），改為印出新金鑰由你自行更新",
    )
    args = parser.parse_args()

    if args.fix_legacy_salt:
        # Repair only the salt: the same SECRET_KEY is used on both sides,
        # so there is no new key to validate or write into .env.
        if args.new_key is not None and args.new_key != (
            args.old_key or settings.SECRET_KEY
        ):
            raise SystemExit(
                "--fix-legacy-salt 不換 SECRET_KEY；--new-key 只能等於 --old-key"
            )
        new_key = args.old_key or settings.SECRET_KEY
    else:
        # Compare against the key actually used to decrypt, not the current
        # SECRET_KEY: a rescue run targets the key .env already holds and
        # decrypts with the older one, so new_key == settings.SECRET_KEY
        # is exactly the case that must be allowed.
        old_key_value = args.old_key or settings.SECRET_KEY
        new_key = args.new_key or secrets.token_urlsafe(48)
        if new_key == old_key_value:
            raise SystemExit("新舊 SECRET_KEY 相同，無需輪替")
        if len(new_key) < _MIN_KEY_LENGTH:
            raise SystemExit(f"新的 SECRET_KEY 至少要 {_MIN_KEY_LENGTH} 個字元")
        validate_new_key(new_key)

    # A rescue run names the old key explicitly and targets the key .env
    # already holds: only the stored values need fixing. Staging or
    # committing .env would also overwrite .env.bak, the only copy still
    # holding the old key, so both steps are skipped for it.
    key_already_current = (
        not args.fix_legacy_salt
        and args.old_key is not None
        and new_key == settings.SECRET_KEY
    )

    env_path: Path | None = None
    staged_env: Path | None = None
    if (
        args.apply
        and not args.skip_env_update
        and not args.fix_legacy_salt
        and not key_already_current
    ):
        env_path = find_env_file(args.env_file)
        # Stage the replacement (and the backup) before touching the
        # database: if staging fails, nothing was rotated.  A staging
        # failure that leaves files behind is reported inside
        # prepare_env_update before it re-raises.
        staged_env = prepare_env_update(env_path, new_key)

    if not args.apply:
        logger.info("── 預覽模式（不寫入任何東西）──")

    try:
        exit_code = rotate(
            new_key=new_key,
            apply=args.apply,
            skip_undecryptable=args.skip_undecryptable,
            old_key=args.old_key,
        )
    except CommitUncertainError as exc:
        # transaction.commit() itself failed: the database may have
        # committed before the error surfaced, so neither state can be
        # claimed.  Keep the only copy of the new key (in the staged
        # file when one was prepared, or printed below when
        # --skip-env-update was used) and tell the operator how to
        # tell which state they are in before touching .env or
        # rerunning.
        logger.error("輪替失敗（%s）；無法確定資料庫是否已提交。", exc)
        if staged_env is not None:
            logger.error(
                "暫存檔 %s 含有可能已生效的新金鑰；確認資料庫是否已提交之前，"
                "請勿刪除，也不要直接重新執行輪替。",
                staged_env,
            )
            _log_backup_if_left(env_path)
            _log_commit_uncertain_check(staged_env)
        elif not args.fix_legacy_salt:
            _log_commit_uncertain_check(None)
            _print_secret_key_once(new_key)
        raise
    except KeyboardInterrupt:
        # Ctrl+C is a BaseException, so the handler below does not see
        # it: without this, the staged .env would be left behind with
        # no message at all.  The transaction rolls back when the
        # connection closes, but whether the interrupt landed mid-COMMIT
        # is not knowable here, so do not claim either database state.
        if staged_env is not None:
            logger.error(
                "輪替被中斷，無法確定資料庫是否已提交；暫存檔 %s 含有可能已生效的新金鑰，"
                "確認前請勿刪除。",
                staged_env,
            )
            _log_backup_if_left(env_path)
            _log_commit_uncertain_check(staged_env)
        elif args.apply and not args.fix_legacy_salt and not key_already_current:
            # No staged .env: the new key exists only in memory.  If the
            # interrupt landed during COMMIT the database may already use
            # it, so report it the same way as an uncertain commit without
            # a staged file.  Preview runs, --fix-legacy-salt and rescue
            # runs already holding the key in .env must not print a key.
            logger.error("輪替被中斷，無法確定資料庫是否已提交。")
            _log_commit_uncertain_check(None)
            _print_secret_key_once(new_key)
        raise
    except Exception as exc:
        # Failures before transaction.commit() leave the database
        # untouched, so .env was not changed either.  The staged
        # replacement (if any) still holds the uncommitted new key and
        # every other secret; leave it in place and say where it is
        # instead of silently discarding or keeping it unnoticed.
        logger.error("輪替失敗（%s）；.env 未變更，資料庫未提交。", exc)
        if staged_env is not None:
            logger.error(
                "暫存檔 %s 仍保留未生效的新金鑰與其他機密，請檢查後手動處理。",
                staged_env,
            )
            _log_backup_if_left(env_path)
        raise
    if exit_code != 0:
        if staged_env is not None:
            staged_env.unlink(missing_ok=True)
        return exit_code

    if args.apply:
        if args.fix_legacy_salt:
            logger.info(
                "完成。舊 salt 的密文已改寫成目前的 salt；SECRET_KEY 未變，"
                "不用更新 .env，也不用重建 backend 與 worker。"
            )
        elif key_already_current:
            logger.info("完成。SECRET_KEY 未變，已補救用舊金鑰寫入的列。")
        elif staged_env is not None and env_path is not None:
            try:
                commit_env_update(staged_env, env_path)
            except OSError as exc:
                # The database is already committed under the new key: the
                # key must not be lost with this process, and the staged
                # file is still the only copy of the new .env. Keep it and
                # say so, rather than deleting it on the assumption the
                # database state is known.
                logger.error("寫入 .env 失敗（%s）；資料庫已改用新金鑰加密。", exc)
                logger.error(
                    "暫存檔 %s 仍保留新金鑰的 .env 內容，請勿刪除；"
                    "資料庫已提交，唯一的新金鑰就在這份暫存檔裡，"
                    "請手動把它的 SECRET_KEY 寫進 .env（backend 與 worker 共用）。",
                    staged_env,
                )
                return 1
        else:
            logger.warning(
                "資料庫已改用新金鑰加密，但 .env 未更新。請立刻把 .env 的 "
                "SECRET_KEY 改成下面這個值（backend 與 worker 共用）："
            )
            _print_secret_key_once(new_key)
            logger.warning(
                "若這台主機由 GitHub Actions 部署（deploy-pve-test.yml），"
                "也要把同一把金鑰寫進 /opt/skylab/.env，否則下次部署會用舊值蓋回來。"
            )
        if not args.fix_legacy_salt and not key_already_current:
            logger.info(
                "完成。請用 docker compose up -d backend worker 重建 backend 與 worker"
                "（docker compose restart 不會讀到新的 .env）；所有使用者需要重新登入。"
                "若由 GitHub Actions 部署，也要把新金鑰同步寫進 /opt/skylab/.env。"
            )
    else:
        logger.info("預覽結束。加上 --apply 才會實際輪替。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
