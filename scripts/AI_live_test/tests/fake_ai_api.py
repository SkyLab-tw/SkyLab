"""離線測試用的假公開 AI API：照後端的規則扣點、限同時數，可故意做錯。

``httpx.MockTransport(proxy.handler)`` 取代真實網路；時間用 ``FakeClock``，
視窗滑動與等待都不需要真的睡。
"""

from __future__ import annotations

import asyncio
import json
import random
from dataclasses import dataclass, field
from typing import Any

import httpx
from ai_api_live.probe import LONG_PROMPT

POINT_SCALE = 1000
WINDOW = 60.0


class FakeClock:
    def __init__(self) -> None:
        self.value = 1000.0
        self.slept: list[float] = []

    def now(self) -> float:
        return self.value

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.value += seconds


def cost_of(limit: int | None) -> int:
    return 0 if limit is None else max(1, 20000 // limit)


@dataclass
class FakeAccount:
    points: int | None = 20
    max_in_progress: int | None = 3
    admin: bool = False
    used: list[tuple[float, int]] = field(default_factory=list)
    in_progress: int = 0


class FakeProxy:
    def __init__(
        self,
        *,
        keys: dict[str, FakeAccount],
        limits: dict[str, int | None] | None = None,
        clock: FakeClock | None = None,
        bugs: set[str] | None = None,
        generation_delay: float = 0.0,
        queue_capacity: int | None = None,
        window: float = WINDOW,
    ) -> None:
        self.keys = keys
        self.limits = limits if limits is not None else {"model-a": 20, "model-b": 10}
        self.clock = clock or FakeClock()
        self.bugs = bugs or set()
        self.generation_delay = generation_delay
        self.queue_capacity = queue_capacity
        self.window = window
        self.active = 0
        self.generated = 0
        self.requests: list[tuple[str, str]] = []

    # ── 帳號 ───────────────────────────────────────────────
    def account(self, key: str) -> FakeAccount:
        return self.keys[key]

    def used_points(self, account: FakeAccount) -> int:
        now = self.clock.now()
        account.used = [(t, c) for t, c in account.used if now - t < self.window]
        return sum(c for _, c in account.used)

    def status_body(self, account: FakeAccount) -> dict[str, Any]:
        used = self.used_points(account)
        budget = None if account.points is None else account.points * POINT_SCALE
        models: list[dict[str, Any]] = []
        if not account.admin:
            for model, limit in sorted(self.limits.items()):
                if limit == 0:
                    models.append(
                        {"model": model, "limit": 0, "current": 0, "remaining": 0}
                    )
                    continue
                cost = cost_of(limit)
                models.append(
                    {
                        "model": model,
                        "limit": limit,
                        "current": used // cost if cost else 0,
                        "remaining": None
                        if budget is None or not cost
                        else max(0, budget - used) // cost
                        + (1 if "status_off_by_one" in self.bugs else 0),
                    }
                )
        return {
            "limit_per_minute": None if account.admin else account.points,
            "current_usage": used // POINT_SCALE,
            "remaining": None
            if budget is None or account.admin
            else max(0, budget - used) // POINT_SCALE,
            "reset_at": "2026-12-09T00:00:00+00:00",
            "source": "admin" if account.admin else "role_default",
            "model_limits": models,
            "max_in_progress": None if account.admin else account.max_in_progress,
            "in_progress": account.in_progress,
            "disabled": False,
            "error": None,
        }

    # ── HTTP ──────────────────────────────────────────────
    async def handler(self, request: httpx.Request) -> httpx.Response:
        key = request.headers.get("authorization", "").removeprefix("Bearer ")
        path = request.url.path
        self.requests.append((request.method, path))
        if key not in self.keys:
            return httpx.Response(401, json={"detail": "bad key"})
        account = self.keys[key]
        if path.endswith("/models"):
            return httpx.Response(
                200, json={"data": [{"id": m} for m in sorted(self.limits)]}
            )
        if path.endswith("/usage/my"):
            return httpx.Response(200, json={"data": [], "count": 0})
        if path.endswith("/rate-limit/status"):
            return httpx.Response(200, json=self.status_body(account))
        if path.endswith("/chat/completions"):
            return await self.chat(request, account)
        return httpx.Response(404)

    def error(self, status: int, code: str) -> httpx.Response:
        return httpx.Response(
            status,
            json={"error": {"message": code, "type": "x", "param": None, "code": code}},
        )

    async def chat(
        self, request: httpx.Request, account: FakeAccount
    ) -> httpx.Response:
        payload, rejection = await self.admit(request, account)
        if rejection is not None:
            return rejection
        return await self.generate(payload, account)

    async def admit(
        self, request: httpx.Request, account: FakeAccount
    ) -> tuple[dict[str, Any], httpx.Response | None]:
        """解析、模型下線、扣點、同時數、佇列；放行時 in_progress 已加 1。"""
        try:
            payload = json.loads(request.content)
        except ValueError:
            if "charge_on_400" in self.bugs and account.points is not None:
                account.used.append((self.clock.now(), 1000))
            return {}, self.error(400, "invalid_json")
        model = payload.get("model") if isinstance(payload, dict) else None
        if not isinstance(model, str):
            if "charge_on_400" in self.bugs and account.points is not None:
                account.used.append((self.clock.now(), 1000))
            return {}, self.error(400, "missing_model")
        limit = self.limits.get(model, 20)
        if not account.admin:
            if limit == 0:
                return {}, self.error(403, "model_not_allowed")
            cost = cost_of(limit)
            if "under_charge" in self.bugs:
                cost //= 2
            if "charge_unlimited" in self.bugs and limit is None:
                cost = 1000
            if account.points is not None and cost:
                budget = account.points * POINT_SCALE
                used = self.used_points(account)
                if used + cost > budget:
                    scope = "model" if "wrong_scope" in self.bugs else "account"
                    retry = "30" if "bad_retry_after" in self.bugs else "60"
                    return {}, httpx.Response(
                        429,
                        headers={"Retry-After": retry},
                        json={
                            "detail": {
                                "error": "rate_limit_exceeded",
                                "scope": scope,
                                "limit": account.points,
                                "current": used // POINT_SCALE,
                            }
                        },
                    )
                account.used.append((self.clock.now(), cost))
        if "reject_unlimited" in self.bugs and (
            account.points is None or account.admin
        ):
            self.generated += 1
            if self.generated % 5 == 0:
                return {}, httpx.Response(
                    429, json={"detail": {"scope": "account", "limit": 0}}
                )
        cap = account.max_in_progress
        if (
            "no_in_progress_limit" not in self.bugs
            and not account.admin
            and cap is not None
            and account.in_progress >= cap
        ):
            return {}, httpx.Response(
                429,
                headers={"Retry-After": "1"},
                json={"detail": {"scope": "in_progress", "limit": cap}},
            )
        account.in_progress += 1
        self.generated += 1
        if (
            self.queue_capacity is not None
            and limit is not None
            and self.active >= self.queue_capacity
        ):
            if "slow_reject" in self.bugs:
                await asyncio.sleep(1.2)
            account.in_progress -= 1
            return {}, httpx.Response(
                503,
                headers={} if "no_retry_after" in self.bugs else {"Retry-After": "5"},
                json={"error": {"code": "queue_full"}},
            )
        self.active += 1
        return payload, None

    async def generate(
        self, payload: dict[str, Any], account: FakeAccount
    ) -> httpx.Response:
        """一般短請求：照 generation_delay 睡一下，結束時釋放同時數。"""
        try:
            if self.generation_delay:
                await asyncio.sleep(self.generation_delay)
            if payload.get("stream"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=Body(
                        _once(
                            b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\n'
                            b"data: [DONE]\n\n"
                        )
                    ),
                )
            body = json.dumps(
                {
                    "choices": [
                        {"message": {"content": "OK"}, "finish_reason": "stop"}
                    ],
                    "usage": {
                        "prompt_tokens": 3,
                        "completion_tokens": 1,
                        "total_tokens": 4,
                    },
                }
            ).encode()
            return httpx.Response(200, stream=Body(_once(body)))
        finally:
            self.active -= 1
            if "leak_in_progress" not in self.bugs:
                account.in_progress -= 1

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


@dataclass
class _QueueTicket:
    key_value: str
    arrival: int
    released: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)


