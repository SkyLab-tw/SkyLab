"""docker-compose.yml 的預設值與健康檢查防呆。

後端判定「未設定寄信」靠 SMTP_HOST 與 EMAILS_FROM_EMAIL 是否有值；compose
若補 mailcatcher／範例寄件者當預設值，正式環境沒設 SMTP 也會誤判已啟用。
舊的 PROXMOX_* 與 DOMAIN 已無程式讀取，留在環境裡只會產生未設定警告。
Loki 3.7.9 是 distroless 映像沒有 wget；InfluxDB 綁到非 loopback 時不可
拿公開的預設密碼與 token 啟動。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


def _compose() -> dict[str, Any]:
    return yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))


def _compose_default(expression: str) -> str:
    """`${VAR:-預設值}` 裡的預設值；沒有 `:-` 時回空字串。"""
    match = re.fullmatch(r"\$\{[A-Z_]+:-([^}]*)\}", expression)
    assert match is not None, f"無法解析的 compose 預設值表達式：{expression!r}"
    return match.group(1)


def test_backend_env_does_not_default_to_mailcatcher_or_example_sender() -> None:
    """SMTP 留空時應帶空字串進容器，後端才能判定未設定寄信。"""
    env = _compose()["x-backend-env"]
    assert _compose_default(env["SMTP_HOST"]) == ""
    assert _compose_default(env["EMAILS_FROM_EMAIL"]) == ""


def test_backend_env_does_not_pass_removed_proxmox_or_domain_vars() -> None:
    """已停用的 PROXMOX_* 與 DOMAIN 不該再傳進容器。"""
    env = _compose()["x-backend-env"]
    assert "DOMAIN" not in env
    assert not [key for key in env if key.startswith("PROXMOX_")]


def test_loki_healthcheck_uses_the_loki_binary() -> None:
    """distroless 映像沒有 wget，健康檢查要用映像自帶的 loki 檢查。"""
    healthcheck = _compose()["services"]["loki"]["healthcheck"]
    assert healthcheck["test"] == ["CMD", "/usr/bin/loki", "-health"]


def _influxdb_entrypoint_script() -> str:
    entrypoint = _compose()["services"]["influxdb"]["entrypoint"]
    assert entrypoint[:2] == ["/bin/sh", "-c"]
    # compose 把 $$ 還原成 $；/entrypoint.sh 換成印出標記，測試不真的啟動
    return entrypoint[2].replace("$$", "$").replace(
        'exec /entrypoint.sh "$@"', 'printf "started|%s" "$*"'
    )


def test_influxdb_entrypoint_guards_default_credentials() -> None:
    """入口腳本要看綁定位址，並列出 compose 與範本的預設密碼與 token。"""
    script = _influxdb_entrypoint_script()
    assert "INFLUXDB_BIND_ADDRESS" in script
    for example in (
        "change-this-influxdb-password",
        "changethis-influxdb",
        "change-this-influxdb-token",
        "changethis-influxdb-token",
    ):
        assert example in script


def test_influxdb_bind_address_is_visible_inside_the_container() -> None:
    env = _compose()["services"]["influxdb"]["environment"]
    assert env["INFLUXDB_BIND_ADDRESS"] == "${INFLUXDB_BIND_ADDRESS:-127.0.0.1}"


@pytest.mark.skipif(os.name == "nt" or shutil.which("sh") is None, reason="POSIX sh required")
def _run_entrypoint(bind: str, password: str, token: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "INFLUXDB_BIND_ADDRESS": bind,
        "DOCKER_INFLUXDB_INIT_PASSWORD": password,
        "DOCKER_INFLUXDB_INIT_ADMIN_TOKEN": token,
    }
    return subprocess.run(
        ["sh", "-c", _influxdb_entrypoint_script(), "influxdb", "influxd"],
        env=env,
        capture_output=True,
        text=True,
    )


@pytest.mark.skipif(os.name == "nt" or shutil.which("sh") is None, reason="POSIX sh required")
@pytest.mark.parametrize(
    ("bind", "password", "token"),
    [
        ("0.0.0.0", "change-this-influxdb-password", "strong-random-token"),
        ("0.0.0.0", "strong-random-password", "changethis-influxdb-token"),
        ("0.0.0.0", "", "strong-random-token"),
        ("192.168.1.10", "changethis-influxdb", "strong-random-token"),
    ],
)
def test_influxdb_entrypoint_refuses_default_credentials_when_exposed(
    bind: str, password: str, token: str
) -> None:
    result = _run_entrypoint(bind, password, token)
    assert result.returncode != 0
    assert "started|" not in result.stdout


@pytest.mark.skipif(os.name == "nt" or shutil.which("sh") is None, reason="POSIX sh required")
@pytest.mark.parametrize(
    ("bind", "password", "token"),
    [
        ("127.0.0.1", "change-this-influxdb-password", "change-this-influxdb-token"),
        ("0.0.0.0", "strong-random-password", "strong-random-token"),
        ("localhost", "", ""),
    ],
)
def test_influxdb_entrypoint_allows_loopback_or_strong_credentials(
    bind: str, password: str, token: str
) -> None:
    result = _run_entrypoint(bind, password, token)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("started|")
