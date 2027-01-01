"""請求內容上限：未登入者不能在驗證之前把大 body 送進後端，現有的上傳功能照常可用。"""

from __future__ import annotations

import base64
import json
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, File, Request, UploadFile, WebSocket
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient

from app.ai.teacher_judge.config import settings as teacher_judge_settings
from app.api.request_body import CONTROL_PLANE_JSON_MAX_BYTES
from app.api.routes import teaching_classes
from app.core import security
from app.core.request_body_limit import (
    ANONYMOUS_MAX_BYTES,
    DEFAULT_MAX_BYTES,
    RequestBodyLimitMiddleware,
    body_limit,
)
from app.features.ai.config import AIAPIEnvSettings
from app.main import app
from app.models.user_feedback import (
    USER_FEEDBACK_ATTACHMENT_MAX_BYTES,
    USER_FEEDBACK_MAX_ATTACHMENTS,
)
from app.services.course_environment import environment_service
from app.services.template import template_files
from app.services.user import avatar_service, roster_csv

MIB = 1024 * 1024
CHUNK = b" " * 65536
MULTIPART = "multipart/form-data; boundary=x"
# 寫死的 id：測試名稱要固定，xdist 各行程收集到的才會一致
WEEK_FILES = (
    f"/api/v1/teaching-classes/{uuid.UUID(int=1)}/weeks/{uuid.UUID(int=2)}/files"
)
LOCALES = Path(__file__).parents[1] / "app" / "locales"

# 每個收檔案的端點，以及它在程式裡允許的檔案大小。新增上傳端點時要加在這裡，
# 並視大小在 app/core/request_body_limit.py 與 nginx 各加一條上限。
UPLOAD_ROUTES = {
    "/api/v1/users/me/avatar": avatar_service.AVATAR_MAX_BYTES,
    "/api/v1/templates/{template_id}/attachments": template_files.ATTACHMENT_MAX_BYTES,
    "/api/v1/course-environments/{environment_id}/files": (
        environment_service.MAX_ENVIRONMENT_FILE_BYTES
    ),
    "/api/v1/teaching-classes/{class_id}/weeks/{week_id}/files": (
        teaching_classes.MAX_TASK_FILE_BYTES
    ),
    "/api/v1/teaching-classes/{teaching_class_id}/judge/sessions/{session_id}/attachments": (
        teacher_judge_settings.VLLM_MAX_UPLOAD_SIZE_MB * MIB
    ),
    "/api/v1/feedback/": (
        USER_FEEDBACK_MAX_ATTACHMENTS * USER_FEEDBACK_ATTACHMENT_MAX_BYTES
    ),
    "/api/v1/teaching-classes/{class_id}/students/import-csv": (
        roster_csv.MAX_ROSTER_CSV_BYTES
    ),
    "/api/v1/user-groups/{group_id}/members/import-csv": (
        roster_csv.MAX_ROSTER_CSV_BYTES
    ),
}


def _token(*, expires: timedelta = timedelta(minutes=5), refresh: bool = False) -> str:
    create = security.create_refresh_token if refresh else security.create_access_token
    return create(uuid.uuid4(), expires)


async def _request(
    target: Any,
    path: str,
    *,
    method: str = "POST",
    content_type: str = "application/json",
    declared: int | None = None,
    actual: int,
    token: str | None = None,
    language: str = "en",
) -> tuple[int, dict[str, Any], int]:
    """直接以 ASGI 送出請求，回傳（狀態碼、JSON 內容、後端實際收下的位元組數）。"""
    headers = [
        (b"content-type", content_type.encode()),
        (b"accept-language", language.encode()),
    ]
    if declared is not None:
        headers.append((b"content-length", str(declared).encode()))
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    taken = 0
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        nonlocal taken
        size = min(len(CHUNK), actual - taken)
        taken += size
        return {
            "type": "http.request",
            "body": CHUNK[:size],
            "more_body": taken < actual,
        }

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("203.0.113.9", 40000),
        "server": ("testserver", 80),
        "state": {},
    }
    await target(scope, receive, send)
    body = b"".join(message.get("body", b"") for message in sent[1:])
    return sent[0]["status"], json.loads(body), taken


# ── 真的 app：觸發情境 ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/login/totp",
        "/api/v1/login/google",
        "/api/v1/login/ldap",
        "/api/v1/login/refresh-token",
        "/api/v1/login/access-token",
        "/api/v1/reset-password/",
        "/api/v1/setup/admin",
    ],
)
@pytest.mark.parametrize("declared", [250 * MIB, None])
async def test_anonymous_endpoints_do_not_take_in_a_huge_body(
    path: str, declared: int | None
) -> None:
    content_type = (
        "application/x-www-form-urlencoded"
        if path.endswith("access-token")
        else "application/json"
    )
    status, body, taken = await _request(
        app, path, content_type=content_type, declared=declared, actual=250 * MIB
    )

    assert status == 413
    assert body == {"detail": "The request body exceeds the allowed size."}
    if declared is None:
        # chunked：最多多收到一塊就停
        assert taken <= ANONYMOUS_MAX_BYTES + len(CHUNK)
    else:
        assert taken == 0


