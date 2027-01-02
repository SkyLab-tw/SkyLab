"""Rust ``skylab_native.vnc`` 的 client 端切框器與輸入過濾器差異測試。

每個情境都把同一串位元組流以相同的分片餵給 Python 參考版與 Rust 版，
逐次 feed 的回傳與錯誤（型別名、訊息文字）必須完全一致；ClientMessageSplitter
額外比對每次 feed 後的 ``pending``，ConsoleInputFilter 額外比對
``out_of_sync``。
"""

import random
import struct

import pytest
import skylab_native.vnc

from tests.native import reference_vnc

MAX_CLIENT_CUT_TEXT = reference_vnc.MAX_CLIENT_CUT_TEXT
MAX_CLIENT_BUFFER = reference_vnc.MAX_CLIENT_BUFFER

# --- client 訊息建構 -------------------------------------------------------

SET_PIXEL_FORMAT = b"\x00" + bytes(19)
FBUR = struct.pack(">BBHHHH", 3, 1, 0, 0, 800, 600)
KEY_DOWN = struct.pack(">BBxxI", 4, 1, 0x41)
KEY_UP = struct.pack(">BBxxI", 4, 0, 0x41)
POINTER_DOWN = struct.pack(">BBHH", 5, 1, 10, 20)
POINTER_UP = struct.pack(">BBHH", 5, 0, 10, 20)
CUT_TEXT = struct.pack(">BxxxI", 6, 2) + b"hi"
CUT_TEXT_NEG = struct.pack(">Bxxxi", 6, -3) + b"abc"  # Extended Clipboard 負長度
SET_ENCODINGS = struct.pack(">BxH", 2, 3) + struct.pack(">iii", 5, 1, -223)
QEMU_EXT_KEY_DOWN = struct.pack(">BBHII", 255, 0, 1, 0x41, 30)
QEMU_EXT_KEY_UP = struct.pack(">BBHII", 255, 0, 0, 0x41, 30)

VNC_AUTH_HANDSHAKE = (
    b"RFB 003.008\n"
    + b"\x02"  # 安全類型：VNC auth
    + bytes([4, 5, 6, 255] * 4)  # 驗證回應內容可以是任何 byte
    + b"\x01"  # ClientInit
)
NONE_HANDSHAKE = b"RFB 003.007\n" + b"\x01" + b"\x01"
NONE_HANDSHAKE_38 = b"RFB 003.008\n" + b"\x01" + b"\x01"


def _chunks(data: bytes, size: int) -> list[bytes]:
    return [data[start : start + size] for start in range(0, len(data), size)]


# --- ClientMessageSplitter --------------------------------------------------


def _run_client(splitter_cls, chunks: list[bytes]) -> list:
    splitter = splitter_cls()
    outcomes: list = []
    for chunk in chunks:
        try:
            outcomes.append(("ok", splitter.feed(chunk), splitter.pending))
        except Exception as exc:  # noqa: BLE001 - 差異測試要記錄兩版的錯誤
            outcomes.append(("error", type(exc).__name__, str(exc), splitter.pending))
    return outcomes


def _assert_client_same(chunks: list[bytes]) -> None:
    expected = _run_client(reference_vnc.ClientMessageSplitter, chunks)
    actual = _run_client(skylab_native.vnc.ClientMessageSplitter, chunks)
    assert actual == expected


@pytest.mark.parametrize(
    "msg",
    [
        SET_PIXEL_FORMAT,
        FBUR,
        KEY_DOWN,
        POINTER_DOWN,
        CUT_TEXT,
        CUT_TEXT_NEG,
        SET_ENCODINGS,
        QEMU_EXT_KEY_DOWN,
        struct.pack(">BxH", 2, 0),  # SetEncodings：0 個編碼
        struct.pack(">BxxxI", 6, 0),  # ClientCutText：長度 0
    ],
)
@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7, 64, 4096])
def test_client_splitter_fixed_and_variable_messages(
    msg: bytes, chunk_size: int
) -> None:
    _assert_client_same(_chunks(msg, chunk_size))


def test_client_splitter_mixed_stream() -> None:
    stream = (
        SET_PIXEL_FORMAT
        + SET_ENCODINGS
        + KEY_DOWN
        + FBUR
        + QEMU_EXT_KEY_DOWN
        + POINTER_DOWN
        + CUT_TEXT
        + CUT_TEXT_NEG
        + KEY_UP
        + QEMU_EXT_KEY_UP
        + POINTER_UP
        + FBUR
    )
    for chunk_size in [1, 5, 13, 64, 997, len(stream)]:
        _assert_client_same(_chunks(stream, chunk_size))


