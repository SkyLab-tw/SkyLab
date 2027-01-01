"""回歸測試：配號池與保留 port、nginx 設定鎖用獨立連線、未登記機器與
非唯一約束的 IntegrityError 誤報。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError

import app.infrastructure.ssh as ssh_pkg
import app.repositories.gateway_config as gw_repo
import app.repositories.nat_rule as nat_repo
from app.exceptions import BadRequestError
from app.services.network import (
    ip_management_service,
    nat_service,
)
from app.services.network import nginx_gateway_service as nginx

# ─── 使用者自選的對外 port ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("port", "protocol"),
    [
        (51820, "udp"),  # NetBird 在 Gateway 上可能已在監聽
        (53, "tcp"),
        (53, "udp"),  # DNS
        (68, "udp"),  # DHCP 用戶端
    ],
)
def test_check_port_available_rejects_well_known_gateway_ports(
    monkeypatch: pytest.MonkeyPatch, port: int, protocol: str
) -> None:
    monkeypatch.setattr(nat_repo, "is_external_port_taken", lambda *_a: False)
    with pytest.raises(BadRequestError):
        nat_service.check_port_available(port, protocol, object())


def test_check_port_available_enforces_the_configured_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ip_management_service,
        "get_subnet_config",
        lambda _session: SimpleNamespace(
            forward_port_start=30000, forward_port_end=30004
        ),
    )
    monkeypatch.setattr(nat_repo, "is_external_port_taken", lambda *_a: False)
    session = SimpleNamespace(get=lambda *_a, **_k: None)

    for outside in (29999, 30005, 51820):
        with pytest.raises(BadRequestError):
            nat_service.check_port_available(outside, "udp", session)

    nat_service.check_port_available(30002, "udp", session)


# ─── 未登記機器與 IntegrityError 的判讀 ─────────────────────────────


def test_apply_nat_rule_rejects_vmid_not_in_resource_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[Any] = []
    monkeypatch.setattr(nat_service, "check_port_available", lambda *a, **k: None)
    monkeypatch.setattr(nat_service, "assert_publishable_vm_ip", lambda *a, **k: None)
    monkeypatch.setattr(
        nat_repo, "create_rule", lambda session, rule: created.append(rule) or rule
    )
    session = SimpleNamespace(get=lambda *_a, **_k: None)

    with pytest.raises(BadRequestError):
        nat_service.apply_nat_rule(
            session=session,
            vmid=999,
            vm_ip="10.0.0.5",
            external_port=30010,
            internal_port=80,
            protocol="tcp",
        )
    assert created == []


def test_apply_nat_rule_reraises_non_unique_integrity_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeSession:
        rolled_back = False

        def get(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(vmid=150)

        def rollback(self) -> None:
            self.rolled_back = True

    def foreign_key_create_rule(_session: Any, _rule: Any) -> Any:
        raise IntegrityError(
            "INSERT",
            {},
            Exception(
                'insert or update on table "nat_rule" violates foreign key '
                'constraint "nat_rule_vmid_fkey"'
            ),
        )

    synced: list[Any] = []
    monkeypatch.setattr(nat_repo, "create_rule", foreign_key_create_rule)
    monkeypatch.setattr(nat_service, "_sync_nginx_stream", synced.append)
    monkeypatch.setattr(nat_service, "check_port_available", lambda *a, **k: None)
    monkeypatch.setattr(nat_service, "assert_publishable_vm_ip", lambda *a, **k: None)
    session = FakeSession()

    with pytest.raises(IntegrityError):
        nat_service.apply_nat_rule(
            session=session,
            vmid=150,
            vm_ip="10.0.0.5",
            external_port=30010,
            internal_port=80,
            protocol="tcp",
        )
    assert session.rolled_back is True
    assert synced == []


@pytest.mark.parametrize(
    ("constraint_name", "expected"),
    [
        ("uq_nat_rule_host_external_port_protocol", True),
        ("nat_rule_vmid_fkey", False),
    ],
)
def test_unique_violation_detection_uses_driver_constraint_name(
    constraint_name: str, expected: bool
) -> None:
    orig = SimpleNamespace(diag=SimpleNamespace(constraint_name=constraint_name))
    assert (
        nat_service._is_external_port_unique_violation(
            IntegrityError("INSERT", {}, orig)
        )
        is expected
    )


# ─── 鎖用獨立連線，寫完就釋放 ──────────────────────────────────────


class _Client:
    def close(self) -> None:
        pass


def _patch_gateway(monkeypatch: pytest.MonkeyPatch, events: list[Any]) -> None:
    monkeypatch.setattr(
        gw_repo,
        "get_gateway_config",
        lambda _session: SimpleNamespace(
            host="10.0.0.2",
            ssh_port=22,
            ssh_user="root",
            encrypted_private_key="enc",
        ),
    )
    monkeypatch.setattr(gw_repo, "get_decrypted_private_key", lambda _config: "PEM")
    monkeypatch.setattr(
        nginx, "lock_config_writes", lambda session: events.append(("lock", session))
    )
    monkeypatch.setattr(
        nat_repo, "list_rules", lambda _session: events.append("list") or []
    )
    monkeypatch.setattr(ssh_pkg, "create_key_client", lambda *_a: _Client())
    monkeypatch.setattr(
        nginx,
        "write_validated_config",
        lambda _client, path, _content: events.append(("write", path)),
    )


def _fake_session_class(events: list[Any]) -> type:
    class FakeSession:
        def __init__(self, bind: Any = None) -> None:
            self.bind = bind
            self.committed = False
            self.closed = False

        def get_bind(self) -> Any:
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

    return FakeSession


def test_sync_uses_an_independent_session_for_the_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[Any] = []
    _patch_gateway(monkeypatch, events)
    fake_session = _fake_session_class(events)
    monkeypatch.setattr(nat_service, "Session", fake_session)

    caller = fake_session()
    nat_service._sync_nginx_stream(caller)

    lock_targets = [
        target
        for event in events
        if isinstance(event, tuple) and event[0] == "lock"
        for target in [event[1]]
    ]
    assert len(lock_targets) == 1
    assert lock_targets[0] is not caller
    assert isinstance(lock_targets[0], fake_session)
    # 鎖在寫完後就釋放（獨立連線 commit），呼叫端自己的交易不被 commit
    assert lock_targets[0].committed is True
    assert lock_targets[0].closed is True
    assert caller.committed is False
    assert events.index(("lock", lock_targets[0])) < events.index("list")


def test_sync_then_delete_holds_one_lock_across_sync_and_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[Any] = []
    _patch_gateway(monkeypatch, events)
    fake_session = _fake_session_class(events)
    monkeypatch.setattr(nat_service, "Session", fake_session)
    doomed = SimpleNamespace(
        id="a",
        vmid=150,
        vm_ip="10.0.0.5",
        external_port=30010,
        internal_port=80,
        protocol="tcp",
    )
    kept = SimpleNamespace(
        id="b",
        vmid=151,
        vm_ip="10.0.0.6",
        external_port=30011,
        internal_port=80,
        protocol="tcp",
    )
    monkeypatch.setattr(
        nat_repo,
        "list_rules",
        lambda _session: events.append("list") or [doomed, kept],
    )
    monkeypatch.setattr(
        nat_repo,
        "delete_rules",
        lambda _session, rules: events.append(("delete", list(rules))),
    )

    caller = fake_session()
    nat_service._sync_then_delete(caller, [doomed])

    lock_targets = [
        event[1] for event in events if isinstance(event, tuple) and event[0] == "lock"
    ]
    assert len(lock_targets) == 1  # 內層同步沿用外層的鎖，不另開第二把
    delete_index = next(
        i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "delete"
    )
    unlock_index = next(
        i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "unlock"
    )
    assert delete_index < unlock_index
    assert lock_targets[0].committed is True
    assert caller.committed is False


# ─── 沿用舊 port 時略過配號池檢查 ───────────────────────────────────


def test_check_port_available_enforce_pool_false_allows_outside_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ip_management_service,
        "get_subnet_config",
        lambda _session: SimpleNamespace(
            forward_port_start=30000, forward_port_end=39999
        ),
    )
    monkeypatch.setattr(nat_repo, "is_external_port_taken", lambda *_a: False)
    session = SimpleNamespace(get=lambda *_a, **_k: None)

    with pytest.raises(BadRequestError):
        nat_service.check_port_available(8080, "tcp", session)
    nat_service.check_port_available(8080, "tcp", session, enforce_pool=False)
    # 略過配號池不代表放行保留 port 與已被占用的 port
    with pytest.raises(BadRequestError):
        nat_service.check_port_available(53, "tcp", session, enforce_pool=False)
    monkeypatch.setattr(nat_repo, "is_external_port_taken", lambda *_a: True)
    with pytest.raises(BadRequestError):
        nat_service.check_port_available(8080, "tcp", session, enforce_pool=False)


def test_apply_nat_rule_enforce_pool_false_uses_real_port_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """配號池 30000–39999、既有對外 port 8080：編輯內部 port 時新規則要建得起來。"""
    monkeypatch.setattr(
        ip_management_service,
        "get_subnet_config",
        lambda _session: SimpleNamespace(
            forward_port_start=30000, forward_port_end=39999
        ),
    )
    monkeypatch.setattr(nat_repo, "is_external_port_taken", lambda *_a: False)
    monkeypatch.setattr(nat_repo, "create_rule", lambda _session, rule: rule)
    monkeypatch.setattr(nat_service, "_sync_nginx_stream", lambda _session: None)
    monkeypatch.setattr(nat_service, "assert_publishable_vm_ip", lambda *a, **k: None)
    session = SimpleNamespace(get=lambda *_a, **_k: SimpleNamespace(vmid=150))

    created = nat_service.apply_nat_rule(
        session=session,
        vmid=150,
        vm_ip="10.0.0.5",
        external_port=8080,
        internal_port=8081,
        protocol="tcp",
        enforce_pool=False,
    )
    assert created.external_port == 8080
    assert created.internal_port == 8081

    # 不帶例外旗標時同樣的 8080 仍被配號池擋下
    with pytest.raises(BadRequestError):
        nat_service.apply_nat_rule(
            session=session,
            vmid=150,
            vm_ip="10.0.0.5",
            external_port=8080,
            internal_port=8081,
            protocol="tcp",
        )


def test_apply_nat_rule_sync_failure_compensates_inside_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同步失敗刪規則要在鎖內完成，只取一次鎖。"""
    from app.exceptions import ProxmoxError

    events: list[Any] = []
    _patch_gateway(monkeypatch, events)

    class FakeSession:
        def __init__(self, bind: Any = None) -> None:
            self.committed = False
            self.closed = False

        def get(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(vmid=150)

        def get_bind(self) -> Any:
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

    monkeypatch.setattr(nat_service, "Session", FakeSession)
    monkeypatch.setattr(
        nat_repo, "create_rule", lambda _s, rule: SimpleNamespace(id="nat-1")
    )
    monkeypatch.setattr(
        nat_repo, "delete_rule", lambda _s, rule: events.append(("delete", rule.id))
    )
    monkeypatch.setattr(nat_service, "check_port_available", lambda *a, **k: None)
    monkeypatch.setattr(nat_service, "assert_publishable_vm_ip", lambda *a, **k: None)

    def failing_write(_client: Any, _path: str, _content: str) -> None:
        events.append("write")
        raise ProxmoxError("gateway down")

    monkeypatch.setattr(nginx, "write_validated_config", failing_write)

    with pytest.raises(ProxmoxError, match="gateway down"):
        nat_service.apply_nat_rule(
            session=FakeSession(),
            vmid=150,
            vm_ip="10.0.0.5",
            external_port=30010,
            internal_port=80,
            protocol="tcp",
        )

    lock_targets = [
        event[1] for event in events if isinstance(event, tuple) and event[0] == "lock"
    ]
    assert len(lock_targets) == 1
    assert events.index("write") < next(
        i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "delete"
    )
    delete_index = next(
        i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "delete"
    )
    unlock_index = next(
        i for i, e in enumerate(events) if isinstance(e, tuple) and e[0] == "unlock"
    )
    assert delete_index < unlock_index
