"""長輸出保活檢查：非串流 30 秒後送 200 headers＋每 15 秒換行、串流送 SSE 註解。

用串流 API 逐段讀 raw bytes 並記錄時間，才看得到 headers 與保活位元組。
時間門檻（30／15 秒與容許值）來自 ``HealthOptions``，測試可縮放。
"""

from __future__ import annotations

import json
import math
import zlib
from dataclasses import dataclass
from typing import Any

from .checks import (
    Check,
    HealthContext,
    NoEligibleKey,
    Outcome,
    failed,
    passed,
    skipped,
)
from .core import Credential
from .probe import (
    LONG_PROMPT,
    AccountStatus,
    TimedResponse,
    chat_payload,
    read_status,
    timed_request,
)
from .settings import HealthOptions

# 估算 max_tokens 時放大的倍數：實測 tokens/秒會有誤差，寧可長一點
TOKENS_MARGIN = 1.3
CALIBRATION_TOKENS = 256
LONG_PROMPT_REPLY_TOKENS = 48
# 長 prompt 以外還要預留聊天範本與隨機前綴的 token，否則照 max_model_len 填會被模型拒絕
LONG_PROMPT_MARGIN_TOKENS = 128
MIN_CALIBRATION_TOKENS = 8
DISCONNECT_SETTLE_SECONDS = 5.0
DISCONNECT_POLL_SECONDS = 0.5


# ── SSE 解析 ────────────────────────────────────────────────
@dataclass(frozen=True)
class SSEInfo:
    """從逐段資料整理出的 SSE 事件與時間。"""

    first_token_at: float | None
    keepalive_at: tuple[float, ...]
    tokens: int
    done: bool
    error: bool
    finish_reason: str | None
    completion_tokens: int | None


def parse_sse(chunks: tuple[Any, ...]) -> SSEInfo:
    """一行完整時才算數；事件時間取「該行收齊的那一段」的時間。"""
    buffer = b""
    first_token: float | None = None
    keepalive: list[float] = []
    tokens = 0
    done = error = False
    finish: str | None = None
    completion: int | None = None
    for chunk in chunks:
        buffer += chunk.data
        while b"\n" in buffer:
            line, buffer = buffer.split(b"\n", 1)
            line = line.rstrip(b"\r")
            if line.startswith(b":"):
                keepalive.append(chunk.at)
            elif line.startswith(b"data:"):
                payload = line[5:].strip()
                if payload == b"[DONE]":
                    done = True
                    continue
                try:
                    event = json.loads(payload)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                if "error" in event:
                    error = True
                usage = event.get("usage")
                if isinstance(usage, dict) and isinstance(
                    usage.get("completion_tokens"), int
                ):
                    completion = usage["completion_tokens"]
                for choice in event.get("choices") or []:
                    if not isinstance(choice, dict):
                        continue
                    delta = choice.get("delta") or {}
                    text = None
                    if isinstance(delta, dict):
                        # 推理模型先吐 reasoning_content／reasoning，之後才有 content
                        text = (
                            delta.get("content")
                            or delta.get("reasoning_content")
                            or delta.get("reasoning")
                        )
                    if isinstance(text, str) and text:
                        tokens += 1
                        if first_token is None:
                            first_token = chunk.at
                    if choice.get("finish_reason"):
                        finish = str(choice["finish_reason"])
    return SSEInfo(
        first_token, tuple(keepalive), tokens, done, error, finish, completion
    )


def has_token(raw: bytes) -> bool:
    """raw 裡是否已經出現第一個有內容的 token（斷線檢查用）。"""
    return parse_sse((_Raw(raw),)).first_token_at is not None


@dataclass(frozen=True)
class _Raw:
    data: bytes
    at: float = 0.0


# ── 判定（純函式，可單測）───────────────────────────────────
def _max_gap(times: list[float]) -> float:
    ordered = sorted(times)
    return max((b - a for a, b in zip(ordered, ordered[1:], strict=False)), default=0.0)


def _untriggered(tr: TimedResponse, options: HealthOptions) -> Outcome:
    return skipped(
        f"未觸發：回應在 {tr.finished_at:.1f} 秒內結束，沒有跨過 {options.keepalive_after:g} 秒的保活時間點"
        "（提高 --long-seconds 或換較慢的模型）",
        elapsed=round(tr.finished_at, 1),
    )


def _gunzip(body: bytes) -> bytes:
    """代理可能把非串流本文 gzip 壓縮（保活換行在壓縮層內）；用魔術位元組判斷後解壓。"""
    if not body.startswith(b"\x1f\x8b"):
        return body
    try:
        return zlib.decompressobj(31).decompress(body)
    except zlib.error:
        return body


