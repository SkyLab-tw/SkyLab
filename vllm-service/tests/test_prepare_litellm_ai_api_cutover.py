from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "prepare-litellm-ai-api-cutover.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "prepare_litellm_ai_api_cutover", SCRIPT
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def cutover():
    return _load_module()


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://127.0.0.1:4000",
        "http://127.0.0.2:4000",
        "http://[::1]:4000",
        "http://localhost:4000",
        "http://localhost.:4000",
        "http://foo.localhost:4000",
        "http://0.0.0.0:4000",
        "http://[::]:4000",
    ],
)
def test_validate_endpoint_rejects_loopback_and_unspecified(cutover, endpoint):
    # 127.0.0.1/::1/0.0.0.0 and localhost all point at the backend
    # container itself, so none of them may be written into .env.
    with pytest.raises(ValueError, match="loopback|non-loopback"):
        cutover.validate_endpoint(endpoint, allow_hostname=True)


def test_validate_endpoint_rejects_public_ip(cutover):
    with pytest.raises(ValueError, match="non-loopback private"):
        cutover.validate_endpoint("http://8.8.8.8:4000", allow_hostname=True)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://litellm:4000",
        "http://10.0.0.5:4000",
        "http://192.168.1.10:4000",
        "https://172.16.0.5:4000",
    ],
)
def test_validate_endpoint_accepts_internal_addresses(cutover, endpoint):
    assert cutover.validate_endpoint(endpoint, allow_hostname=False) == endpoint


def test_dotenv_value_keeps_plain_values_unquoted(cutover):
    assert cutover.dotenv_value("sk-plain_123") == "sk-plain_123"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("sk-ab$cd9", "'sk-ab$cd9'"),
        ("sk-a$b", "'sk-a$b'"),
        ("with space", "'with space'"),
        ("", "''"),
    ],
)
def test_dotenv_value_uses_single_quotes_so_dollar_is_literal(cutover, value, expected):
    # Compose substitutes $NAME/${NAME} in unquoted and double-quoted
    # values; only single quotes keep a custom key containing $ intact.
    assert cutover.dotenv_value(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "it's",
        "a\nb",
        "a\rb",
        "sk-${FOO}",
        "sk-${FOO}x",
        "sk-abc\\",
        "sk-a\\\\b",
    ],
)
def test_dotenv_value_rejects_values_single_quotes_cannot_represent(cutover, value):
    # python-dotenv still interpolates ${...} inside single quotes, so a
    # ${...} value would be read back differently by dotenv_values.
    with pytest.raises(ValueError):
        cutover.dotenv_value(value)


def test_update_dotenv_writes_dollar_key_single_quoted(cutover, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("AI_API_API_KEY=old\n", encoding="utf-8")

    rendered = cutover.update_dotenv(
        env_file, {"AI_API_API_KEY": "sk-ab$cd9"}
    )

    assert "AI_API_API_KEY='sk-ab$cd9'\n" in rendered
    assert 'AI_API_API_KEY="sk-ab$cd9"' not in rendered
