"""用量手動腳本的設定來源：.env 在 repo 根目錄，預設網址與 .env.example 一致。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parent / "test_ai_api_usage.py"
_SPEC = importlib.util.spec_from_file_location("test_ai_api_usage_script", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
usage_script = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = usage_script
_SPEC.loader.exec_module(usage_script)


def test_default_dotenv_path_is_repo_root() -> None:
    # 這個測試檔與腳本同在 backend/tests/，repo 根目錄同樣是往上兩層；
    # 若腳本只往上層，預期路徑就會變成 backend/tests/.env。
    assert usage_script.default_dotenv_path() == (
        Path(__file__).resolve().parents[2] / ".env"
    )
