from __future__ import annotations

from types import SimpleNamespace
from typing import cast

import pytest
from pydantic import ValidationError
from sqlmodel import Session

from app.exceptions import BadRequestError, NotFoundError, UpstreamServiceError
from app.models.cloudflare_config import CloudflareConfig
from app.schemas.cloudflare import (
    CloudflareConfigUpdate,
    CloudflareDNSRecordCreate,
    CloudflareZoneCreate,
)
from app.services.network import cloudflare_service
from app.services.network import cloudflare_service as cf


def test_get_public_config_returns_defaults_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = cast(Session, object())
    monkeypatch.setattr(
        cloudflare_service.config_repo,
        "get_cloudflare_config",
        lambda _: None,
    )

    result = cloudflare_service.get_public_config(session)

    assert result.is_configured is False
    assert result.has_api_token is False
    assert result.account_id is None


def test_update_config_requires_token_on_first_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = cast(Session, object())
    monkeypatch.setattr(
        cloudflare_service.config_repo,
        "get_cloudflare_config",
        lambda _: None,
    )

    with pytest.raises(BadRequestError, match="初次設定必須提供 Cloudflare API Token"):
        cloudflare_service.update_config(
            session=session,
            data=CloudflareConfigUpdate(account_id="acc_123", api_token=None),
        )


def test_list_zones_maps_cloudflare_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = cast(Session, object())

    class FakeClient:
        def list_zones(
            self,
            *,
            page: int,
            per_page: int,
            search: str | None,
            status: str | None,
        ) -> dict[str, object]:
            assert page == 1
            assert per_page == 50
            assert search == "campus"
            assert status == "active"
            return {
                "result": [
                    {
                        "id": "zone_1",
                        "name": "campus.example.com",
                        "status": "active",
                        "paused": False,
                        "name_servers": ["amy.ns.cloudflare.com", "matt.ns.cloudflare.com"],
                        "created_on": "2026-04-12T00:00:00Z",
                        "modified_on": "2026-04-12T01:00:00Z",
                    }
                ],
                "result_info": {
                    "page": 1,
                    "per_page": 50,
                    "count": 1,
                    "total_count": 1,
                    "total_pages": 1,
                },
            }

    monkeypatch.setattr(
        cloudflare_service,
        "_build_client_from_session",
        lambda _: (FakeClient(), CloudflareConfig()),
    )

    result = cloudflare_service.list_zones(
        session=session,
        page=1,
        per_page=50,
        search="campus",
        status="active",
    )

    assert result.page_info.total_count == 1
    assert result.items[0].id == "zone_1"
    assert result.items[0].name_servers == [
        "amy.ns.cloudflare.com",
        "matt.ns.cloudflare.com",
    ]


def test_build_record_payload_omits_unsupported_fields() -> None:
    payload = cloudflare_service._build_record_payload(
        CloudflareDNSRecordCreate(
            type="txt",
            name="_acme-challenge",
            content="token-value",
            ttl=120,
            proxied=True,
            comment="  verification token  ",
            priority=10,
        )
    )

    assert payload == {
        "type": "TXT",
        "name": "_acme-challenge",
        "content": "token-value",
        "ttl": 120,
        "comment": "verification token",
    }


