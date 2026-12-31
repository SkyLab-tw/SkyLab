"""Run a controlled multi-key load test against the public Campus AI API.

The runner intentionally does not create users or API credentials.  Prepare
short-lived ``ccai_*`` credentials on the remote test environment first, then
place them in the local, ignored ``.env.ai-api-load.local`` file:

    AI_API_PUBLIC_BASE_URL=https://example.test/api/v1
    CCAI_API_KEY_01=ccai_...
    CCAI_API_KEY_02=ccai_...

Run from the repository root (or use the default paths resolved from this
file):

    python scripts/AI_live_test/ai_api_load_live.py --requests 100 --concurrency 10

Capacity scenarios send to one model; each key (one student account) carries at
most the account's ``max_in_progress`` requests at once, read from
``/rate-limit/status`` before anything is sent.  The keys must belong to
different non-admin accounts; every key is checked before and after a scenario.
With model capacity C the queue holds floor(1.65 * C) requests (C = 10 -> 16):

    python scripts/AI_live_test/ai_api_load_live.py --scenario burst --model M --total 16 --keys 10
    python scripts/AI_live_test/ai_api_load_live.py --scenario fairness --model M --keys 10
    python scripts/AI_live_test/ai_api_load_live.py --scenario overflow --model M --total 26 --keys 10
    python scripts/AI_live_test/ai_api_load_live.py --scenario retry-storm --model M --duration 180

The report is always written to ``test-results/ai-api-load/latest.json`` by
default.  Secrets are never printed or written to the report.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .core import (
    ADMIN_PER_KEY,
    DEFAULT_ENV_FILE,
    DEFAULT_PROMPT,
    DEFAULT_REPORT_FILE,
    FAIRNESS_FIRST_KEY,
    MAX_IN_PROGRESS_CAP,
    RETRY_STATUSES,
    SCENARIOS,
    Credential,
    LoadCase,
    LoadConfigurationError,
    RemoteAPIError,
    RequestResult,
)
from .env import load_credentials, load_local_values, public_proxy_url
from .http import (
    _not_sent,
    _per_key,
    _positive_float,
    _positive_int,
    _status_report,
    check_planned_load,
    postflight_status,
    preflight_models,
    preflight_status,
)
from .load import (
    _atomic_write_json,
    build_cases,
    build_report,
    choose_models,
    probe_general_api,
    run_cases,
    run_retry_storm,
    run_simultaneous,
    scenario_cases,
    wait_first_key_in_progress,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help="本機 ignored dotenv，預設為 .env.ai-api-load.local",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="覆寫 AI_API_PUBLIC_BASE_URL；必須以 /api/v1 結尾",
    )
    parser.add_argument(
        "--model",
        action="append",
        default=[],
        help="只測指定模型；可重複指定，未指定則測所有公開模型",
    )
    parser.add_argument(
        "--requests",
        type=_positive_int,
        default=10,
        dest="requests_per_scenario",
        help="每個模型／stream 模式的請求數，預設 10",
    )
    parser.add_argument(
        "--concurrency",
        type=_positive_int,
        default=2,
        help="本機同時發出的請求數，預設 2",
    )
    parser.add_argument(
        "--arrival-rpm",
        type=_positive_float,
        default=6.0,
        help="固定總到達 RPM，預設 6；併發上限造成的延後會記入報告",
    )
    parser.add_argument(
        "--prompt",
        default=DEFAULT_PROMPT,
        help="固定測試 prompt；比較長輸出時明確指定，報告只保留指紋",
    )
    parser.add_argument(
        "--stream",
        choices=("false", "true", "both"),
        default="false",
        help="測試 non-stream、stream 或 both；預設 false",
    )
    parser.add_argument(
        "--max-tokens",
        type=_positive_int,
        default=32,
        help="每次請求的 max_tokens，預設 32",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=120.0,
        help="單次 HTTP timeout 秒數，預設 120",
    )
    parser.add_argument(
        "--report-file",
        type=Path,
        default=DEFAULT_REPORT_FILE,
        help="JSON 報告路徑，預設 test-results/ai-api-load/latest.json",
    )
    parser.add_argument(
        "--scenario",
        choices=SCENARIOS,
        default="default",
        help=(
            "default：依 --requests／--arrival-rpm 固定到達（原行為）；"
            "burst／overflow：--total 個同時送、平均分到 --keys 把 key；"
            "fairness：key 01 送 3 個、其餘各 1 個；"
            "retry-storm：每把 key 依帳號同時進行上限並行，被拒依 Retry-After 重送，持續 --duration 秒。"
            "非 default 情境只測 1 個模型（--model 指定一次）"
        ),
    )
    parser.add_argument(
        "--total",
        type=_positive_int,
        default=100,
        help="burst／overflow 的總請求數，預設 100（每把 key 不可超過帳號的同時進行上限）",
    )
    parser.add_argument(
        "--keys",
        type=_positive_int,
        default=None,
        help="使用前 N 把 key（依序號），預設全部",
    )
    parser.add_argument(
        "--allow-admin",
        action="store_true",
        help=(
            "接受管理員 key：管理員不受帳號額度限制，只驗排隊與併發；"
            f"每把 key 同時 {ADMIN_PER_KEY} 個"
        ),
    )
    parser.add_argument(
        "--duration",
        type=_positive_float,
        default=60.0,
        help="retry-storm 持續秒數，預設 60；到時不再送出新請求",
    )
    return parser


def _stream_modes(value: str) -> tuple[bool, ...]:
    return {"false": (False,), "true": (True,), "both": (False, True)}[value]


def _retry_scenario_exit_code(results: Sequence[RequestResult]) -> int:
    """overflow／retry-storm 的退出碼：只放行成功的列與 429／503。

    401、500、502、連線錯誤、以及 200 但內容無效的列都不算通過；
    全程沒有任何成功請求也不算通過（比照 queue_checks.judge_retry_storm）。
    """
    if not any(result.ok for result in results):
        return 1
    if any(
        not result.ok and result.status_code not in RETRY_STATUSES
        for result in results
    ):
        return 1
    return 0


async def async_main(args: argparse.Namespace) -> int:
    values = load_local_values(args.env_file)
    base_url = args.base_url or values.get("AI_API_PUBLIC_BASE_URL", "")
    if not base_url:
        raise LoadConfigurationError(
            f"missing AI_API_PUBLIC_BASE_URL in {args.env_file} or process environment"
        )
    proxy_url = public_proxy_url(base_url)
    credentials = load_credentials(values)
    if args.keys is not None:
        if args.keys > len(credentials):
            raise LoadConfigurationError(
                f"--keys {args.keys} exceeds the {len(credentials)} loaded keys"
            )
        credentials = credentials[: args.keys]
    stream_modes = _stream_modes(args.stream)
    if args.scenario != "default":
        if len(args.model) != 1:
            raise LoadConfigurationError(
                f"--scenario {args.scenario} needs exactly one --model"
            )
        if len(stream_modes) != 1:
            raise LoadConfigurationError(
                f"--scenario {args.scenario} needs --stream true or false"
            )
        return await run_scenario(args, proxy_url, credentials, stream_modes[0])

    timeout = httpx.Timeout(args.timeout)
    limits = httpx.Limits(
        max_connections=max(args.concurrency, len(credentials)),
        max_keepalive_connections=max(args.concurrency, 1),
    )
    secrets = tuple(credential.value for credential in credentials)
    started_at = datetime.now(timezone.utc)
    async with (
        httpx.AsyncClient(timeout=timeout, limits=limits) as client,
        httpx.AsyncClient(
            timeout=timeout, limits=httpx.Limits(max_connections=1)
        ) as general_client,
    ):
        available_models = await preflight_models(client, proxy_url, credentials)
        selected_models = choose_models(available_models, args.model)
        cases = build_cases(
            selected_models,
            credentials,
            requests_per_scenario=args.requests_per_scenario,
            stream_modes=stream_modes,
        )
        print(
            f"[PASS] preflight: {len(credentials)} keys, "
            f"{len(available_models)} public models"
        )
        print(
            f"[PASS] scenario: {len(cases)} requests, "
            f"concurrency={args.concurrency}, modes={','.join('stream' if item else 'non-stream' for item in stream_modes)}"
        )
        result_slots: list[RequestResult | None] = [None] * len(cases)
        general_results: list[dict[str, Any]] = []
        workload_started = time.perf_counter()
        interrupted = False
        workloads = [
            asyncio.create_task(
                run_cases(
                    client,
                    proxy_url,
                    cases,
                    concurrency=args.concurrency,
                    max_tokens=args.max_tokens,
                    secrets=secrets,
                    arrival_rpm=args.arrival_rpm,
                    prompt=args.prompt,
                    result_slots=result_slots,
                    started=workload_started,
                )
            ),
            asyncio.create_task(
                probe_general_api(
                    general_client,
                    proxy_url.removesuffix("/ai-proxy") + "/utils/health-check/",
                    requests=len(cases),
                    arrival_rpm=args.arrival_rpm,
                    rows=general_results,
                    started=workload_started,
                )
            ),
        ]
        try:
            await asyncio.gather(*workloads)
        except asyncio.CancelledError:
            interrupted = True
            for task in workloads:
                task.cancel()
            await asyncio.gather(*workloads, return_exceptions=True)
        results = tuple(
            row if row is not None else _not_sent(case, index, args.arrival_rpm)
            for index, (case, row) in enumerate(zip(cases, result_slots, strict=True))
        )
    completed_at = datetime.now(timezone.utc)

    report = build_report(
        started_at=started_at,
        completed_at=completed_at,
        proxy_url=proxy_url,
        available_models=available_models,
        selected_models=selected_models,
        credentials=credentials,
        requests_per_scenario=args.requests_per_scenario,
        concurrency=args.concurrency,
        max_tokens=args.max_tokens,
        stream_modes=stream_modes,
        results=results,
        arrival_rpm=args.arrival_rpm,
        prompt=args.prompt,
        general_api_results=general_results,
        timeout_seconds=args.timeout,
        interrupted=interrupted,
    )
    _atomic_write_json(args.report_file, report)

    summary = report["summary"]
    print(
        f"Totals: PASS={summary['success']} "
        f"FAIL={summary['http_failures']} ERROR={summary['client_errors']} "
        f"TOTAL={summary['total']}"
    )
    print(f"Report: {args.report_file}")
    if interrupted:
        print("[ERROR] interrupted; partial results saved", file=sys.stderr)
        return 130
    return 0 if summary["failed"] == 0 else 1


async def run_scenario(
    args: argparse.Namespace,
    proxy_url: str,
    credentials: Sequence[Credential],
    stream: bool,
) -> int:
    """burst／fairness／overflow／retry-storm；排隊時間以後端指標與日誌為準。

    閉環：壓測前檢查（B-L1）不過就一個生成請求都不送；壓測後檢查（B-L3）
    每把 key 的同時進行數要歸 0。
    """
    timeout = httpx.Timeout(args.timeout)
    # 每把 key 的同時數要等讀到 status 才知道，連線池先開到後台可設的上限
    connections = len(credentials) * MAX_IN_PROGRESS_CAP
    limits = httpx.Limits(
        max_connections=connections, max_keepalive_connections=connections
    )
    secrets = tuple(credential.value for credential in credentials)
    started_at = datetime.now(timezone.utc)
    scenario: dict[str, Any] = {"name": args.scenario, "keys": len(credentials)}
    leaked: list[int] = []
    async with httpx.AsyncClient(timeout=timeout, limits=limits) as client:
        available_models = await preflight_models(client, proxy_url, credentials)
        selected_models = choose_models(available_models, args.model)
        model = selected_models[0]
        statuses = await preflight_status(
            client, proxy_url, credentials, allow_admin=args.allow_admin
        )
        per_key = _per_key(statuses)
        scenario["per_key"] = per_key
        scenario["allow_admin"] = args.allow_admin
        scenario["preflight"] = _status_report(statuses)
        interrupted = False
        if args.scenario == "retry-storm":
            check_planned_load(statuses, model, dict.fromkeys(statuses, per_key))
            scenario["duration_seconds"] = args.duration
            cases: tuple[LoadCase, ...] = ()
            rows: list[RequestResult] = []
            print(
                f"[PASS] preflight: {len(credentials)} keys, {per_key} in progress each"
            )
            print(
                f"[PASS] scenario retry-storm: {len(credentials)} keys x "
                f"{per_key} for {args.duration:g}s"
            )
            try:
                await run_retry_storm(
                    client,
                    proxy_url,
                    model,
                    credentials,
                    stream=stream,
                    duration=args.duration,
                    max_tokens=args.max_tokens,
                    secrets=secrets,
                    rows=rows,
                    prompt=args.prompt,
                    per_key=per_key,
                )
            except asyncio.CancelledError:
                interrupted = True
            results = tuple(sorted(rows, key=lambda row: row.sequence))
        else:
            if args.scenario != "fairness":
                scenario["total"] = args.total
            cases = scenario_cases(
                args.scenario,
                model,
                credentials,
                total=args.total,
                stream=stream,
                per_key=per_key,
            )
            check_planned_load(
                statuses, model, Counter(case.credential.index for case in cases)
            )
            print(
                f"[PASS] preflight: {len(credentials)} keys, {per_key} in progress each"
            )
            print(
                f"[PASS] scenario {args.scenario}: {len(cases)} requests at once "
                f"on {len(credentials)} keys"
            )
            slots: list[RequestResult | None] = [None] * len(cases)
            try:
                if args.scenario == "fairness":
                    # 先送第一把 key 的 FAIRNESS_FIRST_KEY 個，等它們
                    # 進到佇列再送其他 key；wait_first_key_in_progress
                    # 逾時或請求已先完成時丟 LoadConfigurationError，
                    # 由 main 回報錯誤，不可默默繼續。
                    await run_simultaneous(
                        client,
                        proxy_url,
                        cases,
                        max_tokens=args.max_tokens,
                        secrets=secrets,
                        result_slots=slots,
                        prompt=args.prompt,
                        lead=FAIRNESS_FIRST_KEY,
                        lead_ready=lambda: wait_first_key_in_progress(
                            client, proxy_url, credentials[0]
                        ),
                    )
                else:
                    await run_simultaneous(
                        client,
                        proxy_url,
                        cases,
                        max_tokens=args.max_tokens,
                        secrets=secrets,
                        result_slots=slots,
                        prompt=args.prompt,
                    )
            except asyncio.CancelledError:
                interrupted = True
            results = tuple(
                row if row is not None else _not_sent(case, 0, 1.0)
                for case, row in zip(cases, slots, strict=True)
            )
        postflight_error: str | None = None
        if not interrupted:
            try:
                after, leaked = await postflight_status(
                    client, proxy_url, credentials
                )
            except asyncio.CancelledError:
                interrupted = True
                postflight_error = "interrupted during postflight"
                scenario["postflight_error"] = postflight_error
            except RemoteAPIError as exc:
                postflight_error = f"{type(exc).__name__}: {exc}"
                scenario["postflight_error"] = postflight_error
            else:
                scenario["postflight"] = _status_report(after)
                scenario["postflight_leaked_keys"] = [
                    f"{index:02d}" for index in leaked
                ]
    report = build_report(
        started_at=started_at,
        completed_at=datetime.now(timezone.utc),
        proxy_url=proxy_url,
        available_models=available_models,
        selected_models=selected_models,
        credentials=credentials,
        requests_per_scenario=len(cases) or len(results),
        concurrency=len(credentials) * per_key,
        max_tokens=args.max_tokens,
        stream_modes=(stream,),
        results=results,
        prompt=args.prompt,
        timeout_seconds=args.timeout,
        interrupted=interrupted,
        scenario=scenario,
    )
    _atomic_write_json(args.report_file, report)
    summary = report["summary"]
    print(
        f"Totals: PASS={summary['success']} "
        f"FAIL={summary['http_failures']} ERROR={summary['client_errors']} "
        f"TOTAL={summary['total']}"
    )
    print(f"Report: {args.report_file}")
    if interrupted:
        print("[ERROR] interrupted; partial results saved", file=sys.stderr)
        return 130
    if postflight_error is not None:
        print(f"[FAIL] postflight: {postflight_error}", file=sys.stderr)
        return 1
    if leaked:
        print(
            "[FAIL] postflight: in-progress count did not return to 0 on key(s) "
            + ", ".join(f"{index:02d}" for index in leaked),
            file=sys.stderr,
        )
        return 1
    print("[PASS] postflight: every key has 0 in progress")
    if args.scenario in {"overflow", "retry-storm"}:
        return _retry_scenario_exit_code(results)
    return 0 if summary["failed"] == 0 else 1


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return asyncio.run(async_main(args))
    except (LoadConfigurationError, RemoteAPIError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("[ERROR] interrupted", file=sys.stderr)
        return 130
