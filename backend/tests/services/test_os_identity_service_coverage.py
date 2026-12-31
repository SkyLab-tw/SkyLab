"""Coverage tests for app.services.os_identity_service (guest OS detection)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services import os_identity_service as svc


class _FakeSession:
    def __init__(self) -> None:
        self.added: list[object] = []
        self.flushed = 0

    def add(self, obj: object) -> None:
        self.added.append(obj)

    def flush(self) -> None:
        self.flushed += 1


def _patch_config(monkeypatch: pytest.MonkeyPatch, config=None, error=None) -> None:
    def _get_config(node, vmid, resource_type):
        if error is not None:
            raise error
        return config or {}

    monkeypatch.setattr(svc.proxmox_ops, "get_config", _get_config)


def _patch_qga(monkeypatch: pytest.MonkeyPatch, *, alive: bool, osinfo=None) -> None:
    monkeypatch.setattr(svc.guest, "ping_qemu_agent", lambda node, vmid: alive)
    monkeypatch.setattr(svc.guest, "get_osinfo_qemu", lambda node, vmid: osinfo)


# ── _read_ostype ───────────────────────────────────────────


# ── initial_guest_os ───────────────────────────────────────


def test_initial_guest_os_lxc_is_stamped(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_config(monkeypatch, {"ostype": "debian"})
    payload = svc.initial_guest_os(resource_type=" LXC ", node="pve1", vmid=101)
    assert payload is not None
    assert payload["family"] == "linux"
    assert payload["id"] == "debian"
    assert payload["detected_at"]


def test_initial_guest_os_unknown_type_or_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_config(monkeypatch, {})
    assert svc.initial_guest_os(resource_type="docker", node="pve1", vmid=1) is None
    assert svc.initial_guest_os(resource_type=None, node="pve1", vmid=1) is None  # type: ignore[arg-type]
    assert svc.initial_guest_os(resource_type="qemu", node="pve1", vmid=1) is None


# ── ensure_guest_os ────────────────────────────────────────


def test_ensure_guest_os_none_resource() -> None:
    assert (
        svc.ensure_guest_os(_FakeSession(), None, node="pve1", resource_type="qemu")
        is None
    )


def test_ensure_guest_os_returns_existing_identity() -> None:
    existing = {"family": "windows", "id": "mswindows"}
    resource = SimpleNamespace(vmid=1, guest_os=existing)
    session = _FakeSession()
    assert (
        svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")
        is existing
    )
    assert session.added == []


def test_ensure_guest_os_qemu_agent_probe_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_qga(
        monkeypatch,
        alive=True,
        osinfo={"id": "ubuntu", "version-id": "24.04", "pretty-name": "Ubuntu"},
    )
    resource = SimpleNamespace(vmid=200, guest_os={"family": "unknown"})
    session = _FakeSession()

    payload = svc.ensure_guest_os(session, resource, node="pve1", resource_type="QEMU")
    assert payload is not None
    assert payload["id"] == "ubuntu"
    assert payload["confidence"] == "high"
    assert resource.guest_os is payload
    assert session.added == [resource]
    assert session.flushed == 1


def test_ensure_guest_os_qemu_falls_back_to_ostype(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_qga(monkeypatch, alive=False)
    _patch_config(monkeypatch, {"ostype": "l26"})
    resource = SimpleNamespace(vmid=201, guest_os=None)
    session = _FakeSession()

    payload = svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")
    assert payload is not None
    assert payload["family"] == "linux"
    assert payload["confidence"] == "low"


def test_ensure_guest_os_unknown_resource_type() -> None:
    resource = SimpleNamespace(vmid=203, guest_os=None)
    assert (
        svc.ensure_guest_os(_FakeSession(), resource, node="pve1", resource_type=None)  # type: ignore[arg-type]
        is None
    )


def test_ensure_guest_os_probe_exception_leaves_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(node, vmid):
        raise ConnectionError("agent timeout")

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", _boom)
    resource = SimpleNamespace(vmid=204, guest_os=None)
    session = _FakeSession()
    assert (
        svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")
        is None
    )
    assert session.added == []


def _qemu_ostype_hint(family: str, confidence: str) -> dict:
    return {
        "family": family,
        "id": None,
        "version": None,
        "pretty_name": None,
        "source": "pve_ostype",
        "confidence": confidence,
    }


def test_ensure_guest_os_upgrades_qemu_ostype_hint_via_qga(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_qga(
        monkeypatch,
        alive=True,
        osinfo={"id": "ubuntu", "version-id": "24.04", "pretty-name": "Ubuntu"},
    )
    existing = _qemu_ostype_hint("linux", "low")
    resource = SimpleNamespace(vmid=205, guest_os=existing)
    session = _FakeSession()

    payload = svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")

    assert payload is not None
    assert payload is not existing
    assert payload["family"] == "linux"
    assert payload["id"] == "ubuntu"
    assert payload["version"] == "24.04"
    assert payload["source"] == "qemu_guest_agent"
    assert payload["confidence"] == "high"
    assert payload["detected_at"]
    assert resource.guest_os is payload
    assert session.added == [resource]
    assert session.flushed == 1


def test_ensure_guest_os_keeps_qemu_ostype_hint_when_agent_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_qga(monkeypatch, alive=False)
    # 若錯誤退回 ostype，這裡會把 linux hint 改寫成 windows。
    _patch_config(monkeypatch, {"ostype": "win10"})
    existing = _qemu_ostype_hint("linux", "low")
    resource = SimpleNamespace(vmid=206, guest_os=existing)
    session = _FakeSession()

    payload = svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")

    assert payload is existing
    assert resource.guest_os is existing
    assert session.added == []
    assert session.flushed == 0


def test_ensure_guest_os_upgrades_qemu_windows_hint_via_qga(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_qga(
        monkeypatch,
        alive=True,
        osinfo={"id": "mswindows", "version": "11", "pretty-name": "Windows 11"},
    )
    existing = _qemu_ostype_hint("windows", "medium")
    resource = SimpleNamespace(vmid=207, guest_os=existing)
    session = _FakeSession()

    payload = svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")

    assert payload is not None
    assert payload["family"] == "windows"
    assert payload["id"] == "mswindows"
    assert payload["source"] == "qemu_guest_agent"
    assert payload["confidence"] == "high"
    assert resource.guest_os is payload
    assert session.added == [resource]
    assert session.flushed == 1


def test_ensure_guest_os_returns_qemu_guest_agent_identity_without_probing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(node, vmid):
        raise AssertionError("已由 Guest Agent 偵測的身份不該再探測")

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", _boom)
    existing = {
        "family": "linux",
        "id": "ubuntu",
        "version": "24.04",
        "pretty_name": "Ubuntu",
        "source": "qemu_guest_agent",
        "confidence": "high",
    }
    resource = SimpleNamespace(vmid=208, guest_os=existing)
    session = _FakeSession()

    assert (
        svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")
        is existing
    )
    assert session.added == []


def test_ensure_guest_os_returns_lxc_identity_without_probing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(node, vmid):
        raise AssertionError("LXC 不該走 Guest Agent 探測")

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", _boom)
    existing = {
        "family": "linux",
        "id": "debian",
        "version": None,
        "pretty_name": None,
        "source": "pve_ostype",
        "confidence": "medium",
    }
    resource = SimpleNamespace(vmid=209, guest_os=existing)
    session = _FakeSession()

    assert (
        svc.ensure_guest_os(session, resource, node="pve1", resource_type="lxc")
        is existing
    )
    assert session.added == []


def test_ensure_guest_os_keeps_qemu_ostype_hint_when_probe_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(node, vmid):
        raise ConnectionError("agent timeout")

    monkeypatch.setattr(svc.guest, "ping_qemu_agent", _boom)
    existing = _qemu_ostype_hint("linux", "low")
    resource = SimpleNamespace(vmid=210, guest_os=existing)
    session = _FakeSession()

    assert (
        svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")
        is existing
    )
    assert resource.guest_os is existing
    assert session.added == []


def test_ensure_guest_os_upgrades_hint_written_by_ostype_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_qga(monkeypatch, alive=False)
    _patch_config(monkeypatch, {"ostype": "l26"})
    resource = SimpleNamespace(vmid=211, guest_os=None)
    session = _FakeSession()

    first = svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")
    assert first is not None
    assert first["confidence"] == "low"
    assert first["source"] == "pve_ostype"
    assert resource.guest_os is first

    _patch_qga(
        monkeypatch,
        alive=True,
        osinfo={"id": "ubuntu", "version-id": "24.04", "pretty-name": "Ubuntu"},
    )
    second = svc.ensure_guest_os(session, resource, node="pve1", resource_type="qemu")

    assert second is not None
    assert second is not first
    assert second["id"] == "ubuntu"
    assert second["confidence"] == "high"
    assert resource.guest_os is second
    assert session.flushed == 2
