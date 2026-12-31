"""2026-09 安全審查修復的回歸測試（純單元，不需 DB / Redis / PVE）。

涵蓋：
- refresh token 輪替（同一 refresh token 超過寬限期後不可重複兌換）
- 密碼重設 token 綁定 token_version（一封信只能成功重設一次）
- GPU hostpci 的 mdev 規格白名單（不可夾帶額外 hostpci 選項）
- PortSpec.protocol 正規化與白名單
- 反向代理 / NAT 目標 IP 的白名單檢查
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from pydantic import ValidationError

import app.infrastructure.redis as redis_module
from app.core import security
from app.core.config import settings
from app.exceptions import AuthenticationError, BadRequestError, ProxmoxError
from app.infrastructure.redis.token_blacklist import mark_refresh_token_used
from app.models import User
from app.repositories import user as user_repo
from app.schemas import UserUpdate
from app.schemas.firewall import PortSpec
from app.services.network.publish_target_policy import validate_publish_target_ip
from app.services.proxmox import gpu_service, provisioning_service
from app.services.resource import quota_service
from app.services.user import auth_service
from app.services.vm import spec_change_service
from app.utils.token import (
    decode_password_reset_token,
    generate_password_reset_token,
)

_USER_ID = uuid.uuid4()


class _FakeRedis:
    """只支援本測試用到的 set(nx/ex) / get / exists。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.expiries: dict[str, int | None] = {}

    async def set(
        self, key: str, value: str, *, ex: int | None = None, nx: bool = False
    ) -> bool | None:
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.expiries[key] = ex
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def exists(self, key: str) -> int:
        return int(key in self.store)


# ---------------------------------------------------------------------------
# refresh token rotation
# ---------------------------------------------------------------------------


async def test_mark_refresh_token_used_allows_first_use_and_grace_window() -> None:
    redis = _FakeRedis()
    exp = int(time.time()) + 3600

    assert await mark_refresh_token_used(redis, "jti-1", exp) is True
    # 寬限期內（多分頁競態）仍允許
    assert await mark_refresh_token_used(redis, "jti-1", exp) is True


async def test_mark_refresh_token_used_sets_expiry_bounded_by_token_expiry() -> None:
    redis = _FakeRedis()
    exp = int(time.time()) + 3600
    before = int(time.time())

    assert await mark_refresh_token_used(redis, "jti-ttl", exp) is True

    after = int(time.time())
    expiry = redis.expiries["refresh_used:jti-ttl"]
    assert expiry is not None
    assert exp - after <= expiry <= exp - before


async def test_mark_refresh_token_used_rejects_stale_reuse() -> None:
    redis = _FakeRedis()
    exp = int(time.time()) + 3600
    redis.store["refresh_used:jti-2"] = str(int(time.time()) - 600)

    assert await mark_refresh_token_used(redis, "jti-2", exp) is False


async def test_mark_refresh_token_used_fails_open_without_redis() -> None:
    assert await mark_refresh_token_used(None, "jti-3", int(time.time()) + 60) is True


def _make_refresh_token(*, jti: str) -> str:
    payload: dict[str, Any] = {
        "exp": datetime.now(timezone.utc) + timedelta(days=1),
        "sub": str(_USER_ID),
        "type": "refresh",
        "ver": 0,
        "jti": jti,
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=security.ALGORITHM)


class _FakeSession:
    def __init__(self, user: Any) -> None:
        self._user = user
        self.executed: list[Any] = []
        self.commits = 0

    def get(self, model: Any, key: Any) -> Any:
        return self._user

    def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> Any:
        self.executed.append(stmt)
        return SimpleNamespace(rowcount=1)

    def commit(self) -> None:
        self.commits += 1

    @property
    def no_autoflush(self):
        return contextmanager(_noop_context)()


