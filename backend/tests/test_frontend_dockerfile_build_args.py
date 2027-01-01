"""前端映像的 build arg 必須在 Dockerfile 的建置階段被宣告，才能被
``bun run build`` 讀到。

compose 的 frontend build args 是由部署者從 ``.env`` 帶入的（例如
``SKYLAB_REPO_URL``）；Dockerfile 沒有對應的 ``ARG`` 時，傳進來的
值會被靜默忽略，建置也不會有警告。註冊開關由後端決定，前端建置
不應再帶 ``ENABLE_SIGNUP``，否則改了它重建前端映像不會改變任何
行為，只會讓人以為前端受它控制。
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "frontend" / "Dockerfile"
COMPOSE = ROOT / "docker-compose.yml"


def _dockerfile_text() -> str:
    return DOCKERFILE.read_text(encoding="utf-8")


def _build_lines(text: str) -> list[str]:
    """建置階段（第一個 ``RUN bun run build`` 之前）的非註解行。"""
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("RUN") and "bun run build" in stripped:
            break
        if stripped and not stripped.startswith("#"):
            lines.append(line)
    return lines


def _declared_args(text: str) -> set[str]:
    declared: set[str] = set()
    for line in _build_lines(text):
        match = re.match(r"\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)", line)
        if match:
            declared.add(match.group(1))
    return declared


def _env_assignments(text: str) -> dict[str, str]:
    assignments: dict[str, str] = {}
    for line in _build_lines(text):
        if not re.match(r"\s*ENV\s+", line):
            continue
        for token in line.split()[1:]:
            if "=" in token:
                key, value = token.split("=", 1)
                assignments[key] = value
    return assignments


def _frontend_build_args() -> dict[str, object]:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    args = compose["services"]["frontend"]["build"]["args"]
    assert isinstance(args, dict), (
        f"frontend build args 應為對照表，實際是 {type(args)}"
    )
    return args


def test_every_compose_frontend_build_arg_is_declared_in_the_dockerfile() -> None:
    declared = _declared_args(_dockerfile_text())
    missing = sorted(set(_frontend_build_args()) - declared)
    assert not missing, f"compose 傳入但 Dockerfile 未宣告的 build arg：{missing}"


def test_repo_url_override_is_exported_to_the_build_environment() -> None:
    text = _dockerfile_text()
    assert "SKYLAB_REPO_URL" in _declared_args(text)
    # ``bun run build`` 透過 vite.config.js／aboutInfo.mjs 讀 process.env，
    # 只宣告 ARG 不放進 ENV 的話，建置階段讀不到覆寫值。
    assert _env_assignments(text).get("SKYLAB_REPO_URL") == "${SKYLAB_REPO_URL}"


def test_frontend_build_no_longer_takes_the_signup_switch() -> None:
    text = _dockerfile_text()
    assert "ENABLE_SIGNUP" not in text
    assert "ENABLE_SIGNUP" not in _frontend_build_args()


def test_backend_still_receives_the_signup_switch() -> None:
    compose = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    assert "ENABLE_SIGNUP" in compose["x-backend-env"]
