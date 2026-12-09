#!/usr/bin/env python3
"""多把 ccai_* 金鑰對公開 Campus AI API 的壓測入口（用法見 --help）。

實作在 ai_api_live/；一次健檢請用 ai_api_health_live.py。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from ai_api_live import cli, core, env, http, load  # noqa: E402

_PARTS = (core, env, http, load, cli)

# 實作已拆到 ai_api_live/；這裡把所有名稱（含私有）原樣露出，舊的 import 與測試照舊使用。
for _part in _PARTS:
    for _name, _value in vars(_part).items():
        if not _name.startswith("__"):
            globals()[_name] = _value


class _Facade(types.ModuleType):
    """對這個模組設定名稱時，同步改到實際使用該名稱的子模組。

    舊測試以 ``monkeypatch.setattr(ai_api_load, "_request_one", ...)`` 取代函式；
    拆開後函式在別的模組呼叫它，所以設定要同步過去才會生效。
    """

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        for part in _PARTS:
            if name in vars(part):
                setattr(part, name, value)


sys.modules[__name__].__class__ = _Facade

if __name__ == "__main__":
    raise SystemExit(main())  # noqa: F821
