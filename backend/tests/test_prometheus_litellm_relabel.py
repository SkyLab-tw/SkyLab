"""LiteLLM 的 Prometheus 抓取不能用 labeldrop 合併序列。

labeldrop 不會把序列加總：兩條只差被丟掉的 label 的序列，重標籤後會變成
同一組 label，Prometheus 只留先出現的那條，其餘以 duplicate sample 丟棄。
儀表板用 sum by (status_code)／sum by (litellm_model_name) 彙總，所以
litellm job 必須保留全部 label，交給 PromQL 加總。
"""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PROMETHEUS_YML = ROOT / "monitoring/prometheus/prometheus.yml"

# 只差這些 label 的序列必須留在 Prometheus 裡彼此分開，否則加總會少算。
DISTINGUISHING_LABELS = (
    "requested_model",
    "client_ip",
    "user_agent",
    "hashed_api_key",
    "api_key_alias",
    "end_user",
    "user",
    "user_email",
    "team",
    "team_alias",
    "org_id",
    "org_alias",
)


def _litellm_job() -> dict:
    config = yaml.safe_load(PROMETHEUS_YML.read_text(encoding="utf-8"))
    jobs = [job for job in config["scrape_configs"] if job.get("job_name") == "litellm"]
    assert len(jobs) == 1
    assert jobs[0]["static_configs"][0]["targets"] == ["litellm:4000"]
    return jobs[0]


def test_litellm_job_does_not_labeldrop_distinguishing_labels():
    for rule in _litellm_job().get("metric_relabel_configs", []):
        if rule.get("action") != "labeldrop":
            continue
        dropped = [
            name for name in DISTINGUISHING_LABELS if re.fullmatch(rule["regex"], name)
        ]
        assert not dropped, f"labeldrop {rule['regex']!r} 丟掉了 {dropped}"
