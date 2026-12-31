"""Coverage tests for app.services.network.reverse_proxy_service."""

from __future__ import annotations

import logging
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError

from app.exceptions import (
    BadRequestError,
    GatewayTimeoutError,
    ProxmoxError,
    UpstreamServiceError,
)
from app.infrastructure import ssh as ssh_module
from app.repositories import gateway_config as gw_repo
from app.repositories import reverse_proxy as rp_repo
from app.services.network import (
    cloudflare_service,
    gateway_certificate_service,
    platform_entry_service,
    reverse_proxy_service,
)
from app.services.network import nginx_gateway_service as nginx

_ZONE_ID = "0123456789abcdef0123456789abcdef"


def _zone(zone_id: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(id=zone_id, name=name)


def _rule(**overrides) -> SimpleNamespace:
    values = {
        "id": uuid.uuid4(),
        "vmid": 101,
        "domain": "app.example.com",
        "zone_id": _ZONE_ID,
        "cloudflare_record_id": "rec-1",
        "internal_port": 80,
        "enable_https": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


# ── 名稱與網域 ───────────────────────────────────────────────────────────


def test_build_runtime_name_delegates_to_nginx() -> None:
    assert reverse_proxy_service.build_runtime_name(101, "a.example.com") == (
        nginx.http_server_name(101, "a.example.com")
    )


def test_build_full_domain_rejects_bad_zone_and_long_domain() -> None:
    with pytest.raises(BadRequestError):
        reverse_proxy_service.build_full_domain(
            zone_name="bad zone", hostname_prefix="a"
        )

    # 網址開頭只能一段（最長 63 字），要超過 255 字得靠很長的 zone
    long_zone = ".".join(["b" * 60] * 4) + ".com"
    with pytest.raises(BadRequestError, match="too long|過長|長すぎ"):
        reverse_proxy_service.build_full_domain(
            zone_name=long_zone, hostname_prefix="a" * 63
        )


def test_active_zones_queries_cloudflare(monkeypatch) -> None:
    seen = {}

    def list_zones(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            items=["zone"], page_info=SimpleNamespace(total_pages=1)
        )

    monkeypatch.setattr(cloudflare_service, "list_zones", list_zones)
    assert reverse_proxy_service._active_zones("s") == ["zone"]
    assert seen == {"session": "s", "page": 1, "per_page": 50, "status": "active"}


def test_active_zones_reads_all_pages(monkeypatch) -> None:
    calls = []

    def list_zones(**kwargs):
        calls.append(kwargs["page"])
        page = kwargs["page"]
        assert kwargs["per_page"] == 50
        assert kwargs["status"] == "active"
        items = [["z1"], ["z2"]][page - 1]
        return SimpleNamespace(
            items=items, page_info=SimpleNamespace(total_pages=2)
        )

    monkeypatch.setattr(cloudflare_service, "list_zones", list_zones)
    assert reverse_proxy_service._active_zones("s") == ["z1", "z2"]
    assert calls == [1, 2]


# ── 就緒狀態 ─────────────────────────────────────────────────────────────


def test_gateway_ready_state(monkeypatch) -> None:
    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: None)
    ready, reason = reverse_proxy_service._get_gateway_ready_state(object())
    assert ready is False
    assert reason

    monkeypatch.setattr(
        gw_repo,
        "get_gateway_config",
        lambda _s: SimpleNamespace(host="gw", encrypted_private_key="enc"),
    )
    assert reverse_proxy_service._get_gateway_ready_state(object()) == (True, None)


def _cf_config(**overrides) -> SimpleNamespace:
    values = {
        "is_configured": True,
        "has_default_dns_target": True,
        "default_dns_target_type": "A",
        "default_dns_target_value": "203.0.113.10",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_cloudflare_ready_state_variants(monkeypatch) -> None:
    monkeypatch.setattr(
        cloudflare_service,
        "get_public_config",
        lambda _s: _cf_config(is_configured=False),
    )
    assert reverse_proxy_service._get_cloudflare_ready_state(object())[0] is False

    monkeypatch.setattr(
        cloudflare_service,
        "get_public_config",
        lambda _s: _cf_config(has_default_dns_target=False),
    )
    assert reverse_proxy_service._get_cloudflare_ready_state(object())[0] is False

    monkeypatch.setattr(
        cloudflare_service, "get_public_config", lambda _s: _cf_config()
    )

    def boom(_s):
        raise RuntimeError("cloudflare down")

    monkeypatch.setattr(reverse_proxy_service, "_active_zones", boom)
    assert reverse_proxy_service._get_cloudflare_ready_state(object()) == (
        False,
        "cloudflare down",
        [],
        "A",
        "203.0.113.10",
    )

    monkeypatch.setattr(reverse_proxy_service, "_active_zones", lambda _s: [])
    ready, reason, zones, *_ = reverse_proxy_service._get_cloudflare_ready_state(
        object()
    )
    assert ready is False
    assert reason
    assert zones == []

    monkeypatch.setattr(
        reverse_proxy_service,
        "_active_zones",
        lambda _s: [_zone(_ZONE_ID, "example.com")],
    )
    ready, reason, zones, target_type, target_value = (
        reverse_proxy_service._get_cloudflare_ready_state(object())
    )
    assert ready is True
    assert reason is None
    assert [zone.name for zone in zones] == ["example.com"]
    assert (target_type, target_value) == ("A", "203.0.113.10")


def test_ensure_reverse_proxy_ready_raises_reasons(monkeypatch) -> None:
    monkeypatch.setattr(
        reverse_proxy_service,
        "_get_gateway_ready_state",
        lambda _s: (False, "gateway missing"),
    )
    monkeypatch.setattr(
        reverse_proxy_service,
        "_get_cloudflare_ready_state",
        lambda _s: (False, "cloudflare missing", [], None, None),
    )
    with pytest.raises(BadRequestError, match="gateway missing；cloudflare missing"):
        reverse_proxy_service.ensure_reverse_proxy_ready(object())


# ── nginx 同步 ───────────────────────────────────────────────────────────


class _Client:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def sync_env(monkeypatch):
    client = _Client()
    env = SimpleNamespace(
        client=client,
        writes=[],
        build_calls=[],
        rules=[],
        platform=None,
        certificate=None,
        write_error=None,
    )
    monkeypatch.setattr(
        gw_repo,
        "get_gateway_config",
        lambda _s: SimpleNamespace(
            host="gw", ssh_port=22, ssh_user="root", encrypted_private_key="enc"
        ),
    )
    monkeypatch.setattr(gw_repo, "get_decrypted_private_key", lambda _c: "PEM")
    monkeypatch.setattr(ssh_module, "create_key_client", lambda *a, **k: client)
    monkeypatch.setattr(nginx, "lock_config_writes", lambda _s: None)
    monkeypatch.setattr(rp_repo, "list_rules", lambda _s: env.rules)
    monkeypatch.setattr(platform_entry_service, "load_entry", lambda _s: env.platform)
    monkeypatch.setattr(
        gateway_certificate_service, "load_paths", lambda _s: env.certificate
    )
    def build_http_config(rules, cert, *, platform):
        env.build_calls.append((rules, cert, platform))
        return "conf"

    monkeypatch.setattr(nginx, "build_http_config", build_http_config)

    def write(_client, path, content):
        if env.write_error is not None:
            raise env.write_error
        env.writes.append((path, content))

    monkeypatch.setattr(nginx, "write_validated_config", write)
    return env


def test_sync_nginx_requires_gateway(monkeypatch) -> None:
    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: None)
    with pytest.raises(ProxmoxError):
        reverse_proxy_service._sync_nginx(object())


def test_sync_nginx_writes_config_and_warns_without_certificate(
    sync_env, caplog: pytest.LogCaptureFixture
) -> None:
    sync_env.rules = [_rule(enable_https=False)]
    sync_env.platform = SimpleNamespace(enable_https=True)

    with caplog.at_level(
        logging.WARNING, logger=reverse_proxy_service.logger.name
    ):
        reverse_proxy_service.sync_to_gateway(object())

    assert sync_env.writes == [(nginx.NGINX_HTTP_CONF_PATH, "conf")]
    assert sync_env.client.closed is True
    assert len(sync_env.build_calls) == 1
    built_rules, built_cert, built_platform = sync_env.build_calls[0]
    assert built_rules is sync_env.rules
    assert built_cert is None
    assert built_platform is sync_env.platform
    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "尚未設定 HTTPS 憑證" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_sync_nginx_warns_without_certificate_when_rule_enables_https(
    sync_env, caplog: pytest.LogCaptureFixture
) -> None:
    sync_env.rules = [_rule(enable_https=True)]
    sync_env.platform = None

    with caplog.at_level(
        logging.WARNING, logger=reverse_proxy_service.logger.name
    ):
        reverse_proxy_service.sync_to_gateway(object())

    assert "尚未設定 HTTPS 憑證" in caplog.text


def test_sync_nginx_does_not_warn_without_certificate_when_no_https(
    sync_env, caplog: pytest.LogCaptureFixture
) -> None:
    sync_env.rules = [_rule(enable_https=False)]
    sync_env.platform = SimpleNamespace(enable_https=False)

    with caplog.at_level(
        logging.WARNING, logger=reverse_proxy_service.logger.name
    ):
        reverse_proxy_service.sync_to_gateway(object())

    assert "尚未設定 HTTPS 憑證" not in caplog.text


def test_sync_nginx_does_not_warn_when_certificate_present(
    sync_env, caplog: pytest.LogCaptureFixture
) -> None:
    certificate = SimpleNamespace(
        certificate="/etc/ssl/fullchain.pem", key="/etc/ssl/privkey.pem"
    )
    sync_env.rules = [_rule(enable_https=True)]
    sync_env.platform = SimpleNamespace(enable_https=True)
    sync_env.certificate = certificate

    with caplog.at_level(
        logging.WARNING, logger=reverse_proxy_service.logger.name
    ):
        reverse_proxy_service.sync_to_gateway(object())

    assert sync_env.writes == [(nginx.NGINX_HTTP_CONF_PATH, "conf")]
    assert len(sync_env.build_calls) == 1
    assert sync_env.build_calls[0][1] is certificate
    assert "尚未設定 HTTPS 憑證" not in caplog.text


def test_sync_nginx_reraises_known_errors(sync_env) -> None:
    sync_env.write_error = ProxmoxError("nginx -t failed")
    with pytest.raises(ProxmoxError, match="nginx -t failed"):
        reverse_proxy_service._sync_nginx(object())
    assert sync_env.client.closed is True


def test_sync_nginx_wraps_unexpected_errors(sync_env) -> None:
    sync_env.write_error = OSError("broken pipe")
    with pytest.raises(ProxmoxError):
        reverse_proxy_service._sync_nginx(object())


def test_sync_nginx_ssh_connect_failure_is_502_not_raw(monkeypatch, sync_env) -> None:
    def connect_fail(*_a, **_k):
        raise OSError("Connection refused")

    monkeypatch.setattr(ssh_module, "create_key_client", connect_fail)
    with pytest.raises(ProxmoxError) as exc_info:
        reverse_proxy_service._sync_nginx(object())
    assert exc_info.value.status_code == 502


def test_sync_nginx_refreshes_config_after_lock(monkeypatch) -> None:
    # 拿鎖前載入的 config 還在連 SSH 時，別人可能已換憑證路徑：
    # 拿鎖後要 refresh，load_paths 才看得到新路徑
    config = SimpleNamespace(
        host="gw",
        ssh_port=22,
        ssh_user="root",
        encrypted_private_key="enc",
        ssl_certificate_path="/old/fullchain.pem",
        ssl_certificate_key_path="/old/privkey.pem",
    )
    events: list[str] = []

    class FakeSession:
        def refresh(self, obj) -> None:
            events.append("refresh")
            obj.ssl_certificate_path = "/new/fullchain.pem"
            obj.ssl_certificate_key_path = "/new/privkey.pem"

    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: config)
    monkeypatch.setattr(gw_repo, "get_decrypted_private_key", lambda _c: "PEM")
    monkeypatch.setattr(ssh_module, "create_key_client", lambda *a, **k: _Client())
    monkeypatch.setattr(
        nginx, "lock_config_writes", lambda _s: events.append("lock")
    )
    monkeypatch.setattr(rp_repo, "list_rules", lambda _s: [])
    monkeypatch.setattr(platform_entry_service, "load_entry", lambda _s: None)
    monkeypatch.setattr(
        gateway_certificate_service,
        "load_paths",
        lambda _s: nginx.CertificatePaths(
            certificate=config.ssl_certificate_path, key=config.ssl_certificate_key_path
        ),
    )
    built: list[object] = []
    monkeypatch.setattr(
        nginx,
        "build_http_config",
        lambda rules, cert, **_k: built.append(cert) or "conf",
    )
    monkeypatch.setattr(nginx, "write_validated_config", lambda *_a, **_k: None)

    reverse_proxy_service._sync_nginx(FakeSession())

    assert events == ["lock", "refresh"]
    assert built == [
        nginx.CertificatePaths(
            certificate="/new/fullchain.pem", key="/new/privkey.pem"
        )
    ]


