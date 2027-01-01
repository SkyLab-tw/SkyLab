"""測試用的記憶體 SQLite：不需要真的資料庫就能跑用到資料表的測試。"""

from collections.abc import Sequence

from sqlalchemy import Engine, Table
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine


def sqlite_engine(tables: Sequence[Table] | None = None) -> Engine:
    """建好資料表的空白資料庫；不指定 ``tables`` 就建立全部資料表。

    整個 engine 共用一條連線，所以不同的 session 與執行緒看到的是同一份資料。
    """
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine, tables=tables)
    return engine


def sqlite_session(tables: Sequence[Table] | None = None) -> Session:
    """直接拿到接在全新空白資料庫上的 session。"""
    return Session(sqlite_engine(tables))
