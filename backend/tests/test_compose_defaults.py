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
    return (
        entrypoint[2]
        .replace("$$", "$")
        .replace('exec /entrypoint.sh "$@"', 'printf "started|%s" "$*"')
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


def _run_entrypoint(
    bind: str, password: str, token: str
) -> subprocess.CompletedProcess[str]:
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


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("sh") is None, reason="POSIX sh required"
)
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
    # 已初始化過的 volume 不會因為改 .env 而更換密碼與 token，要在訊息裡說清楚。
    assert "already-initialized" in result.stderr
    assert "influxdb-data" in result.stderr


def test_influxdb_entrypoint_explains_initialized_volume_keeps_credentials() -> None:
    """靜態斷言：拒絕啟動的訊息要說明已初始化 volume 的處理方式（不需 sh）。"""
    script = _influxdb_entrypoint_script()
    assert "already-initialized influxdb-data volume" in script
    assert "influx CLI" in script
    assert "create a new operator token" in script
    assert "switch the CLI to the new token" in script
    assert "reset the admin password" in script
    assert "finally delete the old token" in script
    assert (
        "delete both the influxdb-data and influxdb-config volumes and reinitialize"
        in script
    )
    assert script.count("influxdb-config") == 2
    assert "website/guides/monitoring.md" in script


@pytest.mark.skipif(
    os.name == "nt" or shutil.which("sh") is None, reason="POSIX sh required"
)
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


def _read_repo_text(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_docs_do_not_claim_empty_smtp_falls_back_to_mailcatcher() -> None:
    """compose 不再補 MailCatcher 預設值，文件不可再寫留空就會用 MailCatcher。"""
    deployment_en = _read_repo_text("website/guides/deployment.md")
    deployment_zh = _read_repo_text("website/zh-TW/guides/deployment.md")
    assert "without `SMTP_HOST` mail goes to the MailCatcher" not in deployment_en
    assert "沒設 `SMTP_HOST` 時信件送到 MailCatcher" not in deployment_zh
    for text in (deployment_en, deployment_zh):
        assert "SMTP_HOST=mailcatcher" in text
        assert "EMAILS_FROM_EMAIL" in text
    assert "the platform sends no mail" in deployment_en
    assert "平台不寄信" in deployment_zh

    for relative in (
        "website/guides/development.md",
        "website/zh-TW/guides/development.md",
    ):
        text = _read_repo_text(relative)
        assert "unless you set `SMTP_HOST` in `.env`" not in text
        assert "除非 `.env` 設了 `SMTP_HOST`" not in text
        for assignment in (
            "SMTP_HOST=mailcatcher",
            "SMTP_PORT=1025",
            "SMTP_TLS=False",
            "EMAILS_FROM_EMAIL",
        ):
            assert assignment in text


def test_troubleshooting_requires_all_four_mailcatcher_settings() -> None:
    for relative in ("website/troubleshooting.md", "website/zh-TW/troubleshooting.md"):
        text = _read_repo_text(relative)
        for assignment in (
            "SMTP_HOST=mailcatcher",
            "SMTP_PORT=1025",
            "SMTP_TLS=False",
            "EMAILS_FROM_EMAIL",
        ):
            assert assignment in text


def test_upgrade_docs_warn_about_removed_mailcatcher_default() -> None:
    for relative in (
        "website/operations/upgrade.md",
        "website/zh-TW/operations/upgrade.md",
    ):
        text = _read_repo_text(relative)
        for assignment in (
            "SMTP_HOST=mailcatcher",
            "SMTP_PORT=1025",
            "EMAILS_FROM_EMAIL",
        ):
            assert assignment in text
    assert "no longer defaults an empty `SMTP_HOST` to MailCatcher" in _read_repo_text(
        "website/operations/upgrade.md"
    )
    assert "不再把空的 `SMTP_HOST` 補成 MailCatcher" in _read_repo_text(
        "website/zh-TW/operations/upgrade.md"
    )


def test_env_example_smtp_and_influxdb_comments_match_compose() -> None:
    text = _read_repo_text(".env.example")
    assert "留空 SMTP_HOST 時，compose 會改用" not in text
    assert "SMTP_HOST=mailcatcher" in text
    influxdb_section = text.split("# InfluxDB 2", 1)[1].split("# INFLUXDB_ORG", 1)[0]
    assert "改 INFLUXDB_BIND_ADDRESS 之前" in influxdb_section
    assert "拒絕啟動" in influxdb_section
    assert "初始化過的 influxdb-data volume" in influxdb_section
    assert "influx CLI" in influxdb_section
    assert "influxdb-config" in influxdb_section


def test_monitoring_docs_require_password_change_and_initialized_volume_steps() -> None:
    for relative, heading, initialized_marker, paragraph_start in (
        (
            "website/guides/monitoring.md",
            "### Proxmox VE Metric Server setup",
            "already initialized",
            "If the `influxdb-data` volume was already initialized",
        ),
        (
            "website/zh-TW/guides/monitoring.md",
            "### Proxmox VE Metric Server 設定",
            "已經初始化過",
            "如果 `influxdb-data` volume 已經初始化過",
        ),
    ):
        text = _read_repo_text(relative)
        section = text.split(heading, 1)[1].split("\n### ", 1)[0]
        assert "INFLUXDB_ADMIN_PASSWORD" in section
        assert "INFLUXDB_ADMIN_TOKEN" in section
        assert "INFLUXDB_BIND_ADDRESS" in section
        assert initialized_marker in section
        assert "influxdb-data" in section
        assert "influxdb-config" in section
        assert "127.0.0.1" in section
        assert "influx auth delete" in section
        assert "influx user password" in section
        assert "influx config set" in section
        assert section.index("influx config set") < section.index("influx auth delete")
        assert f"\n\n   {paragraph_start}" in section


def test_monitoring_docs_state_no_notification_when_backend_or_database_down() -> None:
    """資料庫或整個 backend 掛掉時，要寫明不會主動通知、且 Grafana 儀表板如何顯示。"""
    en = _read_repo_text("website/guides/monitoring.md")
    assert 'up{job="skylab-backend"}' in en
    assert "No notification is sent in either case" in en
    zh = _read_repo_text("website/zh-TW/guides/monitoring.md")
    assert "整個 backend 掛掉時，同一個儀表板會顯示 backend 停止" in zh
    assert "這兩種情況都不會主動通知" in zh


def test_env_example_ssh_known_hosts_comment_is_chinese() -> None:
    """SSH_KNOWN_HOSTS_FILE 的說明要和 .env.example 其餘段落一樣用中文。"""
    text = _read_repo_text(".env.example")
    assert "Platform-managed known_hosts file" not in text
    assert "平台管理的 known_hosts 檔案" in text
    assert "首次使用信任" in text


def test_deployment_docs_describe_mailcatcher_default_plainly() -> None:
    zh = _read_repo_text("website/zh-TW/guides/deployment.md")
    assert "範本預設把信送到 MailCatcher，只供本機開發" in zh
    assert "範本預設只供本機開發的 MailCatcher" not in zh
