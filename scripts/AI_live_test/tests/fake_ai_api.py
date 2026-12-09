"""離線測試用的假公開 AI API：照後端的規則扣點、限同時數，可故意做錯。

``httpx.MockTransport(proxy.handler)`` 取代真實網路；時間用 ``FakeClock``，
視窗滑動與等待都不需要真的睡。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import httpx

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
    ) -> None:
        self.keys = keys
        self.limits = limits if limits is not None else {"model-a": 20, "model-b": 10}
        self.clock = clock or FakeClock()
        self.bugs = bugs or set()
        self.generation_delay = generation_delay
        self.generated = 0
        self.requests: list[tuple[str, str]] = []

    # ── 帳號 ───────────────────────────────────────────────
    def account(self, key: str) -> FakeAccount:
        return self.keys[key]

    def used_points(self, account: FakeAccount) -> int:
        now = self.clock.now()
        account.used = [(t, c) for t, c in account.used if now - t < WINDOW]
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
        try:
            payload = json.loads(request.content)
        except ValueError:
            if "charge_on_400" in self.bugs and account.points is not None:
                account.used.append((self.clock.now(), 1000))
            return self.error(400, "invalid_json")
        model = payload.get("model") if isinstance(payload, dict) else None
        if not isinstance(model, str):
            if "charge_on_400" in self.bugs and account.points is not None:
                account.used.append((self.clock.now(), 1000))
            return self.error(400, "missing_model")
        limit = self.limits.get(model, 20)
        if not account.admin:
            if limit == 0:
                return self.error(403, "model_not_allowed")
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
                    return httpx.Response(
                        429,
                        headers={
                            "Retry-After": "30"
                            if "bad_retry_after" in self.bugs
                            else "60"
                        },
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
                return httpx.Response(
                    429, json={"detail": {"scope": "account", "limit": 0}}
                )
        cap = account.max_in_progress
        if (
            "no_in_progress_limit" not in self.bugs
            and not account.admin
            and cap is not None
        ):
            if account.in_progress >= cap:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "1"},
                    json={"detail": {"scope": "in_progress", "limit": cap}},
                )
        account.in_progress += 1
        self.generated += 1
        try:
            if self.generation_delay:
                await asyncio.sleep(self.generation_delay)
            if payload.get("stream"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=b'data: {"choices":[{"delta":{"content":"OK"}}]}\n\ndata: [DONE]\n\n',
                )
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {"message": {"content": "OK"}, "finish_reason": "stop"}
                    ],
                    "usage": {
                        "prompt_tokens": 3,
                        "completion_tokens": 1,
                        "total_tokens": 4,
                    },
                },
            )
        finally:
            if "leak_in_progress" not in self.bugs:
                account.in_progress -= 1

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)
