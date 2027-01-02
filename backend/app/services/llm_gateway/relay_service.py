"""AI API relay 的資料面：把已驗證的請求轉給 LiteLLM、串流回傳並記錄用量。

路由（``app/api/routes/ai_proxy.py``）只負責金鑰驗證、限流與請求 body 檢查，
之後的上游 URL／標頭組裝、httpx 呼叫、SSE 用量解析與用量入帳都在這裡。
上游只開放一小組 data-plane 端點，不是通往 LiteLLM 管理或健康檢查 API 的
通用代理。
"""

from __future__ import annotations

import asyncio
import bisect
import codecs
import functools
import json
import logging
import math
import random
import re
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Generic, TypeVar

import anyio
import httpx
from fastapi import Request, status
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlmodel import Session
from starlette.requests import ClientDisconnect

from app.core import metrics
from app.core.db import engine
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import AppError
from app.features.ai.config import settings as ai_api_settings
from app.services.llm_gateway import ai_gateway_service
from app.services.llm_gateway.model_capacity import model_capacity
from app.services.llm_gateway.usage_batch import (
    close_rejection_buffer,
    get_rejection_buffer,
    start_rejection_buffer,
)
from app.services.llm_gateway.usage_writer import (
    close_usage_writer,
    start_usage_writer,
    write_usage,
)
from app.services.monitoring import ai_metrics
from app.services.resource import quota_service
from app.services.resource.quota_policy import resolve_ai_model_limit

logger = logging.getLogger(__name__)

GENERATION_ENDPOINTS = {
    "chat/completions": "chat_completion",
    "completions": "completion",
    "responses": "response",
    "embeddings": "embedding",
    "decisions": "decision",
}
_REQUEST_HEADER_ALLOWLIST = (
    "accept",
    "openai-beta",
    "openai-organization",
    "openai-project",
    "x-request-id",
)
_RESPONSE_HEADER_ALLOWLIST = (
    "content-type",
    "openai-processing-ms",
    "retry-after",
    "x-request-id",
)
# 串流回應要逐段送到使用者手上。X-Accel-Buffering 讓沿路的 nginx（主系統、
# 部署端自己多接的一層）只對這個回應關掉 proxy_buffering，不受各層緩衝設定
# 影響；其他 API 照常緩衝。no-cache 避免中間代理快取串流。
_STREAM_RESPONSE_HEADERS = {
    "cache-control": "no-cache",
    "x-accel-buffering": "no",
}

# 單一 backend process 的排隊與時限：放行依模型容量的速率與處理席位。
# 不是部署設定，避免不同環境各自漂移成無法比較的語意。
AI_PROXY_RELEASE_RATIO = 0.9
AI_PROXY_QUEUE_TIMEOUT_SECONDS = 120.0
# 佇列上限的緩衝：排最後的請求預計在時限前 10 秒輪到，容得下輪流放行時
# 後到的人插到前面；沒有緩衝時，被收下的請求會在插隊後排滿 120 秒才逾時。
# 依時限等比例（120 秒 → 10 秒），排隊時限較短的 AdmissionQueue 不會被扣到 0
AI_PROXY_QUEUE_MARGIN_SECONDS = 10.0
# 放行後跑到完成（慢速模型、長對話），只防卡死；從第一次放行起算，含重試。
AI_PROXY_GENERATION_TIMEOUT_SECONDS = 1800.0
# 429 後的 probe 送出這麼久還沒收到 429，就視為上游已恢復並解除其他請求的
# 封鎖：LiteLLM 的 pre-call 拒絕會立即回應，而非串流請求的標頭要等整段
# 生成完才送出，不能等 probe 的標頭才解除。probe 本身仍繼續生成，之後若
# 再收到 429，rate_limited 會重新進入 recovering。
AI_PROXY_PROBE_TIMEOUT_SECONDS = 5.0
# 排隊 + 生成 + 5 秒回傳錯誤的餘裕。比 nginx 的 ai-proxy 時限（250 秒）長：
# nginx 看的是兩次收到資料的間隔，放行後由下面的保活每 15 秒送一次資料。
AI_PROXY_REQUEST_TIMEOUT_SECONDS = 1925.0
# 放行後 30 秒內有回應就照舊回；超過就先回 200 再保活（stream 送 SSE 註解，
# non-stream 送 JSON 允許的前導換行），每 15 秒一次，讓沿路的閒置計時歸零。
AI_PROXY_KEEPALIVE_AFTER_SECONDS = 30.0
AI_PROXY_KEEPALIVE_INTERVAL_SECONDS = 15.0
# 串流期限到達時，generator 先送出錯誤事件再結束；外層回應的期限要比
# generator 晚這麼久，否則兩邊同時到期，錯誤事件送不出去。寬限只夠
# 送出一個錯誤事件與收尾，送出卡住時外層仍要在期限附近取消。
AI_PROXY_STREAM_DELIVERY_GRACE_SECONDS = 0.5
SSE_KEEPALIVE = b": keep-alive\n\n"
JSON_KEEPALIVE = b"\n"
# 上游 non-stream 在生成完之前不送任何 byte，讀取間隔要涵蓋整段生成；
# 真正的上限是上面的生成時限。放行後不應在連線池等，等到就快速失敗。
AI_PROXY_UPSTREAM_TIMEOUT = httpx.Timeout(
    connect=10.0,
    read=AI_PROXY_GENERATION_TIMEOUT_SECONDS + 30.0,
    write=30.0,
    pool=5.0,
)
# 整體同時進行（排隊＋處理中，所有使用者合計）：100 人 × 每人 3 個
AI_PROXY_MAX_IN_PROGRESS = 300
# 所有模型合計的處理中上限：放行後不能再在連線池排隊，所以不超過上游連線數
AI_PROXY_MAX_PROCESSING = 256
# 再多 1 條給模型目錄查詢（single-flight），不跟處理中的請求搶連線
AI_PROXY_UPSTREAM_MAX_CONNECTIONS = AI_PROXY_MAX_PROCESSING + 1
# relay 端等待入帳的 task 上限；滿了丟棄並記指標，不阻擋回應
AI_PROXY_MAX_USAGE_TASKS = 40
AI_PROXY_MAX_ATTEMPTS = 8
# 沒有佇列可估算時（關機、模型目錄逾時）的建議重試秒數
AI_PROXY_RETRY_AFTER_SECONDS = 5
# 入口中介層放進 ASGI scope 的 callback：請求進入佇列後歸還排隊前的入口名額
AI_INGRESS_RELEASE_KEY = "campus.ai_ingress_release"
# 沒送到上游就結束的請求（排隊被拒、排隊中斷線）：用量紀錄改走批次寫入
AI_QUEUE_REJECTION_CODES = frozenset(
    {
        "queue_timeout",
        "queue_full",
        "queue_displaced",
        "queue_overloaded",
        "queue_cancelled",
    }
)


class InProgressLimitExceeded(Exception):
    def __init__(self, limit: int, current: int) -> None:
        super().__init__(limit, current)
        self.limit = limit
        self.current = current


class InProgressCounter:
    """每個帳號同時在排隊或處理中的生成請求數（程序內；後端只有一個程序）。

    收下請求時 acquire，請求結束（含串流送完、斷線、被拒）時 release；
    跨所有模型與金鑰合計。limit 為 None（管理員）只計數、不限制。
    """

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}

    def count(self, key: str) -> int:
        return self._counts.get(key, 0)

    def acquire(self, key: str, limit: int | None) -> Callable[[], None]:
        current = self._counts.get(key, 0)
        if limit is not None and current >= limit:
            raise InProgressLimitExceeded(limit, current)
        self._counts[key] = current + 1
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            remaining = self._counts.get(key, 0) - 1
            if remaining > 0:
                self._counts[key] = remaining
            else:
                self._counts.pop(key, None)

        return release


in_progress = InProgressCounter()


