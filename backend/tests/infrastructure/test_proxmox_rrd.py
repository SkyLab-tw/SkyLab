"""PVE rrddata 純函式輔助（時間框選擇、取樣間隔推估）。"""

from __future__ import annotations

import pytest

from app.infrastructure.proxmox.rrd import (
    timeframe_for_window,
)


@pytest.mark.parametrize(
    ("window_hours", "expected"),
    [
        (1, "hour"),
        (2, "day"),
        (24, "day"),
        # 預設 48h 閒置視窗、72h 挖礦視窗都超過 day 框（約 35h），必須升到 week
        (25, "week"),
        (48, "week"),
        (72, "week"),
        (24 * 7, "week"),
        (24 * 7 + 1, "month"),
        (24 * 30, "month"),
        (24 * 30 + 1, "year"),
    ],
)
def test_timeframe_for_window(window_hours: int, expected: str) -> None:
    assert timeframe_for_window(window_hours) == expected
