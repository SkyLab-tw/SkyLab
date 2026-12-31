"""LXC 終端機重播緩衝（ReplayBuffer）的不變量。

產生器把終端輸出拆成「模式切換序列、整個重設、半截序列、一般文字」幾種片段，
接成一條輸出串流後再隨機切成好幾塊餵給緩衝，模擬上游 termproxy 任意切塊的情況。
"""

from __future__ import annotations

import re

from hypothesis import assume, given, settings
from hypothesis import strategies as st

from app.services.resource import terminal_replay as tr
from app.services.resource.terminal_replay import ReplayBuffer

TRACKED = sorted(tr._TRACKED_MODES)
# 不追蹤的模式也要出現：它們不能被重播，也不能干擾追蹤中的模式
UNTRACKED = [0, 3, 12, 999, 1048, 2026]

# 與正式程式同一條規則（序列格式），用來在整條串流上算「線上的終端」應該是什麼狀態
_SWITCH = re.compile(rb"\x1b\[\?([0-9;]{1,32})([hl])|\x1bc|\x1b\[!p")


def _mode_sequence(modes: list[int], enable: bool) -> bytes:
    return b"\x1b[?" + b";".join(b"%d" % m for m in modes) + (b"h" if enable else b"l")


def _tokens(mode_pool: list[int]) -> st.SearchStrategy[bytes]:
    plain = st.binary(max_size=12).map(lambda b: b.replace(b"\x1b", b""))
    # 會讓解析器誤判的文字：數字、分號、h／l、問號、左中括號
    tricky = st.text(alphabet="0123456789;?[hlc", max_size=6).map(str.encode)
    switch = st.builds(
        _mode_sequence,
        st.lists(st.sampled_from(mode_pool), min_size=1, max_size=3),
        st.booleans(),
    )
    partial = st.sampled_from(
        [b"\x1b", b"\x1b[", b"\x1b[?", b"\x1b[?1", b"\x1b[?10;", b"\x1b[!"]
    )
    reset = st.just(b"\x1bc")
    soft_reset = st.just(b"\x1b[!p")
    return st.one_of(plain, tricky, switch, switch, partial, reset, soft_reset)


def _streams(mode_pool: list[int]) -> st.SearchStrategy[bytes]:
    return st.lists(_tokens(mode_pool), max_size=25).map(b"".join)


@st.composite
def _chunked(draw: st.DrawFn, stream: bytes) -> list[bytes]:
    """把一條串流切成任意幾塊（切點可以落在序列中間）。"""
    if not stream:
        return draw(st.lists(st.just(b""), max_size=2))
    cuts = sorted(
        draw(st.lists(st.integers(0, len(stream)), max_size=8, unique=True))
    )
    bounds = [0, *cuts, len(stream)]
    return [stream[a:b] for a, b in zip(bounds, bounds[1:], strict=False)]


@st.composite
def _scenarios(
    draw: st.DrawFn, mode_pool: list[int] | None = None
) -> tuple[bytes, list[bytes], int]:
    stream = draw(_streams(mode_pool or TRACKED + UNTRACKED))
    chunks = draw(_chunked(stream))
    max_bytes = draw(st.integers(-4, 64))
    return stream, chunks, max_bytes


def _feed(max_bytes: int, chunks: list[bytes]) -> ReplayBuffer:
    buffer = ReplayBuffer(max_bytes)
    for chunk in chunks:
        buffer.append(chunk)
    return buffer


# ── 照 xterm.js 語意算出線上的終端狀態 ────────────────────────────────────


_GROUPS: tuple[tuple[int, ...], ...] = (
    tuple(tr._ALT_SCREEN_MODES),
    tuple(tr._MOUSE_PROTOCOL_MODES),
    tuple(tr._MOUSE_ENCODING_MODES),
)
_SOFT_RESET_MODES = (1, 7, 25, 1004, 2004)


