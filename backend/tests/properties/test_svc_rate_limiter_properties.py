"""限流（rate_limiter）在 Python 這一側的不變量：Redis 不可用時的放行政策、回傳資訊的範圍、
與 Lua 腳本之間的參數約定。

視窗計數本身在 Redis 的 Lua 腳本裡跑，這裡不模擬 Redis；``redis`` 參數只傳 ``None``
或一個記錄參數、回固定結果的替身，不連任何服務。
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.exceptions import AppError
from app.infrastructure.redis import rate_limiter as rl

# 整個檔案共用一個事件迴圈。每個例子各自 asyncio.run 的話，Windows 每開一個迴圈要建
# 一對 loopback socket，例子一多（HYPOTHESIS_PROFILE=skylab-thorough）會把本機的
# 連接埠用完，整個檔案卡住不動。
_LOOP = asyncio.new_event_loop()


def _run(awaitable: Any) -> Any:
    return _LOOP.run_until_complete(awaitable)


@pytest.fixture(scope="module", autouse=True)
def _close_shared_loop() -> Any:
    yield
    _LOOP.close()

# 修過的 commit 明確列進 fail-closed 的 scope（登入、密碼、註冊、AI 配額）
_DOCUMENTED_FAIL_CLOSED = (
    "ai-proxy", "login", "login-ldap", "pwd-recovery", "pwd-reset",  # dd436ce3
    "ai-api-request", "ai-api-rotate", "signup",  # b90d0c36
    "ai-proxy-models",  # 6d4b7649／d02b904b
    "password-change", "totp-disable",  # L-478：改密碼與停用 2FA 沒有第二道防線
)

scopes = st.one_of(
    st.sampled_from(sorted(rl.FAIL_CLOSED_SCOPES)),
    st.sampled_from(["", "vm-action", "feedback", "push", "Login", "login "]),
    st.text(max_size=12),
)
keys = st.text(min_size=1, max_size=20)
windows = st.integers(min_value=1, max_value=86_400)
limits = st.integers(min_value=1, max_value=10_000)


class _RecordingRedis:
    """只實作 ``eval``：記下參數，回固定結果或拋例外。"""

    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[Any, ...]] = []

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        self.calls.append((script, numkeys, *args))
        if self.error is not None:
            raise self.error
        return self.result


def _outcome(call: Any) -> tuple[str, Any]:
    """把一次呼叫的結果整理成可比較的形式：(放行／503／其他例外, 細節)。"""
    try:
        allowed, info = _run(call())
    except AppError as exc:
        return "error", exc.status_code
    return "allowed" if allowed else "denied", {
        key: value for key, value in info.items()
        if key not in {"reset_at", "disabled", "error"}
    }


@given(scope=scopes, fatal=st.booleans())
def test_missing_redis_refuses_exactly_the_fail_closed_scopes(scope: str, fatal: bool) -> None:
    """Redis 不可用時：local 一律放行；非 local 只有 fail-closed 的 scope 回 503，其餘放行。

    Regression: dd436ce3 之前登入、密碼重設、AI 配額在 Redis 斷線時直接放行，
    等於暴力破解與用量完全不設防。
    """
    with patch.object(rl, "redis_failures_are_fatal", return_value=fatal):
        if fatal and scope in rl.FAIL_CLOSED_SCOPES:
            with pytest.raises(AppError) as caught:
                rl._require_redis_or_fail_closed(scope)
            assert caught.value.status_code == 503
        else:
            rl._require_redis_or_fail_closed(scope)


@given(scope=st.sampled_from(_DOCUMENTED_FAIL_CLOSED))
def test_authentication_and_quota_scopes_stay_fail_closed(scope: str) -> None:
    """修正時明確列入的認證與配額 scope 都還在 fail-closed 名單裡。

    Regression: b90d0c36 補上 ai-api-request／ai-api-rotate／signup；6d4b7649 補上
    ai-proxy-models。
    """
    assert scope in rl.FAIL_CLOSED_SCOPES


@given(
    scope=scopes,
    fatal=st.booleans(),
    key=keys,
    limit=limits,
    window=windows,
    weighted=st.booleans(),
    cost=st.integers(min_value=1, max_value=1000),
)
def test_redis_failing_mid_call_follows_the_same_policy_as_no_redis(
    scope: str, fatal: bool, key: str, limit: int, window: int, weighted: bool, cost: int
) -> None:
    """Redis 在呼叫途中拋錯，與一開始就沒有 Redis 套同一套政策（同樣放行或同樣 503）。

    Regression: dd436ce3「連線中途壞掉跟一開始就沒有 Redis 是同一件事，套同一套政策」；
    之前例外路徑一律放行，fail-closed 的 scope 只要 Redis 半途斷線就被繞過。
    """

    def call(redis: Any) -> Any:
        if weighted:
            return lambda: rl.check_weighted_rate_limit_by_key(
                redis, key=key, budget=limit, cost=cost, window_seconds=window, scope=scope
            )
        return lambda: rl.check_rate_limit_by_key(
            redis, key=key, limit=limit, window_seconds=window, scope=scope
        )

    with patch.object(rl, "redis_failures_are_fatal", return_value=fatal):
        missing = _outcome(call(None))
        broken = _outcome(call(_RecordingRedis(error=ConnectionError("boom"))))
    assert missing == broken
    if missing[0] == "allowed":
        assert missing[1]["remaining"] == limit
        assert missing[1]["current"] == 0


@given(
    key=keys,
    limit=limits,
    window=windows,
    allowed_flag=st.sampled_from([0, 1]),
    current=st.integers(min_value=0, max_value=20_000),
)
def test_sliding_window_result_is_reported_within_bounds(
    key: str, limit: int, window: int, allowed_flag: int, current: int
) -> None:
    """回傳的 remaining 永遠在 0 到 limit 之間，放行與否只看腳本回的旗標；
    傳給 Lua 的 key 有 ``rate_limit:`` 前綴、視窗起點是現在往前 window 秒、TTL 是兩倍視窗。"""
    redis = _RecordingRedis(result=[allowed_flag, current])
    before = datetime.now(UTC)
    allowed, info = _run(
        rl.check_rate_limit_by_key(redis, key=key, limit=limit, window_seconds=window)
    )
    after = datetime.now(UTC)
    assert allowed is (allowed_flag == 1)
    assert 0 <= info["remaining"] <= limit
    assert info["remaining"] == max(0, limit - current)
    assert before.timestamp() + window - 1 <= info["reset_at"].timestamp() <= after.timestamp() + window + 1
    (_script, numkeys, redis_key, now_ms, window_start_ms, sent_limit, ttl, member) = redis.calls[0]
    assert (numkeys, redis_key, sent_limit, ttl) == (1, f"rate_limit:{key}", limit, window * 2)
    assert now_ms - window_start_ms == window * 1000
    # 成員要帶時間戳加隨機尾碼，同一毫秒的兩次請求才不會互相覆蓋
    assert re.fullmatch(rf"{now_ms}:[0-9a-f]{{32}}", member)


@given(
    key=keys,
    budget=limits,
    cost=st.integers(min_value=1, max_value=100_000),
    window=windows,
    allowed_flag=st.sampled_from([0, 1]),
    total=st.integers(min_value=0, max_value=200_000),
)
def test_weighted_member_encodes_its_cost_for_the_lua_script(
    key: str, budget: int, cost: int, window: int, allowed_flag: int, total: int
) -> None:
    """加權視窗的成員字串以「扣點:」開頭，Lua 的 ``cost_of`` 才解析得回同一個扣點；
    總和另存在 ``<key>:sum``，回傳的 remaining 不會是負數。"""
    redis = _RecordingRedis(result=[allowed_flag, total])
    allowed, info = _run(
        rl.check_weighted_rate_limit_by_key(
            redis, key=key, budget=budget, cost=cost, window_seconds=window
        )
    )
    assert allowed is (allowed_flag == 1)
    assert info["remaining"] == max(0, budget - total)
    (_script, numkeys, redis_key, sum_key, now_ms, start_ms, sent_budget, sent_cost, ttl, member) = redis.calls[0]
    assert (numkeys, redis_key, sum_key) == (2, f"rate_limit:{key}", f"rate_limit:{key}:sum")
    assert (sent_budget, sent_cost, ttl) == (budget, cost, window * 2)
    assert now_ms - start_ms == window * 1000
    # 與 Lua 的 string.match(m, '^(%d+):') 相同的解析
    parsed = re.match(r"^(\d+):", member)
    assert parsed is not None and int(parsed.group(1)) == cost


@given(key=keys, window=windows, total=st.integers(min_value=0, max_value=10**9))
def test_weighted_peek_never_charges(key: str, window: int, total: int) -> None:
    """查剩餘點數時送給腳本的扣點是 0，腳本不會寫入任何成員。"""
    redis = _RecordingRedis(result=[0, total])
    assert _run(rl.peek_weighted_rate_limit_by_key(redis, key=key, window_seconds=window)) == total
    (_script, _numkeys, _key, _sum, _now, _start, budget, cost, _ttl, member) = redis.calls[0]
    assert (budget, cost, member) == (0, 0, "")


@given(user_id=st.text(max_size=40))
def test_points_window_key_is_separate_from_the_legacy_count_window(user_id: str) -> None:
    """扣點視窗的 key 與舊的次數視窗（``ai-quota:user:``）永遠不同，新舊計數互不干擾。"""
    key = rl.ai_points_rate_limit_key(user_id)
    assert key.startswith("ai-quota:pts:")
    assert key != f"ai-quota:user:{user_id}"
