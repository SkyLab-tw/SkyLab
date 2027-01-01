"""lifespan 迴圈的 leader 鎖：多 worker 部署時只讓一個行程跑治理任務。

``fastapi run --workers N`` 會起 N 個行程，每個都執行 lifespan 裡的排程器、
Web Push 推播與 WireGuard reconciler；TTL 通知、挖礦處置、告警、推播、
peer replay 這些任務沒有 DB 層的去重，會被重複執行 N 次。
這裡用 PostgreSQL transaction-level advisory lock：每輪 tick 開一條連線、在其
交易內用 ``pg_try_advisory_xact_lock`` 搶一次，搶到的跑完本輪任務後隨交易
結束釋放；行程死掉連線斷開時鎖也自動回收。

用 xact 版而不是 session 版，是因為連線經 PgBouncer transaction pooling：
session-level 鎖若沒被明確釋放，會殘留在回到池裡的 server 連線上被其他
客戶端繼承；xact 版在 rollback／commit 時必然釋放，沒有這個問題。
非 PostgreSQL（測試用 SQLite）一律視為 leader。

xact 鎖只活在本輪 tick 內，睡眠間隔沒有人持鎖：週期錯開的多副本每輪都
拿得到鎖，會各自跑一次。推播基準只在行程內，兩邊都推時使用者會收到
重複通知，所以只有推播迴圈另外加一把有期限的 Redis 租約（呼叫端以
``use_lease=True`` 選用）：搶到 DB 鎖的行程以行程 id 寫租約，期限要超過
「一個 tick 加上一個睡眠間隔」，離開 context 時不刪租約、下一輪進來再續
約；租約還沒到期時其他行程即使 DB 鎖空著也視為非 leader。正常關機時
``release_leader_lease`` 只刪自己持有的租約，行程死掉則等租約到期後才
輪到別人接手，接手的行程第一輪只建基準不推，所以換手最多漏一輪、不會
重複。Redis 停用（本機單行程開發）時推播只靠 DB 鎖；Redis 啟用卻連不上
時推播寧可這一輪不跑，也不放行重複執行。

主排程與 WireGuard reconciler 不用租約：它們只靠 DB 鎖，Redis 中斷時
仍要能跑——主排程的系統健康告警就是要發「Redis 連不上」，自動關機、TTL
與刪除佇列也不能因 Redis 中斷而停。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import text

from app.core.config import settings
from app.core.db import engine
from app.infrastructure.redis.sync_client import get_sync_redis

logger = logging.getLogger(__name__)

# 與 operations._VMID_ALLOCATION_LOCK_KEY 等其他 advisory lock 錯開。
# 每個 lifespan 迴圈各用一把鎖：主排程一輪可能跑十幾秒，不能讓 5 秒一輪的
# 推播或 WireGuard reconciler 排在它後面等。
SCHEDULER_LEADER_LOCK_KEY = 0x534B_5943_4C31  # "SKYCL1"
PUSH_NOTIFIER_LEADER_LOCK_KEY = 0x534B_5950_5348  # "SKYPSH"
WIREGUARD_RECONCILER_LEADER_LOCK_KEY = 0x534B_5957_4752  # "SKYWGR"

# Redis 租約只給推播迴圈用：期限要超過「一個 tick 加上一個睡眠間隔」
# （推播間隔 10 秒），否則租約在睡眠期間到期，錯開週期的其他行程又會
# 接手。主排程與 WireGuard reconciler 不用租約，見模組說明。
_LEASE_TTL_SECONDS = {
    PUSH_NOTIFIER_LEADER_LOCK_KEY: 45,
}
_DEFAULT_LEASE_TTL_SECONDS = 90

# 每個行程一份：租約值就是它，續約只能由持有者做，別人寫不進來。
_PROCESS_ID = uuid.uuid4().hex

# 原子地搶租約或續約：已是別的行程持有就回 0，否則寫入並設定期限回 1。
_LEASE_ACQUIRE_SCRIPT = """
local current = redis.call('GET', KEYS[1])
if current and current ~= ARGV[1] then
    return 0
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
return 1
"""


def _try_acquire_lease(key: int) -> bool | None:
    """搶或續 Redis 租約：True 已持有、False 別的行程持有、None Redis 未啟用。

    Redis 啟用卻連不上（或套件沒裝）時拋例外：寧可這一輪不跑，也不放行
    讓多副本各自執行。Redis 未啟用是本機單行程開發的刻意設定，這裡回 None
    交給 DB 鎖決定。
    """
    if not settings.REDIS_ENABLED:
        return None
    client = get_sync_redis()
    if client is None:
        logger.error(
            "Redis leader lease unavailable: REDIS_ENABLED is on but no sync "
            "client is available"
        )
        raise RuntimeError("Redis leader lease unavailable")
    try:
        result = client.eval(
            _LEASE_ACQUIRE_SCRIPT,
            1,
            f"skylab:leader:{key}",
            _PROCESS_ID,
            str(_LEASE_TTL_SECONDS.get(key, _DEFAULT_LEASE_TTL_SECONDS)),
        )
    except Exception:
        logger.exception("Redis leader lease check failed")
        raise
    return bool(result)


# 只刪本行程寫入的租約：值不是本行程的 id 時一律不動，關機的舊行程
# 不會把新接手的行程租約刪掉。
_LEASE_RELEASE_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def release_leader_lease(key: int) -> None:
    """正常關機時釋放本行程持有的 Redis 租約，讓其他副本不必等期限到期。

    Redis 未啟用時沒有租約可釋放；已啟用卻拿不到 client 或指令失敗時
    只記 ERROR，不讓關機流程被卡住，期限到期後租約仍會自動回收。
    """
    if not settings.REDIS_ENABLED:
        return
    client = get_sync_redis()
    if client is None:
        logger.error(
            "Redis leader lease release unavailable: REDIS_ENABLED is on but "
            "no sync client is available"
        )
        return
    try:
        client.eval(
            _LEASE_RELEASE_SCRIPT,
            1,
            f"skylab:leader:{key}",
            _PROCESS_ID,
        )
    except Exception:
        logger.exception("Failed to release Redis leader lease for key %s", key)


@contextmanager
def scheduler_leader_lock(
    key: int = SCHEDULER_LEADER_LOCK_KEY,
    *,
    use_lease: bool = False,
) -> Iterator[bool]:
    """本輪 tick 是否取得 ``key`` 對應的 leader 鎖；離開 context 釋放 DB 鎖。

    ``use_lease=True`` 時（只有推播迴圈）另外搶一把有期限的 Redis 租約：
    租約不在離開時刪除（見模組說明），留在期限內遮住睡眠間隔，下一輪
    進來再續約；只有行程真的停掉、租約到期或正常關機釋放後別人才能接手。
    預設不用租約：主排程與 WireGuard reconciler 只靠 DB 鎖，Redis 中斷
    時仍要能跑。
    """
    if engine.dialect.name != "postgresql":
        yield True
        return

    # SQLAlchemy 2 在第一次 execute 時自動開交易，離開 context 才 rollback；
    # 鎖就跟著這個交易活到 context 結束。
    with engine.connect() as connection:
        acquired = bool(
            connection.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": key},
            ).scalar()
        )
        try:
            if acquired and use_lease and _try_acquire_lease(key) is False:
                # DB 鎖空著（上一輪 tick 結束、還在睡眠），但租約還在別的
                # 行程手上：這一輪不跑，等租約到期或持有者續約後再說。
                acquired = False
            yield acquired
        finally:
            try:
                connection.rollback()
            except Exception:
                # 連線關閉時交易結束，xact-level advisory lock 一樣會釋放
                logger.warning(
                    "Failed to release scheduler leader lock", exc_info=True
                )
