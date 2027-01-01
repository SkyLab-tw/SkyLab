"""初始化精靈的「測試 PVE 連線」必須全程使用表單填的 API port。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.schemas.setup import SetupProxmoxTestRequest
from app.services.system import setup_service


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
    monkeypatch.setattr(setup_service, "fetch_cluster_nodes", lambda **kw: nodes)
    monkeypatch.setattr(
        setup_service, "open_client", lambda *a, **kw: SimpleNamespace()
    )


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
        data=SetupProxmoxTestRequest(host="pve.example", user="root@pam", password="pw")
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
        data=SetupProxmoxTestRequest(host="pve.example", user="root@pam", password="pw")
    )
    assert result.success is True
    assert [n.name for n in result.nodes] == ["pve1", "pve2"]
    # 部分節點讀不到 storage 仍回成功，但要帶上失敗節點名稱供前端警告
    assert result.storage_failed_nodes == ["pve1"]
