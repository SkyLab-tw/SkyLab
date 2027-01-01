"""Rust ``skylab_native.vnc.ServerMessageSplitter`` 與 Python 參考版的差異測試。

每個情境都把同一串位元組流以相同的分片餵給兩版，逐次 feed 的回傳與
最終 ``size`` 必須完全一致；錯誤時兩版都必須丟出同名、同訊息的例外，
而且錯誤後的狀態重置行為（緩衝區保留、再次報錯）也要相同。
"""

import random
import struct

import pytest
import skylab_native.vnc

from tests.native import reference_vnc

PIXEL_BYTES = 4


def _rect(x: int, y: int, w: int, h: int, encoding: int, payload: bytes = b"") -> bytes:
    return struct.pack(">HHHHi", x, y, w, h, encoding) + payload


def _fb_update(*rects: bytes) -> bytes:
    return struct.pack(">BBH", 0, 0, len(rects)) + b"".join(rects)


def _hextile_20x20_payload() -> bytes:
    parts = []
    parts.append(b"\x01" + b"\xaa" * (16 * 16 * PIXEL_BYTES))  # Raw
    parts.append(b"\x06" + b"\xbb" * 4 + b"\xcc" * 4)  # Background + Foreground
    parts.append(b"\x08" + bytes([2]) + b"\x12\x34" + b"\x56\x78")  # AnySubrects
    parts.append(b"\x18" + bytes([1]) + b"\xde\xad\xbe\xef" + b"\x11\x22")  # Coloured
    return b"".join(parts)


def _hextile_48x32_payload() -> bytes:
    return b"".join(
        [
            b"\x01" + b"\xaa" * (16 * 16 * PIXEL_BYTES),
            b"\x06" + b"\xbb" * 4 + b"\xcc" * 4,
            b"\x08" + bytes([1]) + b"\x12\x34",
            b"\x18" + bytes([1]) + b"\xde\xad\xbe\xef" + b"\x11\x22",
            b"\x00",
            b"\x01" + b"\xdd" * (16 * 16 * PIXEL_BYTES),
        ]
    )


def _chunks(data: bytes, size: int) -> list[bytes]:
    return [data[start : start + size] for start in range(0, len(data), size)]


def _run(splitter_cls, width: int, height: int, chunks: list[bytes]) -> list:
    """餵完所有分片，回傳逐次 feed 的結果（ok 的訊息清單或錯誤描述）與最終尺寸。"""
    splitter = splitter_cls(width, height)
    outcomes: list = []
    for chunk in chunks:
        try:
            outcomes.append(("ok", splitter.feed(chunk)))
        except Exception as exc:  # noqa: BLE001 - 差異測試要記錄兩版的錯誤
            outcomes.append(("error", type(exc).__name__, str(exc)))
    size = splitter.size
    if not isinstance(size, tuple):
        size = (size.width, size.height)
    return outcomes, size


def _assert_same(width: int, height: int, chunks: list[bytes]) -> None:
    expected = _run(reference_vnc.ServerMessageSplitter, width, height, chunks)
    actual = _run(skylab_native.vnc.ServerMessageSplitter, width, height, chunks)
    assert actual == expected


def test_server_splitter_matches_python_reference_on_hextile() -> None:
    stream = _fb_update(_rect(0, 0, 20, 20, 5, _hextile_20x20_payload()))
    _assert_same(1920, 1080, [stream])
    native = skylab_native.vnc.ServerMessageSplitter(1920, 1080)
    assert native.size == (1920, 1080)


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 13, 64, 997, 4096])
def test_hextile_resumes_across_chunks(chunk_size: int) -> None:
    stream = _fb_update(_rect(0, 0, 48, 32, 5, _hextile_48x32_payload()))
    _assert_same(800, 600, _chunks(stream, chunk_size))


@pytest.mark.parametrize("chunk_size", [1, 7, 64])
def test_mixed_stream_byte_by_byte(chunk_size: int) -> None:
    stream = b"".join(
        [
            _fb_update(_rect(0, 0, 2, 3, 0, b"\x00" * (2 * 3 * PIXEL_BYTES))),
            _fb_update(_rect(10, 10, 5, 5, 1, b"\x00\x01\x00\x02")),
            struct.pack(">BBHH", 1, 0, 0, 2) + b"\x00" * (6 * 2),
            b"\x02",
            struct.pack(">BxxxI", 3, 3) + b"abc",
            struct.pack(">Bxxxi", 3, -2) + b"xy",  # Extended Clipboard 負長度
            _fb_update(
                _rect(0, 0, 1, 1, 0, b"\x00" * PIXEL_BYTES),
                _rect(1, 1, 2, 2, 1, b"\x00\x00\x00\x00"),
            ),
            _fb_update(),  # 0 個 rect
        ]
    )
    _assert_same(800, 600, _chunks(stream, chunk_size))


