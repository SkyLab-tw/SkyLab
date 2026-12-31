"""main.py 的全域 exception handler：404 預設訊息多語化、500 統一錯誤句、422 多語化。"""

import asyncio
import json
from typing import Annotated

import pytest
from fastapi import FastAPI, File, Form, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, EmailStr, Field, ValidationError
from starlette.exceptions import HTTPException
from starlette.requests import Request

from app.core.request_context import RequestContextMiddleware
from app.main import (
    http_exception_handler,
    request_validation_handler,
    unhandled_exception_handler,
)


def _request(
    accept_language: str | None = None, state: dict | None = None
) -> Request:
    headers = []
    if accept_language:
        headers.append((b"accept-language", accept_language.encode()))
    scope: dict = {
        "type": "http",
        "method": "GET",
        "path": "/api/v1/nope",
        "headers": headers,
        "query_string": b"",
    }
    if state is not None:
        scope["state"] = state
    return Request(scope)


def test_unknown_route_404_uses_localized_detail() -> None:
    """框架預設的 "Not Found" 換成統一訊息（ContextVar 預設語言 zh-TW）。"""
    resp = asyncio.run(http_exception_handler(_request(), HTTPException(status_code=404)))
    assert resp.status_code == 404
    assert json.loads(resp.body)["detail"] == "找不到請求的資源"


def test_route_http_exception_detail_passthrough() -> None:
    """路由自帶 detail 的 HTTPException 不得被覆寫。"""
    resp = asyncio.run(
        http_exception_handler(
            _request(), HTTPException(status_code=404, detail="VM 42 不存在")
        )
    )
    assert json.loads(resp.body)["detail"] == "VM 42 不存在"


def test_non_404_http_exception_untouched() -> None:
    resp = asyncio.run(
        http_exception_handler(
            _request(), HTTPException(status_code=405, detail="Method Not Allowed")
        )
    )
    assert resp.status_code == 405
    assert json.loads(resp.body)["detail"] == "Method Not Allowed"


def test_unhandled_exception_returns_unified_json() -> None:
    """500 回 JSON＋統一錯誤句，語言依 Accept-Language（這層拿不到 ContextVar）。"""
    resp = asyncio.run(
        unhandled_exception_handler(_request("en"), RuntimeError("boom"))
    )
    assert resp.status_code == 500
    assert json.loads(resp.body)["detail"].startswith("An error occurred")

    resp_zh = asyncio.run(unhandled_exception_handler(_request(), RuntimeError("boom")))
    assert "請聯繫管理員" in json.loads(resp_zh.body)["detail"]


def test_unhandled_exception_carries_request_id_from_scope_state() -> None:
    """500 回應要帶上 RequestContextMiddleware 留在 scope["state"] 的
    request_id，否則維運人員無法用回應標頭對回 nginx access log。"""
    resp = asyncio.run(
        unhandled_exception_handler(
            _request(state={"request_id": "abcdef0123456789"}),
            RuntimeError("boom"),
        )
    )
    assert resp.status_code == 500
    assert resp.headers["x-request-id"] == "abcdef0123456789"


@pytest.mark.parametrize(
    "state",
    [None, {}, {"request_id": ""}, {"request_id": 123}, {"other": "abcdef0123456789"}],
)
def test_unhandled_exception_without_usable_request_id_has_no_header(
    state: dict | None,
) -> None:
    """scope 沒有可用的 request_id 時不補假標頭，但 500 回應仍要正常送出。"""
    resp = asyncio.run(
        unhandled_exception_handler(_request(state=state), RuntimeError("boom"))
    )
    assert resp.status_code == 500
    assert "x-request-id" not in resp.headers


def test_unhandled_exception_through_middleware_carries_request_id() -> None:
    """端點拋出未捕捉例外時，ServerErrorMiddleware 外層送出的 500
    仍要帶上 middleware 依上游 X-Request-ID 決定的同一個 id。"""
    app = FastAPI()
    app.add_middleware(RequestContextMiddleware)
    app.add_exception_handler(Exception, unhandled_exception_handler)

    @app.get("/boom")
    async def boom() -> None:
        raise KeyError("boom")

    response = TestClient(app, raise_server_exceptions=False).get(
        "/boom", headers={"x-request-id": "abcdef0123456789"}
    )
    assert response.status_code == 500
    assert response.headers["x-request-id"] == "abcdef0123456789"
    assert "請聯繫管理員" in response.json()["detail"]


