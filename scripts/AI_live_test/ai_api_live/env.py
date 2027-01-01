"""dotenv、金鑰載入與公開 API 位址驗證。"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlsplit

from .core import (
    CCAI_KEY_NAME_RE,
    CCAI_KEY_VALUE_RE,
    ENV_NAME_RE,
    Credential,
    LoadConfigurationError,
)
from .settings import CAPACITY_ENV, SEATS_ENV


def _unquote_dotenv(value: str, *, path: Path, line_number: int) -> str:
    """Parse the small dotenv subset needed by the local load file."""
    value = value.strip()
    if not value:
        return ""
    if value[0] not in {"'", '"'}:
        # A comment is recognized only when separated from the value by
        # whitespace; URLs and tokens containing '#' remain intact.
        return re.split(r"\s+#", value, maxsplit=1)[0].rstrip()

    quote = value[0]
    closing_index = value.find(quote, 1)
    if closing_index < 0:
        raise LoadConfigurationError(
            f"{path}:{line_number}: quoted value is not closed"
        )
    remainder = value[closing_index + 1 :].strip()
    if remainder and not remainder.startswith("#"):
        raise LoadConfigurationError(
            f"{path}:{line_number}: unexpected characters after quoted value"
        )
    return value[1:closing_index]


def parse_dotenv(path: Path) -> dict[str, str]:
    """Read a minimal dotenv file without interpolation or secret logging."""
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError as exc:
        raise LoadConfigurationError(f"cannot read env file: {path}") from exc

    for line_number, raw_line in enumerate(lines, start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise LoadConfigurationError(f"{path}:{line_number}: expected KEY=value")
        raw_name, raw_value = line.split("=", 1)
        name = raw_name.strip()
        if not ENV_NAME_RE.fullmatch(name):
            raise LoadConfigurationError(
                f"{path}:{line_number}: invalid environment variable name"
            )
        if name in values:
            raise LoadConfigurationError(
                f"{path}:{line_number}: duplicate environment variable {name}"
            )
        values[name] = _unquote_dotenv(raw_value, path=path, line_number=line_number)
    return values


def load_local_values(
    env_file: Path, *, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Load the ignored file, with explicitly exported process values winning."""
    values = parse_dotenv(env_file) if env_file.is_file() else {}
    process_values = os.environ if environ is None else environ
    for name, value in process_values.items():
        if (
            name in {"AI_API_PUBLIC_BASE_URL", CAPACITY_ENV, SEATS_ENV}
            or CCAI_KEY_NAME_RE.fullmatch(name)
        ) and value.strip():
            values[name] = value.strip()
    return values


def load_credentials(values: Mapping[str, str]) -> tuple[Credential, ...]:
    """Validate and return numbered ``ccai_*`` credentials in numeric order."""
    found: list[tuple[int, str, str]] = []
    seen_indexes: set[int] = set()
    seen_values: set[str] = set()

    for name, raw_value in values.items():
        match = CCAI_KEY_NAME_RE.fullmatch(name)
        if not match:
            continue
        index = int(match.group(1))
        if index < 1:
            raise LoadConfigurationError(
                f"{name} must use a positive numeric key index"
            )
        value = raw_value.strip()
        if index in seen_indexes:
            raise LoadConfigurationError(f"duplicate numeric key index: {index:02d}")
        if not CCAI_KEY_VALUE_RE.fullmatch(value):
            raise LoadConfigurationError(
                f"{name} must contain a valid ccai_* credential"
            )
        if value in seen_values:
            raise LoadConfigurationError(
                f"duplicate credential value at key index {index:02d}"
            )
        seen_indexes.add(index)
        seen_values.add(value)
        found.append((index, name, value))

    if len(found) < 2:
        raise LoadConfigurationError(
            "at least two CCAI_API_KEY_XX credentials are required"
        )
    found.sort(key=lambda item: item[0])
    return tuple(Credential(index=index, value=value) for index, _, value in found)


def public_proxy_url(base_url: str) -> str:
    """Validate the public Campus API root and append ``/ai-proxy`` once."""
    candidate = base_url.strip().rstrip("/")
    parsed = urlsplit(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise LoadConfigurationError(
            "AI_API_PUBLIC_BASE_URL must be an absolute http(s) URL"
        )
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise LoadConfigurationError(
            "AI_API_PUBLIC_BASE_URL must not contain credentials, query, or fragment"
        )
    if candidate.endswith("/ai-proxy"):
        return candidate
    if not candidate.endswith("/api/v1"):
        raise LoadConfigurationError("AI_API_PUBLIC_BASE_URL must end with /api/v1")
    return f"{candidate}/ai-proxy"
