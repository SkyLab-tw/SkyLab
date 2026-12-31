"""POST /rubric/download-excel：同步產檔與項目數上限。"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps.auth import get_current_instructor_or_admin
from app.api.routes import rubric


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(rubric.router)
    app.dependency_overrides[get_current_instructor_or_admin] = lambda: SimpleNamespace(
        email="teacher@example.com"
    )
    return TestClient(app)


def _item(index: int) -> dict[str, Any]:
    return {"id": f"item-{index}", "title": f"項目 {index}"}


def test_download_excel_is_a_sync_endpoint() -> None:
    """產檔是純 CPU 工作：端點必須是一般 def，讓 FastAPI 放到 threadpool 執行。"""

    assert not inspect.iscoroutinefunction(rubric.download_excel)


def test_export_within_limit_returns_xlsx() -> None:
    response = _client().post(
        "/rubric/download-excel",
        json={"items": [_item(1)], "summary": "備註"},
    )

    assert response.status_code == 200
    assert (
        response.headers["content-type"]
        == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert response.headers["content-disposition"] == "attachment; filename=rubric.xlsx"
    # .xlsx 是 zip 檔，以 PK 開頭。
    assert response.content[:2] == b"PK"


def test_export_at_the_limit_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []

    def fake_normalize(raw_items: Any) -> list[Any]:
        calls.append(("normalize", len(raw_items)))
        return [{"id": "item-1"}]

    def fake_export(items: Any, summary: str = "") -> bytes:
        calls.append(("export", len(items)))
        return b"fake-xlsx"

    monkeypatch.setattr(rubric, "normalize_items_for_export", fake_normalize)
    monkeypatch.setattr(rubric, "export_to_excel", fake_export)

    response = _client().post(
        "/rubric/download-excel",
        json={"items": [_item(i) for i in range(rubric.MAX_RUBRIC_EXPORT_ITEMS)]},
    )

    assert response.status_code == 200
    assert response.content == b"fake-xlsx"
    assert calls == [
        ("normalize", rubric.MAX_RUBRIC_EXPORT_ITEMS),
        ("export", 1),
    ]


def test_export_over_the_limit_is_rejected_before_normalizing_or_exporting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []

    def fake_normalize(raw_items: Any) -> list[Any]:
        calls.append(("normalize", len(raw_items)))
        return [{"id": "item-1"}]

    def fake_export(items: Any, summary: str = "") -> bytes:
        calls.append(("export", len(items)))
        return b"fake-xlsx"

    monkeypatch.setattr(rubric, "normalize_items_for_export", fake_normalize)
    monkeypatch.setattr(rubric, "export_to_excel", fake_export)

    response = _client().post(
        "/rubric/download-excel",
        json={"items": [_item(i) for i in range(rubric.MAX_RUBRIC_EXPORT_ITEMS + 1)]},
    )

    assert response.status_code == 422
    assert str(rubric.MAX_RUBRIC_EXPORT_ITEMS) in response.json()["detail"]
    # 超過上限要在任何 CPU 工作之前擋下。
    assert calls == []
