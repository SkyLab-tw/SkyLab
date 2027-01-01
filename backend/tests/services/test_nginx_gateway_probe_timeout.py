"""probe_health 對 SSH 讀取加上逾時，讓每個呼叫端不需自行包裝也不會被卡住的主機拖住。"""

from __future__ import annotations

from typing import Any

from app.services.network import nginx_gateway_service


class _Channel:
    """exec_command 直接在 channel 上輪流讀 stdout／stderr；這裡沒有輸出、立即結束。"""

    eof_received = True
    closed = False

    def __init__(self, data: bytes = b"") -> None:
        self._data = data
        self.channel = self

    def recv_ready(self) -> bool:
        return False

    def recv_stderr_ready(self) -> bool:
        return False

    def exit_status_ready(self) -> bool:
        return True

    def recv_exit_status(self) -> int:
        return 0

    def close(self) -> None:  # pragma: no cover - 只在逾時／輸出過大時呼叫
        pass

    def write(self, _data: str) -> None:  # pragma: no cover - 不走 stdin
        pass

    def shutdown_write(self) -> None:  # pragma: no cover - 不走 stdin
        pass


class _Client:
    def __init__(self) -> None:
        self.timeouts: list[Any] = []

    def exec_command(self, command: str, timeout: Any = None) -> tuple[Any, Any, Any]:
        self.timeouts.append(timeout)
        return _Channel(), _Channel(b""), _Channel(b"")


def test_probe_health_defaults_to_bounded_read_timeout() -> None:
    client = _Client()
    nginx_gateway_service.probe_health(client, wireguard_unit="wg-quick@wg0")
    assert client.timeouts == [10]
