"""後端映像的 build context 是專案根目錄，Docker 只讀根目錄的
``.dockerignore``，所以本機產生的 Python 位元組碼與快取必須在那裡排除；
放在 ``backend/`` 底下的 ``.dockerignore`` 根本不會被讀到。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ROOT_DOCKERIGNORE = ROOT / ".dockerignore"
BACKEND_DOCKERIGNORE = ROOT / "backend" / ".dockerignore"


def _active_patterns(path: Path) -> list[str]:
    """讀出 .dockerignore 的有效規則（跳過空白行與註解）。"""
    patterns: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            patterns.append(stripped)
    return patterns


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    """把 .dockerignore 的規則翻成正規表示式：``**/`` 可對應零個以上的
    目錄，``*`` 與 ``?`` 不跨目錄分隔符。"""
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            parts.append("[^/]")
            index += 1
        elif pattern[index] == "[":
            end = pattern.find("]", index + 1)
            if end == -1:
                parts.append(re.escape("["))
                index += 1
            else:
                body = pattern[index + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                index = end + 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(parts))


def _matches(pattern: str, path: str) -> bool:
    """規則是否命中路徑：命中目錄本身即代表底下所有檔案都被排除；
    不含斜線的規則對照路徑的任一層名稱。"""
    regex = _pattern_regex(pattern)
    if "/" not in pattern:
        return any(regex.fullmatch(component) for component in path.split("/"))
    prefixes: list[str] = []
    current = ""
    for component in path.split("/"):
        current = f"{current}/{component}" if current else component
        prefixes.append(current)
    return any(regex.fullmatch(prefix) for prefix in prefixes)


def _is_ignored(path: str, patterns: list[str]) -> bool:
    """依 .dockerignore 的順序套用規則，後面的規則（含 ``!`` 的否定）
    覆蓋前面的結果。"""
    ignored = False
    for raw in patterns:
        negated = raw.startswith("!")
        pattern = raw[1:] if negated else raw
        if _matches(pattern.rstrip("/"), path):
            ignored = not negated
    return ignored


def test_root_dockerignore_covers_python_local_artifacts() -> None:
    patterns = _active_patterns(ROOT_DOCKERIGNORE)
    required = {
        "**/__pycache__",
        "**/*.pyc",
        "**/*.egg-info",
        "**/.coverage",
        "**/htmlcov",
        "**/.pytest_cache",
        "**/.mypy_cache",
        "**/.ruff_cache",
    }
    assert not required.difference(patterns), (
        f"根目錄 .dockerignore 缺少 Python 本機產物的規則：{sorted(required.difference(patterns))}"
    )


def test_python_local_artifacts_are_ignored() -> None:
    patterns = _active_patterns(ROOT_DOCKERIGNORE)
    artifacts = [
        "backend/app/__pycache__/config.cpython-312.pyc",
        "backend/app/core/__pycache__/config.cpython-313.pyc",
        "backend/app/core/config.pyc",
        "__pycache__/x.pyc",
        "x.pyc",
        "backend/app.egg-info/PKG-INFO",
        "app.egg-info/PKG-INFO",
        ".coverage",
        "backend/.coverage",
        "htmlcov/index.html",
        "backend/htmlcov/index.html",
        ".pytest_cache/v/cache/lastfailed",
        "backend/.pytest_cache/v/cache/lastfailed",
        ".mypy_cache/3.12/cache.db",
        "backend/.mypy_cache/3.12/cache.db",
        ".ruff_cache/0.8.0/12345",
        "backend/.ruff_cache/0.8.0/12345",
    ]
    for artifact in artifacts:
        assert _is_ignored(artifact, patterns), f"本機產物未被排除：{artifact}"


def test_build_inputs_are_not_ignored() -> None:
    patterns = _active_patterns(ROOT_DOCKERIGNORE)
    inputs = [
        "uv.lock",
        "pyproject.toml",
        "package.json",
        "bun.lock",
        ".env.example",
        "backend/.env.example",
        "backend/pyproject.toml",
        "backend/alembic.ini",
        "backend/app/main.py",
        "backend/app/core/config.py",
        "backend/scripts/prestart.sh",
        "backend/config/username_policy.yaml",
        "backend/config/system-ai.json",
        "gateway/install.sh",
        "frontend/package.json",
        "frontend/nginx.conf",
        "frontend/src/App.jsx",
        "frontend/src/main.jsx",
    ]
    for build_input in inputs:
        assert not _is_ignored(build_input, patterns), (
            f"映像建置需要的檔案被誤排除：{build_input}"
        )


def test_backend_dockerignore_has_no_rules_and_points_to_root() -> None:
    assert _active_patterns(BACKEND_DOCKERIGNORE) == [], (
        "backend/.dockerignore 不會被 Docker 讀取，裡面不該有任何有效規則"
    )
    text = BACKEND_DOCKERIGNORE.read_text(encoding="utf-8")
    assert ".dockerignore" in text
    assert "根目錄" in text
