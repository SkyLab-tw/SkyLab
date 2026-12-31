"""用量手動腳本的設定來源：.env 在 repo 根目錄，預設網址與 .env.example 一致。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent / "test_ai_api_usage.py"
_SPEC = importlib.util.spec_from_file_location("test_ai_api_usage_script", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
usage_script = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = usage_script
_SPEC.loader.exec_module(usage_script)


def test_default_dotenv_path_is_repo_root() -> None:
    # 這個測試檔與腳本同在 backend/tests/，repo 根目錄同樣是往上兩層；
    # 若腳本只往上層，預期路徑就會變成 backend/tests/.env。
    assert usage_script.default_dotenv_path() == (
        Path(__file__).resolve().parents[2] / ".env"
    )


def test_load_settings_reads_the_given_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AI_API_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("AI_API_TIMEOUT", raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "AI_API_PUBLIC_BASE_URL=http://localhost:8082/\nAI_API_TIMEOUT=45\n",
        encoding="utf-8",
    )

    settings = usage_script.load_settings(dotenv)

    assert settings.ai_api_public_base_url == "http://localhost:8082"
    assert settings.ai_api_timeout == 45


def test_load_settings_defaults_to_localhost_8082_without_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AI_API_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("AI_API_TIMEOUT", raising=False)

    settings = usage_script.load_settings(tmp_path / "missing.env")

    assert settings.ai_api_public_base_url == "http://localhost:8082"
    assert settings.ai_api_timeout == 120


def test_load_settings_environment_overrides_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AI_API_PUBLIC_BASE_URL", "http://localhost:9000")
    monkeypatch.setenv("AI_API_TIMEOUT", "30")
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "AI_API_PUBLIC_BASE_URL=http://localhost:8082\nAI_API_TIMEOUT=45\n",
        encoding="utf-8",
    )

    settings = usage_script.load_settings(dotenv)

    assert settings.ai_api_public_base_url == "http://localhost:9000"
    assert settings.ai_api_timeout == 30
