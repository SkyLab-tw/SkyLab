"""AI API 轉發（relay_service）的純函式不變量：SSE 分行、串流結束判定、用量擷取、
Retry-After 與上游限流訊息的解析。

不開 HTTP client、不連 LiteLLM，也不寫用量；只呼叫不碰外部的輔助函式。
"""

from __future__ import annotations

import codecs
import copy
import json
import math
import re
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from typing import Any

import httpx
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from app.services.llm_gateway import relay_service as rs

# ── SSE 分行 ──────────────────────────────────────────────────────────────

line_endings = st.sampled_from(["\n", "\r", "\r\n"])
sse_text = st.lists(
    st.one_of(
        st.sampled_from(["\n", "\r", "\r\n", "data: ", "event: ", ":", " "]),
        st.characters(exclude_categories=("Cs",)),
    ),
    max_size=30,
).map("".join)


def _chunks(text: str, cuts: list[int]) -> list[str]:
    points = sorted({min(cut, len(text)) for cut in cuts})
    pieces, start = [], 0
    for point in points:
        pieces.append(text[start:point])
        start = point
    pieces.append(text[start:])
    return pieces


def _pop_all(pieces: list[str]) -> tuple[list[str], str]:
    lines: list[str] = []
    buffer = ""
    for piece in pieces:
        buffer += piece
        while parsed := rs.pop_sse_line(buffer):
            line, buffer = parsed
            lines.append(line)
    while parsed := rs.pop_sse_line(buffer, final=True):
        line, buffer = parsed
        lines.append(line)
    return lines, buffer


@given(text=sse_text, cuts=st.lists(st.integers(min_value=0, max_value=60), max_size=8))
def test_sse_lines_do_not_depend_on_chunk_boundaries(text: str, cuts: list[int]) -> None:
    """不論上游怎麼切塊，分出來的行與一次收完相同：CR、LF、CRLF 都是一個換行，
    CRLF 剛好被切在兩塊之間也只算一個。

    Regression: 6d4b7649 之前只認 ``\\n``，只用 CR 換行的串流整段黏成一行，
    結束事件與用量都讀不到。
    """
    segments = re.split(r"\r\n|\r|\n", text)
    expected = (segments[:-1], segments[-1])
    assert _pop_all([text]) == expected
    assert _pop_all(_chunks(text, cuts)) == expected


def test_pop_sse_line_scans_a_long_line_once_per_chunk() -> None:
    """960 KB 的單行分 4 KB 一塊餵進來：每塊都只找得到第一個換行就停，
    不可每塊都從頭逐字重掃整段緩衝（舊實作約 3 秒，這裡用 1 秒區分）。"""
    text = "a" * 960_000
    pieces = [text[i : i + 4096] for i in range(0, len(text), 4096)]
    started = time.perf_counter()
    buffer = ""
    for piece in pieces:
        buffer += piece
        assert rs.pop_sse_line(buffer) is None
    parsed = rs.pop_sse_line(buffer + "\n", final=True)
    elapsed = time.perf_counter() - started
    assert parsed == (text, "")
    assert elapsed < 1.0


@given(text=st.text(alphabet="ab\r", max_size=10))
def test_trailing_cr_waits_for_more_data_unless_final(text: str) -> None:
    """緩衝結尾是孤立的 CR 時先不切（下一塊可能是 LF），收尾時才當成換行。"""
    buffer = text + "\r"
    if "\r" not in text and "\n" not in text:
        assert rs.pop_sse_line(buffer) is None
        assert rs.pop_sse_line(buffer, final=True) == (text, "")


# ── 串流結束判定與用量 ────────────────────────────────────────────────────

