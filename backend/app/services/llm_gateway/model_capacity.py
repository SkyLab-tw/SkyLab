"""模型容量對照表：公開 alias → 每分鐘能處理的請求數（LiteLLM ``litellm.rpm``）。

容量是 ``vllm-service/models.json`` 的 ``litellm.rpm``（用 benchmark 測定），由
LiteLLM 的 ``/model/info`` 回傳在 ``litellm_params.rpm``。後端在背景每 60 秒
用受限的 runtime key 讀一次，不在請求路徑上；公平排隊依這裡的值放行。

- ``litellm.rpm: false`` 的模型：產生器在 ``model_info`` 加 ``campus_unlimited: true``，
  這裡只認這個標記，容量與席位都是 ``None``（不限）。
- 從沒讀到過、模型沒設 rpm 或值不合法（且沒有標記）：容量用 ``FALLBACK_RPM``。
  LiteLLM 不設 rpm 就不限速，Campus 則另外套預設值，不會因缺值而變成不限。
- 暫時讀不到但之前讀到過：沿用最後一次成功讀到的值。
- 同一 alias 有多個 deployment 時，LiteLLM 分別限制每個 deployment，所以加總；
  其中任何一個不限就整個不限，否則任何一個沒設就當成沒設。
- 模型改名的過渡期，新舊名稱在 LiteLLM 是兩個 alias，背後是同一個模型。產生器在
  舊名稱的 ``model_info`` 寫上 ``campus_canonical_alias``（正式名稱），這裡據此把舊名稱
  換成正式名稱：兩者共用同一份容量、席位與佇列，不會各算各的而超過實際容量。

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
# 讀不到時的後備值；必須與 vllm-service/tools/generate_litellm_config.py 的
# DEFAULT_RPM、DEFAULT_REMOTE_PARALLEL 一致（產生器是唯一可調的來源）。
FALLBACK_RPM = 20
FALLBACK_SEATS = 16
UNLIMITED_MARKER = "campus_unlimited"
CANONICAL_MARKER = "campus_canonical_alias"


def parse_model_aliases(payload: Any) -> list[str]:
    """``/model/info`` 裡的所有 alias（依出現順序、不重複）。"""
    aliases: list[str] = []
    for alias, _entry in _entries(payload):
        if alias not in aliases:
            aliases.append(alias)
    return aliases


def parse_model_info(payload: Any) -> dict[str, int | None]:
    """``{alias: rpm}``；``None`` 為不限，缺值或不合法的 alias 不放進表。"""
    return _per_alias(payload, "rpm")


def parse_model_seats(payload: Any) -> dict[str, int | None]:
    """``{alias: max_parallel_requests}``；規則同 :func:`parse_model_info`。"""
    return _per_alias(payload, "max_parallel_requests")


def parse_canonical_aliases(payload: Any) -> dict[str, str]:
    """``{舊名稱: 正式名稱}``（改名過渡期的 alias）。

    正式名稱不在回應裡，或它本身又是別人的舊名稱時不收：沒有可以共用的容量，
    舊名稱維持獨立計算。同一個舊名稱標到不同的正式名稱時也不收。
    """
    targets: dict[str, set[str | None]] = {}
    for alias, entry in _entries(payload):
        info = entry.get("model_info")
        marker = info.get(CANONICAL_MARKER) if isinstance(info, dict) else None
        valid = isinstance(marker, str) and marker and marker != alias
        targets.setdefault(alias, set()).add(marker if valid else None)
    canonical = {alias for alias, names in targets.items() if names == {None}}
    result: dict[str, str] = {}
    for alias, names in targets.items():
        target = next(iter(names)) if len(names) == 1 else None
        if target is not None and target in canonical:
            result[alias] = target
    return result


def _entries(payload: Any) -> list[tuple[str, dict[str, Any]]]:
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        raise ValueError("model/info response has no data list")
    entries: list[tuple[str, dict[str, Any]]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        alias = entry.get("model_name")
        if isinstance(alias, str) and alias.strip():
            entries.append((alias, entry))
    return entries


def _per_alias(payload: Any, key: str) -> dict[str, int | None]:
    unlimited: set[str] = set()
    missing: set[str] = set()
    totals: dict[str, int] = {}
    for alias, entry in _entries(payload):
        info = entry.get("model_info")
        if isinstance(info, dict) and info.get(UNLIMITED_MARKER) is True:
            unlimited.add(alias)
            continue
        params = entry.get("litellm_params")
        value = params.get(key) if isinstance(params, dict) else None
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            totals[alias] = totals.get(alias, 0) + value
        else:
            missing.add(alias)
    result: dict[str, int | None] = {
        alias: total for alias, total in totals.items() if alias not in missing
    }
    result.update(dict.fromkeys(unlimited))
    return result


class ModelCapacityTable:
    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.clock = clock
        self.transport = transport
        self.aliases: list[str] = []
        self.capacities: dict[str, int | None] = {}
        self.seats: dict[str, int | None] = {}
        self.canonical: dict[str, str] = {}
        self.loaded = False
        self.next_refresh = 0.0
        self._task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def canonical_alias(self, alias: str) -> str:
        """改名過渡期的舊名稱換成正式名稱，其他名稱原樣回傳。"""
        return self.canonical.get(alias, alias)

    def capacity_for(self, alias: str | None) -> int | None:
        """模型容量；``None`` 為不限，讀不到時用 FALLBACK_RPM。"""
        alias = None if alias is None else self.canonical_alias(alias)
        if alias is None or alias not in self.capacities:
            return FALLBACK_RPM
        return self.capacities[alias]

    def seats_for(self, alias: str | None) -> int | None:
        """處理席位（同時處理數上限）；``None`` 為不限，讀不到時用 FALLBACK_SEATS。"""
        alias = None if alias is None else self.canonical_alias(alias)
        if alias is None or alias not in self.seats:
            return FALLBACK_SEATS
        return self.seats[alias]

    def models(self) -> dict[str, int | None]:
        """LiteLLM 目前提供的模型與生效容量（不限為 None）；從沒讀到過時為空。"""
        return {alias: self.capacity_for(alias) for alias in self.aliases}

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
            aliases = parse_model_aliases(payload)
            capacities = parse_model_info(payload)
            seats = parse_model_seats(payload)
            canonical = parse_canonical_aliases(payload)
        except (httpx.HTTPError, ValueError, RecursionError):
            logger.warning(
                "Reading model capacity from LiteLLM /model/info failed; %s",
                "keeping the last value" if self.loaded else "using the fallback",
                exc_info=True,
            )
            return
        self.aliases = aliases
        self.capacities = capacities
        self.seats = seats
        self.canonical = canonical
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
