"""Coverage tests for app/api/routes/reverse_proxy.py route branches."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.deps import get_current_user, get_db
from app.api.deps import rate_limit as rate_limit_deps
from app.api.routes import reverse_proxy as routes
from app.core.request_context import RequestContext, set_request_context
from app.exceptions import (
    AppError,
    BadRequestError,
    GatewayTimeoutError,
    NotFoundError,
    ProxmoxError,
    UpstreamServiceError,
)
from app.schemas.reverse_proxy import (
    DomainAvailability,
    ReverseProxyCertificate,
    ReverseProxyHttpServer,
    ReverseProxyRuleCreate,
    ReverseProxyRuleUpdate,
    ReverseProxyRuntimeSnapshot,
    ReverseProxySetupContext,
    ReverseProxyStreamServer,
    ReverseProxyZoneOption,
)

SESSION = object()
ADMIN = SimpleNamespace(id=uuid.uuid4(), is_superuser=True)
STUDENT = SimpleNamespace(id=uuid.uuid4(), is_superuser=False)


def _rule(vmid: int = 101, domain: str = "a.example.com", port: int = 80):
    return SimpleNamespace(
        id=uuid.uuid4(),
        vmid=vmid,
        vm_ip="10.0.0.5",
        domain=domain,
        zone_id="zone-1",
        internal_port=port,
        enable_https=True,
        allow_indexing=False,
        dns_provider="cloudflare",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


def _raise(exc: BaseException):
    def raiser(*args, **kwargs):
        raise exc

    return raiser


@pytest.fixture(autouse=True)
def _reset_cache(monkeypatch):
    routes._runtime_cache.entry = None
    routes._setup_context_cache.entries.clear()
    routes._domain_availability_cache.clear()
    monkeypatch.setattr(
        routes, "can_bypass_resource_ownership", lambda user: user.is_superuser
    )
    # 建立／更新成功後會寫稽核；直接呼叫路由時用記錄替身，不碰資料庫。
    monkeypatch.setattr(routes.audit_service, "log_action", lambda **kwargs: None)
    yield
    routes._runtime_cache.entry = None
    routes._setup_context_cache.entries.clear()
    routes._domain_availability_cache.clear()


@pytest.fixture
def access_calls(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(
        routes,
        "check_firewall_access",
        lambda *, vmid, current_user, session: calls.append(vmid),
    )
    return calls


@pytest.fixture
def firewall(monkeypatch):
    calls: list[tuple] = []
    fake = SimpleNamespace(
        publish_vm_service=lambda vmid, spec, session: calls.append(
            ("publish", vmid, spec.port, spec.domain)
        ),
        replace_vm_service=lambda vmid, current, spec, session: calls.append(
            ("replace", vmid, current.port, spec.port)
        ),
        unpublish_vm_service=lambda vmid, ref, session: calls.append(
            ("unpublish", vmid, ref.port)
        ),
        move_vm_service=lambda old_vmid, old_spec, new_vmid, replacement, session: (
            calls.append(
                (
                    "move",
                    old_vmid,
                    new_vmid,
                    old_spec.port,
                    old_spec.domain,
                    replacement.port,
                    replacement.domain,
                )
            )
        ),
        list_vm_published_services=lambda vmid, session: [],
        _get_publishable_vm_ip=lambda vmid, session: "10.0.0.9",
    )
    monkeypatch.setattr(routes, "firewall_service", fake)
    monkeypatch.setattr(
        routes,
        "cloudflare_service",
        SimpleNamespace(
            get_zone=lambda *, session, zone_id: SimpleNamespace(name="example.com")
        ),
    )
    return fake, calls


# ---------------------------------------------------------------------------
# visibility helpers
# ---------------------------------------------------------------------------


def test_visible_rules_admin_sees_all_and_student_is_filtered(monkeypatch) -> None:
    rules = [_rule(101), _rule(202)]
    monkeypatch.setattr(routes.rp_repo, "list_rules", lambda session: rules)
    monkeypatch.setattr(
        routes.resource_access,
        "list_reachable_vmids",
        lambda *, session, user: {202},
    )

    assert routes._get_visible_rules(SESSION, ADMIN) == rules
    assert routes._get_visible_rules(SESSION, STUDENT) == [rules[1]]

    listed = routes.list_reverse_proxy_rules(SESSION, STUDENT)
    assert [rule.vmid for rule in listed] == [202]
    assert listed[0].dns_provider == "cloudflare"


def _snapshot(**kwargs) -> ReverseProxyRuntimeSnapshot:
    return ReverseProxyRuntimeSnapshot(
        version="1.27",
        active=True,
        config_valid=True,
        http_servers=[
            ReverseProxyHttpServer(name="vm101-a", vmid=101, domain="a.example.com"),
            ReverseProxyHttpServer(name="vm202-b", vmid=202, domain="b.example.com"),
        ],
        stream_servers=[
            ReverseProxyStreamServer(name="s", vmid=101, listen=2222, protocol="tcp")
        ],
        certificates=[ReverseProxyCertificate(name="cert")],
        **kwargs,
    )


def test_filter_runtime_snapshot_hides_admin_only_sections(monkeypatch) -> None:
    snapshot = _snapshot()
    monkeypatch.setattr(
        routes,
        "_get_visible_rules",
        lambda session, user: [_rule(202, "b.example.com")],
    )
    monkeypatch.setattr(
        routes.reverse_proxy_service,
        "build_runtime_name",
        lambda vmid, domain: f"vm{vmid}-{domain[0]}",
    )

    assert routes._filter_runtime_snapshot(snapshot, SESSION, ADMIN) is snapshot
    filtered = routes._filter_runtime_snapshot(snapshot, SESSION, STUDENT)

    assert [server.name for server in filtered.http_servers] == ["vm202-b"]
    assert filtered.stream_servers == []
    assert filtered.certificates == []
    assert filtered.version == "1.27"


# ---------------------------------------------------------------------------
# runtime snapshot cache
# ---------------------------------------------------------------------------


def _clock(monkeypatch, value: list[float]) -> None:
    monkeypatch.setattr(routes, "time", SimpleNamespace(monotonic=lambda: value[0]))


def test_runtime_snapshot_success_is_cached(monkeypatch) -> None:
    now = [100.0]
    _clock(monkeypatch, now)
    calls: list[int] = []
    snapshot = _snapshot()

    def fetch(*, session):
        calls.append(1)
        return snapshot

    monkeypatch.setattr(routes.nginx_runtime_service, "get_runtime_snapshot", fetch)

    assert routes._load_runtime_snapshot(SESSION) is snapshot
    now[0] = 110.0
    assert routes._load_runtime_snapshot(SESSION) is snapshot
    assert calls == [1]
    now[0] = 200.0
    routes._load_runtime_snapshot(SESSION)
    assert calls == [1, 1]


@pytest.mark.parametrize(
    "error",
    [BadRequestError("gateway not configured"), ProxmoxError("ssh failed")],
)
def test_runtime_snapshot_known_errors_keep_message(monkeypatch, error) -> None:
    _clock(monkeypatch, [0.0])
    monkeypatch.setattr(
        routes.nginx_runtime_service, "get_runtime_snapshot", _raise(error)
    )

    snapshot = routes._load_runtime_snapshot(SESSION)

    assert snapshot.runtime_error == str(error)


def test_runtime_snapshot_unexpected_error_is_generic(monkeypatch) -> None:
    _clock(monkeypatch, [0.0])
    monkeypatch.setattr(
        routes.nginx_runtime_service,
        "get_runtime_snapshot",
        _raise(RuntimeError("secret host details")),
    )

    snapshot = routes._load_runtime_snapshot(SESSION)

    assert snapshot.runtime_error
    assert "secret" not in snapshot.runtime_error


def test_get_runtime_snapshot_masks_error_for_non_admin(monkeypatch) -> None:
    failing = ReverseProxyRuntimeSnapshot(runtime_error="ssh root@10.0.0.1 failed")
    monkeypatch.setattr(routes, "_load_runtime_snapshot", lambda session: failing)
    monkeypatch.setattr(routes, "_get_visible_rules", lambda session, user: [])

    admin_view = routes.get_runtime_snapshot(SESSION, ADMIN)
    student_view = routes.get_runtime_snapshot(SESSION, STUDENT)

    assert admin_view.runtime_error == "ssh root@10.0.0.1 failed"
    assert student_view.runtime_error
    assert "10.0.0.1" not in student_view.runtime_error


# ---------------------------------------------------------------------------
# simple read routes
# ---------------------------------------------------------------------------


def _setup_context(**kwargs) -> ReverseProxySetupContext:
    return ReverseProxySetupContext(
        enabled=True,
        gateway_ready=True,
        cloudflare_ready=True,
        zones=[ReverseProxyZoneOption(id="zone-1", name="example.com")],
        default_dns_target_type="A",
        default_dns_target_value="203.0.113.10",
        **kwargs,
    )


def test_setup_context_hides_dns_target_and_raw_reason_from_non_admin(
    monkeypatch,
) -> None:
    safe_reason = routes.t("reverseProxy.gatewayNotConfigured")
    context = _setup_context(
        reasons=[safe_reason, "Cloudflare API error: token=secret-value"]
    )
    monkeypatch.setattr(
        routes.reverse_proxy_service,
        "get_reverse_proxy_setup_context",
        lambda *, session: context,
    )

    admin_view = routes.get_setup_context(SESSION, ADMIN)
    student_view = routes.get_setup_context(SESSION, STUDENT)

    assert admin_view.default_dns_target_type == "A"
    assert admin_view.default_dns_target_value == "203.0.113.10"
    assert admin_view.reasons == context.reasons
    assert student_view.default_dns_target_type is None
    assert student_view.default_dns_target_value is None
    assert student_view.reasons == [
        safe_reason,
        routes.t("reverseProxy.cloudflareUnavailable"),
    ]
    assert "secret-value" not in " ".join(student_view.reasons)


def test_setup_context_and_domain_availability(monkeypatch) -> None:
    monkeypatch.setattr(
        routes.reverse_proxy_service,
        "get_reverse_proxy_setup_context",
        lambda *, session: _setup_context(),
    )
    seen: list = []
    monkeypatch.setattr(
        routes.reverse_proxy_service,
        "check_domain_availability",
        lambda session, domain, *, exclude_rule_id: (
            seen.append(exclude_rule_id)
            or DomainAvailability(domain=domain, available=True)
        ),
    )
    rule_id = uuid.uuid4()

    assert routes.get_setup_context(SESSION, STUDENT).default_dns_target_value is None
    assert routes.get_setup_context(SESSION, ADMIN).default_dns_target_value == (
        "203.0.113.10"
    )
    assert routes.get_domain_availability("a.example.com", SESSION, STUDENT).available
    assert routes.get_domain_availability(
        "a.example.com", SESSION, STUDENT, exclude_rule_id=str(rule_id)
    ).available
    assert seen == [None, rule_id]

    with pytest.raises(HTTPException) as exc:
        routes.get_domain_availability(
            "a.example.com", SESSION, STUDENT, exclude_rule_id="not-a-uuid"
        )
    assert exc.value.status_code == 400


def test_setup_context_and_domain_availability_are_cached(monkeypatch) -> None:
    setup_calls: list[int] = []
    monkeypatch.setattr(
        routes.reverse_proxy_service,
        "get_reverse_proxy_setup_context",
        lambda *, session: setup_calls.append(1) or _setup_context(),
    )
    availability_calls: list[int] = []
    monkeypatch.setattr(
        routes.reverse_proxy_service,
        "check_domain_availability",
        lambda session, domain, *, exclude_rule_id: (
            availability_calls.append(1)
            or DomainAvailability(domain=domain, available=True)
        ),
    )

    routes.get_setup_context(SESSION, STUDENT)
    routes.get_setup_context(SESSION, ADMIN)
    assert setup_calls == [1]

    routes.get_domain_availability("a.example.com", SESSION, STUDENT)
    routes.get_domain_availability("a.example.com", SESSION, STUDENT)
    assert availability_calls == [1]


def test_setup_context_cache_is_per_language(monkeypatch) -> None:
    """先用中文快取到的 reasons 不能被英文請求沿用，否則遮罩比不到安全文案。"""
    setup_calls: list[str] = []

    def fetch(*, session):
        setup_calls.append(routes.get_current_language())
        return _setup_context(reasons=[routes.t("reverseProxy.gatewayNotConfigured")])

    monkeypatch.setattr(
        routes.reverse_proxy_service, "get_reverse_proxy_setup_context", fetch
    )
    try:
        set_request_context(RequestContext(language="zh-TW"))
        zh_reason = routes.t("reverseProxy.gatewayNotConfigured")
        assert routes.get_setup_context(SESSION, STUDENT).reasons == [zh_reason]

        set_request_context(RequestContext(language="en"))
        en_reason = routes.t("reverseProxy.gatewayNotConfigured")
        en_unavailable = routes.t("reverseProxy.cloudflareUnavailable")
        assert en_reason != zh_reason
        student_view = routes.get_setup_context(SESSION, STUDENT)
        admin_view = routes.get_setup_context(SESSION, ADMIN)
    finally:
        set_request_context(RequestContext())

    assert setup_calls == ["zh-TW", "en"]
    assert student_view.reasons == [en_reason]
    assert admin_view.reasons == [en_reason]
    assert en_unavailable not in student_view.reasons


def test_domain_availability_cache_is_per_language(monkeypatch) -> None:
    calls: list[str] = []

    def check(session, domain, *, exclude_rule_id):
        calls.append(routes.get_current_language())
        return DomainAvailability(
            domain=domain,
            available=False,
            reason="system",
            message=routes.t("reverseProxy.domainAlreadyTaken", domain=domain),
        )

    monkeypatch.setattr(
        routes.reverse_proxy_service, "check_domain_availability", check
    )
    try:
        set_request_context(RequestContext(language="zh-TW"))
        zh_message = routes.get_domain_availability(
            "a.example.com", SESSION, STUDENT
        ).message

        set_request_context(RequestContext(language="en"))
        en_message = routes.get_domain_availability(
            "a.example.com", SESSION, STUDENT
        ).message
    finally:
        set_request_context(RequestContext())

    assert calls == ["zh-TW", "en"]
    assert zh_message != en_message
    assert en_message == "Domain a.example.com is already used by another VM"


def test_domain_availability_cache_normalizes_domain_and_evicts(monkeypatch) -> None:
    now = [100.0]
    _clock(monkeypatch, now)
    calls: list[str] = []
    monkeypatch.setattr(
        routes.reverse_proxy_service,
        "check_domain_availability",
        lambda session, domain, *, exclude_rule_id: (
            calls.append(domain) or DomainAvailability(domain=domain, available=True)
        ),
    )

    # 大小寫與空白差異視為同一筆查詢，只打一次 Cloudflare。
    routes.get_domain_availability(" A.Example.COM ", SESSION, STUDENT)
    routes.get_domain_availability("a.example.com", SESSION, STUDENT)
    assert calls == [" A.Example.COM "]

    # 過期項目在下一次寫入時被清掉。
    now[0] = 200.0
    routes.get_domain_availability("b.example.com", SESSION, STUDENT)
    assert len(routes._domain_availability_cache) == 1

    # 筆數上限：寫入時先丟最舊的。
    monkeypatch.setattr(routes, "_DOMAIN_AVAILABILITY_CACHE_MAX_ENTRIES", 3)
    for index in range(5):
        now[0] += 1.0
        routes.get_domain_availability(f"d{index}.example.com", SESSION, STUDENT)
    assert len(routes._domain_availability_cache) == 3
    cached_domains = {key[1] for key in routes._domain_availability_cache}
    assert cached_domains == {"d2.example.com", "d3.example.com", "d4.example.com"}


def test_setup_context_and_domain_availability_are_rate_limited(monkeypatch) -> None:
    async def deny(_redis, *, key, limit, window_seconds, scope=""):
        return False, {"window_seconds": window_seconds}

    async def fake_get_redis():
        return object()

    monkeypatch.setattr(rate_limit_deps, "check_rate_limit_by_key", deny)
    monkeypatch.setattr(rate_limit_deps, "get_redis", fake_get_redis)

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[get_current_user] = lambda: STUDENT
    app.dependency_overrides[get_db] = lambda: object()

    with TestClient(app) as client:
        assert client.get("/reverse-proxy/setup-context").status_code == 429
        assert (
            client.get(
                "/reverse-proxy/domain-availability?domain=a.example.com"
            ).status_code
            == 429
        )


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


def _create_body() -> ReverseProxyRuleCreate:
    return ReverseProxyRuleCreate(
        vmid=101, zone_id="zone-1", hostname_prefix="app", internal_port=8080
    )


def test_create_rule_publishes_domain_service(access_calls, firewall) -> None:
    _, calls = firewall

    result = routes.create_reverse_proxy_rule(_create_body(), SESSION, STUDENT)

    assert result.message
    assert access_calls == [101]
    assert calls == [("publish", 101, 8080, "app.example.com")]


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (BadRequestError("domain taken"), 400),
        (ProxmoxError("pve down"), 502),
        (RuntimeError("boom"), 500),
    ],
)
def test_create_rule_maps_errors(access_calls, firewall, error, status) -> None:
    fake, _ = firewall
    fake.publish_vm_service = _raise(error)

    with pytest.raises(HTTPException) as exc:
        routes.create_reverse_proxy_rule(_create_body(), SESSION, STUDENT)

    assert exc.value.status_code == status


def test_create_rule_audits_success(access_calls, firewall, monkeypatch) -> None:
    audits: list[dict] = []
    monkeypatch.setattr(
        routes.audit_service, "log_action", lambda **kwargs: audits.append(kwargs)
    )

    routes.create_reverse_proxy_rule(_create_body(), SESSION, STUDENT)

    assert len(audits) == 1
    assert audits[0]["vmid"] == 101
    assert audits[0]["action"] == routes.AuditAction.reverse_proxy_rule_update
    assert audits[0]["details"].startswith(
        "Created reverse proxy rule (vmid=101 domain=app.example.com zone=zone-1 "
        "port=8080/tcp "
    )


@pytest.mark.parametrize(
    "error",
    [
        UpstreamServiceError("Cloudflare API connection failed"),
        GatewayTimeoutError("Cloudflare API timed out"),
        NotFoundError("zone not found"),
    ],
)
def test_create_rule_keeps_app_error_status(access_calls, firewall, error) -> None:
    fake, _ = firewall
    fake.publish_vm_service = _raise(error)

    with pytest.raises(AppError) as exc:
        routes.create_reverse_proxy_rule(_create_body(), SESSION, STUDENT)

    assert exc.value is error
    assert exc.value.status_code in (404, 502, 504)


# ---------------------------------------------------------------------------
# update
# ---------------------------------------------------------------------------


def _update_body(vmid: int = 101, port: int = 8080) -> ReverseProxyRuleUpdate:
    return ReverseProxyRuleUpdate(
        vmid=vmid, zone_id="zone-1", hostname_prefix="app", internal_port=port
    )


def test_rule_routes_carry_allow_indexing(monkeypatch, access_calls, firewall) -> None:
    """建立、改網址、換機器都要帶著收錄設定；列表也要看得到，否則一改就被重設成不收錄。"""
    fake, _calls = firewall
    specs: list = []
    fake.publish_vm_service = lambda vmid, spec, session: specs.append(spec)
    fake.replace_vm_service = lambda vmid, current, spec, session: specs.append(spec)
    fake.move_vm_service = lambda old_vmid, old_spec, new_vmid, replacement, session: (
        specs.append(replacement)
    )
    rule = _rule(101, port=80)
    rule.allow_indexing = True
    monkeypatch.setattr(routes.rp_repo, "get_rule", lambda session, rule_id: rule)
    monkeypatch.setattr(routes.rp_repo, "list_rules", lambda session: [rule])
    monkeypatch.setattr(
        routes.reverse_proxy_service, "assert_domain_available", lambda *a, **k: None
    )

    routes.create_reverse_proxy_rule(
        _create_body().model_copy(update={"allow_indexing": True}), SESSION, ADMIN
    )
    for vmid in (101, 202):
        routes.update_reverse_proxy_rule(
            str(rule.id),
            _update_body(vmid).model_copy(update={"allow_indexing": True}),
            SESSION,
            ADMIN,
        )

    assert [spec.allow_indexing for spec in specs] == [True, True, True]
    assert routes.list_reverse_proxy_rules(SESSION, ADMIN)[0].allow_indexing is True


@pytest.fixture
def existing(monkeypatch):
    rule = _rule(101, port=80)
    monkeypatch.setattr(routes.rp_repo, "get_rule", lambda session, rule_id: rule)
    monkeypatch.setattr(
        routes.reverse_proxy_service,
        "assert_domain_available",
        lambda *args, **kwargs: None,
    )
    return rule


def test_update_rule_rejects_invalid_id() -> None:
    with pytest.raises(HTTPException) as exc:
        routes.update_reverse_proxy_rule("nope", _update_body(), SESSION, STUDENT)
    assert exc.value.status_code == 400


def test_update_rule_missing_is_404(monkeypatch) -> None:
    monkeypatch.setattr(routes.rp_repo, "get_rule", lambda session, rule_id: None)
    with pytest.raises(HTTPException) as exc:
        routes.update_reverse_proxy_rule(
            str(uuid.uuid4()), _update_body(), SESSION, STUDENT
        )
    assert exc.value.status_code == 404


def test_update_rule_moves_to_other_vm(access_calls, firewall, existing) -> None:
    _, calls = firewall

    routes.update_reverse_proxy_rule(
        str(existing.id), _update_body(202, 8080), SESSION, STUDENT
    )

    assert access_calls == [101, 202]
    assert calls == [("move", 101, 202, 80, "a.example.com", 8080, "app.example.com")]


def test_update_rule_other_vm_port_already_published(
    access_calls, firewall, existing
) -> None:
    fake, calls = firewall
    fake.list_vm_published_services = lambda vmid, session: [
        SimpleNamespace(port=8080, protocol="tcp")
    ]

    with pytest.raises(HTTPException) as exc:
        routes.update_reverse_proxy_rule(
            str(existing.id), _update_body(202, 8080), SESSION, STUDENT
        )

    assert exc.value.status_code == 400
    assert calls == []


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (NotFoundError("zone missing"), 404),
        (ProxmoxError("pve down"), 502),
        (RuntimeError("boom"), 500),
    ],
)
def test_update_rule_maps_errors(
    access_calls, firewall, existing, error, status
) -> None:
    fake, _ = firewall
    fake.replace_vm_service = _raise(error)

    with pytest.raises(HTTPException) as exc:
        routes.update_reverse_proxy_rule(
            str(existing.id), _update_body(), SESSION, STUDENT
        )

    assert exc.value.status_code == status


def test_update_rule_audits_same_vm_and_cross_vm(
    access_calls, firewall, existing, monkeypatch
) -> None:
    audits: list[dict] = []
    monkeypatch.setattr(
        routes.audit_service, "log_action", lambda **kwargs: audits.append(kwargs)
    )

    routes.update_reverse_proxy_rule(
        str(existing.id), _update_body(101, 8080), SESSION, STUDENT
    )
    routes.update_reverse_proxy_rule(
        str(existing.id), _update_body(202, 8080), SESSION, STUDENT
    )

    assert len(audits) == 2
    for audit in audits:
        assert audit["action"] == routes.AuditAction.reverse_proxy_rule_update
    assert audits[0]["vmid"] == 101
    assert audits[1]["vmid"] == 202
    assert "vmid=101->101" in audits[0]["details"]
    assert "vmid=101->202" in audits[1]["details"]
    assert "a.example.com->app.example.com" in audits[1]["details"]
    assert "port=80->8080/tcp" in audits[1]["details"]


@pytest.mark.parametrize(
    "error",
    [
        UpstreamServiceError("Cloudflare API connection failed"),
        GatewayTimeoutError("Cloudflare API timed out"),
    ],
)
def test_update_rule_keeps_app_error_status(
    access_calls, firewall, existing, error
) -> None:
    fake, _ = firewall
    fake.replace_vm_service = _raise(error)

    with pytest.raises(AppError) as exc:
        routes.update_reverse_proxy_rule(
            str(existing.id), _update_body(), SESSION, STUDENT
        )

    assert exc.value is error
    assert exc.value.status_code in (502, 504)


def test_update_rule_move_failure_returns_500_without_audit(
    access_calls, firewall, existing, monkeypatch
) -> None:
    """換機失敗時路由只轉成 500，不寫稽核；還原舊服務由 move_vm_service 負責。"""
    fake, _ = firewall
    fake.move_vm_service = _raise(RuntimeError("gateway down"))
    audits: list[dict] = []
    monkeypatch.setattr(
        routes.audit_service, "log_action", lambda **kwargs: audits.append(kwargs)
    )

    with pytest.raises(HTTPException) as exc:
        routes.update_reverse_proxy_rule(
            str(existing.id), _update_body(202, 8080), SESSION, STUDENT
        )

    assert exc.value.status_code == 500
    assert audits == []


def test_update_rule_move_proxmox_error_is_502(
    access_calls, firewall, existing
) -> None:
    fake, _ = firewall
    fake.move_vm_service = _raise(ProxmoxError("nginx sync failed"))

    with pytest.raises(HTTPException) as exc:
        routes.update_reverse_proxy_rule(
            str(existing.id), _update_body(202, 8080), SESSION, STUDENT
        )

    assert exc.value.status_code == 502


# ---------------------------------------------------------------------------
# delete
# ---------------------------------------------------------------------------


def test_delete_rule_rejects_invalid_id() -> None:
    with pytest.raises(HTTPException) as exc:
        routes.delete_reverse_proxy_rule("bad", SESSION, STUDENT)
    assert exc.value.status_code == 400


def test_delete_rule_missing_is_404(monkeypatch) -> None:
    monkeypatch.setattr(routes.rp_repo, "get_rule", lambda session, rule_id: None)
    with pytest.raises(HTTPException) as exc:
        routes.delete_reverse_proxy_rule(str(uuid.uuid4()), SESSION, STUDENT)
    assert exc.value.status_code == 404


def test_delete_rule_unpublishes_and_audits(
    access_calls, firewall, existing, monkeypatch
) -> None:
    _, calls = firewall
    audits: list[dict] = []
    monkeypatch.setattr(
        routes.audit_service, "log_action", lambda **kwargs: audits.append(kwargs)
    )

    result = routes.delete_reverse_proxy_rule(str(existing.id), SESSION, STUDENT)

    assert result.message
    assert access_calls == [101]
    assert calls == [("unpublish", 101, 80)]
    assert audits[0]["vmid"] == 101
    assert audits[0]["action"] == routes.AuditAction.reverse_proxy_rule_delete


@pytest.mark.parametrize(
    ("error", "status"),
    [(ProxmoxError("pve down"), 502), (RuntimeError("boom"), 500)],
)
def test_delete_rule_maps_errors(
    access_calls, firewall, existing, error, status
) -> None:
    fake, _ = firewall
    fake.unpublish_vm_service = _raise(error)

    with pytest.raises(HTTPException) as exc:
        routes.delete_reverse_proxy_rule(str(existing.id), SESSION, STUDENT)

    assert exc.value.status_code == status


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------


def test_sync_rules_rebuilds_both_configs(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(
        routes.reverse_proxy_service,
        "sync_to_gateway",
        lambda *, session: calls.append("proxy"),
    )
    monkeypatch.setattr(
        routes.nat_service, "sync_to_gateway", lambda *, session: calls.append("nat")
    )
    monkeypatch.setattr(
        routes.audit_service,
        "log_action",
        lambda **kwargs: calls.append(kwargs["action"].value),
    )

    result = routes.sync_reverse_proxy_rules(SESSION, ADMIN)

    assert result.message
    assert calls == ["proxy", "nat", "reverse_proxy_rule_sync"]


@pytest.mark.parametrize(
    ("error", "status"),
    [(ProxmoxError("pve down"), 502), (RuntimeError("boom"), 500)],
)
def test_sync_rules_maps_errors(monkeypatch, error, status) -> None:
    monkeypatch.setattr(routes.reverse_proxy_service, "sync_to_gateway", _raise(error))

    with pytest.raises(HTTPException) as exc:
        routes.sync_reverse_proxy_rules(SESSION, ADMIN)

    assert exc.value.status_code == status