async def test_refresh_access_token_rejects_rotated_refresh_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_redis = _FakeRedis()
    fake_redis.store["refresh_used:old-jti"] = str(int(time.time()) - 600)

    async def fake_get_redis() -> _FakeRedis:
        return fake_redis

    monkeypatch.setattr(redis_module, "get_redis", fake_get_redis)
    audit_calls: list[dict[str, Any]] = []

    def _capture_audit_log(*, session: Any, user_id: Any, action: Any, details: str) -> None:
        audit_calls.append(
            {"session": session, "user_id": user_id, "action": action, "details": details}
        )

    monkeypatch.setattr(auth_service.audit_service, "log_action", _capture_audit_log)
    session = _FakeSession(
        SimpleNamespace(
            id=_USER_ID,
            email="user@example.com",
            token_version=0,
            is_active=True,
        )
    )

    with pytest.raises(AuthenticationError):
        await auth_service.refresh_access_token(
            session=session, refresh_token=_make_refresh_token(jti="old-jti")
        )

    # 偵測到重用不只拒絕這一次：要把使用者的 token_version +1（作廢整條鏈），
    # 並在同一筆交易刪掉推播訂閱。
    assert session.commits == 1
    assert len(session.executed) == 2
    assert "token_version" in str(session.executed[0]).lower()
    assert "push_subscriptions" in str(session.executed[1]).lower()
    # 作廢之後還要把重用記進稽核日誌，寫明 jti 與被作廢的使用者。
    assert len(audit_calls) == 1
    assert audit_calls[0]["user_id"] == _USER_ID
    assert audit_calls[0]["action"] == "login_failed"
    assert "old-jti" in audit_calls[0]["details"]
    assert "user@example.com" in audit_calls[0]["details"]


async def test_refresh_access_token_first_exchange_succeeds_and_records_use(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_redis = _FakeRedis()

    async def fake_get_redis() -> _FakeRedis:
        return fake_redis

    monkeypatch.setattr(redis_module, "get_redis", fake_get_redis)
    session = _FakeSession(
        SimpleNamespace(id=_USER_ID, token_version=0, is_active=True)
    )

    token = await auth_service.refresh_access_token(
        session=session, refresh_token=_make_refresh_token(jti="fresh-jti")
    )
    assert token.access_token
    assert "refresh_used:fresh-jti" in fake_redis.store


# ---------------------------------------------------------------------------
# password reset token is single-use via token_version binding
# ---------------------------------------------------------------------------


def test_password_reset_token_carries_token_version() -> None:
    token = generate_password_reset_token(email="user@example.com", token_version=3)
    assert decode_password_reset_token(token) == ("user@example.com", 3)


def test_reset_password_rejects_token_issued_before_version_bump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(
        id=_USER_ID,
        email="user@example.com",
        token_version=4,
        is_active=True,
        auth_source="local",
    )
    monkeypatch.setattr(
        auth_service.user_repo, "get_user_by_email", lambda *, session, email: user
    )
    stale_token = generate_password_reset_token(email=user.email, token_version=3)

    with pytest.raises(BadRequestError):
        auth_service.reset_password(
            session=SimpleNamespace(), token=stale_token, new_password="N3wPassw0rd!"
        )


def test_reset_password_accepts_current_version_and_bumps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(
        id=_USER_ID,
        email="user@example.com",
        token_version=4,
        is_active=True,
        auth_source="local",
    )
    monkeypatch.setattr(
        auth_service.user_repo, "get_user_by_email", lambda *, session, email: user
    )

    def _fake_update_user(*, session: Any, db_user: Any, user_in: Any) -> Any:
        # 比照 user_repo.update_user：帶密碼就把 token_version +1
        if "password" in user_in.model_dump(exclude_unset=True):
            db_user.token_version += 1
        return db_user

    monkeypatch.setattr(auth_service.user_repo, "update_user", _fake_update_user)
    monkeypatch.setattr(
        auth_service.audit_service, "log_action", lambda **kwargs: None
    )
    session = SimpleNamespace(add=lambda obj: None, commit=lambda: None)
    token = generate_password_reset_token(email=user.email, token_version=4)

    auth_service.reset_password(session=session, token=token, new_password="N3wPassw0rd!")
    assert user.token_version == 5

    # 同一個連結第二次使用必須失敗
    with pytest.raises(BadRequestError):
        auth_service.reset_password(
            session=session, token=token, new_password="An0therPass!"
        )


# ---------------------------------------------------------------------------
# GPU hostpci option smuggling
# ---------------------------------------------------------------------------


def _mapping(profiles: list[Any]) -> SimpleNamespace:
    return SimpleNamespace(
        available_count=1, used_count=0, capacity_count=1, profiles=profiles
    )


def test_build_gpu_hostpci_rejects_option_smuggling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fail_get_gpu_mapping(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("mdev 格式不合法時應在查詢 mapping 之前擋下")

    monkeypatch.setattr(gpu_service, "get_gpu_mapping", _fail_get_gpu_mapping)

    with pytest.raises(ProxmoxError, match="vGPU"):
        provisioning_service._build_gpu_hostpci(
            "gpu0", "nvidia-1,romfile=/etc/passwd,rombar=0"
        )


def test_build_gpu_hostpci_rejects_profile_on_raw_passthrough_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gpu_service, "get_gpu_mapping", lambda mapping_id: _mapping([]))

    with pytest.raises(ProxmoxError):
        provisioning_service._build_gpu_hostpci("gpu0", "nvidia-1")


def test_build_gpu_hostpci_accepts_known_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    profile = SimpleNamespace(
        mdev_type="nvidia-1", creatable=True, vram_mb=1024, name="A"
    )
    monkeypatch.setattr(
        gpu_service, "get_gpu_mapping", lambda mapping_id: _mapping([profile])
    )

    assert (
        provisioning_service._build_gpu_hostpci("gpu0", "nvidia-1")
        == "mapping=gpu0,mdev=nvidia-1"
    )


# ---------------------------------------------------------------------------
# PortSpec.protocol
# ---------------------------------------------------------------------------


def test_port_spec_protocol_is_normalised_to_lowercase() -> None:
    assert PortSpec(port=80, protocol=" TCP ").protocol == "tcp"


@pytest.mark.parametrize("protocol", ["tcp\nfoo", "tcp;rm -rf /", "a" * 17, ""])
def test_port_spec_protocol_rejects_invalid_values(protocol: str) -> None:
    with pytest.raises(ValidationError):
        PortSpec(port=80, protocol=protocol)


# ---------------------------------------------------------------------------
# publish target IP policy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip",
    ["127.0.0.1", "169.254.169.254", "0.0.0.0", "224.0.0.1", "255.255.255.255", "::1", "nope"],
)
def test_publish_target_rejects_special_addresses(ip: str) -> None:
    with pytest.raises(BadRequestError):
        validate_publish_target_ip(ip)


