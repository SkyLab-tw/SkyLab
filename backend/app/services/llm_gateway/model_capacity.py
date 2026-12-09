"""模型容量對照表：公開 alias → 每分鐘能處理的請求數（LiteLLM ``litellm.rpm``）。

容量是 ``vllm-service/models.json`` 的 ``litellm.rpm``（用 benchmark 測定），由
LiteLLM 的 ``/model/info`` 回傳在 ``litellm_params.rpm``。後端在背景每 60 秒
用受限的 runtime key 讀一次，不在請求路徑上；公平排隊依這裡的值放行。

- 從沒讀到過、或某個模型沒設 rpm：容量用 ``AI_API_FALLBACK_MODEL_RPM``（預設 30）。
- 暫時讀不到但之前讀到過：沿用最後一次成功讀到的值。
- 同一 alias 有多個 deployment 時，LiteLLM 分別限制每個 deployment，所以加總；
  其中任何一個沒設 rpm 就當成沒設。

處理席位（同時處理數）用同樣的方式讀 ``litellm_params.max_parallel_requests``：
本機模型由產生器填入 vLLM 的 ``max_num_seqs``。讀不到時用 ``FALLBACK_SEATS``。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from app.features.ai.config import settings as ai_api_settings

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 60.0
REQUEST_TIMEOUT_SECONDS = 5.0
# 讀不到 max_parallel_requests 時的處理席位；比 vLLM 預設的 max_num_seqs（64）保守
FALLBACK_SEATS = 16


def parse_model_info(payload: Any) -> dict[str, int | None]:
    """把 ``/model/info`` 的回應整理成 ``{alias: rpm}``；沒設 rpm 的 alias 為 None。"""
    return _per_alias(payload, "rpm")


def parse_model_seats(payload: Any) -> dict[str, int | None]:
    """``{alias: max_parallel_requests}``；沒設的 alias 為 None。"""
    return _per_alias(payload, "max_parallel_requests")


def _per_alias(payload: Any, key: str) -> dict[str, int | None]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError("model/info response has no data list")
    capacities: dict[str, int | None] = {}
    for entry in data:
        if not isinstance(entry, dict):
            continue
        alias = entry.get("model_name")
        if not isinstance(alias, str) or not alias.strip():
            continue
        params = entry.get("litellm_params")
        value = params.get(key) if isinstance(params, dict) else None
        valid = isinstance(value, int) and not isinstance(value, bool) and value > 0
        if alias not in capacities:
            capacities[alias] = value if valid else None
        elif capacities[alias] is not None:
            capacities[alias] = capacities[alias] + value if valid else None  # type: ignore[operator]
    return capacities


class ModelCapacityTable:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.clock = clock
        self.transport = transport
        self.capacities: dict[str, int | None] = {}
        self.seats: dict[str, int | None] = {}
        self.loaded = False
        self.next_refresh = 0.0
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def fallback_rpm(self) -> int:
        return max(1, int(ai_api_settings.ai_api_fallback_model_rpm))

    def capacity_for(self, alias: str | None) -> int:
        """模型容量；讀不到時用預設值。"""
        if alias is None:
            return self.fallback_rpm
        rpm = self.capacities.get(alias)
        return rpm if rpm is not None else self.fallback_rpm

    def seats_for(self, alias: str | None) -> int:
        """處理席位（同時處理數上限）；讀不到時用 FALLBACK_SEATS。"""
        seats = self.seats.get(alias) if alias is not None else None
        return seats if seats is not None else FALLBACK_SEATS

    def models(self) -> dict[str, int | None]:
        """LiteLLM 目前提供的模型與容量（沒設 rpm 為 None）；從沒讀到過時為空。"""
        return dict(self.capacities)

    async def refresh(self) -> None:
        self.next_refresh = self.clock() + REFRESH_SECONDS
        api_key = (ai_api_settings.litellm_runtime_api_key or "").strip()
        if not api_key:
            return
        base_url = ai_api_settings.litellm_runtime_base_url.strip().rstrip("/")
        try:
            async with httpx.AsyncClient(
                timeout=REQUEST_TIMEOUT_SECONDS, transport=self.transport
            ) as client:
                response = await client.get(
                    f"{base_url}/model/info",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
            response.raise_for_status()
            payload = response.json()
            capacities = parse_model_info(payload)
            seats = parse_model_seats(payload)
        except (httpx.HTTPError, ValueError, RecursionError):
            logger.warning(
                "Reading model capacity from LiteLLM /model/info failed; %s",
                "keeping the last value" if self.loaded else "using the fallback",
                exc_info=True,
            )
            return
        self.capacities = capacities
        self.seats = seats
        self.loaded = True

    async def refresh_if_due(self) -> None:
        if self.clock() >= self.next_refresh:
            await self.refresh()

    async def _run(self) -> None:
        while True:
            try:
                await self.refresh_if_due()
            except Exception:
                logger.exception("Model capacity refresh failed")
            await asyncio.sleep(max(1.0, self.next_refresh - self.clock()))

    def ensure_started(self) -> None:
        """在目前的事件迴圈啟動背景更新（換迴圈時重建）；沒有迴圈時不做事。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._loop is loop and self._task is not None and not self._task.done():
            return
        self._loop = loop
        self._task = loop.create_task(self._run())

    async def close(self) -> None:
        task, self._task = self._task, None
        self._loop = None
        if task is not None and task.get_loop() is asyncio.get_running_loop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


model_capacity = ModelCapacityTable()
