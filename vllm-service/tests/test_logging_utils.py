"""背景啟動時 Logger 的輸出必須即時寫出，不可留在 stdout 緩衝區。"""

from __future__ import annotations

import sys

from utils.logging_utils import Logger, get_logger


class _FakeStream:
    def __init__(self) -> None:
        self.writes: list[str] = []
        self.flush_count = 0
        self.reconfigure_calls: list[dict] = []

    def isatty(self) -> bool:
        return False

    def write(self, text: str) -> int:
        self.writes.append(text)
        return len(text)

    def flush(self) -> None:
        self.flush_count += 1

    def reconfigure(self, **kwargs) -> None:
        self.reconfigure_calls.append(kwargs)


class _StreamWithoutReconfigure(_FakeStream):
    reconfigure = None  # type: ignore[assignment]


def test_logger_flushes_every_message(monkeypatch) -> None:
    stdout = _FakeStream()
    stderr = _FakeStream()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    logger = Logger("Test")

    logger.debug("debug 訊息")
    logger.info("info 訊息")
    logger.success("success 訊息")
    logger.section("標題")
    assert stdout.flush_count >= 6  # 三則訊息加 section 的三行
    assert any("debug 訊息" in text for text in stdout.writes)
    assert any("標題" in text for text in stdout.writes)

    logger.warning("warning 訊息")
    logger.error("error 訊息")
    assert stderr.flush_count == 2
    assert any("warning 訊息" in text for text in stderr.writes)
    assert any("error 訊息" in text for text in stderr.writes)


def test_get_logger_enables_line_buffering(monkeypatch) -> None:
    stdout = _FakeStream()
    monkeypatch.setattr(sys, "stdout", stdout)

    get_logger("Test")

    assert {"line_buffering": True} in stdout.reconfigure_calls


def test_logger_tolerates_stdout_without_reconfigure(monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdout", _StreamWithoutReconfigure())
    monkeypatch.setattr(sys, "stderr", _FakeStream())

    logger = Logger("Test")

    logger.info("仍可輸出")
