"""送出申請時的配額 advisory lock：用真的 PostgreSQL 驗證 SQL 參數型別。

``pg_advisory_xact_lock`` 的兩參數版本只接受 (int4, int4)；以整數拆分
UUID 送出時，psycopg 會把大整數送成 numeric／int8，PostgreSQL 找不到
對應函式，正式環境每一次送單都會失敗。改用 ``hashtext(:key)`` 字串鍵
後，真的 session 上呼叫應不拋錯。
"""

from __future__ import annotations

import uuid

import pytest
from sqlmodel import Session

from app.services.vm import vm_request_service as svc


def _db_fixture_available() -> bool:
    from tests.conftest import _assert_safe_pytest_database_target

    try:
        _assert_safe_pytest_database_target()
    except RuntimeError:
        return False
    return True


requires_test_db = pytest.mark.skipif(
    not _db_fixture_available(),
    reason="需要測試用資料庫（見 tests/conftest.py 的 _assert_safe_pytest_database_target）",
)


@requires_test_db
def test_lock_user_quota_works_on_real_postgres(db: Session) -> None:
    try:
        svc._lock_user_quota(db, uuid.uuid4())
    finally:
        db.rollback()
