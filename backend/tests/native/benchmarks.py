"""Python 參考實作基準：量測 VNC 切框、terminal 重播與診斷遮蔽的 CPU 時間。

供後續 Rust 實作做差異比對與加速驗證。量測只包住參考實作的呼叫，
工作負載的建置放在計時之外；``messages`` 是該次量測實際處理的
訊息／區塊／樣本數。
"""

from __future__ import annotations

import struct
import time

from tests.native import (
    reference_diagnostics,
    reference_terminal_replay,
    reference_vnc,
)

_RFB_REPETITIONS = 200
_REPLAY_REPETITIONS = 200
_DIAGNOSTICS_REPETITIONS = 100


def _rfb_payload() -> bytes:
    return (
        struct.pack(">BBH", 0, 0, 1)
        + struct.pack(">HHHHi", 0, 0, 64, 64, 0)
        + bytes(64 * 64 * reference_vnc.PIXEL_BYTES)
    )


def _benchmark_rfb() -> dict[str, float]:
    """以小分片餵入 Raw FramebufferUpdate，量測 ServerMessageSplitter。"""
    payload = _rfb_payload()
    splitter = reference_vnc.ServerMessageSplitter(1920, 1080)
    messages = 0
    start = time.perf_counter()
    for _ in range(_RFB_REPETITIONS):
        for offset in range(0, len(payload), 997):
            messages += len(splitter.feed(payload[offset : offset + 997]))
    return {"cpu_seconds": time.perf_counter() - start, "messages": messages}


def _benchmark_rfb_native() -> dict[str, float]:
    """與 ``_benchmark_rfb`` 相同工作量，量測 Rust ``skylab_native.vnc`` 版。"""
    import skylab_native.vnc

    payload = _rfb_payload()
    splitter = skylab_native.vnc.ServerMessageSplitter(1920, 1080)
    messages = 0
    start = time.perf_counter()
    for _ in range(_RFB_REPETITIONS):
        for offset in range(0, len(payload), 997):
            messages += len(splitter.feed(payload[offset : offset + 997]))
    return {"cpu_seconds": time.perf_counter() - start, "messages": messages}


def _replay_chunk() -> bytes:
    return b"\x1b[?1049h\x1b[?25l" + b"x" * 512


def _benchmark_replay() -> dict[str, float]:
    """反覆 append 帶模式切換的輸出並取 snapshot，量測 ReplayBuffer。"""
    buffer = reference_terminal_replay.ReplayBuffer(max_bytes=4096)
    chunk = _replay_chunk()
    start = time.perf_counter()
    for _ in range(_REPLAY_REPETITIONS):
        buffer.append(chunk)
        buffer.snapshot()
    return {"cpu_seconds": time.perf_counter() - start, "messages": _REPLAY_REPETITIONS}


def _benchmark_replay_native() -> dict[str, float]:
    """與 ``_benchmark_replay`` 相同工作量，量測 Rust ``skylab_native.terminal_replay`` 版。"""
    import skylab_native.terminal_replay

    buffer = skylab_native.terminal_replay.ReplayBuffer(max_bytes=4096)
    chunk = _replay_chunk()
    start = time.perf_counter()
    for _ in range(_REPLAY_REPETITIONS):
        buffer.append(chunk)
        buffer.snapshot()
    return {"cpu_seconds": time.perf_counter() - start, "messages": _REPLAY_REPETITIONS}


_DIAGNOSTIC_SAMPLES = (
    'curl -H "Authorization: Bearer abcdefghijklmnop" https://example.test/',
    "postgres://admin:hunter2@db.internal:5432/app",
    'DB_PASSWORD="s3cret-value" API_KEY=abcdef0123456789',
    "--password=hunter2 --token abcdefghijklmnop",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIfake\n-----END RSA PRIVATE KEY-----",
    "systemd[1]: Started nginx.service. Basic System ok",
)


def _benchmark_diagnostics() -> dict[str, float]:
    """反覆遮蔽含敏感值的樣本，量測 redact_sensitive_text。"""
    messages = 0
    start = time.perf_counter()
    for _ in range(_DIAGNOSTICS_REPETITIONS):
        for sample in _DIAGNOSTIC_SAMPLES:
            reference_diagnostics.redact_sensitive_text(sample)
            messages += 1
    return {"cpu_seconds": time.perf_counter() - start, "messages": messages}


def _benchmark_diagnostics_native() -> dict[str, float]:
    """與 ``_benchmark_diagnostics`` 相同工作量，量測 Rust
    ``skylab_native.diagnostics.redact_sensitive_text`` 版。"""
    import skylab_native.diagnostics

    messages = 0
    start = time.perf_counter()
    for _ in range(_DIAGNOSTICS_REPETITIONS):
        for sample in _DIAGNOSTIC_SAMPLES:
            skylab_native.diagnostics.redact_sensitive_text(sample)
            messages += 1
    return {"cpu_seconds": time.perf_counter() - start, "messages": messages}