@pytest.mark.parametrize("chunk_size", [1, 3, 7, 64])
def test_client_splitter_unknown_type_and_qemu_submessage(chunk_size: int) -> None:
    _assert_client_same(_chunks(b"\x63junk", chunk_size))
    _assert_client_same(_chunks(b"\xff\x01" + bytes(10), chunk_size))
    _assert_client_same(_chunks(b"\xff", chunk_size))  # 只有 submessage 未到


def test_client_splitter_cut_text_over_limit() -> None:
    # 正負長度超過上限都要在 header 完整時就報錯，不等 payload
    _assert_client_same([struct.pack(">BxxxI", 6, MAX_CLIENT_CUT_TEXT + 1)])
    _assert_client_same([struct.pack(">Bxxxi", 6, -(MAX_CLIENT_CUT_TEXT + 1))])
    _assert_client_same([struct.pack(">BxxxI", 6, 0xFFFFFFFF)])
    # 恰好等於上限但 payload 沒到：等資料，不報錯
    _assert_client_same([struct.pack(">BxxxI", 6, MAX_CLIENT_CUT_TEXT)])
    # 恰好等於上限且 payload 完整：切出
    payload = bytes(MAX_CLIENT_CUT_TEXT)
    _assert_client_same([struct.pack(">BxxxI", 6, MAX_CLIENT_CUT_TEXT) + payload])


def test_client_splitter_error_restores_parsed_messages_to_pending() -> None:
    # 同一 feed 先切好再報錯：已切好的訊息要回到 pending 開頭，否則少一段
    _assert_client_same([KEY_DOWN + b"\x63junk", b"\x63", KEY_DOWN])
    _assert_client_same([KEY_DOWN + b"\xff\x01" + bytes(10), FBUR])


def test_client_splitter_buffer_exceeded_clears_buffer() -> None:
    _assert_client_same([b"\x03" * (MAX_CLIENT_BUFFER + 1), KEY_DOWN])
    # 先累積部分，再餵超過上限的資料
    _assert_client_same([KEY_DOWN, b"\x03" * (MAX_CLIENT_BUFFER + 1), KEY_DOWN])


def test_client_splitter_empty_feed() -> None:
    _assert_client_same([b"", b""])
    native = skylab_native.vnc.ClientMessageSplitter()
    assert native.feed(b"") == []
    assert native.pending == b""


def test_client_splitter_returns_list_of_tuples() -> None:
    native = skylab_native.vnc.ClientMessageSplitter()
    out = native.feed(KEY_DOWN + FBUR)
    assert isinstance(out, list)
    assert out == [(4, KEY_DOWN), (3, FBUR)]
    assert all(type(item) is tuple for item in out)
    assert all(
        type(msg_type) is int and type(message) is bytes for msg_type, message in out
    )


def _random_client_stream(rng: random.Random) -> bytes:
    parts = []
    for _ in range(rng.randrange(1, 8)):
        choice = rng.randrange(8)
        if choice == 0:
            parts.append(SET_PIXEL_FORMAT)
        elif choice == 1:
            n = rng.randrange(5)
            parts.append(
                struct.pack(">BxH", 2, n)
                + b"".join(struct.pack(">i", rng.randrange(-223, 10)) for _ in range(n))
            )
        elif choice == 2:
            parts.append(struct.pack(">BBxxI", 4, rng.randrange(2), rng.randrange(256)))
        elif choice == 3:
            parts.append(
                struct.pack(
                    ">BBHH",
                    5,
                    rng.randrange(2),
                    rng.randrange(2000),
                    rng.randrange(1200),
                )
            )
        elif choice == 4:
            length = rng.randrange(12)
            if rng.random() < 0.5:
                parts.append(struct.pack(">BxxxI", 6, length) + bytes(length))
            else:
                parts.append(struct.pack(">Bxxxi", 6, -length) + bytes(length))
        elif choice == 5:
            parts.append(
                struct.pack(
                    ">BBHII",
                    255,
                    0,
                    rng.randrange(2),
                    rng.randrange(256),
                    rng.randrange(300),
                )
            )
        elif choice == 6:
            parts.append(FBUR)
        else:
            parts.append(b"\x00" + bytes(rng.randrange(256) for _ in range(19)))
    return b"".join(parts)


def test_random_client_streams_match_reference() -> None:
    rng = random.Random(20270105)
    for _ in range(80):
        stream = _random_client_stream(rng)
        chunk_size = rng.choice([1, 2, 3, 7, 16, 64, 997, len(stream)])
        _assert_client_same(_chunks(stream, chunk_size))


