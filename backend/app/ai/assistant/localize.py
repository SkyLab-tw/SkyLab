"""助手附在回答下的卡片（頁面按鈕、流程卡）照使用者的介面語言顯示。

中文寫在畫面 YAML、``catalog.py`` 與 ``flows.py``，模型讀的也是中文；英日文在
``app/locales/{en,ja}/ai_assistant_pages.json`` 與 ``ai_assistant_flows.json``。
找不到翻譯就沿用中文，畫面上不會出現原始的鍵。
"""

from __future__ import annotations

from app.core.i18n import DEFAULT_LANGUAGE, translate


def localized(key: str, lang: str, fallback: str, **params: object) -> str:
    """``lang`` 的翻譯；中文介面或沒有翻譯時回 ``fallback``（已經組好的中文）。"""
    if lang == DEFAULT_LANGUAGE:
        return fallback
    value = translate(key, lang, **params)
    return fallback if value == key else value
