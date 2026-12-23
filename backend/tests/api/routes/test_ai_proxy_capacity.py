"""公平排隊接上 relay 與入口：逾時不送上游、模型下線不影響已收下的請求、入口兩段上限、
上游連線不排隊、AI 路徑佔用的 DB 連線上限。"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Header
from sqlalchemy import event
from sqlmodel import Session, col, delete, select

from app.api import ai_capacity
from app.api.deps import ai_api_key
from app.api.routes import ai_proxy
from app.core import metrics
from app.core.config import settings
from app.core.db import engine
from app.core.security import encrypt_value
from app.features.ai.config import settings as ai_api_settings
from app.models import (
    AIAPICredential,
    AIAPIRequest,
    AIAPIRequestStatus,
    AIAPIUsage,
    User,
)
from app.models.user import UserRole
from app.services.llm_gateway import relay_service as relay
from app.services.llm_gateway import usage_writer
from app.services.llm_gateway.auth_cache import (
    AIAPICredentialSnapshot,
    AIAPIUserSnapshot,
)
from app.services.resource import quota_service
from tests.test_ai_fair_queue import VirtualTime, drain, make_queue
from tests.test_ai_proxy_queue import BatchedRecords

CHAT = f"{settings.API_V1_STR}/ai-proxy/chat/completions"


async def settle(predicate: Callable[[], bool], seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.005)


def asgi_request(*, model: str, request_id: str, stream: bool = False) -> Any:
    from starlette.requests import Request

    messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    messages.put_nowait(
        {
            "type": "http.request",
            "body": json.dumps(
                {"model": model, "messages": [], "stream": stream}
            ).encode(),
            "more_body": False,
        }
    )
    scope = {
        "type": "http",
        "method": "POST",
        "scheme": "http",
        "path": CHAT,
        "query_string": b"",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-request-id", request_id.encode()),
        ],
        "server": ("testserver", 80),
        "client": ("testclient", 5000),
        "asgi": {"version": "3.0", "spec_version": "2.4"},
    }
    return Request(scope, messages.get)


async def consume(response: Any, request: Any) -> bytes:
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    await response(request.scope, request.receive, send)
    return b"".join(message.get("body", b"") for message in sent)


def ok_body(model: str = "A") -> dict[str, Any]:
    return {
        "id": "chatcmpl",
        "object": "chat.completion",
        "model": model,
        "choices": [],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1},
    }


@pytest.fixture
def relay_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """不連 DB／Redis：額度設定用內建預設、視窗放行、入帳記在記憶體。"""
    records: list[dict[str, Any]] = []

    async def record(**kwargs: Any) -> None:
        records.append(kwargs)

    async def catalogue() -> set[str]:
        return {"A", "fable-a"}

    async def no_settings(_runner: Any) -> None:
        return None

    async def allow(*_args: Any, **kwargs: Any) -> tuple[bool, dict[str, Any]]:
        return True, {"limit": kwargs["limit"], "current": 1}

    async def no_redis() -> None:
        return None

    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(relay, "record_usage_in_threadpool", record)
    monkeypatch.setattr(relay, "get_rejection_buffer", lambda: BatchedRecords(records))
    monkeypatch.setattr(relay, "public_models", catalogue)
    monkeypatch.setattr(relay, "in_progress", relay.InProgressCounter())
    monkeypatch.setattr(quota_service.ai_quota_config_cache, "get", no_settings)
    monkeypatch.setattr(quota_service.ai_model_limits_cache, "get", no_settings)
    monkeypatch.setattr(ai_proxy, "check_rate_limit_by_key", allow)
    monkeypatch.setattr(ai_api_settings, "ai_api_base_url", "http://litellm.test:4000")
    monkeypatch.setattr(ai_api_settings, "ai_api_api_key", "restricted-service-key")
    return SimpleNamespace(records=records)


# ─── A18：排隊逾時不送上游 ────────────────────────────────────────────────────


async def test_queue_timeout_returns_503_without_reaching_upstream(
    monkeypatch: pytest.MonkeyPatch, relay_env: SimpleNamespace
) -> None:
    vt = VirtualTime()
    queue = make_queue(vt, 1)  # 每 66.7 秒放行一個
    queue.queue_limit = lambda _model: 10  # type: ignore[method-assign, assignment]
    monkeypatch.setattr(relay, "_get_admission_queue", lambda: queue)
    upstream_calls: list[httpx.Request] = []

    def handle(req: httpx.Request) -> httpx.Response:
        upstream_calls.append(req)
        return httpx.Response(200, json=ok_body())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        head = await queue.acquire(queue.ticket("A", user="x0"))
        ahead = asyncio.create_task(queue.acquire(queue.ticket("A", user="x1")))
        req = asgi_request(model="A", request_id="late")
        task = asyncio.create_task(
            relay.relay_generation(
                endpoint="chat/completions",
                request=req,
                payload={"model": "A", "messages": []},
                model_name="A",
                user=SimpleNamespace(id="late-user"),
                credential=SimpleNamespace(id="key"),
            )
        )
        await drain()
        assert queue.waiting == 2
        await vt.advance(121)
        response = await task
        body = await consume(response, req)
    assert response.status_code == 503
    assert json.loads(body)["error"]["code"] == "server_busy"
    assert 1 <= int(response.headers["retry-after"]) <= 120
    assert upstream_calls == []
    assert [r["error_message"] for r in relay_env.records] == ["queue_timeout"]
    head.release()
    (await ahead).release()


# ─── A10（排隊部分）：已收下的請求在模型下線後照常完成 ─────────────────────────


async def test_offline_model_keeps_queued_and_running_requests(
    monkeypatch: pytest.MonkeyPatch, relay_env: SimpleNamespace
) -> None:
    vt = VirtualTime()
    queue = make_queue(vt, {"fable-a": 2})  # 每 33.3 秒放行一個
    monkeypatch.setattr(relay, "_get_admission_queue", lambda: queue)
    limits: dict[str, int] = {"fable-a": 3}

    async def model_limits(_runner: Any) -> dict[str, int]:
        return dict(limits)

    monkeypatch.setattr(quota_service.ai_model_limits_cache, "get", model_limits)
    gate = asyncio.Event()
    upstream_calls: list[str] = []

    async def handle(req: httpx.Request) -> httpx.Response:
        upstream_calls.append(req.headers["x-request-id"])
        if len(upstream_calls) == 1:
            await gate.wait()  # 第一個請求在上游處理中
        return httpx.Response(200, json=ok_body("fable-a"))

    student = SimpleNamespace(
        id=uuid.uuid4(),
        role=UserRole.student,
        ai_rpm_override=None,
        ai_max_in_progress_override=None,
    )
    admin = SimpleNamespace(
        id=uuid.uuid4(),
        role=UserRole.admin,
        ai_rpm_override=None,
        ai_max_in_progress_override=None,
    )

    async def send(user: Any, request_id: str) -> tuple[int, bytes]:
        req = asgi_request(model="fable-a", request_id=request_id)
        response = await ai_proxy._relay_generation(
            endpoint="chat/completions",
            request=req,
            user_and_credential=(user, SimpleNamespace(id="key", request_id="r")),
        )
        return response.status_code, await consume(response, req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        accepted = [asyncio.create_task(send(student, f"s{i}")) for i in range(3)]
        await settle(lambda: len(upstream_calls) == 1 and queue.waiting == 2)

        limits["fable-a"] = 0
        status, body = await send(student, "after")
        assert status == 403
        assert json.loads(body)["error"]["code"] == "model_not_allowed"

        await vt.advance(70)
        gate.set()
        results = await asyncio.gather(*accepted)
        assert [status for status, _ in results] == [200, 200, 200]
        assert upstream_calls == ["s0", "s1", "s2"]
        assert len(relay_env.records) == 3

        admin_task = asyncio.create_task(send(admin, "admin"))
        await vt.advance(40)
        assert (await admin_task)[0] == 200


# ─── A28：放行後不在上游連線池排隊 ────────────────────────────────────────────


async def test_released_requests_reach_upstream_without_pool_queueing(
    monkeypatch: pytest.MonkeyPatch, relay_env: SimpleNamespace
) -> None:
    received: dict[str, float] = {}
    released: dict[str, float] = {}

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                headers = {
                    name.strip().lower(): value.strip()
                    for name, _, value in (
                        line.decode().partition(":")
                        for line in head.split(b"\r\n")[1:]
                        if line
                    )
                }
                await reader.readexactly(int(headers.get("content-length", "0")))
                received[headers["x-request-id"]] = time.monotonic()
                await asyncio.sleep(5)
                payload = json.dumps(ok_body()).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
                    + f"content-length: {len(payload)}\r\n\r\n".encode()
                    + payload
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr(ai_api_settings, "ai_api_base_url", f"http://127.0.0.1:{port}")
    monkeypatch.setattr(relay, "_relay_http_client", relay._LoopBound())
    # 處理席位設成不限：150 個請求要同時在上游處理中，才超過 httpx 預設的 100 條
    # 連線、測得到連線池排隊。用預設的 16 個席位時同時只有 16 個在處理，連線池
    # 再小也不會排隊（測不到東西），而且要跑十輪、每輪等上游 5 秒。
    queue = relay.AdmissionQueue(
        capacity=lambda _model: 6000, seats=lambda _model: None
    )
    monkeypatch.setattr(relay, "_get_admission_queue", lambda: queue)
    acquire = queue.acquire

    async def timed_acquire(ticket: Any = None) -> Any:
        lease = await acquire(ticket)
        released[ticket.user] = time.monotonic()
        return lease

    monkeypatch.setattr(queue, "acquire", timed_acquire)

    async def one(index: int) -> int:
        request_id = f"r{index}"
        req = asgi_request(model="A", request_id=request_id)
        response = await relay.relay_generation(
            endpoint="chat/completions",
            request=req,
            payload={"model": "A", "messages": []},
            model_name="A",
            user=SimpleNamespace(id=request_id),
            credential=SimpleNamespace(id="key"),
        )
        await consume(response, req)
        return response.status_code

    try:
        statuses = await asyncio.gather(*(one(index) for index in range(150)))
    finally:
        client = relay._relay_http_client.value
        if client is not None:
            await client.aclose()
        server.close()
        await server.wait_closed()
    assert statuses == [200] * 150
    delays = [received[key] - released[key] for key in released]
    assert len(delays) == 150
    # 在連線池排隊要等上游 5 秒回應，門檻取一半，不受 CI 排程抖動影響。
    assert max(delays) < 2.5


# ─── A26：入口兩段上限 ────────────────────────────────────────────────────────


def _ai_app(authenticate: Callable[..., Any] | None = None) -> FastAPI:
    app = FastAPI()
    app.add_middleware(ai_capacity.AIIngressMiddleware)
    app.include_router(ai_proxy.router, prefix=settings.API_V1_STR)
    if authenticate is not None:
        app.dependency_overrides[ai_api_key.authenticate_ai_api_key] = authenticate
    return app


def _snapshot(name: str) -> tuple[AIAPIUserSnapshot, AIAPICredentialSnapshot]:
    user_id = uuid.uuid5(uuid.NAMESPACE_OID, name)
    return (
        AIAPIUserSnapshot(
            id=user_id,
            email=f"{name}@example.com",
            role=UserRole.student,
            is_active=True,
            ai_rpm_override=None,
            ai_max_in_progress_override=None,
        ),
        AIAPICredentialSnapshot(
            id=uuid.uuid4(), user_id=user_id, request_id=uuid.uuid4(), expires_at=None
        ),
    )


@pytest.fixture
async def gated_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[SimpleNamespace]:
    gate = asyncio.Event()
    entered: list[str] = []

    async def handle(req: httpx.Request) -> httpx.Response:
        entered.append(req.headers.get("x-request-id", ""))
        await gate.wait()
        return httpx.Response(200, json=ok_body())

    # 這裡要讓 300 個請求同時卡在上游；處理席位另有測試，這裡放寬到不限制
    queue = relay.AdmissionQueue(seats=lambda _model: 1000, max_processing=1000)
    monkeypatch.setattr(relay, "_get_admission_queue", lambda: queue)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(relay, "_get_relay_http_client", lambda: client)
        yield SimpleNamespace(gate=gate, entered=entered, queue=queue)
        gate.set()


def _ingress_active() -> float:
    return float(metrics.AI_INGRESS_ACTIVE._value.get())


async def _post(
    client: httpx.AsyncClient, key: str, request_id: str | None = None
) -> httpx.Response:
    return await client.post(
        CHAT,
        headers={"Authorization": f"Bearer {key}", "x-request-id": request_id or key},
        json={"model": "A", "messages": []},
    )


async def test_ingress_counts_only_the_pre_queue_stage(
    relay_env: SimpleNamespace, gated_upstream: SimpleNamespace
) -> None:
    stuck = asyncio.Event()
    stuck_keys: list[str] = []

    async def authenticate(
        authorization: str = Header(...),
    ) -> tuple[AIAPIUserSnapshot, AIAPICredentialSnapshot]:
        key = authorization.removeprefix("Bearer ")
        if key.startswith("stuck"):
            stuck_keys.append(key)
            await stuck.wait()
        return _snapshot(key.split("#", 1)[0])

    app = _ai_app(authenticate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        accepted: list[asyncio.Task[httpx.Response]] = []
        # 每批 20 人 × 3 個 < 入口上限 64；進入佇列後歸還入口名額，再送下一批
        for start in range(0, 100, 20):
            accepted += [
                asyncio.create_task(_post(client, f"u{user}#{n}"))
                for user in range(start, start + 20)
                for n in range(3)
            ]
            await settle(lambda n=len(accepted): len(gated_upstream.entered) == n)  # type: ignore[misc]
        assert len(gated_upstream.queue._retained) == 300
        assert _ingress_active() == 0

        overloaded = await _post(client, "u100#0")
        assert overloaded.status_code == 503
        assert overloaded.json()["error"]["code"] == "server_busy"
        assert int(overloaded.headers["retry-after"]) >= 1

        waiting_auth = [
            asyncio.create_task(_post(client, f"stuck{n}"))
            for n in range(ai_capacity.MAX_INGRESS)
        ]
        await settle(lambda: len(stuck_keys) == ai_capacity.MAX_INGRESS)
        busy = await _post(client, "u101#0")
        assert busy.status_code == 503
        assert busy.json()["error"]["code"] == "server_busy"
        assert busy.headers["retry-after"] == "1"

        gated_upstream.gate.set()
        assert [r.status_code for r in await asyncio.gather(*accepted)] == [200] * 300
        stuck.set()
        assert [r.status_code for r in await asyncio.gather(*waiting_auth)] == [
            200
        ] * ai_capacity.MAX_INGRESS
    assert _ingress_active() == 0
    assert [r["error_message"] for r in relay_env.records].count(
        "queue_overloaded"
    ) == 1


# ─── A25：AI 路徑同時佔用的 DB 連線 ≤ 12 ──────────────────────────────────────


class PoolGauge:
    def __init__(self) -> None:
        self.current = engine.pool.checkedout()  # type: ignore[attr-defined]
        self.baseline = self.current
        self.peak = self.current

    def checkout(self, *_args: Any) -> None:
        self.current += 1
        self.peak = max(self.peak, self.current)

    def checkin(self, *_args: Any) -> None:
        self.current -= 1


@pytest.fixture
def ai_accounts(db: Session) -> Any:  # noqa: ARG001 - 開放受保護的應用程式 DB
    keys: list[str] = []
    user_ids: list[uuid.UUID] = []
    with Session(engine) as session:
        for index in range(100):
            user = User(
                email=f"ai-pool-{uuid.uuid4().hex[:8]}-{index}@example.com",
                hashed_password="unused",
                role=UserRole.student,
            )
            request = AIAPIRequest(
                user_id=user.id,
                purpose="DB pool acceptance",
                api_key_name=f"pool{index}",
                status=AIAPIRequestStatus.approved,
            )
            key = f"ccai_{uuid.uuid4().hex}{uuid.uuid4().hex}"
            credential = AIAPICredential(
                user_id=user.id,
                request_id=request.id,
                base_url="http://test",
                api_key_encrypted=encrypt_value(key),
                api_key_prefix=key[:16],
                api_key_name=f"pool{index}",
            )
            session.add(user)
            session.flush()
            session.add(request)
            session.flush()
            session.add(credential)
            keys.append(key)
            user_ids.append(user.id)
        session.commit()
    yield keys
    with Session(engine) as session:
        session.exec(delete(AIAPIUsage).where(col(AIAPIUsage.user_id).in_(user_ids)))
        session.exec(
            delete(AIAPICredential).where(col(AIAPICredential.user_id).in_(user_ids))
        )
        session.exec(
            delete(AIAPIRequest).where(col(AIAPIRequest.user_id).in_(user_ids))
        )
        session.exec(delete(User).where(col(User.id).in_(user_ids)))
        session.commit()


async def test_ai_path_holds_at_most_twelve_db_connections(
    monkeypatch: pytest.MonkeyPatch,
    gated_upstream: SimpleNamespace,
    ai_accounts: list[str],
) -> None:
    async def allow(*_args: Any, **kwargs: Any) -> tuple[bool, dict[str, Any]]:
        return True, {"limit": kwargs["limit"], "current": 1}

    async def catalogue() -> set[str]:
        return {"A"}

    async def no_redis() -> None:
        return None

    monkeypatch.setattr(ai_proxy, "get_redis", no_redis)
    monkeypatch.setattr(ai_proxy, "check_rate_limit_by_key", allow)
    monkeypatch.setattr(relay, "public_models", catalogue)
    monkeypatch.setattr(relay, "in_progress", relay.InProgressCounter())
    monkeypatch.setattr(relay, "_usage_tasks", set())
    writer = usage_writer.UsageWriter()  # 前面的測試可能已關掉共用的 writer
    monkeypatch.setattr(usage_writer, "_writer", writer)
    monkeypatch.setattr(ai_api_settings, "ai_api_base_url", "http://litellm.test:4000")
    gauge = PoolGauge()
    event.listen(engine.pool, "checkout", gauge.checkout)
    event.listen(engine.pool, "checkin", gauge.checkin)
    ai_capacity.start_ai_capacity()
    try:
        app = _ai_app()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            tasks: list[asyncio.Task[httpx.Response]] = []
            # 排隊前的入口上限是 64：每批 20 人 × 3 個，進入佇列後再送下一批
            for start in range(0, 100, 20):
                for index in range(start, start + 20):
                    tasks += [
                        asyncio.create_task(
                            _post(client, ai_accounts[index], f"pool-{index}-{n}")
                        )
                        for n in range(3)
                    ]
                await settle(
                    lambda n=len(tasks): len(gated_upstream.entered) == n,  # type: ignore[misc]
                    30,
                )
            assert len(gated_upstream.queue._retained) == 300
            # 全部在等上游、還沒有入帳：AI 路徑不持有任何 DB 連線
            assert gauge.current == gauge.baseline
            gated_upstream.gate.set()
            responses = await asyncio.gather(*tasks)
        assert [r.status_code for r in responses] == [200] * 300
        await settle(lambda: not relay._usage_tasks, 30)
        await settle(lambda: gauge.current == gauge.baseline, 30)
    finally:
        event.remove(engine.pool, "checkout", gauge.checkout)
        event.remove(engine.pool, "checkin", gauge.checkin)
        writer.executor.shutdown(wait=True)
    assert gauge.peak - gauge.baseline <= 12
    # 入帳確實在量測期間發生（backlog 滿時丟棄是 §6.4 的既有行為，不在此驗）
    with Session(engine) as session:
        rows = session.exec(
            select(AIAPIUsage).where(
                col(AIAPIUsage.request_id).in_(gated_upstream.entered)
            )
        ).all()
    assert rows
