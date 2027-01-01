"""保活檢查的離線測試：用縮小後的時間（0.3／0.15 秒）驗證判定。"""

from __future__ import annotations

import json
import time

import httpx
from ai_api_live import health_cli
from ai_api_live import keepalive_checks as kc
from ai_api_live.checks import FAIL, PASS, SKIP
from ai_api_live.core import Credential
from ai_api_live.probe import (
    LONG_PROMPT,
    Chunk,
    TimedResponse,
    chat_payload,
    timed_request,
)
from ai_api_live.settings import HealthOptions
from fake_ai_api import FakeAccount, FullProxy, KeepaliveProxy
from health_support import make_ctx

SCALED = {
    "keepalive_after": 0.3,
    "keepalive_interval": 0.15,
    "headers_early": 0.1,
    "keepalive_slack": 0.25,
    "long_seconds": 0.6,
    "long_tokens_cap": 4096,
}


def proxy(scenario="ok", n=4, **kwargs):
    kwargs.setdefault("limits", {"model-a": 20, "model-b": 10})
    px = KeepaliveProxy(keys={}, scenario=scenario, **kwargs)
    from fake_ai_api import FakeAccount

    px.keys = {f"ccai_key{i}": FakeAccount() for i in range(1, n + 1)}
    return px


async def run(check, px, **options):
    ctx = make_ctx(px, **{**SCALED, **options})
    await ctx.refresh_statuses()
    return await check(ctx), ctx


# ── 非串流 ──────────────────────────────────────────────────
async def test_nonstream_passes_with_delayed_headers_and_newlines():
    outcome, _ = await run(kc.check_nonstream, proxy("ok"))
    assert outcome.status == PASS, outcome.evidence
    assert outcome.details["keepalive_newlines"] >= 2
    assert 0.2 <= outcome.details["headers_at"] <= 0.55


async def test_nonstream_fails_when_nothing_is_sent_until_the_end():
    outcome, _ = await run(kc.check_nonstream, proxy("no_keepalive"))
    assert outcome.status == FAIL
    assert "headers" in outcome.evidence


async def test_nonstream_fails_when_keepalive_gap_is_too_long():
    outcome, _ = await run(kc.check_nonstream, proxy("gap", total=0.9))
    assert outcome.status == FAIL
    assert "間隔" in outcome.evidence


async def test_nonstream_fails_when_body_has_error_or_lacks_usage():
    for scenario in ("error_body", "no_usage"):
        outcome, _ = await run(kc.check_nonstream, proxy(scenario))
        assert outcome.status == FAIL, scenario


async def test_nonstream_skips_when_response_is_too_fast():
    outcome, _ = await run(kc.check_nonstream, proxy("fast"))
    assert outcome.status == SKIP
    assert "未觸發" in outcome.evidence


# ── 串流 ────────────────────────────────────────────────────
async def test_stream_passes_with_sse_comments_before_a_late_first_token():
    outcome, _ = await run(kc.check_stream, proxy("ok", total=1.0))
    assert outcome.status == PASS, outcome.evidence
    assert outcome.details["keepalive_comments"] >= 2


async def test_stream_fails_on_each_defect():
    for scenario in ("late_no_comment", "no_done", "error_event", "no_finish", "gap"):
        outcome, _ = await run(kc.check_stream, proxy(scenario, total=1.0))
        assert outcome.status == FAIL, scenario


async def test_stream_skips_when_response_is_too_fast():
    outcome, _ = await run(kc.check_stream, proxy("fast"))
    assert outcome.status == SKIP


# ── judge_stream：無內容 token、headers 時序與首字基準 ──────
def _sse_data(event) -> bytes:
    return b"data: " + json.dumps(event).encode() + b"\n\n"


def _sse_response(headers_at, events, finished):
    return TimedResponse(
        200, headers_at, tuple(Chunk(at, data) for at, data in events), finished
    )