def _flag_state(stream: bytes) -> dict[int, bool]:
    """依序套用串流裡的模式切換，回傳每個追蹤中模式最後是開或關。

    替代畫面、滑鼠協定、滑鼠編碼各是一個群組：後設的蓋掉先設的，任一個
    ``l`` 關掉整組。軟重設只把 1、7、25、1004、2004 設回預設，不動其他模式。
    """
    state = {mode: mode in tr._ON_BY_DEFAULT for mode in TRACKED}
    for match in _SWITCH.finditer(stream):
        if match.group(1) is None:
            if match.group(0) == b"\x1b[!p":
                for mode in _SOFT_RESET_MODES:
                    state[mode] = mode in tr._ON_BY_DEFAULT
            else:
                state = {mode: mode in tr._ON_BY_DEFAULT for mode in TRACKED}
            continue
        enabled = match.group(2) == b"h"
        for number in match.group(1).split(b";"):
            if not number:
                continue
            mode = int(number)
            if mode not in state:
                continue
            group = next((group for group in _GROUPS if mode in group), None)
            if group is None:
                state[mode] = enabled
            elif enabled:
                for other in group:
                    state[other] = other == mode
            else:
                for other in group:
                    state[other] = False
    return state


@settings(max_examples=400)
@given(scenario=_scenarios())
def test_retained_output_is_a_bounded_suffix_of_the_stream(
    scenario: tuple[bytes, list[bytes], int],
) -> None:
    """重播內容＝補回的模式＋原串流的一段結尾；緩衝的輸出不超過上限。

    半截序列（最多 ``ESC [ ?`` 加 32 個參數字元）另外暫存、不算進上限，
    但也一定在重播的最後面。
    """
    stream, chunks, max_bytes = scenario
    buffer = _feed(max_bytes, chunks)
    snapshot = buffer.snapshot()
    prefix = buffer._restore_modes()
    assert snapshot.startswith(prefix)
    retained = snapshot[len(prefix) :]
    assert stream.endswith(retained)
    assert buffer._size == sum(len(chunk) for chunk, _changes in buffer._chunks)
    assert buffer._size <= max(max_bytes, 0)
    assert len(buffer._unfinished) <= len(b"\x1b[?") + 32
    assert retained.endswith(buffer._unfinished)
    # 補回的前綴只會是追蹤中模式的切換序列
    assert re.fullmatch(rb"(?:\x1b\[\?\d+[hl])*", prefix)
    for match in re.finditer(rb"\x1b\[\?(\d+)[hl]", prefix):
        assert int(match.group(1)) in tr._TRACKED_MODES


@settings(max_examples=400)
@given(scenario=_scenarios())
def test_replay_restores_every_tracked_mode(
    scenario: tuple[bytes, list[bytes], int],
) -> None:
    """新終端只看重播內容，得到的每個追蹤模式狀態都跟看過整條串流的終端一樣。

    不論上游怎麼切塊、序列被切在哪裡、舊輸出淘汰掉多少，模式都不能遺失或錯置。
    """
    stream, chunks, max_bytes = scenario
    buffer = _feed(max_bytes, chunks)
    assert _flag_state(buffer.snapshot()) == _flag_state(stream)


@given(scenario=_scenarios())
def test_nothing_is_lost_while_under_the_limit(
    scenario: tuple[bytes, list[bytes], int],
) -> None:
    """整條串流放得進上限時，重播內容就是原封不動的整條串流。"""
    stream, chunks, _ = scenario
    buffer = _feed(len(stream), chunks)
    assert buffer.snapshot() == stream


@given(scenario=_scenarios())
def test_snapshot_is_read_only(scenario: tuple[bytes, list[bytes], int]) -> None:
    """讀重播內容不改變緩衝；讀幾次都一樣，之後繼續寫入也不受影響。"""
    stream, chunks, max_bytes = scenario
    buffer = _feed(max_bytes, chunks)
    first = buffer.snapshot()
    assert buffer.snapshot() == first
    twin = _feed(max_bytes, chunks)
    buffer.append(b"tail")
    twin.append(b"tail")
    assert buffer.snapshot() == twin.snapshot()