def test_desktop_size_applies_only_when_update_completes() -> None:
    first = _rect(0, 0, 1024, 768, -223)
    second = _rect(0, 0, 1, 1, 0, b"\x00" * PIXEL_BYTES)
    stream = _fb_update(first, second)
    # 切在 DesktopSize rect 剛看完、整則 update 尚未完成的位置
    _assert_same(800, 600, [stream[: 4 + len(first)], stream[4 + len(first) :]])
    # 逐 byte 餵入也要一致
    _assert_same(800, 600, _chunks(stream, 1))
    native = skylab_native.vnc.ServerMessageSplitter(800, 600)
    assert native.feed(stream) == [stream]
    assert native.size == (1024, 768)


def test_desktop_size_only_rect() -> None:
    stream = _fb_update(_rect(0, 0, 640, 480, -223))
    _assert_same(800, 600, _chunks(stream, 3))


@pytest.mark.parametrize("chunk_size", [1, 3, 7, 64, 4096])
def test_desktop_size_then_hextile_rect(chunk_size: int) -> None:
    # DesktopSize 與 Hextile rect 在同一則 FramebufferUpdate 裡：
    # 尺寸只在整則 update 完成後套用，Hextile rect 仍要照常切出。
    stream = _fb_update(
        _rect(0, 0, 1024, 768, -223),
        _rect(0, 0, 20, 20, 5, _hextile_20x20_payload()),
    )
    _assert_same(800, 600, _chunks(stream, chunk_size))
    native = skylab_native.vnc.ServerMessageSplitter(800, 600)
    assert native.feed(stream) == [stream]
    assert native.size == (1024, 768)


def test_facade_converts_size_and_raises_local_rfb_stream_error() -> None:
    from app.infrastructure.vnc import messages as facade_messages

    stream = _fb_update(_rect(0, 0, 1024, 768, -223))
    splitter = facade_messages.ServerMessageSplitter(800, 600)
    assert splitter.size == facade_messages.FramebufferSize(800, 600)
    assert splitter.feed(stream) == [stream]
    assert splitter.size == facade_messages.FramebufferSize(1024, 768)

    with pytest.raises(facade_messages.RfbStreamError) as exc_info:
        splitter.feed(b"\xfa")
    # facade 把 Rust 側錯誤換回本模組的型別，訊息文字與參考版相同
    assert type(exc_info.value) is facade_messages.RfbStreamError
    assert str(exc_info.value) == "unsupported server message type 250"

    # 錯誤後壞 byte 會留在緩衝區、重餵仍報同一個錯，編碼錯誤要用新的 splitter
    bad_encoding = _fb_update(_rect(0, 0, 1, 1, 42, b"\x00" * 64))
    with pytest.raises(facade_messages.RfbStreamError) as exc_info:
        facade_messages.ServerMessageSplitter(800, 600).feed(bad_encoding)
    assert str(exc_info.value) == "unsupported encoding 42"


@pytest.mark.parametrize("w,h", [(0, 0), (0, 5), (5, 0), (1, 1), (17, 33)])
def test_zero_and_edge_hextile_rects(w: int, h: int) -> None:
    # 0 尺寸 rect 沒有任何圖塊資料；其餘尺寸用全 Raw 圖塊
    payload = b""
    if w and h:
        parts = []
        for tile_y in range(0, h, 16):
            for tile_x in range(0, w, 16):
                tile_w, tile_h = min(16, w - tile_x), min(16, h - tile_y)
                parts.append(b"\x01" + bytes(tile_w * tile_h * PIXEL_BYTES))
        payload = b"".join(parts)
    stream = _fb_update(_rect(0, 0, w, h, 5, payload))
    _assert_same(800, 600, _chunks(stream, 5))


def test_unknown_message_type_raises_and_resets() -> None:
    _assert_same(800, 600, [b"\xfa", b"\xfa", b"\x02"])


def test_unknown_encoding_raises_and_resets() -> None:
    bad = _fb_update(_rect(0, 0, 1, 1, 42, b"\x00" * 64))
    _assert_same(800, 600, [bad, bad, b"\x02"])


def test_error_after_complete_message_in_same_feed() -> None:
    good = _fb_update(_rect(0, 0, 1, 1, 0, b"\x00" * PIXEL_BYTES))
    # good 先被切出再報錯：good 不回傳，但緩衝區已移除；壞 byte 保留，
    # 之後餵有效資料仍因緩衝區開頭是壞 byte 而報錯。
    _assert_same(800, 600, [good + b"\xfa", b"\x02", b"\x02"])


