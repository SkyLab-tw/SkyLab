"""回歸測試：AI API 使用手冊的錯誤代碼表要列出展開後 sequence 過多的 400。

`too_many_sequences` 在扣點之前回傳，原因與處理方式都寫在手冊裡；
少了這一列，使用者就看不到該降低 `n`／`best_of` 或拆分 `prompt`
陣列、且這類請求不扣點。
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _manual_lines(rel_path: str) -> list[str]:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8").splitlines()


def _row_index(lines: list[str], prefix: str) -> int:
    for index, line in enumerate(lines):
        if line.startswith(prefix):
            return index
    raise AssertionError(f"找不到以 {prefix!r} 開頭的列")


@pytest.mark.parametrize(
    ("rel_path", "required"),
    [
        (
            "website/guides/ai-api-user-manual.md",
            ["`n`", "`best_of`", "`prompt`", "16", "take no points"],
        ),
        (
            "website/zh-TW/guides/ai-api-user-manual.md",
            ["`n`", "`best_of`", "`prompt`", "16", "不扣點"],
        ),
    ],
)
def test_manuals_document_too_many_sequences(
    rel_path: str, required: list[str]
) -> None:
    lines = _manual_lines(rel_path)
    unsupported = _row_index(lines, "| 400 `unsupported_parameter`")
    too_many = _row_index(lines, "| 400 `too_many_sequences` |")
    not_allowed = _row_index(lines, "| 403 `model_not_allowed` |")
    assert unsupported < too_many < not_allowed
    for phrase in required:
        assert phrase in lines[too_many], (rel_path, phrase)