def test_publish_target_rejects_infrastructure_ips() -> None:
    with pytest.raises(BadRequestError):
        validate_publish_target_ip("10.10.0.1", blocked_ips=["10.10.0.1"])


def test_publish_target_enforces_vm_subnet_when_configured() -> None:
    with pytest.raises(BadRequestError):
        validate_publish_target_ip("192.168.1.50", allowed_cidrs=["10.10.0.0/16"])
    assert str(validate_publish_target_ip("10.10.3.7", allowed_cidrs=["10.10.0.0/16"])) == "10.10.3.7"


def test_publish_target_allows_normal_ip_without_subnet_config() -> None:
    assert str(validate_publish_target_ip("10.10.3.7")) == "10.10.3.7"


# ---------------------------------------------------------------------------
# LDAP 帳號不得走本地密碼（登入 / 忘記密碼 / 重設）
# ---------------------------------------------------------------------------


def test_authenticate_rejects_ldap_account(monkeypatch: pytest.MonkeyPatch) -> None:
    """LDAP 帳號就算本地雜湊恰好對得上，也不能用密碼登入。"""
    password = "Correct-Horse-1"
    ldap_user = SimpleNamespace(
        id=_USER_ID,
        email="ldap@example.com",
        auth_source="ldap",
        hashed_password=security.get_password_hash(password),
    )
    monkeypatch.setattr(
        user_repo, "get_user_by_email", lambda *, session, email: ldap_user
    )

    assert (
        user_repo.authenticate(
            session=SimpleNamespace(), email=ldap_user.email, password=password
        )
        is None
    )


def test_recover_password_sends_no_email_for_ldap_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[Any] = []
    user = SimpleNamespace(
        id=_USER_ID, email="ldap@example.com", token_version=0, auth_source="ldap"
    )
    monkeypatch.setattr(
        auth_service.user_repo, "get_user_by_email", lambda *, session, email: user
    )
    monkeypatch.setattr(
        auth_service.audit_service, "log_action", lambda **kwargs: None
    )
    monkeypatch.setattr(auth_service, "send_email", lambda **kwargs: sent.append(kwargs))

    auth_service.recover_password(session=SimpleNamespace(), email=user.email)

    assert sent == []