def test_random_client_streams_variable_chunks_match_reference() -> None:
    rng = random.Random(20270106)
    for _ in range(60):
        stream = _random_client_stream(rng)
        chunks = []
        offset = 0
        while offset < len(stream):
            size = rng.randrange(1, 18)
            chunks.append(stream[offset : offset + size])
            offset += size
        _assert_client_same(chunks)


def test_random_garbage_client_streams_match_reference() -> None:
    rng = random.Random(20270107)
    for _ in range(60):
        stream = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 120)))
        _assert_client_same(_chunks(stream, rng.choice([1, 3, 8, 64])))


# --- ConsoleInputFilter -----------------------------------------------------


def _run_filter(filter_cls, chunks: list[tuple[bytes, bool]]) -> list:
    input_filter = filter_cls()
    outcomes: list = []
    for chunk, blocked in chunks:
        try:
            outcomes.append(
                (
                    "ok",
                    input_filter.feed(chunk, blocked=blocked),
                    input_filter.out_of_sync,
                )
            )
        except Exception as exc:  # noqa: BLE001 - 差異測試要記錄兩版的錯誤
            outcomes.append(
                ("error", type(exc).__name__, str(exc), input_filter.out_of_sync)
            )
    return outcomes


def _assert_filter_same(chunks: list[tuple[bytes, bool]]) -> None:
    expected = _run_filter(reference_vnc.ConsoleInputFilter, chunks)
    actual = _run_filter(skylab_native.vnc.ConsoleInputFilter, chunks)
    assert actual == expected


def _chunked_stream(
    stream: bytes, chunk: int, blocked: bool
) -> list[tuple[bytes, bool]]:
    return [(stream[i : i + chunk], blocked) for i in range(0, len(stream), chunk)]


@pytest.mark.parametrize(
    "handshake", [VNC_AUTH_HANDSHAKE, NONE_HANDSHAKE, NONE_HANDSHAKE_38]
)
@pytest.mark.parametrize("chunk", [1, 5, 13, 4096])
@pytest.mark.parametrize("blocked", [True, False])
def test_filter_full_stream_from_handshake(
    handshake: bytes, chunk: int, blocked: bool
) -> None:
    stream = (
        handshake
        + SET_ENCODINGS
        + KEY_DOWN
        + FBUR
        + QEMU_EXT_KEY_DOWN
        + POINTER_DOWN
        + CUT_TEXT
        + FBUR
    )
    _assert_filter_same(_chunked_stream(stream, chunk, blocked))


def test_filter_held_input_released_once_when_block_starts() -> None:
    key_pair = struct.pack(">BBxxI", 4, 1, 0x42) + struct.pack(">BBxxI", 4, 0, 0x42)
    _assert_filter_same(
        [
            (VNC_AUTH_HANDSHAKE, False),
            (key_pair + KEY_DOWN + QEMU_EXT_KEY_DOWN + POINTER_DOWN, False),
            (KEY_DOWN + FBUR, True),
            (FBUR, True),
            (KEY_UP, True),  # 攔截中放開的輸入一樣被丟掉，不會重複釋放
        ]
    )


def test_filter_held_pointer_released_only_when_still_down() -> None:
    _assert_filter_same(
        [
            (NONE_HANDSHAKE, False),
            (POINTER_DOWN + POINTER_UP, False),
            (FBUR, True),
        ]
    )
    _assert_filter_same(
        [
            (NONE_HANDSHAKE, False),
            (POINTER_DOWN, False),
            (FBUR, True),
            (FBUR, True),
        ]
    )


def test_filter_lost_sync_passes_raw_until_blocked() -> None:
    _assert_filter_same(
        [
            (VNC_AUTH_HANDSHAKE, False),
            (KEY_DOWN[:3], False),
            (KEY_DOWN[3:] + FBUR + b"\x63junk", False),
            (KEY_DOWN, False),
            (KEY_DOWN, True),
            (FBUR, False),
        ]
    )


def test_filter_unknown_message_while_blocked_raises() -> None:
    _assert_filter_same(
        [
            (VNC_AUTH_HANDSHAKE, False),
            (b"\x63junk" + KEY_DOWN, True),
            (KEY_DOWN, False),
        ]
    )


@pytest.mark.parametrize(
    "handshake",
    [
        b"RFB 003.003\n",
        b"RFB  +3. +8\n",
        b"RFB '03.008\n",  # 含單引號：Python repr 改用雙引號定界
        b"RFB 003.008\n" + b"\x13",  # VeNCrypt：後續長度不固定
        b"RFB 003.008\n" + b"\x02" + bytes(16),  # 驗證回應後少 ClientInit
    ],
)
def test_filter_unsupported_handshake(handshake: bytes) -> None:
    _assert_filter_same([(handshake, True)])
    _assert_filter_same([(handshake, False), (b"\x01" + KEY_DOWN, True)])
    _assert_filter_same(_chunked_stream(handshake, 1, True))
    _assert_filter_same(_chunked_stream(handshake, 1, False))


