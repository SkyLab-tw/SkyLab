"""AI API 金鑰認證快取：熱路徑不查 DB。

- key 是 API key 的 SHA-256 hex（不存明文）；value 是不可變的快照，
  之後的額度、排隊、入帳都只用快照，不再碰 ORM 物件。
- 成功 30 秒、錯誤的 key 10 秒；LRU 最多 5,000 筆。
- 同一把 key 同時未命中只查一次（single-flight）；所有等待者都離開時才取消查詢，
  不留下沒人要的 DB 工作。
- 撤銷／輪替／刪除金鑰、停用或刪除使用者、修改角色或 AI 額度覆寫
  （``ai_rpm_override``、``ai_max_in_progress_override``）：
  commit 後立即清掉該使用者的快取（SQLAlchemy session 事件，涵蓋所有寫入路徑）。
  後端只有一個程序，所以是即時的；TTL 是其他程序或批次 UPDATE 等漏網路徑的上限。
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session as ORMSession

from app.models import AIAPICredential, User, get_datetime_utc
from app.models.user import UserRole

AUTH_CACHE_TTL_SECONDS = 30.0
AUTH_NEGATIVE_TTL_SECONDS = 10.0
AUTH_CACHE_MAX_ENTRIES = 5_000

# 只有「找不到這把 key」會快取；停用帳號等其他拒絕原因每次都重新確認。
INVALID_KEY = "invalid_or_revoked"
EXPIRED_KEY = "api_key_expired"


@dataclass(frozen=True, slots=True)
class AIAPIUserSnapshot:
    id: uuid.UUID
    email: str
    role: UserRole
    is_active: bool
    ai_rpm_override: int | None
    ai_max_in_progress_override: int | None


@dataclass(frozen=True, slots=True)
class AIAPICredentialSnapshot:
    id: uuid.UUID
    user_id: uuid.UUID
    request_id: uuid.UUID
    expires_at: datetime | None


AIAPIIdentity = tuple[AIAPIUserSnapshot, AIAPICredentialSnapshot]
# 載入結果：成功是快照，失敗是 ai_api_key.* 的原因代碼。
AuthResult = AIAPIIdentity | str


def snapshot_identity(user: User, credential: AIAPICredential) -> AIAPIIdentity:
    return (
        AIAPIUserSnapshot(
            id=user.id,
            email=str(user.email),
            role=UserRole(user.role),
            is_active=bool(user.is_active),
            ai_rpm_override=user.ai_rpm_override,
            ai_max_in_progress_override=user.ai_max_in_progress_override,
        ),
        AIAPICredentialSnapshot(
            id=credential.id,
            user_id=credential.user_id,
            request_id=credential.request_id,
            expires_at=credential.expires_at,
        ),
    )


def api_key_digest(api_key: str) -> str:
    return hashlib.sha256(api_key.encode()).hexdigest()


@dataclass(slots=True)
class _Entry:
    result: AuthResult
    until: float


@dataclass(slots=True)
class _Flight:
    task: asyncio.Task[AuthResult]
    waiters: int = 0


@dataclass
class AIAuthCache:
    ttl_seconds: float = AUTH_CACHE_TTL_SECONDS
    negative_ttl_seconds: float = AUTH_NEGATIVE_TTL_SECONDS
    max_entries: int = AUTH_CACHE_MAX_ENTRIES
    clock: Callable[[], float] = time.monotonic
    _entries: OrderedDict[str, _Entry] = field(default_factory=OrderedDict)
    _by_user: dict[uuid.UUID, set[str]] = field(default_factory=dict)
    _generation: int = 0
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _flights: dict[str, _Flight] = field(default_factory=dict)
    _loop: asyncio.AbstractEventLoop | None = None

    def __len__(self) -> int:
        return len(self._entries)

    def keys(self) -> list[str]:
        with self._lock:
            return list(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._entries.clear()
            self._by_user.clear()

    def invalidate_user(self, user_id: uuid.UUID) -> None:
        """可在任何執行緒呼叫；進行中的載入結果也不會再寫入快取。"""
        with self._lock:
            self._generation += 1
            for digest in self._by_user.pop(user_id, ()):
                self._entries.pop(digest, None)

    def _forget(self, digest: str) -> None:
        entry = self._entries.pop(digest, None)
        if entry is not None and not isinstance(entry.result, str):
            user_id = entry.result[0].id
            digests = self._by_user.get(user_id)
            if digests is not None:
                digests.discard(digest)
                if not digests:
                    del self._by_user[user_id]

    def _lookup(self, digest: str) -> AuthResult | None:
        with self._lock:
            entry = self._entries.get(digest)
            if entry is None:
                return None
            if self.clock() >= entry.until:
                self._forget(digest)
                return None
            self._entries.move_to_end(digest)
            result = entry.result
        if isinstance(result, str):
            return result
        expires_at = result[1].expires_at
        if expires_at is not None and expires_at < get_datetime_utc():
            return EXPIRED_KEY
        return result

    def _store(self, digest: str, result: AuthResult, generation: int) -> None:
        if isinstance(result, str):
            if result != INVALID_KEY:
                return
            ttl = self.negative_ttl_seconds
        else:
            ttl = self.ttl_seconds
        with self._lock:
            if generation != self._generation:
                return
            self._forget(digest)
            self._entries[digest] = _Entry(result, self.clock() + ttl)
            if not isinstance(result, str):
                self._by_user.setdefault(result[0].id, set()).add(digest)
            while len(self._entries) > self.max_entries:
                self._forget(next(iter(self._entries)))

    async def _load(
        self, digest: str, load: Callable[[], Awaitable[AuthResult]]
    ) -> AuthResult:
        with self._lock:
            generation = self._generation
        result = await load()
        self._store(digest, result, generation)
        return result

    async def get(
        self, api_key: str, load: Callable[[], Awaitable[AuthResult]]
    ) -> AuthResult:
        digest = api_key_digest(api_key)
        cached = self._lookup(digest)
        if cached is not None:
            return cached
        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._flights.clear()
            self._loop = loop
        flight = self._flights.get(digest)
        if flight is None:
            flight = _Flight(loop.create_task(self._load(digest, load)))
            self._flights[digest] = flight

            def done(task: asyncio.Task[AuthResult], flight: _Flight = flight) -> None:
                if self._flights.get(digest) is flight:
                    del self._flights[digest]
                if not task.cancelled():
                    task.exception()

            flight.task.add_done_callback(done)
        flight.waiters += 1
        try:
            result = await asyncio.shield(flight.task)
        except asyncio.CancelledError:
            if flight.waiters == 1 and not flight.task.done():
                flight.task.cancel()
            raise
        finally:
            flight.waiters -= 1
        if isinstance(result, str):
            return result
        # 載入期間金鑰可能剛好到期：與命中快取時同樣檢查
        expires_at = result[1].expires_at
        if expires_at is not None and expires_at < get_datetime_utc():
            return EXPIRED_KEY
        return result


ai_auth_cache = AIAuthCache()


# ── 失效：commit 後清掉受影響使用者的快取 ─────────────────────────────────────

_INFO_KEY = "ai_auth_cache_invalidate"
_WATCHED: dict[type, tuple[str, ...]] = {
    User: (
        "role",
        "is_active",
        "ai_rpm_override",
        "ai_max_in_progress_override",
        "deleted_at",
    ),
    AIAPICredential: ("revoked_at", "deleted_at", "expires_at", "api_key_encrypted"),
}


def _owner_id(obj: Any) -> uuid.UUID | None:
    if isinstance(obj, User):
        return obj.id
    if isinstance(obj, AIAPICredential):
        return obj.user_id
    return None


@event.listens_for(ORMSession, "before_flush")
def _collect_auth_changes(session: ORMSession, _context: Any, _instances: Any) -> None:
    affected: set[uuid.UUID] = session.info.setdefault(_INFO_KEY, set())
    for obj in session.deleted:
        owner = _owner_id(obj)
        if owner is not None:
            affected.add(owner)
    for obj in session.dirty:
        names = _WATCHED.get(type(obj))
        if names is None:
            continue
        attrs = inspect(obj).attrs
        if any(attrs[name].history.has_changes() for name in names):
            owner = _owner_id(obj)
            if owner is not None:
                affected.add(owner)


@event.listens_for(ORMSession, "after_commit")
def _invalidate_after_commit(session: ORMSession) -> None:
    for user_id in session.info.pop(_INFO_KEY, ()):
        ai_auth_cache.invalidate_user(user_id)
