"""配額清單批次載入使用者：查詢次數不隨配額筆數成長。"""

import uuid
from types import SimpleNamespace

from sqlalchemy import event
from sqlmodel import Session

from app.api.routes import quotas as quotas_route
from app.models import ResourceQuota, User, UserRole
from tests.utils.sqlite import sqlite_engine

ADMIN = SimpleNamespace(id=uuid.uuid4(), is_superuser=True, role="admin")


def _make_db(emails: list[str | None]):
    """建一個只有這些配額的資料庫；``None`` 代表使用者已不存在的配額。"""
    engine = sqlite_engine()
    session = Session(engine)
    expected: dict[uuid.UUID, str | None] = {}
    for email in emails:
        if email is None:
            user_id = uuid.uuid4()
        else:
            user = User(email=email, hashed_password="x", role=UserRole.student)
            session.add(user)
            session.flush()
            user_id = user.id
        session.add(ResourceQuota(user_id=user_id))
        expected[user_id] = email
    session.commit()
    # 清掉 identity map，否則 session.get 會直接命中快取、量不到查詢
    session.expunge_all()
    return engine, session, expected


def _count_list_quotas(engine, session) -> list:
    statements: list[str] = []

    @event.listens_for(engine, "before_cursor_execute")
    def _record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    try:
        result = quotas_route.list_quotas(session=session, _=ADMIN)
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    return result, len(statements)


def test_list_quotas_loads_users_in_one_batch() -> None:
    few_engine, few_session, few_expected = _make_db(["one@example.com"])
    many_engine, many_session, many_expected = _make_db(
        ["a@example.com", "b@example.com", None]
    )

    few, few_count = _count_list_quotas(few_engine, few_session)
    many, many_count = _count_list_quotas(many_engine, many_session)

    assert few_count == many_count, (
        f"查詢次數隨配額筆數成長：1 筆用了 {few_count} 次，3 筆用了 {many_count} 次"
    )
    assert {row.user_id: row.user_email for row in few} == few_expected
    # 找不到使用者的配額仍回 user_email=None，不可被批次查詢吞掉
    assert {row.user_id: row.user_email for row in many} == many_expected


def test_list_quotas_empty_does_not_query_users() -> None:
    engine, session, _expected = _make_db([])

    result, count = _count_list_quotas(engine, session)

    assert result == []
    # 只有 list_user_quotas 一次查詢，沒有配額就不查使用者
    assert count == 1
