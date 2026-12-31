"""初始化精靈的「測試 PVE 連線」必須全程使用表單填的 API port。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.schemas.setup import SetupProxmoxTestRequest
from app.services.system import setup_service


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """純單元測試，不需要測試資料庫。"""


def test_test_proxmox_passes_form_port_everywhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    def fake_resolve_verify(
        host: str, verify_ssl: bool, ca_cert: str | None, port: int = 8006
    ) -> bool:
        seen["verify_port"] = port
        return verify_ssl

    def fake_fetch_cluster_nodes(**kwargs: Any) -> list[dict]:
        seen["fetch_port"] = kwargs.get("port")
        return [
            {"name": "pve1", "host": "10.0.0.1", "is_primary": True},
            {"name": "pve2", "host": "10.0.0.2", "port": 8443},
        ]

    def fake_open_client(host: str, **kwargs: Any) -> Any:
        seen["client_port"] = kwargs["port"]
        return SimpleNamespace()

    monkeypatch.setattr(setup_service, "resolve_verify", fake_resolve_verify)
    monkeypatch.setattr(setup_service, "fetch_cluster_nodes", fake_fetch_cluster_nodes)
    monkeypatch.setattr(setup_service, "open_client", fake_open_client)
    monkeypatch.setattr(setup_service, "_collect_storages", lambda _c, _n: ([], []))

    result = setup_service.test_proxmox(
        data=SetupProxmoxTestRequest(
            host="pve.example", port=443, user="root@pam", password="pw"
        )
    )

    assert result.success is True
    assert seen == {"verify_port": 443, "fetch_port": 443, "client_port": 443}
    # 節點沒帶 port 時退回這次連線的 port，而不是寫死 8006
    assert [(n.name, n.port) for n in result.nodes] == [("pve1", 443), ("pve2", 8443)]


def test_test_proxmox_rejects_anonymous_after_admin_created(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from app.exceptions import PermissionDeniedError

    monkeypatch.setattr(
        setup_service,
        "ensure_setup_open",
        lambda *, session: SimpleNamespace(completed=False, admin_user_id="admin-1"),
    )
    with pytest.raises(PermissionDeniedError):
        setup_service.test_proxmox(
            data=SetupProxmoxTestRequest(
                host="pve.example", user="root@pam", password="pw"
            ),
            session=object(),  # type: ignore[arg-type]
            actor=None,
        )


def _stub_connection(monkeypatch: pytest.MonkeyPatch, nodes: list[dict]) -> None:
    monkeypatch.setattr(setup_service, "resolve_verify", lambda *a, **kw: True)
    monkeypatch.setattr(
        setup_service, "fetch_cluster_nodes", lambda **kw: nodes
    )
    monkeypatch.setattr(setup_service, "open_client", lambda *a, **kw: SimpleNamespace())


def test_test_proxmox_fails_when_all_nodes_storage_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_connection(
        monkeypatch,
        [
            {"name": "pve1", "host": "10.0.0.1", "is_primary": True},
            {"name": "pve2", "host": "10.0.0.2", "is_primary": False},
        ],
    )
    monkeypatch.setattr(
        setup_service, "_collect_storages", lambda _c, _n: ([], ["pve1", "pve2"])
    )
    result = setup_service.test_proxmox(
        data=SetupProxmoxTestRequest(
            host="pve.example", user="root@pam", password="pw"
        )
    )
    assert result.success is False
    assert result.error
    assert result.nodes == []
    assert result.storages == []
    assert result.storage_failed_nodes == ["pve1", "pve2"]


def test_test_proxmox_still_succeeds_when_only_some_nodes_storage_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_connection(
        monkeypatch,
        [
            {"name": "pve1", "host": "10.0.0.1", "is_primary": True},
            {"name": "pve2", "host": "10.0.0.2", "is_primary": False},
        ],
    )
    monkeypatch.setattr(
        setup_service, "_collect_storages", lambda _c, _n: ([], ["pve1"])
    )
    result = setup_service.test_proxmox(
        data=SetupProxmoxTestRequest(
            host="pve.example", user="root@pam", password="pw"
        )
    )
    assert result.success is True
    assert [n.name for n in result.nodes] == ["pve1", "pve2"]
    # 部分節點讀不到 storage 仍回成功，但要帶上失敗節點名稱供前端警告
    assert result.storage_failed_nodes == ["pve1"]
