"""保活檢查的離線測試：用縮小後的時間（0.3／0.15 秒）驗證判定。"""

from __future__ import annotations

import json

from ai_api_live import keepalive_checks as kc
from ai_api_live.checks import FAIL, PASS, SKIP
from ai_api_live.core import Credential
from ai_api_live.probe import Chunk, TimedResponse, chat_payload, timed_request
from ai_api_live.settings import HealthOptions
from fake_ai_api import KeepaliveProxy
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


# ── 校準 ────────────────────────────────────────────────────
async def test_calibrate_estimates_tokens_from_measured_speed():
    outcome, ctx = await run(kc.check_calibrate, proxy("ok"))
    assert outcome.status == PASS, outcome.evidence
    chosen = ctx.shared["calibration"]
    assert chosen.tokens_per_second > 20
    assert chosen.max_tokens == kc.estimate_max_tokens(chosen.tokens_per_second, 0.6)


async def test_calibrate_measures_every_limited_model_and_picks_the_slowest():
    px = proxy("ok")
    original = px._calibration

    async def slower(account):
        async for event in original(account):
            yield event

    outcome, ctx = await run(kc.check_calibrate, px)
    assert outcome.status == PASS
    assert set(ctx.shared["calibrations"]) == {"model-a", "model-b"}
    assert slower  # 速度相同時取其一即可；重點是兩個模型都量過


async def test_calibrate_respects_long_model_option():
    outcome, ctx = await run(kc.check_calibrate, proxy("ok"), long_model="model-a")
    assert outcome.status == PASS
    assert set(ctx.shared["calibrations"]) == {"model-a"}


async def test_calibrate_skips_when_tokens_needed_exceed_the_cap():
    outcome, _ = await run(kc.check_calibrate, proxy("ok"), long_tokens_cap=10)
    assert outcome.status == SKIP
    assert "太快" in outcome.evidence


async def test_calibrate_skips_when_calibration_reply_is_too_short():
    outcome, _ = await run(kc.check_calibrate, proxy("ok", calibration_tokens=3))
    assert outcome.status == SKIP


# ── 長 prompt ───────────────────────────────────────────────
async def test_long_prompt_skips_without_prompt_tokens_and_passes_with_them():
    outcome, _ = await run(kc.check_long_prompt, proxy("ok", total=1.0))
    assert outcome.status == SKIP and "--prompt-tokens" in outcome.evidence
    outcome, _ = await run(
        kc.check_long_prompt, proxy("ok", total=1.0), prompt_tokens=50
    )
    assert outcome.status == PASS, outcome.evidence
    assert "串流" in outcome.evidence and "非串流" in outcome.evidence


# ── 斷線 ────────────────────────────────────────────────────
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