_CLIENT_REPETITIONS = 200
_CLIENT_PAYLOAD_REPEATS = 20


def _client_payload() -> bytes:
    pattern = (
        b"\x00"
        + bytes(19)  # SetPixelFormat
        + struct.pack(">BxH", 2, 3)
        + struct.pack(">iii", 5, 1, -223)  # SetEncodings
        + struct.pack(">BBxxI", 4, 1, 0x41)  # KeyEvent down
        + struct.pack(">BBHHHH", 3, 1, 0, 0, 800, 600)  # FramebufferUpdateRequest
        + struct.pack(">BBHII", 255, 0, 1, 0x41, 30)  # QEMU Extended Key Event
        + struct.pack(">BBHH", 5, 1, 10, 20)  # PointerEvent
        + struct.pack(">BxxxI", 6, 2)
        + b"hi"  # ClientCutText
        + struct.pack(">Bxxxi", 6, -3)
        + b"abc"  # ClientCutText 負長度
    )
    return pattern * _CLIENT_PAYLOAD_REPEATS


def _benchmark_client_splitter() -> dict[str, float]:
    """以 997-byte 分片餵入 client 訊息混合流，量測 ClientMessageSplitter。"""
    payload = _client_payload()
    splitter = reference_vnc.ClientMessageSplitter()
    messages = 0
    start = time.perf_counter()
    for _ in range(_CLIENT_REPETITIONS):
        for offset in range(0, len(payload), 997):
            messages += len(splitter.feed(payload[offset : offset + 997]))
    return {"cpu_seconds": time.perf_counter() - start, "messages": messages}


def _benchmark_client_splitter_native() -> dict[str, float]:
    """與 ``_benchmark_client_splitter`` 相同工作量，量測 Rust 版。"""
    import skylab_native.vnc

    payload = _client_payload()
    splitter = skylab_native.vnc.ClientMessageSplitter()
    messages = 0
    start = time.perf_counter()
    for _ in range(_CLIENT_REPETITIONS):
        for offset in range(0, len(payload), 997):
            messages += len(splitter.feed(payload[offset : offset + 997]))
    return {"cpu_seconds": time.perf_counter() - start, "messages": messages}


def _filter_payload() -> bytes:
    return _client_payload()


def _benchmark_filter() -> dict[str, float]:
    """握手完成後以 997-byte 分片餵入未攔截的 client 流，量測 ConsoleInputFilter。"""
    payload = _filter_payload()
    input_filter = reference_vnc.ConsoleInputFilter()
    input_filter.feed(b"RFB 003.008\n" + b"\x01" + b"\x01", blocked=False)
    frames = 0
    start = time.perf_counter()
    for _ in range(_CLIENT_REPETITIONS):
        for offset in range(0, len(payload), 997):
            frames += len(
                input_filter.feed(payload[offset : offset + 997], blocked=False)
            )
    return {"cpu_seconds": time.perf_counter() - start, "messages": frames}


def _benchmark_filter_native() -> dict[str, float]:
    """與 ``_benchmark_filter`` 相同工作量，量測 Rust 版。"""
    import skylab_native.vnc

    payload = _filter_payload()
    input_filter = skylab_native.vnc.ConsoleInputFilter()
    input_filter.feed(b"RFB 003.008\n" + b"\x01" + b"\x01", blocked=False)
    frames = 0
    start = time.perf_counter()
    for _ in range(_CLIENT_REPETITIONS):
        for offset in range(0, len(payload), 997):
            frames += len(
                input_filter.feed(payload[offset : offset + 997], blocked=False)
            )
    return {"cpu_seconds": time.perf_counter() - start, "messages": frames}


_BENCHMARKS = {
    "rfb": _benchmark_rfb,
    "rfb-native": _benchmark_rfb_native,
    "replay": _benchmark_replay,
    "replay-native": _benchmark_replay_native,
    "diagnostics": _benchmark_diagnostics,
    "diagnostics-native": _benchmark_diagnostics_native,
    "client-splitter": _benchmark_client_splitter,
    "client-splitter-native": _benchmark_client_splitter_native,
    "filter": _benchmark_filter,
    "filter-native": _benchmark_filter_native,
}


def run_benchmark(name: str) -> dict[str, float]:
    """量測指定 Python 參考實作的 CPU 時間。

    ``name`` 可為 ``"rfb"``、``"rfb-native"``、``"replay"``、
    ``"replay-native"``、``"diagnostics"``、``"diagnostics-native"``、
    ``"client-splitter"``、``"client-splitter-native"``、``"filter"`` 或
    ``"filter-native"``；回傳 ``{"cpu_seconds": float, "messages": int}``。
    """
    try:
        benchmark = _BENCHMARKS[name]
    except KeyError:
        raise ValueError(f"unknown benchmark: {name!r}") from None
    return benchmark()
