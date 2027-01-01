"""豁免清單 API：回傳目前在挖礦偵測豁免名單的 VMID。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.api.routes import mining_incidents as route
from app.schemas.mining import MiningExemptResponse


def test_list_exemptions_maps_service_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        route.mining_service,
        "list_exempt_resources",
        lambda *, session: [
            SimpleNamespace(vmid=101),
            SimpleNamespace(vmid=205),
        ],
    )

    result = route.list_exemptions(session=object(), _=object())  # type: ignore[arg-type]

    assert result == [
        MiningExemptResponse(vmid=101, exempt=True),
        MiningExemptResponse(vmid=205, exempt=True),
    ]


def test_list_exemptions_route_is_admin_get() -> None:
    matches = [
        r for r in route.router.routes if getattr(r, "path", "").endswith("/exemptions")
    ]
    assert len(matches) == 1
    assert matches[0].methods == {"GET"}  # type: ignore[attr-defined]
    assert matches[0].response_model == list[MiningExemptResponse]  # type: ignore[attr-defined]
