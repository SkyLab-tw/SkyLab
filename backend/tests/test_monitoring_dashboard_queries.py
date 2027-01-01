"""Dashboard contracts and real promtool checks without a running deployment."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
DASHBOARDS = ROOT / "monitoring/grafana/dashboards"
FIXTURE = ROOT / "monitoring/tests/latency.test.yml"


def dashboards():
    return [
        json.loads((DASHBOARDS / f"{name}.json").read_text(encoding="utf-8"))
        for name in ("skylab-platform", "skylab-ai")
    ]


def load_dashboard(name):
    return json.loads((DASHBOARDS / f"{name}.json").read_text(encoding="utf-8"))


def panel_by_id(dashboard, panel_id):
    return next(p for p in dashboard["panels"] if p["id"] == panel_id)


def test_gateway_and_logs_dashboards_are_valid_json():
    for name in ("skylab-gateway", "skylab-logs"):
        dashboard = load_dashboard(name)
        assert dashboard["uid"] == name
        assert dashboard["panels"]


def test_gateway_stat_panels_use_instant_queries():
    # Ranges plus lastNotNull keep the last pre-outage sample for the whole
    # 6h window when a series disappears (only `up` turns into 0 on scrape
    # failure). Instant queries show no data instead of a stale UP.
    stat_panels = [
        p for p in load_dashboard("skylab-gateway")["panels"] if p["type"] == "stat"
    ]
    assert {p["id"] for p in stat_panels} == {2, 3, 4, 5, 6, 7}
    for panel in stat_panels:
        assert panel["targets"], panel["id"]
        for target in panel["targets"]:
            assert target["instant"] is True, panel["id"]
            assert target["range"] is False, panel["id"]
    nginx_panel = next(p for p in stat_panels if p["id"] == 5)
    expr = nginx_panel["targets"][0]["expr"]
    # When nginx_up disappears, `up` still reports the scrape result, so the
    # panel must read DOWN (0) rather than falling back to the last value.
    assert 'max(nginx_up{job="gateway-nginx"})' in expr
    assert ' or max(up{job="gateway-nginx"}) * 0' in expr


def test_logs_search_uses_backtick_string():
    # Loki's double-quoted strings follow Go escapes, so `\d` or a `"` in
    # the textbox breaks the query. Backticks keep them as literal regex.
    panels = {p["id"]: p for p in load_dashboard("skylab-logs")["panels"]}
    for panel_id in (1, 2, 3):
        expr = panels[panel_id]["targets"][0]["expr"]
        assert "|~ `$search`" in expr, panel_id
        assert '|~ "$search"' not in expr, panel_id


def test_logs_request_id_panel_excludes_entries_without_request_id():
    # An empty $request_id must match nothing. Without a non-empty guard,
    # `request_id=""` also matches entries that have no request_id at all.
    expr = panel_by_id(load_dashboard("skylab-logs"), 4)["targets"][0]["expr"]
    assert expr.startswith('{service=~"nginx|backend|worker|prestart"}')
    guard = expr.index('request_id!=""')
    exact = expr.index('request_id="$request_id"')
    assert guard < exact


def promtool():
    path = os.environ.get("PROMTOOL_BIN") or shutil.which("promtool")
    if not path:
        if os.environ.get("CI", "").lower() in {"1", "true", "yes"}:
            # CI 沒有 promtool 等於這些查詢根本沒被驗證，不能靜默略過；
            # CI 環境必須安裝 promtool 並設定 PROMTOOL_BIN。
            pytest.fail(
                "promtool not found in CI; install promtool and set PROMTOOL_BIN "
                "so dashboard PromQL is actually validated"
            )
        pytest.skip(
            "promtool evaluator unavailable; JSON parsing is not PromQL validation"
        )
    return path


def test_promtool_fails_in_ci_when_binary_missing(monkeypatch):
    monkeypatch.delenv("PROMTOOL_BIN", raising=False)
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(pytest.fail.Exception) as excinfo:
        promtool()
    assert "promtool" in str(excinfo.value)
    assert "CI" in str(excinfo.value)


def test_promtool_skips_locally_when_binary_missing(monkeypatch):
    monkeypatch.delenv("PROMTOOL_BIN", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(pytest.skip.Exception) as excinfo:
        promtool()
    assert "promtool" in str(excinfo.value)


def test_dashboard_structure_classification_and_fixture_sync():
    platform, ai = dashboards()
    for dashboard in (platform, ai):
        ids = [p["id"] for p in dashboard["panels"]]
        assert len(ids) == len(set(ids))
        for p in dashboard["panels"]:
            refs = [t["refId"] for t in p.get("targets", [])]
            assert len(refs) == len(set(refs))
    panels = {p["id"]: p for p in platform["panels"]}
    assert all(
        'workload="general_api"' in t["expr"]
        for key in (5, 10, 11)
        for t in panels[key]["targets"]
    )
    assert 'workload="ai_generation"' in panels[25]["targets"][0]["expr"]
    model_panel = next(p for p in ai["panels"] if p["id"] == 11)
    assert all(
        "source, model, request_type, stream" in t["expr"]
        for t in model_panel["targets"]
    )
    assert 'outcome="success"' in model_panel["targets"][-1]["expr"]
    queries = {
        t["expr"]
        for d in (platform, ai)
        for p in d["panels"]
        for t in p.get("targets", [])
        if "expr" in t
    }
    fixture = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    # NaN != itself; count proves no-completion quantiles are NaN, not zero.
    nan_checks = {f"count(({query}) != ({query}))" for query in queries}
    assert all(
        test["expr"] in queries or test["expr"] in nan_checks
        for group in fixture["tests"]
        for test in group["promql_expr_test"]
    )


def test_all_dashboard_expressions_parse_with_promtool(tmp_path):
    tool = promtool()
    queries = sorted(
        {
            t["expr"]
            for d in dashboards()
            for p in d["panels"]
            for t in p.get("targets", [])
            if "expr" in t
        }
    )
    rules = {
        "groups": [
            {
                "name": "dashboard_syntax",
                "rules": [
                    {"record": f"test:dashboard_{index}", "expr": expr}
                    for index, expr in enumerate(queries)
                ],
            }
        ]
    }
    path = tmp_path / "dashboard.rules.yml"
    path.write_text(yaml.safe_dump(rules, sort_keys=False), encoding="utf-8")
    result = subprocess.run(
        [tool, "check", "rules", str(path)], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_latency_queries_evaluate_expected_values_with_promtool():
    result = subprocess.run(
        [promtool(), "test", "rules", str(FIXTURE)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_proxmox_io_wait_uses_wait_ratio_not_cumulative_iowait():
    # PVE cpustat 的 iowait 是 /proc/stat 累計 tick；0～1 比例的是 wait 欄位。
    panel = panel_by_id(load_dashboard("proxmox"), 8)
    assert panel["title"] == "節點 IO wait"
    query = panel["targets"][0]["query"]
    assert 'r._field == "wait"' in query
    assert "iowait" not in query
    assert "* 100.0" in query
    assert panel["fieldConfig"]["defaults"]["unit"] == "percent"


def test_proxmox_gateway_variable_is_keyed_by_vmid():
    proxmox = load_dashboard("proxmox")
    variable = next(
        v for v in proxmox["templating"]["list"] if v["name"] == "gateway_vm"
    )
    query = variable["query"]
    # 變數值必須是唯一的 vmid，顯示文字才附名稱與節點供辨識；不能再以
    # 可重複的機器名稱（host tag）當值。Grafana 的 InfluxDB Flux 變數
    # 不支援 __text／__value 欄位，只讀第一個字串欄位，所以查詢只輸出
    # 單一字串欄位 _value，再用具名群組 regex 拆出值與顯示文字。
    assert "ungroup(" not in query
    assert "__text" not in query
    assert "_value: r.vmid" in query
    assert 'r.vmid + " · "' in query
    assert query.count('" · "') == 2
    assert "if exists r.host then r.host else" in query
    assert 'group(columns: ["vmid"])' in query
    assert (
        query.index('group(columns: ["vmid"])')
        < query.index('sort(columns: ["_time"])')
        < query.index("last()")
    )
    assert "|> group()" in query
    assert 'keep(columns: ["_value"])' in query
    assert 'keep(columns: ["_value", ' not in query
    assert variable["sort"] == 0
    assert 'tag: "host"' not in query
    assert 'substr: "gateway"' in query
    assert "VMID" in variable["description"]
    # 把 Grafana 的具名群組 regex 轉成 Python 語法驗證拆分結果。
    regex = variable["regex"]
    assert regex.startswith("/") and regex.endswith("/")
    pattern = re.sub(r"\(\?<([A-Za-z_][A-Za-z0-9_]*)>", r"(?P<\1>", regex[1:-1])
    match = re.fullmatch(pattern, "105 · skylab-gateway · pve1")
    assert match is not None
    assert match.group("value") == "105"
    assert "skylab-gateway" in match.group("text")
    assert "pve1" in match.group("text")


def test_proxmox_gateway_panels_filter_by_vmid_and_group_before_derivative():
    proxmox = load_dashboard("proxmox")
    for panel_id in (15, 16, 17, 18):
        query = panel_by_id(proxmox, panel_id)["targets"][0]["query"]
        assert 'r.vmid == "${gateway_vm}"' in query, panel_id
        assert 'r.host == "${gateway_vm}"' not in query, panel_id
        assert '"vmid"' in query and '"nodename"' in query, panel_id
    for panel_id in (17, 18):
        query = panel_by_id(proxmox, panel_id)["targets"][0]["query"]
        # 累計計數器必須先依 vmid／nodename 分組再取 derivative，
        # 否則不同機器的計數會混在一起相減。
        assert 'group(columns: ["_field", "vmid", "nodename"])' in query
        assert query.index(
            'group(columns: ["_field", "vmid", "nodename"])'
        ) < query.index("derivative(")
        assert (
            'keep(columns: ["_time", "_value", "_field", "vmid", "nodename"])' in query
        )
    # 面板 15 的 displayName 用 ${__field.labels.host}，最後的 group
    # 必須保留 host，否則圖例取不到值。
    cpu_query = panel_by_id(proxmox, 15)["targets"][0]["query"]
    assert 'group(columns: ["host", "vmid", "nodename"])' in cpu_query
    assert cpu_query.rstrip().endswith('group(columns: ["host", "vmid", "nodename"])')
    assert cpu_query.index(
        'group(columns: ["host", "vmid", "nodename"])'
    ) > cpu_query.index(
        'keep(columns: ["_time", "_value", "host", "vmid", "nodename"])'
    )


def test_skylab_ai_gateway_panels_describe_scheduled_probe_refresh():
    # /metrics 只讀最近一次健康檢查的快取；排程每輪都會刷新 AI、
    # Gateway、PVE 三個探測，不受警告開關與警告檢查間隔影響，
    # 所以說明要寫刷新不受這些設定影響，不能再說關閉警告時會較久未更新。
    ai = load_dashboard("skylab-ai")
    for panel_id in (2, 5):
        description = panel_by_id(ai, panel_id)["description"]
        assert "每分鐘" not in description, panel_id
        assert "最近一次" in description, panel_id
        assert "警告檢查間隔" in description, panel_id
        assert "不受警告開關" in description, panel_id
        assert "較久未更新" not in description, panel_id


def test_platform_stat_panels_use_instant_queries():
    # Ranges plus lastNotNull keep the last pre-outage sample for the whole
    # 6h window when the backend stops exporting (only `up` turns into 0 on
    # scrape failure). Instant queries show 無資料 instead of a stale UP.
    stat_panels = [
        p for p in load_dashboard("skylab-platform")["panels"] if p["type"] == "stat"
    ]
    assert {p["id"] for p in stat_panels} == {2, 3, 4, 5, 6, 7, 18, 19, 21}
    for panel in stat_panels:
        assert panel["targets"], panel["id"]
        for target in panel["targets"]:
            assert target["instant"] is True, panel["id"]
            assert target["range"] is False, panel["id"]
        assert panel["fieldConfig"]["defaults"]["noValue"] == "無資料", panel["id"]


def test_infrastructure_stat_panels_use_instant_queries():
    # Ranges plus lastNotNull keep the last pre-outage sample for the whole
    # 6h window when an exporter stops exporting (only `up` turns into 0
    # on scrape failure). Instant queries show 無資料 instead of a stale UP.
    stat_panels = [
        p
        for p in load_dashboard("skylab-infrastructure")["panels"]
        if p["type"] == "stat"
    ]
    assert {p["id"] for p in stat_panels} == {7, 8, 9, 10, 11, 12}
    for panel in stat_panels:
        assert panel["targets"], panel["id"]
        for target in panel["targets"]:
            assert target["instant"] is True, panel["id"]
            assert target["range"] is False, panel["id"]
        assert panel["fieldConfig"]["defaults"]["noValue"] == "無資料", panel["id"]


def test_ai_stat_panels_use_instant_queries():
    # Ranges plus lastNotNull keep the last pre-outage sample for the whole
    # 6h window when the backend stops exporting (only `up` turns into 0 on
    # scrape failure). Instant queries show no data instead of a stale UP.
    stat_panels = [
        p for p in load_dashboard("skylab-ai")["panels"] if p["type"] == "stat"
    ]
    assert {p["id"] for p in stat_panels} == {2, 3, 4, 5, 6, 7}
    for panel in stat_panels:
        assert panel["targets"], panel["id"]
        for target in panel["targets"]:
            assert target["instant"] is True, panel["id"]
            assert target["range"] is False, panel["id"]


def test_queue_wait_fixture_uses_current_metric_buckets():
    # The fixture must carry every finite bucket of
    # skylab_ai_proxy_queue_wait_seconds (backend/app/core/metrics.py),
    # otherwise histogram_quantile in the promtool tests is evaluated
    # against buckets the real metric never emits. It also needs a case
    # whose observations fall above 75s so the upper buckets are exercised.
    fixture = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))
    expected_le = {
        "0.001",
        "0.01",
        "0.05",
        "0.1",
        "0.25",
        "0.5",
        "1.0",
        "2.5",
        "5.0",
        "10.0",
        "30.0",
        "45.0",
        "60.0",
        "70.0",
        "75.0",
        "90.0",
        "105.0",
        "120.0",
        "130.0",
        "+Inf",
    }
    by_model = {}
    for group in fixture["tests"]:
        for entry in group.get("input_series", []):
            series = entry["series"]
            if "skylab_ai_proxy_queue_wait_seconds_bucket" not in series:
                continue
            model = re.search(r'model="([^"]+)"', series).group(1)
            le = re.search(r'le="([^"]+)"', series).group(1)
            by_model.setdefault(model, {})[le] = entry["values"]
    assert by_model, "fixture has no queue wait bucket series"
    for model, buckets in by_model.items():
        assert set(buckets) == expected_le, model

    # A model whose observations only land above the old 75s cap: the 75s
    # bucket stays empty while the 90s bucket collects them.
    def step(values):
        return int(re.search(r"\+(\d+)x", values).group(1))

    assert any(
        step(buckets["75.0"]) == 0 and step(buckets["90.0"]) > 0
        for buckets in by_model.values()
    )


def test_platform_5xx_ratio_is_zero_when_no_5xx_series_exists():
    # The 5xx label combination is only created on the first 5xx response,
    # so without `or vector(0)` the numerator is empty and the ratio has
    # no result at all (No data, or the last value from a previous process).
    expr = panel_by_id(load_dashboard("skylab-platform"), 4)["targets"][0]["expr"]
    assert (
        '(sum(rate(http_requests_total{job="skylab-backend",status=~"5.."}[5m]))'
        " or vector(0))"
    ) in expr
    # The denominator is deliberately left without `or vector(0)`: when the
    # backend is down there is no traffic series either, so the panel shows
    # no data instead of a misleading 0%.
    assert expr.count("or vector(0)") == 1


def test_platform_slowest_routes_exclude_nan_quantiles():
    # Routes that were called since startup but have no request in the
    # last 15m have an all-zero histogram, whose quantile is NaN. Without
    # the `>= 0` filter (NaN comparisons are false) topk pads the table
    # with idle routes.
    expr = panel_by_id(load_dashboard("skylab-platform"), 11)["targets"][0]["expr"]
    assert expr.startswith("topk(15, histogram_quantile(0.95,")
    assert expr.endswith(">= 0)")


def test_platform_error_counts_include_first_occurrence():
    # A counter series first appears with value 1, so increase() over a
    # window containing only that scrape is 0 and `> 0` drops it. Adding
    # the first sample in the window for series with no sample one window
    # ago counts the first batch; established series keep increase() only.
    # `+` is an inner join: an established series has no value on the
    # min_over_time ... unless ... side, so it would vanish from the sum.
    # The two `or` fallbacks keep both sides present.
    platform = load_dashboard("skylab-platform")
    expr_5xx = panel_by_id(platform, 12)["targets"][0]["expr"]
    assert "increase(" in expr_5xx
    assert (
        'min_over_time(http_requests_total{job="skylab-backend",status=~"5.."}[1h])'
        ' unless http_requests_total{job="skylab-backend",status=~"5.."} offset 1h'
    ) in expr_5xx
    assert (
        'or increase(http_requests_total{job="skylab-backend",status=~"5.."}[1h])'
    ) in expr_5xx
    assert (
        'or (min_over_time(http_requests_total{job="skylab-backend",status=~"5.."}[1h])'
        ' unless http_requests_total{job="skylab-backend",status=~"5.."} offset 1h)'
    ) in expr_5xx
    assert expr_5xx.endswith("> 0")
    expr_failures = panel_by_id(platform, 15)["targets"][0]["expr"]
    assert "increase(" in expr_failures
    assert (
        "min_over_time(skylab_scheduler_task_runs_total"
        '{job="skylab-backend",result="failure"}[15m]) unless'
        ' skylab_scheduler_task_runs_total{job="skylab-backend",result="failure"}'
        " offset 15m"
    ) in expr_failures
    assert (
        "or increase(skylab_scheduler_task_runs_total"
        '{job="skylab-backend",result="failure"}[15m])'
    ) in expr_failures
    assert (
        "or (min_over_time(skylab_scheduler_task_runs_total"
        '{job="skylab-backend",result="failure"}[15m]) unless'
        ' skylab_scheduler_task_runs_total{job="skylab-backend",result="failure"}'
        " offset 15m)"
    ) in expr_failures
    assert expr_failures.endswith("> 0")


def test_platform_error_counts_evaluate_with_promtool(tmp_path):
    # Established series (present one window ago), series first appearing
    # inside the window, and series with only the final sample must all
    # survive the inner-join `+` and the `> 0` filter. The expressions are
    # read from the dashboard, so this fails if either reverts to `+` only.
    tool = promtool()
    platform = load_dashboard("skylab-platform")
    expr_5xx = panel_by_id(platform, 12)["targets"][0]["expr"]
    expr_failures = panel_by_id(platform, 15)["targets"][0]["expr"]
    rules = {
        "evaluation_interval": "1m",
        "tests": [
            {
                "name": "first_5xx_and_established_routes",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'http_requests_total{job="skylab-backend",method="GET",path="/established",status="500"}',
                        "values": "0+1x61",
                    },
                    {
                        "series": 'http_requests_total{job="skylab-backend",method="GET",path="/firstonce",status="500"}',
                        "values": "_x30 1+0x31",
                    },
                    {
                        "series": 'http_requests_total{job="skylab-backend",method="GET",path="/justnow",status="500"}',
                        "values": "_x61 1",
                    },
                ],
                "promql_expr_test": [
                    {
                        "expr": expr_5xx,
                        "eval_time": "61m",
                        "exp_samples": [
                            {
                                "labels": '{method="GET",path="/established",status="500"}',
                                "value": 60,
                            },
                            {
                                "labels": '{method="GET",path="/firstonce",status="500"}',
                                "value": 1,
                            },
                            {
                                "labels": '{method="GET",path="/justnow",status="500"}',
                                "value": 1,
                            },
                        ],
                    }
                ],
            },
            {
                "name": "first_scheduler_failure_and_established_task",
                "interval": "1m",
                "input_series": [
                    {
                        "series": 'skylab_scheduler_task_runs_total{job="skylab-backend",result="failure",task="keepsfailing"}',
                        "values": "0+1x16",
                    },
                    {
                        "series": 'skylab_scheduler_task_runs_total{job="skylab-backend",result="failure",task="once"}',
                        "values": "_x10 1+0x6",
                    },
                    {
                        "series": 'skylab_scheduler_task_runs_total{job="skylab-backend",result="failure",task="justnow"}',
                        "values": "_x16 1",
                    },
                ],
                "promql_expr_test": [
                    {
                        "expr": expr_failures,
                        "eval_time": "16m",
                        "exp_samples": [
                            {"labels": '{task="keepsfailing"}', "value": 15},
                            {"labels": '{task="once"}', "value": 1},
                            {"labels": '{task="justnow"}', "value": 1},
                        ],
                    }
                ],
            },
        ],
    }
    path = tmp_path / "error_counts.test.yml"
    path.write_text(yaml.safe_dump(rules, sort_keys=False), encoding="utf-8")
    result = subprocess.run(
        [tool, "test", "rules", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
