"""Coverage for app.ai.teacher_judge.target_ip_resolver."""

from __future__ import annotations

from typing import Any

import pytest

from app.ai.teacher_judge import target_ip_resolver as svc


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "cached": None,
        "allocated": None,
        "fallback_ip": None,
        "synced": [],
    }
    monkeypatch.setattr(
        svc.resource_repo,
        "get_cached_ip_address",
        lambda *, session, vmid: state["cached"],
    )
    monkeypatch.setattr(
        svc.resource_repo,
        "get_allocated_ip_address",
        lambda *, session, vmid: state["allocated"],
    )

    def sync(*, session: Any, vmid: int, live_ip: str | None) -> str | None:
        state["synced"].append((vmid, live_ip))
        if live_ip:
            return live_ip
        # 模擬 sync_ip_cache(live_ip=None) 的快取／配發紀錄退路。
        return state["fallback_ip"]

    monkeypatch.setattr(svc.resource_repo, "sync_ip_cache", sync)
    return state


def _resolve(live_resource: dict[str, Any] | None = None) -> str:
    return svc.resolve_target_ip_address(
        session=object(),  # type: ignore[arg-type]
        vmid=101,
        live_resource=live_resource,
    )


def test_find_resource_failure_raises_ip_lookup_failed(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(vmid: int) -> dict[str, Any]:
        raise RuntimeError("pve down")

    monkeypatch.setattr(svc.proxmox_ops, "find_resource", boom)
    with pytest.raises(svc.TargetIpLookupError) as exc_info:
        _resolve()
    assert exc_info.value.reason_code == "ip_lookup_failed"


def test_found_resource_without_node_returns_empty(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        svc.proxmox_ops, "find_resource", lambda vmid: {"node": "", "type": "lxc"}
    )
    assert _resolve({"node": "pve1", "type": "storage"}) == ""


def test_live_ip_lookup_failure_raises_ip_lookup_failed(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        svc.proxmox_ops, "find_resource", lambda vmid: {"node": "pve1", "type": "qemu"}
    )

    def boom(node: str, vmid: int, resource_type: str) -> str:
        raise RuntimeError("agent missing")

    monkeypatch.setattr(svc.proxmox_ops, "get_ip_address", boom)
    with pytest.raises(svc.TargetIpLookupError) as exc_info:
        _resolve()
    assert exc_info.value.reason_code == "ip_lookup_failed"


def test_live_ip_blank_returns_empty(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svc.proxmox_ops, "get_ip_address", lambda n, v, t: "  ")
    assert _resolve({"node": "pve1", "type": "lxc"}) == ""
    # 即時 IP 為空時必須走 sync_ip_cache(live_ip=None) 退路，而不是直接回空字串。
    assert repo["synced"] == [(101, None)]


def test_allocated_ip_takes_precedence_over_cache_and_live(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo["allocated"] = "10.0.0.20"
    repo["cached"] = "10.0.0.99"

    def boom(node: str, vmid: int, resource_type: str) -> str:
        raise AssertionError("有配發紀錄時不應再查 PVE 即時 IP")

    monkeypatch.setattr(svc.proxmox_ops, "get_ip_address", boom)
    assert _resolve({"node": "pve1", "type": "qemu"}) == "10.0.0.20"
    assert repo["synced"] == []


def test_live_ip_blank_falls_back_to_sync_ip_cache(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 沒有配發／快取紀錄、guest agent 又查不到 IP 時，退路應回配發的固定 IP。
    repo["fallback_ip"] = "10.0.0.20"
    monkeypatch.setattr(svc.proxmox_ops, "get_ip_address", lambda n, v, t: "")
    assert _resolve({"node": "pve1", "type": "qemu"}) == "10.0.0.20"
    assert repo["synced"] == [(101, None)]


def test_find_resource_failure_falls_back_to_sync_ip_cache(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo["fallback_ip"] = "10.0.0.20"

    def boom(vmid: int) -> dict[str, Any]:
        raise RuntimeError("pve down")

    monkeypatch.setattr(svc.proxmox_ops, "find_resource", boom)
    assert _resolve() == "10.0.0.20"
    assert repo["synced"] == [(101, None)]


def test_live_ip_lookup_failure_falls_back_to_sync_ip_cache(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo["fallback_ip"] = "10.0.0.20"
    monkeypatch.setattr(
        svc.proxmox_ops, "find_resource", lambda vmid: {"node": "pve1", "type": "qemu"}
    )

    def boom(node: str, vmid: int, resource_type: str) -> str:
        raise RuntimeError("pve down")

    monkeypatch.setattr(svc.proxmox_ops, "get_ip_address", boom)
    assert _resolve() == "10.0.0.20"
    assert repo["synced"] == [(101, None)]


def test_allocated_lookup_failure_raises_ip_lookup_failed(
    repo: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 配發紀錄讀取失敗時不可退回快取或機器內回報的 IP。
    repo["cached"] = "10.0.0.99"

    def boom(*, session: Any, vmid: int) -> str | None:
        raise RuntimeError("db down")

    monkeypatch.setattr(svc.resource_repo, "get_allocated_ip_address", boom)
    monkeypatch.setattr(svc.proxmox_ops, "get_ip_address", lambda n, v, t: "10.0.0.98")
    with pytest.raises(svc.TargetIpLookupError) as exc_info:
        _resolve({"node": "pve1", "type": "qemu"})
    assert exc_info.value.reason_code == "ip_lookup_failed"
    assert repo["synced"] == []