@pytest.mark.parametrize("route", UPLOAD_ROUTES)
async def test_uploads_without_a_platform_token_are_not_taken_in(route: str) -> None:
    path = re.sub(r"\{\w+\}", str(uuid.uuid4()), route)
    size = 1 * MIB
    for token, expected in [
        (None, 413),
        ("forged", 401),
        (_token(refresh=True), 401),
        (_token() + "x", 401),
    ]:
        status, _body, taken = await _request(
            app,
            path,
            content_type=MULTIPART,
            declared=size,
            actual=size,
            token=token,
        )
        assert (status, taken) == (expected, 0)


def test_expired_token_upload_still_reaches_the_route_auth_check() -> None:
    """前端靠 401 續期後重送：上傳途中 token 過期不能變成 413。"""
    response = TestClient(app).post(
        WEEK_FILES,
        files={"file": ("a.txt", b"x" * (3 * MIB))},
        headers={"authorization": f"Bearer {_token(expires=timedelta(minutes=-5))}"},
    )
    assert response.status_code == 401


@pytest.mark.parametrize("language", ["zh-TW", "en", "ja"])
async def test_rejection_follows_the_interface_language(language: str) -> None:
    catalog = json.loads(
        (LOCALES / language / "routes_c.json").read_text(encoding="utf-8")
    )
    _status, body, _taken = await _request(
        app,
        "/api/v1/login/totp",
        declared=5 * MIB,
        actual=5 * MIB,
        language=language,
    )
    assert body == {"detail": catalog["error.request_body_too_large"]}


async def test_ai_proxy_checks_the_key_before_the_body() -> None:
    """大請求照樣由 AI API 自己以金鑰錯誤回應，middleware 不搶先回別的格式。"""
    status, _body, taken = await _request(
        app, "/api/v1/ai-proxy/chat/completions", declared=20 * MIB, actual=20 * MIB
    )
    # 沒帶 Authorization：路由的必填標頭檢查
    assert (status, taken) == (422, 0)


# ── 小 app：放行的那一側與邊界 ─────────────────────────────────────