def judge_nonstream(tr: TimedResponse, options: HealthOptions) -> Outcome:
    if tr.exception is not None:
        return failed(f"連線中斷：{tr.exception}（{tr.finished_at:.1f} 秒）")
    if tr.status != 200:
        return failed(f"HTTP {tr.status}（預期 200）", status=tr.status)
    if tr.finished_at <= options.keepalive_after:
        return _untriggered(tr, options)
    assert tr.headers_at is not None
    low = options.keepalive_after - options.headers_early
    high = options.keepalive_after + options.keepalive_slack
    if not low <= tr.headers_at <= high:
        return failed(
            f"200 headers 在 {tr.headers_at:.1f} 秒到達，預期 {low:g}–{high:g} 秒"
            "（太早＝沒有等到保活時間點，太晚＝保活沒有送出）",
            headers_at=round(tr.headers_at, 1),
        )
    limit = options.keepalive_interval + options.keepalive_slack
    events = [tr.headers_at, *(chunk.at for chunk in tr.chunks)]
    gap = _max_gap(events)
    if gap > limit:
        return failed(
            f"兩次收到資料最長間隔 {gap:.1f} 秒，超過 {limit:g} 秒（保活沒有持續送出）",
            max_gap=round(gap, 1),
        )
    body = _gunzip(tr.raw)
    newlines = body[: len(body) - len(body.lstrip())].count(b"\n")
    try:
        parsed = json.loads(body.lstrip())
    except ValueError:
        return failed("本文去掉前導空白後不是合法 JSON", bytes=len(body))
    if not isinstance(parsed, dict) or "error" in parsed:
        return failed(
            "本文含 error 或不是物件",
            body_keys=sorted(parsed)[:5] if isinstance(parsed, dict) else None,
        )
    usage = parsed.get("usage")
    tokens = usage.get("completion_tokens") if isinstance(usage, dict) else None
    if not isinstance(tokens, int):
        return failed("本文缺少 usage.completion_tokens")
    return passed(
        f"耗時 {tr.finished_at:.0f} 秒；headers 於 {tr.headers_at:.1f} 秒；"
        f"{newlines} 個保活換行；最長靜默 {gap:.1f} 秒；{tokens} tokens；JSON 完整",
        elapsed=round(tr.finished_at, 1),
        headers_at=round(tr.headers_at, 1),
        keepalive_newlines=newlines,
        max_gap=round(gap, 1),
        completion_tokens=tokens,
    )


def judge_stream(tr: TimedResponse, options: HealthOptions) -> Outcome:
    if tr.exception is not None:
        return failed(f"連線中斷：{tr.exception}（{tr.finished_at:.1f} 秒）")
    if tr.status != 200:
        return failed(f"HTTP {tr.status}（預期 200）", status=tr.status)
    if tr.finished_at <= options.keepalive_after:
        return _untriggered(tr, options)
    info = parse_sse(tr.chunks)
    limit = options.keepalive_interval + options.keepalive_slack
    assert tr.headers_at is not None
    # 只檢查上限：上游若立刻回 headers，串流 headers 早到是正常的；
    # 晚過保活時間點加容許值才算保活沒有送出（排隊請求已在 judge_combo 平移成 0）
    high = options.keepalive_after + options.keepalive_slack
    if tr.headers_at > high:
        return failed(
            f"200 headers 在 {tr.headers_at:.1f} 秒到達，預期最晚 {high:g} 秒"
            "（保活沒有送出）",
            headers_at=round(tr.headers_at, 1),
        )
    gap = _max_gap([tr.headers_at, *(chunk.at for chunk in tr.chunks)])
    if gap > limit:
        return failed(
            f"兩次收到資料最長間隔 {gap:.1f} 秒，超過 {limit:g} 秒",
            max_gap=round(gap, 1),
        )
    if info.error:
        return failed('串流中出現 data: {"error"')
    if not info.done:
        return failed("沒有收到 data: [DONE]")
    if info.finish_reason is None:
        return failed("沒有 finish_reason")
    first = info.first_token_at
    if first is None:
        return failed("沒有收到任何內容 token（content／reasoning_content／reasoning 皆為空）")
    # 後端在保活時間點只先送 headers，約 keepalive_interval 秒後才送第一個註解；
    # 以 headers 為基準：距離 headers 已超過間隔加容許值時，才要求首字前已有註解
    if first - tr.headers_at > limit:
        early = [t for t in info.keepalive_at if t < first]
        if not early:
            return failed(
                f"首字在 {first:.1f} 秒才出現，距離 headers 已 {first - tr.headers_at:.1f} 秒，"
                "但之前沒有收到 ': keep-alive'",
                first_token_at=round(first, 1),
            )
    return passed(
        f"耗時 {tr.finished_at:.0f} 秒；headers 於 {tr.headers_at:.1f} 秒；首字 {first:.1f} 秒；"
        f"{len(info.keepalive_at)} 個 SSE 註解；最長靜默 {gap:.1f} 秒；"
        f"finish_reason={info.finish_reason}；收到 [DONE]",
        elapsed=round(tr.finished_at, 1),
        headers_at=round(tr.headers_at, 1),
        first_token_at=round(first, 1),
        keepalive_comments=len(info.keepalive_at),
        max_gap=round(gap, 1),
        finish_reason=info.finish_reason,
    )


