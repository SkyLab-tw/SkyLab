"""ExpiringKV：Redis 為主、記憶體備援的短期暫存。"""

from __future__ import annotations

import json
import threading
import time

import pytest

from app.core.config import settings as core_settings
from app.infrastructure.redis import sync_kv


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


class _FakeRedis:
    def __init__(self, *, fail: bool = False) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail = fail

    def _check(self) -> None:
        if self.fail:
            raise ConnectionError("redis down")

    def get(self, key: str) -> str | None:
        self._check()
        return self.data.get(key)

    def set(self, key: str, value: str, *, ex: int) -> None:
        self._check()
        self.data[key] = value
        self.ttls[key] = ex

    def delete(self, key: str) -> int:
        self._check()
        return 1 if self.data.pop(key, None) is not None else 0

    def getdel(self, key: str) -> str | None:
        self._check()
        return self.data.pop(key, None)

    def eval(self, script: str, numkeys: int, *args: str):
        """模擬 sync_kv 用的兩支 Lua：條件更新與只取已核准。"""
        self._check()
        assert numkeys == 1
        if len(args) == 4:
            key, expected, new_value, ttl = args
            if self.data.get(key) != expected:
                return 0
            self.data[key] = new_value
            self.ttls[key] = int(ttl)
            return 1
        if len(args) == 1:
            raw = self.data.get(args[0])
            if not raw:
                return 0
            try:
                parsed = json.loads(raw)
            except ValueError:
                return 0
            if parsed.get("token") is None:
                return 0
            return self.data.pop(args[0])
        raise AssertionError(f"unexpected eval args: {args!r}")

    def scan_iter(self, *, match: str, count: int):
        self._check()
        prefix = match[:-1]
        yield from [k for k in self.data if k.startswith(prefix)]


class _WriteBackRaceRedis(_FakeRedis):
    """第一次成功寫入時先執行一次回呼，模擬寫回期間記憶體被更新。"""

    def __init__(self, *, fail: bool = False) -> None:
        super().__init__(fail=fail)
        self.on_first_set = None

    def set(self, key: str, value: str, *, ex: int) -> None:
        if self.on_first_set is not None:
            callback = self.on_first_set
            self.on_first_set = None
            callback()
        super().set(key, value, ex=ex)


class _BlockingFirstSetRedis(_FakeRedis):
    """啟用後第一次 set 停住，模擬寫回送出前核准方插隊。"""

    def __init__(self, *, fail: bool = False) -> None:
        super().__init__(fail=fail)
        self.block_next_set = False
        self.first_set_entered = threading.Event()
        self.release_first_set = threading.Event()
        self._block_guard = threading.Lock()
        self._blocked = False

    def set(self, key: str, value: str, *, ex: int) -> None:
        should_block = False
        with self._block_guard:
            if self.block_next_set and not self._blocked:
                self._blocked = True
                should_block = True
        if should_block:
            self.first_set_entered.set()
            self.release_first_set.wait(timeout=10)
        super().set(key, value, ex=ex)


class _WriteBackLockTracker:
    """記錄寫回鎖的取得嘗試，讓測試等到第二個執行緒已開始等鎖、
    再放行卡住的寫回，不用 sleep 猜時間。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._guard = threading.Lock()
        self._attempts = 0
        self.second_attempt = threading.Event()

    def __enter__(self) -> _WriteBackLockTracker:
        with self._guard:
            self._attempts += 1
            if self._attempts >= 2:
                self.second_attempt.set()
        self._lock.acquire()
        return self

    def __exit__(self, *exc_info: object) -> bool:
        self._lock.release()
        return False


def _run_operation_during_blocked_write_back(
    kv: sync_kv.ExpiringKV, fake: _BlockingFirstSetRedis, key: str, operation: object
):
    """在寫回卡住時執行 operation，確認操作是否等寫回結束。

    kv 需先已把值寫進記憶體備援（Redis 失敗時），呼叫後寫回會卡在
    第一次 set；操作執行緒開始取得寫回鎖後才放行寫回，兩個執行緒
    都結束後回傳操作結果。
    """
    tracker = _WriteBackLockTracker()
    kv._write_back_lock = tracker  # type: ignore[assignment]
    fake.fail = False
    fake.block_next_set = True

    results: dict[str, object] = {}
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            results["writer"] = kv.get(key)
        except BaseException as exc:  # noqa: BLE001 - 收集到主執行緒再斷言
            errors.append(exc)

    def worker() -> None:
        try:
            results["worker"] = operation()  # type: ignore[operator]
        except BaseException as exc:  # noqa: BLE001 - 收集到主執行緒再斷言
            errors.append(exc)

    writer_thread = threading.Thread(target=writer, daemon=True)
    writer_thread.start()
    assert fake.first_set_entered.wait(timeout=5)
    worker_thread = threading.Thread(target=worker, daemon=True)
    worker_thread.start()
    tracker.second_attempt.wait(timeout=5)
    fake.release_first_set.set()
    writer_thread.join(timeout=5)
    worker_thread.join(timeout=5)

    assert not writer_thread.is_alive()
    assert not worker_thread.is_alive()
    assert errors == []
    return results["worker"]


def test_pop_during_write_back_does_not_resurrect_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """寫回進行中取走一次性碼時，舊值不可在取走後又被寫回寫進 Redis。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _BlockingFirstSetRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": "abc"})  # 只落到記憶體

    result = _run_operation_during_blocked_write_back(
        kv, fake, "code1", lambda: kv.pop("code1")
    )

    assert result == {"token": "abc"}
    assert fake.data == {}
    assert kv.pop("code1") is None


