"""逐筆 API 呼叫紀錄的狀態篩選（全部／成功／失敗）：不碰資料庫，只驗查詢條件。

路由層的行為（含真資料）在 tests/api/routes/test_ai_api.py；這裡確認 status
會讓「算總筆數」與「抓這一頁」兩道查詢都加上同一個狀態條件，沒帶時兩道都不加。
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.dialects import postgresql

from app.services.llm_gateway import ai_gateway_service


class _Result:
    def one(self) -> int:
        return 0

    def all(self) -> list[Any]:
        return []


class _RecordingSession:
    """只記下收到的查詢，回空結果。"""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def exec(self, statement: Any) -> _Result:
        self.statements.append(str(statement.compile(dialect=postgresql.dialect())))
        return _Result()


def _list(*, status: str | None) -> list[str]:
    session = _RecordingSession()
    now = datetime.now(UTC)
    result = ai_gateway_service.list_user_usage_records(
        session=session,  # type: ignore[arg-type]
        user_id=uuid.uuid4(),
        start_date=now - timedelta(days=30),
        end_date=now,
        skip=20,
        limit=10,
        status=status,
    )
    assert result == {"data": [], "count": 0}
    return session.statements


def test_failed_filters_both_the_count_and_the_page() -> None:
    count_sql, page_sql = _list(status="failed")
    for sql in (count_sql, page_sql):
        assert "ai_api_usage.status NOT IN" in sql
    # 分頁條件照舊
    assert "LIMIT" in page_sql and "OFFSET" in page_sql


def test_success_filters_both_the_count_and_the_page() -> None:
    count_sql, page_sql = _list(status="success")
    for sql in (count_sql, page_sql):
        assert "ai_api_usage.status IN" in sql
        assert "NOT IN" not in sql


def test_without_status_no_status_condition_is_added() -> None:
    count_sql, page_sql = _list(status=None)
    for sql in (count_sql, page_sql):
        assert "ai_api_usage.status" not in sql.split("WHERE", 1)[1]


def test_success_and_failed_use_the_same_success_statuses_as_monitoring() -> None:
    """成功＝監控認定的成功狀態，失敗＝其餘（error、cancelled 都算），兩種加起來剛好是全部。"""
    assert ai_gateway_service.MONITORING_SUCCESS_STATUSES == ("success", "ok", "200")
