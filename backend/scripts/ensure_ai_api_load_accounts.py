"""Create or clean up the student accounts used by the public AI API load test.

Only for test environments. Each account is a plain student (no quota
override), so the load test exercises the default 20 requests/minute and
3 requests in progress. Keys go to a new owner-only dotenv file as
``CCAI_API_KEY_01`` … ``CCAI_API_KEY_NN``; they are never printed or logged.

    python scripts/ensure_ai_api_load_accounts.py --count 40 --output /tmp/.env.ai-api-load.local
    python scripts/ensure_ai_api_load_accounts.py --cleanup
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
from pathlib import Path
from typing import Final

from sqlmodel import Session, col, delete, select

from app.core.config import settings
from app.core.db import engine
from app.core.security import get_password_hash
from app.models import (
    AIAPICredential,
    AIAPIRequest,
    AIAPIRequestStatus,
    AIAPIUsage,
    User,
    UserRole,
)
from app.schemas import AIAPIRequestCreate, AIAPIRequestReview
from app.services.llm_gateway import ai_gateway_service

LOAD_EMAIL_PREFIX = "ai-api-load-"
LOAD_EMAIL_DOMAIN = "@example.com"
LOAD_EMAIL_RE = re.compile(r"ai-api-load-\d{2}@example\.com")
LOAD_KEY_NAME = "ai-load-test"
LOAD_KEY_PURPOSE = "Public AI API load test account (test environment only)."
LOAD_KEY_DURATION: Final = "7d"  # 涵蓋測試環境驗收期間；重跑即換新金鑰
MAX_ACCOUNTS = 99


def load_email(number: int) -> str:
    return f"{LOAD_EMAIL_PREFIX}{number:02d}{LOAD_EMAIL_DOMAIN}"


def _refuse_production() -> None:
    if settings.ENVIRONMENT == "production":
        raise RuntimeError("load test accounts must not be created in production")


def _load_accounts(session: Session) -> list[User]:
    """只認得 ai-api-load-NN@example.com；其他帳號一律不碰。"""
    candidates = session.exec(
        select(User).where(
            col(User.email).startswith(LOAD_EMAIL_PREFIX, autoescape=True)
        )
    ).all()
    return [user for user in candidates if LOAD_EMAIL_RE.fullmatch(user.email)]


def _active_admin(session: Session) -> User:
    reviewer = session.exec(
        select(User)
        .where(User.role == UserRole.admin)
        .where(col(User.is_active).is_(True))
        .where(col(User.deleted_at).is_(None))
        .order_by(col(User.created_at), col(User.id))
    ).first()
    if reviewer is None:
        raise RuntimeError("an active administrator is required to approve the keys")
    return reviewer


def _ensure_account(session: Session, number: int) -> User:
    email = load_email(number)
    user = session.exec(select(User).where(User.email == email)).first()
    if user is None:
        user = User(
            email=email,
            full_name=f"AI load test {number:02d}",
            hashed_password=get_password_hash(secrets.token_urlsafe(32)),
            role=UserRole.student,
        )
    # 重跑時也還原成預設學生帳號：啟用、未刪除、沒有額度覆寫
    user.role = UserRole.student
    user.deleted_at = None
    user.is_active = True
    user.ai_rpm_override = None
    session.add(user)
    session.commit()
    session.refresh(user)
    return user


def _revoke_keys(session: Session, user: User) -> None:
    credentials = session.exec(
        select(AIAPICredential)
        .where(AIAPICredential.user_id == user.id)
        .where(col(AIAPICredential.revoked_at).is_(None))
    ).all()
    for credential in credentials:
        ai_gateway_service.delete_credential(
            session=session, credential_id=credential.id, current_user=user
        )


def _issue_key(session: Session, user: User, reviewer: User) -> str:
    created = ai_gateway_service.create_request(
        session=session,
        request_in=AIAPIRequestCreate(
            purpose=LOAD_KEY_PURPOSE,
            api_key_name=LOAD_KEY_NAME,
            duration=LOAD_KEY_DURATION,
        ),
        user=user,
    )
    ai_gateway_service.review_request(
        session=session,
        request_id=created.id,
        review_data=AIAPIRequestReview(status=AIAPIRequestStatus.approved),
        reviewer=reviewer,
    )
    credential = session.exec(
        select(AIAPICredential)
        .where(AIAPICredential.request_id == created.id)
        .where(col(AIAPICredential.revoked_at).is_(None))
    ).one_or_none()
    if credential is None:
        raise RuntimeError("the approved load test key was not created")
    detail = ai_gateway_service.get_credential(
        session=session, credential_id=credential.id, current_user=user
    )
    if detail.api_key is None or not detail.api_key.startswith("ccai_"):
        raise RuntimeError("the new load test key cannot be recovered")
    return detail.api_key


def ensure_ai_api_load_accounts(session: Session, *, count: int) -> list[str]:
    """建立或沿用 count 個學生測試帳號，每個發 1 把新金鑰；舊金鑰全部失效。"""
    _refuse_production()
    if not 1 <= count <= MAX_ACCOUNTS:
        raise ValueError(f"count must be between 1 and {MAX_ACCOUNTS}")
    reviewer = _active_admin(session)
    for user in _load_accounts(session):
        _revoke_keys(session, user)
    keys = []
    for number in range(1, count + 1):
        user = _ensure_account(session, number)
        keys.append(_issue_key(session, user, reviewer))
    return keys


def cleanup_ai_api_load_accounts(session: Session) -> int:
    """刪除所有測試帳號與它們的金鑰、申請、用量紀錄；回傳刪除的帳號數。"""
    _refuse_production()
    user_ids = [user.id for user in _load_accounts(session)]
    if user_ids:
        session.exec(delete(AIAPIUsage).where(col(AIAPIUsage.user_id).in_(user_ids)))
        session.exec(
            delete(AIAPICredential).where(col(AIAPICredential.user_id).in_(user_ids))
        )
        session.exec(
            delete(AIAPIRequest).where(col(AIAPIRequest.user_id).in_(user_ids))
        )
        session.exec(delete(User).where(col(User.id).in_(user_ids)))
        session.commit()
    return len(user_ids)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument(
        "--cleanup",
        action="store_true",
        help="Delete the load test accounts, keys, requests and usage.",
    )
    action.add_argument(
        "--output",
        type=Path,
        help="Write the keys to a new owner-only dotenv file, never stdout.",
    )
    parser.add_argument(
        "--count", type=int, default=40, help="Number of accounts (default 40)."
    )
    args = parser.parse_args()
    _refuse_production()
    if args.cleanup:
        with Session(engine) as session:
            cleanup_ai_api_load_accounts(session)
        return 0
    # 已存在的檔案或 symlink 一律拒絕；先設好權限才寫入任何金鑰
    descriptor = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            with Session(engine) as session:
                keys = ensure_ai_api_load_accounts(session, count=args.count)
            output.writelines(
                f"CCAI_API_KEY_{number:02d}={key}\n"
                for number, key in enumerate(keys, start=1)
            )
    except BaseException:
        args.output.unlink(missing_ok=True)
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