_USAGE_CHUNK = st.builds(
    lambda prompt, completion: {
        "choices": [], "model": "m", "usage": {"prompt_tokens": prompt, "completion_tokens": completion}
    },
    st.integers(min_value=0, max_value=10**6),
    st.integers(min_value=0, max_value=10**6),
)
_DELTA_CHUNK = st.builds(
    lambda text: {"choices": [{"delta": {"content": text}}], "model": "m"},
    st.text(max_size=8),
)
_EVENT_PAYLOAD = st.one_of(
    _USAGE_CHUNK,
    _DELTA_CHUNK,
    st.sampled_from([
        {"type": "response.completed", "response": {"usage": {"input_tokens": 3, "output_tokens": 4}}},
        {"type": "response.failed"},
        {"type": "response.output_text.delta", "delta": "hi"},
        {"error": {"message": "boom"}},
    ]),
)


def _event(name: str | None, payload: Any, ending: str) -> str:
    data = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    lines = ([f"event: {name}"] if name else []) + [f"data: {data}"]
    return ending.join(lines) + ending + ending


events = st.builds(
    _event,
    st.one_of(st.none(), st.sampled_from(["response.completed", "error", "message", "response.failed"])),
    st.one_of(_EVENT_PAYLOAD, st.just("[DONE]"), st.just("{not json")),
    line_endings,
)
request_types = st.sampled_from(["chat_completion", "completion", "response"])


def _consume(raw: bytes, cuts: list[int], request_type: str) -> tuple[bool, bool, dict[str, Any]]:
    """照 ``stream_upstream_response`` 的讀法逐塊解碼、分行、更新狀態。"""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    terminal = rs.StreamTerminalState()
    usage: dict[str, Any] = {}
    buffer = ""
    points = sorted({min(cut, len(raw)) for cut in cuts})
    pieces, start = [], 0
    for point in points:
        pieces.append(raw[start:point])
        start = point
    pieces.append(raw[start:])
    for piece in pieces:
        buffer += decoder.decode(piece)
        while parsed := rs.pop_sse_line(buffer):
            line, buffer = parsed
            rs.update_stream_usage(line, usage)
            rs.update_stream_terminal(line, terminal, request_type=request_type)
    buffer += decoder.decode(b"", final=True)
    while parsed := rs.pop_sse_line(buffer, final=True):
        line, buffer = parsed
        rs.update_stream_usage(line, usage)
        rs.update_stream_terminal(line, terminal, request_type=request_type)
    if buffer:
        rs.update_stream_usage(buffer, usage)
        rs.update_stream_terminal(buffer, terminal, request_type=request_type)
    return terminal.completed, terminal.failed, usage


@settings(max_examples=150)
@given(
    stream=st.lists(events, max_size=5).map("".join),
    cuts=st.lists(st.integers(min_value=0, max_value=400), max_size=10),
    request_type=request_types,
)
def test_stream_outcome_and_usage_do_not_depend_on_chunking(
    stream: str, cuts: list[int], request_type: str
) -> None:
    """同一段 SSE 不論被切成幾塊（包含切在 UTF-8 字元或 CRLF 中間），
    判定的「完成／失敗」與擷取到的用量都和一次收完相同。"""
    raw = stream.encode("utf-8")
    assert _consume(raw, cuts, request_type) == _consume(raw, [], request_type)


@given(
    lines=st.lists(
        st.one_of(
            st.sampled_from(["data: [DONE]", "event: response.completed", "event: error",
                             'data: {"type":"response.completed"}', 'data: {"error":{}}']),
            st.text(max_size=10).map(lambda value: value.replace("\n", "").replace("\r", "")),
        ),
        max_size=10,
    ),
    request_type=request_types,
)
def test_stream_state_commits_only_at_event_boundaries(lines: list[str], request_type: str) -> None:
    """沒有遇到空行（事件結尾）之前，不論收到什麼都不會判定完成或失敗；
    一旦判定，之後的任何行都不會把它改回來。"""
    state = rs.StreamTerminalState()
    flags_seen: list[tuple[bool, bool]] = []
    for line in lines:
        before = (state.completed, state.failed)
        rs.update_stream_terminal(line, state, request_type=request_type)
        after = (state.completed, state.failed)
        if line != "":
            assert after == before
        assert (not before[0] or after[0]) and (not before[1] or after[1])
        flags_seen.append(after)
    assert all(flags == (False, False) for flags in flags_seen) or "" in lines


