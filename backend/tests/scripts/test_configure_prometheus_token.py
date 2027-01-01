"""scripts/configure-prometheus-token.py：部署時依 METRICS_TOKEN 還原 Prometheus 端的驗證。"""

from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
SCRIPT = REPO / "scripts" / "configure-prometheus-token.py"
CONFIG = REPO / "monitoring" / "prometheus" / "prometheus.yml"
AUTHORIZATION = {
    "type": "Bearer",
    "credentials_file": "/etc/prometheus/metrics_token",
}


@pytest.fixture(name="script")
def _script():
    spec = importlib.util.spec_from_file_location("configure_prometheus_token", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(name="checkout")
def _checkout(tmp_path: Path) -> Path:
    shutil.copy(CONFIG, tmp_path / "prometheus.yml")
    return tmp_path


def _run(script, checkout: Path, env_text: str) -> int:
    (checkout / ".env").write_text(env_text, encoding="utf-8")
    return script.main(
        ["--env", str(checkout / ".env"), "--config", str(checkout / "prometheus.yml")]
    )


def test_token_reaches_every_place_the_backend_checks(script, checkout, capsys):
    before = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))

    assert _run(script, checkout, 'METRICS_TOKEN="s3cret-token"\n') == 0

    assert (checkout / "metrics_token").read_bytes() == b"s3cret-token"
    after = yaml.safe_load((checkout / "prometheus.yml").read_text(encoding="utf-8"))
    jobs = {job["job_name"]: job for job in after["scrape_configs"]}
    assert jobs["skylab-backend"].pop("authorization") == AUTHORIZATION
    for name in ("gateway-node", "gateway-nginx"):
        assert jobs[name]["http_sd_configs"][0].pop("authorization") == AUTHORIZATION
        # exporter 本身不驗這個 token，不該收到它
        assert "authorization" not in jobs[name]
    assert after == before
    assert "s3cret-token" not in capsys.readouterr().out


@pytest.mark.parametrize("env_text", ["", "METRICS_TOKEN=\n", "METRICS_TOKEN='  '\n"])
def test_without_a_token_nothing_changes(script, checkout, env_text):
    assert _run(script, checkout, env_text) == 0

    assert not (checkout / "metrics_token").exists()
    assert (checkout / "prometheus.yml").read_bytes() == CONFIG.read_bytes()


def test_config_without_the_backend_job_is_an_error(script, checkout):
    (checkout / "prometheus.yml").write_text("scrape_configs: []\n", encoding="utf-8")

    assert _run(script, checkout, "METRICS_TOKEN=abc\n") == 1
    assert not (checkout / "metrics_token").exists()


def test_missing_env_file_is_an_error(script, checkout):
    assert (
        script.main(
            [
                "--env",
                str(checkout / "none"),
                "--config",
                str(checkout / "prometheus.yml"),
            ]
        )
        == 1
    )