def test_delete_during_write_back_does_not_resurrect_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """寫回進行中刪除時，舊值不可在刪除後又被寫回寫進 Redis。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _BlockingFirstSetRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": "abc"})  # 只落到記憶體

    result = _run_operation_during_blocked_write_back(
        kv, fake, "code1", lambda: kv.delete("code1")
    )

    assert result is True
    assert fake.data == {}
    assert kv.get("code1") is None


def test_pop_approved_during_write_back_takes_value_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """寫回進行中取走已核准紀錄時，不可讓舊值寫回後又能取第二次。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _BlockingFirstSetRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": "abc"})  # 只落到記憶體

    result = _run_operation_during_blocked_write_back(
        kv, fake, "code1", lambda: kv.pop_approved("code1")
    )

    assert result == {"token": "abc"}
    assert fake.data == {}
    assert kv.pop_approved("code1") is None


def test_set_during_write_back_is_not_overwritten_by_old_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """寫回進行中寫入新值時，寫回的舊值不可蓋掉新值。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _BlockingFirstSetRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": None})  # 只落到記憶體

    _run_operation_during_blocked_write_back(
        kv, fake, "code1", lambda: kv.set("code1", {"token": "abc"})
    )

    assert json.loads(fake.data["kv:device:code1"]) == {"token": "abc"}
    assert kv.get("code1") == {"token": "abc"}


def test_compare_and_set_during_write_back_uses_written_back_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """寫回進行中條件更新時，寫回完成後應以 Redis 裡寫回的值比對。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _BlockingFirstSetRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    old_value = {"token": None, "created_at": 1.0}
    approved_value = {"token": "abc", "created_at": 1.0}
    kv.set("code1", old_value)  # 只落到記憶體

    result = _run_operation_during_blocked_write_back(
        kv,
        fake,
        "code1",
        lambda: kv.compare_and_set("code1", old_value, approved_value),
    )

    assert result is True
    assert json.loads(fake.data["kv:device:code1"]) == approved_value
    assert kv.get("code1") == approved_value


def test_memory_backend_when_redis_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", False)
    kv = sync_kv.ExpiringKV("t", ttl_seconds=60)

    kv.set("a", {"x": 1})
    assert kv.get("a") == {"x": 1}
    assert kv.count() == 1
    kv.delete("a")
    assert kv.get("a") is None
    assert kv.count() == 0


def test_memory_backend_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", False)
    clock = [1000.0]
    monkeypatch.setattr(sync_kv.time, "monotonic", lambda: clock[0])
    kv = sync_kv.ExpiringKV("t", ttl_seconds=10)

    kv.set("a", {"x": 1})
    clock[0] += 5
    assert kv.get("a") == {"x": 1}
    clock[0] += 6
    assert kv.get("a") is None


def test_redis_backend_namespaces_keys_and_sets_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)

    kv.set("code1", {"token": None}, ttl_seconds=42)

    assert json.loads(fake.data["kv:device:code1"]) == {"token": None}
    assert fake.ttls["kv:device:code1"] == 42
    assert kv.get("code1") == {"token": None}
    assert kv.count() == 1
    kv.delete("code1")
    assert fake.data == {}


def test_redis_failure_falls_back_to_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)

    kv.set("code1", {"token": None})

    assert kv.get("code1") == {"token": None}
    assert kv.count() == 1


