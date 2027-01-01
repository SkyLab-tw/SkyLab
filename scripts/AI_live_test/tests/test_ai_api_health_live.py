"""一次健檢框架的離線測試：選取、退出碼、報告、容量／席位解析、pre 檢查與主流程。"""

from __future__ import annotations

import asyncio
import json
import os

import httpx
import pytest
from ai_api_live import checks as checks_mod
from ai_api_live import health_cli, pre_checks
from ai_api_live.checks import (
    FAIL,
    PASS,
    SKIP,
    Check,
    CheckResult,
    build_report,
    exit_code,
    failed,
    passed,
    run_checks,
    select_checks,
    skipped,
    utc_now,
)
from ai_api_live.core import LoadConfigurationError
from ai_api_live.settings import (
    HealthOptions,
    merge_model_numbers,
    parse_model_numbers,
    queue_limit,
)
from health_support import make_ctx, make_proxy


async def _noop(_ctx):
    return passed("ok")


def _check(check_id: str, profiles=("quick", "full"), **kwargs) -> Check:
    return Check(
        check_id,
        check_id.split(".")[0],
        _noop,
        "d",
        profiles=frozenset(profiles),
        **kwargs,
    )


REGISTRY = [
    _check("pre.models"),
    _check("pre.status"),
    _check("points.a"),
    _check("points.exhaust", profiles=("full",)),
    _check("queue.burst"),
    _check("keepalive.stream"),
    _check("combo.long", profiles=("full",), needs_yes=True),
]


def ids(selected):
    return [c.id for c in selected]


# ── 選取 ────────────────────────────────────────────────────
def test_profile_quick_and_full_selection():
    quick = ids(select_checks(REGISTRY, profile="quick"))
    assert quick == [
        "pre.models",
        "pre.status",
        "points.a",
        "queue.burst",
        "keepalive.stream",
    ]
    assert "points.exhaust" in ids(select_checks(REGISTRY, profile="full"))


def test_only_overrides_profile_and_keeps_pre():
    selected = select_checks(REGISTRY, profile="quick", only=["points.exhaust"])
    assert ids(selected) == ["pre.models", "pre.status", "points.exhaust"]
    wild = select_checks(REGISTRY, profile="quick", only=["points.*", "keepalive.*"])
    assert ids(wild) == [
        "pre.models",
        "pre.status",
        "points.a",
        "points.exhaust",
        "keepalive.stream",
    ]


def test_suite_selects_whole_suite_regardless_of_profile():
    selected = select_checks(REGISTRY, profile="quick", suites=["points"])
    assert ids(selected) == ["pre.models", "pre.status", "points.a", "points.exhaust"]


def test_skip_removes_checks():
    selected = select_checks(
        REGISTRY, profile="full", skip=["points.exhaust", "combo.*"]
    )
    assert "points.exhaust" not in ids(selected)
    assert "combo.long" not in ids(selected)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"only": ["nope.*"]},
        {"skip": ["typo"]},
        {"suites": ["bogus"]},
        {"profile": "huge"},
    ],
)
def test_unknown_selection_is_a_configuration_error(kwargs):
    kwargs.setdefault("profile", "quick")
    with pytest.raises(LoadConfigurationError):
        select_checks(REGISTRY, **kwargs)


# ── 退出碼 ──────────────────────────────────────────────────
def _result(*statuses):
    return [CheckResult(f"x.{i}", s, "e") for i, s in enumerate(statuses)]


@pytest.mark.parametrize(
    ("statuses", "strict", "expected"),
    [
        ((PASS, PASS), False, 0),
        ((PASS, SKIP), False, 0),
        ((SKIP, SKIP), False, 0),
        ((PASS, FAIL), False, 1),
        ((PASS, SKIP), True, 1),
        ((PASS, PASS), True, 0),
        ((FAIL, SKIP), True, 1),
    ],
)
def test_exit_code_matrix(statuses, strict, expected):
    assert exit_code(_result(*statuses), strict=strict) == expected


# ── 執行 ────────────────────────────────────────────────────
async def test_run_checks_stops_after_pre_failure_and_marks_rest_skipped():
    async def bad(_ctx):
        return failed("boom")

    checks = [
        Check("pre.status", "pre", bad, "d"),
        _check("points.a"),
    ]
    ctx = make_ctx(make_proxy(2))
    lines: list[str] = []
    results = await run_checks(checks, ctx, out=lines.append)
    assert [r.status for r in results] == [FAIL, SKIP]
    assert "前置檢查失敗" in results[1].evidence
    assert lines[0].startswith("[FAIL] pre.status")


