"""回歸測試：AI API 使用手冊要寫入口的每把金鑰／每帳號上限，
以及煙霧測試腳本對嵌入模型的處理。

入口上限寫在 ``backend/app/api/ai_capacity.py``（全站 64、每把金鑰 32、
每帳號 32）；`verify-ai-api-cutover.sh` 對嵌入模型送 embeddings 請求，
且可用 `AI_API_SMOKE_EMBEDDING_MODELS` 指定模型清單辨識不出來的嵌入模型。
少了這些說明，使用者會以為入口只有全站上限、煙霧測試只測聊天模型。
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _manual_text(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


def _line_containing(text: str, needle: str) -> str:
    for line in text.splitlines():
        if needle in line:
            return line
    raise AssertionError(f"找不到包含 {needle!r} 的行")


@pytest.mark.parametrize(
    ("rel_path", "entrance_needle", "entrance_required"),
    [
        (
            "website/guides/ai-api-user-manual.md",
            "At most 64 requests can be at the entrance",
            ["per-key", "per-account", "32", "503"],
        ),
        (
            "website/zh-TW/guides/ai-api-user-manual.md",
            "排隊前的入口同一時間最多 64 個請求",
            ["每把金鑰", "每帳號", "32", "503"],
        ),
    ],
)
def test_manuals_document_per_key_and_per_account_ingress_limits(
    rel_path: str, entrance_needle: str, entrance_required: list[str]
) -> None:
    line = _line_containing(_manual_text(rel_path), entrance_needle)
    for phrase in entrance_required:
        assert phrase in line, (rel_path, phrase)


@pytest.mark.parametrize(
    ("rel_path", "required"),
    [
        (
            "website/guides/ai-api-user-manual.md",
            [
                "AI_API_SMOKE_EMBEDDING_MODELS",
                "embeddings request",
                "embedding models",
                "`mode`",
                "`supported_endpoints`",
            ],
        ),
        (
            "website/zh-TW/guides/ai-api-user-manual.md",
            [
                "AI_API_SMOKE_EMBEDDING_MODELS",
                "embeddings 請求",
                "嵌入模型",
                "`mode`",
                "`supported_endpoints`",
            ],
        ),
    ],
)
def test_manuals_document_embedding_smoke_checks(
    rel_path: str, required: list[str]
) -> None:
    text = _manual_text(rel_path)
    if "zh-TW" in rel_path:
        start = text.index("`verify-ai-api-cutover.sh` 需要 curl")
    else:
        start = text.index("`verify-ai-api-cutover.sh` needs curl")
    paragraph = text[start : text.index("\n\n", start)]
    for phrase in required:
        assert phrase in paragraph, (rel_path, phrase)
