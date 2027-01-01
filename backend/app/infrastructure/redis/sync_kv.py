"""跨行程的短期 key-value 暫存（sync 路由用）。

桌面端登入的 device code 是「A 副本發、B 副本核」的狀態，原本放在模組層
dict，多開 backend 就對不上。這裡以 Redis 為主、行程內 dict 為備援：
- REDIS_ENABLED=false：純記憶體（單行程開發），行為與原本的 dict 相同。
- Redis 啟用但當下連不上：該次操作退回記憶體並留 warning，不讓登入流程 500。
  寫入失敗落到記憶體的 key 讀取時以記憶體的較新值為準（Redis 裡若還留著舊值
  不可覆蓋），並在 Redis 恢復後把值寫回，避免更新既有 key 時新值遺失。
- 讀取、條件更新與取走已核准的紀錄在 Redis 暫時失敗、且本機沒有權威備援
  時拋 ``SyncKVUnavailableError``，呼叫端應回 503 而不是把失敗當成不存在
  或衝突。

用共用的 sync redis client（``sync_client.get_sync_redis``）：呼叫端是跑在
threadpool 的 sync 路由，沒有 event loop。值一律是 JSON 物件（dict）。
"""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any

from app.infrastructure.redis.sync_client import get_sync_redis

logger = logging.getLogger(__name__)


class SyncKVUnavailableError(RuntimeError):
    """Redis 暫時讀寫失敗，且本機沒有權威備援可以回答這次操作。"""


# 只有目前值和預期值完全相同時才寫入新值（裝置碼只能被決定一次，
# 兩個核准／拒絕不能都通過檢查後互相覆寫）
_CAS_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if not current then
    return 0
end
if current ~= ARGV[1] then
    return 0
end
redis.call('SET', KEYS[1], ARGV[2], 'EX', tonumber(ARGV[3]))
return 1
"""

# 只取走已核准（token 不是 null）的裝置碼；待核准與已拒絕的紀錄要保留，
# 讓桌面端能繼續輪詢
_POP_APPROVED_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if not current then
    return 0
end
if not string.find(current, '"token"') then
    return 0
end
if string.find(current, '"token"%s*:%s*null') then
    return 0
end
return redis.call('GETDEL', KEYS[1])
"""