def test_judge_stream_fails_when_no_content_token_arrives():
    options = HealthOptions(**SCALED)
    response = _sse_response(
        0.0,
        [
            (0.1, _sse_data({"choices": [{"delta": {}, "finish_reason": None}]})),
            (0.3, _sse_data({"choices": [{"delta": {}, "finish_reason": None}]})),
            (0.5, _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]})),
            (0.5, b"data: [DONE]\n\n"),
        ],
        0.6,
    )
    outcome = kc.judge_stream(response, options)
    assert outcome.status == FAIL
    assert "內容 token" in outcome.evidence


def test_judge_stream_passes_when_first_token_is_just_after_headers():
    # 真實門檻：headers 30.2 秒、首字 38 秒（保活時間點後約 8 秒），
    # 這時還沒到第一個註解的時機，不應判為沒有保活
    response = _sse_response(
        30.2,
        [
            (38.0, _sse_data({"choices": [{"delta": {"content": "x"}}]})),
            (38.5, _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]})),
            (38.5, b"data: [DONE]\n\n"),
        ],
        39.0,
    )
    outcome = kc.judge_stream(response, HealthOptions())
    assert outcome.status == PASS, outcome.evidence
    assert outcome.details["first_token_at"] == 38.0


def test_judge_stream_fails_when_first_token_is_far_from_headers_without_comment():
    options = HealthOptions(**SCALED)
    response = _sse_response(
        0.0,
        [
            (0.2, _sse_data({"choices": [{"delta": {}, "finish_reason": None}]})),
            (0.5, _sse_data({"choices": [{"delta": {"content": "x"}}]})),
            (0.55, _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]})),
            (0.55, b"data: [DONE]\n\n"),
        ],
        0.6,
    )
    outcome = kc.judge_stream(response, options)
    assert outcome.status == FAIL
    assert "keep-alive" in outcome.evidence


def test_judge_stream_fails_when_headers_arrive_far_late():
    # 預設門檻：headers 100 秒才到，即使之後首字與結束都正常，仍是保活沒有送出
    response = _sse_response(
        100.0,
        [
            (100.1, _sse_data({"choices": [{"delta": {"content": "x"}}]})),
            (100.2, _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]})),
            (100.2, b"data: [DONE]\n\n"),
        ],
        100.3,
    )
    outcome = kc.judge_stream(response, HealthOptions())
    assert outcome.status == FAIL, outcome.evidence
    assert "100.0" in outcome.evidence
    assert "38" in outcome.evidence
    assert "保活沒有送出" in outcome.evidence


def test_judge_stream_pins_headers_upper_boundary():
    def response_at(headers_at):
        return _sse_response(
            headers_at,
            [
                (headers_at + 0.5, _sse_data({"choices": [{"delta": {"content": "x"}}]})),
                (
                    headers_at + 0.6,
                    _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
                ),
                (headers_at + 0.6, b"data: [DONE]\n\n"),
            ],
            headers_at + 0.7,
        )

    options = HealthOptions()
    # headers 上限是 keepalive_after（30）+ keepalive_slack（8）= 38 秒
    assert options.keepalive_after + options.keepalive_slack == 38.0
    assert kc.judge_stream(response_at(38.0), options).status == PASS
    assert kc.judge_stream(response_at(38.1), options).status == FAIL


def test_judge_stream_passes_when_headers_arrive_early_with_comments():
    # headers 0.5 秒就到是正常情況（上游立刻回 headers），之後註解與內容
    # 正常時不應因 headers 早到而判 FAIL
    response = _sse_response(
        0.5,
        [
            (15.5, b": keep-alive\n\n"),
            (30.5, b": keep-alive\n\n"),
            (38.0, _sse_data({"choices": [{"delta": {"content": "x"}}]})),
            (38.5, _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]})),
            (38.5, b"data: [DONE]\n\n"),
        ],
        39.0,
    )
    outcome = kc.judge_stream(response, HealthOptions())
    assert outcome.status == PASS, outcome.evidence
    assert outcome.details["headers_at"] == 0.5


# ── 校準 ────────────────────────────────────────────────────
async def test_calibrate_estimates_tokens_from_measured_speed():
    outcome, ctx = await run(kc.check_calibrate, proxy("ok"))
    assert outcome.status == PASS, outcome.evidence
    chosen = ctx.shared["calibration"]
    assert chosen.tokens_per_second > 20
    assert chosen.max_tokens == kc.estimate_max_tokens(chosen.tokens_per_second, 0.6)


