"""Rust ``skylab_native.terminal_replay.ReplayBuffer`` 與 Python 參考版的差異測試。

每個情境都把相同的分塊餵給兩版，每次 append 後的 snapshot 必須完全一致；
涵蓋模式追蹤、群組、軟重設、整個重設、未完成序列、淘汰切點落在序列中間、
上限為 0／負值與隨機串流。
"""

import random

import pytest
import skylab_native.terminal_replay

from tests.native import reference_terminal_replay

ALT_ON = b"\x1b[?1049h"
CURSOR_HIDE = b"\x1b[?25l"
CURSOR_SHOW = b"\x1b[?25h"


def _assert_same(max_bytes: int, chunks: list[bytes]) -> None:
    expected = reference_terminal_replay.ReplayBuffer(max_bytes)
    actual = skylab_native.terminal_replay.ReplayBuffer(max_bytes)
    for chunk in chunks:
        expected.append(chunk)
        actual.append(chunk)
        assert actual.snapshot() == expected.snapshot()


def test_alt_screen_is_restored_after_its_switch_is_dropped() -> None:
    _assert_same(8, [ALT_ON, b"12345678"])


def test_mode_switch_inside_the_dropped_part_of_a_large_chunk_is_restored() -> None:
    _assert_same(4, [ALT_ON + b"abcdefgh"])


def test_hidden_cursor_is_restored_and_a_shown_cursor_needs_nothing() -> None:
    _assert_same(4, [CURSOR_HIDE, b"1234"])
    _assert_same(4, [CURSOR_HIDE, CURSOR_SHOW, b"1234"])


def test_several_modes_in_one_sequence_are_all_tracked() -> None:
    _assert_same(4, [b"\x1b[?1000;1006h", b"1234"])


def test_alternate_screen_comes_first_in_the_restored_prefix() -> None:
    _assert_same(4, [b"\x1b[?1h", ALT_ON, b"1234"])


def test_modes_the_buffer_does_not_know_are_not_replayed() -> None:
    _assert_same(4, [b"\x1b[?3h", b"1234"])


def test_full_reset_forgets_tracked_modes() -> None:
    _assert_same(4, [ALT_ON, b"\x1bc", b"1234"])


def test_a_sequence_split_across_chunks_is_tracked_and_never_cut_in_half() -> None:
    _assert_same(6, [b"ab\x1b[?10", b"49hcd", b"123456"])


def test_soft_reset_restores_defaults_but_keeps_alt_screen_and_mouse() -> None:
    _assert_same(
        4,
        [
            CURSOR_HIDE,
            b"\x1b[?1h",
            b"\x1b[?2004h",
            ALT_ON,
            b"\x1b[?1000h",
            b"\x1b[!p",
            b"1234",
        ],
    )


def test_mouse_protocol_last_set_wins_and_any_off_clears_the_group() -> None:
    _assert_same(4, [b"\x1b[?1000h", b"\x1b[?1002h", b"1234"])
    _assert_same(4, [b"\x1b[?1000h", b"\x1b[?1002h", b"\x1b[?1002l", b"1234"])


def test_alt_screen_modes_share_one_state() -> None:
    _assert_same(4, [b"\x1b[?47h", b"1234"])
    _assert_same(4, [b"\x1b[?47h", b"\x1b[?1047l", b"1234"])


def test_mouse_encoding_last_set_wins_and_any_off_clears_the_group() -> None:
    _assert_same(4, [b"\x1b[?1006h", b"\x1b[?1016h", b"1234"])
    _assert_same(4, [b"\x1b[?1006h", b"\x1b[?1016l", b"1234"])


def test_cut_landing_inside_a_sequence_moves_to_the_sequence_end() -> None:
    # 上限只留尾巴 4 bytes，切點落在 ALT_ON 序列中間時要整段淘汰並補回
    _assert_same(4, [b"xx" + ALT_ON + b"abcd"])
    _assert_same(3, [ALT_ON + b"abcd"])
    # 切點落在第一個序列之後、第二個序列中間時，後者整段淘汰
    _assert_same(4, [b"\x1b[?1h" + CURSOR_HIDE + b"abcd"])
    # 只有不追蹤模式的序列不算切點保護：切點可以落在它中間
    _assert_same(4, [b"\x1b[?3h" + b"abcd"])
    # 多個序列都落在被淘汰區間內
    _assert_same(2, [ALT_ON + CURSOR_HIDE + b"\x1b[?1000h" + b"ab"])


