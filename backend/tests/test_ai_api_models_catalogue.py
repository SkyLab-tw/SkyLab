"""AI API 頁面的「可用模型」：登入就能查的模型目錄（不連網路、不需要資料庫）。"""

from __future__ import annotations

import pytest
from fastapi.responses import JSONResponse, Response
from starlette.requests import Request

from app.api.deps.auth import get_current_user
from app.api.routes import ai_api
from app.exceptions import AppError
from app.schemas import AIAPIModelsPublic
from app.services.llm_gateway import relay_service as relay
from tests.utils.routes import iter_api_routes


@pytest.fixture(scope="session")
def _seed_first_superuser() -> None:
    """Pure unit tests; no external database is required."""


def _catalogue(*entries: object) -> JSONResponse:
    return JSONResponse({"object": "list", "data": list(entries)})


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> list[Response]:
    """把打 LiteLLM 的那一步換成清單裡的回應；回傳的清單每被取走一筆就代表打了一次上游。"""
    responses: list[Response] = []

    async def fake_fetch(_request: Request) -> Response:
        return responses.pop(0)

    monkeypatch.setattr(relay, "_relay_stopping", False)
    monkeypatch.setattr(relay, "_models_cache", relay._LoopBound())
    monkeypatch.setattr(relay, "_fetch_models_response", fake_fetch)
    return responses


async def test_model_ids_are_sorted_deduplicated_and_skip_malformed_entries(
    upstream: list[Response],
) -> None:
    upstream.append(
        _catalogue(
            {"id": "qwen3-32b", "object": "model"},
            {"id": "Llama-3.3-70b"},
            {"id": "bge-m3"},
            {"id": "qwen3-32b"},
            {"id": "   "},
            {"id": 7},
            {"object": "model"},
            "not-an-object",
        )
    )

    assert await relay.available_model_ids() == ["bge-m3", "Llama-3.3-70b", "qwen3-32b"]


async def test_model_ids_reuse_the_catalogue_cache_instead_of_refetching(
    upstream: list[Response],
) -> None:
    upstream.append(_catalogue({"id": "qwen3-32b"}))

    first = await relay.available_model_ids()
    # 第二次、以及平台自己查目錄（用量指標用）都吃同一份快取：上游只被打一次
    second = await relay.available_model_ids()
    await relay.fetch_public_models()

    assert first == second == ["qwen3-32b"]
    assert upstream == []


async def test_an_empty_catalogue_is_a_valid_answer(upstream: list[Response]) -> None:
    upstream.append(_catalogue())

    assert await relay.available_model_ids() == []


@pytest.mark.parametrize("status_code", [401, 500, 503])
async def test_upstream_failure_is_reported_instead_of_an_empty_list(
    upstream: list[Response], status_code: int
) -> None:
    upstream.append(
        relay.openai_error(
            status_code, "upstream said no", error_type="api_error", code="upstream"
        )
    )

    with pytest.raises(AppError) as raised:
        await relay.available_model_ids()

    assert raised.value.status_code == 503
    # 上游的錯誤內容不往外帶
    assert "upstream said no" not in raised.value.message


@pytest.mark.parametrize(
    "response",
    [
        Response(b"not json", status_code=200),
        Response(b"[1, 2]", status_code=200),
        JSONResponse({"data": "not-a-list"}),
        JSONResponse({"object": "list"}),
    ],
)
async def test_invalid_catalogue_payload_is_reported_instead_of_an_empty_list(
    monkeypatch: pytest.MonkeyPatch, response: Response
) -> None:
    async def fake_models_response(_request: Request) -> Response:
        return response

    monkeypatch.setattr(relay, "_models_response", fake_models_response)

    with pytest.raises(AppError) as raised:
        await relay.available_model_ids()

    assert raised.value.status_code == 503


async def test_route_returns_the_model_ids_with_a_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def model_ids() -> list[str]:
        return ["llama-3.3-70b", "qwen3-32b"]

    monkeypatch.setattr(relay, "available_model_ids", model_ids)

    result = await ai_api.list_available_ai_api_models(
        _current_user=object(),  # type: ignore[arg-type]
    )

    assert AIAPIModelsPublic.model_validate(result).model_dump() == {
        "data": [{"id": "llama-3.3-70b"}, {"id": "qwen3-32b"}],
        "count": 2,
    }


async def test_route_lets_the_catalogue_error_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def unavailable() -> list[str]:
        raise AppError("catalogue down", 503)

    monkeypatch.setattr(relay, "available_model_ids", unavailable)

    with pytest.raises(AppError) as raised:
        await ai_api.list_available_ai_api_models(
            _current_user=object(),  # type: ignore[arg-type]
        )

    assert raised.value.status_code == 503


def test_route_needs_a_signed_in_user_but_no_api_key() -> None:
    """還沒有金鑰的人也要查得到，所以只要求登入，不要求 ccai_ 金鑰。"""
    [route] = [
        context
        for path, context in iter_api_routes(ai_api.router.routes)
        if path == "/ai-api/models"
    ]

    assert route.methods == {"GET"}
    assert [dependency.call for dependency in route.dependant.dependencies] == [
        get_current_user
    ]