def test_sync_nginx_uses_an_independent_session_for_the_lock(monkeypatch) -> None:
    """鎖用獨立連線持有，寫完就釋放，不跟著呼叫端的長交易。"""
    events: list = []

    class FakeSession:
        def __init__(self, bind=None) -> None:
            self.committed = False
            self.closed = False

        def get_bind(self):
            return SimpleNamespace(
                dialect=SimpleNamespace(name="postgresql"), engine="engine"
            )

        def commit(self) -> None:
            self.committed = True
            events.append(("unlock", self))

        def rollback(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(reverse_proxy_service, "Session", FakeSession)
    monkeypatch.setattr(
        gw_repo,
        "get_gateway_config",
        lambda _s: SimpleNamespace(
            host="gw", ssh_port=22, ssh_user="root", encrypted_private_key="enc"
        ),
    )
    monkeypatch.setattr(gw_repo, "get_decrypted_private_key", lambda _c: "PEM")
    monkeypatch.setattr(ssh_module, "create_key_client", lambda *a, **k: _Client())
    monkeypatch.setattr(
        nginx, "lock_config_writes", lambda session: events.append(("lock", session))
    )
    monkeypatch.setattr(rp_repo, "list_rules", lambda _s: events.append("list") or [])
    monkeypatch.setattr(platform_entry_service, "load_entry", lambda _s: None)
    monkeypatch.setattr(
        gateway_certificate_service, "load_paths", lambda _s: None
    )
    monkeypatch.setattr(
        nginx, "build_http_config", lambda rules, cert, *, platform: "conf"
    )
    monkeypatch.setattr(
        nginx, "write_validated_config", lambda *_a, **_k: events.append("write")
    )

    caller = FakeSession()
    reverse_proxy_service._sync_nginx(caller)

    lock_targets = [
        event[1] for event in events if isinstance(event, tuple) and event[0] == "lock"
    ]
    assert len(lock_targets) == 1
    assert lock_targets[0] is not caller
    assert lock_targets[0].committed is True
    assert lock_targets[0].closed is True
    assert caller.committed is False
    assert events.index(("lock", lock_targets[0])) < events.index("list")
    assert events.index("list") < events.index("write")


def test_remove_rules_holds_one_lock_across_sync_and_delete(monkeypatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(
        nginx, "lock_config_writes", lambda _s: events.append("lock")
    )
    monkeypatch.setattr(
        reverse_proxy_service,
        "_cleanup_managed_dns_record",
        lambda _s, rule: events.append("cleanup"),
    )

    def sync(_s, *, exclude_rule_ids=None):
        events.append("sync")

    monkeypatch.setattr(reverse_proxy_service, "_sync_nginx", sync)
    monkeypatch.setattr(
        rp_repo, "delete_rule", lambda _s, rule: events.append("delete")
    )

    reverse_proxy_service._remove_rules(
        object(), [SimpleNamespace(id="rule-1", zone_id=None, cloudflare_record_id=None)]
    )

    # 先同步排除後的 nginx、再清 DNS、最後刪 DB，整段只取一次鎖
    assert events == ["lock", "sync", "cleanup", "delete"]


# ── apply_reverse_proxy_rule ─────────────────────────────────────────────


class _Session:
    def __init__(self, resource=True) -> None:
        self.rolled_back = False
        self._resource = resource

    def get(self, _model, _vmid):
        return SimpleNamespace(vmid=_vmid) if self._resource else None

    def rollback(self) -> None:
        self.rolled_back = True


@pytest.fixture
def apply_env(monkeypatch):
    env = SimpleNamespace(deleted=[], updated=[], cleaned=[])
    monkeypatch.setattr(
        reverse_proxy_service, "ensure_reverse_proxy_ready", lambda _s: None
    )
    monkeypatch.setattr(
        reverse_proxy_service, "assert_publishable_vm_ip", lambda *a, **k: None
    )
    monkeypatch.setattr(
        cloudflare_service,
        "get_zone",
        lambda *, session, zone_id: _zone(zone_id, "example.com"),
    )
    monkeypatch.setattr(
        reverse_proxy_service, "assert_domain_available", lambda *a, **k: None
    )
    monkeypatch.setattr(rp_repo, "create_rule", lambda _s, rule: rule)
    monkeypatch.setattr(
        rp_repo, "update_rule", lambda _s, rule: env.updated.append(rule)
    )
    monkeypatch.setattr(
        cloudflare_service,
        "upsert_reverse_proxy_dns_record",
        lambda **_kw: SimpleNamespace(id="rec-new"),
    )
    monkeypatch.setattr(reverse_proxy_service, "_sync_nginx", lambda _s: None)
    monkeypatch.setattr(
        reverse_proxy_service,
        "_cleanup_managed_dns_record",
        lambda _s, rule: env.cleaned.append(rule),
    )
    return env


def _apply(session, prefix: str = "app"):
    return reverse_proxy_service.apply_reverse_proxy_rule(
        session,
        vmid=101,
        vm_ip="10.10.1.10",
        zone_id=_ZONE_ID,
        hostname_prefix=prefix,
        internal_port=8080,
    )


def test_apply_rule_rejects_unknown_vmid(apply_env) -> None:
    with pytest.raises(BadRequestError):
        _apply(_Session(resource=False))


def test_apply_rule_integrity_error_rolls_back(monkeypatch, apply_env) -> None:
    upsert_calls: list[dict] = []

    def create(_s, _rule):
        raise IntegrityError("insert", {}, Exception("duplicate domain"))

    def upsert(**kwargs):
        upsert_calls.append(kwargs)
        return SimpleNamespace(id="rec-new")

    monkeypatch.setattr(rp_repo, "create_rule", create)
    monkeypatch.setattr(
        cloudflare_service, "upsert_reverse_proxy_dns_record", upsert
    )
    session = _Session()
    with pytest.raises(BadRequestError):
        _apply(session)
    assert session.rolled_back is True
    # 寫 DB 失敗（網域已被佔住）時不可先動 DNS，否則會覆蓋別人的紀錄
    assert upsert_calls == []


def test_apply_rule_dns_failure_and_delete_failure(monkeypatch, apply_env) -> None:
    def upsert(**_kw):
        raise RuntimeError("dns failed")

    def delete(_s, _rule):
        raise RuntimeError("db gone")

    monkeypatch.setattr(cloudflare_service, "upsert_reverse_proxy_dns_record", upsert)
    monkeypatch.setattr(rp_repo, "delete_rule", delete)
    with pytest.raises(RuntimeError, match="dns failed"):
        _apply(_Session())


def _managed_record(rid: str = "orphan-1") -> SimpleNamespace:
    return SimpleNamespace(
        id=rid,
        name="app.example.com",
        type="A",
        comment="SkyLab reverse proxy vmid=101",
    )


@pytest.mark.parametrize(
    "error_type", [GatewayTimeoutError, UpstreamServiceError]
)
def test_apply_rule_dns_timeout_adopts_existing_record(
    monkeypatch, apply_env, error_type
) -> None:
    deleted: list[object] = []
    synced: list[bool] = []

    def upsert(**_kw):
        raise error_type("cloudflare timed out")

    monkeypatch.setattr(cloudflare_service, "upsert_reverse_proxy_dns_record", upsert)
    monkeypatch.setattr(
        cloudflare_service,
        "list_dns_records",
        lambda **_kw: SimpleNamespace(
            items=[
                # 別人的同名紀錄（沒註解）不可誤認成自己的
                SimpleNamespace(
                    id="external", name="app.example.com", type="A", comment=None
                ),
                _managed_record(),
            ]
        ),
    )
    monkeypatch.setattr(rp_repo, "delete_rule", lambda _s, rule: deleted.append(rule))
    monkeypatch.setattr(
        reverse_proxy_service, "_sync_nginx", lambda _s: synced.append(True)
    )

    rule = _apply(_Session())

    assert rule.cloudflare_record_id == "orphan-1"
    assert deleted == []
    assert synced == [True]


def test_apply_rule_dns_timeout_without_record_rolls_back(
    monkeypatch, apply_env
) -> None:
    deleted: list[object] = []

    def upsert(**_kw):
        raise GatewayTimeoutError("cloudflare timed out")

    monkeypatch.setattr(cloudflare_service, "upsert_reverse_proxy_dns_record", upsert)
    monkeypatch.setattr(
        cloudflare_service,
        "list_dns_records",
        lambda **_kw: SimpleNamespace(items=[]),
    )
    monkeypatch.setattr(rp_repo, "delete_rule", lambda _s, rule: deleted.append(rule))

    with pytest.raises(GatewayTimeoutError):
        _apply(_Session())
    assert len(deleted) == 1


def test_apply_rule_dns_timeout_lookup_failure_keeps_rule(
    monkeypatch, apply_env
) -> None:
    deleted: list[object] = []

    def upsert(**_kw):
        raise GatewayTimeoutError("cloudflare timed out")

    def list_records(**_kw):
        raise UpstreamServiceError("cloudflare down")

    monkeypatch.setattr(cloudflare_service, "upsert_reverse_proxy_dns_record", upsert)
    monkeypatch.setattr(cloudflare_service, "list_dns_records", list_records)
    monkeypatch.setattr(rp_repo, "delete_rule", lambda _s, rule: deleted.append(rule))

    with pytest.raises(GatewayTimeoutError):
        _apply(_Session())
    # 反查也失敗時不假裝已回滾：保留規則供後續清理
    assert deleted == []


def test_apply_rule_dns_bad_request_does_not_reconcile(monkeypatch, apply_env) -> None:
    deleted: list[object] = []
    queried: list[bool] = []

    def upsert(**_kw):
        raise BadRequestError("invalid record")

    def list_records(**_kw):
        queried.append(True)
        return SimpleNamespace(items=[])

    monkeypatch.setattr(cloudflare_service, "upsert_reverse_proxy_dns_record", upsert)
    monkeypatch.setattr(cloudflare_service, "list_dns_records", list_records)
    monkeypatch.setattr(rp_repo, "delete_rule", lambda _s, rule: deleted.append(rule))

    with pytest.raises(BadRequestError, match="invalid record"):
        _apply(_Session())
    assert queried == []
    assert len(deleted) == 1


def test_apply_rule_sync_failure_and_delete_failure(monkeypatch, apply_env) -> None:
    def sync(_s):
        raise ProxmoxError("gateway down")

    def delete(_s, _rule):
        raise RuntimeError("db gone")

    monkeypatch.setattr(reverse_proxy_service, "_sync_nginx", sync)
    monkeypatch.setattr(rp_repo, "delete_rule", delete)

    with pytest.raises(ProxmoxError, match="gateway down"):
        _apply(_Session())


def test_apply_rule_for_domain_resolves_zone(monkeypatch, apply_env) -> None:
    monkeypatch.setattr(
        reverse_proxy_service,
        "_active_zones",
        lambda _s: [_zone(_ZONE_ID, "example.com")],
    )
    rule = reverse_proxy_service.apply_reverse_proxy_rule_for_domain(
        _Session(),
        vmid=101,
        vm_ip="10.10.1.10",
        domain="api.example.com",
        internal_port=80,
        enable_https=False,
    )
    assert rule.domain == "api.example.com"
    assert rule.enable_https is False


# ── zone 反查 ────────────────────────────────────────────────────────────


def test_resolve_zone_rejects_invalid_domain() -> None:
    with pytest.raises(BadRequestError):
        reverse_proxy_service.resolve_zone_for_domain(object(), "bad domain")


# ── 網域可用性 ───────────────────────────────────────────────────────────


@pytest.fixture
def avail_env(monkeypatch):
    env = SimpleNamespace(
        taken=False,
        platform=False,
        records=[],
        list_error=None,
        own_rule=None,
        zones=[_zone(_ZONE_ID, "example.com")],
        zones_error=None,
        taken_calls=[],
        get_rule_calls=[],
    )

    def is_domain_taken(_session, _domain, *, exclude_rule_id=None):
        env.taken_calls.append(exclude_rule_id)
        return env.taken

    def get_rule(_session, rule_id):
        env.get_rule_calls.append(rule_id)
        # 只在 id 完全相符（且型別正確）時才回 own_rule：
        # 傳字串或別人的 id 都不算排除自己的紀錄
        if env.own_rule is not None and getattr(env.own_rule, "id", None) == rule_id:
            return env.own_rule
        return None

    monkeypatch.setattr(rp_repo, "is_domain_taken", is_domain_taken)
    monkeypatch.setattr(
        platform_entry_service, "is_platform_domain", lambda _s, _d: env.platform
    )
    monkeypatch.setattr(rp_repo, "get_rule", get_rule)

    def list_records(**_kw):
        if env.list_error is not None:
            raise env.list_error
        return SimpleNamespace(items=env.records)

    def zones(_s):
        if env.zones_error is not None:
            raise env.zones_error
        return env.zones

    monkeypatch.setattr(cloudflare_service, "list_dns_records", list_records)
    monkeypatch.setattr(reverse_proxy_service, "_active_zones", zones)
    return env


def test_availability_no_zone(avail_env) -> None:
    avail_env.zones = []
    result = reverse_proxy_service.check_domain_availability(object(), "a.example.com")
    assert result.reason == "no_zone"
    assert result.available is False


@pytest.mark.parametrize(
    "error_type",
    [RuntimeError, BadRequestError, GatewayTimeoutError, UpstreamServiceError],
)
def test_availability_zone_lookup_failure_is_unverified(
    avail_env, error_type: type[Exception]
) -> None:
    # Cloudflare 回 4xx（429／token 失效）是 BadRequestError、逾時與
    # 5xx／連線失敗分別是 GatewayTimeoutError／UpstreamServiceError：
    # 反查失敗都只是無法驗證，不可誤報成「網域不在任何 zone 內」
    avail_env.zones_error = error_type("cloudflare down")
    result = reverse_proxy_service.check_domain_availability(object(), "a.example.com")
    assert result.reason == "unverified"
    assert result.available is True


def test_availability_excludes_own_record_by_string_id(avail_env) -> None:
    rule_id = uuid.uuid4()
    avail_env.own_rule = SimpleNamespace(id=rule_id, cloudflare_record_id="rec-own")
    avail_env.records = [SimpleNamespace(id="rec-own", name="a.example.com", type="A")]

    result = reverse_proxy_service.check_domain_availability(
        object(), "a.example.com", exclude_rule_id=str(rule_id)
    )
    assert result.available is True
    # 字串 id 要先轉成 UUID 才傳給兩個查詢，否則排除不到自己的紀錄
    assert avail_env.taken_calls == [rule_id]
    assert isinstance(avail_env.taken_calls[0], uuid.UUID)
    assert avail_env.get_rule_calls == [rule_id]
    assert isinstance(avail_env.get_rule_calls[0], uuid.UUID)

    # 排除別人的 id 時不可把自己的紀錄誤認成排除
    avail_env.taken_calls.clear()
    avail_env.get_rule_calls.clear()
    result = reverse_proxy_service.check_domain_availability(
        object(), "a.example.com", exclude_rule_id=uuid.uuid4()
    )
    assert result.reason == "external"
    assert result.available is False

    avail_env.taken_calls.clear()
    avail_env.get_rule_calls.clear()
    avail_env.own_rule = None
    result = reverse_proxy_service.check_domain_availability(
        object(), "a.example.com", exclude_rule_id=rule_id
    )
    assert result.reason == "external"
    assert avail_env.get_rule_calls == [rule_id]


# ── DNS 紀錄標註 ─────────────────────────────────────────────────────────


def test_annotate_dns_records(monkeypatch) -> None:
    rule_by_id = _rule(vmid=201, domain="x.example.com", cloudflare_record_id="rec-x")
    rule_by_domain = _rule(vmid=202, domain="Y.example.com", cloudflare_record_id=None)
    monkeypatch.setattr(rp_repo, "list_rules", lambda _s: [rule_by_id, rule_by_domain])
    monkeypatch.setattr(
        platform_entry_service, "managed_dns_record_id", lambda _s: "rec-platform"
    )

    def record(rid: str, name: str, type_: str = "A") -> SimpleNamespace:
        return SimpleNamespace(
            id=rid,
            name=name,
            type=type_,
            managed_by_system=False,
            managed_vmid=None,
        )

    platform = record("rec-platform", "portal.example.com")
    by_id = record("rec-x", "x.example.com")
    by_domain = record("rec-y", "y.example.com")
    foreign = record("rec-z", "z.example.com")

    reverse_proxy_service.annotate_dns_records_with_system_rules(
        object(), [platform, by_id, by_domain, foreign]
    )

    assert platform.managed_by_system is True
    assert platform.managed_vmid is None
    assert (by_id.managed_by_system, by_id.managed_vmid) == (True, 201)
    assert (by_domain.managed_by_system, by_domain.managed_vmid) == (True, 202)
    assert foreign.managed_by_system is False


def test_annotate_dns_records_does_not_mark_external_records_by_name(monkeypatch) -> None:
    """同名但不是本系統建的紀錄不可標成「本系統建立」。

    已存 record id 的規則只認 id；名稱退回只給 A／CNAME，且只給還沒存
    id 的規則。同名的 TXT／MX／AAAA 是管理員自己加的外部紀錄。
    """
    rule_with_id = _rule(
        vmid=201, domain="app.example.com", cloudflare_record_id="rec-a"
    )
    rule_without_id = _rule(
        vmid=202, domain="y.example.com", cloudflare_record_id=None
    )
    monkeypatch.setattr(
        rp_repo, "list_rules", lambda _s: [rule_with_id, rule_without_id]
    )
    monkeypatch.setattr(
        platform_entry_service, "managed_dns_record_id", lambda _s: None
    )

    def record(rid: str, name: str, type_: str) -> SimpleNamespace:
        return SimpleNamespace(
            id=rid,
            name=name,
            type=type_,
            managed_by_system=False,
            managed_vmid=None,
        )

    owned = record("rec-a", "app.example.com", "A")
    external_txt = record("rec-txt", "app.example.com", "TXT")
    external_a = record("rec-other", "app.example.com", "A")
    external_txt_y = record("rec-txt-y", "y.example.com", "TXT")
    external_mx_y = record("rec-mx-y", "y.example.com", "MX")
    external_aaaa_y = record("rec-aaaa-y", "y.example.com", "AAAA")
    fallback_cname = record("rec-cname-y", "y.example.com", "CNAME")

    reverse_proxy_service.annotate_dns_records_with_system_rules(
        object(),
        [
            owned,
            external_txt,
            external_a,
            external_txt_y,
            external_mx_y,
            external_aaaa_y,
            fallback_cname,
        ],
    )

    assert (owned.managed_by_system, owned.managed_vmid) == (True, 201)
    assert (fallback_cname.managed_by_system, fallback_cname.managed_vmid) == (
        True,
        202,
    )
    for external in (
        external_txt,
        external_a,
        external_txt_y,
        external_mx_y,
        external_aaaa_y,
    ):
        assert external.managed_by_system is False
        assert external.managed_vmid is None


# ── 清理 ─────────────────────────────────────────────────────────────────


def test_cleanup_managed_dns_record_paths(
    monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        cloudflare_service,
        "delete_reverse_proxy_dns_record",
        lambda **kw: calls.append(kw),
    )
    # 沒有 record id 時要先反查：Cloudflare 確認沒有受管紀錄時不刪除
    monkeypatch.setattr(
        cloudflare_service,
        "list_dns_records",
        lambda **_kw: SimpleNamespace(items=[]),
    )

    reverse_proxy_service._cleanup_managed_dns_record(
        object(), _rule(cloudflare_record_id=None)
    )
    assert calls == []

    # 沒有 zone_id 時連反查都不做
    reverse_proxy_service._cleanup_managed_dns_record(
        object(), _rule(zone_id=None, cloudflare_record_id=None)
    )
    assert calls == []

    reverse_proxy_service._cleanup_managed_dns_record(object(), _rule())
    assert calls[0]["record_id"] == "rec-1"

    def fail(**_kw):
        raise RuntimeError("cloudflare down")

    monkeypatch.setattr(cloudflare_service, "delete_reverse_proxy_dns_record", fail)
    # 刪除失敗要往外拋：吞掉的話規則一刪，zone／record id 就再也找不到。
    failing_rule = _rule()
    with caplog.at_level(
        logging.ERROR, logger=reverse_proxy_service.logger.name
    ):
        with pytest.raises(RuntimeError, match="cloudflare down"):
            reverse_proxy_service._cleanup_managed_dns_record(
                object(), failing_rule
            )
    errors = [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR
        and "清理 Cloudflare DNS record 失敗" in record.getMessage()
    ]
    assert len(errors) == 1
    message = errors[0].getMessage()
    assert str(failing_rule.id) in message
    assert failing_rule.zone_id in message
    assert failing_rule.cloudflare_record_id in message
    assert "cloudflare down" in message
    # 失敗時 zone／record id 仍留在規則上，呼叫端才有得重試
    assert failing_rule.zone_id == _ZONE_ID
    assert failing_rule.cloudflare_record_id == "rec-1"


@pytest.fixture
def orphan_removal_env(monkeypatch):
    """撤下未存 record id 的規則時走真的 _cleanup_managed_dns_record。"""
    env = SimpleNamespace(
        records=[], list_error=None, dns_deletes=[], deleted=[], syncs=[]
    )
    monkeypatch.setattr(nginx, "lock_config_writes", lambda _s: None)

    def sync(_s, *, exclude_rule_ids=None):
        env.syncs.append(exclude_rule_ids)

    monkeypatch.setattr(reverse_proxy_service, "_sync_nginx", sync)
    monkeypatch.setattr(
        rp_repo, "delete_rule", lambda _s, rule: env.deleted.append(rule)
    )

    def list_records(**_kw):
        if env.list_error is not None:
            raise env.list_error
        return SimpleNamespace(items=env.records)

    monkeypatch.setattr(cloudflare_service, "list_dns_records", list_records)
    monkeypatch.setattr(
        cloudflare_service,
        "delete_reverse_proxy_dns_record",
        lambda **kw: env.dns_deletes.append(kw),
    )
    return env


def test_remove_rules_without_record_id_deletes_found_managed_record(
    orphan_removal_env,
) -> None:
    rule = _rule(cloudflare_record_id=None)
    orphan_removal_env.records = [_managed_record("orphan-1")]

    reverse_proxy_service._remove_rules(object(), [rule])

    assert len(orphan_removal_env.dns_deletes) == 1
    assert orphan_removal_env.dns_deletes[0]["zone_id"] == _ZONE_ID
    assert orphan_removal_env.dns_deletes[0]["record_id"] == "orphan-1"
    assert orphan_removal_env.deleted == [rule]
    assert orphan_removal_env.syncs == [{rule.id}]


def test_remove_rules_without_record_id_keeps_unannotated_record(
    orphan_removal_env,
) -> None:
    """同名但註解不符的外部紀錄不可刪，DB 規則照刪。"""
    rule = _rule(cloudflare_record_id=None)
    orphan_removal_env.records = [
        SimpleNamespace(
            id="external-1", name="app.example.com", type="A", comment=None
        ),
        SimpleNamespace(
            id="external-2",
            name="app.example.com",
            type="A",
            comment="someone else",
        ),
    ]

    reverse_proxy_service._remove_rules(object(), [rule])

    assert orphan_removal_env.dns_deletes == []
    assert orphan_removal_env.deleted == [rule]


def test_remove_rules_without_record_id_lookup_failure_keeps_db_rule(
    orphan_removal_env,
) -> None:
    """反查失敗時往外拋，DB 規則保留下來之後才能重試。"""
    rule = _rule(cloudflare_record_id=None)
    orphan_removal_env.list_error = UpstreamServiceError("cloudflare down")

    with pytest.raises(UpstreamServiceError):
        reverse_proxy_service._remove_rules(object(), [rule])

    assert orphan_removal_env.dns_deletes == []
    assert orphan_removal_env.deleted == []


@pytest.fixture
def removal_env(monkeypatch):
    env = SimpleNamespace(cleaned=[], deleted=[], syncs=[], rules=[])
    monkeypatch.setattr(
        reverse_proxy_service,
        "_cleanup_managed_dns_record",
        lambda _s, rule: env.cleaned.append(rule),
    )
    monkeypatch.setattr(
        rp_repo, "delete_rule", lambda _s, rule: env.deleted.append(rule)
    )

    def sync(_s, *, exclude_rule_ids=None):
        env.syncs.append(exclude_rule_ids)

    monkeypatch.setattr(reverse_proxy_service, "_sync_nginx", sync)
    monkeypatch.setattr(rp_repo, "list_rules_by_vmid", lambda _s, _vmid: env.rules)
    return env


def test_remove_rules_for_vmid(removal_env) -> None:
    reverse_proxy_service.remove_reverse_proxy_rules_for_vmid(object(), 101)
    assert removal_env.syncs == []

    rule = _rule()
    removal_env.rules = [rule]
    reverse_proxy_service.remove_reverse_proxy_rules_for_vmid(object(), 101)
    assert removal_env.cleaned == [rule]
    assert removal_env.deleted == [rule]
    assert removal_env.syncs == [{rule.id}]


def test_remove_rules_by_internal_port(removal_env) -> None:
    reverse_proxy_service.remove_reverse_proxy_rules_by_internal_port(object(), 101, 80)
    assert removal_env.syncs == []

    rule = _rule(internal_port=80)
    other = _rule(internal_port=22, domain="other.example.com")
    removal_env.rules = [rule, other]
    reverse_proxy_service.remove_reverse_proxy_rules_by_internal_port(object(), 101, 80)
    assert removal_env.cleaned == [rule]
    assert removal_env.deleted == [rule]
    assert removal_env.syncs == [{rule.id}]


def test_remove_rules_dns_failure_keeps_db_after_sync(monkeypatch, removal_env) -> None:
    """DNS 刪不掉時 DB 規則還在，之後才能重試；nginx 已先同步排除待刪規則。"""
    rule = _rule()

    def fail_cleanup(_s, _rule):
        raise RuntimeError("cloudflare down")

    monkeypatch.setattr(
        reverse_proxy_service, "_cleanup_managed_dns_record", fail_cleanup
    )
    removal_env.rules = [rule]

    with pytest.raises(RuntimeError, match="cloudflare down"):
        reverse_proxy_service.remove_reverse_proxy_rules_for_vmid(object(), 101)

    assert removal_env.deleted == []
    assert removal_env.syncs == [{rule.id}]


def test_remove_rules_sync_failure_keeps_db_rules(monkeypatch, removal_env) -> None:
    """同步失敗時 DB 規則還在，重試才會再同步一次，不會被當成已撤下。"""
    rule = _rule()

    def fail_sync(_s, *, exclude_rule_ids=None):
        raise ProxmoxError("gateway down")

    monkeypatch.setattr(reverse_proxy_service, "_sync_nginx", fail_sync)
    removal_env.rules = [rule]

    with pytest.raises(ProxmoxError, match="gateway down"):
        reverse_proxy_service.remove_reverse_proxy_rules_by_internal_port(
            object(), 101, 80
        )

    # 同步先失敗就停在那裡：DNS 與 DB 都不動，重試會再同步一次
    assert removal_env.cleaned == []
    assert removal_env.deleted == []


def test_find_managed_dns_record_uses_exact_name(monkeypatch) -> None:
    seen: dict = {}

    def list_records(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(
            items=[
                SimpleNamespace(
                    id="orphan-1",
                    name="app.example.com",
                    type="A",
                    comment="SkyLab reverse proxy vmid=101",
                )
            ]
        )

    monkeypatch.setattr(cloudflare_service, "list_dns_records", list_records)
    record, lookup_ok = reverse_proxy_service._find_managed_dns_record(
        object(), zone_id=_ZONE_ID, domain="app.example.com", vmid=101
    )
    assert lookup_ok is True
    assert record is not None and record.id == "orphan-1"
    assert seen["exact_name"] == "app.example.com"
    assert "search" not in seen


# ── 同步失敗後的補償要在鎖內 ─────────────────────────────────────────────


class _LockSession:
    def __init__(self, bind=None) -> None:
        self.committed = False
        self.closed = False

    def get(self, _model, _vmid):
        return SimpleNamespace(vmid=_vmid)

    def get_bind(self):
        return SimpleNamespace(
            dialect=SimpleNamespace(name="postgresql"), engine="engine"
        )

    def commit(self) -> None:
        self.committed = True
        _LOCK_EVENTS.append(("unlock", self))

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


_LOCK_EVENTS: list = []


def test_apply_rule_sync_failure_compensates_inside_one_lock(monkeypatch, apply_env) -> None:
    """同步失敗清 DNS、刪規則要在鎖內完成，只取一次鎖。"""
    _LOCK_EVENTS.clear()
    monkeypatch.setattr(reverse_proxy_service, "Session", _LockSession)
    monkeypatch.setattr(
        nginx, "lock_config_writes", lambda session: _LOCK_EVENTS.append(("lock", session))
    )

    def failing_sync(_s):
        _LOCK_EVENTS.append("sync")
        raise ProxmoxError("gateway down")

    monkeypatch.setattr(reverse_proxy_service, "_sync_nginx", failing_sync)
    monkeypatch.setattr(
        reverse_proxy_service,
        "_cleanup_managed_dns_record",
        lambda _s, rule: _LOCK_EVENTS.append("cleanup"),
    )
    monkeypatch.setattr(
        rp_repo, "delete_rule", lambda _s, rule: _LOCK_EVENTS.append("delete")
    )

    with pytest.raises(ProxmoxError, match="gateway down"):
        _apply(_LockSession())

    lock_targets = [
        event[1] for event in _LOCK_EVENTS if isinstance(event, tuple) and event[0] == "lock"
    ]
    assert len(lock_targets) == 1
    assert _LOCK_EVENTS.index("sync") < _LOCK_EVENTS.index("cleanup")
    assert _LOCK_EVENTS.index("cleanup") < _LOCK_EVENTS.index("delete")
    delete_index = _LOCK_EVENTS.index("delete")
    unlock_index = next(
        i for i, e in enumerate(_LOCK_EVENTS) if isinstance(e, tuple) and e[0] == "unlock"
    )
    assert delete_index < unlock_index
    assert lock_targets[0].committed is True


def test_set_rule_indexing_sync_failure_restores_inside_one_lock(monkeypatch) -> None:
    """同步失敗把旗標改回原值要在鎖內完成，只取一次鎖。"""
    _LOCK_EVENTS.clear()
    monkeypatch.setattr(reverse_proxy_service, "Session", _LockSession)
    monkeypatch.setattr(
        nginx, "lock_config_writes", lambda session: _LOCK_EVENTS.append(("lock", session))
    )
    rule = _rule(allow_indexing=False)

    def update(_s, changed):
        _LOCK_EVENTS.append(("update", changed.allow_indexing))
        return changed

    monkeypatch.setattr(rp_repo, "list_rules_by_vmid", lambda _s, _vmid: [rule])
    monkeypatch.setattr(rp_repo, "update_rule", update)

    def failing_sync(_s):
        _LOCK_EVENTS.append("sync")
        raise ProxmoxError("gateway down")

    monkeypatch.setattr(reverse_proxy_service, "_sync_nginx", failing_sync)

    with pytest.raises(ProxmoxError, match="gateway down"):
        reverse_proxy_service.set_rule_indexing(_LockSession(), 101, 80, True)

    assert rule.allow_indexing is False
    lock_targets = [
        event[1] for event in _LOCK_EVENTS if isinstance(event, tuple) and event[0] == "lock"
    ]
    assert len(lock_targets) == 1
    # 改成新值、同步失敗、改回原值，三步都在同一把鎖內
    assert _LOCK_EVENTS.index(("update", True)) < _LOCK_EVENTS.index("sync")
    assert _LOCK_EVENTS.index("sync") < _LOCK_EVENTS.index(("update", False))
    unlock_index = next(
        i for i, e in enumerate(_LOCK_EVENTS) if isinstance(e, tuple) and e[0] == "unlock"
    )
    assert _LOCK_EVENTS.index(("update", False)) < unlock_index
