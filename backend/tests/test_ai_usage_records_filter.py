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
    """只記下收到的查詢，回空結果。

    同時保留編譯結果的綁定參數：IN／NOT IN 的值是參數，不會出現在
    一般編譯的 SQL 字串裡，單看字串驗不到實際用了哪一組狀態。
    """

    def __init__(self) -> None:
        self.statements: list[str] = []
        self.compiled: list[Any] = []

    def exec(self, statement: Any) -> _Result:
        compiled = statement.compile(dialect=postgresql.dialect())
        self.statements.append(str(compiled))
        self.compiled.append(compiled)
        return _Result()


def _run(*, status: str | None) -> _RecordingSession:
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
    return session


def _list(*, status: str | None) -> list[str]:
    return _run(status=status).statements


def _bound_status_values(compiled: Any) -> tuple[str, ...]:
    """從編譯結果的綁定參數取出狀態條件的值（IN 展開後是一個個參數）。"""
    values: list[str] = []
    for key, value in compiled.params.items():
        if not key.startswith("status"):
            continue
        if isinstance(value, (tuple, list, set)):
            values.extend(str(item) for item in value)
        else:
            values.append(str(value))
    return tuple(values)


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
    """成功＝監控認定的成功狀態，失敗＝其餘（error、cancelled 都算），兩種加起來剛好是全部。

    檢查的是查詢實際綁定的狀態清單（兩道查詢都要），不只是常數本身：
    失敗分支改用另一組狀態時，cancelled 會同時從兩邊消失，這裡會抓到。
    """
    assert ai_gateway_service.MONITORING_SUCCESS_STATUSES == ("success", "ok", "200")
    for status in ("success", "failed"):
        session = _run(status=status)
        assert len(session.compiled) == 2
        for compiled in session.compiled:
            assert _bound_status_values(compiled) == (
                ai_gateway_service.MONITORING_SUCCESS_STATUSES
            )