def test_update_config_persists_default_dns_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = cast(Session, object())
    captured: dict[str, str | None] = {}

    monkeypatch.setattr(
        cloudflare_service.config_repo,
        "get_cloudflare_config",
        lambda _: None,
    )

    def fake_upsert_cloudflare_config(
        _session: Session,
        *,
        account_id: str | None,
        api_token: str,
        default_dns_target_type: str | None,
        default_dns_target_value: str | None,
    ) -> CloudflareConfig:
        captured["account_id"] = account_id
        captured["api_token"] = api_token
        captured["default_dns_target_type"] = default_dns_target_type
        captured["default_dns_target_value"] = default_dns_target_value
        return CloudflareConfig(
            account_id=account_id or "",
            encrypted_api_token="encrypted",
            default_dns_target_type=default_dns_target_type or "",
            default_dns_target_value=default_dns_target_value or "",
        )

    monkeypatch.setattr(
        cloudflare_service.config_repo,
        "upsert_cloudflare_config",
        fake_upsert_cloudflare_config,
    )

    result = cloudflare_service.update_config(
        session=session,
        data=CloudflareConfigUpdate(
            account_id="acc_123",
            api_token="cf-api-token-with-sufficient-length",
            default_dns_target_type="A",
            default_dns_target_value="203.0.113.10",
        ),
    )

    assert captured == {
        "account_id": "acc_123",
        "api_token": "cf-api-token-with-sufficient-length",
        "default_dns_target_type": "A",
        "default_dns_target_value": "203.0.113.10",
    }
    assert result.has_default_dns_target is True
    assert result.default_dns_target_type == "A"
    assert result.default_dns_target_value == "203.0.113.10"


def test_update_config_requires_complete_default_dns_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = cast(Session, object())
    monkeypatch.setattr(
        cloudflare_service.config_repo,
        "get_cloudflare_config",
        lambda _: None,
    )

    with pytest.raises(BadRequestError, match="預設 DNS 指向必須同時提供類型與內容"):
        cloudflare_service.update_config(
            session=session,
            data=CloudflareConfigUpdate(
                account_id="acc_123",
                api_token="cf-api-token-with-sufficient-length",
                default_dns_target_type="A",
                default_dns_target_value=None,
            ),
        )


def test_require_identifier_rejects_non_hex_ids() -> None:
    """zone / record id 會直接拼進 Cloudflare API 路徑，格式不對先擋下來。"""
    valid = "0123456789ABCDEF0123456789abcdef"
    assert cloudflare_service._require_identifier(valid, "zone_id") == valid.lower()

    for bad in ["", "   ", "zone-1", "../zones", "0123456789abcdef", valid + "0"]:
        with pytest.raises(BadRequestError):
            cloudflare_service._require_identifier(bad, "zone_id")


def test_require_text_still_accepts_domains() -> None:
    """網域不是 id，只檢查非空白。"""
    assert (
        cloudflare_service._require_text(" App.Example.com ", "domain")
        == "App.Example.com"
    )

    with pytest.raises(BadRequestError):
        cloudflare_service._require_text("  ", "domain")


ZONE = "0123456789abcdef0123456789abcdef"
RECORD = "fedcba9876543210fedcba9876543210"
OTHER = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
TOKEN = "t" * 40