@given(count=st.integers(min_value=1, max_value=4), ending=line_endings)
def test_done_marker_never_completes_a_responses_stream(count: int, ending: str) -> None:
    """``[DONE]`` 只代表 chat／completions 串流結束；responses API 要等 response.completed。"""
    raw = (f"data: [DONE]{ending}{ending}" * count).encode()
    assert _consume(raw, [], "response")[0] is False
    assert _consume(raw, [], "chat_completion")[0] is True


# ── 用量擷取 ──────────────────────────────────────────────────────────────

json_values = st.recursive(
    st.one_of(st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False, allow_infinity=False), st.text(max_size=6)),
    lambda children: st.one_of(
        st.lists(children, max_size=3),
        st.dictionaries(
            st.sampled_from(["usage", "response", "model", "prompt_tokens", "completion_tokens",
                             "input_tokens", "output_tokens", "type", "delta", "choices", "text", "x"]),
            children,
            max_size=4,
        ),
    ),
    max_leaves=12,
)


@given(payload=json_values)
def test_usage_details_is_total_over_finite_json(payload: Any) -> None:
    """任何（不含無限大的）JSON 都擷取得出 (輸入, 輸出, 有沒有回報, 模型)，模型名稱不超過 255 字。"""
    input_tokens, output_tokens, reported, model = rs.usage_details(payload)
    assert isinstance(input_tokens, int) and isinstance(output_tokens, int)
    assert isinstance(reported, bool)
    assert model is None or (isinstance(model, str) and len(model) <= 255)
    assert isinstance(rs.stream_event_has_output(payload), bool)


@given(
    prompt=st.integers(min_value=0, max_value=10**9),
    completion=st.integers(min_value=0, max_value=10**9),
    nested=st.booleans(),
    names=st.sampled_from([("prompt_tokens", "completion_tokens"), ("input_tokens", "output_tokens")]),
    model=st.text(max_size=300),
)
def test_usage_details_reads_both_api_shapes(
    prompt: int, completion: int, nested: bool, names: tuple[str, str], model: str
) -> None:
    """chat／completions 的 prompt/completion_tokens 與 responses 的 input/output_tokens
    （含包在 ``response`` 裡的）讀出同樣的數字。"""
    body: dict[str, Any] = {"model": model, "usage": {names[0]: prompt, names[1]: completion}}
    payload = {"type": "response.completed", "response": body} if nested else body
    assert rs.usage_details(payload) == (prompt, completion, True, model[:255] or None)


@given(field=st.sampled_from(["prompt_tokens", "completion_tokens", "input_tokens", "output_tokens"]))
@example(field="prompt_tokens")
def test_usage_details_survives_overflowing_token_counts(field: str) -> None:
    """用量數字大到 JSON 解成無限大時，也要回 (0, 0, True, …) 而不是拋例外。

    ``usage_details`` 本身已攔 TypeError／ValueError 退回 0；同模組的
    ``record_usage_safely`` 寫著「Accounting must not turn a completed model response
    into an error」。但 ``json.loads('1e999')`` 是 ``inf``，``int(inf)`` 拋的是
    OverflowError：串流時會被當成 upstream_stream_error 中斷，非串流時整個請求失敗。
    """
    payload = json.loads('{"model": "m", "usage": {"' + field + '": 1e999}}')
    assert math.isinf(payload["usage"][field])
    assert rs.usage_details(payload) == (0, 0, True, "m")


# ── 串流請求參數 ──────────────────────────────────────────────────────────