@pytest.fixture
def client() -> Iterator[TestClient]:
    small = FastAPI()
    small.add_middleware(RequestBodyLimitMiddleware)

    @small.post("/api/v1/teaching-classes/{class_id}/weeks/{week_id}/files")
    async def upload(
        class_id: str, week_id: str, file: UploadFile = File(...)
    ) -> dict[str, int]:
        return {"size": len(await file.read())}

    @small.post("/{path:path}")
    async def echo(path: str, request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    @small.get("/stream")
    async def stream() -> StreamingResponse:
        async def chunks() -> AsyncIterator[bytes]:
            for index in range(3):
                yield f"data: {index}\n\n".encode()

        return StreamingResponse(chunks(), media_type="text/event-stream")

    @small.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_bytes(await websocket.receive_bytes())

    with TestClient(small) as test_client:
        yield test_client


def _chunked(size: int) -> Iterator[bytes]:
    """沒有 Content-Length 的 chunked 上傳。"""
    while size > 0:
        yield CHUNK[: min(size, len(CHUNK))]
        size -= len(CHUNK)


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize(
    ("path", "signed_in", "limit"),
    [
        ("/api/v1/login/totp", False, ANONYMOUS_MAX_BYTES),
        ("/api/v1/vm-requests/", True, DEFAULT_MAX_BYTES),
        ("/api/v1/ai-api/requests", True, CONTROL_PLANE_JSON_MAX_BYTES),
        # 金鑰不是平台 token，由路由自己驗證
        ("/api/v1/ai-proxy/chat/completions", False, 16 * MIB),
        # 上傳端點改送 JSON 不能拿到上傳的額度
        (WEEK_FILES + "/x", True, DEFAULT_MAX_BYTES),
    ],
)
def test_limit_is_exact(
    client: TestClient, path: str, signed_in: bool, limit: int, chunked: bool
) -> None:
    headers = {"content-type": "application/json"}
    if signed_in:
        headers["authorization"] = f"Bearer {_token()}"

    def post(size: int) -> int:
        content: Any = _chunked(size) if chunked else b" " * size
        return client.post(path, content=content, headers=headers).status_code

    assert post(limit) == 200
    assert post(limit + 1) == 413


async def test_understated_content_length_is_still_counted() -> None:
    small = FastAPI()
    small.add_middleware(RequestBodyLimitMiddleware)

    @small.post("/api/v1/login/totp")
    async def read(request: Request) -> int:
        return len(await request.body())

    status, _body, taken = await _request(
        small, "/api/v1/login/totp", declared=10, actual=50 * MIB
    )
    assert status == 413
    assert taken <= ANONYMOUS_MAX_BYTES + len(CHUNK)


def test_signed_in_user_can_upload_a_full_size_file(client: TestClient) -> None:
    size = teaching_classes.MAX_TASK_FILE_BYTES
    response = client.post(
        WEEK_FILES,
        files={"file": ("a" * 255, b"\0" * size)},
        headers={"authorization": f"Bearer {_token()}"},
    )
    assert response.json() == {"size": size}


def test_upload_path_only_widens_multipart(client: TestClient) -> None:
    for content_type in ("application/json", "application/x-www-form-urlencoded", ""):
        assert body_limit(WEEK_FILES, content_type) == (DEFAULT_MAX_BYTES, True)
    assert body_limit(WEEK_FILES, 'Multipart/Form-Data; boundary="x"')[0] > 100 * MIB


def test_streaming_response_and_websocket_are_untouched(client: TestClient) -> None:
    response = client.get("/stream")
    assert response.text == "data: 0\n\ndata: 1\n\ndata: 2\n\n"

    big = b"x" * (DEFAULT_MAX_BYTES * 2)
    with client.websocket_connect("/ws") as ws:
        ws.send_bytes(big)
        assert ws.receive_bytes() == big


# ── 上限表與端點、nginx 對得上 ─────────────────────────────────────


def _body_paths(content_type: str | None = None) -> set[str]:
    """有 request body 的端點路徑；給了 content_type 就只留收那一種的。"""
    return {
        path
        for path, operations in app.openapi()["paths"].items()
        for operation in operations.values()
        if "requestBody" in operation
        and (
            content_type is None or content_type in operation["requestBody"]["content"]
        )
    }


def _nginx_config() -> str:
    path = Path(__file__).parents[2] / "nginx" / "default.conf.template"
    return path.read_text(encoding="utf-8")


def _nginx_limit(path: str) -> int:
    """照 nginx 選 location 的規則找出 path 的 client_max_body_size。"""
    locations = re.findall(
        r"^    location (?:(=|\^~|~) )?(\S+) \{\n(.*?)^    \}",
        _nginx_config(),
        re.MULTILINE | re.DOTALL,
    )
    prefixes = [
        item for item in locations if item[0] in ("", "^~") and path.startswith(item[1])
    ]
    exact = [item for item in locations if item[0] == "=" and item[1] == path]
    regexes = [
        item for item in locations if item[0] == "~" and re.search(item[1], path)
    ]
    longest = max(prefixes, key=lambda item: len(item[1]))
    if exact:
        chosen = exact[0]
    elif longest[0] == "^~" or not regexes:
        chosen = longest
    else:
        chosen = regexes[0]
    match = re.search(r"client_max_body_size (\d+)([km]);", chosen[2])
    assert match, f"{path}: location {chosen[1]} has no body limit of its own"
    return int(match[1]) * {"k": 1024, "m": MIB}[match[2]]


def test_every_upload_route_is_listed() -> None:
    assert _body_paths("multipart/form-data") == set(UPLOAD_ROUTES)


@pytest.mark.parametrize("route", UPLOAD_ROUTES)
def test_upload_limit_fits_the_file_plus_multipart_overhead(route: str) -> None:
    path = re.sub(r"\{\w+\}", str(uuid.uuid4()), route)
    allowed = UPLOAD_ROUTES[route]
    limit, _ = body_limit(path, MULTIPART)
    assert allowed + MIB <= limit <= allowed + 2 * MIB
    assert _nginx_limit(path) == limit


def test_nginx_and_backend_agree_on_every_route_with_a_body() -> None:
    paths = {re.sub(r"\{\w+\}", str(uuid.uuid4()), path) for path in _body_paths()}
    assert len(paths) > 100
    mismatched = {
        path: (_nginx_limit(path), body_limit(path, MULTIPART)[0])
        for path in paths
        if _nginx_limit(path) != body_limit(path, MULTIPART)[0]
    }
    assert mismatched == {}


def test_ai_proxy_ceiling_leaves_room_for_the_configured_limit() -> None:
    """超過預設上限時由 AI API 自己回 OpenAI 格式的 413，不是先被共用上限擋下。"""
    default = AIAPIEnvSettings.model_fields["ai_api_max_request_body_bytes"].default
    assert default < body_limit("/api/v1/ai-proxy/chat/completions", None)[0]


def test_ai_proxy_default_limit_takes_a_photo_and_matches_the_env_example() -> None:
    default = AIAPIEnvSettings.model_fields["ai_api_max_request_body_bytes"].default
    photo = base64.b64encode(bytes(5 * 1024 * 1024))
    assert len(photo) < default
    example = (Path(__file__).parents[2] / ".env.example").read_text(encoding="utf-8")
    assert f"\nAI_API_MAX_REQUEST_BODY_BYTES={default}\n" in example


def test_nginx_answers_413_in_json_with_the_backend_wording() -> None:
    config = _nginx_config()
    assert "error_page 413 @body_too_large;" in config
    assert """return 413 '{"detail":"$skylab_body_too_large"}';""" in config
    block = config.split("$skylab_body_too_large {", 1)[1].split("}", 1)[0]
    for language, key in [("zh-TW", "default"), ("en", "~*^en"), ("ja", "~*^ja")]:
        catalog = json.loads(
            (LOCALES / language / "routes_c.json").read_text(encoding="utf-8")
        )
        text = catalog["error.request_body_too_large"]
        assert re.search(rf'^\s*{re.escape(key)}\s+"{re.escape(text)}";', block, re.M)
