"""資源回收桶的標記欄位，以及「在回收桶裡的列預設查不到」的全域過濾。

使用者按下刪除的東西不直接消失：列留著、標上 ``trashed_at``／``trashed_by_id``，
30 天內可以從回收桶還原；系統自己做的刪除（到期回收、封存班級…）不經過這裡。

繼承 :class:`Trashable` 的資料表會被自動過濾：任何 ORM ``SELECT`` 都只看得到
不在回收桶裡的列，讀取端不必各自加條件，也不會有哪一支查詢漏加。要看回收桶
裡的列（回收桶本身、還原、永久刪除、同名檢查、配額、收尾時清檔案）必須明講::

    session.exec(with_trashed(select(UserGroup)))
    get_with_trashed(session, UserGroup, group_id)

``User`` 只帶欄位（:class:`TrashFields`）不自動過濾：帳號原本就是標記刪除
（``deleted_at``），到處都有明寫的條件，而且稽核紀錄與 AI 用量還要對得到人。

過濾只套在 ``SELECT``；``UPDATE``／``DELETE`` 陳述式與資料庫的外鍵連動不受影響。

Alembic 執行 migration 的期間整個不過濾（:func:`trash_filter_suspended`，由
``alembic/env.py`` 包住）：舊版本的 migration 有用現行模型查資料的，那個時間點
資料表還沒有 ``trashed_at``，加了條件查詢就會失敗。
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, TypeVar

from sqlalchemy import event
from sqlalchemy.orm import ORMExecuteState, with_loader_criteria
from sqlalchemy.orm import Session as _OrmSession
from sqlmodel import DateTime, Field, Session, SQLModel

INCLUDE_TRASHED = "include_trashed"

_T = TypeVar("_T")
_S = TypeVar("_S")


class TrashFields(SQLModel):
    """回收桶標記欄位；兩個都是 NULL 代表不在回收桶裡。"""

    trashed_at: datetime | None = Field(
        default=None,
        sa_type=DateTime(timezone=True),  # type: ignore[call-overload]
        nullable=True,
        description="進資源回收桶的時間；NULL 表示不在回收桶",
    )
    trashed_by_id: uuid.UUID | None = Field(
        default=None,
        foreign_key="user.id",
        ondelete="SET NULL",
        nullable=True,
        description="按下刪除的人",
    )


class Trashable(TrashFields):
    """繼承這個類別的資料表，回收桶裡的列預設查不到（見模組說明）。"""


def with_trashed(statement: _S) -> _S:
    """讓這一支查詢也看得到回收桶裡的列。"""
    return statement.execution_options(**{INCLUDE_TRASHED: True})  # type: ignore[attr-defined]


def get_with_trashed(session: Session, model: type[_T], ident: Any) -> _T | None:
    """``session.get`` 的回收桶版：在回收桶裡的列也拿得到。"""
    return session.get(model, ident, execution_options={INCLUDE_TRASHED: True})


_filter_suspended: ContextVar[bool] = ContextVar(
    "trash_filter_suspended", default=False
)


@contextmanager
def trash_filter_suspended() -> Iterator[None]:
    """這段期間的查詢不套回收桶過濾。只給 Alembic 用，應用程式的程式碼不要用。

    migration 是照版本順序跑的：比 ``trash01_recycle_bin`` 早的版本執行時，
    資料表還沒有 ``trashed_at``。要在一般程式裡讀回收桶的列用
    :func:`with_trashed`，逐支查詢明講。
    """
    token = _filter_suspended.set(True)
    try:
        yield
    finally:
        _filter_suspended.reset(token)


def trashable_models() -> tuple[type[Trashable], ...]:
    """所有會被自動過濾的資料表類別（``Trashable`` 底下有對應資料表的子類別）。"""
    found: list[type[Trashable]] = []
    stack = list(Trashable.__subclasses__())
    while stack:
        cls = stack.pop()
        stack.extend(cls.__subclasses__())
        if getattr(cls, "__table__", None) is not None:
            found.append(cls)
    return tuple(sorted(found, key=lambda cls: cls.__name__))


# (子類別數量, 過濾選項)：模型模組陸續載入時子類別會變多，數量變了就重算。
# 不能把 Trashable 本身交給 with_loader_criteria：它不是資料表，沒有欄位屬性可用。
_criteria_cache: tuple[int, tuple[Any, ...]] = (0, ())


def _hidden_row_criteria() -> tuple[Any, ...]:
    global _criteria_cache
    models = trashable_models()
    if _criteria_cache[0] != len(models):
        _criteria_cache = (
            len(models),
            tuple(
                with_loader_criteria(
                    model,
                    model.trashed_at.is_(None),  # type: ignore[union-attr]
                    include_aliases=True,
                )
                for model in models
            ),
        )
    return _criteria_cache[1]


@event.listens_for(_OrmSession, "do_orm_execute")
def _hide_trashed_rows(state: ORMExecuteState) -> None:
    # refresh／過期欄位重讀是對「已經拿在手上的物件」補資料，不能被濾掉
    # （剛標進回收桶的物件 commit 後 refresh 會變成找不到）。
    # 關聯的延遲載入由父查詢的條件帶下去，這裡不重複加。
    if (
        not state.is_select
        or state.is_column_load
        or state.is_relationship_load
        or state.execution_options.get(INCLUDE_TRASHED, False)
        or _filter_suspended.get()
    ):
        return
    criteria = _hidden_row_criteria()
    if criteria:
        state.statement = state.statement.options(*criteria)


__all__ = [
    "INCLUDE_TRASHED",
    "TrashFields",
    "Trashable",
    "get_with_trashed",
    "trash_filter_suspended",
    "with_trashed",
]