async def test_calibrate_measures_every_limited_model_and_picks_the_slowest():
    # model-a 每個校準 token 多睡幾次，量出來應比 model-b 慢。候選模型
    # 依上限排序時 model-b（10）排在 model-a（20）前面，所以取第一個
    # 或取最快者都會選錯，必須真的用 min(tokens_per_second)。
    px = proxy("ok", calibration_delay_repeats={"model-a": 4})
    outcome, ctx = await run(kc.check_calibrate, px)
    assert outcome.status == PASS
    assert set(ctx.shared["calibrations"]) == {"model-a", "model-b"}
    calibrations = ctx.shared["calibrations"]
    assert calibrations["model-a"].tokens_per_second < calibrations[
        "model-b"
    ].tokens_per_second
    assert ctx.shared["calibration"].model == "model-a"
    assert ctx.shared["calibration"] is calibrations["model-a"]


async def test_calibrate_respects_long_model_option():
    outcome, ctx = await run(kc.check_calibrate, proxy("ok"), long_model="model-a")
    assert outcome.status == PASS
    assert set(ctx.shared["calibrations"]) == {"model-a"}


async def test_calibrate_skips_model_missing_from_models_catalogue():
    # status 有 old-model（N 最小），但 /models 沒有它：校準不應對它送請求
    px = proxy("ok", limits={"old-model": 5, "model-a": 20, "model-b": 10})
    requested: list[str] = []
    original = px.handler

    async def recording(request):
        if request.url.path.endswith("/chat/completions"):
            try:
                requested.append(json.loads(request.content)["model"])
            except (KeyError, TypeError, ValueError):
                pass
        return await original(request)

    px.handler = recording
    ctx = make_ctx(px, **SCALED)
    await ctx.refresh_statuses()
    ctx.models = ("model-a", "model-b")
    outcome = await kc.check_calibrate(ctx)
    assert outcome.status == PASS, outcome.evidence
    assert "old-model" not in requested
    assert set(requested) == {"model-a", "model-b"}
    assert "old-model" not in ctx.shared["calibrations"]


async def test_candidate_models_falls_back_when_all_limited_are_offline():
    # 全部有限模型都不在 /models 時，沿用 ctx.models[0] 當唯一候選
    px = proxy("ok", limits={"old-model": 5, "old-other": 10})
    requested: list[str] = []
    original = px.handler

    async def recording(request):
        if request.url.path.endswith("/chat/completions"):
            try:
                requested.append(json.loads(request.content)["model"])
            except (KeyError, TypeError, ValueError):
                pass
        return await original(request)

    px.handler = recording
    ctx = make_ctx(px, **SCALED)
    await ctx.refresh_statuses()
    ctx.models = ("fallback-model",)
    outcome = await kc.check_calibrate(ctx)
    assert outcome.status == PASS, outcome.evidence
    assert requested == ["fallback-model"]


async def test_calibrate_skips_when_tokens_needed_exceed_the_cap():
    outcome, _ = await run(kc.check_calibrate, proxy("ok"), long_tokens_cap=10)
    assert outcome.status == SKIP
    assert "太快" in outcome.evidence


async def test_calibrate_skips_when_calibration_reply_is_too_short():
    outcome, _ = await run(kc.check_calibrate, proxy("ok", calibration_tokens=3))
    assert outcome.status == SKIP


async def test_calibrate_fails_when_all_models_fail(monkeypatch):
    ctx = make_ctx(proxy("ok"), **SCALED)
    await ctx.refresh_statuses()

    async def fail_measure(_ctx, model):
        return kc.failed(f"校準請求 {model} 回 502")

    monkeypatch.setattr(kc, "_measure", fail_measure)
    outcome = await kc.check_calibrate(ctx)
    assert outcome.status == FAIL, outcome.evidence
    assert "model-a" in outcome.evidence and "model-b" in outcome.evidence