class QueuingProxy(FakeProxy):
    """單席位真的會排隊的假代理：放行後才開始生成，一次只處理一個。

    ``admit``（扣點、in_progress 加一）與排隊分開：請求先被
    ``admit`` 計入 in_progress，再等放行，仿照後端 in_progress 在
    AdmissionQueue 之前加一。新連線先睡一段隨機延遲再進 admit，
    模擬連線建立抖動：到達順序不保證等於送出順序。

    ``order`` 為 ``"fifo"`` 時依到達順序放行；為 ``"round_robin"``
    時優先放行「該 key 還沒有被放行過」的請求，再放行各 key 的
    第二個、第三個，仿照公平排隊。
    """

    def __init__(
        self,
        *,
        order: str = "fifo",
        service_delay: float = 0.4,
        connection_jitter: float = 0.02,
        seed: int = 1,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        if order not in {"fifo", "round_robin"}:
            raise ValueError(f"unknown queue order: {order}")
        self.order = order
        self.service_delay = service_delay
        self.connection_jitter = connection_jitter
        self._rng = random.Random(seed)
        self._pending: list[_QueueTicket] = []
        self._arrival_counter = 0
        self._served: dict[str, int] = {}
        self._wakeup = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        # 生成時間由放行後開始算，不用 FakeProxy 的 generation_delay。
        self.generation_delay = service_delay

    async def chat(
        self, request: httpx.Request, account: FakeAccount
    ) -> httpx.Response:
        if self.connection_jitter:
            await asyncio.sleep(self._rng.uniform(0, self.connection_jitter))
        payload, rejection = await self.admit(request, account)
        if rejection is not None:
            return rejection
        key_value = request.headers.get("authorization", "").removeprefix("Bearer ")
        ticket = _QueueTicket(key_value, self._arrival_counter)
        self._arrival_counter += 1
        self._pending.append(ticket)
        self._wakeup.set()
        if self._worker is None:
            self._worker = asyncio.create_task(self._serve())
        await ticket.released.wait()
        try:
            return await self.generate(payload, account)
        finally:
            ticket.done.set()

    async def _serve(self) -> None:
        while True:
            if not self._pending:
                self._wakeup.clear()
                await self._wakeup.wait()
                continue
            if self.order == "fifo":
                ticket = self._pending.pop(0)
            else:
                ticket = min(
                    self._pending,
                    key=lambda item: (
                        self._served.get(item.key_value, 0),
                        item.arrival,
                    ),
                )
                self._pending.remove(ticket)
            self._served[ticket.key_value] = self._served.get(ticket.key_value, 0) + 1
            ticket.released.set()
            await ticket.done.wait()


def _sse(event: dict[str, Any]) -> bytes:
    return b"data: " + json.dumps(event).encode() + b"\n\n"


def token_event(text: str = "x") -> bytes:
    return _sse({"choices": [{"delta": {"content": text}, "finish_reason": None}]})


def finish_event(reason: str = "stop") -> bytes:
    return _sse({"choices": [{"delta": {}, "finish_reason": reason}]})


class Body(httpx.AsyncByteStream):
    """非同步產生器的回應本文；用戶端關閉連線時（aclose）也關掉產生器。"""

    def __init__(self, generator) -> None:
        self._generator = generator

    async def __aiter__(self):
        async for chunk in self._generator:
            yield chunk

    async def aclose(self) -> None:
        await self._generator.aclose()


async def _once(data: bytes):
    yield data


class KeepaliveProxy(FakeProxy):
    """長生成的假代理：用縮小後的時間送「延遲 headers＋保活」或「SSE 註解」。

    ``scenario`` 決定 /chat/completions 的行為；max_tokens == 256 的請求視為校準。
    """

    def __init__(
        self,
        *,
        scenario: str = "ok",
        after: float = 0.3,
        interval: float = 0.15,
        total: float = 0.9,
        calibration_tokens: int = 64,
        calibration_delay_repeats: dict[str, int] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.scenario = scenario
        self.after = after
        self.interval = interval
        self.total = total
        self.calibration_tokens = calibration_tokens
        # 每個模型每個校準 token 執行幾次 0.001 秒的 sleep；用次數而不是
        # 不同的 sleep 秒數，避免 Windows 上 asyncio.sleep 的最小時間單位
        # 把 0.001 與 0.005 都取整成同一個間隔，量不到速度差。
        self.calibration_delay_repeats = calibration_delay_repeats or {}

    async def chat(
        self, request: httpx.Request, account: FakeAccount
    ) -> httpx.Response:
        payload = json.loads(request.content)
        account.in_progress += 1
        self.generated += 1
        return await self.serve(payload, account)

    async def serve(
        self, payload: dict[str, Any], account: FakeAccount
    ) -> httpx.Response:
        if payload.get("max_tokens") == 256:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=Body(self._calibration(account, payload.get("model"))),
            )
        if payload.get("stream"):
            return await self._stream(account)
        return await self._nonstream(account)

    def _release(self, account: FakeAccount) -> None:
        if "leak_in_progress" not in self.bugs:
            account.in_progress -= 1

    async def _calibration(self, account: FakeAccount, model: Any = None):
        try:
            repeats = (
                max(1, self.calibration_delay_repeats.get(model, 1))
                if isinstance(model, str)
                else 1
            )
            for _ in range(self.calibration_tokens):
                for _ in range(repeats):
                    await asyncio.sleep(0.001)
                yield token_event()
            yield finish_event("length")
            yield b"data: [DONE]\n\n"
        finally:
            self._release(account)

    async def _nonstream(self, account: FakeAccount) -> httpx.Response:
        body = json.dumps(
            {"error": {"message": "boom"}}
            if self.scenario == "error_body"
            else {
                "choices": [{"message": {"content": "x"}, "finish_reason": "length"}],
                **(
                    {}
                    if self.scenario == "no_usage"
                    else {"usage": {"completion_tokens": 100}}
                ),
            }
        ).encode()
        if self.scenario == "fast":
            self._release(account)
            return httpx.Response(200, stream=Body(_once(body)))
        if self.scenario == "no_keepalive":
            await asyncio.sleep(self.total)
            self._release(account)
            return httpx.Response(200, stream=Body(_once(body)))
        await asyncio.sleep(self.after)

        async def content():
            try:
                if self.scenario == "gap":
                    yield b"\n"
                    await asyncio.sleep(self.total + 0.5)
                else:
                    elapsed = self.after
                    while elapsed + self.interval < self.total:
                        await asyncio.sleep(self.interval)
                        elapsed += self.interval
                        yield b"\n"
                    await asyncio.sleep(max(0.0, self.total - elapsed))
                yield body
            finally:
                self._release(account)

        return httpx.Response(200, stream=Body(content()))

    async def _stream(self, account: FakeAccount) -> httpx.Response:
        role = _sse({"choices": [{"delta": {"role": "assistant", "content": ""}}]})

        async def content():
            try:
                if self.scenario == "fast":
                    yield token_event()
                    yield finish_event()
                    yield b"data: [DONE]\n\n"
                    return
                waited = 0.0
                late = self.after + self.interval
                while waited < late:
                    await asyncio.sleep(self.interval)
                    waited += self.interval
                    if self.scenario == "gap":
                        await asyncio.sleep(self.total)
                        break
                    yield (
                        role
                        if self.scenario == "late_no_comment"
                        else b": keep-alive\n\n"
                    )
                while True:
                    yield token_event()
                    await asyncio.sleep(0.02)
                    waited += 0.02
                    if self.scenario != "endless" and waited >= self.total:
                        break
                if self.scenario == "error_event":
                    yield _sse({"error": {"message": "boom"}})
                if self.scenario != "no_finish":
                    yield finish_event()
                if self.scenario != "no_done":
                    yield b"data: [DONE]\n\n"
            finally:
                self._release(account)

        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=Body(content()),
        )


