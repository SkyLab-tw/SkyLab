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


def _benchmark_rfb() -> dict[str, float]:
    """以小分片餵入 Raw FramebufferUpdate，量測 ServerMessageSplitter。"""
    payload = (
        struct.pack(">BBH", 0, 0, 1)
        + struct.pack(">HHHHi", 0, 0, 64, 64, 0)
        + bytes(64 * 64 * reference_vnc.PIXEL_BYTES)
    )
    splitter = reference_vnc.ServerMessageSplitter(1920, 1080)
    messages = 0
    start = time.perf_counter()
    for _ in range(_RFB_REPETITIONS):
        for offset in range(0, len(payload), 997):
            messages += len(splitter.feed(payload[offset : offset + 997]))
    return {"cpu_seconds": time.perf_counter() - start, "messages": messages}


def _benchmark_replay() -> dict[str, float]:
    """反覆 append 帶模式切換的輸出並取 snapshot，量測 ReplayBuffer。"""
    buffer = reference_terminal_replay.ReplayBuffer(max_bytes=4096)
    chunk = b"\x1b[?1049h\x1b[?25l" + b"x" * 512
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


_BENCHMARKS = {
    "rfb": _benchmark_rfb,
    "replay": _benchmark_replay,
    "diagnostics": _benchmark_diagnostics,
}


def run_benchmark(name: str) -> dict[str, float]:
    """量測指定 Python 參考實作的 CPU 時間。

    ``name`` 可為 ``"rfb"``、``"replay"`` 或 ``"diagnostics"``；
    回傳 ``{"cpu_seconds": float, "messages": int}``。
    """
    try:
        benchmark = _BENCHMARKS[name]
    except KeyError:
        raise ValueError(f"unknown benchmark: {name!r}") from None
    return benchmark()