async def test_calibrate_passes_with_warning_when_one_model_fails(monkeypatch):
    ctx = make_ctx(proxy("ok"), **SCALED)
    await ctx.refresh_statuses()

    async def partial_measure(_ctx, model):
        if model == "model-a":
            return kc.failed("校準請求 model-a 回 502")
        return kc.Calibration(
            model, 50.0, 0.1, kc.estimate_max_tokens(50.0, SCALED["long_seconds"])
        )

    monkeypatch.setattr(kc, "_measure", partial_measure)
    outcome = await kc.check_calibrate(ctx)
    assert outcome.status == PASS, outcome.evidence
    assert ctx.shared["calibration"].model == "model-b"
    assert any("model-a" in warning for warning in outcome.warnings)


async def test_calibrate_does_not_remeasure_after_failure(monkeypatch):
    ctx = make_ctx(proxy("ok"), **SCALED)
    await ctx.refresh_statuses()
    calls: list[str] = []

    async def fail_measure(_ctx, model):
        calls.append(model)
        return kc.failed(f"校準請求 {model} 回 502")

    monkeypatch.setattr(kc, "_measure", fail_measure)
    first = await kc.check_calibrate(ctx)
    second = await kc.check_calibrate(ctx)
    assert first.status == FAIL and second.status == FAIL
    assert len(calls) == 2, calls


async def test_nonstream_still_skips_when_tokens_needed_exceed_the_cap():
    outcome, _ = await run(kc.check_nonstream, proxy("ok"), long_tokens_cap=10)
    assert outcome.status == SKIP


async def _full_proxy_post(px, payload):
    started = time.perf_counter()
    async with httpx.AsyncClient(transport=px.transport(), timeout=5.0) as client:
        response = await client.post(
            "https://campus.example/api/v1/ai-proxy/chat/completions",
            json=payload,
            headers={"Authorization": "Bearer ccai_key1"},
        )
    return time.perf_counter() - started, response


def _full_proxy():
    return FullProxy(
        keys={"ccai_key1": FakeAccount()},
        limits={"model-a": 20, "model-b": 10},
        scenario="ok",
        after=0.3,
        interval=0.15,
        total=0.9,
        generation_delay=0.05,
    )


async def test_full_proxy_routes_long_prompts_by_prompt_not_max_tokens():
    # Windows 上校準量到的速度約 64 tokens/秒，long_seconds=0.6 換算
    # 出約 50 tokens；分流若看 max_tokens 門檻，這個長請求會誤走短
    # 生成（0.05 秒），保活檢查就判成未觸發。依 prompt 分流時，
    # 非串流應等 0.3 秒的保活 headers 且回縮時情境的 usage。
    px = _full_proxy()
    elapsed, response = await _full_proxy_post(
        px,
        chat_payload("model-a", max_tokens=50, stream=False, prompt=LONG_PROMPT),
    )
    assert response.status_code == 200
    assert elapsed >= 0.3
    assert json.loads(response.content.lstrip())["usage"]["completion_tokens"] == 100

    # 串流長請求同樣依 prompt 走保活情境，收到 SSE 註解。
    px = _full_proxy()
    elapsed, response = await _full_proxy_post(
        px,
        chat_payload("model-a", max_tokens=50, stream=True, prompt=LONG_PROMPT),
    )
    assert response.status_code == 200
    assert elapsed >= 0.3
    assert b": keep-alive" in response.content

    # 長 prompt（hello 重複，max_tokens 48）也走保活情境，不是短生成。
    px = _full_proxy()
    elapsed, response = await _full_proxy_post(
        px, chat_payload("model-a", max_tokens=48, stream=False, prompt="hello ")
    )
    assert response.status_code == 200
    assert elapsed >= 0.3
    assert json.loads(response.content.lstrip())["usage"]["completion_tokens"] == 100

    # 校準請求（max_tokens 256）仍走校準串流：finish_reason 為 length。
    px = _full_proxy()
    _, response = await _full_proxy_post(
        px,
        chat_payload("model-a", max_tokens=256, stream=True, prompt=LONG_PROMPT),
    )
    assert b'"finish_reason": "length"' in response.content

    # 預設短 prompt 仍走短生成：usage 的 completion_tokens 是 1。
    px = _full_proxy()
    elapsed, response = await _full_proxy_post(
        px, chat_payload("model-a", max_tokens=1, stream=False)
    )
    assert response.status_code == 200
    assert elapsed < 0.3
    assert json.loads(response.content)["usage"]["completion_tokens"] == 1