@given(stream=_streams(UNTRACKED), max_bytes=st.integers(0, 64), data=st.data())
def test_untracked_modes_never_produce_a_prefix(
    stream: bytes, max_bytes: int, data: st.DataObject
) -> None:
    """只切換不追蹤的模式時，淘汰多少都不會在重播前面補任何東西。"""
    # 產生器會把半截序列和後面的文字接成完整的序列（例如 ESC[?1 接 h），
    # 那種串流其實切換了追蹤中的模式，不在這條性質的前提內
    assume(
        not any(
            int(number) in tr._TRACKED_MODES
            for match in _SWITCH.finditer(stream)
            for number in (match.group(1) or b"").split(b";")
            if number
        )
    )
    buffer = _feed(max_bytes, data.draw(_chunked(stream)))
    assert buffer._restore_modes() == b""


# ── 照前端 xterm.js 的語意：同一組裡的模式共用一個狀態 ────────────────────
#
# xterm.js（frontend 用 @xterm/xterm 6）的 InputHandler：
# - 47／1047／1049 不論哪個 ``h`` 都切到替代畫面，任一個 ``l`` 都切回主畫面
# - 1000／1002／1003 是同一個滑鼠回報協定，後設的蓋掉先設的，任一個 ``l`` 都關掉
# - 1006／1016 是同一個滑鼠編碼，後設的蓋掉先設的，任一個 ``l`` 都回預設

_ALT = (47, 1047, 1049)
_MOUSE_PROTOCOL = {1000: "VT200", 1002: "DRAG", 1003: "ANY"}
_MOUSE_ENCODING = {1006: "SGR", 1016: "SGR_PIXELS"}


def _xterm_state(stream: bytes) -> tuple[bool, str, str]:
    alt, protocol, encoding = False, "NONE", "DEFAULT"
    for match in _SWITCH.finditer(stream):
        if match.group(1) is None:
            if match.group(0) == b"\x1b[!p":
                # 軟重設不動替代畫面與滑鼠模式
                continue
            alt, protocol, encoding = False, "NONE", "DEFAULT"
            continue
        enabled = match.group(2) == b"h"
        for number in match.group(1).split(b";"):
            if not number:
                continue
            mode = int(number)
            if mode in _ALT:
                alt = enabled
            elif mode in _MOUSE_PROTOCOL:
                protocol = _MOUSE_PROTOCOL[mode] if enabled else "NONE"
            elif mode in _MOUSE_ENCODING:
                encoding = _MOUSE_ENCODING[mode] if enabled else "DEFAULT"
    return alt, protocol, encoding


@settings(max_examples=400)
@given(scenario=_scenarios(list(_ALT)))
def test_replay_lands_on_the_same_screen_as_the_live_terminal(
    scenario: tuple[bytes, list[bytes], int],
) -> None:
    """重播後的終端停在跟線上終端同一個畫面（主畫面或替代畫面）。

    模組說明：淘汰掉的部分「進了全螢幕程式的替代畫面」時，重播要先補回模式，
    「否則新接上的終端會用錯的狀態去畫後面的輸出」。Hypothesis 的最小反例：
    ``max_bytes=0`` 寫入 ``ESC[?47h ESC[?1047l``，線上終端已回到主畫面，重播卻
    補了 ``ESC[?47h``（47 記成開、1047 記成關），新終端停在替代畫面。全螢幕程式
    用 47 進、1049 出（或巢狀的程式各用一種）時，舊輸出被擠掉後就會重現。
    """
    stream, chunks, max_bytes = scenario
    buffer = _feed(max_bytes, chunks)
    assert _xterm_state(buffer.snapshot())[0] == _xterm_state(stream)[0]


@settings(max_examples=400)
@given(scenario=_scenarios([*_MOUSE_PROTOCOL, *_MOUSE_ENCODING]))
def test_replay_restores_the_live_mouse_reporting(
    scenario: tuple[bytes, list[bytes], int],
) -> None:
    """重播後的滑鼠回報協定與編碼跟線上終端相同。

    Hypothesis 的最小反例：``max_bytes=0`` 寫入 ``ESC[?1002;1000h``，線上是
    VT200（不回報拖曳），重播依編號排成 ``1000h 1002h``，新終端變成 DRAG。另一種：
    ``ESC[?1000h ESC[?1002h ESC[?1002l`` 線上已關閉滑鼠回報，重播卻補回 ``1000h``。
    """
    stream, chunks, max_bytes = scenario
    buffer = _feed(max_bytes, chunks)
    assert _xterm_state(buffer.snapshot())[1:] == _xterm_state(stream)[1:]
