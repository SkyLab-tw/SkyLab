"""正式映像不可裝進 dev 群組的套件。

``backend/pyproject.toml`` 的 ``[dependency-groups] dev`` 有 pytest、mypy、
ruff 等開發工具；``uv sync`` 預設會把 dev 群組裝進來，所以 Dockerfile 裡
每一處 ``uv sync`` 都必須帶 ``--no-dev``，否則 backend、worker、prestart
共用的映像會帶著執行期用不到的套件。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "backend" / "Dockerfile"


def _uv_sync_commands() -> list[str]:
    """把 Dockerfile 的續行接起來後，取出每一處 ``uv sync`` 指令。"""
    text = DOCKERFILE.read_text(encoding="utf-8")
    joined = re.sub(r"\\\r?\n", " ", text)
    commands: list[str] = []
    for line in joined.splitlines():
        if line.strip().startswith("#"):
            continue
        # uv sync 位在 RUN --mount=... 的尾端，取到下一個 && 或行尾為止
        for match in re.finditer(r"\buv\s+sync\b(.*?)(?=\s*&&|$)", line):
            commands.append(f"uv sync{match.group(1)}".strip())
    return commands


def test_dockerfile_has_uv_sync_commands_to_check() -> None:
    # 找不到指令時下面的測試會空過，所以先確認掃描真的抓得到
    assert len(_uv_sync_commands()) >= 2


def test_every_uv_sync_in_the_production_image_excludes_dev() -> None:
    for command in _uv_sync_commands():
        tokens = command.split()
        assert "--no-dev" in tokens, f"正式映像的 uv sync 沒有排除 dev 群組：{command}"
        assert "--all-groups" not in tokens
        assert "--group=dev" not in tokens
        assert not any(
            token == "--group" and next_token == "dev"
            for token, next_token in zip(tokens, tokens[1:], strict=False)
        ), f"uv sync 明確裝了 dev 群組：{command}"