def test_redis_miss_falls_through_to_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    """Redis 短暫故障時寫進記憶體的 key，Redis 恢復後仍要讀得到。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": None})  # 落到記憶體

    fake.fail = False  # Redis 恢復，但那個 key 不在 Redis 裡
    assert kv.get("code1") == {"token": None}


def test_redis_delete_failure_still_clears_memory(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = _FakeRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": None})  # 落到記憶體

    kv.delete("code1")

    assert "Redis KV delete failed" in caplog.text
    fake.fail = False
    assert kv.get("code1") is None


def test_redis_count_stops_at_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    for i in range(5):
        kv.set(f"code{i}", {"i": i})

    assert kv.count(limit=3) == 3
    assert kv.count() == 5


def test_redis_method_uses_shared_sync_client(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeRedis()
    monkeypatch.setattr(sync_kv, "get_sync_redis", lambda: fake)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)

    kv.set("a", {"v": 1})

    assert "kv:device:a" in fake.data


def test_pending_memory_value_wins_over_stale_redis_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """更新既有 key 時寫入失敗落到記憶體，Redis 裡留著舊值時讀取仍要回
    較新的備援值，並在 Redis 恢復後把新值寫回。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)

    kv.set("code1", {"token": None})  # 建立：Redis 存舊值
    fake.fail = True
    kv.set("code1", {"token": "abc"})  # 核准：寫入失敗，只落到記憶體

    fake.fail = False  # Redis 恢復，但裡面還是舊值
    assert kv.get("code1") == {"token": "abc"}
    # 讀取時已把較新值寫回 Redis
    assert json.loads(fake.data["kv:device:code1"]) == {"token": "abc"}


def test_successful_set_clears_memory_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """寫入成功後記憶體備援要清掉，否則 Redis 之後讀不到時會回傳過期備援。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)

    kv.set("code1", {"token": None})  # 落到記憶體
    fake.fail = False
    kv.set("code1", {"token": "abc"})  # 寫進 Redis

    fake.data.clear()  # 模擬 Redis 端的 key 遺失
    assert kv.get("code1") is None


def test_delete_reports_redis_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Redis 刪不掉時 delete 要回報失敗，且 key 仍留在 Redis。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)

    kv.set("code1", {"token": "abc"})
    fake.fail = True
    assert kv.delete("code1") is False
    assert "kv:device:code1" in fake.data

    fake.fail = False
    assert kv.delete("code1") is True
    assert "kv:device:code1" not in fake.data


def test_pop_takes_value_once_from_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    """一次性取用：pop 用 GETDEL 原子取走，第二次取不到。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)

    kv.set("code1", {"token": "abc"})
    assert kv.pop("code1") == {"token": "abc"}
    assert "kv:device:code1" not in fake.data
    assert kv.pop("code1") is None


def test_pop_memory_fallback_when_redis_down(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)

    kv.set("code1", {"token": "abc"})  # 落到記憶體
    assert kv.pop("code1") == {"token": "abc"}
    assert kv.pop("code1") is None


def test_compare_and_set_memory_only_when_expected_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", False)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    kv.set("code1", {"token": None, "created_at": 1.0})

    assert kv.compare_and_set(
        "code1", {"token": None, "created_at": 1.0}, {"token": "abc", "created_at": 1.0}
    )
    assert kv.get("code1") == {"token": "abc", "created_at": 1.0}
    # 舊的預期值再寫一次要失敗，不能覆寫已核准的結果
    assert not kv.compare_and_set(
        "code1",
        {"token": None, "created_at": 1.0},
        {"token": "other", "created_at": 1.0},
    )
    assert kv.get("code1")["token"] == "abc"
    assert not kv.compare_and_set("missing", {"token": None}, {"token": "abc"})


def test_compare_and_set_redis_only_when_expected_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": None, "created_at": 1.0})

    assert kv.compare_and_set(
        "code1", {"token": None, "created_at": 1.0}, {"token": "abc", "created_at": 1.0}
    )
    assert not kv.compare_and_set(
        "code1",
        {"token": None, "created_at": 1.0},
        {"token": "other", "created_at": 1.0},
    )
    assert json.loads(fake.data["kv:device:code1"])["token"] == "abc"


def test_pop_approved_keeps_pending_and_takes_approved_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", False)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    kv.set("pending", {"token": None})
    kv.set("approved", {"token": "abc", "refresh_token": "refresh"})

    assert kv.pop_approved("pending") is None
    assert kv.get("pending") == {"token": None}  # 待核准保留，桌面端可繼續輪詢
    assert kv.pop_approved("approved") == {
        "token": "abc",
        "refresh_token": "refresh",
    }
    assert kv.pop_approved("approved") is None
    assert kv.get("approved") is None


