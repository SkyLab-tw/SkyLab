"""PVE ``/cluster/resources`` 與 ``/cluster/nextid`` 的替身，回應照 pve-manager 的 Cluster.pm。"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from proxmoxer.core import ResourceException


class FakeClusterApi:
    """一個 PVE 入口：``api.cluster.resources.get(...)``、``api.cluster.nextid.get(...)``。

    ``guests`` 給例外時代表這個入口連不上。``hidden_vmids`` 是平台帳號沒有
    ``VM.Audit`` 權限的機器：PVE 不把它們列出來，也不回報錯誤。
    ``refuse_free_vmid`` 是資料中心的 next-id 設定不准用這個（空著的）號碼時的訊息。
    """

    def __init__(
        self,
        guests: Iterable[dict[str, Any]] | Exception,
        *,
        hidden_vmids: Iterable[int] = (),
        refuse_free_vmid: str | None = None,
    ) -> None:
        self._error = guests if isinstance(guests, Exception) else None
        self.guests = [] if isinstance(guests, Exception) else list(guests)
        self._hidden = set(hidden_vmids)
        self._refuse_free_vmid = refuse_free_vmid
        self.cluster = self
        self.resources = _Endpoint(self._list_guests)
        self.nextid = _Endpoint(self._next_id)

    def _list_guests(self, **params: Any) -> list[dict[str, Any]]:
        assert params == {"type": "vm"}
        if self._error is not None:
            raise self._error
        return [
            dict(guest)
            for guest in self.guests
            if guest.get("vmid") not in self._hidden
        ]

    def _next_id(self, *, vmid: int) -> str:
        if self._error is not None:
            raise self._error
        refusal = self._refuse_free_vmid
        if vmid in self._hidden or any(
            str(guest.get("vmid")) == str(vmid) for guest in self.guests
        ):
            refusal = f"guest ID {vmid} is already in use"
        if refusal is not None:
            raise ResourceException(
                400,
                "Bad Request",
                "Parameter verification failed.",
                errors={"vmid": refusal},
            )
        return str(vmid)


class _Endpoint:
    def __init__(self, get: Any) -> None:
        self.get = get


__all__ = ["FakeClusterApi"]
