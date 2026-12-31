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
    jobs = [
        job
        for job in config["scrape_configs"]
        if job.get("job_name") == "litellm"
    ]
    assert len(jobs) == 1
    assert jobs[0]["static_configs"][0]["targets"] == ["litellm:4000"]
    return jobs[0]


def _apply_labeldrops(labels: dict[str, str]) -> dict[str, str]:
    """照 prometheus.yml 的 labeldrop 規則重標籤一組 label。"""
    kept = dict(labels)
    for rule in _litellm_job().get("metric_relabel_configs", []):
        if rule.get("action") != "labeldrop":
            continue
        pattern = rule["regex"]
        # Prometheus 的 regex 是完整錨定（fully anchored）。
        for name in list(kept):
            if re.fullmatch(pattern, name):
                del kept[name]
    return kept


def test_litellm_job_does_not_labeldrop_distinguishing_labels():
    for rule in _litellm_job().get("metric_relabel_configs", []):
        if rule.get("action") != "labeldrop":
            continue
        dropped = [
            name
            for name in DISTINGUISHING_LABELS
            if re.fullmatch(rule["regex"], name)
        ]
        assert not dropped, f"labeldrop {rule['regex']!r} 丟掉了 {dropped}"


def test_series_differing_only_by_source_stay_distinct():
    # backend 容器重建換了 IP，或主機上的 benchmark 從 127.0.0.1 送請求：
    # 兩條序列只差 client_ip／user_agent，重標籤後必須還分得開。
    before = {
        "requested_model": "model-a",
        "client_ip": "172.18.0.5",
        "user_agent": "python-httpx",
        "status_code": "200",
        "route": "/chat/completions",
    }
    after = {
        **before,
        "client_ip": "172.18.0.9",
        "user_agent": "benchmark",
    }
    assert _apply_labeldrops(before) != _apply_labeldrops(after)


def test_series_differing_only_by_requested_model_stay_distinct():
    # 不同模型在剩下的 label 上相同（例如都取不到 model_id 的失敗請求），
    # requested_model 必須保留，否則只會留先出現的那條。
    first = {
        "requested_model": "model-a",
        "status_code": "500",
        "route": "/chat/completions",
    }
    second = {**first, "requested_model": "model-b"}
    assert _apply_labeldrops(first) != _apply_labeldrops(second)


def test_deployment_series_differing_only_by_source_stay_distinct():
    first = {
        "litellm_model_name": "model-a",
        "client_ip": "172.18.0.5",
        "user_agent": "python-httpx",
    }
    second = {
        **first,
        "client_ip": "127.0.0.1",
        "user_agent": "benchmark",
    }
    assert _apply_labeldrops(first) != _apply_labeldrops(second)
