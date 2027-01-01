"""送單配額鎖在真實 PostgreSQL 上的行為（只在有應用程式資料庫時執行）。"""

from __future__ import annotations

import uuid

from sqlmodel import Session

from app.services.vm import vm_request_service as svc


def test_lock_user_quota_runs_on_postgresql(db: Session) -> None:
    """兩位使用者各拿一次鎖都不拋錯，鎖持有到交易結束，測試後釋放。"""
    try:
        svc._lock_user_quota(db, uuid.uuid4())
        svc._lock_user_quota(db, uuid.uuid4())
    finally:
        db.rollback()