def test_empty_feed_returns_no_messages() -> None:
    _assert_same(800, 600, [b"", b""])
    native = skylab_native.vnc.ServerMessageSplitter(800, 600)
    assert native.feed(b"") == []


def test_feed_returns_list_of_bytes() -> None:
    native = skylab_native.vnc.ServerMessageSplitter(800, 600)
    msg = _fb_update(_rect(0, 0, 1, 1, 0, b"\x00" * PIXEL_BYTES))
    out = native.feed(msg)
    assert isinstance(out, list)
    assert out == [msg]
    assert all(type(item) is bytes for item in out)


def _random_hextile_payload(rng: random.Random, w: int, h: int) -> bytes:
    parts = []
    for tile_y in range(0, h, 16):
        for tile_x in range(0, w, 16):
            tile_w, tile_h = min(16, w - tile_x), min(16, h - tile_y)
            kind = rng.randrange(6)
            if kind == 0:  # Raw
                parts.append(
                    b"\x01"
                    + bytes(
                        rng.randrange(256) for _ in range(tile_w * tile_h * PIXEL_BYTES)
                    )
                )
            elif kind == 1:  # Background + Foreground
                parts.append(b"\x06" + bytes(8))
            elif kind == 2:  # AnySubrects 未上色
                n = rng.randrange(4)
                parts.append(b"\x08" + bytes([n]) + bytes(2 * n))
            elif kind == 3:  # 上色 subrects
                n = rng.randrange(3)
                parts.append(b"\x18" + bytes([n]) + bytes(6 * n))
            elif kind == 4:  # 只有 Background
                parts.append(b"\x02" + bytes(PIXEL_BYTES))
            else:  # 無旗標
                parts.append(b"\x00")
    return b"".join(parts)


def _random_valid_stream(rng: random.Random) -> bytes:
    messages = []
    for _ in range(rng.randrange(1, 5)):
        choice = rng.randrange(6)
        if choice == 0:
            w, h = rng.randrange(1, 40), rng.randrange(1, 40)
            messages.append(
                _fb_update(_rect(0, 0, w, h, 0, bytes(w * h * PIXEL_BYTES)))
            )
        elif choice == 1:
            messages.append(_fb_update(_rect(0, 0, 3, 3, 1, b"\x00\x00\x00\x00")))
        elif choice == 2:
            w, h = rng.randrange(1, 48), rng.randrange(1, 48)
            messages.append(
                _fb_update(_rect(0, 0, w, h, 5, _random_hextile_payload(rng, w, h)))
            )
        elif choice == 3:
            messages.append(
                _fb_update(
                    _rect(
                        0, 0, rng.randrange(640, 2000), rng.randrange(480, 1200), -223
                    )
                )
            )
        elif choice == 4:
            n = rng.randrange(4)
            messages.append(struct.pack(">BBHH", 1, 0, 0, n) + bytes(6 * n))
        else:
            text = bytes(rng.randrange(256) for _ in range(rng.randrange(10)))
            messages.append(struct.pack(">BxxxI", 3, len(text)) + text)
    return b"".join(messages)


def test_random_valid_streams_match_reference() -> None:
    rng = random.Random(20270101)
    for _ in range(60):
        stream = _random_valid_stream(rng)
        chunk_size = rng.choice([1, 2, 3, 7, 16, 64, 997, len(stream)])
        _assert_same(800, 600, _chunks(stream, chunk_size))


def test_random_garbage_streams_match_reference() -> None:
    rng = random.Random(20270102)
    for _ in range(80):
        stream = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 200)))
        chunk_size = rng.choice([1, 3, 8, 64])
        _assert_same(800, 600, _chunks(stream, chunk_size))


def test_random_streams_with_variable_chunk_boundaries_match_reference() -> None:
    # 每個分片長度隨機（1–17 bytes），用來模擬真實網路分片落在任意位置；
    # 這是 cargo-fuzz 不可得時的隨機輸入補強，專門抓續傳游標錯位。
    rng = random.Random(20270104)
    for _ in range(150):
        if rng.random() < 0.5:
            stream = _random_valid_stream(rng)
        else:
            stream = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 300)))
        chunks = []
        offset = 0
        while offset < len(stream):
            size = rng.randrange(1, 18)
            chunks.append(stream[offset : offset + size])
            offset += size
        _assert_same(800, 600, chunks)


def test_random_corrupted_streams_match_reference() -> None:
    rng = random.Random(20270103)
    for _ in range(40):
        stream = bytearray(_random_valid_stream(rng))
        for _ in range(rng.randrange(1, 4)):
            stream[rng.randrange(len(stream))] = rng.randrange(256)
        _assert_same(800, 600, _chunks(bytes(stream), rng.choice([1, 5, 33])))
