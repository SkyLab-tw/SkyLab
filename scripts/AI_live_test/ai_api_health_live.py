#!/usr/bin/env python3
"""AI API 真實環境一次健檢（用法見檔案內說明，之後補完整）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ai_api_live.health_cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