async def test_fail_fast_skips_remaining_and_exceptions_become_fail():
    async def crash(_ctx):
        raise ValueError("secret ccai_key1 leaked")

    checks = [Check("points.a", "points", crash, "d"), _check("points.b")]
    ctx = make_ctx(make_proxy(2))
    results = await run_checks(checks, ctx, fail_fast=True, out=lambda _: None)
    assert [r.status for r in results] == [FAIL, SKIP]
    assert "ccai_key1" not in results[0].evidence
    assert "<redacted>" in results[0].evidence
    results = await run_checks(checks, ctx, out=lambda _: None)
    assert [r.status for r in results] == [FAIL, PASS]


async def test_heavy_checks_need_yes():
    ctx = make_ctx(make_proxy(2))
    check = _check("combo.long", needs_yes=True)
    results = await run_checks([check], ctx, out=lambda _: None)
    assert results[0].status == SKIP and "--yes" in results[0].evidence
    ctx = make_ctx(make_proxy(2), yes=True)
    results = await run_checks([check], ctx, out=lambda _: None)
    assert results[0].status == PASS


async def test_dry_run_does_not_execute_non_pre_checks():
    called = []

    async def run(_ctx):
        called.append(1)
        return passed("x")

    check = Check("points.a", "points", run, "d", plan=lambda _ctx: "最多 3 個請求")
    results = await run_checks(
        [check], make_ctx(make_proxy(2)), dry_run=True, out=lambda _: None
    )
    assert not called
    assert results[0].status == SKIP and "最多 3 個請求" in results[0].evidence


# ── 報告 ────────────────────────────────────────────────────
def test_report_masks_secrets_and_keeps_only_hostname():
    results = [
        CheckResult(
            "points.a", FAIL, "bad ccai_secretvalue", details={"k": "ccai_secretvalue"}
        )
    ]
    report = build_report(
        results,
        proxy_url="https://campus.example:8443/api/v1/ai-proxy",
        options=HealthOptions(),
        selected=["points.a"],
        started_at=utc_now(),
        completed_at=utc_now(),
        secrets=["ccai_secretvalue"],
    )
    text = json.dumps(report, ensure_ascii=False)
    assert "ccai_secretvalue" not in text
    assert report["host"] == "campus.example"
    assert report["summary"] == {"PASS": 0, "FAIL": 1, "SKIP": 0}
    assert report["manual_items"]


# ── --list ──────────────────────────────────────────────────
def test_list_output_is_stable_and_complete():
    first = health_cli.format_list(health_cli.all_checks())
    assert first == health_cli.format_list(health_cli.all_checks())
    for check in health_cli.all_checks():
        assert check.id in first


def test_registry_ids_are_unique_and_suites_known():
    registry = health_cli.all_checks()
    assert len({c.id for c in registry}) == len(registry)
    for check in registry:
        assert check.id.split(".")[0] == check.suite
        assert check.suite in checks_mod.SUITES


# ── 容量／席位設定 ──────────────────────────────────────────
def test_parse_model_numbers_ok_and_case_insensitive():
    assert parse_model_numbers("Model-A=60, model-b=30", label="X") == {
        "model-a": 60,
        "model-b": 30,
    }
    assert parse_model_numbers("", label="X") == {}


@pytest.mark.parametrize(
    "text",
    [
        "model-a",
        "model-a=",
        "=5",
        "model-a=0",
        "model-a=-1",
        "model-a=x",
        "model-a=1.5",
        "a=1,A=2",
    ],
)
def test_parse_model_numbers_rejects_bad_values(text):
    with pytest.raises(LoadConfigurationError):
        parse_model_numbers(text, label="AI_API_CAPACITY")


def test_cli_override_wins_over_file():
    merged = merge_model_numbers(
        "model-a=60,model-b=30", ["MODEL-A=10"], env_name="E", flag="--capacity"
    )
    assert merged == {"model-a": 10, "model-b": 30}
    assert merge_model_numbers(None, [], env_name="E", flag="--capacity") == {}


def test_queue_limit_is_floor_of_1_65_c():
    assert [queue_limit(c) for c in (10, 60, 24)] == [16, 99, 39]


def test_build_options_parses_unlimited_model_flag():
    args = health_cli.build_parser().parse_args(["--unlimited-model", "free-model"])
    assert health_cli.build_options(args, {}).unlimited_model == "free-model"
    args = health_cli.build_parser().parse_args([])
    assert health_cli.build_options(args, {}).unlimited_model is None