def combine(*outcomes: Outcome) -> Outcome:
    """任一 FAIL → FAIL；否則有 PASS → PASS；全部 SKIP → SKIP。"""
    evidence = "；".join(o.evidence for o in outcomes)
    if any(o.status == "FAIL" for o in outcomes):
        return failed(evidence)
    if any(o.status == "PASS" for o in outcomes):
        return passed(evidence)
    return skipped(evidence)


# ── 校準 ────────────────────────────────────────────────────
@dataclass(frozen=True)
class Calibration:
    model: str
    tokens_per_second: float
    ttft: float
    max_tokens: int


def estimate_max_tokens(tokens_per_second: float, seconds: float) -> int:
    return math.ceil(seconds * tokens_per_second * TOKENS_MARGIN)


async def _any_clean_key(ctx: HealthContext) -> tuple[Credential, AccountStatus]:
    return await ctx.clean_credential(lambda _status: True)


async def _measure(ctx: HealthContext, model: str) -> Calibration | Outcome:
    credential, _ = await _any_clean_key(ctx)
    ctx.mark_used(credential)
    tr = await timed_request(
        ctx.client,
        ctx.proxy_url,
        credential,
        chat_payload(
            model, max_tokens=CALIBRATION_TOKENS, stream=True, prompt=LONG_PROMPT
        ),
    )
    if tr.status != 200:
        return failed(f"校準請求 {model} 回 {tr.status or tr.exception}")
    info = parse_sse(tr.chunks)
    count = info.completion_tokens or info.tokens
    if info.first_token_at is None or count < MIN_CALIBRATION_TOKENS:
        return skipped(f"{model} 校準回覆太短（{count} tokens），無法估算速度")
    span = tr.finished_at - info.first_token_at
    if span <= 0:
        return skipped(f"{model} 校準時間為 0，無法估算速度")
    tps = (count - 1) / span
    return Calibration(
        model,
        tps,
        info.first_token_at,
        estimate_max_tokens(tps, ctx.options.long_seconds),
    )


def _candidate_models(ctx: HealthContext) -> list[str]:
    if ctx.options.long_model:
        return [ctx.options.long_model]
    status = next(
        (
            s
            for s in ctx.statuses.values()
            if not s.is_admin and ctx.available_limited_models(s)
        ),
        None,
    )
    models = (
        [m.model for m in ctx.available_limited_models(status)] if status else []
    )
    if not models and ctx.models:
        models = [ctx.models[0]]
    return models


async def _measure_all(
    ctx: HealthContext,
) -> tuple[list[Calibration], list[Outcome], list[str]]:
    """量每個候選模型一次，成功與失敗都快取在 ctx.shared，後續檢查不再重送請求。"""
    cached = ctx.shared.get("calibration_measurements")
    if cached is not None:
        return cached
    models = _candidate_models(ctx)
    measured: list[Calibration] = []
    failures: list[Outcome] = []
    for model in models:
        result = await _measure(ctx, model)
        if isinstance(result, Calibration):
            measured.append(result)
        else:
            failures.append(result)
    result_tuple = (measured, failures, models)
    ctx.shared["calibration_measurements"] = result_tuple
    return result_tuple


def _no_measurement_outcome(failures: list[Outcome]) -> Outcome:
    """沒有任何模型量到速度：只要有真正的請求失敗就回 FAIL，否則回 SKIP。"""
    detail = "；".join(f.evidence for f in failures)
    if any(f.status == "FAIL" for f in failures):
        return failed(f"校準失敗：{detail}" if detail else "校準失敗")
    if detail:
        return skipped(f"所有候選模型都無法校準：{detail}")
    return skipped("所有候選模型都無法校準")