# ── 長 prompt ───────────────────────────────────────────────
async def test_long_prompt_skips_without_prompt_tokens_and_passes_with_them():
    outcome, _ = await run(kc.check_long_prompt, proxy("ok", total=1.0))
    assert outcome.status == SKIP and "--prompt-tokens" in outcome.evidence
    outcome, _ = await run(
        kc.check_long_prompt, proxy("ok", total=1.0), prompt_tokens=50
    )
    assert outcome.status == PASS, outcome.evidence
    assert "串流" in outcome.evidence and "非串流" in outcome.evidence


async def test_long_prompt_not_blocked_by_long_tokens_cap():
    outcome, _ = await run(
        kc.check_long_prompt,
        proxy("ok", total=1.0),
        prompt_tokens=50,
        long_tokens_cap=10,
    )
    assert outcome.status == PASS, outcome.evidence


def test_long_prompt_text_reserves_reply_and_template_tokens():
    assert kc._long_prompt_text(24576) == "hello " * (24576 - 48 - 128)
    assert kc._long_prompt_text(1000).count("hello ") == 1000 - 48 - 128
    assert kc._long_prompt_text(50) == "hello "


# ── 斷線 ────────────────────────────────────────────────────
async def test_disconnect_not_blocked_by_long_tokens_cap():
    outcome, _ = await run(kc.check_disconnect, proxy("endless"), long_tokens_cap=10)
    assert outcome.status == PASS, outcome.evidence


async def test_disconnect_releases_the_seat():
    px = proxy("endless")
    outcome, _ = await run(kc.check_disconnect, px)
    assert outcome.status == PASS, outcome.evidence
    assert all(a.in_progress == 0 for a in px.keys.values())


async def test_disconnect_fails_when_in_progress_is_not_released():
    px = proxy("endless", bugs={"leak_in_progress"})
    outcome, _ = await run(kc.check_disconnect, px)
    assert outcome.status == FAIL


# ── 判定函式與讀取器 ────────────────────────────────────────
def _response(
    headers_at, chunk_times, finished, body=b'{"usage":{"completion_tokens":1}}'
):
    chunks = [Chunk(t, b"\n") for t in chunk_times] + [Chunk(finished, body)]
    return TimedResponse(200, headers_at, tuple(chunks), finished)


def test_judge_nonstream_uses_real_thresholds_30_and_15():
    options = HealthOptions()
    good = _response(30.2, [45.2, 60.2], 62.0)
    assert kc.judge_nonstream(good, options).status == PASS
    assert kc.judge_nonstream(_response(80.0, [], 80.0), options).status == FAIL
    assert kc.judge_nonstream(_response(30.2, [], 80.0), options).status == FAIL
    assert kc.judge_nonstream(_response(1.0, [], 20.0), options).status == SKIP
    assert (
        kc.judge_nonstream(
            _response(30.2, [45.2, 60.2], 62.0, b"{not json"), options
        ).status
        == FAIL
    )


def test_judge_nonstream_pins_interval_and_header_boundaries():
    # 預設間隔上限是 keepalive_interval（15）+ keepalive_slack（8）= 23
    # 秒，headers 應落在 keepalive_after（30）- 2 到 + 8 秒。只用 15 秒
    # 與約 50 秒的樣本守不住：把間隔誤改成 30 秒（上限 38）仍全數通過。
    options = HealthOptions()
    assert options.keepalive_after == 30.0
    assert options.keepalive_interval == 15.0
    assert options.headers_early == 2.0
    assert options.keepalive_slack == 8.0
    # 最長間隔 22 秒 PASS、24 秒 FAIL（上限 23）。
    assert kc.judge_nonstream(_response(30.2, [52.2], 53.0), options).status == PASS
    assert kc.judge_nonstream(_response(30.2, [54.2], 55.0), options).status == FAIL
    # headers 28 秒（30 - 2）PASS、27 秒 FAIL；38 秒（30 + 8）PASS、
    # 38.1 秒 FAIL；37 秒 PASS、39 秒 FAIL。
    assert kc.judge_nonstream(_response(28.0, [43.0], 44.0), options).status == PASS
    assert kc.judge_nonstream(_response(27.0, [42.0], 43.0), options).status == FAIL
    assert kc.judge_nonstream(_response(37.0, [52.0], 53.0), options).status == PASS
    assert kc.judge_nonstream(_response(38.0, [53.0], 54.0), options).status == PASS
    assert kc.judge_nonstream(_response(38.1, [53.1], 54.1), options).status == FAIL
    assert kc.judge_nonstream(_response(39.0, [54.0], 55.0), options).status == FAIL