# ── pre 檢查 ────────────────────────────────────────────────
async def test_pre_checks_pass_on_a_healthy_proxy():
    ctx = make_ctx(make_proxy(3))
    results = await run_checks(pre_checks.CHECKS, ctx, out=lambda _: None)
    assert [r.status for r in results] == [PASS, PASS, PASS]
    assert ctx.models == ("model-a", "model-b")


async def test_pre_status_rejects_admin_without_flag_and_busy_keys():
    proxy = make_proxy(3)
    proxy.keys["ccai_key2"].admin = True
    ctx = make_ctx(proxy)
    assert (await pre_checks.check_status(ctx)).status == FAIL
    ctx = make_ctx(proxy, allow_admin=True)
    assert (await pre_checks.check_status(ctx)).status == PASS
    proxy = make_proxy(3)
    proxy.keys["ccai_key3"].in_progress = 1
    assert (await pre_checks.check_status(make_ctx(proxy))).status == FAIL


async def test_pre_status_warns_on_non_default_quota():
    proxy = make_proxy(2, points=5, max_in_progress=7)
    outcome = await pre_checks.check_status(make_ctx(proxy))
    assert outcome.status == PASS
    assert len(outcome.warnings) == 4


async def test_pre_models_fails_when_catalogues_differ():
    proxy = make_proxy(2)
    original = proxy.handler

    async def handler(request):
        if (
            request.url.path.endswith("/models")
            and "key2" in request.headers["authorization"]
        ):
            return httpx.Response(200, json={"data": [{"id": "other"}]})
        return await original(request)

    proxy.handler = handler
    outcome = await pre_checks.check_models(make_ctx(proxy))
    assert outcome.status == FAIL


async def test_pre_window_waits_for_residual_usage_then_passes():
    proxy = make_proxy(2)
    proxy.keys["ccai_key1"].used.append((proxy.clock.now(), 5000))
    ctx = make_ctx(proxy)
    outcome = await pre_checks.check_window(ctx)
    assert outcome.status == PASS
    assert 60 <= proxy.clock.now() - 1000.0 <= 66


async def test_pre_window_fails_when_usage_never_clears():
    proxy = make_proxy(2)
    proxy.keys["ccai_key1"].used.append((proxy.clock.now(), 5000))
    ctx = make_ctx(proxy, window_wait=10.0)
    assert (await pre_checks.check_window(ctx)).status == FAIL


# ── 主流程（--dry-run／報告／退出碼）──────────────────────────
def _env_file(tmp_path, proxy, extra=""):
    path = tmp_path / ".env.ai-api-load.local"
    lines = ["AI_API_PUBLIC_BASE_URL=https://campus.example/api/v1"]
    lines += [f"CCAI_API_KEY_0{i}={key}" for i, key in enumerate(proxy.keys, start=1)]
    path.write_text("\n".join(lines) + "\n" + extra)
    return path


def _clear_process_credentials(monkeypatch):
    """主流程只讀暫存 env 檔：測試內設的行程環境金鑰也不能蓋過它。"""
    for name in list(os.environ):
        if name.startswith("CCAI_API_KEY_") or name in {
            "AI_API_PUBLIC_BASE_URL",
            "AI_API_CAPACITY",
            "AI_API_SEATS",
        }:
            monkeypatch.delenv(name, raising=False)


def _run_main(monkeypatch, tmp_path, proxy, argv, extra_env=""):
    _clear_process_credentials(monkeypatch)
    original = httpx.AsyncClient
    monkeypatch.setattr(
        health_cli.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=proxy.transport(), **kwargs),
    )
    report = tmp_path / "report.json"
    code = health_cli.main(
        [
            "--env-file",
            str(_env_file(tmp_path, proxy, extra_env)),
            "--report-file",
            str(report),
            *argv,
        ]
    )
    return code, report


def test_main_runs_pre_checks_and_writes_report(monkeypatch, tmp_path, capsys):
    proxy = make_proxy(3)
    code, report = _run_main(monkeypatch, tmp_path, proxy, ["--only", "pre.models"])
    assert code == 0
    data = json.loads(report.read_text(encoding="utf-8"))
    assert [r["id"] for r in data["results"]][:2] == ["pre.models", "pre.status"]
    out = capsys.readouterr().out
    assert "[PASS] pre.models" in out
    assert "未由腳本驗證的手動項目" in out
    assert "ccai_key" not in report.read_text(encoding="utf-8") + out


def test_main_dry_run_sends_no_generation_request(monkeypatch, tmp_path):
    proxy = make_proxy(3)
    code, _ = _run_main(
        monkeypatch, tmp_path, proxy, ["--dry-run", "--profile", "full"]
    )
    assert code == 0
    assert proxy.generated == 0
    assert not any(path.endswith("/chat/completions") for _, path in proxy.requests)


def _run_main_default_report(monkeypatch, tmp_path, proxy, argv):
    """不給 --report-file 的主流程：報告路徑取 health_cli.DEFAULT_REPORT_FILE。"""
    _clear_process_credentials(monkeypatch)
    original = httpx.AsyncClient
    monkeypatch.setattr(
        health_cli.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=proxy.transport(), **kwargs),
    )
    return health_cli.main(["--env-file", str(_env_file(tmp_path, proxy)), *argv])


def test_main_dry_run_without_report_file_keeps_existing_default(monkeypatch, tmp_path):
    proxy = make_proxy(3)
    default_report = tmp_path / "latest.json"
    default_report.write_text('{"previous": true}\n')
    monkeypatch.setattr(health_cli, "DEFAULT_REPORT_FILE", default_report)
    code = _run_main_default_report(
        monkeypatch, tmp_path, proxy, ["--dry-run", "--profile", "full"]
    )
    assert code == 0
    assert proxy.generated == 0
    assert default_report.read_text(encoding="utf-8") == '{"previous": true}\n'


def test_main_dry_run_with_explicit_report_file_writes_report(monkeypatch, tmp_path):
    proxy = make_proxy(3)
    code, report = _run_main(
        monkeypatch, tmp_path, proxy, ["--dry-run", "--profile", "full"]
    )
    assert code == 0
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["results"]
    assert all(
        r["status"] == PASS or r["skip_reason"] == "dry-run" for r in data["results"]
    )


def test_main_interrupted_keeps_completed_results(monkeypatch, tmp_path, capsys):
    async def cancel(_ctx):
        raise asyncio.CancelledError

    checks = [
        _check("pre.models"),
        Check("points.a", "points", cancel, "d"),
        _check("points.b"),
    ]
    monkeypatch.setattr(health_cli, "all_checks", lambda: checks)
    proxy = make_proxy(3)
    code, report = _run_main(monkeypatch, tmp_path, proxy, [])
    assert code == 130
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["interrupted"] is True
    assert [r["id"] for r in data["results"]] == ["pre.models"]
    assert data["summary"] == {"PASS": 1, "FAIL": 0, "SKIP": 0}
    assert "interrupted; partial results saved" in capsys.readouterr().err


def test_main_reports_configuration_errors_with_exit_2(monkeypatch, tmp_path, capsys):
    proxy = make_proxy(3)
    code, _ = _run_main(
        monkeypatch, tmp_path, proxy, [], extra_env="AI_API_CAPACITY=model-a=zero\n"
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "AI_API_CAPACITY" in err and "ccai_key" not in err
    code, _ = _run_main(monkeypatch, tmp_path, proxy, ["--only", "typo.*"])
    assert code == 2


def test_main_warns_when_capacity_names_unknown_model(monkeypatch, tmp_path, capsys):
    proxy = make_proxy(3)
    code, _ = _run_main(
        monkeypatch,
        tmp_path,
        proxy,
        ["--only", "pre.models"],
        extra_env="AI_API_CAPACITY=ghost=5\n",
    )
    assert code == 0
    assert "ghost" in capsys.readouterr().out


def test_main_pre_failure_gives_exit_1_and_no_further_checks(monkeypatch, tmp_path):
    proxy = make_proxy(3)
    proxy.keys["ccai_key1"].in_progress = 2
    code, report = _run_main(monkeypatch, tmp_path, proxy, [])
    assert code == 1
    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["summary"]["FAIL"] == 1


def test_main_credentials_missing_is_exit_2(monkeypatch, tmp_path):
    proxy = make_proxy(1)
    code, _ = _run_main(monkeypatch, tmp_path, proxy, [])
    assert code == 2


def test_main_ignores_polluted_process_environment(monkeypatch, tmp_path):
    # 開發者匯出過的真金鑰與位址會覆蓋 env 檔的值；離線測試只能用
    # 暫存 env 檔裡的假金鑰，否則假代理回 401、主流程應回 0 卻失敗。
    proxy = make_proxy(3)
    monkeypatch.setenv("CCAI_API_KEY_01", "ccai_polluted01")
    monkeypatch.setenv("CCAI_API_KEY_02", "ccai_polluted02")
    monkeypatch.setenv("AI_API_PUBLIC_BASE_URL", "https://polluted.example/api/v1")
    code, _ = _run_main(monkeypatch, tmp_path, proxy, ["--only", "pre.models"])
    assert code == 0


def test_main_keys_flag_limits_credentials(monkeypatch, tmp_path):
    proxy = make_proxy(5)
    code, report = _run_main(
        monkeypatch, tmp_path, proxy, ["--only", "pre.models", "--keys", "2"]
    )
    assert code == 0
    first = json.loads(report.read_text(encoding="utf-8"))["results"][0]
    assert first["id"] == "pre.models" and "2 把金鑰" in first["evidence"]


def test_skip_result_keeps_reason():
    outcome = skipped("沒有容量設定")
    assert outcome.status == SKIP and outcome.evidence == "沒有容量設定"


def test_example_env_file_parses_with_the_new_settings():
    from pathlib import Path

    from ai_api_live.env import parse_dotenv
    from ai_api_live.settings import CAPACITY_ENV, SEATS_ENV

    example = Path(__file__).resolve().parents[3] / ".env.ai-api-load.example"
    values = parse_dotenv(example)
    assert parse_model_numbers(values[CAPACITY_ENV], label=CAPACITY_ENV)
    assert parse_model_numbers(values[SEATS_ENV], label=SEATS_ENV)


# ── emit／報告寫檔的編碼 ─────────────────────────────────────
def test_emit_reconfigures_stdout_to_utf8_before_writing(monkeypatch):
    import sys

    class FakeStdout:
        def __init__(self):
            self.lines: list[str] = []
            self.reconfigured = None
            self.flushed = False

        def reconfigure(self, *, encoding=None, errors=None):
            self.reconfigured = (encoding, errors)

        def write(self, text):
            self.lines.append(text)

        def flush(self):
            self.flushed = True

    fake = FakeStdout()
    monkeypatch.setattr(sys, "stdout", fake)
    checks_mod.emit("≤ ≥ −")
    assert fake.reconfigured == ("utf-8", "replace")
    assert fake.lines == ["≤ ≥ −\n"]
    assert fake.flushed


def test_emit_works_when_stdout_has_no_reconfigure(monkeypatch):
    import io
    import sys

    buffer = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buffer)
    checks_mod.emit("ok")
    assert buffer.getvalue() == "ok\n"


