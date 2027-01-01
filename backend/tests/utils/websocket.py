"""WebSocket 端點測試共用的假資料庫 session 與使用者。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any


class FakeDbSession:
    """_console_still_authorized 的假 DB session。"""

    def __init__(self, user: Any) -> None:
        self._user = user

    def __enter__(self) -> FakeDbSession:
        return self

    def __exit__(self, *args: Any) -> None:
        return None

    def get(self, model: Any, key: Any) -> Any:
        return self._user

    def rollback(self) -> None:
        pass


def websocket_user(**overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "is_active": True,
        "token_version": 2,
        "totp_required": False,
        "totp_enabled": False,
    }
    data.update(overrides)
    return SimpleNamespace(**data)