def test_pop_approved_redis_keeps_pending_and_takes_approved_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("pending", {"token": None})
    kv.set("approved", {"token": "abc"})

    assert kv.pop_approved("pending") is None
    assert "kv:device:pending" in fake.data
    assert kv.pop_approved("approved") == {"token": "abc"}
    assert "kv:device:approved" not in fake.data
    assert kv.pop_approved("approved") is None


def test_get_raises_unavailable_when_redis_read_fails_without_local_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 讀不到且本機沒有備援時，不可把讀取失敗當成 key 不存在。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": "abc"})

    fake.fail = True
    with pytest.raises(sync_kv.SyncKVUnavailableError):
        kv.get("code1")

    fake.fail = False
    assert kv.get("code1") == {"token": "abc"}


def test_compare_and_set_raises_unavailable_when_redis_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 可讀不可寫時，條件更新失敗不可當成比對失敗，也不留記憶體假成功。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": None, "created_at": 1.0})

    fake.fail = True
    with pytest.raises(sync_kv.SyncKVUnavailableError):
        kv.compare_and_set(
            "code1",
            {"token": None, "created_at": 1.0},
            {"token": "abc", "created_at": 1.0},
        )
    assert json.loads(fake.data["kv:device:code1"]) == {
        "token": None,
        "created_at": 1.0,
    }

    fake.fail = False
    assert kv.compare_and_set(
        "code1",
        {"token": None, "created_at": 1.0},
        {"token": "abc", "created_at": 1.0},
    )


def test_pop_approved_raises_unavailable_when_redis_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """取走已核准失敗時紀錄仍在，呼叫端要能區分這不是已取走或不存在。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _FakeRedis()
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": "abc"})

    fake.fail = True
    with pytest.raises(sync_kv.SyncKVUnavailableError):
        kv.pop_approved("code1")
    assert "kv:device:code1" in fake.data

    fake.fail = False
    assert kv.pop_approved("code1") == {"token": "abc"}
    assert kv.pop_approved("code1") is None


def test_write_back_keeps_newer_memory_value_updated_during_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """寫回期間記憶體被核准更新時，舊值寫進 Redis 也不可清掉較新的備援。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _WriteBackRaceRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    kv.set("code1", {"token": None, "created_at": 1.0})  # 只落到記憶體

    fake.fail = False
    fake.on_first_set = lambda: kv._memory_compare_and_set(
        "code1",
        {"token": None, "created_at": 1.0},
        {"token": "abc", "created_at": 1.0},
        300,
    )
    # 第一次讀取回傳讀到的舊值，但寫回不可把核准覆蓋掉
    assert kv.get("code1") == {"token": None, "created_at": 1.0}
    assert kv.get("code1") == {"token": "abc", "created_at": 1.0}
    assert json.loads(fake.data["kv:device:code1"]) == {
        "token": "abc",
        "created_at": 1.0,
    }


def test_write_back_does_not_overwrite_concurrent_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """寫回送出前核准方讀取並條件更新時，寫回不可把核准覆蓋回待核准。"""
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    fake = _BlockingFirstSetRedis(fail=True)
    kv = sync_kv.ExpiringKV("device", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    old_value = {"token": None, "created_at": 1.0}
    approved_value = {"token": "abc", "created_at": 1.0}
    kv.set("code1", old_value)  # 只落到記憶體

    fake.fail = False
    fake.block_next_set = True

    results: dict[str, object] = {}
    errors: list[BaseException] = []

    def poller() -> None:
        try:
            results["poller"] = kv.get("code1")
        except BaseException as exc:  # noqa: BLE001 - 收集到主執行緒再斷言
            errors.append(exc)

    def approver() -> None:
        try:
            results["approver_get"] = kv.get("code1")
            results["approved"] = kv.compare_and_set("code1", old_value, approved_value)
        except BaseException as exc:  # noqa: BLE001 - 收集到主執行緒再斷言
            errors.append(exc)

    first = threading.Thread(target=poller, daemon=True)
    first.start()
    assert fake.first_set_entered.wait(timeout=5)
    second = threading.Thread(target=approver, daemon=True)
    second.start()
    # 讓核准方先走到寫回或條件更新，再放行第一次寫回
    time.sleep(0.3)
    fake.release_first_set.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert results["poller"] == old_value
    assert results["approver_get"] == old_value
    assert results["approved"] is True
    assert kv.get("code1") == approved_value
    assert json.loads(fake.data["kv:device:code1"]) == approved_value