async def _slowest_calibration(ctx: HealthContext) -> Calibration | Outcome:
    """只取量到的最慢模型，不檢查 long_tokens_cap（只用模型名稱的檢查用）。"""
    measured, failures, models = await _measure_all(ctx)
    if not models:
        return skipped("沒有可用於保活檢查的模型")
    if not measured:
        return _no_measurement_outcome(failures)
    return min(measured, key=lambda item: item.tokens_per_second)


async def calibrate(ctx: HealthContext) -> Calibration | Outcome:
    """量出要測的模型的速度；沒指定模型時量每個有限模型，取最慢者（最容易跨過 30 秒）。"""
    cached = ctx.shared.get("calibration")
    if cached is not None:
        return cached
    measured, failures, models = await _measure_all(ctx)
    if not models:
        return skipped("沒有可用於保活檢查的模型")
    if not measured:
        return _no_measurement_outcome(failures)
    chosen = min(measured, key=lambda item: item.tokens_per_second)
    if chosen.max_tokens > ctx.options.long_tokens_cap:
        outcome = skipped(
            f"{chosen.model} 約 {chosen.tokens_per_second:.0f} tokens/秒，要生成 "
            f"{ctx.options.long_seconds:g} 秒需要 {chosen.max_tokens} tokens，超過上限 "
            f"{ctx.options.long_tokens_cap}（模型太快或上限太低；調高 --long-tokens-cap）",
            tokens_per_second=round(chosen.tokens_per_second, 1),
        )
        if failures:
            outcome.warnings = [f.evidence for f in failures]
        return outcome
    ctx.shared["calibration"] = chosen
    ctx.shared["calibrations"] = {m.model: m for m in measured}
    if failures:
        ctx.shared["calibration_warnings"] = [f.evidence for f in failures]
    return chosen


async def check_calibrate(ctx: HealthContext) -> Outcome:
    result = await calibrate(ctx)
    if isinstance(result, Outcome):
        return result
    others = ctx.shared.get("calibrations", {})
    outcome = passed(
        f"{result.model}：{result.tokens_per_second:.1f} tokens/秒、首字 {result.ttft:.1f} 秒；"
        f"生成 {ctx.options.long_seconds:g} 秒需約 {result.max_tokens} tokens"
        + (f"（共量測 {len(others)} 個模型，取最慢者）" if len(others) > 1 else ""),
        model=result.model,
        tokens_per_second=round(result.tokens_per_second, 2),
        max_tokens=result.max_tokens,
    )
    warnings = ctx.shared.get("calibration_warnings")
    if warnings:
        outcome.warnings = list(warnings)
    return outcome


# ── 長生成 ──────────────────────────────────────────────────
async def _long_request(
    ctx: HealthContext,
    *,
    stream: bool,
    prompt: str = LONG_PROMPT,
    max_tokens: int | None = None,
    model: str | None = None,
    enforce_cap: bool = True,
) -> TimedResponse | Outcome:
    # enforce_cap=False 時只用校準出的模型名稱（例如長 prompt 自帶 max_tokens）
    calibration = await calibrate(ctx) if enforce_cap else await _slowest_calibration(ctx)
    if isinstance(calibration, Outcome):
        return calibration
    try:
        credential, _ = await _any_clean_key(ctx)
    except NoEligibleKey:
        return skipped("沒有可用的金鑰")
    ctx.mark_used(credential)
    payload = chat_payload(
        model or calibration.model,
        max_tokens=max_tokens or calibration.max_tokens,
        stream=stream,
        prompt=prompt,
    )
    return await timed_request(ctx.client, ctx.proxy_url, credential, payload)


async def check_nonstream(ctx: HealthContext) -> Outcome:
    result = await _long_request(ctx, stream=False)
    if isinstance(result, Outcome):
        return result
    return judge_nonstream(result, ctx.options)


async def check_stream(ctx: HealthContext) -> Outcome:
    result = await _long_request(ctx, stream=True)
    if isinstance(result, Outcome):
        return result
    return judge_stream(result, ctx.options)


def _long_prompt_text(prompt_tokens: int) -> str:
    """「hello 」重複次數：扣掉回覆 token 與聊天範本／隨機前綴的固定餘裕。"""
    repeats = max(
        1, prompt_tokens - LONG_PROMPT_REPLY_TOKENS - LONG_PROMPT_MARGIN_TOKENS
    )
    return "hello " * repeats


