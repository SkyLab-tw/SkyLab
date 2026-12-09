"""健檢離線測試共用：載入套件、建立連到假代理的 HealthContext。"""

from __future__ import annotations

import httpx
from ai_api_live.checks import HealthContext
from ai_api_live.core import Credential
from ai_api_live.settings import HealthOptions
from fake_ai_api import FakeAccount, FakeClock, FakeProxy

PROXY_URL = "https://campus.example/api/v1/ai-proxy"


def make_proxy(
    n: int = 5,
    *,
    points: int | None = 20,
    max_in_progress: int | None = 3,
    **kwargs,
) -> FakeProxy:
    """n 把 key，各屬於不同的一般帳號。"""
    keys = {
        f"ccai_key{i}": FakeAccount(points=points, max_in_progress=max_in_progress)
        for i in range(1, n + 1)
    }
    return FakeProxy(keys=keys, **kwargs)


def make_ctx(proxy: FakeProxy, **option_overrides) -> HealthContext:
    credentials = tuple(
        Credential(index, key) for index, key in enumerate(proxy.keys, start=1)
    )
    client = httpx.AsyncClient(transport=proxy.transport(), timeout=5.0)
    return HealthContext(
        client=client,
        proxy_url=PROXY_URL,
        credentials=credentials,
        options=HealthOptions(**option_overrides),
        secrets=tuple(proxy.keys),
        sleep=proxy.clock.sleep,
        clock=proxy.clock.now,
    )


__all__ = [
    "FakeAccount",
    "FakeClock",
    "FakeProxy",
    "HealthContext",
    "make_ctx",
    "make_proxy",
]
