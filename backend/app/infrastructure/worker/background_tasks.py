"""Lightweight in-process fire-and-forget background task runner.

Use cases:
- API endpoints that need to kick off slow work (provision/delete a VM)
  and return immediately (HTTP 202) without blocking the request handler.
- Long-running infra calls (Proxmox clone, SSH deploy) that should not
  occupy the request worker.

Features:
- Sync handlers are dispatched via a dedicated ``ThreadPoolExecutor``
  owned by the runner, so long-running work cannot starve the event
  loop's default executor (readiness checks, VNC/terminal setup, job
  WebSocket polling, scheduler locks). Binding a loop also installs a
  larger default executor with headroom for the same reason.
- A semaphore caps concurrent in-flight tasks so a flood of requests
  cannot overwhelm Proxmox / the DB pool.
- ``submit_sync`` tasks can opt into automatic **retry with exponential
  backoff** on failure (``max_retries`` / ``retry_delay`` /
  ``retry_backoff``).
- Tasks are tracked by ``task_id`` (caller-provided or auto-generated):
  a duplicate id is skipped and ``is_active(task_id)`` reports whether it
  is still queued or running.
- Lifespan shutdown awaits in-flight tasks (cancelling them after the
  timeout) so we don't drop work on graceful stop.
- Exceptions inside background tasks are logged but never propagate; the
  caller already received an HTTP response.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import uuid
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_MAX_CONCURRENCY = 8
_MAX_RETRY_DELAY_SECONDS = 300.0
# loop 預設池的執行緒數下限：``submit_sync`` 已改走專屬池，這裡只剩
# readiness、VNC／終端機連線前的查詢、jobs WebSocket 輪詢與排程器鎖等
# 短工作，仍要留足餘裕，避免長任務把標準預設池佔滿；核心數多時改
# 跟著標準預設 min(32, CPU 數 + 4)，上限 32。
_DEFAULT_EXECUTOR_MIN_WORKERS = 24
_DEFAULT_EXECUTOR_MAX_WORKERS = 32


def _default_executor_max_workers(cpu_count: int | None) -> int:
    """loop 預設池的執行緒數：至少 24，核心多時跟著標準預設，上限 32。"""
    return max(
        _DEFAULT_EXECUTOR_MIN_WORKERS,
        min(_DEFAULT_EXECUTOR_MAX_WORKERS, (cpu_count or 1) + 4),
    )


@dataclass
class TaskInfo:
    name: str
    attempt: int = 1


class BackgroundTaskRunner:
    def __init__(self, *, max_concurrency: int = _DEFAULT_MAX_CONCURRENCY) -> None:
        self._max_concurrency = max_concurrency
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._shutting_down = False
        # Captured at init() time during app lifespan so submit_sync()
        # can be called from sync routes running in the threadpool.
        self._loop: asyncio.AbstractEventLoop | None = None
        # Lazily created pools: ``submit_sync`` work runs on its own pool
        # (size == max_concurrency, matching the semaphore), and binding
        # a loop installs a larger default executor for everything else
        # that uses ``asyncio.to_thread`` on that loop.
        self._sync_executor: ThreadPoolExecutor | None = None
        self._default_executor: ThreadPoolExecutor | None = None
        self._default_executor_loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Bind the runner to the main event loop.

        Must be called from within the loop (e.g. in lifespan startup).
        Required so that ``submit_sync`` works when invoked from a
        threadpool worker (FastAPI sync routes), where there is no
        running loop in the current thread.
        """
        self._loop = loop or asyncio.get_running_loop()
        self._install_default_executor(self._loop)

    def _install_default_executor(self, loop: asyncio.AbstractEventLoop) -> None:
        """Give ``loop`` a default executor with headroom for short work.

        The pool has at least 24 threads, and on hosts with many cores
        follows the stdlib default ``min(32, CPU + 4)`` up to 32, so it
        leaves headroom for short ``asyncio.to_thread`` work (readiness,
        VNC/terminal setup, jobs polling, scheduler locks) while
        background work runs on its own pool.
        """
        if loop.is_closed():
            return
        if self._default_executor_loop is loop and self._default_executor is not None:
            return
        executor = ThreadPoolExecutor(
            max_workers=_default_executor_max_workers(os.cpu_count()),
            thread_name_prefix="skylab-loop",
        )
        self._default_executor = executor
        self._default_executor_loop = loop
        loop.set_default_executor(executor)

    def _get_sync_executor(self) -> ThreadPoolExecutor:
        if self._sync_executor is None:
            self._sync_executor = ThreadPoolExecutor(
                max_workers=self._max_concurrency,
                thread_name_prefix="skylab-bg",
            )
        return self._sync_executor

    def bound_loop(self) -> asyncio.AbstractEventLoop | None:
        """lifespan 綁定的主 event loop；尚未 bind 時為 None。"""
        return self._loop

    # ──────────────────────────────────────────────────────────────────
    # submit
    # ──────────────────────────────────────────────────────────────────

    def submit(
        self,
        coro: Awaitable[Any],
        *,
        name: str | None = None,
        task_id: str | None = None,
    ) -> str:
        """Schedule a coroutine to run in the background.

        Retries are not supported here (a coroutine can only be awaited
        once). For retryable work prefer ``submit_sync`` or
        ``submit_factory``.
        """
        if self._shutting_down:
            logger.warning(
                "BackgroundTaskRunner is shutting down; rejecting task %s", name
            )
            _close_quietly(coro)
            return ""

        tid = task_id or str(uuid.uuid4())
        if tid in self._tasks:
            logger.warning(
                "Background task with id=%s already scheduled; skipping duplicate", tid
            )
            _close_quietly(coro)
            return tid

        info = TaskInfo(name=name or "anonymous")

        async def _wrapper() -> None:
            try:
                await self._semaphore.acquire()
            except asyncio.CancelledError:
                # 還在等名額就被取消：coro 還沒開始，直接丟掉的話
                # 呼叫端的收尾（例如整批執行把子 run 標成 failed）
                # 根本不會跑。先啟動再立刻取消，讓取消落在第一個
                # await 上、收尾照常執行，排空後再把取消往上拋。
                try:
                    await _cancel_unstarted(coro, name=info.name)
                except Exception:
                    logger.exception(
                        "Background task '%s' cleanup after queue cancellation failed",
                        info.name,
                    )
                raise
            try:
                try:
                    await coro
                except asyncio.CancelledError:
                    logger.info("Background task '%s' cancelled", info.name)
                    raise
                except Exception:
                    logger.exception("Background task '%s' failed", info.name)
            finally:
                self._semaphore.release()

        return self._spawn(tid, info, _wrapper())

    def submit_sync(
        self,
        func: Callable[..., Any],
        *args: Any,
        name: str | None = None,
        task_id: str | None = None,
        max_retries: int = 0,
        retry_delay: float = 5.0,
        retry_backoff: float = 2.0,
        **kwargs: Any,
    ) -> str:
        """Schedule a sync function to run in a worker thread.

        Optional retry on exception with exponential backoff.
        ``retry_delay`` is multiplied by ``retry_backoff`` after each
        failed attempt (capped at 5 minutes).
        """
        async def _run() -> Any:
            # Capture the task's contextvars when the attempt actually
            # runs, the same point ``asyncio.to_thread`` copied them,
            # so request-scoped values (e.g. the caller's language)
            # reach the sync function.
            ctx = contextvars.copy_context()

            def _invoke() -> Any:
                return ctx.run(func, *args, **kwargs)

            return await asyncio.get_running_loop().run_in_executor(
                self._get_sync_executor(), _invoke
            )

        return self.submit_factory(
            _run,
            name=name or getattr(func, "__name__", "anonymous"),
            task_id=task_id,
            max_retries=max_retries,
            retry_delay=retry_delay,
            retry_backoff=retry_backoff,
        )

    def submit_factory(
        self,
        coro_factory: Callable[[], Awaitable[Any]],
        *,
        name: str,
        task_id: str | None = None,
        max_retries: int = 0,
        retry_delay: float = 5.0,
        retry_backoff: float = 2.0,
    ) -> str:
        """Schedule a coroutine factory; supports retries.

        ``coro_factory`` must produce a fresh awaitable on each call so
        retries can re-invoke the underlying work.
        """
        if self._shutting_down:
            logger.warning("BackgroundTaskRunner is shutting down; rejecting task %s", name)
            return ""

        tid = task_id or str(uuid.uuid4())
        if tid in self._tasks:
            logger.warning(
                "Background task with id=%s already scheduled; skipping duplicate", tid
            )
            return tid

        info = TaskInfo(name=name)

        async def _runner() -> None:
            try:
                await self._semaphore.acquire()
            except asyncio.CancelledError:
                # 還沒拿到名額就被取消：不可呼叫工廠啟動工作。工廠產生的
                # coro 經 submit_sync 丟進執行緒池，執行緒一旦啟動就取消
                # 不掉（例如排隊中的規格或顯卡調整會在關機途中真的動機器），
                # 所以直接往上拋，不啟動任何工作。
                logger.info(
                    "Background task '%s' cancelled while waiting for a slot",
                    info.name,
                )
                raise
            try:
                attempt = 0
                delay = max(0.0, retry_delay)
                while True:
                    info.attempt = attempt + 1
                    try:
                        await coro_factory()
                        return
                    except asyncio.CancelledError:
                        logger.info(
                            "Background task '%s' cancelled (attempt %d)",
                            info.name, info.attempt,
                        )
                        raise
                    except Exception as exc:
                        attempt += 1
                        if attempt > max_retries:
                            logger.exception(
                                "Background task '%s' failed after %d attempt(s)",
                                info.name, info.attempt,
                            )
                            return
                        logger.warning(
                            "Background task '%s' failed (attempt %d/%d): %s; retrying in %.1fs",
                            info.name, info.attempt, max_retries + 1, exc, delay,
                        )
                        try:
                            await asyncio.sleep(delay)
                        except asyncio.CancelledError:
                            logger.info(
                                "Background task '%s' cancelled while waiting for retry",
                                info.name,
                            )
                            raise
                        delay = min(delay * retry_backoff, _MAX_RETRY_DELAY_SECONDS)
            finally:
                self._semaphore.release()

        return self._spawn(tid, info, _runner())

    def _spawn(self, task_id: str, info: TaskInfo, coro: Awaitable[Any]) -> str:
        def _create_and_register() -> asyncio.Task[Any]:
            t = asyncio.create_task(coro, name=info.name)
            self._tasks[task_id] = t

            def _cleanup(_: asyncio.Task[Any]) -> None:
                self._tasks.pop(task_id, None)

            t.add_done_callback(_cleanup)
            return t

        try:
            asyncio.get_running_loop()
            _create_and_register()
            return task_id
        except RuntimeError:
            pass

        # No running loop in this thread (e.g. called from a sync FastAPI
        # route running in the anyio threadpool). Schedule the task on
        # the main loop in a thread-safe manner.
        loop = self._loop
        if loop is None or loop.is_closed():
            logger.error(
                "Background runner has no bound event loop; dropping task '%s'."
                " Did init_background_runner() run during lifespan startup?",
                info.name,
            )
            _close_quietly(coro)
            return ""
        loop.call_soon_threadsafe(_create_and_register)
        return task_id

    # ──────────────────────────────────────────────────────────────────
    # inspect
    # ──────────────────────────────────────────────────────────────────

    def is_active(self, task_id: str) -> bool:
        task = self._tasks.get(task_id)
        return task is not None and not task.done()

    # ──────────────────────────────────────────────────────────────────
    # shutdown
    # ──────────────────────────────────────────────────────────────────

    async def shutdown(self, *, timeout: float = 30.0) -> None:
        """Wait for in-flight tasks to finish (up to ``timeout`` seconds)."""
        self._shutting_down = True
        try:
            if not self._tasks:
                return
            logger.info(
                "Waiting for %d background task(s) to finish before shutdown",
                len(self._tasks),
            )
            try:
                await asyncio.wait_for(
                    asyncio.gather(*list(self._tasks.values()), return_exceptions=True),
                    timeout=timeout,
                )
            except (TimeoutError, asyncio.TimeoutError):
                # Python 3.10 的 asyncio.TimeoutError 不是內建 TimeoutError
                logger.warning(
                    "Timed out waiting for %d background task(s); cancelling",
                    len(self._tasks),
                )
                for t in list(self._tasks.values()):
                    t.cancel()
                # 取消後再等收尾跑完（把 run 標成 failed 等），
                # 否則接著關執行緒池時收尾的 to_thread 會失敗。
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*list(self._tasks.values()), return_exceptions=True),
                        timeout=10.0,
                    )
                except (TimeoutError, asyncio.TimeoutError):
                    logger.warning(
                        "Background task cleanup did not finish before shutdown"
                    )
        finally:
            # Do not wait on sync threads: a cancelled task's thread keeps
            # running (same as before), but queued work must not start
            # after shutdown. ``shutdown`` is idempotent, so the loop
            # closing afterwards can still shut the default executor.
            for executor in (self._sync_executor, self._default_executor):
                if executor is not None:
                    executor.shutdown(wait=False, cancel_futures=True)
            self._sync_executor = None
            self._default_executor = None
            self._default_executor_loop = None


