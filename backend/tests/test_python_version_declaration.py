"""宣告的最低 Python 版本要涵蓋程式實際用到的標準庫（``datetime.UTC`` 從 3.11 才有），
而且 CI、正式映像與文件站建置都用同一版，才不會測的是一版、上線的是另一版。"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_UTC_USAGE = re.compile(r"\bdatetime\.UTC\b|^from datetime import [^\n]*\bUTC\b", re.MULTILINE)
_REQUIRES_PYTHON = re.compile(r'^requires-python\s*=\s*"([^"]+)"', re.MULTILINE)


def _requires_python(path: Path) -> str:
    match = _REQUIRES_PYTHON.search(path.read_text(encoding="utf-8"))
    assert match, f"{path} 沒有 requires-python"
    return match.group(1).replace(" ", "")


def test_requires_python_covers_datetime_utc_usage() -> None:
    uses_utc = [
        path
        for path in (ROOT / "backend").rglob("*.py")
        if ".venv" not in path.parts and _UTC_USAGE.search(path.read_text(encoding="utf-8"))
    ]
    lower = re.search(r">=3\.(\d+)", _requires_python(ROOT / "backend/pyproject.toml"))

    assert uses_utc, "找不到 datetime.UTC 的用法；若已全部移除可放寬 requires-python"
    assert lower is not None and int(lower.group(1)) >= 11


def test_ci_image_and_docs_build_use_the_declared_python() -> None:
    lower = re.search(r">=(3\.\d+)", _requires_python(ROOT / "backend/pyproject.toml"))
    assert lower is not None

    workflow = (ROOT / ".github/workflows/backend-tests.yml").read_text(encoding="utf-8")
    dockerfile = (ROOT / "backend/Dockerfile").read_text(encoding="utf-8")
    docs_build = (ROOT / "website/scripts/cloudflare-pages-build.sh").read_text(encoding="utf-8")
    found = {
        "backend-tests.yml（matrix）": re.findall(r'python-version: \["([\d.]+)"\]', workflow),
        "backend-tests.yml（uv python install）": re.findall(
            r"uv python install (3\.\d+)", workflow
        ),
        "backend/Dockerfile": re.findall(r"^FROM python:(3\.\d+)", dockerfile, re.MULTILINE),
        "cloudflare-pages-build.sh": re.findall(r"uv sync .*--python (3\.\d+)", docs_build),
    }
    for place, versions in found.items():
        assert versions, f"{place} 找不到 Python 版本"
        assert set(versions) == {lower.group(1)}, f"{place} 用的是 {versions}"


def test_lockfile_was_resolved_for_the_declared_python() -> None:
    assert _requires_python(ROOT / "uv.lock") == _requires_python(
        ROOT / "backend/pyproject.toml"
    )