def test_unfinished_sequences_are_held_until_the_next_chunk() -> None:
    for prefix in (b"\x1b", b"\x1b[", b"\x1b[?", b"\x1b[?10", b"\x1b[?10;", b"\x1b[!"):
        _assert_same(64, [b"ab" + prefix])
        _assert_same(64, [b"ab" + prefix, b"49hcd"])
    # 軟重設的 ESC [ ! 被切開後接上 p
    _assert_same(64, [b"\x1b[?25l\x1b[!", b"p" + b"1234"])
    # ESC 被切開後接上 c 是整個重設
    _assert_same(4, [ALT_ON, b"\x1b", b"c1234"])
    # 未完成序列在 snapshot 時出現在最後面
    native = skylab_native.terminal_replay.ReplayBuffer(64)
    native.append(b"abc\x1b[?10")
    assert native.snapshot() == b"abc\x1b[?10"


def test_unfinished_sequence_longer_than_32_params_is_not_held() -> None:
    data = b"\x1b[?" + b"1" * 33
    _assert_same(64, [data])
    _assert_same(64, [data, b"h"])
    _assert_same(64, [b"\x1b[?" + b"1" * 32, b"h"])


def test_zero_and_negative_max_bytes_keep_only_restored_modes() -> None:
    _assert_same(0, [ALT_ON, b"1234"])
    _assert_same(-4, [ALT_ON, CURSOR_HIDE, b"1234"])
    _assert_same(0, [b"1234"])


def test_empty_appends_and_snapshot_is_read_only() -> None:
    native = skylab_native.terminal_replay.ReplayBuffer(8)
    reference = reference_terminal_replay.ReplayBuffer(8)
    for chunk in (b"", ALT_ON, b"", b"12345678", b""):
        native.append(chunk)
        reference.append(chunk)
    assert native.snapshot() == reference.snapshot()
    assert native.snapshot() == native.snapshot()
    native.append(b"9")
    reference.append(b"9")
    assert native.snapshot() == reference.snapshot()


def test_append_returns_none_and_snapshot_returns_bytes() -> None:
    native = skylab_native.terminal_replay.ReplayBuffer(8)
    assert native.append(b"abc") is None
    assert type(native.snapshot()) is bytes


def test_single_chunk_larger_than_limit_with_many_switches() -> None:
    _assert_same(
        16,
        [
            b"\x1b[?1049h"
            + b"\x1b[?25l"
            + b"\x1b[?1000h"
            + b"0123456789"
            + b"\x1b[?1002h"
            + b"\x1b[!p"
            + b"abcdefgh"
        ],
    )


def test_sequence_with_empty_and_untracked_parts() -> None:
    _assert_same(4, [b"\x1b[?;1000;;3h", b"1234"])
    _assert_same(4, [b"\x1b[?3;999h", b"1234"])
    _assert_same(4, [b"\x1b[?0007h\x1b[?00025l", b"1234"])
    _assert_same(4, [b"\x1b[?999999999999999999999999h", b"1234"])


def test_random_streams_match_reference() -> None:
    rng = random.Random(20270101)
    tracked = [
        1,
        7,
        25,
        47,
        1000,
        1002,
        1003,
        1004,
        1005,
        1006,
        1015,
        1016,
        1047,
        1049,
        2004,
    ]
    untracked = [0, 3, 12, 999, 1048, 2026]
    partials = [b"\x1b", b"\x1b[", b"\x1b[?", b"\x1b[?1", b"\x1b[?10;", b"\x1b[!"]

    def token() -> bytes:
        kind = rng.randrange(8)
        if kind == 0:
            modes = ";".join(
                str(rng.choice(tracked + untracked)) for _ in range(rng.randrange(1, 4))
            )
            return b"\x1b[?" + modes.encode() + rng.choice([b"h", b"l"])
        if kind == 1:
            return rng.choice(partials)
        if kind == 2:
            return b"\x1bc"
        if kind == 3:
            return b"\x1b[!p"
        if kind == 4:
            return bytes(rng.randrange(256) for _ in range(rng.randrange(1, 10)))
        if kind == 5:
            return bytes(
                rng.choice(b"0123456789;?[hlc") for _ in range(rng.randrange(1, 7))
            )
        if kind == 6:
            return b"\x1b[?" + b"1" * rng.randrange(30, 36) + rng.choice([b"h", b"l"])
        return bytes(rng.randrange(256) for _ in range(rng.randrange(1, 20)))

    for _ in range(200):
        stream = b"".join(token() for _ in range(rng.randrange(1, 20)))
        chunks = []
        offset = 0
        while offset < len(stream):
            size = rng.randrange(1, 18)
            chunks.append(stream[offset : offset + size])
            offset += size
        if not chunks:
            chunks = [b""]
        _assert_same(rng.choice([-4, 0, 1, 4, 8, 16, 64, 256]), chunks)


@pytest.mark.parametrize("max_bytes", [0, 1, 4, 8, 64])
def test_random_garbage_matches_reference(max_bytes: int) -> None:
    rng = random.Random(20270102 + max_bytes)
    for _ in range(30):
        stream = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 200)))
        chunks = []
        offset = 0
        while offset < len(stream):
            size = rng.randrange(1, 18)
            chunks.append(stream[offset : offset + size])
            offset += size
        _assert_same(max_bytes, chunks)