async def _cancel_unstarted(coro: Awaitable[Any], *, name: str) -> None:
    """啟動一個還沒開始的 coro 再立刻取消它，讓它的收尾跑完。

    先讓它跑到第一個 await 再取消：取消必須落在 await 上，
    呼叫端包住 await 的 try／except 才會接住。排空時用 shield
    擋住外層的後續取消，收尾寫進資料庫的時間不能被中斷。
    """
    inner = asyncio.create_task(coro, name=name)
    await asyncio.sleep(0)
    if not inner.done():
        inner.cancel()
    while not inner.done():
        try:
            await asyncio.shield(inner)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if not inner.cancelled():
        exc = inner.exception()
        if exc is not None:
            logger.exception("Background task '%s' cleanup raised", name)


def _close_quietly(coro: Awaitable[Any]) -> None:
    try:
        coro.close()  # type: ignore[union-attr]
    except Exception:
        # Ignore errors when closing an already closed or non-closable coroutine
        pass


# ──────────────────────────────────────────────────────────────────────────────
# Module-level singleton + helpers
# ──────────────────────────────────────────────────────────────────────────────

_runner: BackgroundTaskRunner | None = None


def init_background_runner(
    *, max_concurrency: int = _DEFAULT_MAX_CONCURRENCY
) -> BackgroundTaskRunner:
    global _runner
    _runner = BackgroundTaskRunner(max_concurrency=max_concurrency)
    try:
        _runner.bind_loop()
    except RuntimeError:
        # Called outside a running loop; submit_sync from threadpool
        # routes will fail until bind_loop() is called from within the
        # event loop.
        logger.warning(
            "init_background_runner() called outside a running event loop;"
            " call runner.bind_loop() from within the loop before serving"
            " sync routes that use submit_sync()."
        )
    return _runner


