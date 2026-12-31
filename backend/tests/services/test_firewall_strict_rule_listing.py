"""list_vm_firewall_rules_strict：讀不到規則要拋錯，不可當成「沒有規則」。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.exceptions import ProxmoxError
from app.services.network import firewall_service as fw


def _api_returning(get) -> SimpleNamespace:  # type: ignore[no-untyped-def]
    return SimpleNamespace(rules=SimpleNamespace(get=get))


def test_strict_listing_returns_rules(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [{"pos": 0, "comment": "SkyLab:x"}]
    monkeypatch.setattr(fw, "_firewall_api", lambda *_a: _api_returning(lambda: rows))
    assert fw.list_vm_firewall_rules_strict("pve1", 101, "qemu") == rows


def test_strict_listing_maps_none_to_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fw, "_firewall_api", lambda *_a: _api_returning(lambda: None))
    assert fw.list_vm_firewall_rules_strict("pve1", 101, "qemu") == []


def test_strict_listing_raises_when_pve_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom() -> list[dict]:
        raise RuntimeError("node offline")

    monkeypatch.setattr(fw, "_firewall_api", lambda *_a: _api_returning(boom))
    with pytest.raises(ProxmoxError):
        fw.list_vm_firewall_rules_strict("pve1", 101, "qemu")
    # 寬鬆版維持原本的行為（回空清單），不影響既有呼叫端
    assert fw.get_vm_firewall_rules("pve1", 101, "qemu") == []


def test_strict_listing_error_message_hides_underlying_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """讀取失敗的對外訊息只能是通用句子，節點名稱與內部 IP 只記日誌。"""

    def boom() -> list[dict]:
        raise RuntimeError("TCP connection failed for pve1 (192.168.10.11)")

    monkeypatch.setattr(fw, "_firewall_api", lambda *_a: _api_returning(boom))
    with pytest.raises(ProxmoxError) as info:
        fw.list_vm_firewall_rules_strict("pve1", 101, "qemu")
    assert "192.168.10.11" not in info.value.message
    assert "pve1" not in info.value.message


def test_connections_from_rules_raises_when_rules_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """讀不到規則不可當成「沒有連線」：list_vm_published_services 會誤標
    firewall_rule_present=False，publish 的重複檢查也會失效。"""
    from types import SimpleNamespace

    monkeypatch.setattr(
        fw,
        "proxmox_service",
        SimpleNamespace(
            find_resource=lambda vmid: {"node": "pve1", "type": "qemu"}
        ),
    )

    def boom(node: str, vmid: int, resource_type: str) -> list[dict]:
        raise ProxmoxError("node offline")

    monkeypatch.setattr(fw, "list_vm_firewall_rules_strict", boom)
    with pytest.raises(ProxmoxError):
        fw.get_connections_from_rules([101])


def test_connections_from_rules_raises_when_find_resource_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """找得到機器與找不到機器是兩回事：只有 NotFoundError 才略過。

    叢集 API 逾時等錯誤若只記 warning 就當成沒有規則，拓撲會少一台機器、
    發布服務的現況也查不準；要往外拋，讓呼叫端決定怎麼處理。
    """

    def boom(_vmid: int) -> dict:
        raise ProxmoxError("cluster api timeout")

    monkeypatch.setattr(
        fw,
        "proxmox_service",
        SimpleNamespace(find_resource=boom),
    )
    with pytest.raises(ProxmoxError):
        fw.get_connections_from_rules([101])
