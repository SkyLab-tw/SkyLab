"""app/api/routes/ip_management.py 路由層的單元測試（直接呼叫路由函式，service 全部替換）。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from app.api.routes import ip_management as ipm
from app.models import AuditAction
from app.services.network import firewall_service

SESSION = object()
NOW = datetime(2030, 1, 1, tzinfo=UTC)
STATS = {"total": 254, "used": 4, "available": 250}


def _user() -> Any:
    return SimpleNamespace(id=uuid.uuid4())


@pytest.fixture()
def audits(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(ipm.audit_service, "log_action", lambda **kw: calls.append(kw))
    return calls


def _config() -> Any:
    return SimpleNamespace(
        cidr="10.0.0.0/24",
        gateway="10.0.0.1",
        bridge_name="vmbr1",
        vlan_tag=None,
        gateway_vm_ip="10.0.0.2",
        platform_ip=None,
        forward_port_start=30000,
        forward_port_end=39999,
        forward_public_host=None,
        updated_at=NOW,
    )


@pytest.fixture()
def svc(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"config": _config(), "upserts": [], "deleted": 0}
    s = ipm.ip_management_service
    monkeypatch.setattr(s, "get_subnet_config", lambda session: state["config"])
    monkeypatch.setattr(s, "get_ip_stats", lambda session: STATS)
    monkeypatch.setattr(s, "get_dns_servers", lambda config: "1.1.1.1")
    monkeypatch.setattr(
        s, "get_extra_blocked_subnets", lambda config: ["192.168.0.0/16"]
    )

    def _upsert(session: Any, **kwargs: Any) -> Any:
        state["upserts"].append(kwargs)
        return state["config"]

    def _delete(session: Any) -> None:
        state["deleted"] += 1

    monkeypatch.setattr(s, "upsert_subnet_config", _upsert)
    monkeypatch.setattr(s, "delete_subnet_config", _delete)
    return state


def test_get_subnet_config_none(svc: dict[str, Any]) -> None:
    svc["config"] = None
    assert ipm.get_subnet_config(session=SESSION, _=None) is None


def test_get_subnet_config_present(svc: dict[str, Any]) -> None:
    result = ipm.get_subnet_config(session=SESSION, _=None)
    assert result.cidr == "10.0.0.0/24"
    assert result.dns_servers == "1.1.1.1"
    assert result.extra_blocked_subnets == ["192.168.0.0/16"]
    assert result.available_ips == 250
    assert result.block_sync is None
    assert result.forward_ufw_sync is None


def _body() -> Any:
    # 各欄位的值互不相同，逐欄轉傳時漏傳或對調都會被斷言抓到
    return SimpleNamespace(
        cidr="10.0.0.0/24",
        gateway="10.0.0.1",
        bridge_name="vmbr1",
        vlan_tag=100,
        gateway_vm_ip="10.0.0.2",
        platform_ip="10.0.0.3",
        dns_servers="1.1.1.1",
        extra_blocked_subnets=["192.168.0.0/16"],
        forward_port_start=30000,
        forward_port_end=39999,
        forward_public_host="203.0.113.10",
    )


_UPSERT_FIELDS = (
    "cidr",
    "gateway",
    "bridge_name",
    "vlan_tag",
    "gateway_vm_ip",
    "platform_ip",
    "dns_servers",
    "extra_blocked_subnets",
    "forward_port_start",
    "forward_port_end",
    "forward_public_host",
)


def _expected_upsert(body: Any) -> dict[str, Any]:
    return {name: getattr(body, name) for name in _UPSERT_FIELDS}


def _assert_upsert_forwarded(svc: dict[str, Any], body: Any) -> None:
    # 路由必須把請求的 11 個欄位逐欄原樣轉給 service，少一個或對調都會
    # 在這裡失敗；回應內容由固定的 _config() 組出，不能用回應代替檢查
    assert svc["upserts"] == [_expected_upsert(body)]


def test_upsert_subnet_config_sync_partial_errors(
    monkeypatch: pytest.MonkeyPatch, svc: dict[str, Any], audits: list
) -> None:
    monkeypatch.setattr(
        firewall_service,
        "sync_extra_block_rules",
        lambda: {"extra_blocks": {"errors": [{"vmid": 101, "error": "pve down"}]}},
    )
    from app.services.network import gateway_service

    monkeypatch.setattr(gateway_service, "sync_forward_port_range", lambda *_a: False)
    body = _body()
    result = ipm.upsert_subnet_config(session=SESSION, current_user=_user(), body=body)
    _assert_upsert_forwarded(svc, body)
    assert result.block_sync.errors[0].vmid == 101
    assert result.forward_ufw_sync == "not_configured"
    assert len(audits) == 1
    assert audits[0]["action"] is AuditAction.config_update
    assert "cidr=10.0.0.0/24" in audits[0]["details"]
    assert "blocked=192.168.0.0/16" in audits[0]["details"]
    assert "block_sync_errors=1" in audits[0]["details"]


def test_upsert_subnet_config_sync_raises(
    monkeypatch: pytest.MonkeyPatch, svc: dict[str, Any], audits: list
) -> None:
    def _boom() -> dict:
        raise RuntimeError("sync failed")

    monkeypatch.setattr(firewall_service, "sync_extra_block_rules", _boom)
    from app.services.network import gateway_service

    monkeypatch.setattr(gateway_service, "sync_forward_port_range", lambda *_a: False)
    body = _body()
    result = ipm.upsert_subnet_config(session=SESSION, current_user=_user(), body=body)
    _assert_upsert_forwarded(svc, body)
    assert result.forward_ufw_sync == "not_configured"
    assert result.block_sync.targets == ["192.168.0.0/16"]
    assert result.block_sync.errors[0].vmid is None
    assert result.block_sync.errors[0].error == "sync failed"
    assert len(audits) == 1
    assert "block_sync_errors=1" in audits[0]["details"]


def test_upsert_subnet_config_syncs_ufw_when_forward_range_changes(
    monkeypatch: pytest.MonkeyPatch, svc: dict[str, Any], audits: list
) -> None:
    monkeypatch.setattr(
        firewall_service,
        "sync_extra_block_rules",
        lambda: {"extra_blocks": {"errors": []}},
    )
    calls: list[tuple[int, int]] = []

    def _sync(_session, start: int, end: int) -> bool:
        calls.append((start, end))
        return True

    from app.services.network import gateway_service

    monkeypatch.setattr(gateway_service, "sync_forward_port_range", _sync)
    body = _body()
    body.forward_port_start = 40000
    body.forward_port_end = 49999

    result = ipm.upsert_subnet_config(session=SESSION, current_user=_user(), body=body)

    _assert_upsert_forwarded(svc, body)
    assert svc["upserts"][-1]["forward_port_start"] == 40000
    assert svc["upserts"][-1]["forward_port_end"] == 49999
    assert calls == [(40000, 49999)]
    assert result.forward_ufw_sync == "synced"
    assert "forward_ufw_sync=synced" in audits[0]["details"]


def test_upsert_subnet_config_retries_ufw_sync_when_range_unchanged(
    monkeypatch: pytest.MonkeyPatch, svc: dict[str, Any], audits: list
) -> None:
    # 配號池和既有設定相同（例如上次存檔時同步失敗、設定已先存進 DB）：
    # 再存一次也要重新同步，不能因「沒變」跳過，否則失敗永遠不會重試
    monkeypatch.setattr(
        firewall_service,
        "sync_extra_block_rules",
        lambda: {"extra_blocks": {"errors": []}},
    )
    calls: list[tuple[int, int]] = []

    from app.services.network import gateway_service

    monkeypatch.setattr(
        gateway_service,
        "sync_forward_port_range",
        lambda _s, start, end: calls.append((start, end)) or True,
    )

    body = _body()
    result = ipm.upsert_subnet_config(session=SESSION, current_user=_user(), body=body)

    _assert_upsert_forwarded(svc, body)
    assert calls == [(30000, 39999)]
    assert result.forward_ufw_sync == "synced"
    assert "forward_ufw_sync=synced" in audits[0]["details"]


def test_upsert_subnet_config_records_ufw_sync_failure_but_saves(
    monkeypatch: pytest.MonkeyPatch, svc: dict[str, Any], audits: list
) -> None:
    monkeypatch.setattr(
        firewall_service,
        "sync_extra_block_rules",
        lambda: {"extra_blocks": {"errors": []}},
    )

    def _boom(_session, _start: int, _end: int) -> bool:
        raise RuntimeError("ssh down")

    from app.services.network import gateway_service

    monkeypatch.setattr(gateway_service, "sync_forward_port_range", _boom)
    body = _body()
    body.forward_port_start = 40000
    body.forward_port_end = 49999

    result = ipm.upsert_subnet_config(session=SESSION, current_user=_user(), body=body)

    _assert_upsert_forwarded(svc, body)
    # 同步失敗不擋存檔，但回應要帶 failed，畫面才能提示管理員
    assert svc["upserts"][-1]["forward_port_start"] == 40000
    assert result.forward_ufw_sync == "failed"
    assert "forward_ufw_sync=failed" in audits[0]["details"]


def test_upsert_subnet_config_reports_not_configured_ufw_sync(
    monkeypatch: pytest.MonkeyPatch, svc: dict[str, Any], audits: list
) -> None:
    # Gateway 尚未設定時 sync_forward_port_range 回 False：回應帶
    # not_configured（不算失敗），存檔照常完成
    monkeypatch.setattr(
        firewall_service,
        "sync_extra_block_rules",
        lambda: {"extra_blocks": {"errors": []}},
    )
    from app.services.network import gateway_service

    monkeypatch.setattr(gateway_service, "sync_forward_port_range", lambda *_a: False)
    body = _body()
    body.forward_port_start = 40000
    body.forward_port_end = 49999

    result = ipm.upsert_subnet_config(session=SESSION, current_user=_user(), body=body)

    _assert_upsert_forwarded(svc, body)
    assert svc["upserts"][-1]["forward_port_start"] == 40000
    assert result.forward_ufw_sync == "not_configured"
    assert "forward_ufw_sync=not_configured" in audits[0]["details"]


def test_upsert_subnet_config_syncs_ufw_on_first_setup(
    monkeypatch: pytest.MonkeyPatch, svc: dict[str, Any], audits: list
) -> None:
    # 存檔前沒有舊設定（第一次設定）：存檔後也要同步 UFW 放行範圍
    get_calls = {"count": 0}

    def _get_subnet_config(_session):
        get_calls["count"] += 1
        return None if get_calls["count"] == 1 else svc["config"]

    monkeypatch.setattr(
        ipm.ip_management_service, "get_subnet_config", _get_subnet_config
    )
    monkeypatch.setattr(
        firewall_service,
        "sync_extra_block_rules",
        lambda: {"extra_blocks": {"errors": []}},
    )
    calls: list[tuple[int, int]] = []

    from app.services.network import gateway_service

    monkeypatch.setattr(
        gateway_service,
        "sync_forward_port_range",
        lambda _s, start, end: calls.append((start, end)) or True,
    )

    body = _body()
    result = ipm.upsert_subnet_config(session=SESSION, current_user=_user(), body=body)

    _assert_upsert_forwarded(svc, body)
    assert calls == [(30000, 39999)]
    assert result.forward_ufw_sync == "synced"
    assert "forward_ufw_sync=synced" in audits[0]["details"]


def test_delete_subnet_config(svc: dict[str, Any], audits: list) -> None:
    user = _user()
    result = ipm.delete_subnet_config(session=SESSION, current_user=user)
    assert result.message
    assert svc["deleted"] == 1
    assert len(audits) == 1
    assert audits[0]["user_id"] == user.id
    assert audits[0]["action"] is AuditAction.config_update
    assert "Deleted subnet config" in audits[0]["details"]
    assert "cidr=10.0.0.0/24" in audits[0]["details"]


def test_list_allocations(monkeypatch: pytest.MonkeyPatch) -> None:
    allocs = [
        SimpleNamespace(
            ip_address="10.0.0.10",
            purpose="vm",
            vmid=101,
            description=None,
            allocated_at=NOW,
        )
    ]
    monkeypatch.setattr(
        ipm.ip_management_service, "get_all_allocations", lambda session: allocs
    )
    result = ipm.list_allocations(session=SESSION, _=None)
    assert result.total == 1
    assert result.allocations[0].ip_address == "10.0.0.10"


def test_get_subnet_status(svc: dict[str, Any]) -> None:
    status = ipm.get_subnet_status(session=SESSION, _=None)
    assert status.configured is True
    assert status.used_ips == 4
    svc["config"] = None
    assert ipm.get_subnet_status(session=SESSION, _=None).configured is False