# ── 長 prompt ───────────────────────────────────────────────
async def check_long_prompt(ctx: HealthContext) -> Outcome:
    if ctx.options.prompt_tokens is None:
        return skipped(
            "沒有給 --prompt-tokens（約 max_model_len 的 prompt token 數；"
            "會預留回覆與聊天範本的 token）"
        )
    prompt = _long_prompt_text(ctx.options.prompt_tokens)
    outcomes: list[Outcome] = []
    for stream in (True, False):
        result = await _long_request(
            ctx,
            stream=stream,
            prompt=prompt,
            max_tokens=LONG_PROMPT_REPLY_TOKENS,
            enforce_cap=False,
        )
        if isinstance(result, Outcome):
            return result
        judge = judge_stream if stream else judge_nonstream
        outcome = judge(result, ctx.options)
        outcome.evidence = f"{'串流' if stream else '非串流'}：{outcome.evidence}"
        outcomes.append(outcome)
    return combine(*outcomes)


# ── 斷線 ────────────────────────────────────────────────────
async def check_disconnect(ctx: HealthContext) -> Outcome:
    # 斷線只用校準出的模型名稱與 min(cap, 512)，不需長生成的 token 上限
    calibration = await _slowest_calibration(ctx)
    if isinstance(calibration, Outcome):
        return calibration
    credential, _ = await _any_clean_key(ctx)
    ctx.mark_used(credential)
    tr = await timed_request(
        ctx.client,
        ctx.proxy_url,
        credential,
        chat_payload(
            calibration.model,
            max_tokens=min(ctx.options.long_tokens_cap, 512),
            stream=True,
            prompt=LONG_PROMPT,
        ),
        stop_when=has_token,
    )
    if tr.status != 200:
        return failed(f"HTTP {tr.status or tr.exception}（預期 200）")
    if not tr.aborted:
        return skipped("回應在第一個 token 前或同時就結束了，無法測斷線")
    deadline = ctx.clock() + DISCONNECT_SETTLE_SECONDS
    while True:
        status = await read_status(ctx.client, ctx.proxy_url, credential)
        if status.in_progress == 0:
            break
        if ctx.clock() >= deadline:
            return failed(
                f"斷線後 {DISCONNECT_SETTLE_SECONDS:g} 秒 in_progress 仍是 {status.in_progress}"
            )
        await ctx.sleep(DISCONNECT_POLL_SECONDS)
    usage = await ctx.client.get(
        f"{ctx.proxy_url}/usage/my",
        headers={
            "Authorization": f"Bearer {credential.value}",
            "Accept": "application/json",
        },
    )
    if usage.status_code >= 500:
        return failed(f"斷線後 /usage/my 回 {usage.status_code}")
    return passed(
        f"第一個 token 後斷線，in_progress 歸 0、/usage/my 回 {usage.status_code}"
        "（vLLM 是否 abort 需手動確認）",
    )


CHECKS = (
    Check(
        "keepalive.calibrate",
        "keepalive",
        check_calibrate,
        "量出模型 tokens/秒與首字時間，算出生成 --long-seconds 秒要的 max_tokens",
        "1–N 個短請求",
        plan=lambda ctx: (
            "每個有限模型 1 個 256 tokens 的串流請求（--long-model 則只量 1 個）"
        ),
    ),
    Check(
        "keepalive.nonstream",
        "keepalive",
        check_nonstream,
        "非串流長生成：30 秒後送 200 headers、每 15 秒換行、JSON 完整",
        "1（長）",
        plan=lambda ctx: f"1 個非串流長請求（約 {ctx.options.long_seconds:g} 秒）",
    ),
    Check(
        "keepalive.stream",
        "keepalive",
        check_stream,
        "串流長生成：任兩次收到資料 ≤ 23 秒、[DONE]、finish_reason",
        "1（長）",
        plan=lambda ctx: f"1 個串流長請求（約 {ctx.options.long_seconds:g} 秒）",
    ),
    Check(
        "keepalive.long-prompt",
        "keepalive",
        check_long_prompt,
        "近 max_model_len 的長 prompt，串流與非串流各一（需 --prompt-tokens）",
        "2（長 prompt）",
        profiles=frozenset({"full"}),
        plan=lambda ctx: "串流與非串流各 1 個長 prompt 請求",
    ),
    Check(
        "keepalive.disconnect",
        "keepalive",
        check_disconnect,
        "串流第一個 token 後斷線：5 秒內 in_progress 歸 0",
        "1",
        profiles=frozenset({"full"}),
        plan=lambda ctx: "1 個串流請求，第一個 token 後斷線",
    ),
)