def test_reset_password_rejects_ldap_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = SimpleNamespace(
        id=_USER_ID,
        email="ldap@example.com",
        token_version=0,
        is_active=True,
        auth_source="ldap",
    )
    monkeypatch.setattr(
        auth_service.user_repo, "get_user_by_email", lambda *, session, email: user
    )
    token = generate_password_reset_token(email=user.email, token_version=0)

    with pytest.raises(BadRequestError):
        auth_service.reset_password(
            session=SimpleNamespace(), token=token, new_password="N3wPassw0rd!"
        )


# ---------------------------------------------------------------------------
# 管理員改密碼 / 停用帳號要讓既有 token 失效
# ---------------------------------------------------------------------------


def _noop_context():
    yield


class _FlushSession:
    def __init__(self) -> None:
        self.executed: list[Any] = []

    def add(self, obj: Any) -> None:
        pass

    def flush(self) -> None:
        pass

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> None:
        self.executed.append(statement)

    @property
    def no_autoflush(self):
        return contextmanager(_noop_context)()


def _local_user() -> User:
    return User(
        email="user@example.com",
        hashed_password=security.get_password_hash("Old-Passw0rd"),
        token_version=7,
        is_active=True,
    )


def test_update_user_bumps_token_version_on_password_change() -> None:
    user = _local_user()
    user_repo.update_user(
        session=_FlushSession(),
        db_user=user,
        user_in=UserUpdate(password="N3wPassw0rd!"),
    )
    assert user.token_version == 8


def test_update_user_bumps_token_version_on_deactivation() -> None:
    user = _local_user()
    user_repo.update_user(
        session=_FlushSession(), db_user=user, user_in=UserUpdate(is_active=False)
    )
    assert user.token_version == 8


def test_update_user_keeps_token_version_on_unrelated_change() -> None:
    user = _local_user()
    user_repo.update_user(
        session=_FlushSession(), db_user=user, user_in=UserUpdate(full_name="改個名字")
    )
    assert user.token_version == 7


def test_update_user_keeps_token_version_when_already_inactive() -> None:
    user = _local_user()
    user.is_active = False
    user_repo.update_user(
        session=_FlushSession(), db_user=user, user_in=UserUpdate(is_active=False)
    )
    assert user.token_version == 7


# ---------------------------------------------------------------------------
# 規格調整：重複套用的 DB 鎖（background_tasks.is_active 只認本行程）
# ---------------------------------------------------------------------------


def _spec_request(**kwargs: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "applied_at": None,
        "apply_error": None,
        "apply_started_at": None,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_apply_recently_started_blocks_second_apply() -> None:
    started = datetime.now(timezone.utc) - timedelta(minutes=5)
    assert spec_change_service._apply_recently_started(
        _spec_request(apply_started_at=started)
    )


def test_apply_recently_started_expires_after_lock_window() -> None:
    started = datetime.now(timezone.utc) - timedelta(
        minutes=spec_change_service.APPLY_LOCK_MINUTES + 1
    )
    assert not spec_change_service._apply_recently_started(
        _spec_request(apply_started_at=started)
    )


def test_apply_recently_started_allows_retry_after_failure() -> None:
    started = datetime.now(timezone.utc) - timedelta(minutes=1)
    assert not spec_change_service._apply_recently_started(
        _spec_request(apply_started_at=started, apply_error="boom")
    )


def test_apply_recently_started_handles_naive_timestamp() -> None:
    """SQLite 取回的時間沒有 tzinfo，不可以因此炸掉。"""
    started = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)
    assert spec_change_service._apply_recently_started(
        _spec_request(apply_started_at=started)
    )


# ---------------------------------------------------------------------------
# 配額：尚未佈建的申請單也要佔用額度
# ---------------------------------------------------------------------------


def test_request_specs_uses_lxc_rootfs_size() -> None:
    request = SimpleNamespace(
        resource_type="lxc", cores=4, memory=8192, rootfs_size=30, disk_size=None
    )
    assert quota_service.request_specs(request) == (4, 8192, 30)


def test_request_specs_falls_back_to_provisioning_defaults() -> None:
    lxc = SimpleNamespace(
        resource_type="lxc", cores=1, memory=512, rootfs_size=None, disk_size=None
    )
    vm = SimpleNamespace(
        resource_type="qemu", cores=2, memory=2048, rootfs_size=None, disk_size=None
    )
    assert quota_service.request_specs(lxc) == (1, 512, 8)
    assert quota_service.request_specs(vm) == (2, 2048, 20)
