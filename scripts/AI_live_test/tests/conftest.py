"""本資料夾測試的共用設定：找到 ai_api_live 套件，並直接執行 async 測試。

不依賴 backend 的 asyncio_mode 設定（從這個資料夾單獨跑時沒有）。
"""

import asyncio
import inspect
import os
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


@pytest.fixture(autouse=True)
def _isolate_ai_api_process_environment(monkeypatch):
    """離線健檢測試只用暫存 env 檔，不吃開發者行程環境裡的真金鑰。

    ``load_local_values`` 會讓行程環境的 ``CCAI_API_KEY_*`` 與
    ``AI_API_PUBLIC_BASE_URL`` 覆蓋 env 檔的值；若不隔離，匯出過
    這些變數的 shell 會讓假代理回 401、或讓原本只有一把金鑰的
    測試因環境補出金鑰而不再觸發「至少兩把」的設定錯誤。
    """
    for name in list(os.environ):
        if name.startswith("CCAI_API_KEY_") or name in {
            "AI_API_PUBLIC_BASE_URL",
            "AI_API_CAPACITY",
            "AI_API_SEATS",
        }:
            monkeypatch.delenv(name, raising=False)
    yield


@pytest.fixture(autouse=True)
def _offline_model_capabilities(tmp_path, monkeypatch):
    """腳本載入 backend 後，模型能力判斷不連真的閘道、不讀寫本機生成檔。

    需要判斷結果的測試用 ``model_capabilities.install`` 自己指定。
    """
    module = sys.modules.get("app.infrastructure.ai.model_capabilities")
    if module is None:
        yield
        return
    import httpx

    def refuse(request):
        raise httpx.ConnectError("model capabilities are offline in tests", request=request)

    monkeypatch.setattr(module, "_default_transport", httpx.MockTransport(refuse))
    monkeypatch.setattr(module, "CAPABILITIES_FILE", tmp_path / "model-capabilities.json")
    module.reset()
    yield
    module.reset()