class ExpiringKV:
    def __init__(self, namespace: str, *, ttl_seconds: int) -> None:
        self._namespace = namespace
        self._ttl = ttl_seconds
        self._memory: dict[str, tuple[float, dict[str, Any]]] = {}
        # 最新一次寫入只落到記憶體（Redis 寫入失敗）的 key：Redis 裡若還留著
        # 舊值，讀取時以記憶體的較新值為準，並在 Redis 恢復後寫回。
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        # 寫回 Redis 的專用鎖：從重新確認記憶體到寫入、再到清掉備援之間
        # 持有它，核准方的讀取／條件更新要等寫回完成才重新檢查，避免寫回
        # 的舊值覆蓋已核准的值。
        self._write_back_lock = threading.Lock()

    # ─── Redis 端 ─────────────────────────────────────────────────────────

    def _redis(self) -> Any | None:
        return get_sync_redis()

    def _key(self, key: str) -> str:
        return f"kv:{self._namespace}:{key}"

    # ─── 公開 API ─────────────────────────────────────────────────────────

    def get(self, key: str) -> dict[str, Any] | None:
        # 最新寫入只落到記憶體時，Redis 裡的舊值不可覆蓋它：先回記憶體的
        # 較新值，並順手把值寫回 Redis（寫回失敗仍回記憶體值，下次再試）。
        entry = self._pending_entry(key)
        if entry is not None:
            deadline, value = entry
            self._write_back(key, value, deadline)
            return dict(value)
        client = self._redis()
        if client is not None:
            try:
                raw = client.get(self._key(key))
                if raw:
                    return json.loads(raw)
                # Redis 沒有 → 可能是 Redis 短暫故障期間寫進記憶體的，往下找
            except Exception as exc:
                logger.warning(
                    "Redis KV get failed (namespace=%s); using in-memory fallback",
                    self._namespace, exc_info=True,
                )
                # 本機若有備援就以它回答；沒有的話無法確認 key 是否存在，
                # 不可把讀取失敗當成不存在。
                memory_value = self._memory_get(key)
                if memory_value is not None:
                    return memory_value
                raise SyncKVUnavailableError(
                    f"Redis KV get failed (namespace={self._namespace})"
                ) from exc
        return self._memory_get(key)

    def set(
        self, key: str, value: dict[str, Any], *, ttl_seconds: int | None = None
    ) -> None:
        ttl = max(1, int(ttl_seconds if ttl_seconds is not None else self._ttl))
        client = self._redis()
        if client is not None and self._pending_entry(key) is not None:
            # 有待寫回的備援時，先等進行中的寫回結束再寫入：否則新值先寫
            # 進 Redis 後又被寫回的舊值蓋掉，且清備援會讓新值無處可找。
            with self._write_back_lock:
                try:
                    client.set(self._key(key), json.dumps(value), ex=ttl)
                except Exception:
                    logger.warning(
                        "Redis KV set failed (namespace=%s); using in-memory fallback",
                        self._namespace, exc_info=True,
                    )
                else:
                    # 寫進 Redis 後它就是權威來源，清掉舊的記憶體備援與待寫回標記，
                    # 否則 Redis 之後讀不到時會回傳過期的備援值。
                    with self._lock:
                        self._memory.pop(key, None)
                        self._pending.discard(key)
                    return
        elif client is not None:
            try:
                client.set(self._key(key), json.dumps(value), ex=ttl)
                # 寫進 Redis 後它就是權威來源，清掉舊的記憶體備援與待寫回標記，
                # 否則 Redis 之後讀不到時會回傳過期的備援值。
                with self._lock:
                    self._memory.pop(key, None)
                    self._pending.discard(key)
                return
            except Exception:
                logger.warning(
                    "Redis KV set failed (namespace=%s); using in-memory fallback",
                    self._namespace, exc_info=True,
                )
        self._memory_set(key, value, ttl)
        with self._lock:
            self._pending.add(key)

    def delete(self, key: str) -> bool:
        """刪除 key；回傳 Redis 端是否刪除成功。Redis 停用時回 True。

        刪除失敗時記憶體備援仍會清掉，但呼叫端要靠回傳值判斷 Redis 端的
        key 是否還在（例如一次性裝置登入碼不可在刪不掉時交付 token）。
        """
        # 先在寫回鎖內清掉記憶體備援與待寫回標記，再刪 Redis：否則寫回
        # 進行中刪除時，舊值會在刪完之後又被寫回寫進 Redis。
        with self._write_back_lock:
            with self._lock:
                self._memory.pop(key, None)
                self._pending.discard(key)
        success = True
        client = self._redis()
        if client is not None:
            try:
                client.delete(self._key(key))
            except Exception:
                logger.warning(
                    "Redis KV delete failed (namespace=%s)", self._namespace, exc_info=True
                )
                success = False
        return success

    def pop(self, key: str) -> dict[str, Any] | None:
        """取出並刪除（一次性用途）：Redis 用 GETDEL 原子取走，記憶體備援
        同步清掉。Redis 寫入失敗時只落到記憶體的較新值優先；Redis 端取不
        到時回 None，不回傳任何值。"""
        # 在寫回鎖內取走記憶體備援，放開後才從 Redis 取走：否則寫回
        # 進行中取走時，Redis 還沒有值，寫回會把剛取走的舊值寫回來。
        with self._write_back_lock:
            value = self._memory_take(key)
        client = self._redis()
        if client is not None:
            try:
                raw = client.getdel(self._key(key))
            except AttributeError:
                # 舊版 client 沒有 GETDEL：退回 get + delete（非原子，僅相容用）
                try:
                    raw = client.get(self._key(key))
                    client.delete(self._key(key))
                except Exception:
                    logger.warning(
                        "Redis KV pop failed (namespace=%s)",
                        self._namespace, exc_info=True,
                    )
                    raw = None
            except Exception:
                logger.warning(
                    "Redis KV pop failed (namespace=%s)",
                    self._namespace, exc_info=True,
                )
                raw = None
            if raw and value is None:
                value = json.loads(raw)
        return value

    def compare_and_set(
        self,
        key: str,
        expected: dict[str, Any],
        value: dict[str, Any],
        *,
        ttl_seconds: int | None = None,
    ) -> bool:
        """目前值等於 ``expected`` 時才原子地寫入 ``value``；回傳是否寫入成功。

        Redis 用 Lua 一次完成比對與寫入，記憶體備援在鎖內比對後寫入，
        跨行程的核准與拒絕不會互相覆寫。比對失敗（值已被別人改掉或已
        消失）回 False，呼叫端要重新讀取再決定錯誤碼。Redis 暫時寫不進去
        時拋 ``SyncKVUnavailableError``，不可把寫入失敗當成比對失敗。
        """
        ttl = max(1, int(ttl_seconds if ttl_seconds is not None else self._ttl))
        # 最新寫入只落到記憶體時，記憶體備援是權威來源，在鎖內比對；
        # 寫回進行中要先等它結束再重新確認一次：仍待寫回就走記憶體，
        # 已經寫回完成就改走 Redis 那條路，不要用寫回前的判斷覆蓋 Redis。
        if self._pending_entry(key) is not None:
            with self._write_back_lock:
                if self._pending_entry(key) is not None:
                    return self._memory_compare_and_set(key, expected, value, ttl)
        client = self._redis()
        if client is not None:
            try:
                result = client.eval(
                    _CAS_SCRIPT,
                    1,
                    self._key(key),
                    json.dumps(expected),
                    json.dumps(value),
                    str(ttl),
                )
                return bool(result)
            except Exception as exc:
                logger.warning(
                    "Redis KV compare-and-set failed (namespace=%s)",
                    self._namespace,
                    exc_info=True,
                )
                raise SyncKVUnavailableError(
                    f"Redis KV compare-and-set failed (namespace={self._namespace})"
                ) from exc
        return self._memory_compare_and_set(key, expected, value, ttl)

    def pop_approved(self, key: str) -> dict[str, Any] | None:
        """原子地取走已核准的紀錄並刪除；待核准或已拒絕時回 None 且保留紀錄。

        只有核准成功的裝置碼能被取走一次，輪詢刪掉之後較晚的核准
        就不會把已用過的 code 寫回來。Redis 暫時失敗時拋
        ``SyncKVUnavailableError``，不可把取走失敗當成紀錄不存在。
        """
        # 寫回進行中要先等它結束再重新確認一次：仍待寫回就走記憶體，
        # 已經寫回完成就改走 Redis 那條路，否則取走記憶體備援後寫回
        # 會把已核准的紀錄又寫回來。
        if self._pending_entry(key) is not None:
            with self._write_back_lock:
                if self._pending_entry(key) is not None:
                    return self._memory_pop_approved(key)
        client = self._redis()
        if client is not None:
            try:
                raw = client.eval(_POP_APPROVED_SCRIPT, 1, self._key(key))
            except Exception as exc:
                logger.warning(
                    "Redis KV pop-approved failed (namespace=%s)",
                    self._namespace,
                    exc_info=True,
                )
                raise SyncKVUnavailableError(
                    f"Redis KV pop-approved failed (namespace={self._namespace})"
                ) from exc
            if raw:
                return json.loads(raw)
            return None
        return self._memory_pop_approved(key)

    def count(self, *, limit: int = 10_000) -> int:
        """namespace 內目前存活的 key 數（掃到 ``limit`` 就停，供上限檢查用）。"""
        client = self._redis()
        if client is not None:
            try:
                total = 0
                for _ in client.scan_iter(match=self._key("*"), count=500):
                    total += 1
                    if total >= limit:
                        break
                return total
            except Exception:
                logger.warning(
                    "Redis KV count failed (namespace=%s); using in-memory fallback",
                    self._namespace, exc_info=True,
                )
        self._memory_sweep()
        with self._lock:
            return len(self._memory)

    # ─── 記憶體備援 ───────────────────────────────────────────────────────

    def _pending_entry(
        self, key: str
    ) -> tuple[float, dict[str, Any]] | None:
        """最新寫入只落到記憶體的未過期備援（deadline, 值），否則 None。"""
        self._memory_sweep()
        with self._lock:
            if key not in self._pending:
                return None
            entry = self._memory.get(key)
            return entry

    def _write_back(
        self, key: str, value: dict[str, Any], deadline: float
    ) -> None:
        """把只落到記憶體的值寫回 Redis；成功後清掉備援與待寫回標記。

        寫入前與寫入完成後都要在鎖內確認記憶體裡仍是讀到的那筆
        （deadline 與值都相同）；中間若已被較新的值取代，就不要寫舊值
        進 Redis，也不要清掉新值的備援與待寫回標記。
        """
        client = self._redis()
        if client is None:
            return
        remaining = int(deadline - time.monotonic())
        if remaining < 1:
            return
        # 整段持有寫回鎖，讓核准方的寫回等待本次寫回完成後再重新檢查：
        # 寫回鎖只包住重新確認、寫入與清備援，內層仍短暫取 self._lock，
        # 不拿 self._lock 包住網路呼叫。
        with self._write_back_lock:
            with self._lock:
                current = self._memory.get(key)
                if current is None or current[0] != deadline or current[1] != value:
                    return
            try:
                client.set(self._key(key), json.dumps(value), ex=remaining)
            except Exception:
                logger.warning(
                    "Redis KV write-back failed (namespace=%s); keeping in-memory fallback",
                    self._namespace, exc_info=True,
                )
                return
            with self._lock:
                current = self._memory.get(key)
                if current is not None and current[0] == deadline and current[1] == value:
                    self._memory.pop(key, None)
                    self._pending.discard(key)

    def _memory_take(self, key: str) -> dict[str, Any] | None:
        self._memory_sweep()
        with self._lock:
            self._pending.discard(key)
            entry = self._memory.pop(key, None)
        return dict(entry[1]) if entry else None

    def _memory_compare_and_set(
        self,
        key: str,
        expected: dict[str, Any],
        value: dict[str, Any],
        ttl: int,
    ) -> bool:
        self._memory_sweep()
        with self._lock:
            entry = self._memory.get(key)
            if entry is None or entry[1] != expected:
                return False
            self._memory[key] = (time.monotonic() + ttl, dict(value))
            self._pending.add(key)
            return True

    def _memory_pop_approved(self, key: str) -> dict[str, Any] | None:
        self._memory_sweep()
        with self._lock:
            entry = self._memory.get(key)
            if entry is None or entry[1].get("token") is None:
                return None
            self._pending.discard(key)
            self._memory.pop(key, None)
            return dict(entry[1])

    def _memory_get(self, key: str) -> dict[str, Any] | None:
        self._memory_sweep()
        with self._lock:
            entry = self._memory.get(key)
            return dict(entry[1]) if entry else None

    def _memory_set(self, key: str, value: dict[str, Any], ttl: int) -> None:
        with self._lock:
            self._memory[key] = (time.monotonic() + ttl, dict(value))
        self._memory_sweep()

    def _memory_sweep(self) -> None:
        now = time.monotonic()
        with self._lock:
            expired = [k for k, (deadline, _) in self._memory.items() if deadline <= now]
            for k in expired:
                del self._memory[k]
                self._pending.discard(k)


__all__ = ["ExpiringKV", "SyncKVUnavailableError"]