def test_write_report_writes_utf8_with_lf(tmp_path):
    from ai_api_live.checks import write_report

    report = build_report(
        [CheckResult("points.status-math", PASS, "remaining 一致：≤ 20、≥ 1、− 0")],
        proxy_url="https://campus.example/api/v1/ai-proxy",
        options=HealthOptions(),
        selected=["points.status-math"],
        started_at=utc_now(),
        completed_at=utc_now(),
    )
    path = tmp_path / "nested" / "latest.json"
    write_report(path, report)
    raw = path.read_bytes()
    data = json.loads(raw.decode("utf-8"))
    assert data["results"][0]["evidence"] == "remaining 一致：≤ 20、≥ 1、− 0"
    assert b"\r\n" not in raw
    assert not (tmp_path / "nested" / "latest.json.tmp").exists()


# ── default_model 過濾已下線模型 ──────────────────────────────
def _ctx_with_offline_model():
    from ai_api_live.probe import AccountStatus, ModelStatus

    ctx = make_ctx(make_proxy(1))
    ctx.models = ("Model-A", "model-b")
    ctx.statuses = {
        1: AccountStatus(
            source="role_default",
            limit_per_minute=20,
            current_usage=0,
            remaining=20,
            max_in_progress=3,
            in_progress=0,
            disabled=False,
            error=None,
            models={
                "old-model": ModelStatus("old-model", 5, 0, 20),
                "model-a": ModelStatus("model-a", 20, 0, 20),
                "model-b": ModelStatus("model-b", 10, 0, 20),
            },
        )
    }
    return ctx


def test_default_model_skips_model_missing_from_models_catalogue():
    ctx = _ctx_with_offline_model()
    assert ctx.default_model() == "model-b"
    assert any("old-model" in warning for warning in ctx.model_warnings)
    ctx.default_model()
    assert sum("old-model" in warning for warning in ctx.model_warnings) == 1


def test_default_model_without_catalogue_keeps_smallest_limited_model():
    ctx = _ctx_with_offline_model()
    ctx.models = ()
    assert ctx.default_model() == "old-model"


async def test_run_checks_surfaces_offline_model_warning():
    async def pick_model(ctx):
        ctx.default_model()
        return passed("ok")

    ctx = _ctx_with_offline_model()
    lines: list[str] = []
    results = await run_checks(
        [Check("points.a", "points", pick_model, "d")], ctx, out=lines.append
    )
    assert any("old-model" in warning for warning in results[0].warnings)
    assert any("old-model" in line for line in lines)
    assert ctx.model_warnings == []
