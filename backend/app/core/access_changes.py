"""帳號或班級名單一有異動，就叫醒正在看的長連線重查權限。

課堂觀看這類連線開著就不會再經過權限檢查，只能定期重查，收回權限後要等到下一次
才斷。這裡監看資料庫寫入：會影響「誰能看哪個班級」的欄位一 commit，等待中的連線
馬上重查一次。寫入點很多（停權、改角色、登出全部裝置、移出名單、封存班級、換老師…），
集中在這裡看才不會漏，新增寫入點也不必記得通知。

只通知同一個行程：別的行程（arq worker、其他副本）改的，靠連線自己的定期重查。
這裡只負責叫醒，能不能繼續看一律由連線端用原本的權限檢查決定。
"""

import asyncio
import contextlib
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.orm import ORMExecuteState, SessionTransaction
from sqlalchemy.orm import Session as _OrmSession

from app.models import TeachingClass, TeachingClassStudent, User

_PENDING = "access_changes_pending"

# 改到這些欄位才算；名單列沒有列出來是因為它的增刪改都算
_WATCHED_COLUMNS: dict[type[Any], frozenset[str]] = {
    User: frozenset(
        {
            "is_active",
            "role",
            "token_version",
            "totp_required",
            "totp_enabled",
            "deleted_at",
        }
    ),
    TeachingClass: frozenset({"status", "owner_id"}),
}


class _Waiters:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiters: dict[asyncio.Event, asyncio.AbstractEventLoop] = {}

    def add(self, waiter: asyncio.Event) -> None:
        with self._lock:
            self._waiters[waiter] = asyncio.get_running_loop()

    def discard(self, waiter: asyncio.Event) -> None:
        with self._lock:
            self._waiters.pop(waiter, None)

    def wake_all(self) -> None:
        """從任何執行緒呼叫都可以；event loop 已關閉的略過。"""
        with self._lock:
            waiters = list(self._waiters.items())
        for waiter, loop in waiters:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(waiter.set)


_waiters = _Waiters()


@contextmanager
def subscribe() -> Iterator[asyncio.Event]:
    """在 event loop 上使用；有異動時事件會被 set，收到後由使用者自己 clear。"""
    waiter = asyncio.Event()
    _waiters.add(waiter)
    try:
        yield waiter
    finally:
        _waiters.discard(waiter)


async def wait_for_change(waiter: asyncio.Event, timeout_seconds: float) -> None:
    """等到有異動，或時間到為止；回來時事件已清掉，之後的異動不會漏。"""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(waiter.wait(), timeout_seconds)
    waiter.clear()


def _row_matters(row: Any, *, modified: bool) -> bool:
    if isinstance(row, TeachingClassStudent):
        return True
    for model, columns in _WATCHED_COLUMNS.items():
        if isinstance(row, model):
            if not modified:
                return True
            state = inspect(row)
            return any(state.attrs[name].history.has_changes() for name in columns)
    return False


@event.listens_for(_OrmSession, "after_flush")
def _note_changed_rows(session: _OrmSession, _flush_context: Any) -> None:
    if any(_row_matters(row, modified=True) for row in session.dirty) or any(
        _row_matters(row, modified=False) for row in session.deleted
    ):
        session.info[_PENDING] = True


@event.listens_for(_OrmSession, "do_orm_execute")
def _note_bulk_statements(state: ORMExecuteState) -> None:
    """``update(User)``／``delete(...)`` 這種整批寫入不經過物件，flush 看不到。"""
    if not (state.is_update or state.is_delete) or state.bind_mapper is None:
        return
    model = state.bind_mapper.class_
    if model is TeachingClassStudent or model in _WATCHED_COLUMNS:
        state.session.info[_PENDING] = True


@event.listens_for(_OrmSession, "after_transaction_end")
def _wake_after_commit(session: _OrmSession, transaction: SessionTransaction) -> None:
    # 等最外層交易結束才叫醒，重查時才讀得到新資料；savepoint 結束時還沒 commit。
    # 回滾也會走到這裡，只是多查一次，不必分辨。
    if transaction.parent is None and session.info.pop(_PENDING, False):
        _waiters.wake_all()


__all__ = ["subscribe", "wait_for_change"]