def _validation_response(errors, accept_language: str | None = None):
    resp = asyncio.run(
        request_validation_handler(
            _request(accept_language), RequestValidationError(errors)
        )
    )
    assert resp.status_code == 422
    detail = json.loads(resp.body)["detail"]
    assert isinstance(detail, list)
    return detail


def test_value_error_uses_ctx_error_without_prefix() -> None:
    """已翻譯的 ValueError（IP 管理的 CIDR）只留原文，不帶 "Value error, " 前綴。"""
    detail = _validation_response(
        [
            {
                "type": "value_error",
                "loc": ("body", "cidr"),
                "msg": "Value error, 無效的 CIDR 格式: bad",
                "input": "bad",
                "ctx": {"error": ValueError("無效的 CIDR 格式: bad")},
            }
        ]
    )
    assert detail[0]["msg"] == "無效的 CIDR 格式: bad"
    assert detail[0]["loc"] == ["body", "cidr"]
    assert detail[0]["type"] == "value_error"
    assert "ctx" not in detail[0]


def test_value_error_without_ctx_strips_prefix() -> None:
    """ctx 被呼叫端去掉時（回饋端點），從 msg 去掉前綴。"""
    detail = _validation_response(
        [
            {
                "type": "value_error",
                "loc": ("body", "content"),
                "msg": "Value error, 回饋內容長度不正確",
                "input": "x",
            }
        ]
    )
    assert detail[0]["msg"] == "回饋內容長度不正確"


def test_string_too_long_is_localized_with_field_and_max() -> None:
    detail = _validation_response(
        [
            {
                "type": "string_too_long",
                "loc": ("body", "name"),
                "msg": "String should have at most 255 characters",
                "input": "x" * 256,
                "ctx": {"max_length": 255},
            }
        ]
    )
    assert detail[0]["msg"] == "「name」最多只能有 255 個字元"


def test_missing_is_localized_in_english() -> None:
    detail = _validation_response(
        [
            {
                "type": "missing",
                "loc": ("body", "email"),
                "msg": "Field required",
                "input": {},
            }
        ],
        accept_language="en",
    )
    assert detail[0]["msg"] == "Field 'email' is required"


def test_greater_than_equal_and_string_too_short_are_localized() -> None:
    detail = _validation_response(
        [
            {
                "type": "greater_than_equal",
                "loc": ("query", "limit"),
                "msg": "Input should be greater than or equal to 1",
                "input": 0,
                "ctx": {"ge": 1},
            }
        ],
        accept_language="en",
    )
    assert detail[0]["msg"] == "Field 'limit' must be at least 1"

    detail = _validation_response(
        [
            {
                "type": "string_too_short",
                "loc": ("body", "name"),
                "msg": "String should have at least 1 character",
                "input": "",
                "ctx": {"min_length": 1},
            }
        ],
        accept_language="ja",
    )
    assert detail[0]["msg"] == "「name」は1文字以上で入力してください"


def test_unknown_parsing_type_falls_back_to_localized_invalid() -> None:
    """解析失敗的英文訊息不外洩，改成帶欄位名的通用訊息。"""
    detail = _validation_response(
        [
            {
                "type": "int_parsing",
                "loc": ("query", "limit"),
                "msg": "Input should be a valid integer, unable to parse string as an integer",
                "input": "abc",
                "ctx": {"error": ValueError("invalid literal")},
            }
        ]
    )
    assert detail[0]["msg"] == "「limit」的格式不正確"


def test_json_invalid_without_field_uses_generic_message() -> None:
    detail = _validation_response(
        [
            {
                "type": "json_invalid",
                "loc": ("body",),
                "msg": "JSON decode error",
                "input": b"\xff",
                "ctx": {"error": "Expecting value"},
            }
        ]
    )
    assert detail[0]["msg"] == "請求內容不是有效的 JSON"