def test_filter_oversized_buffer_never_forwards_a_gap() -> None:
    _assert_filter_same(
        [
            (VNC_AUTH_HANDSHAKE, False),
            (CUT_TEXT[:9], False),
            (FBUR * (MAX_CLIENT_BUFFER // len(FBUR) + 1), False),
        ]
    )


def test_filter_qemu_unknown_submessage() -> None:
    _assert_filter_same(
        [
            (NONE_HANDSHAKE, False),
            (b"\xff\x01" + bytes(10), False),
            (KEY_DOWN, False),
            (KEY_DOWN, True),
        ]
    )
    _assert_filter_same(
        [
            (NONE_HANDSHAKE, False),
            (b"\xff\x01" + bytes(10), True),
        ]
    )


def test_filter_large_output_split_into_upstream_frames() -> None:
    # 7000 個 FBUR = 70_000 bytes，超過 64 KiB 上游訊框上限
    _assert_filter_same(
        [
            (NONE_HANDSHAKE, False),
            (FBUR * 7000, False),
            (FBUR * 7000, True),
        ]
    )


def test_filter_empty_feed() -> None:
    _assert_filter_same(
        [(b"", False), (b"", True), (NONE_HANDSHAKE, False), (b"", True)]
    )
    native = skylab_native.vnc.ConsoleInputFilter()
    assert native.feed(b"", blocked=False) == []
    assert native.out_of_sync is False


def test_filter_blocked_drops_input_but_passes_others() -> None:
    stream = (
        SET_ENCODINGS
        + KEY_DOWN
        + FBUR
        + QEMU_EXT_KEY_DOWN
        + POINTER_DOWN
        + CUT_TEXT
        + FBUR
    )
    _assert_filter_same(
        [
            (NONE_HANDSHAKE, True),
            (stream, True),
            (stream, False),
        ]
    )


def test_filter_handshake_and_messages_in_one_feed_blocked() -> None:
    _assert_filter_same([(NONE_HANDSHAKE + KEY_DOWN + FBUR, True)])
    _assert_filter_same([(NONE_HANDSHAKE + KEY_DOWN + FBUR, False)])


# --- facade（app.infrastructure.vnc.messages）-------------------------------


def test_facade_client_splitter_delegates_and_raises_local_error() -> None:
    from app.infrastructure.vnc import messages as facade_messages

    splitter = facade_messages.ClientMessageSplitter()
    assert splitter.feed(KEY_DOWN + FBUR) == [(4, KEY_DOWN), (3, FBUR)]
    assert splitter.pending == b""
    splitter.feed(KEY_DOWN[:3])
    assert splitter.pending == KEY_DOWN[:3]

    with pytest.raises(facade_messages.RfbStreamError) as exc_info:
        facade_messages.ClientMessageSplitter().feed(b"\x63junk")
    assert type(exc_info.value) is facade_messages.RfbStreamError
    assert str(exc_info.value) == "unsupported client message type 99"

    with pytest.raises(facade_messages.RfbStreamError) as exc_info:
        facade_messages.ClientMessageSplitter().feed(
            struct.pack(">BxxxI", 6, MAX_CLIENT_CUT_TEXT + 1)
        )
    assert str(exc_info.value) == (
        f"ClientCutText length {MAX_CLIENT_CUT_TEXT + 1} exceeds limit"
    )


def test_facade_console_input_filter_delegates_and_raises_local_error() -> None:
    from app.infrastructure.vnc import messages as facade_messages

    input_filter = facade_messages.ConsoleInputFilter()
    assert input_filter.out_of_sync is False
    assert input_filter.feed(NONE_HANDSHAKE + KEY_DOWN + FBUR, blocked=True) == [
        NONE_HANDSHAKE + FBUR
    ]
    assert input_filter.out_of_sync is False

    with pytest.raises(facade_messages.RfbStreamError) as exc_info:
        facade_messages.ConsoleInputFilter().feed(b"RFB 003.003\n", blocked=True)
    assert type(exc_info.value) is facade_messages.RfbStreamError
    assert str(exc_info.value) == "unsupported client version banner: b'RFB 003.003\\n'"

    input_filter = facade_messages.ConsoleInputFilter()
    input_filter.feed(NONE_HANDSHAKE, blocked=False)
    assert input_filter.feed(b"\x63junk", blocked=False) == [b"\x63junk"]
    assert input_filter.out_of_sync is True
    with pytest.raises(facade_messages.RfbStreamError):
        input_filter.feed(KEY_DOWN, blocked=True)
