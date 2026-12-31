"""排隊被拒的用量紀錄：先放進記憶體緩衝區，每 1 秒或滿 100 筆用一次交易寫入。

只服務 API 金鑰來源；送到上游的請求照舊各寫 1 筆。重試風暴只會增加列數，
不會增加 DB 連線與交易數。緩衝區滿時丟棄並記指標，關機時先送出再 drain。
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Callable
from typing import Any

from sqlmodel import Session

from app.core import metrics
from app.core.db import engine
from app.services.llm_gateway import ai_gateway_service
from app.services.llm_gateway.usage_writer import write_usage

logger = logging.getLogger(__name__)

MAX_BUFFERED = 2000
BATCH_SIZE = 100
FLUSH_SECONDS = 1.0
CLOSE_SECONDS = 2.0


def insert_rows(rows: list[dict[str, Any]]) -> bool:
    """在 usage writer 的執行緒中執行：一次 add_all＋commit。

    整批失敗（例如某筆 model_name 超過欄位限制或含 PostgreSQL 不接受的字元）
    時逐筆以新交易重試，只丟掉寫不進去的那一筆，其餘紀錄不跟著遺失。
    只有全部寫入才回 True；單筆失敗時重試等於再做一次相同寫入，不重複嘗試。
    """
    try:
        with Session(engine) as session:
            ai_gateway_service.record_usage_batch(session=session, rows=rows)
    except Exception:
        logger.exception("Failed to record %d AI queue rejections", len(rows))
    else:
        return True
    if len(rows) == 1:
        return False
    all_written = True
    for row in rows:
        try:
            with Session(engine) as session:
                ai_gateway_service.record_usage_batch(session=session, rows=[row])
        except Exception:
            all_written = False
            logger.exception(
                "Failed to record single AI queue rejection: request_id=%s",
                row.get("request_id"),
            )
    return all_written


class RejectionBuffer:
    def __init__(
        self, insert: Callable[[list[dict[str, Any]]], bool] | None = None
    ) -> None:
        self.insert = insert or insert_rows
        self.loop = asyncio.get_running_loop()
        self.rows: list[dict[str, Any]] = []
        # 已收下但還沒寫完的筆數（緩衝中＋寫入中），上限 MAX_BUFFERED
        self.pending = 0
        self.timer: asyncio.TimerHandle | None = None
        self.writes: set[asyncio.Task[None]] = set()
        self.closed = False

    def add(self, row: dict[str, Any]) -> bool:
        if self.closed or self.pending >= MAX_BUFFERED:
            metrics.AI_USAGE_WRITES.labels(source="api_key", result="dropped").inc()
            logger.warning(
                "AI queue rejection record dropped: reason=%s",
                "shutdown" if self.closed else "buffer_full",
            )
            return False
        self.rows.append(row)
        self.pending += 1
        if len(self.rows) >= BATCH_SIZE:
            self.flush()
        elif self.timer is None:
            self.timer = self.loop.call_later(FLUSH_SECONDS, self.flush)
        return True

    def flush(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        while self.rows:
            batch, self.rows = self.rows[:BATCH_SIZE], self.rows[BATCH_SIZE:]
            task = self.loop.create_task(self._write(batch))
            self.writes.add(task)
            task.add_done_callback(self.writes.discard)

    async def _write(self, batch: list[dict[str, Any]]) -> None:
        try:
            # 批次筆數交給 writer 依筆計數（拒收、失敗、關機取消都以此筆數累加），
            # 這裡不要再另外補計，否則會重複計算。
            await write_usage(
                functools.partial(self.insert, batch),
                source="api_key",
                count=len(batch),
            )
        finally:
            self.pending -= len(batch)

    async def close(self) -> None:
        self.closed = True
        self.flush()
        if self.writes:
            await asyncio.wait(set(self.writes), timeout=CLOSE_SECONDS)


_buffer: RejectionBuffer | None = None


def get_rejection_buffer() -> RejectionBuffer:
    """目前事件迴圈的緩衝區；換迴圈（測試、重啟）時重建。"""
    global _buffer
    if _buffer is None or _buffer.loop is not asyncio.get_running_loop():
        _buffer = RejectionBuffer()
    return _buffer


def start_rejection_buffer() -> None:
    global _buffer
    if _buffer is not None and _buffer.closed:
        _buffer = None


async def close_rejection_buffer() -> None:
    if _buffer is not None and _buffer.loop is asyncio.get_running_loop():
        await _buffer.close()