class AdmissionRejected(Exception):
    def __init__(self, reason: str, retry_after: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        # 依佇列長度估算的建議重試秒數；None 時由呼叫端用預設值
        self.retry_after = retry_after


@dataclass(eq=False)
class AdmissionTicket:
    model: str | None
    sequence: int
    deadline: float
    wait_remaining: float
    # 帳號；None 時不參與使用者之間的輪流（每張票各自一份）
    user: str | None = None
    # 串流請求的標頭很快回來，recovering 時優先放串流請求當 probe。
    stream: bool = False
    waited_seconds: float = 0.0
    # 公平排隊的輪次：越小越先放行，同輪依 sequence
    tag: int = 0


@dataclass(eq=False)
class _Waiter:
    ticket: AdmissionTicket
    future: asyncio.Future[AdmissionLease]

    @property
    def order(self) -> tuple[int, int]:
        return (self.ticket.tag, self.ticket.sequence)

    @property
    def owner(self) -> object:
        return self.ticket.user if self.ticket.user is not None else self.ticket


@dataclass
class ModelAdmission:
    active: int = 0
    next_release_at: float = float("-inf")
    # 最近一次放行的輪次
    virtual: int = 0
    waiters: list[_Waiter] = field(default_factory=list)
    # 各使用者最後一個請求（排隊中或已放行）的輪次；落後目前輪次的就不用記
    user_tags: dict[str, int] = field(default_factory=dict)
    cooldown_until: float = 0.0
    epoch: int = 0
    failures: int = 0
    recovering: bool = False
    probe: AdmissionLease | None = None


class AdmissionLease:
    def __init__(
        self, queue: AdmissionQueue, ticket: AdmissionTicket, epoch: int, *, probe: bool
    ) -> None:
        self._queue = queue
        self.ticket = ticket
        self.epoch = epoch
        self.probe = probe
        # probe 送出後超過此時間仍未收到 429 就視為恢復（見 AI_PROXY_PROBE_TIMEOUT_SECONDS）。
        self.probe_deadline: float | None = None
        self._released = False
        self.owner = asyncio.current_task()

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._queue.release(self)


def _default_capacity(model: str | None) -> int | None:
    return model_capacity.capacity_for(model)


def _default_seats(model: str | None) -> int | None:
    return model_capacity.seats_for(model)


class AdmissionQueue:
    """Process-local fair scheduling（每個模型一個佇列，依模型容量的速率放行）。

    - 每個模型每隔 ``60 / (容量 × 0.9)`` 秒放行一個，而且處理中的請求數不超過
      該模型的處理席位（vLLM ``max_num_seqs``）；所有模型合計不超過
      ``AI_PROXY_MAX_PROCESSING``。生成可長達 30 分鐘，只限速率會讓處理中的請求
      無限累積，在 vLLM 內部排隊、拖慢所有人。席位不分長短請求，滿了就照輪次等。
    - 同一模型內依使用者輪流（輪次 tag）：每個人的第一個請求都排在任何人的第二個
      之前；同一使用者依送出順序。剛加入的人從目前輪次開始，不會排到已在等的人後面。
    - 每個模型最多排 ``容量 × 0.9 × 排隊時限 × 110/120 / 60`` 個（留 10 秒緩衝）；滿了時，若新請求的使用者
      排得比排最多的人少，就踢掉那個人最新的一個讓位，否則拒絕新請求。
    - LiteLLM 回 429（防線被觸發）時暫停該模型，之後先放一個 probe 確認恢復。
    - 不限速模型（容量為 None，``litellm.rpm: false``）：不看放行間隔、處理席位與
      模型排隊上限，只受全域處理中上限與 cooldown／probe 限制。
    """

    def __init__(
        self,
        *,
        wait_timeout_seconds: float = AI_PROXY_QUEUE_TIMEOUT_SECONDS,
        max_in_progress: int = AI_PROXY_MAX_IN_PROGRESS,
        capacity: Callable[[str | None], int | None] = _default_capacity,
        seats: Callable[[str | None], int | None] = _default_seats,
        max_processing: int = AI_PROXY_MAX_PROCESSING,
        clock: Callable[[], float] = time.monotonic,
        call_later: Callable[[float, Callable[[], None]], Any] | None = None,
    ) -> None:
        self.wait_timeout_seconds = wait_timeout_seconds
        self.max_in_progress = max_in_progress
        self.capacity = capacity
        self.seats = seats
        self.max_processing = max_processing
        self.clock = clock
        self._call_later = call_later
        self._models: dict[str | None, ModelAdmission] = {}
        self._leases: set[AdmissionLease] = set()
        # 從收下到結束（排隊＋處理中）的請求；整體上限 max_in_progress
        self._retained: set[AdmissionTicket] = set()
        self.requests: set[asyncio.Task[Any]] = set()
        self._sequence = 0
        self._timer: Any = None
        self.closed = False
        # 上一次寫過的 per-model gauge label；這一輪消失的要歸零，否則停在舊值
        self._model_metric_labels: set[str] = set()
        self._update_metrics()

    @property
    def active(self) -> int:
        return len(self._leases)

    @property
    def waiting(self) -> int:
        return sum(len(state.waiters) for state in self._models.values())

    @property
    def full(self) -> bool:
        return len(self._retained) >= self.max_in_progress

    def release_interval(self, model: str | None) -> float:
        capacity = self.capacity(model)
        if capacity is None:
            return 0.0
        return 60.0 / (max(1, capacity) * AI_PROXY_RELEASE_RATIO)

    def queue_limit(self, model: str | None) -> int:
        capacity = self.capacity(model)
        if capacity is None:
            return self.max_in_progress
        per_minute = max(1, capacity) * AI_PROXY_RELEASE_RATIO
        budget = self.wait_timeout_seconds * (
            1 - AI_PROXY_QUEUE_MARGIN_SECONDS / AI_PROXY_QUEUE_TIMEOUT_SECONDS
        )
        return max(1, math.floor(per_minute * budget / 60.0 + 1e-9))

    def retry_after(self, model: str | None, position: int) -> int:
        """排在第 position 個大約要等幾秒（1 至排隊時限）。"""
        estimate = math.ceil(position * self.release_interval(model))
        return max(1, min(math.ceil(self.wait_timeout_seconds), estimate))

    def _schedule(self, delay: float, callback: Callable[[], None]) -> Any:
        if self._call_later is not None:
            return self._call_later(delay, callback)
        return asyncio.get_running_loop().call_later(delay, callback)

    def discard(self, ticket: AdmissionTicket) -> None:
        if ticket in self._retained:
            self._retained.discard(ticket)
            self._update_metrics()

    def _overloaded_retry_after(self) -> int:
        # 不限速模型沒有放行速率可估，分子與分母都不列入
        limited_waiting = 0
        rates: list[float] = []
        for model, state in self._models.items():
            if not state.waiters:
                continue
            interval = self.release_interval(model)
            if interval <= 0:
                continue
            limited_waiting += len(state.waiters)
            rates.append(60.0 / interval)
        if not rates:
            return 1
        estimate = math.ceil(limited_waiting * 60.0 / sum(rates))
        return max(1, min(math.ceil(self.wait_timeout_seconds), estimate))

    def reserve(self, ticket: AdmissionTicket) -> None:
        if self.closed:
            raise AdmissionRejected("shutdown")
        if ticket in self._retained:
            return
        if self.full:
            ai_metrics.record_proxy_admission_rejection("overloaded")
            raise AdmissionRejected("overloaded", self._overloaded_retry_after())
        self._retained.add(ticket)
        self._update_metrics()

    def ticket(
        self,
        model: str | None = None,
        *,
        deadline: float | None = None,
        user: str | None = None,
        stream: bool = False,
    ) -> AdmissionTicket:
        self._sequence += 1
        return AdmissionTicket(
            model,
            self._sequence,
            deadline if deadline is not None else float("inf"),
            self.wait_timeout_seconds,
            user,
            stream,
        )

    async def acquire(self, ticket: AdmissionTicket | None = None) -> AdmissionLease:
        ticket = ticket or self.ticket()
        if self.closed:
            raise AdmissionRejected("shutdown")
        started = self.clock()
        if started >= ticket.deadline:
            raise AdmissionRejected("request_timeout")
        if ticket.wait_remaining <= 0:
            ai_metrics.record_proxy_admission_rejection("timeout")
            raise AdmissionRejected("timeout", self.retry_after(ticket.model, 1))
        state = self._models.setdefault(ticket.model, ModelAdmission())
        if ticket.tag > 0:
            # 已放行過的票（例如上游 429 後以同一張票重排）沿用原輪次，
            # 不因使用者之後送出的請求而被算成下一輪。
            ticket.tag = max(state.virtual, ticket.tag)
        else:
            last = state.user_tags.get(ticket.user, 0) if ticket.user is not None else 0
            ticket.tag = max(state.virtual, last + 1)
        self._expire_probe(state, started)
        if not state.waiters and self._eligible(ticket.model, state, started):
            self._remember(state, ticket)
            return self._grant(ticket, state, started)
        if len(state.waiters) >= self.queue_limit(ticket.model):
            self._make_room(ticket, state)
        waiter = _Waiter(ticket, asyncio.get_running_loop().create_future())
        self._remember(state, ticket)
        bisect.insort(state.waiters, waiter, key=lambda item: item.order)
        self._retained.add(ticket)
        self._update_metrics()
        timeout = min(ticket.wait_remaining, ticket.deadline - started)
        reason = (
            "request_timeout"
            if ticket.deadline - started <= ticket.wait_remaining
            else "timeout"
        )
        handle = self._schedule(timeout, lambda: self._expire(waiter, reason))
        self.dispatch()
        try:
            lease = await waiter.future
            lease.owner = asyncio.current_task()
            return lease
        except BaseException as exc:
            future = waiter.future
            if future.done() and not future.cancelled() and future.exception() is None:
                future.result().release()
            elif (
                ticket.user is not None
                and state.user_tags.get(ticket.user) == ticket.tag
            ):
                # 沒被放行就離開（取消、逾時、被讓位）：退回這一輪，下一個請求沿用
                state.user_tags[ticket.user] = ticket.tag - 1
            self._retained.discard(ticket)
            if isinstance(exc, asyncio.CancelledError):
                ai_metrics.record_proxy_admission_rejection("cancelled")
            raise
        finally:
            handle.cancel()
            with suppress(ValueError):
                state.waiters.remove(waiter)
            elapsed = max(0.0, self.clock() - started)
            ticket.wait_remaining -= elapsed
            ticket.waited_seconds += elapsed
            self.dispatch()

    def _make_room(self, ticket: AdmissionTicket, state: ModelAdmission) -> None:
        """佇列已滿：從排最多的人身上讓位，或拒絕新請求。"""
        counts: dict[object, int] = {}
        newest: dict[object, _Waiter] = {}
        for waiter in state.waiters:
            counts[waiter.owner] = counts.get(waiter.owner, 0) + 1
            current = newest.get(waiter.owner)
            if current is None or waiter.ticket.sequence > current.ticket.sequence:
                newest[waiter.owner] = waiter
        mine = counts.get(ticket.user if ticket.user is not None else ticket, 0)
        victim_owner = max(
            counts, key=lambda owner: (counts[owner], newest[owner].ticket.sequence)
        )
        retry_after = self.retry_after(ticket.model, len(state.waiters))
        if mine >= counts[victim_owner]:
            ai_metrics.record_proxy_admission_rejection("queue_full")
            raise AdmissionRejected("queue_full", retry_after)
        victim = newest[victim_owner]
        state.waiters.remove(victim)
        if victim.ticket.user is not None:
            # 被踢掉的是這個人最新的一個：他下一個請求沿用這一輪
            state.user_tags[victim.ticket.user] = victim.ticket.tag - 1
        if not victim.future.done():
            ai_metrics.record_proxy_admission_rejection("displaced")
            victim.future.set_exception(AdmissionRejected("displaced", retry_after))

    @staticmethod
    def _remember(state: ModelAdmission, ticket: AdmissionTicket) -> None:
        if ticket.user is not None:
            # 重排的舊輪次不把使用者的最新輪次往回寫小，否則之後的新請求
            # 會誤以為這一輪還沒用過。
            state.user_tags[ticket.user] = max(
                state.user_tags.get(ticket.user, 0), ticket.tag
            )

    def _eligible(self, model: str | None, state: ModelAdmission, now: float) -> bool:
        # 席位滿時不排計時器：處理中的請求結束 release() 時會再 dispatch
        seats = self.seats(model)
        return (
            not self.closed
            and now >= state.next_release_at
            and now >= state.cooldown_until
            and (not state.recovering or state.probe is None)
            and (seats is None or state.active < max(1, seats))
            and self.active < self.max_processing
        )

    def _grant(
        self, ticket: AdmissionTicket, state: ModelAdmission, now: float
    ) -> AdmissionLease:
        lease = AdmissionLease(self, ticket, state.epoch, probe=state.recovering)
        self._leases.add(lease)
        self._retained.add(ticket)
        state.active += 1
        if ticket.tag > state.virtual:
            state.virtual = ticket.tag
            state.user_tags = {
                user: tag for user, tag in state.user_tags.items() if tag >= ticket.tag
            }
        # 從實際放行時間起算，相鄰兩次放行至少隔一個間隔
        state.next_release_at = now + self.release_interval(ticket.model)
        if lease.probe:
            state.probe = lease
            lease.probe_deadline = now + AI_PROXY_PROBE_TIMEOUT_SECONDS
        self._update_metrics()
        return lease

    def _expire_probe(self, state: ModelAdmission, now: float) -> None:
        """probe 送出一段時間仍未收到 429，視為上游已恢復並解除封鎖。

        probe 本身的 lease 仍在處理中（非串流請求的標頭要等生成完才到），
        只解除「其他請求要等 probe」的限制；probe 之後若收到 429，
        ``rate_limited`` 仍會重新進入 recovering。
        """
        probe = state.probe
        if (
            probe is not None
            and probe.probe_deadline is not None
            and now >= probe.probe_deadline
        ):
            state.probe = None
            state.recovering = False
            state.failures = 0
            ai_metrics.record_proxy_event(
                probe.ticket.model or "other", "probe_timeout"
            )

    def _pop_next_waiter(self, state: ModelAdmission) -> _Waiter:
        """recovering 時優先放第一個串流請求當 probe，標頭回來得快；否則照排隊順序。"""
        if state.recovering and state.probe is None:
            for index, waiter in enumerate(state.waiters):
                if waiter.ticket.stream:
                    return state.waiters.pop(index)
        return state.waiters.pop(0)

    def release(self, lease: AdmissionLease) -> None:
        if lease not in self._leases:
            return
        self._leases.remove(lease)
        self._retained.discard(lease.ticket)
        state = self._models[lease.ticket.model]
        state.active -= 1
        if state.probe is lease:
            state.probe = None
            ai_metrics.record_proxy_event(
                lease.ticket.model or "other", "probe_abandoned"
            )
        self.dispatch()

    def accepted(self, lease: AdmissionLease) -> None:
        state = self._models[lease.ticket.model]
        # 舊 success 不能清除新的 cooldown，也不能替當前 probe 解鎖。
        if state.probe is lease and lease.epoch == state.epoch:
            state.probe = None
            state.recovering = False
            state.failures = 0
            ai_metrics.record_proxy_event(
                lease.ticket.model or "other", "probe_success"
            )
            self.dispatch()

    def rate_limited(self, lease: AdmissionLease, retry_after: str | None) -> float:
        state = self._models[lease.ticket.model]
        state.failures += 1
        delay = retry_after_seconds(retry_after)
        if delay is None:
            delay = min(30.0, 5.0 * 2 ** min(state.failures - 1, 3))
            delay = min(30.0, delay * random.uniform(1.0, 1.2))
        state.epoch += 1
        state.cooldown_until = max(state.cooldown_until, self.clock() + delay)
        state.recovering = True
        if state.probe is lease:
            state.probe = None
            ai_metrics.record_proxy_event(
                lease.ticket.model or "other", "probe_failure"
            )
        ai_metrics.observe_proxy_cooldown(lease.ticket.model or "other", delay)
        # 先更新 cooldown 再釋放，避免放出同模型 waiter。
        # 不在這裡 dispatch；呼叫端緊接著以原 sequence acquire，才一起遞補。
        lease._released = True
        self._leases.remove(lease)
        state.active -= 1
        self._update_metrics()
        asyncio.get_running_loop().call_soon(self.dispatch)
        return delay

    def dispatch(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        now = self.clock()
        wake: float | None = None
        for model, state in list(self._models.items()):
            state.waiters = [w for w in state.waiters if not w.future.done()]
            self._expire_probe(state, now)
            # 有限模型放行一個後間隔未到就停；不限速模型間隔為 0，一次放到席位或全域滿
            while state.waiters and self._eligible(model, state, now):
                waiter = self._pop_next_waiter(state)
                waiter.future.set_result(self._grant(waiter.ticket, state, now))
            if state.waiters and not self.closed:
                due = max(state.next_release_at, state.cooldown_until)
                if due > now and (not state.recovering or state.probe is None):
                    wake = due if wake is None else min(wake, due)
                if (
                    state.probe is not None
                    and state.probe.probe_deadline is not None
                    and state.probe.probe_deadline > now
                ):
                    # probe 逾時到期時要再跑一次 dispatch，否則沒人喚醒就一直封鎖。
                    wake = (
                        state.probe.probe_deadline
                        if wake is None
                        else min(wake, state.probe.probe_deadline)
                    )
        if wake is not None:
            self._timer = self._schedule(wake - now, self.dispatch)
        self._update_metrics()
        self._prune(now)

    def _expire(self, waiter: _Waiter, reason: str = "timeout") -> None:
        if not waiter.future.done():
            ai_metrics.record_proxy_admission_rejection("timeout")
            waiter.future.set_exception(
                AdmissionRejected(reason, self.retry_after(waiter.ticket.model, 1))
            )

    def _prune(self, now: float) -> None:
        for model, state in list(self._models.items()):
            # 放行間隔與 cooldown 還沒過的模型要留著，否則下一個請求會插隊
            if (
                not state.active
                and not state.waiters
                and not state.recovering
                and now >= state.next_release_at
                and now >= state.cooldown_until
            ):
                del self._models[model]

    def _update_metrics(self) -> None:
        # 全域 waiting：已收下、還沒放行（含查模型目錄中）；各模型只算佇列中的
        granted = {lease.ticket for lease in self._leases}
        ai_metrics.update_proxy_admission(
            active=self.active, waiting=len(self._retained - granted)
        )
        counts: dict[str, tuple[int, int]] = {}
        for model, state in self._models.items():
            label = ai_metrics.model_label(model or "other", served=False)
            active, queued = counts.get(label, (0, 0))
            counts[label] = (active + state.active, queued + len(state.waiters))
        for label in self._model_metric_labels - counts.keys():
            counts[label] = (0, 0)
        for label, (active, queued) in counts.items():
            ai_metrics.update_proxy_model_admission(
                label, active=active, waiting=queued
            )
        self._model_metric_labels = {
            label for label, value in counts.items() if value != (0, 0)
        }

    async def close(self) -> None:
        self.closed = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        for state in self._models.values():
            for waiter in state.waiters:
                if not waiter.future.done():
                    waiter.future.set_exception(AdmissionRejected("shutdown"))
            state.waiters.clear()
        owners = self.requests | {
            lease.owner for lease in self._leases if lease.owner is not None
        }
        owners.discard(asyncio.current_task())
        for task in owners:
            task.cancel()
        if owners:
            await asyncio.gather(*owners, return_exceptions=True)
        for lease in list(self._leases):
            lease.release()
        self._retained.clear()
        self._update_metrics()


def retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        seconds = float(value)
        return seconds if math.isfinite(seconds) and seconds >= 0 else None
    except ValueError:
        try:
            deadline = parsedate_to_datetime(value)
            if deadline.tzinfo is None:
                return None
            return max(0.0, deadline.timestamp() - time.time())
        except (TypeError, ValueError, OverflowError):
            return None


def recoverable_model_limit(body: bytes) -> str | None:
    """辨識 LiteLLM deployment pre-call 拒絕，不猜 provider/key 額度。"""
    try:
        error = json.loads(body).get("error", {})
        message = error.get("message", "")
    except (ValueError, AttributeError, RecursionError):
        return None
    if not isinstance(message, str):
        return None
    if re.match(
        r"(?:litellm\.RateLimitError: )?Model rate limit exceeded\. RPM limit=\d+, current usage=\d+",
        message,
    ):
        return "model_rpm"
    if re.match(
        r"(?:litellm\.RateLimitError: )?Deployment over user-defined ratelimit\. rpm limit=\d+",
        message,
    ):
        return "model_rpm"
    if re.match(
        r"(?:litellm\.RateLimitError: )?Deployment has all max_parallel_requests slots in use\.",
        message,
    ):
        return "model_parallel"
    return None


_LoopBoundT = TypeVar("_LoopBoundT")


@dataclass
class _LoopBound(Generic[_LoopBoundT]):
    """只在建立它的事件迴圈內重用的單例；換迴圈（測試、重啟）時重建。"""

    value: _LoopBoundT | None = None
    loop: asyncio.AbstractEventLoop | None = None

    def current(self) -> _LoopBoundT | None:
        if self.loop is not asyncio.get_running_loop():
            return None
        return self.value

    def bind(self, value: _LoopBoundT) -> _LoopBoundT:
        self.value = value
        self.loop = asyncio.get_running_loop()
        return value

    def clear(self) -> None:
        self.value = None
        self.loop = None


_relay_http_client: _LoopBound[httpx.AsyncClient] = _LoopBound()
_admission_queue: _LoopBound[AdmissionQueue] = _LoopBound()
_relay_stopping = False
_usage_tasks: set[asyncio.Task[None]] = set()


def start_relay_runtime() -> None:
    global _relay_stopping
    _relay_stopping = False
    start_usage_writer()
    start_rejection_buffer()
    model_capacity.ensure_started()


def _get_relay_http_client() -> httpx.AsyncClient:
    """Return the shared client for the current application event loop."""
    client = _relay_http_client.current()
    if client is None or getattr(client, "is_closed", False):
        client = _relay_http_client.bind(
            httpx.AsyncClient(
                timeout=AI_PROXY_UPSTREAM_TIMEOUT,
                limits=httpx.Limits(
                    max_connections=AI_PROXY_UPSTREAM_MAX_CONNECTIONS,
                    max_keepalive_connections=AI_PROXY_UPSTREAM_MAX_CONNECTIONS,
                ),
            )
        )
    return client


def _get_admission_queue() -> AdmissionQueue:
    queue = _admission_queue.current()
    if queue is None:
        queue = _admission_queue.bind(AdmissionQueue())
    if _relay_stopping:
        queue.closed = True
    return queue


async def close_relay_runtime() -> None:
    """Close the shared relay client and clear process-local admission state."""
    global _relay_stopping
    _relay_stopping = True
    if _admission_queue.value is not None:
        await _admission_queue.value.close()
    if _catalogue.task is not None:
        _catalogue.task.cancel()
        await asyncio.gather(_catalogue.task, return_exceptions=True)
    await model_capacity.close()
    cache = _get_models_cache()
    if cache.task is not None:
        cache.task.cancel()
        await asyncio.gather(cache.task, return_exceptions=True)
    cache.response = None
    cache.until = 0.0
    cache.task = None
    pending_usage = {
        task
        for task in _usage_tasks
        if not task.done() and task.get_loop() is asyncio.get_running_loop()
    }
    await close_rejection_buffer()
    await close_usage_writer()
    if pending_usage:
        _, pending_usage = await asyncio.wait(pending_usage, timeout=2.0)
        for task in pending_usage:
            task.cancel()
        await asyncio.gather(*pending_usage, return_exceptions=True)
    _catalogue.task = None
    _catalogue.models = set()
    _catalogue.until = 0.0
    client = _relay_http_client.value
    _relay_http_client.clear()
    _admission_queue.clear()
    ai_metrics.update_proxy_admission(active=0, waiting=0)
    if client is not None and not getattr(client, "is_closed", False):
        await client.aclose()


def openai_error(
    status_code: int,
    message: str,
    *,
    error_type: str,
    code: str | None = None,
    param: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Return a compact OpenAI-compatible error without leaking upstream data."""
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "message": message,
                "type": error_type,
                "param": param,
                "code": code,
            }
        },
        headers=headers,
    )


def upstream_failure(
    *,
    request: Request,
    upstream: httpx.Response,
    body: bytes | None = None,
    context: str,
) -> JSONResponse:
    """上游的錯誤 body 一律不轉給呼叫端。

    LiteLLM 的錯誤訊息會夾帶內部模型別名、後端 URL、服務金鑰片段與 traceback；
    對外只保留 status code 與泛用訊息，log 只記安全的 status/context/request id。
    ``body`` 保留為舊呼叫端的相容參數，但刻意不讀取或記錄，避免敏感內容外流。
    """
    del body
    request_id = (
        upstream.headers.get("x-request-id")
        or request.headers.get("x-request-id")
        or "-"
    )
    logger.warning(
        "AI API upstream error: context=%s status=%s request_id=%s",
        context,
        upstream.status_code,
        request_id,
    )
    delay = retry_after_seconds(upstream.headers.get("retry-after"))
    headers = None
    if delay is not None:
        headers = {
            "Retry-After": str(
                max(0, math.ceil(min(delay, AI_PROXY_QUEUE_TIMEOUT_SECONDS)))
            )
        }
    return openai_error(
        upstream.status_code,
        "The model service rejected this request.",
        error_type="api_error",
        code="upstream_error",
        headers=headers,
    )


def service_headers(
    request: Request, *, request_id: str | None = None
) -> dict[str, str]:
    """Build the only headers allowed to cross the Campus → LiteLLM boundary."""
    headers = {
        "Authorization": f"Bearer {ai_api_settings.ai_api_api_key}",
        "Content-Type": "application/json",
    }
    for name in _REQUEST_HEADER_ALLOWLIST:
        value = request.headers.get(name)
        # httpx 以 ASCII 編碼標頭：含非 ASCII 的值直接不轉送，避免 build_request 拋錯。
        if value and value.isascii():
            headers[name] = value
    if request_id and request_id.isascii():
        headers["x-request-id"] = request_id
    return headers


def response_headers(upstream_headers: httpx.Headers) -> dict[str, str]:
    """Pass only response headers useful to OpenAI API clients.

    Host, Content-Length, connection-specific and implementation headers are
    intentionally never copied into the public response.
    """
    return {
        name: upstream_headers[name]
        for name in _RESPONSE_HEADER_ALLOWLIST
        if name in upstream_headers
    }


def upstream_url(endpoint: str) -> str:
    """上游網址。用戶端的 query string 一律不轉送（允許的參數是空的）。

    LiteLLM 的 chat/completions、completions、embeddings 有 ``model`` query 參數，而且
    優先於 body 的 model：轉送就能繞過只看 body 的模型下線、扣點、佇列與用量紀錄。
    OpenAI 的生成端點與模型清單沒有 query 參數；LiteLLM 清單的 ``client_version`` 之類
    還會換掉回應格式。真的需要某個參數時逐一加進來，不要改回整段轉送。
    """
    base_url = ai_api_settings.resolved_upstream_base_url.rstrip("/")
    return f"{base_url}/v1/{endpoint}"


def request_id_for(request: Request) -> str:
    supplied = (request.headers.get("x-request-id") or "").strip()
    return supplied[:255] if supplied else str(uuid.uuid4())


def _payload_is_utf8_encodable(payload: dict[str, Any]) -> bool:
    """httpx 以 ensure_ascii=False 序列化再編成 UTF-8，落單的 surrogate 會拋錯。

    路由的 json.loads 會接受 ``"\\ud83d"`` 這種合法跳脫字元，所以要在排隊
    與放行之前先確認整個 payload 編得成 UTF-8，編不成的回 400 而不是 500。
    """
    try:
        json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (UnicodeEncodeError, ValueError, TypeError, RecursionError):
        return False
    return True


def usage_details(payload: Any) -> tuple[int, int, bool, str | None]:
    """Extract token counts from chat/completions/responses response shapes."""
    if not isinstance(payload, dict):
        return 0, 0, False, None
    response = payload.get("response")
    if isinstance(response, dict):
        payload = response
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        model = payload.get("model")
        return 0, 0, False, str(model)[:255] if model else None
    input_tokens = usage.get("prompt_tokens", usage.get("input_tokens", 0))
    output_tokens = usage.get("completion_tokens", usage.get("output_tokens", 0))
    model = payload.get("model")
    try:
        return (
            int(input_tokens or 0),
            int(output_tokens or 0),
            True,
            str(model)[:255] if model else None,
        )
    except (TypeError, ValueError, OverflowError):
        # OverflowError：JSON 的 1e999 會被讀成無限大，int() 拋的不是 ValueError
        return 0, 0, True, str(model)[:255] if model else None


def update_stream_usage(
    line: str, usage: dict[str, Any], *, started_at: float | None = None
) -> None:
    """Update usage from one SSE data line, preserving the bytes sent to clients."""
    if not line.startswith("data:"):
        return
    data = line[5:].strip()
    if not data or data == "[DONE]":
        return
    # 預篩：首字時間與模型都記下了之後，delta 行只剩用量這件事，
    # 沒有 "usage" 就不必解析。首字或模型還沒記下時仍要解析（第一筆
    # delta 負責記下）；命中預篩也只是先解析，usage_details 驗證過
    # 才寫入用量（delta 內容裡的 "usage" 一詞不是用量欄位）。
    if (
        not (started_at is not None and usage.get("first_token_ms") is None)
        and usage.get("response_model")
        and "usage" not in data
    ):
        return
    try:
        payload = json.loads(data)
        input_tokens, output_tokens, reported, response_model = usage_details(payload)
    except (json.JSONDecodeError, RecursionError):
        return
    if reported:
        usage["input_tokens"] = input_tokens
        usage["output_tokens"] = output_tokens
        usage["usage_reported"] = True
    if response_model:
        usage["response_model"] = response_model
    if usage.get("first_token_ms") is None and stream_event_has_output(payload):
        if started_at is not None:
            usage["first_token_ms"] = int((time.monotonic() - started_at) * 1000)


@dataclass
class StreamTerminalState:
    completed: bool = False
    failed: bool = False
    event_type: str = ""
    data_lines: list[str] = field(default_factory=list)


def update_stream_terminal(
    line: str, state: StreamTerminalState, *, request_type: str
) -> None:
    """Collect one SSE line and commit terminal state only at an event boundary."""
    if line == "":
        event_type = state.event_type
        data = "\n".join(state.data_lines).strip()
        state.event_type = ""
        state.data_lines.clear()
        if (
            event_type in {"response.completed", "response.incomplete"}
            and request_type == "response"
        ):
            # response.incomplete 是輸出被截斷時的正常結束（比照長度截斷），不是上游錯誤
            state.completed = True
        elif event_type in {"error", "response.failed"}:
            state.failed = True
        if data == "[DONE]":
            if request_type in {"chat_completion", "completion"}:
                state.completed = True
            return
        if not data:
            return
        try:
            payload = json.loads(data)
        except (ValueError, RecursionError):
            return
        if not isinstance(payload, dict):
            return
        payload_event_type = payload.get("type")
        if (
            isinstance(payload_event_type, str)
            and payload_event_type in {"response.completed", "response.incomplete"}
            and request_type == "response"
        ):
            # response.incomplete 是輸出被截斷時的正常結束（比照長度截斷），不是上游錯誤
            state.completed = True
        elif isinstance(payload_event_type, str) and payload_event_type in {
            "error",
            "response.failed",
        }:
            state.failed = True
        elif payload.get("error") is not None:
            state.failed = True
        return
    if line.startswith("event:"):
        state.event_type = line[6:].strip()
        return
    if line.startswith("data:"):
        state.data_lines.append(line[5:].lstrip())


def pop_sse_line(buffer: str, *, final: bool = False) -> tuple[str, str] | None:
    """Pop one SSE line while accepting CR, LF, and CRLF separators."""
    # 用 C 實作的 find 找第一個換行：未換行的長行每收到一塊就重掃一次時，
    # Python 逐字迴圈會讓成本接近平方成長，find 只掃到第一個換行就停。
    newline = buffer.find("\n")
    carriage = buffer.find("\r")
    if newline == -1 and carriage == -1:
        return None
    if carriage != -1 and (newline == -1 or carriage < newline):
        index = carriage
        if index + 1 == len(buffer) and not final:
            # 結尾的孤立 CR 可能是被切開的 CRLF，等下一塊再切。
            return None
        separator_length = (
            2 if index + 1 < len(buffer) and buffer[index + 1] == "\n" else 1
        )
    else:
        index = newline
        separator_length = 1
    return buffer[:index], buffer[index + separator_length :]


def stream_event_has_output(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    event_type = str(payload.get("type") or "")
    if event_type.endswith(".delta") and payload.get("delta") not in (None, "", []):
        return True
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        delta = choice.get("delta")
        if isinstance(delta, dict) and any(
            delta.get(key) not in (None, "", [])
            for key in ("content", "tool_calls", "function_call")
        ):
            return True
        if choice.get("text") not in (None, ""):
            return True
    return False


def record_usage_safely(
    *,
    user_id: Any,
    credential_id: Any,
    model_name: str,
    request_type: str,
    request_id: str | None = None,
    upstream_request_id: str | None = None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    duration_ms: int | None = None,
    first_token_ms: int | None = None,
    stream: bool = False,
    usage_reported: bool = False,
    response_model: str | None = None,
    record_status: str = "success",
    error_message: str | None = None,
    started_at: datetime | None = None,
    completed_at: datetime | None = None,
    observe: bool = True,
) -> bool:
    if observe:
        ai_metrics.observe_call(
            source="api_key",
            model=model_name,
            request_type=request_type,
            record_status=record_status,
            error_message=error_message,
            duration_ms=duration_ms,
            first_token_ms=first_token_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            stream=stream,
        )
    try:
        with Session(engine) as usage_session:
            ai_gateway_service.record_usage(
                session=usage_session,
                user_id=user_id,
                credential_id=credential_id,
                model_name=model_name,
                request_type=request_type,
                request_id=request_id,
                upstream_request_id=upstream_request_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                request_duration_ms=duration_ms,
                first_token_ms=first_token_ms,
                stream=stream,
                usage_reported=usage_reported,
                response_model=response_model,
                status=record_status,
                error_message=error_message,
                started_at=started_at,
                completed_at=completed_at,
            )
    except Exception:
        # Accounting must not turn a completed model response into an error.
        logger.exception("Failed to record AI API usage")
        return False
    return True


async def record_usage_in_threadpool(**kwargs: Any) -> None:
    """Write one usage row without blocking the FastAPI event loop."""
    await write_usage(
        functools.partial(record_usage_safely, **kwargs), source="api_key"
    )


def usage_task_done(task: asyncio.Task[None]) -> None:
    _usage_tasks.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "AI relay terminal usage task failed: %s: %s",
            type(exc).__name__,
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )


def stream_payload(payload: dict[str, Any], endpoint: str) -> dict[str, Any]:
    """Ask chat/completions and completions for their final usage SSE chunk."""
    if endpoint not in {"chat/completions", "completions"}:
        return payload
    stream_options = payload.get("stream_options")
    updated = dict(payload)
    if isinstance(stream_options, dict):
        updated_options = dict(stream_options)
    else:
        updated_options = {}
    updated_options.setdefault("include_usage", True)
    updated["stream_options"] = updated_options
    return updated


class RelayDeadline(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason


T = TypeVar("T")


async def await_before(operation: Awaitable[T], deadline: float, reason: str) -> T:
    if time.monotonic() >= deadline:
        close = getattr(operation, "close", None)
        if close is not None:
            close()
        raise RelayDeadline(reason)
    try:
        with anyio.fail_after(max(0.0, deadline - time.monotonic())):
            return await operation
    except TimeoutError as exc:
        raise RelayDeadline(reason) from exc


async def watch_receive_disconnect(
    receive: Callable[[], Awaitable[Mapping[str, Any]]],
) -> None:
    # body 已由 route 讀完；此 watcher 會獨占剩餘的 request receive。
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            return
        await asyncio.sleep(0)


async def watch_disconnect(request: Request) -> None:
    await watch_receive_disconnect(request.receive)


async def until_disconnect(request: Request, operation: Awaitable[T]) -> T:
    task = asyncio.ensure_future(operation)
    watcher = asyncio.create_task(watch_disconnect(request))
    try:
        done, _ = await asyncio.wait(
            (task, watcher), return_when=asyncio.FIRST_COMPLETED
        )
        if watcher in done:
            # 同時完成仍以斷線為準，避免把取消記成成功。
            watcher.result()
            if task.done() and not task.cancelled() and task.exception() is None:
                response = task.result()
                if isinstance(response, (RelayStreamingResponse, RelayResponse)):
                    response.observation.record_status = "cancelled"
                    response.observation.error_message = "client_disconnected"
                    response.observation.final_status = 499
                    await response.observation.finish()
            raise asyncio.CancelledError
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        watcher.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)


async def until_receive_disconnect(
    receive: Callable[[], Awaitable[Mapping[str, Any]]], operation: Awaitable[T]
) -> T:
    """Run an ASGI operation while observing a client disconnect message."""
    task = asyncio.ensure_future(operation)
    watcher = asyncio.create_task(watch_receive_disconnect(receive))
    try:
        done, _ = await asyncio.wait(
            (task, watcher), return_when=asyncio.FIRST_COMPLETED
        )
        # Starlette's TestClient (and a real ASGI server after the final body)
        # makes the next ``receive`` return ``http.disconnect`` immediately
        # after ``send`` has completed the response.  Both tasks can therefore
        # finish in the same scheduling turn; a successfully delivered response
        # must win that race instead of being surfaced as CancelledError.
        if task in done and not task.cancelled() and task.exception() is None:
            return task.result()
        if watcher in done:
            watcher.result()
            raise asyncio.CancelledError
        return task.result()
    finally:
        if not task.done():
            task.cancel()
        watcher.cancel()
        await asyncio.gather(task, watcher, return_exceptions=True)


@dataclass
class RelayObservation:
    user: Any
    credential: Any
    model_name: str
    request_type: str
    request_id: str
    started_at: float
    started_at_utc: datetime
    stream: bool
    upstream: httpx.Response | None = None
    lease: AdmissionLease | None = None
    upstream_request_id: str | None = None
    record_status: str = "error"
    error_message: str | None = None
    final_status: int = 503
    finished: bool = False
    ticket: AdmissionTicket | None = None
    catalogue_ms: float = 0.0
    attempts: int = 0
    # 帳號同時進行數的名額；請求結束時歸還（見 InProgressCounter）
    release_in_progress: Callable[[], None] | None = None
    # 第一次放行的時間；保活從這裡起算（見 AI_PROXY_KEEPALIVE_AFTER_SECONDS）
    admitted_at: float | None = None
    admitted: asyncio.Event = field(default_factory=asyncio.Event)
    usage: dict[str, Any] = field(
        default_factory=lambda: {
            "input_tokens": 0,
            "output_tokens": 0,
            "usage_reported": False,
            "response_model": None,
            "first_token_ms": None,
        }
    )

    async def close_attempt(self) -> None:
        upstream, self.upstream = self.upstream, None
        try:
            if upstream is not None:
                await upstream.aclose()
        finally:
            if self.lease is not None:
                self.lease.release()
                self.lease = None

    async def finish(self) -> None:
        if self.finished:
            return
        self.finished = True
        if self.release_in_progress is not None:
            self.release_in_progress()
        # Starlette 取消 scope 不能跳過 connection/slot 清理與最後一次入帳。
        with anyio.CancelScope(shield=True):
            try:
                await self.close_attempt()
            except Exception:
                logger.warning("Failed to close AI relay attempt", exc_info=True)
            ai_metrics.record_proxy_final_status(self.model_name, self.final_status)
            duration_ms = int((time.monotonic() - self.started_at) * 1000)
            ai_metrics.observe_call(
                source="api_key",
                model=self.model_name,
                request_type=self.request_type,
                record_status=self.record_status,
                error_message=self.error_message,
                duration_ms=duration_ms,
                first_token_ms=self.usage.get("first_token_ms"),
                input_tokens=self.usage.get("input_tokens", 0),
                output_tokens=self.usage.get("output_tokens", 0),
                stream=self.stream,
            )
            queue_seconds = self.ticket.waited_seconds if self.ticket else 0.0
            ai_metrics.observe_proxy_queue_wait(queue_seconds, model=self.model_name)
            try:
                logger.info(
                    "AI relay finished",
                    extra={
                        "route": "/ai-proxy/"
                        + next(
                            (
                                endpoint
                                for endpoint, kind in GENERATION_ENDPOINTS.items()
                                if kind == self.request_type
                            ),
                            "unknown",
                        ),
                        "event": "ai_relay_finished",
                        "relay_request_id": self.request_id,
                        "source": "api_key",
                        "model": ai_metrics.model_label(self.model_name, served=False),
                        "request_type": self.request_type,
                        "stream": self.stream,
                        "outcome": ai_metrics.outcome(
                            self.record_status, self.error_message
                        ),
                        "terminal_reason": self.error_message or self.record_status,
                        "catalogue_ms": round(self.catalogue_ms, 3),
                        "queue_ms": round(queue_seconds * 1000, 3),
                        "attempts": self.attempts,
                        "relay_duration_ms": duration_ms,
                        "first_output_ms": self.usage.get("first_token_ms"),
                    },
                )
            except Exception:
                logger.exception(
                    "Failed to log AI relay summary: request_id=%s", self.request_id
                )
            if self.error_message in AI_QUEUE_REJECTION_CODES:
                get_rejection_buffer().add(
                    {
                        "user_id": self.user.id,
                        "credential_id": self.credential.id,
                        "model_name": self.model_name,
                        "call_type": self.request_type,
                        "request_id": self.request_id,
                        "request_duration_ms": duration_ms,
                        "stream": self.stream,
                        "status": self.record_status,
                        "error_message": self.error_message,
                        "started_at": self.started_at_utc,
                        "completed_at": datetime.now(timezone.utc),
                        "input_tokens": self.usage["input_tokens"],
                        "output_tokens": self.usage["output_tokens"],
                    }
                )
                return
            if len(_usage_tasks) >= AI_PROXY_MAX_USAGE_TASKS:
                metrics.AI_USAGE_WRITES.labels(source="api_key", result="dropped").inc()
                ai_metrics.record_proxy_event(self.model_name, "usage_backlog_full")
                logger.warning(
                    "AI relay usage backlog full: request_id=%s", self.request_id
                )
                return
            try:
                task = asyncio.create_task(
                    record_usage_in_threadpool(
                        user_id=self.user.id,
                        credential_id=self.credential.id,
                        model_name=self.model_name,
                        request_type=self.request_type,
                        request_id=self.request_id,
                        upstream_request_id=self.upstream_request_id,
                        duration_ms=duration_ms,
                        stream=self.stream,
                        record_status=self.record_status,
                        error_message=self.error_message,
                        started_at=self.started_at_utc,
                        completed_at=datetime.now(timezone.utc),
                        observe=False,
                        **self.usage,
                    )
                )
                _usage_tasks.add(task)
                task.add_done_callback(usage_task_done)
                # 入帳仍至多一次；DB 延遲不能延長 public relay 的整筆期限。
                remaining = max(
                    0.0,
                    self.started_at
                    + AI_PROXY_REQUEST_TIMEOUT_SECONDS
                    - time.monotonic(),
                )
                await asyncio.wait({task}, timeout=min(2.0, remaining))
            except Exception:
                logger.exception("Failed to schedule AI relay usage recording")


class RelayStreamingResponse(StreamingResponse):
    def __init__(
        self,
        *args: Any,
        observation: RelayObservation,
        deadline: float,
        deadline_reason: str,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.observation = observation
        self.deadline = deadline
        self.deadline_reason = deadline_reason
        self.admission_queue = (
            observation.lease._queue if observation.lease is not None else None
        )

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        observation = self.observation
        if observation.lease is not None:
            observation.lease.owner = asyncio.current_task()
        terminal: tuple[str, str, int] | None = None
        try:
            await await_before(
                super().__call__(scope, receive, send),
                self.deadline,
                self.deadline_reason,
            )
        except RelayDeadline as exc:
            terminal = ("error", exc.reason, 503)
        except (asyncio.CancelledError, ClientDisconnect):
            shutdown = self.admission_queue is not None and self.admission_queue.closed
            terminal = (
                "cancelled",
                "backend_shutdown" if shutdown else "client_disconnected",
                503 if shutdown else 499,
            )
            raise
        except Exception:
            terminal = (
                "error",
                observation.error_message or "upstream_stream_error",
                502,
            )
            raise
        finally:
            # send(response.start) 失敗時 generator 尚未開始，也必須清理。
            if not observation.finished:
                try:
                    with anyio.CancelScope(shield=True):
                        if isinstance(self.body_iterator, AsyncGenerator):
                            await self.body_iterator.aclose()
                finally:
                    if terminal is not None:
                        (
                            observation.record_status,
                            observation.error_message,
                            observation.final_status,
                        ) = terminal
                    elif observation.record_status == "streaming":
                        observation.record_status = "cancelled"
                        observation.error_message = "client_disconnected"
                        observation.final_status = 499
                    await observation.finish()


class RelayResponse(Response):
    """Bound non-stream ASGI delivery and finalize usage after delivery/cancellation."""

    def __init__(
        self,
        response: Response,
        observation: RelayObservation,
        queue: AdmissionQueue,
        deadline: float,
    ) -> None:
        super().__init__(
            content=response.body,
            status_code=response.status_code,
            headers=dict(response.headers),
        )
        self.observation = observation
        self.queue = queue
        self.deadline = deadline

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        owner = asyncio.current_task()
        if owner is not None:
            self.queue.requests.add(owner)
        try:
            await until_receive_disconnect(
                receive,
                await_before(
                    super().__call__(scope, receive, send),
                    self.deadline,
                    "request_timeout",
                ),
            )
        except RelayDeadline:
            self.observation.record_status = "error"
            self.observation.error_message = "request_timeout"
            self.observation.final_status = 503
        except (asyncio.CancelledError, OSError, ClientDisconnect):
            self.observation.record_status = "cancelled"
            self.observation.error_message = (
                "backend_shutdown" if self.queue.closed else "client_disconnected"
            )
            self.observation.final_status = 503 if self.queue.closed else 499
            raise
        except Exception:
            self.observation.record_status = "error"
            self.observation.error_message = "downstream_response_error"
            self.observation.final_status = 500
            raise
        finally:
            if owner is not None:
                self.queue.requests.discard(owner)
            await self.observation.finish()


async def stream_upstream_response(
    *,
    upstream: httpx.Response,
    admission_lease: AdmissionLease,
    user: Any,
    credential: Any,
    model_name: str,
    request_type: str,
    request_id: str,
    upstream_request_id: str | None,
    started_at: float,
    started_at_utc: datetime,
    observation: RelayObservation | None = None,
    deadline: float | None = None,
    deadline_reason: str = "generation_timeout",
) -> AsyncGenerator[bytes, None]:
    """Relay accepted SSE once; transport errors/deadlines never restart generation."""
    managed = observation is not None
    observation = observation or RelayObservation(
        user,
        credential,
        model_name,
        request_type,
        request_id,
        started_at,
        started_at_utc,
        True,
        upstream=upstream,
        lease=admission_lease,
        upstream_request_id=upstream_request_id,
    )
    deadline = (
        deadline
        if deadline is not None
        else started_at + AI_PROXY_REQUEST_TIMEOUT_SECONDS
    )
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    line_buffer = ""
    terminal = StreamTerminalState()
    pending: asyncio.Task[bytes | None] | None = None
    try:
        iterator = upstream.aiter_raw().__aiter__()
        while True:
            if pending is None:
                pending = asyncio.create_task(_next_chunk(iterator))
            done, _ = await await_before(
                asyncio.wait({pending}, timeout=AI_PROXY_KEEPALIVE_INTERVAL_SECONDS),
                deadline,
                deadline_reason,
            )
            if not done:
                # 長 prompt 的首字或慢速模型：上游暫時沒資料，送 SSE 註解保活。
                # 只有停在事件邊界（沒有半行、沒有尚未以空行結束的事件）時才
                # 能送：保活結尾的空行會提早結束事件，黏在半行後面會把事件弄壞。
                if (
                    not line_buffer
                    and not terminal.data_lines
                    and not terminal.event_type
                ):
                    yield SSE_KEEPALIVE
                continue
            reading, pending = pending, None
            chunk = reading.result()
            if chunk is None:
                break
            line_buffer += decoder.decode(chunk)
            while parsed_line := pop_sse_line(line_buffer):
                line, line_buffer = parsed_line
                update_stream_usage(line, observation.usage, started_at=started_at)
                update_stream_terminal(line, terminal, request_type=request_type)
            # 限制未換行 SSE 的解析 buffer；原 bytes 仍照常 relay。
            if len(line_buffer) > 1_048_576:
                line_buffer = ""
                terminal.event_type = ""
                terminal.data_lines.clear()
            yield chunk
        line_buffer += decoder.decode(b"", final=True)
        while parsed_line := pop_sse_line(line_buffer, final=True):
            line, line_buffer = parsed_line
            update_stream_usage(line, observation.usage, started_at=started_at)
            update_stream_terminal(line, terminal, request_type=request_type)
        if line_buffer:
            update_stream_usage(line_buffer, observation.usage, started_at=started_at)
            update_stream_terminal(line_buffer, terminal, request_type=request_type)
        if terminal.failed:
            observation.record_status = "error"
            observation.error_message = "upstream_stream_error"
        elif not terminal.completed:
            observation.record_status = "error"
            observation.error_message = "incomplete_stream"
        else:
            observation.record_status = "success"
        observation.final_status = upstream.status_code
    except (asyncio.CancelledError, GeneratorExit):
        observation.record_status = "cancelled"
        observation.error_message = "client_disconnected"
        observation.final_status = 499
        raise
    except RelayDeadline as exc:
        observation.record_status = "error"
        observation.error_message = exc.reason
        observation.final_status = 503
        # downstream headers 已提交，狀態碼改不了，但仍可送一個 SSE 錯誤事件
        # （手冊承諾的格式），不要讓截斷看起來像乾淨結束。半行或尚未以空行
        # 結束的事件先補一個換行，避免錯誤事件黏在它後面變成同一個事件。
        if line_buffer or terminal.data_lines or terminal.event_type:
            yield b"\n"
        yield (
            b"data: "
            + openai_error(
                503,
                "Model service is temporarily unavailable. Please try again later.",
                error_type="api_connection_error",
                code="upstream_unavailable",
            ).body
            + b"\n\n"
        )
    except Exception:
        observation.record_status = "error"
        observation.error_message = "upstream_stream_error"
        observation.final_status = 502
        logger.warning("AI API upstream stream failed: request_id=%s", request_id)
        raise
    finally:
        if pending is not None:
            pending.cancel()
            with anyio.CancelScope(shield=True):
                await asyncio.gather(pending, return_exceptions=True)
        if managed:
            with anyio.CancelScope(shield=True):
                await observation.close_attempt()
        else:
            await observation.finish()


async def _next_chunk(iterator: Any) -> bytes | None:
    try:
        return await anext(iterator)
    except StopAsyncIteration:
        return None


@dataclass
class _CatalogueState:
    """公開模型目錄的 single-flight 狀態；換事件迴圈時整組重設。"""

    models: set[str] = field(default_factory=set)
    until: float = 0.0
    task: asyncio.Task[set[str] | None] | None = None
    loop: asyncio.AbstractEventLoop | None = None
    waiters: int = 0


_catalogue = _CatalogueState()


def _catalogue_request() -> Request:
    """平台自己查模型目錄用的請求：不帶用戶端的 header／query，所以共用同一份快取。"""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "query_string": b"",
        }
    )


async def fetch_public_models() -> set[str] | None:
    """Discover finite identities using only the restricted service identity.

    成功時回傳模型集合（真的沒有模型是空集合）；失敗時回傳 None，不要
    把上游錯誤、逾時或目錄忙碌偽裝成空清單，讓呼叫端能區分兩者。
    """
    try:
        response = await _models_response(_catalogue_request())
        data = (
            json.loads(bytes(response.body)).get("data")
            if response.status_code == 200
            else None
        )
        if not isinstance(data, list):
            return None
        names = {
            item["id"]
            for item in data
            if isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and 0 < len(item["id"]) <= 100
        }
        ai_metrics.remember_models(sorted(names))
        return {
            name for name in names if ai_metrics.model_label(name, served=False) == name
        }
    except (
        httpx.RequestError,
        RelayDeadline,
        ValueError,
        AttributeError,
        RecursionError,
    ):
        # 目錄不可用時回傳 None：呼叫端沿用上一次成功的清單並短時間後
        # 重試，不要把這次失敗快取 60 秒、把所有模型擠進共用佇列。
        return None


async def public_models() -> set[str]:
    state = _catalogue
    loop = asyncio.get_running_loop()
    if state.loop is not loop:
        state.models = set()
        state.until = 0.0
        state.task = None
        state.waiters = 0
        state.loop = loop
    if time.monotonic() < state.until:
        return state.models
    if state.waiters >= AI_PROXY_MAX_IN_PROGRESS:
        raise AdmissionRejected("overloaded")
    # 已完成的 task 不可再用：唯一的等待者可能在它完成前就被取消，那時
    # finally 還沒看到 done()，task 會留著，之後的請求會把舊結果當成新的
    # 再快取 60 秒。建立前先清掉已完成的 task，重新查詢。
    if state.task is None or state.task.done():
        state.task = asyncio.create_task(fetch_public_models())
    state.waiters += 1
    try:
        names = await asyncio.shield(state.task)
        if names is None:
            # 查詢失敗：沿用上一次成功的清單，只短時間後重試，不蓋掉舊
            # 清單，也不把空集合當成成功結果快取 60 秒。
            state.until = time.monotonic() + AI_PROXY_MODELS_ERROR_CACHE_SECONDS
            return state.models
        state.models = names
        state.until = time.monotonic() + AI_PROXY_MODELS_CACHE_SECONDS
        return names
    finally:
        state.waiters -= 1
        if state.task is not None and state.task.done():
            state.task = None


def leave_ingress(request: Request) -> None:
    """請求進入佇列後不再佔排隊前的入口名額（重複呼叫無害）。"""
    release = request.scope.get(AI_INGRESS_RELEASE_KEY)
    if release is not None:
        release()


async def relay_generation(
    *,
    endpoint: str,
    request: Request,
    payload: dict[str, Any],
    model_name: str,
    user: Any,
    credential: Any,
    release_in_progress: Callable[[], None] | None = None,
) -> Response:
    observation = RelayObservation(
        user,
        credential,
        model_name,
        GENERATION_ENDPOINTS[endpoint],
        request_id_for(request),
        time.monotonic(),
        datetime.now(timezone.utc),
        payload.get("stream") is True,
        release_in_progress=release_in_progress,
    )
    queue = _get_admission_queue()
    response_deadline = observation.started_at + AI_PROXY_REQUEST_TIMEOUT_SECONDS
    # 為終止 JSON／best-effort 入帳保留最多 2 秒，整筆仍受原始 D 限制。
    deadline = response_deadline - min(2.0, AI_PROXY_REQUEST_TIMEOUT_SECONDS * 0.05)
    # 序號、等待預算與期限在入口建立，所有重排共用。
    ticket = queue.ticket(
        deadline=deadline, user=str(user.id), stream=payload.get("stream") is True
    )
    observation.ticket = ticket
    owner = asyncio.current_task()
    handed_off = False
    response: Response | None = None
    if owner is not None:
        queue.requests.add(owner)
    attempts = asyncio.create_task(
        _relay_attempts(
            endpoint=endpoint,
            request=request,
            payload=payload,
            observation=observation,
            queue=queue,
            ticket=ticket,
        )
    )
    try:
        response = await until_disconnect(
            request, _response_or_keepalive(attempts, observation)
        )
        if response is None:
            # 放行後 30 秒還沒有回應：先回 200 保活，之後的結果由它接著送
            response = RelayKeepAliveResponse(
                attempts, observation, queue, ticket, response_deadline
            )
        else:
            response = await _deliverable(
                response, observation, queue, response_deadline, owner
            )
        handed_off = True
        return response
    except asyncio.CancelledError:
        observation.record_status = "cancelled"
        observation.error_message = (
            "backend_shutdown"
            if queue.closed
            # 還沒送出任何一次上游請求：排隊中（含模型目錄查詢）斷線
            else "queue_cancelled"
            if observation.attempts == 0
            else "client_disconnected"
        )
        observation.final_status = 503 if queue.closed else 499
        raise
    finally:
        if owner is not None:
            queue.requests.discard(owner)
        if not handed_off:
            await _cancel_attempts(attempts)
            queue.discard(ticket)
            await observation.finish()
        elif isinstance(response, RelayResponse):
            queue.discard(ticket)


async def _response_or_keepalive(
    attempts: asyncio.Task[Response], observation: RelayObservation
) -> Response | None:
    """等到有回應就回傳；放行後滿 30 秒仍沒有回應則回傳 None（改走保活）。"""
    admitted = asyncio.create_task(observation.admitted.wait())
    try:
        await asyncio.wait({attempts, admitted}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        admitted.cancel()
    if not attempts.done() and observation.admitted_at is not None:
        remaining = (
            observation.admitted_at
            + AI_PROXY_KEEPALIVE_AFTER_SECONDS
            - time.monotonic()
        )
        await asyncio.wait({attempts}, timeout=max(0.0, remaining))
    if attempts.done():
        return attempts.result()
    return None


async def _cancel_attempts(attempts: asyncio.Task[Response]) -> None:
    if attempts.done():
        return
    attempts.cancel()
    with anyio.CancelScope(shield=True):
        await asyncio.gather(attempts, return_exceptions=True)


async def _deliverable(
    response: Response,
    observation: RelayObservation,
    queue: AdmissionQueue,
    response_deadline: float,
    owner: asyncio.Task[Any] | None,
) -> RelayStreamingResponse | RelayResponse:
    if isinstance(response, RelayStreamingResponse):
        if observation.lease is not None:
            observation.lease.owner = owner
        return response
    await observation.close_attempt()
    return RelayResponse(response, observation, queue, response_deadline)


class RelayKeepAliveResponse(Response):
    """放行後 30 秒仍無回應的請求：先送 200 並定期保活，結果出來再接著送。

    stream 送 SSE 註解，non-stream 送 JSON 允許的前導換行，讓沿路代理的閒置
    計時歸零。200 已送出，之後的錯誤只能放在本文：non-stream 是 OpenAI 格式的
    錯誤 JSON，stream 是一個 ``data:`` 錯誤事件。
    """

    def __init__(
        self,
        attempts: asyncio.Task[Response],
        observation: RelayObservation,
        queue: AdmissionQueue,
        ticket: AdmissionTicket,
        response_deadline: float,
    ) -> None:
        self.attempts = attempts
        self.observation = observation
        self.queue = queue
        self.ticket = ticket
        self.response_deadline = response_deadline
        self.status_code = 200
        self.media_type = (
            "text/event-stream" if observation.stream else "application/json"
        )
        self.background = None
        self.keepalive = SSE_KEEPALIVE if observation.stream else JSON_KEEPALIVE
        self.init_headers(
            {"x-request-id": observation.request_id, **_STREAM_RESPONSE_HEADERS}
        )

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        observation = self.observation
        owner = asyncio.current_task()
        if owner is not None:
            self.queue.requests.add(owner)
        delivered: Response | None = None
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
            result = await until_receive_disconnect(receive, self._keep_alive(send))
            delivered = await _deliverable(
                result, observation, self.queue, self.response_deadline, owner
            )
            sse_error = observation.stream and isinstance(delivered, RelayResponse)
            await delivered(
                scope,
                receive,
                _body_only(
                    send,
                    sse=sse_error,
                    status_code=delivered.status_code
                    if isinstance(delivered, RelayResponse)
                    else None,
                ),
            )
        except (asyncio.CancelledError, OSError, ClientDisconnect):
            if delivered is None:
                observation.record_status = "cancelled"
                observation.error_message = (
                    "backend_shutdown" if self.queue.closed else "client_disconnected"
                )
                observation.final_status = 503 if self.queue.closed else 499
            raise
        finally:
            if owner is not None:
                self.queue.requests.discard(owner)
            if delivered is None:
                await _cancel_attempts(self.attempts)
                self.queue.discard(self.ticket)
                await observation.finish()
            elif isinstance(delivered, RelayResponse):
                self.queue.discard(self.ticket)

    async def _keep_alive(self, send: Any) -> Response:
        while True:
            done, _ = await asyncio.wait(
                {self.attempts}, timeout=AI_PROXY_KEEPALIVE_INTERVAL_SECONDS
            )
            if done:
                return self.attempts.result()
            await send(
                {
                    "type": "http.response.body",
                    "body": self.keepalive,
                    "more_body": True,
                }
            )


def _sse_error_body(body: bytes, status_code: int | None) -> bytes:
    """保活後已回 200，錯誤只能放在 SSE 事件裡：把原始狀態碼補進 error 物件，
    前端才分得清限流（429）與請求被拒（4xx）。非錯誤 JSON 時原樣送出。"""
    if (
        not isinstance(status_code, int)
        or isinstance(status_code, bool)
        or not 400 <= status_code <= 599
    ):
        return body
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return body
    if not isinstance(payload, dict):
        return body
    error = payload.get("error")
    if not isinstance(error, dict):
        return body
    try:
        return json.dumps(
            {**payload, "error": {**error, "status": status_code}},
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError):
        return body


def _body_only(
    send: Any, *, sse: bool, status_code: int | None = None
) -> Callable[[Mapping[str, Any]], Awaitable[None]]:
    """接手已送出 200 的回應：略過第二次 response.start；stream 的錯誤包成 SSE 事件。"""

    async def forward(message: Mapping[str, Any]) -> None:
        if message["type"] == "http.response.start":
            return
        if sse and message["type"] == "http.response.body" and message.get("body"):
            message = {
                **message,
                "body": (
                    b"data: " + _sse_error_body(message["body"], status_code) + b"\n\n"
                ),
            }
        await send(message)

    return forward


async def _relay_attempts(
    *,
    endpoint: str,
    request: Request,
    payload: dict[str, Any],
    observation: RelayObservation,
    queue: AdmissionQueue,
    ticket: AdmissionTicket,
) -> Response:
    generation_deadline: float | None = None
    attempt = 0
    try:
        if not _payload_is_utf8_encodable(payload):
            observation.error_message = "invalid_json"
            observation.final_status = 400
            return openai_error(
                400,
                "Request body must be valid JSON.",
                error_type="invalid_request_error",
                code="invalid_json",
            )
        queue.reserve(ticket)
        leave_ingress(request)
        discovery_started = time.monotonic()
        try:
            names = await await_before(
                public_models(),
                min(ticket.deadline, discovery_started + ticket.wait_remaining),
                "catalogue_timeout",
            )
        finally:
            discovery_elapsed = time.monotonic() - discovery_started
            ticket.wait_remaining -= discovery_elapsed
            observation.catalogue_ms = discovery_elapsed * 1000
        # 排隊用正式名稱：改名過渡期的新舊名稱是同一個模型，要排同一個佇列
        ticket.model = (
            model_capacity.canonical_alias(observation.model_name)
            if observation.model_name in names
            else None
        )
        queue._update_metrics()
        headers = service_headers(request, request_id=observation.request_id)
        if observation.stream:
            payload = stream_payload(payload, endpoint)
        client = _get_relay_http_client()
        while True:
            if attempt >= AI_PROXY_MAX_ATTEMPTS:
                raise RelayDeadline("retry_exhausted")
            if (
                generation_deadline is not None
                and time.monotonic() >= generation_deadline
            ):
                raise RelayDeadline("generation_timeout")
            # generation 預算包含 retry cooldown，不因再准入重新起算。
            if generation_deadline is None:
                observation.lease = await queue.acquire(ticket)
            else:
                observation.lease = await await_before(
                    queue.acquire(ticket), generation_deadline, "generation_timeout"
                )
            observation.lease.owner = asyncio.current_task()
            if generation_deadline is None:
                observation.admitted_at = time.monotonic()
                observation.admitted.set()
                generation_deadline = (
                    observation.admitted_at + AI_PROXY_GENERATION_TIMEOUT_SECONDS
                )
            deadline = min(ticket.deadline, generation_deadline)
            deadline_reason = (
                "request_timeout"
                if ticket.deadline <= generation_deadline
                else "generation_timeout"
            )
            attempt += 1
            observation.attempts = attempt
            ai_metrics.record_proxy_event(
                ticket.model or "other", "attempt" if attempt == 1 else "retry"
            )
            try:
                outbound = client.build_request(
                    "POST",
                    upstream_url(endpoint),
                    json=payload,
                    headers=headers,
                )
            except UnicodeEncodeError:
                # 入口已驗證 payload 可編碼，這裡只擋標頭或轉換後才出現的
                # 落單 surrogate：回 400 而不是讓例外變成 500，並釋放放行名額。
                observation.error_message = "invalid_json"
                observation.final_status = 400
                await observation.close_attempt()
                return openai_error(
                    400,
                    "Request body must be valid JSON.",
                    error_type="invalid_request_error",
                    code="invalid_json",
                )
            # 先讀 headers，non-stream body 讀取也必須受期限限制。
            upstream = await await_before(
                client.send(outbound, stream=True), deadline, deadline_reason
            )
            observation.upstream = upstream
            observation.upstream_request_id = upstream.headers.get("x-request-id")
            if upstream.status_code == 429:
                content = await await_before(
                    upstream.aread(), deadline, deadline_reason
                )
                reason = (
                    recoverable_model_limit(content)
                    if ticket.model is not None
                    else None
                )
                ai_metrics.record_proxy_event(
                    ticket.model or "other", reason or "upstream_429_unknown"
                )
                if reason is not None:
                    await upstream.aclose()
                    observation.upstream = None
                    queue.rate_limited(
                        observation.lease, upstream.headers.get("retry-after")
                    )
                    observation.lease = None
                    continue
            if upstream.is_success:
                queue.accepted(observation.lease)
            elif 400 <= upstream.status_code < 500 and upstream.status_code != 429:
                # 上游已回非 429 的 4xx：pre-call 的模型限制已解除，probe 不必
                # 再擋住其他請求（accepted 只對 probe 生效）。429 仍可能是限制。
                queue.accepted(observation.lease)
            public_headers = response_headers(upstream.headers)
            public_headers.setdefault("x-request-id", observation.request_id)
            if observation.stream and upstream.is_success:
                observation.record_status = "streaming"
                return RelayStreamingResponse(
                    stream_upstream_response(
                        upstream=upstream,
                        admission_lease=observation.lease,
                        user=observation.user,
                        credential=observation.credential,
                        model_name=observation.model_name,
                        request_type=observation.request_type,
                        request_id=observation.request_id,
                        upstream_request_id=observation.upstream_request_id,
                        started_at=observation.started_at,
                        started_at_utc=observation.started_at_utc,
                        observation=observation,
                        deadline=deadline,
                        deadline_reason=deadline_reason,
                    ),
                    observation=observation,
                    # 外層比 generator 晚一點到期，讓 generator 到期時先送出
                    # 錯誤事件；generator 本身仍用 deadline。
                    deadline=deadline + AI_PROXY_STREAM_DELIVERY_GRACE_SECONDS,
                    deadline_reason=deadline_reason,
                    status_code=upstream.status_code,
                    media_type=upstream.headers.get(
                        "content-type", "text/event-stream"
                    ),
                    headers={**public_headers, **_STREAM_RESPONSE_HEADERS},
                )
            content = await await_before(upstream.aread(), deadline, deadline_reason)
            try:
                result = json.loads(content) if upstream.is_success else None
                inputs, outputs, reported, model = usage_details(result)
            except (ValueError, RecursionError):
                inputs, outputs, reported, model = 0, 0, False, None
            observation.usage.update(
                input_tokens=inputs,
                output_tokens=outputs,
                usage_reported=reported,
                response_model=model,
            )
            observation.record_status = "success" if upstream.is_success else "error"
            observation.error_message = (
                None if upstream.is_success else f"upstream_http_{upstream.status_code}"
            )
            observation.final_status = upstream.status_code
            await observation.close_attempt()
            if not upstream.is_success:
                return upstream_failure(
                    request=request,
                    upstream=upstream,
                    context=f"relay:{endpoint}",
                )
            return Response(
                content=content,
                status_code=upstream.status_code,
                headers=public_headers,
                media_type=upstream.headers.get("content-type"),
            )
    except AdmissionRejected as exc:
        if exc.reason == "request_timeout":
            observation.error_message = "request_timeout"
            return openai_error(
                503,
                "Model service is temporarily unavailable. Please try again later.",
                error_type="api_connection_error",
                code="upstream_unavailable",
            )
        observation.error_message = (
            exc.reason if exc.reason.startswith("queue_") else f"queue_{exc.reason}"
        )
        retry_after = exc.retry_after or AI_PROXY_RETRY_AFTER_SECONDS
        return openai_error(
            503,
            "AI service is busy. Please retry shortly.",
            error_type="api_error",
            code="server_busy",
            headers={"Retry-After": str(retry_after)},
        )
    except RelayDeadline as exc:
        if exc.reason == "catalogue_timeout":
            observation.error_message = "queue_timeout"
            ai_metrics.record_proxy_admission_rejection("timeout")
            return openai_error(
                503,
                "AI service is busy. Please retry shortly.",
                error_type="api_error",
                code="server_busy",
                headers={"Retry-After": str(AI_PROXY_RETRY_AFTER_SECONDS)},
            )
        observation.error_message = exc.reason
        logger.warning(
            "AI relay deadline: reason=%s request_id=%s",
            exc.reason,
            observation.request_id,
        )
        return openai_error(
            503,
            "Model service is temporarily unavailable. Please try again later.",
            error_type="api_connection_error",
            code="upstream_unavailable",
        )
    except httpx.RequestError as exc:
        observation.error_message = "upstream_unavailable"
        if isinstance(exc, httpx.PoolTimeout):
            # 放行後還在等連線：處理席位總和超過連線數，屬設定錯誤
            ai_metrics.record_proxy_event(ticket.model or "other", "pool_timeout")
        logger.error(
            "AI relay unavailable: reason=%s error_type=%s error=%s request_id=%s",
            observation.error_message,
            type(exc).__name__,
            exc,
            observation.request_id,
            exc_info=True,
        )
        return openai_error(
            503,
            "Model service is temporarily unavailable. Please try again later.",
            error_type="api_connection_error",
            code="upstream_unavailable",
        )


@dataclass
class ModelsCache:
    # 只保留一組查詢結果／一個 fetch task；每次換標頭不能增加 cache 或併發。
    key: tuple[Any, ...] = ()
    response: Response | None = None
    until: float = 0.0
    task_key: tuple[Any, ...] = ()
    task: asyncio.Task[Response] | None = None
    waiters: int = 0


_models_cache: _LoopBound[ModelsCache] = _LoopBound()
AI_PROXY_MODELS_CACHE_SECONDS = 60.0
AI_PROXY_MODELS_ERROR_CACHE_SECONDS = 5.0


def _get_models_cache() -> ModelsCache:
    cache = _models_cache.current()
    if cache is None:
        cache = _models_cache.bind(ModelsCache())
    return cache


def _models_busy() -> Response:
    return openai_error(
        503,
        "Model catalogue is busy. Please try again later.",
        error_type="api_error",
        code="models_busy",
        headers={"Retry-After": "5"},
    )


def _clone_models_response(response: Response) -> Response:
    """Return a caller-owned copy of a request-neutral models response."""
    return Response(
        content=response.body,
        status_code=response.status_code,
        headers={
            name: value
            for name, value in response.headers.items()
            if name.lower() != "x-request-id"
        },
    )


async def _models_response(request: Request) -> Response:
    cache = _get_models_cache()
    # OpenAI context 標頭仍透傳，但不同變體不可共用 cache。request ID 不影響內容，
    # query 不轉送，也不影響內容。
    key = (
        ai_api_settings.ai_api_base_url,
        ai_api_settings.ai_api_api_key,
        tuple(
            (name, request.headers.get(name))
            for name in _REQUEST_HEADER_ALLOWLIST
            if name != "x-request-id"
        ),
    )
    if _relay_stopping:
        return _models_busy()
    if (
        cache.key == key
        and cache.response is not None
        and time.monotonic() < cache.until
    ):
        return _clone_models_response(cache.response)
    if cache.task is not None and cache.task.done():
        cache.task = None
    if cache.waiters >= AI_PROXY_MAX_IN_PROGRESS or (
        cache.task is not None and cache.task_key != key
    ):
        return _models_busy()
    if cache.task is None:

        async def fetch() -> Response:
            response = await _fetch_models_response(request)
            response = _clone_models_response(response)
            cache.key = key
            cache.response = response
            ttl = (
                AI_PROXY_MODELS_CACHE_SECONDS
                if response.status_code == 200
                else AI_PROXY_MODELS_ERROR_CACHE_SECONDS
            )
            cache.until = time.monotonic() + ttl
            return response

        cache.task_key = key
        cache.task = asyncio.create_task(fetch())
    cache.waiters += 1
    try:
        response = await asyncio.shield(cache.task)
        return _clone_models_response(response)
    finally:
        cache.waiters -= 1


async def _ai_model_limits() -> dict[str, int | None] | None:
    """模型每人上限快取（與 ai_proxy 的 _model_limits 同一份）。

    relay_service 不能匯入 ai_capacity 的 run_ai_db（ai_capacity 反過來匯入
    本模組），所以用 asyncio.to_thread 跑同步的載入；快取本身仍是
    single-flight，背景到期時先回舊值。
    """

    async def run(operation: Callable[[], Any]) -> Any:
        return await asyncio.to_thread(operation)

    return await quota_service.ai_model_limits_cache.get(run)


def _is_offline_model(model_id: str, limits: Mapping[str, int | None]) -> bool:
    return resolve_ai_model_limit(model_id, limits) == 0


async def list_models(request: Request, *, user: Any) -> Response:
    response = await _models_response(request)
    logger.info("AI API model list requested by user=%s", user.id)
    # 管理員不受模型上限限制，照原清單回；非管理員濾掉上限為 0 的下線模型，
    # 否則清單會列出呼叫時一律回 403 model_not_allowed 的模型。
    if response.status_code != 200 or is_admin(user):
        return response
    limits = await _ai_model_limits()
    if not limits:
        return response
    try:
        result = json.loads(bytes(response.body))
    except (ValueError, RecursionError):
        return response
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        return response
    filtered = [
        item
        for item in result["data"]
        if not (
            isinstance(item, dict)
            and isinstance(item.get("id"), str)
            and _is_offline_model(item["id"], limits)
        )
    ]
    if len(filtered) == len(result["data"]):
        return response
    return JSONResponse(
        content={**result, "data": filtered},
        headers={
            name: value
            for name, value in response.headers.items()
            if name.lower() not in {"content-length", "x-request-id"}
        },
    )


async def available_model_ids() -> list[str]:
    """平台頁面顯示的模型目錄：受限 LiteLLM 身分可用的模型 id，依名稱排序。

    內容與拿金鑰查 /ai-proxy/models 看到的相同，也共用同一份快取，所以頁面被
    重新整理幾次都不會多打上游。目錄查不到就拋 503，不回空清單：空清單在頁面上是
    「目前沒有可用的模型」，跟「現在查不到」是兩回事。
    """
    response = await _models_response(_catalogue_request())
    if response.status_code != 200:
        logger.warning(
            "AI API model catalogue unavailable: status=%s", response.status_code
        )
        raise AppError(t("ai_gateway.models_unavailable"), 503)
    try:
        data = json.loads(bytes(response.body)).get("data")
    except (ValueError, AttributeError, RecursionError):
        data = None
    if not isinstance(data, list):
        logger.warning("AI API model catalogue returned an invalid payload")
        raise AppError(t("ai_gateway.models_unavailable"), 503)
    names = {
        item["id"]
        for item in data
        if isinstance(item, dict)
        and isinstance(item.get("id"), str)
        and item["id"].strip()
    }
    # 這個端點沒有使用者身分可判斷一律當非管理員：濾掉上限為 0 的下線模型，
    # 頁面列出的才是目前可以呼叫的模型。共用快取仍存未過濾的原始目錄。
    limits = await _ai_model_limits()
    if limits:
        names = {name for name in names if not _is_offline_model(name, limits)}
    return sorted(names, key=lambda name: (name.casefold(), name))


async def _fetch_models_response(request: Request) -> Response:
    """列出受限 LiteLLM 身分可用的模型（補上缺漏的 created 時間戳）。"""
    target_url = upstream_url("models")
    headers = service_headers(request)
    # Request-context middleware owns the public request ID.  The shared models
    # fetch must not inherit one caller's ID and expose it to coalesced callers.
    headers.pop("x-request-id", None)
    try:
        upstream = await await_before(
            _get_relay_http_client().get(target_url, headers=headers, timeout=10),
            time.monotonic() + 10.0,
            "catalogue_timeout",
        )
    except (httpx.RequestError, RelayDeadline) as exc:
        logger.error(
            "AI API model list upstream unavailable: error_type=%s error=%s",
            type(exc).__name__,
            getattr(exc, "reason", None) or exc,
            exc_info=True,
        )
        return openai_error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Model service is temporarily unavailable. Please try again later.",
            error_type="api_connection_error",
            code="upstream_unavailable",
        )

    # get() 已完整讀入 body；立即關閉 response，錯誤與 JSON 解析皆可用已讀 bytes。
    await upstream.aclose()
    public_headers = response_headers(upstream.headers)
    public_headers.pop("x-request-id", None)
    if not upstream.is_success:
        return upstream_failure(
            request=request,
            upstream=upstream,
            context="models",
        )

    try:
        result = upstream.json()
    except (ValueError, RecursionError):
        return openai_error(
            status.HTTP_502_BAD_GATEWAY,
            "Model service returned an invalid response.",
            error_type="api_error",
            code="invalid_upstream_response",
        )

    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        return openai_error(
            status.HTTP_502_BAD_GATEWAY,
            "Model service returned an invalid response.",
            error_type="api_error",
            code="invalid_upstream_response",
        )

    try:
        json.dumps(result, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return openai_error(
            status.HTTP_502_BAD_GATEWAY,
            "Model service returned an invalid response.",
            error_type="api_error",
            code="invalid_upstream_response",
        )

    now_ts = int(time.time())
    data = []
    for model in result["data"]:
        if not isinstance(model, dict):
            continue
        if model.get("created") is None:
            model = {**model, "created": now_ts}
        data.append(model)
    result["data"] = data
    return JSONResponse(content=result, headers=public_headers)