async def shutdown_background_runner(*, timeout: float = 30.0) -> None:
    global _runner
    if _runner is None:
        return
    await _runner.shutdown(timeout=timeout)
    _runner = None


def get_runner() -> BackgroundTaskRunner | None:
    return _runner


def submit(
    coro: Awaitable[Any],
    *,
    name: str | None = None,
    task_id: str | None = None,
) -> str:
    """Submit an awaitable to the global background runner."""
    if _runner is None:
        logger.error(
            "Background runner not initialized; dropping task %s. "
            "Did you call init_background_runner() in lifespan?",
            name,
        )
        _close_quietly(coro)
        return ""
    return _runner.submit(coro, name=name, task_id=task_id)


def submit_sync(
    func: Callable[..., Any],
    *args: Any,
    name: str | None = None,
    task_id: str | None = None,
    max_retries: int = 0,
    retry_delay: float = 5.0,
    retry_backoff: float = 2.0,
    **kwargs: Any,
) -> str:
    """Submit a sync callable to the global background runner."""
    if _runner is None:
        logger.error(
            "Background runner not initialized; dropping task %s. "
            "Did you call init_background_runner() in lifespan?",
            name or getattr(func, "__name__", "anonymous"),
        )
        return ""
    return _runner.submit_sync(
        func,
        *args,
        name=name,
        task_id=task_id,
        max_retries=max_retries,
        retry_delay=retry_delay,
        retry_backoff=retry_backoff,
        **kwargs,
    )


def is_active(task_id: str) -> bool:
    if _runner is None:
        return False
    return _runner.is_active(task_id)