@given(
    payload=st.dictionaries(
        st.sampled_from(["model", "stream", "messages", "stream_options", "x"]),
        st.one_of(st.none(), st.booleans(), st.text(max_size=4),
                  st.dictionaries(st.sampled_from(["include_usage", "y"]), st.booleans(), max_size=2)),
        max_size=4,
    ),
    endpoint=st.sampled_from(sorted(rs.GENERATION_ENDPOINTS)),
)
def test_stream_payload_only_asks_for_usage_and_never_mutates(
    payload: dict[str, Any], endpoint: str
) -> None:
    """chat／completions 串流一定帶 ``include_usage``（呼叫端明確關掉的保留）；
    其他端點原樣不動；不改呼叫端的 dict，套兩次與套一次相同。"""
    snapshot = copy.deepcopy(payload)
    updated = rs.stream_payload(payload, endpoint)
    assert payload == snapshot
    assert rs.stream_payload(updated, endpoint) == updated
    if endpoint not in {"chat/completions", "completions"}:
        assert updated is payload
        return
    assert {k: v for k, v in updated.items() if k != "stream_options"} == {
        k: v for k, v in payload.items() if k != "stream_options"
    }
    options = updated["stream_options"]
    original = payload.get("stream_options")
    if isinstance(original, dict) and "include_usage" in original:
        assert options["include_usage"] == original["include_usage"]
    else:
        assert options["include_usage"] is True


@given(
    headers=st.dictionaries(
        st.sampled_from(["content-type", "Content-Length", "host", "x-request-id", "retry-after",
                         "server", "set-cookie", "openai-processing-ms", "x-litellm-key", "Retry-After"]),
        st.text(alphabet=st.characters(min_codepoint=0x20, max_codepoint=0x7E), max_size=8),
        max_size=6,
    )
)
def test_only_allowlisted_response_headers_are_forwarded(headers: dict[str, str]) -> None:
    """轉給呼叫端的回應標頭只會是白名單裡的幾個，值原樣保留（大小寫不拘）。"""
    upstream = httpx.Headers(headers)
    forwarded = rs.response_headers(upstream)
    assert set(forwarded) <= set(rs._RESPONSE_HEADER_ALLOWLIST)
    for name, value in forwarded.items():
        assert upstream[name] == value
    for name in rs._RESPONSE_HEADER_ALLOWLIST:
        assert (name in forwarded) == (name in upstream)


# ── Retry-After 與上游限流訊息 ────────────────────────────────────────────


@given(value=st.one_of(st.none(), st.text(max_size=40)))
def test_retry_after_is_never_negative_or_infinite(value: str | None) -> None:
    """任何 Retry-After 值都解析成 None 或有限、非負的秒數，不會拋例外。"""
    seconds = rs.retry_after_seconds(value)
    assert seconds is None or (math.isfinite(seconds) and seconds >= 0)


@given(seconds=st.floats(allow_nan=True, allow_infinity=True))
def test_numeric_retry_after_keeps_valid_seconds(seconds: float) -> None:
    """數字型的 Retry-After：有限且非負就原樣採用，負數、無限大、NaN 一律不採用。"""
    parsed = rs.retry_after_seconds(repr(seconds))
    if math.isfinite(seconds) and seconds >= 0:
        assert parsed == seconds
    else:
        assert parsed is None


@given(offset=st.integers(min_value=-10**6, max_value=10**6))
def test_http_date_retry_after_counts_down_from_now(offset: int) -> None:
    """HTTP 日期格式的 Retry-After 換成距今秒數；已經過去的日期是 0。"""
    target = datetime.now(UTC).replace(microsecond=0) + timedelta(seconds=offset)
    parsed = rs.retry_after_seconds(format_datetime(target, usegmt=True))
    assert parsed is not None
    if offset <= -2:
        assert parsed == 0.0
    else:
        assert abs(parsed - max(0, offset)) <= 2


_LIMIT_MESSAGES = [
    ("Model rate limit exceeded. RPM limit={a}, current usage={b}", "model_rpm"),
    ("Deployment over user-defined ratelimit. rpm limit={a}", "model_rpm"),
    ("Deployment has all max_parallel_requests slots in use.", "model_parallel"),
]


