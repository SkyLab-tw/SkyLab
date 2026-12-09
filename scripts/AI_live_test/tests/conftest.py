"""本資料夾測試的共用設定：找到 ai_api_live 套件，並直接執行 async 測試。

不依賴 backend 的 asyncio_mode 設定（從這個資料夾單獨跑時沒有）。
"""

import asyncio
import inspect
import sys
from pathlib import Path

import pytest

# ai_api_live 套件在上一層資料夾
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    if not inspect.iscoroutinefunction(pyfuncitem.obj):
        return None
    kwargs = {
        name: pyfuncitem.funcargs[name] for name in pyfuncitem._fixtureinfo.argnames
    }
    asyncio.run(pyfuncitem.obj(**kwargs))
    return True
