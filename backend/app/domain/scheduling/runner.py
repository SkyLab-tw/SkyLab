from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from typing import Any, Protocol

from sqlalchemy.exc import OperationalError

from app.domain.scheduling.models import ScheduledTask
from app.domain.scheduling.tasks import run_sync_task

logger = logging.getLogger(__name__)

# 每輪 tick 先問一次「這個行程是不是 leader」；多 worker 部署時只有拿到鎖的
# 那個跑任務，其餘略過本輪。回傳 True 的 context 表示已取得。
LeaderGate = Callable[[], AbstractContextManager[bool]]


class LoopObserver(Protocol):
    """排程迴圈的觀察者（心跳／指標）。

    domain 層只定義介面，實作在 ``services/monitoring/heartbeat_service``；
    observer 自己出錯不能讓排程停下來，runner 會吞掉並記 warning。
    """

    async def on_start(self, task_names: list[str]) -> None:
        """排程迴圈啟動，帶入本輪會跑的任務名稱。"""

    async def on_tick(self, *, is_leader: bool) -> None:
        """每輪 tick 一次；``is_leader`` 為 False 表示本輪略過任務。"""

    async def on_task(
        self,
        task_name: str,
        *,
        ok: bool,
        duration_seconds: float,
        error: BaseException | None,
    ) -> None:
        """單一任務結束（成功或失敗）。"""


async def _notify(
    observer: LoopObserver | None, method: str, *args: Any, **kwargs: Any
) -> None:
    if observer is None:
        return
    try:
        await getattr(observer, method)(*args, **kwargs)
    except Exception:
        logger.warning("Scheduler observer %s failed", method, exc_info=True)


async def _await_uninterruptible(awaitable: Awaitable[Any]) -> Any:
    """等內部工作完成再傳播取消。

    ``asyncio.to_thread`` 的執行緒不會因 await 被取消而停止；若直接讓
    ``CancelledError`` 穿過，呼叫端會先釋放 leader 鎖（或跳過
    ``gate.__exit__``），執行緒卻還在跑。先把工作包成獨立 task，取消時
    等它做完才把取消傳出去，確保鎖只在 handler／gate 真的結束後釋放。
    """
    inner = asyncio.ensure_future(awaitable)
    try:
        return await asyncio.shield(inner)
    except asyncio.CancelledError:
        while not inner.done():
            try:
                await asyncio.wait({inner})
            except asyncio.CancelledError:
                continue
        if not inner.cancelled():
            exc = inner.exception()
            if exc is not None:
                logger.error(
                    "Background work raised an exception while waiting for "
                    "cancellation to finish",
                    exc_info=exc,
                )
        raise asyncio.CancelledError() from None


def _sqlstate_of(exc: OperationalError) -> str | None:
    orig = getattr(exc, "orig", None)
    if orig is None:
        return None
    for attribute in ("sqlstate", "pgcode"):
        value = getattr(orig, attribute, None)
        if isinstance(value, str) and value:
            return value
    return None


def _is_database_unavailable(exc: OperationalError) -> bool:
    """只有連線真的壞掉才算資料庫不可用。

    psycopg 的 deadlock（40P01）、serialization failure（40001）、
    lock not available（55P03）、query canceled（57014）也都是
    ``OperationalError`` 的子類，但資料庫其實正常，不該讓整輪其餘任務
    被跳過。sqlstate 類別 08（連線例外）與 57P（管理員關機／無法連線）
    才是連線層問題；拿不到 sqlstate 時保守維持舊行為，視為不可用。
    """
    if getattr(exc, "connection_invalidated", False):
        return True
    sqlstate = _sqlstate_of(exc)
    if sqlstate is None:
        return True
    return sqlstate.startswith("08") or sqlstate.startswith("57P")


async def run_polling_scheduler(
    *,
    stop_event: asyncio.Event,
    interval_seconds: int,
    tasks: list[ScheduledTask],
    leader_gate: LeaderGate | None = None,
    observer: LoopObserver | None = None,
) -> None:
    database_unavailable = False
    was_leader: bool | None = None
    await _notify(observer, "on_start", [task.name for task in tasks])

    while not stop_event.is_set():
        gate = leader_gate() if leader_gate is not None else nullcontext(True)
        # __enter__ 完成後才需要 __exit__；用旗標記住，取消落在
        # __enter__ 期間時 finally 也能補上釋放。
        entered = [False]

        def _enter_gate(
            _gate: AbstractContextManager[bool] = gate,
            _entered: list[bool] = entered,
        ) -> bool:
            result = _gate.__enter__()
            _entered[0] = True
            return result

        try:
            # leader 鎖是同步的 DB I/O（engine.connect + advisory lock）：丟到
            # 執行緒，DB 慢或掛掉時才不會把整個 event loop 凍住；取消時等
            # 執行緒結束才傳播，否則取得的連線與鎖不會有人釋放。
            is_leader = await _await_uninterruptible(
                asyncio.to_thread(_enter_gate)
            )
            if is_leader != was_leader:
                logger.info(
                    "Scheduler leadership: %s",
                    "acquired" if is_leader else "held by another worker",
                )
                was_leader = is_leader
            if database_unavailable and not is_leader:
                # 非 leader 副本不跑任務，任務成功是唯一清除旗標的路徑；
                # gate 進得來就證明資料庫連得上，否則下次斷線不會再留日誌。
                logger.info(
                    "Scheduler database connection recovered; "
                    "resuming scheduled tasks"
                )
                database_unavailable = False
            await _notify(observer, "on_tick", is_leader=bool(is_leader))
            if is_leader:
                for task in tasks:
                    if stop_event.is_set():
                        break
                    started = time.perf_counter()
                    try:
                        await _await_uninterruptible(run_sync_task(task))
                        await _notify(
                            observer,
                            "on_task",
                            task.name,
                            ok=True,
                            duration_seconds=time.perf_counter() - started,
                            error=None,
                        )
                        if database_unavailable:
                            logger.info(
                                "Scheduler database connection recovered; "
                                "resuming scheduled tasks"
                            )
                            database_unavailable = False
                    except OperationalError as exc:
                        await _notify(
                            observer,
                            "on_task",
                            task.name,
                            ok=False,
                            duration_seconds=time.perf_counter() - started,
                            error=exc,
                        )
                        if not _is_database_unavailable(exc):
                            # deadlock、serialization failure 等：資料庫
                            # 正常，只記這一個任務的失敗並繼續下一個。
                            logger.exception(
                                "Scheduled task '%s' failed", task.name
                            )
                            continue
                        if not database_unavailable:
                            logger.warning(
                                "Scheduler paused because the database is "
                                "unavailable: %s",
                                exc,
                            )
                            database_unavailable = True
                        break
                    except Exception as exc:
                        logger.exception("Scheduled task '%s' failed", task.name)
                        await _notify(
                            observer,
                            "on_task",
                            task.name,
                            ok=False,
                            duration_seconds=time.perf_counter() - started,
                            error=exc,
                        )
        except OperationalError as exc:
            if not _is_database_unavailable(exc):
                logger.exception("Scheduler leader gate failed")
            elif not database_unavailable:
                logger.warning(
                    "Scheduler paused because the database is unavailable: %s", exc
                )
                database_unavailable = True
        except Exception:
            logger.exception("Scheduler leader gate failed")
        finally:
            if entered[0]:
                try:
                    await _await_uninterruptible(
                        asyncio.to_thread(gate.__exit__, None, None, None)
                    )
                except Exception:
                    logger.exception("Scheduler leader gate failed")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue
