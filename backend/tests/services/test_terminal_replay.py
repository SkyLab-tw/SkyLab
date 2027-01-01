"""ReplayBuffer：輸出緩衝的上限與淘汰，以及被淘汰掉的終端模式要在重播開頭補回。"""

from app.services.resource.terminal_replay import ReplayBuffer

ALT_ON = b"\x1b[?1049h"
CURSOR_HIDE = b"\x1b[?25l"
CURSOR_SHOW = b"\x1b[?25h"


def test_alternate_screen_is_restored_after_its_switch_is_dropped() -> None:
    buffer = ReplayBuffer(max_bytes=8)
    buffer.append(ALT_ON)
    buffer.append(b"12345678")

    assert buffer.snapshot() == ALT_ON + b"12345678"


def test_mode_switch_inside_the_dropped_part_of_a_large_chunk_is_restored() -> None:
    buffer = ReplayBuffer(max_bytes=4)
    buffer.append(ALT_ON + b"abcdefgh")

    assert buffer.snapshot() == ALT_ON + b"efgh"


def test_hidden_cursor_is_restored_and_a_shown_cursor_needs_nothing() -> None:
    hidden = ReplayBuffer(max_bytes=4)
    hidden.append(CURSOR_HIDE)
    hidden.append(b"1234")
    shown = ReplayBuffer(max_bytes=4)
    shown.append(CURSOR_HIDE)
    shown.append(CURSOR_SHOW)
    shown.append(b"1234")

    assert hidden.snapshot() == CURSOR_HIDE + b"1234"
    assert shown.snapshot() == b"1234"


def test_several_modes_in_one_sequence_are_all_tracked() -> None:
    buffer = ReplayBuffer(max_bytes=4)
    buffer.append(b"\x1b[?1000;1006h")
    buffer.append(b"1234")

    assert buffer.snapshot() == b"\x1b[?1000h\x1b[?1006h1234"


def test_alternate_screen_comes_first_in_the_restored_prefix() -> None:
    buffer = ReplayBuffer(max_bytes=4)
    buffer.append(b"\x1b[?1h")
    buffer.append(ALT_ON)
    buffer.append(b"1234")

    assert buffer.snapshot() == ALT_ON + b"\x1b[?1h1234"


def test_modes_the_buffer_does_not_know_are_not_replayed() -> None:
    buffer = ReplayBuffer(max_bytes=4)
    buffer.append(b"\x1b[?3h")
    buffer.append(b"1234")

    assert buffer.snapshot() == b"1234"


def test_full_reset_forgets_tracked_modes() -> None:
    buffer = ReplayBuffer(max_bytes=4)
    buffer.append(ALT_ON)
    buffer.append(b"\x1bc")
    buffer.append(b"1234")

    assert buffer.snapshot() == b"1234"


def test_a_sequence_split_across_chunks_is_tracked_and_never_cut_in_half() -> None:
    buffer = ReplayBuffer(max_bytes=6)
    buffer.append(b"ab\x1b[?10")
    buffer.append(b"49hcd")
    # 上限只放得下後半段：被切開的那個序列要整個算在同一塊，不能留下半截的「49h」
    buffer.append(b"123456")

    assert buffer.snapshot() == ALT_ON + b"123456"


def test_soft_reset_restores_defaults_but_keeps_alt_screen_and_mouse() -> None:
    buffer = ReplayBuffer(max_bytes=4)
    buffer.append(CURSOR_HIDE)
    buffer.append(b"\x1b[?1h")
    buffer.append(b"\x1b[?2004h")
    buffer.append(ALT_ON)
    buffer.append(b"\x1b[?1000h")
    buffer.append(b"\x1b[!p")
    buffer.append(b"1234")

    assert buffer.snapshot() == ALT_ON + b"\x1b[?1000h" + b"1234"


def test_mouse_protocol_last_set_wins_and_any_off_clears_the_group() -> None:
    last_wins = ReplayBuffer(max_bytes=4)
    last_wins.append(b"\x1b[?1000h")
    last_wins.append(b"\x1b[?1002h")
    last_wins.append(b"1234")
    assert last_wins.snapshot() == b"\x1b[?1002h1234"

    cleared = ReplayBuffer(max_bytes=4)
    cleared.append(b"\x1b[?1000h")
    cleared.append(b"\x1b[?1002h")
    cleared.append(b"\x1b[?1002l")
    cleared.append(b"1234")
    assert cleared.snapshot() == b"1234"


def test_alt_screen_modes_share_one_state() -> None:
    entered_by_47 = ReplayBuffer(max_bytes=4)
    entered_by_47.append(b"\x1b[?47h")
    entered_by_47.append(b"1234")
    assert entered_by_47.snapshot() == b"\x1b[?47h1234"

    left_by_1047 = ReplayBuffer(max_bytes=4)
    left_by_1047.append(b"\x1b[?47h")
    left_by_1047.append(b"\x1b[?1047l")
    left_by_1047.append(b"1234")
    assert left_by_1047.snapshot() == b"1234"


def test_mouse_encoding_last_set_wins_and_any_off_clears_the_group() -> None:
    last_wins = ReplayBuffer(max_bytes=4)
    last_wins.append(b"\x1b[?1006h")
    last_wins.append(b"\x1b[?1016h")
    last_wins.append(b"1234")
    assert last_wins.snapshot() == b"\x1b[?1016h1234"

    cleared = ReplayBuffer(max_bytes=4)
    cleared.append(b"\x1b[?1006h")
    cleared.append(b"\x1b[?1016l")
    cleared.append(b"1234")
    assert cleared.snapshot() == b"1234"
