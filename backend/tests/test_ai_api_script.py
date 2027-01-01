"""手動腳本 test_ai_api.py 的串流解析與速率限制判讀回歸測試。

腳本本身在 conftest 的 collect_ignore 裡（不是 pytest 測試），這裡以
importlib 載入它，只測純函式與以假 httpx 客戶端餵入的流程。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent / "test_ai_api.py"
_SPEC = importlib.util.spec_from_file_location("test_ai_api_manual_script", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
script = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = script
_SPEC.loader.exec_module(script)


# ─── 速率限制：發送量規劃與 scope 分類 ───────────────────────────────────────


def test_plan_caps_concurrent_at_max_in_progress_and_exceeds_remaining() -> None:
    status = {"remaining": 20, "max_in_progress": 3, "limit_per_minute": 20}
    assert script._plan_rate_limit_test(status, 19, 6) == (3, 22)


def test_plan_keeps_requested_concurrent_when_in_progress_is_unlimited() -> None:
    status = {"remaining": 20, "max_in_progress": None}
    assert script._plan_rate_limit_test(status, 19, 6) == (19, 6)