@given(
    template=st.sampled_from(_LIMIT_MESSAGES),
    a=st.integers(min_value=0, max_value=10**6),
    b=st.integers(min_value=0, max_value=10**6),
    prefixed=st.booleans(),
    suffix=st.text(max_size=20),
)
def test_litellm_deployment_limits_are_recognised_with_or_without_prefix(
    template: tuple[str, str], a: int, b: int, prefixed: bool, suffix: str
) -> None:
    """LiteLLM 部署層的限流訊息（有沒有 ``litellm.RateLimitError:`` 前綴、後面接什麼）都辨識成同一類。"""
    text, kind = template
    message = ("litellm.RateLimitError: " if prefixed else "") + text.format(a=a, b=b) + suffix
    body = json.dumps({"error": {"message": message}}).encode()
    assert rs.recoverable_model_limit(body) == kind


@given(body=st.one_of(st.binary(max_size=40), json_values.map(lambda v: json.dumps(v).encode())))
def test_unrecognised_bodies_are_not_treated_as_deployment_limits(body: bytes) -> None:
    """任意位元組或 JSON 都不會拋例外；只有 LiteLLM 部署限流的固定訊息才算可恢復的限流。"""
    assert rs.recoverable_model_limit(body) in {None, "model_rpm", "model_parallel"}
    message = ""
    try:
        parsed = json.loads(body)
        message = parsed.get("error", {}).get("message", "")
    except (ValueError, AttributeError):
        pass
    if not (isinstance(message, str) and re.match(
        r"(?:litellm\.RateLimitError: )?(?:Model rate limit|Deployment)", message
    )):
        assert rs.recoverable_model_limit(body) is None


# 接近部署限流訊息、但不該辨識的寫法：供應商／金鑰額度、少了數字或句號、
# 只有開頭相近的其他錯誤。上面 json_values 的 key 清單沒有 error／message，
# 只靠它幾乎不會產生帶 error.message 的本文，這些近似訊息才測得到
# recoverable_model_limit 的三條正規表示式。
_NEAR_MISS_LIMIT_TEMPLATES = [
    "Rate limit reached for key {a}",
    "Rate limit exceeded for key {a}",
    "Rate limit reached. Try again later",
    "Model rate limit reached",
    "Model rate limit exceeded",
    "Model rate limit exceeded. RPM limit={a}",
    "Model rate limit exceeded. RPM limit=abc, current usage={b}",
    "Model rate limit exceeded. RPM limit={a}, current usage=abc",
    "Deployment not found",
    "Deployment over user-defined ratelimit",
    "Deployment over user-defined ratelimit. rpm limit=abc",
    "Deployment has all max_parallel_requests slots in use",
    "deployment over user-defined ratelimit. rpm limit={a}",
    "Model Rate limit exceeded. RPM limit={a}, current usage={b}",
]


@given(
    template=st.sampled_from(_NEAR_MISS_LIMIT_TEMPLATES),
    a=st.integers(min_value=0, max_value=10**6),
    b=st.integers(min_value=0, max_value=10**6),
    prefixed=st.booleans(),
    trailing=st.text(alphabet=" abcxyz", max_size=12),
)
def test_near_miss_limit_messages_are_not_deployment_limits(
    template: str, a: int, b: int, prefixed: bool, trailing: str
) -> None:
    """供應商或金鑰額度的 429、以及只有開頭相近的訊息一律不算部署限流，
    有沒有 ``litellm.RateLimitError:`` 前綴都一樣。"""
    message = ("litellm.RateLimitError: " if prefixed else "") + template.format(
        a=a, b=b
    ) + trailing
    body = json.dumps({"error": {"message": message}}).encode()
    assert rs.recoverable_model_limit(body) is None


@given(
    message=st.one_of(
        st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False, allow_infinity=False),
        st.lists(st.integers(), max_size=3), st.dictionaries(st.text(max_size=4), st.integers(), max_size=3),
    )
)
def test_non_string_error_messages_are_not_deployment_limits(message: Any) -> None:
    """``error.message`` 不是字串時不算部署限流，也不拋例外。"""
    body = json.dumps({"error": {"message": message}}).encode()
    assert rs.recoverable_model_limit(body) is None