def _config(**overrides) -> SimpleNamespace:
    values = {
        "account_id": "acc-1",
        "encrypted_api_token": "enc",
        "default_dns_target_type": "A",
        "default_dns_target_value": "203.0.113.10",
        "updated_at": None,
        "last_verified_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


class _FakeClient:
    """記錄呼叫的假 Cloudflare API client。"""

    instances: list[_FakeClient] = []
    records: list[dict] = []
    delete_error: Exception | None = None

    def __init__(self, *, api_token: str) -> None:
        self.api_token = api_token
        self.calls: list[tuple] = []
        _FakeClient.instances.append(self)

    def verify_token(self) -> dict:
        self.calls.append(("verify",))
        return {"status": "active"}

    def get_zone(self, zone_id: str) -> dict:
        self.calls.append(("get_zone", zone_id))
        return {"id": zone_id, "name": "example.com", "status": "active"}

    def create_zone(self, *, name: str, account_id: str, jump_start: bool) -> dict:
        self.calls.append(("create_zone", name, account_id, jump_start))
        return {"id": ZONE, "name": name, "status": "pending"}

    def list_dns_records(self, **kwargs) -> dict:
        self.calls.append(("list_dns_records", kwargs))
        return {"result": list(_FakeClient.records)}

    def create_dns_record(self, *, zone_id: str, record: dict) -> dict:
        self.calls.append(("create", zone_id, record))
        return {"id": RECORD, **record}

    def update_dns_record(self, *, zone_id: str, record_id: str, record: dict) -> dict:
        self.calls.append(("update", zone_id, record_id, record))
        return {"id": record_id, **record}

    def delete_dns_record(self, *, zone_id: str, record_id: str) -> None:
        self.calls.append(("delete", zone_id, record_id))
        if _FakeClient.delete_error is not None:
            raise _FakeClient.delete_error


@pytest.fixture
def client_env(monkeypatch):
    _FakeClient.instances = []
    _FakeClient.records = []
    _FakeClient.delete_error = None
    env = SimpleNamespace(config=_config(), verified=[])
    monkeypatch.setattr(cf, "CloudflareAPIClient", _FakeClient)
    monkeypatch.setattr(cf.config_repo, "get_cloudflare_config", lambda _s: env.config)
    monkeypatch.setattr(cf.config_repo, "get_decrypted_api_token", lambda _c: TOKEN)
    monkeypatch.setattr(
        cf.config_repo,
        "mark_cloudflare_config_verified",
        lambda _s, config: env.verified.append(config),
    )
    return env


def _client() -> _FakeClient:
    return _FakeClient.instances[-1]


# ── 公開設定 ─────────────────────────────────────────────────────────────


# ── 連線 / zone ──────────────────────────────────────────────────────────


def test_build_client_requires_token(client_env) -> None:
    client_env.config = _config(encrypted_api_token="")
    with pytest.raises(BadRequestError):
        cf.get_zone(session=object(), zone_id=ZONE)

    client_env.config = None
    with pytest.raises(BadRequestError):
        cf.get_zone(session=object(), zone_id=ZONE)


def test_get_zone_normalizes_identifier(client_env) -> None:
    zone = cf.get_zone(session=object(), zone_id=f"  {ZONE.upper()} ")
    assert zone.id == ZONE
    assert _client().calls == [("get_zone", ZONE)]


def test_create_zone_uses_config_account(client_env) -> None:
    zone = cf.create_zone(
        session=object(), data=CloudflareZoneCreate(name=" new.example.com ")
    )
    assert zone.name == "new.example.com"
    assert _client().calls == [("create_zone", "new.example.com", "acc-1", False)]

    cf.create_zone(
        session=object(),
        data=CloudflareZoneCreate(
            name="x.example.com", account_id="acc-2", jump_start=True
        ),
    )
    assert _client().calls == [("create_zone", "x.example.com", "acc-2", True)]


def test_create_zone_requires_account(client_env) -> None:
    client_env.config = _config(account_id=None)
    with pytest.raises(BadRequestError):
        cf.create_zone(
            session=object(), data=CloudflareZoneCreate(name="a.example.com")
        )


# ── DNS 紀錄 CRUD ────────────────────────────────────────────────────────


def test_create_dns_record(client_env) -> None:
    record = cf.create_dns_record(
        session=object(),
        zone_id=ZONE,
        data=CloudflareDNSRecordCreate(
            type="mx", name="example.com", content="mail.example.com", priority=10
        ),
    )
    assert record.id == RECORD
    payload = _client().calls[0][2]
    assert payload["priority"] == 10


def test_delete_dns_record_and_reverse_proxy_delete(client_env) -> None:
    cf.delete_dns_record(session=object(), zone_id=ZONE, record_id=RECORD)
    assert _client().calls == [("delete", ZONE, RECORD)]

    _FakeClient.delete_error = NotFoundError("gone")
    cf.delete_reverse_proxy_dns_record(session=object(), zone_id=ZONE, record_id=RECORD)

    _FakeClient.delete_error = None
    cf.delete_reverse_proxy_dns_record(session=object(), zone_id=ZONE, record_id=RECORD)
    assert _client().calls == [("delete", ZONE, RECORD)]


def test_find_dns_record(client_env) -> None:
    _FakeClient.records = [
        {"id": RECORD, "type": "A", "name": "a.example.com", "content": "1.2.3.4"}
    ]
    found = cf.find_dns_record(
        session=object(), zone_id=ZONE, domain=" A.Example.com ", record_id=RECORD
    )
    assert found is not None and found.id == RECORD
    assert (
        cf.find_dns_record(
            session=object(), zone_id=ZONE, domain="a.example.com", record_id=OTHER
        )
        is None
    )


def test_upsert_uses_exact_name(client_env) -> None:
    cf.upsert_reverse_proxy_dns_record(
        session=object(), zone_id=ZONE, domain="app.example.com", vmid=101
    )
    list_call = next(call for call in _client().calls if call[0] == "list_dns_records")
    assert list_call[1]["exact_name"] == "app.example.com"
    assert list_call[1]["search"] is None


# ── 預設 DNS 目標 / upsert ───────────────────────────────────────────────


def test_get_default_dns_target(client_env) -> None:
    assert cf.get_default_dns_target(object()) == ("A", "203.0.113.10")

    client_env.config = None
    with pytest.raises(BadRequestError):
        cf.get_default_dns_target(object())

    client_env.config = _config(default_dns_target_value=" ")
    with pytest.raises(BadRequestError):
        cf.get_default_dns_target(object())


# ── 設定更新 ─────────────────────────────────────────────────────────────


@pytest.fixture
def update_env(monkeypatch):
    env = SimpleNamespace(existing=None, saved={})
    monkeypatch.setattr(
        cf.config_repo, "get_cloudflare_config", lambda _s: env.existing
    )
    monkeypatch.setattr(
        cf.config_repo, "get_decrypted_api_token", lambda _c: "old-token"
    )

    def upsert(_session, **kwargs):
        env.saved = kwargs
        return _config(
            account_id=kwargs["account_id"],
            default_dns_target_type=kwargs["default_dns_target_type"],
            default_dns_target_value=kwargs["default_dns_target_value"],
        )

    monkeypatch.setattr(cf.config_repo, "upsert_cloudflare_config", upsert)
    return env


def test_config_update_rejects_non_visible_ascii_api_token() -> None:
    with pytest.raises(ValidationError):
        CloudflareConfigUpdate(api_token="t" * 39 + "\u200b")
    with pytest.raises(ValidationError):
        CloudflareConfigUpdate(api_token="token with space and enough length")
    assert CloudflareConfigUpdate(api_token=TOKEN).api_token == TOKEN
    assert CloudflareConfigUpdate(api_token=None).api_token is None


def test_update_config_keeps_existing_token_and_target(update_env) -> None:
    update_env.existing = _config(
        default_dns_target_type="cname", default_dns_target_value="gw.example.com"
    )
    result = cf.update_config(session=object(), data=CloudflareConfigUpdate())
    assert update_env.saved["api_token"] == "old-token"
    assert update_env.saved["default_dns_target_type"] == "CNAME"
    assert result.is_configured is True
    assert result.has_default_dns_target is True


def test_update_config_without_existing_target(update_env) -> None:
    cf.update_config(session=object(), data=CloudflareConfigUpdate(api_token=TOKEN))
    assert update_env.saved["default_dns_target_type"] is None
    assert update_env.saved["default_dns_target_value"] is None


def test_update_config_clears_target_when_both_blank(update_env) -> None:
    cf.update_config(
        session=object(),
        data=CloudflareConfigUpdate(
            api_token=TOKEN, default_dns_target_type=" ", default_dns_target_value=""
        ),
    )
    assert update_env.saved["default_dns_target_type"] is None


@pytest.mark.parametrize(
    ("target_type", "target_value"),
    [
        ("TXT", "hello"),
        ("A", "not-an-ip"),
        ("CNAME", "bad host"),
        ("CNAME", "203.0.113.5"),
        ("CNAME", "2001:db8::1"),
    ],
)
def test_update_config_rejects_bad_targets(
    update_env, target_type, target_value
) -> None:
    with pytest.raises(BadRequestError):
        cf.update_config(
            session=object(),
            data=CloudflareConfigUpdate(
                api_token=TOKEN,
                default_dns_target_type=target_type,
                default_dns_target_value=target_value,
            ),
        )


def test_update_config_normalizes_valid_targets(update_env) -> None:
    cf.update_config(
        session=object(),
        data=CloudflareConfigUpdate(
            api_token=TOKEN,
            default_dns_target_type="a",
            default_dns_target_value=" 203.0.113.5 ",
        ),
    )
    assert update_env.saved["default_dns_target_value"] == "203.0.113.5"

    cf.update_config(
        session=object(),
        data=CloudflareConfigUpdate(
            api_token=TOKEN,
            default_dns_target_type="cname",
            default_dns_target_value="GW.Example.com.",
        ),
    )
    assert update_env.saved["default_dns_target_value"] == "gw.example.com"


def test_update_config_reports_stale_records_when_target_changes(
    update_env, monkeypatch
) -> None:
    update_env.existing = _config(
        default_dns_target_type="A", default_dns_target_value="203.0.113.1"
    )
    monkeypatch.setattr(cf, "count_outdated_managed_dns_records", lambda _s: 2)
    result = cf.update_config(
        session=object(),
        data=CloudflareConfigUpdate(
            api_token=TOKEN,
            default_dns_target_type="A",
            default_dns_target_value="203.0.113.2",
        ),
    )
    assert result.stale_dns_record_count == 2


def test_update_config_stale_count_unknown_when_check_fails(
    update_env, monkeypatch
) -> None:
    update_env.existing = _config(
        default_dns_target_type="A", default_dns_target_value="203.0.113.1"
    )

    def _boom(_s):
        raise RuntimeError("cloudflare down")

    monkeypatch.setattr(cf, "count_outdated_managed_dns_records", _boom)
    result = cf.update_config(
        session=object(),
        data=CloudflareConfigUpdate(
            api_token=TOKEN,
            default_dns_target_type="A",
            default_dns_target_value="203.0.113.2",
        ),
    )
    assert result.stale_dns_record_count is None
    assert update_env.saved["default_dns_target_value"] == "203.0.113.2"


def test_count_outdated_managed_dns_records(client_env, monkeypatch) -> None:
    monkeypatch.setattr(
        cf,
        "_managed_dns_record_refs",
        lambda _s: [
            (ZONE, "a.example.com", RECORD),
            (ZONE, "b.example.com", OTHER),
            (ZONE, "c.example.com", "missing"),
        ],
    )

    def _find(session, zone_id, domain, record_id):
        if record_id == RECORD:
            return SimpleNamespace(type="A", content="203.0.113.10")
        if record_id == OTHER:
            return SimpleNamespace(type="A", content="192.0.2.1")
        return None

    monkeypatch.setattr(cf, "find_dns_record", _find)
    assert cf.count_outdated_managed_dns_records(object()) == 2


def test_reapply_default_dns_target_updates_rules_and_platform(monkeypatch) -> None:
    from app.repositories import platform_entry as platform_repo
    from app.repositories import reverse_proxy as rp_repo

    rules = [
        SimpleNamespace(
            zone_id=ZONE,
            domain="same.example.com",
            cloudflare_record_id="same-id",
            vmid=101,
        ),
        SimpleNamespace(
            zone_id=ZONE,
            domain="changed.example.com",
            cloudflare_record_id="old-id",
            vmid=102,
        ),
        SimpleNamespace(
            zone_id=ZONE,
            domain="broken.example.com",
            cloudflare_record_id="broken-id",
            vmid=103,
        ),
    ]
    platform = SimpleNamespace(
        enabled=True,
        domain="platform.example.com",
        dns_zone_id=ZONE,
        dns_record_id="platform-old",
        dns_proxied=False,
    )
    deleted: list[tuple] = []
    updated_rules: list[object] = []
    platform_tracking: list[tuple] = []
    monkeypatch.setattr(rp_repo, "list_rules", lambda _s: rules)
    monkeypatch.setattr(
        rp_repo, "update_rule", lambda _s, rule: updated_rules.append(rule)
    )
    monkeypatch.setattr(platform_repo, "get_platform_entry_config", lambda _s: platform)
    monkeypatch.setattr(
        platform_repo,
        "set_platform_dns_record",
        lambda _s, **kw: platform_tracking.append(kw),
    )
    monkeypatch.setattr(cf, "get_default_dns_target", lambda _s: ("A", "203.0.113.10"))

    def _upsert_rp(session, zone_id, domain, vmid, **_kwargs):
        if domain == "same.example.com":
            return SimpleNamespace(id="same-id")
        if domain == "changed.example.com":
            return SimpleNamespace(id="new-id")
        raise RuntimeError("cloudflare down")

    monkeypatch.setattr(cf, "upsert_reverse_proxy_dns_record", _upsert_rp)
    monkeypatch.setattr(
        cf,
        "delete_reverse_proxy_dns_record",
        lambda **kw: deleted.append((kw["zone_id"], kw["record_id"])),
    )
    monkeypatch.setattr(
        cf,
        "upsert_platform_dns_record",
        lambda **kw: SimpleNamespace(id="platform-new"),
    )

    result = cf.reapply_default_dns_target(object())

    assert result.total_count == 4
    assert result.updated_count == 3
    assert result.failed_count == 1
    # 換型別時舊紀錄的刪除在 upsert 內部處理，重新套用不再另外刪一次
    assert deleted == []
    assert rules[1].cloudflare_record_id == "new-id"
    assert updated_rules == [rules[1]]
    assert platform_tracking == [{"zone_id": ZONE, "record_id": "platform-new"}]


# ── 重新套用：換型別與建回 ────────────────────────────────────────────────


class _StatefulClient:
    """記住紀錄狀態的假 Cloudflare client：同名紀錄已存在時拒絕建 CNAME／A。"""

    def __init__(self) -> None:
        self.records: dict[str, dict] = {}
        self._counter = 0
        self.fail_next_create = False

    def seed(self, record_id: str, **record: object) -> None:
        self.records[record_id] = {"id": record_id, **record}

    def _new_id(self) -> str:
        self._counter += 1
        return f"{self._counter:032x}"

    def list_dns_records(self, **kwargs: object) -> dict:
        items = list(self.records.values())
        exact_name = kwargs.get("exact_name")
        if isinstance(exact_name, str):
            items = [item for item in items if item["name"] == exact_name]
        record_type = kwargs.get("record_type")
        if isinstance(record_type, str):
            items = [item for item in items if item["type"] == record_type]
        return {"result": [dict(item) for item in items]}

    def create_dns_record(self, *, zone_id: str, record: dict) -> dict:
        if self.fail_next_create:
            self.fail_next_create = False
            raise UpstreamServiceError("create failed")
        for existing in self.records.values():
            if existing["name"].lower() != str(record["name"]).lower():
                continue
            # Cloudflare 不允許 CNAME 與其他位址紀錄同名並存
            if record["type"] == "CNAME" and existing["type"] != "CNAME":
                raise BadRequestError("CNAME record conflicts with existing record")
            if record["type"] in {"A", "AAAA"} and existing["type"] == "CNAME":
                raise BadRequestError("record conflicts with existing CNAME")
        new_record = {"id": self._new_id(), **record}
        self.records[new_record["id"]] = new_record
        return dict(new_record)

    def update_dns_record(self, *, zone_id: str, record_id: str, record: dict) -> dict:
        if record_id not in self.records:
            raise NotFoundError("record not found")
        updated = {"id": record_id, **record}
        self.records[record_id] = updated
        return dict(updated)

    def delete_dns_record(self, *, zone_id: str, record_id: str) -> None:
        if record_id not in self.records:
            raise NotFoundError("record not found")
        del self.records[record_id]


def _stateful_env(monkeypatch, *, target_type: str, target_value: str):
    from app.repositories import platform_entry as platform_repo
    from app.repositories import reverse_proxy as rp_repo

    client = _StatefulClient()
    config = _config(
        default_dns_target_type=target_type, default_dns_target_value=target_value
    )
    env = SimpleNamespace(
        client=client,
        config=config,
        rules=[],
        updated_rules=[],
        platform=None,
    )
    monkeypatch.setattr(cf, "_build_client_from_session", lambda _s: (client, config))
    monkeypatch.setattr(cf.config_repo, "get_cloudflare_config", lambda _s: config)
    monkeypatch.setattr(rp_repo, "list_rules", lambda _s: env.rules)
    monkeypatch.setattr(
        rp_repo, "update_rule", lambda _s, rule: env.updated_rules.append(rule)
    )
    monkeypatch.setattr(
        platform_repo, "get_platform_entry_config", lambda _s: env.platform
    )
    return env


def test_reapply_default_dns_target_restores_managed_record_when_create_fails(
    monkeypatch,
) -> None:
    env = _stateful_env(monkeypatch, target_type="CNAME", target_value="gw.example.com")
    old_id = "1" * 32
    env.client.seed(
        old_id,
        type="A",
        name="app.example.com",
        content="203.0.113.10",
        ttl=1,
        proxied=True,
        comment="SkyLab reverse proxy vmid=101",
    )
    env.client.fail_next_create = True
    rule = SimpleNamespace(
        zone_id=ZONE,
        domain="app.example.com",
        cloudflare_record_id=old_id,
        vmid=101,
    )
    env.rules = [rule]

    result = cf.reapply_default_dns_target(object())

    assert result.total_count == 1
    assert result.updated_count == 0
    assert result.failed_count == 1
    assert old_id not in env.client.records
    assert len(env.client.records) == 1
    (restored,) = env.client.records.values()
    assert restored["type"] == "A"
    assert restored["content"] == "203.0.113.10"
    assert rule.cloudflare_record_id == restored["id"]
    assert env.updated_rules == [rule]


def test_upsert_reverse_proxy_updates_managed_record_when_same_type_duplicates(
    monkeypatch,
) -> None:
    env = _stateful_env(monkeypatch, target_type="A", target_value="203.0.113.20")
    first_id = "2" * 32
    managed_id = "3" * 32
    env.client.seed(
        first_id,
        type="A",
        name="app.example.com",
        content="198.51.100.7",
        ttl=1,
        proxied=True,
    )
    env.client.seed(
        managed_id,
        type="A",
        name="app.example.com",
        content="203.0.113.10",
        ttl=1,
        proxied=True,
        comment="SkyLab reverse proxy vmid=101",
    )

    record = cf.upsert_reverse_proxy_dns_record(
        session=object(),
        zone_id=ZONE,
        domain="app.example.com",
        vmid=101,
        managed_record_id=managed_id,
    )

    assert record.id == managed_id
    assert env.client.records[managed_id]["content"] == "203.0.113.20"
    assert env.client.records[first_id]["content"] == "198.51.100.7"


# ── payload 與轉換 helper ────────────────────────────────────────────────


def test_extract_result_list_rejects_non_list() -> None:
    with pytest.raises(UpstreamServiceError):
        cf._extract_result_list({"result": {"id": "x"}})


@pytest.mark.parametrize(
    ("field", "value"),
    [("type", "   "), ("name", "   "), ("content", "   ")],
)
def test_build_record_payload_requires_fields(field: str, value: str) -> None:
    data = {"type": "A", "name": "a.example.com", "content": "1.2.3.4", field: value}
    with pytest.raises(BadRequestError):
        cf._build_record_payload(CloudflareDNSRecordCreate(**data))


def test_datetime_or_none_variants() -> None:
    assert cf._datetime_or_none("") is None
    assert cf._datetime_or_none("garbage") is None
    assert cf._datetime_or_none("2026-01-01T00:00:00Z").year == 2026