def test_validation_handler_serializes_bytes_input() -> None:
    """input 是 bytes 時回應仍是合法 JSON。"""
    detail = _validation_response(
        [
            {
                "type": "json_invalid",
                "loc": ("body",),
                "msg": "JSON decode error",
                "input": b"\xff",
            }
        ]
    )
    assert detail[0]["input"] == "\ufffd"


def test_real_pydantic_value_error_from_schema_is_unprefixed() -> None:
    """用真實的 SubnetConfigCreate 驗證錯誤：CIDR 訊息不帶英文前綴。"""
    from app.schemas.ip_management import SubnetConfigCreate

    with pytest.raises(ValidationError) as exc_info:
        SubnetConfigCreate(
            cidr="not-a-cidr",
            gateway="192.168.1.1",
            bridge_name="vmbr0",
            gateway_vm_ip="192.168.1.254",
        )
    detail = _validation_response(exc_info.value.errors(include_url=False))
    assert detail[0]["msg"].startswith("無效的 CIDR 格式")
    assert not detail[0]["msg"].startswith("Value error")


def test_real_pydantic_string_too_long_is_translated() -> None:
    class _NameModel(BaseModel):
        name: str = Field(max_length=3)

    with pytest.raises(ValidationError) as exc_info:
        _NameModel(name="abcd")
    detail = _validation_response(exc_info.value.errors(include_url=False))
    assert detail[0]["msg"] == "「name」最多只能有 3 個字元"


@pytest.mark.parametrize(
    "accept_language,expected",
    [
        ("zh-TW", "「email」不是有效的電子郵件地址"),
        ("en", "Field 'email' must be a valid email address"),
        ("ja", "「email」は有効なメールアドレスではありません"),
    ],
)
@pytest.mark.parametrize("value", ["alice@school.local", "a@b"])
def test_real_emailstr_error_is_translated(accept_language, expected, value) -> None:
    """EmailStr 的內建錯誤 ctx 只有 reason、msg 沒有 "Value error, " 前綴，
    不可把英文原文回傳，三個語系都要有翻譯。"""

    class _EmailModel(BaseModel):
        email: EmailStr

    with pytest.raises(ValidationError) as exc_info:
        _EmailModel(email=value)
    detail = _validation_response(
        exc_info.value.errors(include_url=False), accept_language=accept_language
    )
    assert detail[0]["msg"] == expected
    assert "value is not a valid email address" not in detail[0]["msg"]


def _validation_app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, request_validation_handler)

    @app.post("/upload")
    async def upload(
        name: Annotated[str, Form()], file: Annotated[UploadFile, File()]
    ) -> dict:
        return {"name": name, "filename": file.filename}

    class _EmailBody(BaseModel):
        email: EmailStr

    @app.post("/email")
    async def submit_email(body: _EmailBody) -> dict:
        return {"email": body.email}

    return app


def test_validation_handler_returns_422_for_file_sent_as_text_field() -> None:
    """文字 Form 欄位被送成檔案時，input 是 UploadFile，422 不可變成 500。"""
    response = TestClient(_validation_app(), raise_server_exceptions=False).post(
        "/upload",
        files={"name": ("a.txt", b"x"), "file": ("b.txt", b"y")},
        headers={"accept-language": "zh-TW"},
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail[0]["msg"] == "「name」的格式不正確"
    assert detail[0]["input"] == "a.txt"


def test_validation_handler_returns_422_for_nan_json() -> None:
    """JSON body 帶 NaN 時，input 是非有限浮點數，422 不可變成 500。"""
    response = TestClient(_validation_app(), raise_server_exceptions=False).post(
        "/email",
        content=b'{"email": NaN}',
        headers={
            "accept-language": "zh-TW",
            "content-type": "application/json",
        },
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    # NaN 不是字串，Pydantic 報字串型別錯誤，處理器回翻譯過的通用訊息
    assert detail[0]["msg"] == "「email」的格式不正確"
    assert detail[0]["input"] == "NaN"
