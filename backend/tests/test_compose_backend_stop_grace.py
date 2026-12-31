"""backend 關閉時的寬限時間必須長過背景執行器的等待時間。

背景執行器關閉先等 30 秒才取消任務，之後還要排空 SSH 執行緒並把
run 標成 failed；Docker 預設的 10 秒寬限會在取消送達前就 SIGKILL，
run 會停在 running 等啟動回收。
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _duration_seconds(value: object) -> float:
    assert isinstance(value, str), f"stop_grace_period 應為字串，實際是 {value!r}"
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m|h)", value)
    assert match is not None, f"無法解析的 stop_grace_period: {value!r}"
    amount = float(match.group(1))
    return amount * {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[match.group(2)]


def test_backend_stop_grace_period_exceeds_background_shutdown_wait() -> None:
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    grace = _duration_seconds(compose["services"]["backend"]["stop_grace_period"])
    assert grace > 30.0
