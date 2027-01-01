"""一次健檢的整合測試：經命令列入口對縮時假代理跑完整 quick／full（A9）。"""

from __future__ import annotations

import dataclasses
import json
import os

import httpx
from ai_api_live import health_cli
from fake_ai_api import FakeAccount, FakeClock, FullProxy

LIMITS = {"model-a": 20, "model-b": 10, "free": None, "off": 0}
SCALED_ARGS = [
    "--keepalive-after",
    "0.3",
    "--keepalive-interval",
    "0.15",
    "--long-seconds",
    "0.6",
]


class RealClock(FakeClock):
    """假代理的視窗用真實時間（縮短為 1 秒），讓 main() 的等待真的會等到。"""

    def now(self) -> float:
        import time

        return time.monotonic()


def build_proxy(*, admin=False, bugs=None) -> FullProxy:
    keys = {f"ccai_key{i}": FakeAccount() for i in range(1, 10)}
    if admin:
        keys["ccai_key9"].admin = True
    return FullProxy(
        keys=keys,
        limits=dict(LIMITS),
        clock=RealClock(),
        window=1.0,
        generation_delay=0.05,
        queue_capacity=20,
        bugs=bugs,
        total=0.9,
    )


def run_main(monkeypatch, tmp_path, proxy, argv):
    # 只用暫存 env 檔：行程環境的 CCAI_API_KEY_* 會覆蓋檔案的值，
    # 匯出過真金鑰的 shell 會讓假代理回 401。
    for name in list(os.environ):
        if name.startswith("CCAI_API_KEY_") or name in {
            "AI_API_PUBLIC_BASE_URL",
            "AI_API_CAPACITY",
            "AI_API_SEATS",
        }:
            monkeypatch.delenv(name, raising=False)
    original_client = httpx.AsyncClient
    monkeypatch.setattr(
        health_cli.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(transport=proxy.transport(), **kwargs),
    )
    build = health_cli.build_options
    monkeypatch.setattr(
        health_cli,
        "build_options",
        lambda *a, **k: dataclasses.replace(build(*a, **k), window_poll=0.1),
    )
    env = tmp_path / ".env.ai-api-load.local"
    lines = ["AI_API_PUBLIC_BASE_URL=http://127.0.0.1:9/api/v1"]
    lines += [f"CCAI_API_KEY_{i:02d}={key}" for i, key in enumerate(proxy.keys, 1)]
    lines += ["AI_API_CAPACITY=model-b=10", "AI_API_SEATS=model-b=2"]
    env.write_text("\n".join(lines) + "\n")
    report = tmp_path / "latest.json"
    code = health_cli.main(
        ["--env-file", str(env), "--report-file", str(report), *SCALED_ARGS, *argv]
    )
    return code, json.loads(report.read_text(encoding="utf-8"))


def statuses(report):
    return {r["id"]: r["status"] for r in report["results"]}


def test_quick_profile_runs_every_selected_check(monkeypatch, tmp_path, capsys):
    code, report = run_main(monkeypatch, tmp_path, build_proxy(), [])
    result = statuses(report)
    assert code == 0, capsys.readouterr().out
    assert report["summary"]["FAIL"] == 0
    for check_id in (
        "pre.models",
        "pre.status",
        "pre.window",
        "points.status-math",
        "points.shared-pool",
        "points.no-charge",
        "points.in-progress",
        "queue.burst",
        "keepalive.calibrate",
        "keepalive.nonstream",
        "keepalive.stream",
    ):
        assert result[check_id] == "PASS", (check_id, report["results"])
    assert "points.exhaust" not in result
    assert all(r["evidence"] for r in report["results"])
    out = capsys.readouterr().out
    assert "未由腳本驗證的手動項目" in out
    assert "ccai_key" not in out + json.dumps(report)


def test_run_main_ignores_polluted_process_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("CCAI_API_KEY_01", "ccai_polluted01")
    monkeypatch.setenv("CCAI_API_KEY_02", "ccai_polluted02")
    monkeypatch.setenv("AI_API_PUBLIC_BASE_URL", "https://polluted.example/api/v1")
    code, report = run_main(
        monkeypatch, tmp_path, build_proxy(), ["--only", "pre.models"]
    )
    assert code == 0
    assert statuses(report)["pre.models"] == "PASS"


def test_full_profile_with_admin_key_and_yes(monkeypatch, tmp_path, capsys):
    proxy = build_proxy(admin=True)
    code, report = run_main(
        monkeypatch,
        tmp_path,
        proxy,
        [
            "--profile",
            "full",
            "--yes",
            "--allow-admin",
            "--unlimited-model",
            "free",
            "--duration",
            "0.5",
            "--prompt-tokens",
            "50",
        ],
    )
    result = statuses(report)
    assert code == 0, capsys.readouterr().out
    assert result["points.exhaust"] == "PASS"
    assert result["points.unlimited-account"] == "PASS"
    assert result["queue.overflow"] == "PASS"
    assert result["queue.retry-storm"] == "PASS"
    assert result["queue.unlimited-model"] == "PASS"
    assert result["keepalive.long-prompt"] == "PASS"
    assert result["keepalive.disconnect"] == "PASS"
    assert result["combo.long-under-queue"] == "PASS"
    assert report["summary"]["FAIL"] == 0


def test_strict_turns_skips_into_failure(monkeypatch, tmp_path):
    code, report = run_main(monkeypatch, tmp_path, build_proxy(), ["--strict"])
    skips = [r["id"] for r in report["results"] if r["status"] == "SKIP"]
    assert skips  # 假代理沒有排隊，fairness 會 SKIP
    assert code == 1


def test_a_broken_proxy_fails_the_run(monkeypatch, tmp_path):
    code, report = run_main(
        monkeypatch,
        tmp_path,
        build_proxy(bugs={"under_charge"}),
        ["--only", "points.shared-pool"],
    )
    assert code == 1
    assert statuses(report)["points.shared-pool"] == "FAIL"


def test_dry_run_full_sends_no_generation_request(monkeypatch, tmp_path):
    proxy = build_proxy(admin=True)
    code, report = run_main(
        monkeypatch,
        tmp_path,
        proxy,
        ["--profile", "full", "--allow-admin", "--dry-run"],
    )
    assert code == 0
    assert proxy.generated == 0
    assert not any(path.endswith("/chat/completions") for _, path in proxy.requests)
    assert all(
        r["status"] == "PASS" or r["skip_reason"] == "dry-run"
        for r in report["results"]
    )