class FullProxy(KeepaliveProxy):
    """端到端用：先照 FakeProxy 的額度與佇列規則放行，再依 prompt 分流。

    短請求一律用預設的短 prompt；校準、長生成與長 prompt 用
    ``LONG_PROMPT`` 或「hello 」重複的長 prompt。不可依校準量到的
    ``max_tokens`` 分流：Windows 上 ``asyncio.sleep(0.001)`` 實際約
    15 毫秒，校準速度只剩約 64 tokens/秒，換算出的 max_tokens 約 50，
    依門檻分流會把本該走縮時保活情境的長請求誤送去短生成。
    ``serve`` 內再依 ``max_tokens == 256`` 分出校準與長生成。
    """

    async def chat(
        self, request: httpx.Request, account: FakeAccount
    ) -> httpx.Response:
        payload, rejection = await self.admit(request, account)
        if rejection is not None:
            return rejection
        messages = payload.get("messages")
        first = messages[0] if isinstance(messages, list) and messages else {}
        content = str(first.get("content", "")) if isinstance(first, dict) else ""
        if LONG_PROMPT in content or "hello " in content:
            self.active -= 1  # 長生成不計入「同時處理」，只由 in_progress 追蹤
            return await self.serve(payload, account)
        return await self.generate(payload, account)
