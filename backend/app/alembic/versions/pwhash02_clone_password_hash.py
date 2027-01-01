"""把舊克隆機器的自訂登入密碼也轉成雜湊。

``pwhash01`` 讓使用者自訂的登入密碼只留 SHA-512 crypt 雜湊，但只轉了由申請單
建立的機器。從範本克隆的機器沒有申請單（``request_id`` 是 NULL），使用者自己填的
密碼仍以可解密的形式留在 ``resources``，也留在當時克隆任務的 ``payload``。

只看不屬於申請單、批次建機與班級的範本機器，逐欄判斷密碼是不是使用者自訂的：

- 克隆任務的 ``payload`` 存著同一組密碼：使用者克隆時自己填的。
- 不符合平台代發的格式：代發的密碼從開始保存以來一律是 12 碼、只用
  ``PASSWORD_ALPHABET`` 的字元，不符合的就是克隆時或之後重設時自己填的。

兩者都不是就當成平台代發，原樣保留：那是要給擁有者看的，轉掉他就查不到了。重設成
剛好符合代發格式的自訂密碼分辨不出來，會留著，下次重設時才換成雜湊。解不開的值
（金鑰換過或資料毀損）無法判斷，也不動，只記下 VMID。

另外清掉已成功的克隆任務 ``payload`` 裡的密碼。現在的版本建好機器就會清，只有舊
紀錄還留著；失敗的任務重送時要用，不清。

可以重跑。轉成雜湊後無法還原，downgrade 不做事；忘記密碼時要重設。

Revision ID: pwhash02
Revises: envdraft02
Create Date: 2027-01-01
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from typing import Any

import sqlalchemy as sa
from alembic import op

logger = logging.getLogger("alembic.runtime.migration")

revision = "pwhash02"
down_revision = "envdraft02"
branch_labels = None
depends_on = None

_CLONE_TASK = "template.clone"
_PAYLOAD_KEYS = ("login_password_enc", "login_password_hash")
# 與 app/utils/login_password.py 的 PASSWORD_ALPHABET、PASSWORD_LENGTH 相同。這裡
# 判斷的是已經存下來的密碼，所以寫死當時的格式，不跟著程式改
_GENERATED = re.compile(r"[a-kmnp-zAC-HJ-NP-Z2-9]{12}")

_resources = sa.table(
    "resources",
    sa.column("vmid", sa.Integer()),
    sa.column("request_id", sa.Uuid()),
    sa.column("batch_job_id", sa.Uuid()),
    sa.column("teaching_class_id", sa.Uuid()),
    sa.column("template_id", sa.Integer()),
    sa.column("login_password_encrypted", sa.String()),
    sa.column("login_password_pending_encrypted", sa.String()),
    sa.column("login_password_hash", sa.String()),
    sa.column("login_password_pending_hash", sa.String()),
)
_tasks = sa.table(
    "task_records",
    sa.column("id", sa.Uuid()),
    sa.column("task_type", sa.String()),
    sa.column("status", sa.String()),
    sa.column("resource_vmid", sa.Integer()),
    sa.column("payload", sa.JSON()),
)


def _decrypt(encrypted: str, *, what: str) -> str | None:
    from cryptography.fernet import InvalidToken

    from app.core.security import decrypt_value

    try:
        return decrypt_value(encrypted)
    except (InvalidToken, ValueError):
        logger.warning("pwhash02: %s cannot be decrypted; leaving it as is", what)
        return None


def _succeeded_clone_tasks() -> list[Any]:
    # status 在 PostgreSQL 是列舉型別，轉成文字才能和字串比對
    return list(
        op.get_bind().execute(
            sa.select(_tasks.c.id, _tasks.c.resource_vmid, _tasks.c.payload)
            .where(_tasks.c.task_type == _CLONE_TASK)
            .where(sa.cast(_tasks.c.status, sa.String) == "succeeded")
        )
    )


def _typed_passwords(tasks: list[Any]) -> dict[int, set[str]]:
    """``{vmid: 克隆時使用者自己填的密碼}``。"""
    typed: dict[int, set[str]] = defaultdict(set)
    for task_id, vmid, payload in tasks:
        encrypted = payload.get(_PAYLOAD_KEYS[0]) if isinstance(payload, dict) else None
        if vmid is None or not encrypted:
            continue
        password = _decrypt(str(encrypted), what=f"password of clone task {task_id}")
        if password is not None:
            typed[int(vmid)].add(password)
    return typed


def _hash_custom_passwords(typed: dict[int, set[str]]) -> tuple[int, int]:
    """回傳（轉成雜湊的機器數, 保留代發密碼的機器數）。"""
    from app.utils.login_password import hash_login_password

    bind = op.get_bind()
    columns = (
        (_resources.c.login_password_encrypted, _resources.c.login_password_hash),
        (
            _resources.c.login_password_pending_encrypted,
            _resources.c.login_password_pending_hash,
        ),
    )
    rows = bind.execute(
        sa.select(_resources.c.vmid, *(encrypted for encrypted, _hash in columns))
        .where(_resources.c.request_id.is_(None))
        .where(_resources.c.batch_job_id.is_(None))
        .where(_resources.c.teaching_class_id.is_(None))
        .where(_resources.c.template_id.is_not(None))
        .where(sa.or_(*(encrypted.is_not(None) for encrypted, _hash in columns)))
        .order_by(_resources.c.vmid)
    ).all()
    converted = kept = 0
    for vmid, *stored in rows:
        values: dict[str, str | None] = {}
        for (encrypted_column, hash_column), encrypted in zip(
            columns, stored, strict=True
        ):
            if not encrypted:
                continue
            password = _decrypt(encrypted, what=f"login password of VMID {vmid}")
            if password is None:
                continue
            if password in typed.get(vmid, ()) or not _GENERATED.fullmatch(password):
                values[encrypted_column.name] = None
                values[hash_column.name] = hash_login_password(password)
        if not values:
            kept += 1
            continue
        bind.execute(
            sa.update(_resources).where(_resources.c.vmid == vmid).values(**values)
        )
        converted += 1
    return converted, kept


def _scrub_task_payloads(tasks: list[Any]) -> int:
    bind = op.get_bind()
    scrubbed = 0
    for task_id, _vmid, payload in tasks:
        if not isinstance(payload, dict) or not any(
            payload.get(key) for key in _PAYLOAD_KEYS
        ):
            continue
        bind.execute(
            sa.update(_tasks)
            .where(_tasks.c.id == task_id)
            .values(payload={**payload, **dict.fromkeys(_PAYLOAD_KEYS)})
        )
        scrubbed += 1
    return scrubbed


def upgrade() -> None:
    tasks = _succeeded_clone_tasks()
    converted, kept = _hash_custom_passwords(_typed_passwords(tasks))
    scrubbed = _scrub_task_payloads(tasks)
    logger.info(
        "pwhash02: hashed user-chosen login passwords of %s cloned machines, kept "
        "platform-generated ones of %s, scrubbed %s clone task payloads",
        converted,
        kept,
        scrubbed,
    )


def downgrade() -> None:
    # 雜湊還原不了密碼
    pass


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
