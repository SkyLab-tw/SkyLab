"""get_proxmox_settings 只從 proxmox_connections 讀取連線設定。

dbw02 已把 proxmox_config singleton 的連線欄位 drop 掉，沒有任何連線列時
不能再退回 singleton，一律視為「Proxmox 尚未設定」。
"""

from __future__ import annotations

import pytest

from app.infrastructure.proxmox import settings as proxmox_settings
from app.repositories import proxmox_connection as connection_repo


def test_no_connection_row_means_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(connection_repo, "get_default_connection", lambda _s: None)

    with pytest.raises(RuntimeError, match="Proxmox 尚未設定"):
        proxmox_settings.get_proxmox_settings()


def test_unknown_connection_id_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connection_repo, "get_connection", lambda _s, _cid: None)

    with pytest.raises(RuntimeError, match="42"):
        proxmox_settings.get_proxmox_settings(42)
