"""desktop device-code 流程改用 ExpiringKV（REDIS_ENABLED=false 時是記憶體）。"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.routes import desktop_client as routes
from app.core.config import settings as core_settings


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


@pytest.fixture(autouse=True)
def _memory_store(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(core_settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(
        routes, "_device_codes", routes.ExpiringKV("device_code_test", ttl_seconds=300)
    )


def _user():
    return SimpleNamespace(id=uuid.uuid4(), token_version=3)


def test_device_code_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.schemas import Token
    from app.services.user import tokens

    monkeypatch.setattr(
        tokens,
        "create_token_pair",
        lambda user: Token(
            access_token=f"access:{user.id}", refresh_token=f"refresh:{user.id}"
        ),
    )
    created = routes.create_device_code()
    assert created.expires_in == routes._DEVICE_CODE_TTL

    assert routes.poll_device_code(created.device_code).status == "pending"

    user = _user()
    assert routes.approve_device_code(
        routes.DeviceApproveRequest(device_code=created.device_code), user
    ) == {"status": "approved"}

    polled = routes.poll_device_code(created.device_code)
    assert polled.status == "approved"
    assert polled.access_token == f"access:{user.id}"
    assert polled.refresh_token == f"refresh:{user.id}"
    # 一次性：取走後 code 就失效
    with pytest.raises(HTTPException) as excinfo:
        routes.poll_device_code(created.device_code)
    assert excinfo.value.status_code == 404


def test_device_code_cannot_be_approved_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.schemas import Token
    from app.services.user import tokens

    monkeypatch.setattr(
        tokens,
        "create_token_pair",
        lambda _user: Token(access_token="access", refresh_token="refresh"),
    )
    created = routes.create_device_code()
    body = routes.DeviceApproveRequest(device_code=created.device_code)
    routes.approve_device_code(body, _user())

    with pytest.raises(HTTPException) as excinfo:
        routes.approve_device_code(body, _user())
    assert excinfo.value.status_code == 409


def test_device_code_cannot_be_approved_after_poll_takes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.schemas import Token
    from app.services.user import tokens

    monkeypatch.setattr(
        tokens,
        "create_token_pair",
        lambda _user: Token(access_token="access", refresh_token="refresh"),
    )
    created = routes.create_device_code()
    body = routes.DeviceApproveRequest(device_code=created.device_code)
    routes.approve_device_code(body, _user())
    assert routes.poll_device_code(created.device_code).status == "approved"

    # poll 已原子取走，較晚的核准不能把已用過的 code 寫回來
    with pytest.raises(HTTPException) as excinfo:
        routes.approve_device_code(body, _user())
    assert excinfo.value.status_code == 404


def test_device_code_pending_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(routes, "_DEVICE_CODE_MAX_PENDING", 2)
    routes.create_device_code()
    routes.create_device_code()

    with pytest.raises(HTTPException) as excinfo:
        routes.create_device_code()
    assert excinfo.value.status_code == 429


def _slow_token_pair(monkeypatch: pytest.MonkeyPatch) -> None:
    """在檢查與寫入之間留出時間：沒加鎖的版本兩個核准都會讀到 token=None。"""
    import time as time_module

    from app.schemas import Token
    from app.services.user import tokens

    def create(user):
        time_module.sleep(0.1)
        return Token(
            access_token=f"access:{user.id}", refresh_token=f"refresh:{user.id}"
        )

    monkeypatch.setattr(tokens, "create_token_pair", create)


def test_concurrent_approvals_only_one_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    _slow_token_pair(monkeypatch)
    created = routes.create_device_code()
    body = routes.DeviceApproveRequest(device_code=created.device_code)
    outcomes: list[int] = []

    def approve() -> None:
        try:
            routes.approve_device_code(body, _user())
            outcomes.append(200)
        except HTTPException as exc:
            outcomes.append(exc.status_code)

    threads = [threading.Thread(target=approve) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(outcomes) == [200, 409]


def test_concurrent_approve_and_deny_only_one_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    _slow_token_pair(monkeypatch)
    created = routes.create_device_code()
    body = routes.DeviceApproveRequest(device_code=created.device_code)
    outcomes: list[int] = []

    def approve() -> None:
        try:
            routes.approve_device_code(body, _user())
            outcomes.append(200)
        except HTTPException as exc:
            outcomes.append(exc.status_code)

    def deny() -> None:
        try:
            routes.deny_device_code(body, _user())
            outcomes.append(200)
        except HTTPException as exc:
            outcomes.append(exc.status_code)

    threads = [
        threading.Thread(target=approve),
        threading.Thread(target=deny),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert outcomes.count(200) == 1


class _FakeRedisForDeviceCodes:
    """模擬裝置碼流程用到的兩支 Lua：條件更新與只取已核准。"""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.fail_pop_approved = False
        self.fail_compare_and_set = False
        self.fail_get = False

    def get(self, key: str) -> str | None:
        if self.fail_get:
            raise ConnectionError("redis down")
        return self.data.get(key)

    def set(self, key: str, value: str, *, ex: int) -> None:
        self.data[key] = value
        self.ttls[key] = ex

    def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0

    def getdel(self, key: str) -> str | None:
        return self.data.pop(key, None)

    def eval(self, script: str, numkeys: int, *args: str):
        assert numkeys == 1
        if len(args) == 4:
            if self.fail_compare_and_set:
                raise ConnectionError("redis down")
            key, expected, new_value, ttl = args
            if self.data.get(key) != expected:
                return 0
            self.data[key] = new_value
            self.ttls[key] = int(ttl)
            return 1
        if len(args) == 1:
            if self.fail_pop_approved:
                raise ConnectionError("redis down")
            raw = self.data.get(args[0])
            if not raw:
                return 0
            import json

            parsed = json.loads(raw)
            if parsed.get("token") is None:
                return 0
            return self.data.pop(args[0])
        raise AssertionError(f"unexpected eval args: {args!r}")

    def scan_iter(self, *, match: str, count: int):
        prefix = match[:-1]
        yield from [key for key in self.data if key.startswith(prefix)]


def _redis_backed_store(monkeypatch: pytest.MonkeyPatch) -> _FakeRedisForDeviceCodes:
    from app.schemas import Token
    from app.services.user import tokens

    monkeypatch.setattr(core_settings, "REDIS_ENABLED", True)
    monkeypatch.setattr(
        tokens,
        "create_token_pair",
        lambda user: Token(
            access_token=f"access:{user.id}", refresh_token=f"refresh:{user.id}"
        ),
    )
    fake = _FakeRedisForDeviceCodes()
    kv = routes.ExpiringKV("device_code_test", ttl_seconds=300)
    monkeypatch.setattr(kv, "_redis", lambda: fake)
    monkeypatch.setattr(routes, "_device_codes", kv)
    return fake


def test_poll_with_redis_delivers_token_once(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _redis_backed_store(monkeypatch)
    created = routes.create_device_code()
    redis_key = f"kv:device_code_test:{created.device_code}"

    assert routes.poll_device_code(created.device_code).status == "pending"
    assert redis_key in fake.data  # 待核准的紀錄要保留

    user = _user()
    routes.approve_device_code(
        routes.DeviceApproveRequest(device_code=created.device_code), user
    )
    polled = routes.poll_device_code(created.device_code)
    assert polled.status == "approved"
    assert polled.access_token == f"access:{user.id}"
    assert polled.refresh_token == f"refresh:{user.id}"
    assert redis_key not in fake.data

    with pytest.raises(HTTPException) as excinfo:
        routes.poll_device_code(created.device_code)
    assert excinfo.value.status_code == 404


def test_poll_does_not_deliver_when_take_fails_then_delivers_once_after_recovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _redis_backed_store(monkeypatch)
    created = routes.create_device_code()
    redis_key = f"kv:device_code_test:{created.device_code}"
    user = _user()
    routes.approve_device_code(
        routes.DeviceApproveRequest(device_code=created.device_code), user
    )

    # 取走時 Redis 失敗：回 503 且不交付 token，紀錄仍留在 Redis
    fake.fail_pop_approved = True
    with pytest.raises(HTTPException) as excinfo:
        routes.poll_device_code(created.device_code)
    assert excinfo.value.status_code == 503
    assert redis_key in fake.data

    # Redis 恢復後才交付一次，之後就取不到
    fake.fail_pop_approved = False
    polled = routes.poll_device_code(created.device_code)
    assert polled.status == "approved"
    assert polled.access_token == f"access:{user.id}"
    assert redis_key not in fake.data
    with pytest.raises(HTTPException) as excinfo:
        routes.poll_device_code(created.device_code)
    assert excinfo.value.status_code == 404


def test_approve_returns_503_when_redis_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redis 可讀不可寫時核准要回 503，不可誤報已核准；恢復後仍可核准。"""
    fake = _redis_backed_store(monkeypatch)
    created = routes.create_device_code()
    redis_key = f"kv:device_code_test:{created.device_code}"
    body = routes.DeviceApproveRequest(device_code=created.device_code)

    fake.fail_compare_and_set = True
    with pytest.raises(HTTPException) as excinfo:
        routes.approve_device_code(body, _user())
    assert excinfo.value.status_code == 503
    assert json.loads(fake.data[redis_key])["token"] is None

    fake.fail_compare_and_set = False
    assert routes.approve_device_code(body, _user()) == {"status": "approved"}


def test_deny_returns_503_when_redis_write_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _redis_backed_store(monkeypatch)
    created = routes.create_device_code()
    body = routes.DeviceApproveRequest(device_code=created.device_code)

    fake.fail_compare_and_set = True
    with pytest.raises(HTTPException) as excinfo:
        routes.deny_device_code(body, _user())
    assert excinfo.value.status_code == 503

    fake.fail_compare_and_set = False
    assert routes.deny_device_code(body, _user()) == {"status": "denied"}


def test_poll_returns_503_when_redis_read_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """輪詢讀不到 Redis 時回 503，不可誤報找不到裝置碼。"""
    fake = _redis_backed_store(monkeypatch)
    created = routes.create_device_code()

    fake.fail_get = True
    with pytest.raises(HTTPException) as excinfo:
        routes.poll_device_code(created.device_code)
    assert excinfo.value.status_code == 503

    fake.fail_get = False
    assert routes.poll_device_code(created.device_code).status == "pending"