def test_judge_stream_pins_interval_boundary():
    def stream_response(headers_at, comment_at):
        return _sse_response(
            headers_at,
            [
                (comment_at, b": keep-alive\n\n"),
                (
                    comment_at + 1.0,
                    _sse_data({"choices": [{"delta": {"content": "x"}}]}),
                ),
                (
                    comment_at + 1.5,
                    _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
                ),
                (comment_at + 1.5, b"data: [DONE]\n\n"),
            ],
            comment_at + 2.0,
        )

    options = HealthOptions()
    assert kc.judge_stream(stream_response(30.2, 52.2), options).status == PASS
    assert kc.judge_stream(stream_response(30.2, 54.2), options).status == FAIL


def test_default_keepalive_thresholds_match_backend_relay_service():
    import re
    from pathlib import Path

    from ai_api_live.settings import (
        KEEPALIVE_AFTER_SECONDS,
        KEEPALIVE_INTERVAL_SECONDS,
    )

    text = (
        Path(__file__).resolve().parents[3]
        / "backend"
        / "app"
        / "services"
        / "llm_gateway"
        / "relay_service.py"
    ).read_text(encoding="utf-8")
    after = float(
        re.search(
            r"^AI_PROXY_KEEPALIVE_AFTER_SECONDS\s*=\s*([0-9.]+)", text, re.MULTILINE
        ).group(1)
    )
    interval = float(
        re.search(
            r"^AI_PROXY_KEEPALIVE_INTERVAL_SECONDS\s*=\s*([0-9.]+)", text, re.MULTILINE
        ).group(1)
    )
    options = HealthOptions()
    assert after == KEEPALIVE_AFTER_SECONDS == options.keepalive_after
    assert interval == KEEPALIVE_INTERVAL_SECONDS == options.keepalive_interval


def test_default_long_tokens_cap_covers_full_duration_at_30_tokens_per_second():
    assert HealthOptions().long_tokens_cap == 16384
    assert (
        kc.estimate_max_tokens(30, health_cli.FULL_LONG_SECONDS)
        <= HealthOptions().long_tokens_cap
    )


def test_cli_long_tokens_cap_default_matches_health_options():
    args = health_cli.build_parser().parse_args([])
    assert args.long_tokens_cap == HealthOptions().long_tokens_cap


async def test_timed_request_separates_header_time_from_chunk_times():
    px = proxy("ok")
    ctx = make_ctx(px, **SCALED)
    tr = await timed_request(
        ctx.client,
        ctx.proxy_url,
        Credential(1, "ccai_key1"),
        chat_payload("model-a", max_tokens=10, stream=False),
    )
    assert tr.status == 200
    assert 0.25 <= tr.headers_at <= 0.7
    assert len(tr.chunks) >= 3
    assert json.loads(tr.raw.lstrip())["usage"]["completion_tokens"] == 100


def test_parse_sse_handles_lines_split_across_chunks():
    chunks = (
        Chunk(0.1, b": keep-al"),
        Chunk(0.2, b'ive\n\ndata: {"choices":[{"delta":{"con'),
        Chunk(0.9, b'tent":"hi"}}]}\n\ndata: [DONE]\n\n'),
    )
    info = kc.parse_sse(chunks)
    assert info.keepalive_at == (0.2,)
    assert info.first_token_at == 0.9
    assert info.done
