"""測試用的 SQLite：不需要真的資料庫就能跑用到資料表的測試。"""

import sqlite3
from collections.abc import Sequence
from typing import Any

from sqlalchemy import Engine, Table, event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine


@event.listens_for(Engine, "connect")
def _skip_disk_sync(connection: Any, _record: Any) -> None:
    """測試用的 SQLite 檔案不等磁碟真的寫完（conftest 匯入本模組就對所有 engine 生效）。

    SQLite 每建一張表就等一次寫入，建好全部資料表要好幾秒，測試卻用完就丟；
    只有當機或斷電會遺失資料，交易與鎖定的行為不變。自己選了 WAL 的測試不動它。
    """
    if not isinstance(connection, sqlite3.Connection):
        return
    connection.execute("PRAGMA synchronous=OFF")
    if connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete":
        connection.execute("PRAGMA journal_mode=MEMORY")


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
