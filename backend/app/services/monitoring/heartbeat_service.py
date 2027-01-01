"""排程器／背景迴圈心跳：每個任務最後一次執行、成功、連續失敗次數。

寫入端是 ``HeartbeatObserver``（掛在 ``run_polling_scheduler`` 上，跑在 event
loop 裡，用 async Redis）；讀取端 ``snapshot()`` 給系統健康 API 與告警 tick 用
（跑在執行緒裡，用同步 Redis）。

資料同時留一份在行程記憶體：Redis 停用或暫時連不上時仍看得到本行程的狀態；
Redis 正常時以 Redis 為準，多開 backend 也能看到 leader 那台寫的資料。

Redis key（TTL 7 天，停用的任務自然消失）：
- ``skylab:hb:loops``／``skylab:hb:tasks``：已知迴圈與「迴圈:任務」清單（set）
- ``skylab:hb:tasks:<loop>``：這個迴圈目前註冊的任務清單（set），由最新
  啟動的迴圈覆寫；``snapshot()`` 只列清單裡的任務，改名或移除的任務
  即使舊行程還在寫，也不會再被報成停擺
- ``skylab:hb:loop:<loop>``：last_tick_at、leader_last_tick_at、is_leader、instance…
- ``skylab:hb:task:<loop>:<task>``：last_run_at、last_success_at、consecutive_failures…
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from app.core import metrics
from app.infrastructure.redis import get_redis
from app.infrastructure.redis.sync_client import get_sync_redis

logger = logging.getLogger(__name__)

KEY_PREFIX = "skylab:hb"
LOOPS_SET = f"{KEY_PREFIX}:loops"
TASKS_SET = f"{KEY_PREFIX}:tasks"
KEY_TTL_SECONDS = 7 * 24 * 3600
MAX_ERROR_LENGTH = 300
# Redis 寫入失敗的 warning 節流：Redis 掛掉時每個任務每輪都失敗，不要洗版
_WARN_INTERVAL_SECONDS = 300.0

_INSTANCE = f"{socket.gethostname()}:{os.getpid()}"


def _loop_key(loop: str) -> str:
    return f"{KEY_PREFIX}:loop:{loop}"


def _task_key(loop: str, task: str) -> str:
    return f"{KEY_PREFIX}:task:{loop}:{task}"


def _loop_tasks_key(loop: str) -> str:
    return f"{KEY_PREFIX}:tasks:{loop}"


@dataclass
class _MemoryStore:
    lock: threading.Lock = field(default_factory=threading.Lock)
    loops: dict[str, dict[str, Any]] = field(default_factory=dict)
    tasks: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    last_redis_warning: float = 0.0


_memory = _MemoryStore()


def reset_memory() -> None:
    """測試用：清空行程內的心跳資料。"""
    with _memory.lock:
        _memory.loops.clear()
        _memory.tasks.clear()


def _format_error(error: BaseException | None) -> str | None:
    if error is None:
        return None
    text = f"{type(error).__name__}: {error}".strip()
    return text[:MAX_ERROR_LENGTH]


def _warn_redis_failure() -> None:
    now = time.monotonic()
    if now - _memory.last_redis_warning >= _WARN_INTERVAL_SECONDS:
        _memory.last_redis_warning = now
        logger.warning("Heartbeat write to Redis failed; keeping in-memory copy", exc_info=True)


class HeartbeatObserver:
    """``run_polling_scheduler`` 的 observer：記錄心跳並更新 Prometheus 指標。"""

    def __init__(self, loop: str, *, interval_seconds: int) -> None:
        self.loop = loop
        self.interval_seconds = int(interval_seconds)

    async def on_start(self, task_names: list[str]) -> None:
        current = set(task_names)
        with _memory.lock:
            _memory.loops.setdefault(self.loop, {}).update(
                loop=self.loop, interval_seconds=self.interval_seconds
            )
            for name in task_names:
                _memory.tasks.setdefault((self.loop, name), {"loop": self.loop, "task": name})
            # 同一迴圈已註冊但這次不在清單裡的任務是改名或移除的，
            # 行程內也要清掉，否則 snapshot() 還會把它列出來判停擺。
            for key in [
                key for key in _memory.tasks if key[0] == self.loop and key[1] not in current
            ]:
                del _memory.tasks[key]
        redis = await get_redis()
        if redis is None:
            return
        try:
            # 先讀既有清單，找出同迴圈但已不在目前註冊的任務，一併從
            # TASKS_SET 移除並刪掉對應的 task hash。讀不到時不擋後面的
            # 註冊寫入，改由下面的 per-loop 清單讓 snapshot() 過濾。
            stale: list[str] = []
            try:
                existing = await redis.smembers(TASKS_SET) or set()
            except Exception:
                # 讀不到既有清單時靠下面的 per-loop 註冊清單過濾，
                # 但要記下來，不能靜默假裝清單是空的。
                _warn_redis_failure()
                existing = set()
            for task_id in existing:
                loop, _, name = str(task_id).partition(":")
                if loop == self.loop and name not in current:
                    stale.append(str(task_id))
            pipe = redis.pipeline(transaction=False)
            pipe.sadd(LOOPS_SET, self.loop)
            pipe.hset(
                _loop_key(self.loop),
                mapping={"loop": self.loop, "interval_seconds": self.interval_seconds},
            )
            pipe.expire(_loop_key(self.loop), KEY_TTL_SECONDS)
            if task_names:
                pipe.sadd(TASKS_SET, *[f"{self.loop}:{name}" for name in task_names])
            for task_id in stale:
                pipe.srem(TASKS_SET, task_id)
                loop, _, name = task_id.partition(":")
                pipe.delete(_task_key(loop, name))
            # 目前註冊清單由最新啟動者覆寫：snapshot() 以它為準，
            # 滾動更新時舊行程再寫回 TASKS_SET 也不會讓舊任務復活。
            pipe.delete(_loop_tasks_key(self.loop))
            if task_names:
                pipe.sadd(_loop_tasks_key(self.loop), *task_names)
            pipe.expire(_loop_tasks_key(self.loop), KEY_TTL_SECONDS)
            pipe.expire(LOOPS_SET, KEY_TTL_SECONDS)
            pipe.expire(TASKS_SET, KEY_TTL_SECONDS)
            await pipe.execute()
        except Exception:
            _warn_redis_failure()

    async def on_tick(self, *, is_leader: bool) -> None:
        now = time.time()
        metrics.SCHEDULER_LOOP_LAST_TICK.labels(loop=self.loop).set(now)
        metrics.SCHEDULER_LOOP_IS_LEADER.labels(loop=self.loop).set(1 if is_leader else 0)
        fields: dict[str, Any] = {
            "loop": self.loop,
            "interval_seconds": self.interval_seconds,
            "last_tick_at": now,
        }
        if is_leader:
            # 只有 leader 會真的跑任務；「多久沒有任何人跑」看這個欄位
            fields["leader_last_tick_at"] = now
            fields["leader_instance"] = _INSTANCE
        with _memory.lock:
            _memory.loops.setdefault(self.loop, {}).update(fields)
        redis = await get_redis()
        if redis is None:
            return
        try:
            pipe = redis.pipeline(transaction=False)
            pipe.hset(_loop_key(self.loop), mapping=fields)
            pipe.expire(_loop_key(self.loop), KEY_TTL_SECONDS)
            pipe.sadd(LOOPS_SET, self.loop)
            await pipe.execute()
        except Exception:
            _warn_redis_failure()

    async def on_task(
        self,
        task_name: str,
        *,
        ok: bool,
        duration_seconds: float,
        error: BaseException | None,
    ) -> None:
        now = time.time()
        labels = {"loop": self.loop, "task": task_name}
        metrics.SCHEDULER_TASK_RUNS.labels(**labels, result="success" if ok else "failure").inc()
        metrics.SCHEDULER_TASK_DURATION.labels(**labels).observe(duration_seconds)

        with _memory.lock:
            entry = _memory.tasks.setdefault(
                (self.loop, task_name), {"loop": self.loop, "task": task_name}
            )
            entry["last_run_at"] = now
            entry["last_duration_ms"] = round(duration_seconds * 1000, 1)
            entry["total_runs"] = int(entry.get("total_runs", 0)) + 1
            if ok:
                entry["last_success_at"] = now
                entry["consecutive_failures"] = 0
                # 成功就清掉舊錯誤：否則健康頁會把已恢復的任務永遠標著
                # 上一輪失敗的紅字，誤導成還在壞
                entry.pop("last_error", None)
            else:
                entry["last_failure_at"] = now
                entry["last_error"] = _format_error(error)
                entry["consecutive_failures"] = int(entry.get("consecutive_failures", 0)) + 1
                entry["total_failures"] = int(entry.get("total_failures", 0)) + 1
            consecutive = entry["consecutive_failures"]

        metrics.SCHEDULER_TASK_CONSECUTIVE_FAILURES.labels(**labels).set(consecutive)
        if ok:
            metrics.SCHEDULER_TASK_LAST_SUCCESS.labels(**labels).set(now)

        redis = await get_redis()
        if redis is None:
            return
        key = _task_key(self.loop, task_name)
        try:
            pipe = redis.pipeline(transaction=False)
            base: dict[str, Any] = {
                "loop": self.loop,
                "task": task_name,
                "last_run_at": now,
                "last_duration_ms": round(duration_seconds * 1000, 1),
                "instance": _INSTANCE,
            }
            if ok:
                base["last_success_at"] = now
                base["consecutive_failures"] = 0
                # 與記憶體版一致：成功就清掉舊錯誤（空字串在讀取端換成 None）
                base["last_error"] = ""
                pipe.hset(key, mapping=base)
            else:
                base["last_failure_at"] = now
                base["last_error"] = _format_error(error) or ""
                pipe.hset(key, mapping=base)
                pipe.hincrby(key, "consecutive_failures", 1)
                pipe.hincrby(key, "total_failures", 1)
            pipe.hincrby(key, "total_runs", 1)
            pipe.expire(key, KEY_TTL_SECONDS)
            pipe.sadd(TASKS_SET, f"{self.loop}:{task_name}")
            await pipe.execute()
        except Exception:
            _warn_redis_failure()


# ─── 讀取端（同步，給執行緒呼叫） ─────────────────────────────────────────

_FLOAT_FIELDS = (
    "interval_seconds",
    "last_tick_at",
    "leader_last_tick_at",
    "last_run_at",
    "last_success_at",
    "last_failure_at",
    "last_duration_ms",
)
_INT_FIELDS = ("consecutive_failures", "total_runs", "total_failures")


def _coerce(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = dict(raw)
    for name in _FLOAT_FIELDS:
        if name in out and out[name] not in (None, ""):
            try:
                out[name] = float(out[name])
            except (TypeError, ValueError):
                out[name] = None
    for name in _INT_FIELDS:
        if name in out and out[name] not in (None, ""):
            try:
                out[name] = int(out[name])
            except (TypeError, ValueError):
                out[name] = 0
    if out.get("last_error") == "":
        out["last_error"] = None
    return out


@dataclass(frozen=True)
class HeartbeatSnapshot:
    loops: list[dict[str, Any]]
    tasks: list[dict[str, Any]]
    source: str  # "redis" | "memory"


def _memory_snapshot() -> HeartbeatSnapshot:
    with _memory.lock:
        loops = [_coerce(v) for v in _memory.loops.values()]
        tasks = [_coerce(v) for v in _memory.tasks.values()]
    return HeartbeatSnapshot(loops=loops, tasks=tasks, source="memory")


async def forget_loop(loop: str) -> None:
    """整個迴圈不再啟動時，清掉它在 Redis 與行程記憶體裡的痕跡。

    不清的話，loop／task hash 的 7 天 TTL 過期前，``snapshot()`` 仍會
    把它列出來、判成停擺並開告警。
    """
    with _memory.lock:
        _memory.loops.pop(loop, None)
        for key in [key for key in _memory.tasks if key[0] == loop]:
            del _memory.tasks[key]
    redis = await get_redis()
    if redis is None:
        return
    try:
        try:
            existing = await redis.smembers(TASKS_SET) or set()
        except Exception:
            _warn_redis_failure()
            existing = set()
        pipe = redis.pipeline(transaction=False)
        pipe.srem(LOOPS_SET, loop)
        pipe.delete(_loop_key(loop))
        pipe.delete(_loop_tasks_key(loop))
        for task_id in existing:
            loop_name, _, name = str(task_id).partition(":")
            if loop_name == loop:
                pipe.srem(TASKS_SET, task_id)
                pipe.delete(_task_key(loop_name, name))
        await pipe.execute()
    except Exception:
        _warn_redis_failure()


def snapshot() -> HeartbeatSnapshot:
    """讀出所有迴圈與任務的心跳；Redis 可用時以 Redis 為準，否則用本行程記憶體。"""
    client = get_sync_redis()
    if client is None:
        return _memory_snapshot()
    try:
        loop_names = sorted(client.smembers(LOOPS_SET) or [])
        task_ids = sorted(client.smembers(TASKS_SET) or [])
        pipe = client.pipeline(transaction=False)
        for loop in loop_names:
            pipe.hgetall(_loop_key(loop))
        for task_id in task_ids:
            loop, _, task = task_id.partition(":")
            pipe.hgetall(_task_key(loop, task))
        # 目前註冊清單也併進同一個 pipeline：整批讀不到就退回記憶體，
        # 不要逐一讀再各自吞例外、讓已移除的任務又被列出來。
        for loop in loop_names:
            pipe.smembers(_loop_tasks_key(loop))
        results = pipe.execute()
    except Exception:
        logger.debug("Heartbeat snapshot from Redis failed; using memory", exc_info=True)
        return _memory_snapshot()

    loops_data = results[: len(loop_names)]
    tasks_data = results[len(loop_names) : len(loop_names) + len(task_ids)]
    registry_data = results[len(loop_names) + len(task_ids) :]
    loops = [
        _coerce({"loop": name, **(data or {})})
        for name, data in zip(loop_names, loops_data, strict=True)
    ]
    tasks: list[dict[str, Any]] = []
    for task_id, data in zip(task_ids, tasks_data, strict=True):
        loop, _, task = task_id.partition(":")
        tasks.append(_coerce({"loop": loop, "task": task, **(data or {})}))

    # 目前註冊清單（on_start 寫的 per-loop key）是權威來源：結果非空
    # 的迴圈只列清單裡的任務，改名或移除的任務即使 TASKS_SET 還留著
    # （例如舊行程剛寫回）也不列。空集合代表沒有清單，維持舊行為。
    registry: dict[str, set[str]] = {}
    for loop, members in zip(loop_names, registry_data, strict=True):
        if members:
            registry[loop] = {str(name) for name in members}

    def _registered(item: dict[str, Any]) -> bool:
        names = registry.get(str(item.get("loop")))
        return names is None or str(item.get("task")) in names

    if registry:
        tasks = [item for item in tasks if _registered(item)]

    # 本行程剛註冊、Redis 還沒寫進去的迴圈／任務也列出來
    known_loops = {item["loop"] for item in loops}
    known_tasks = {(item["loop"], item["task"]) for item in tasks}
    memory = _memory_snapshot()
    loops.extend(item for item in memory.loops if item["loop"] not in known_loops)
    tasks.extend(
        item
        for item in memory.tasks
        if (item["loop"], item["task"]) not in known_tasks and _registered(item)
    )
    return HeartbeatSnapshot(loops=loops, tasks=tasks, source="redis")


__all__ = [
    "HeartbeatObserver",
    "HeartbeatSnapshot",
    "forget_loop",
    "reset_memory",
    "snapshot",
]
