"""AI API 真實環境一次健檢：命令列、選項解析與主流程。

入口是上一層的 ``ai_api_health_live.py``；用法與每個檢查的說明見該檔 docstring。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx

from . import keepalive_checks, points_checks, pre_checks, queue_checks
from .checks import (
    FAIL,
    MANUAL_ITEMS,
    PROFILES,
    SKIP,
    SUITES,
    Check,
    CheckResult,
    HealthContext,
    build_report,
    emit,
    exit_code,
    run_checks,
    select_checks,
    summary_line,
    utc_now,
    write_report,
)
from .core import (
    DEFAULT_ENV_FILE,
    REPO_ROOT,
    LoadConfigurationError,
    RemoteAPIError,
)
from .env import load_credentials, load_local_values, public_proxy_url
from .http import _positive_float, _positive_int
from .settings import (
    CAPACITY_ENV,
    DEFAULT_LONG_TOKENS_CAP,
    KEEPALIVE_AFTER_SECONDS,
    KEEPALIVE_INTERVAL_SECONDS,
    SEATS_ENV,
    HealthOptions,
    merge_model_numbers,
)

DEFAULT_REPORT_FILE = REPO_ROOT / "test-results" / "ai-api-health" / "latest.json"
QUICK_LONG_SECONDS = 45.0
FULL_LONG_SECONDS = 330.0
# 單次 HTTP 的讀取逾時：要涵蓋排隊（最久 120 秒）加生成
DEFAULT_TIMEOUT = 300.0


def all_checks() -> list[Check]:
    """登錄表；順序即執行順序（pre → points → queue → keepalive → combo）。"""
    return [
        *pre_checks.CHECKS,
        *points_checks.CHECKS,
        *queue_checks.CHECKS,
        *keepalive_checks.CHECKS,
        *queue_checks.COMBO_CHECKS,
    ]


def format_list(checks: Sequence[Check]) -> str:
    """--list 的輸出；不連線，順序與內容固定。"""
    rows = [("ID", "SUITE", "PROFILE", "COST", "說明")]
    for check in checks:
        profiles = "+".join(p for p in PROFILES if p in check.profiles) or "-"
        extra = "（需 --yes）" if check.needs_yes else ""
        rows.append(
            (check.id, check.suite, profiles, check.cost, check.description + extra)
        )
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    lines = [
        "  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row[:4]))
        + "  "
        + row[4]
        for row in rows
    ]
    lines.append("")
    lines.append(
        "COST：對一般學生帳號（20 點）的耗點請求數估計；max_tokens=1（保活類除外）"
    )
    return "\n".join(lines)


def _csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI API 真實環境一次健檢（點數、排隊、長輸出保活）；用法見檔案開頭說明。",
    )
    parser.add_argument(
        "--list", action="store_true", help="列出所有檢查後結束（不連線）"
    )
    parser.add_argument(
        "--profile",
        choices=PROFILES,
        default="quick",
        help="quick（預設，約 8–12 分鐘）或 full（含重負載項目，combo 另需 --yes）",
    )
    parser.add_argument(
        "--suite",
        action="append",
        default=[],
        type=_csv,
        help=f"只跑這些組（{','.join(SUITES)}；可用逗號、可重複）；pre 永遠會跑",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="PATTERN",
        help="只跑符合的檢查 ID，支援 *（例如 'keepalive.*'）；可重複，優先於 profile",
    )
    parser.add_argument(
        "--skip",
        action="append",
        default=[],
        metavar="PATTERN",
        help="排除符合的檢查 ID，支援 *；可重複",
    )
    parser.add_argument(
        "--model",
        default=None,
        help="一般檢查用的模型；預設為有限模型中每人上限 N 最小者",
    )
    parser.add_argument(
        "--long-model",
        default=None,
        help="保活檢查用的模型；預設同 --model，兩者都沒給時取有限模型中實測最慢者",
    )
    parser.add_argument(
        "--queue-model", default=None, help="排隊檢查用的模型；預設同 --model"
    )
    parser.add_argument(
        "--unlimited-model",
        default=None,
        help="平台不限速的模型（models.json 的 litellm.rpm 為 false）；"
        "queue.unlimited-model 只測明確指定的模型，沒給就略過。"
        "status 的每人上限為不限不代表平台不限速，不可自動挑選",
    )
    parser.add_argument(
        "--capacity",
        action="append",
        default=[],
        metavar="MODEL=C",
        help=f"模型容量 C（暫時覆寫 {CAPACITY_ENV}）；排隊上限 Q=floor(1.65*C)；可重複",
    )
    parser.add_argument(
        "--seats",
        action="append",
        default=[],
        metavar="MODEL=S",
        help=f"模型處理席位 S（暫時覆寫 {SEATS_ENV}）；combo 檢查用；可重複",
    )
    parser.add_argument(
        "--long-seconds",
        type=_positive_float,
        default=None,
        help=f"保活檢查要生成的秒數；預設 quick {QUICK_LONG_SECONDS:g}、full {FULL_LONG_SECONDS:g}",
    )
    parser.add_argument(
        "--long-tokens-cap",
        type=_positive_int,
        default=DEFAULT_LONG_TOKENS_CAP,
        help=f"保活檢查 max_tokens 的上限，預設 {DEFAULT_LONG_TOKENS_CAP}",
    )
    parser.add_argument(
        "--prompt-tokens",
        type=_positive_int,
        default=None,
        help="長 prompt 檢查的 prompt token 數（約 max_model_len）；沒給就略過該檢查",
    )
    parser.add_argument(
        "--keepalive-after",
        type=_positive_float,
        default=KEEPALIVE_AFTER_SECONDS,
        help=f"後端第一次保活的秒數，預設 {KEEPALIVE_AFTER_SECONDS:g}（對應 relay_service）",
    )
    parser.add_argument(
        "--keepalive-interval",
        type=_positive_float,
        default=KEEPALIVE_INTERVAL_SECONDS,
        help=f"後端保活間隔秒數，預設 {KEEPALIVE_INTERVAL_SECONDS:g}",
    )
    parser.add_argument(
        "--duration",
        type=_positive_float,
        default=None,
        help="queue.retry-storm 持續秒數，預設 60",
    )
    parser.add_argument(
        "--queue-slack",
        type=_positive_float,
        default=30.0,
        help="queue.burst 的耗時門檻 = 120 秒 + 這個值（單次生成時間），預設 30",
    )
    parser.add_argument(
        "--per-key",
        type=_positive_int,
        default=None,
        help="每把 key 同時送幾個請求，取代預設的保守值 3（只在確定帳號同時數不受限，"
        "例如管理員時使用）",
    )
    parser.add_argument(
        "--keys", type=_positive_int, default=None, help="使用前 N 把 key，預設全部"
    )
    parser.add_argument(
        "--allow-admin", action="store_true", help="接受管理員 key（只驗排隊與併發）"
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help="本機 ignored dotenv，預設 .env.ai-api-load.local",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="覆寫 AI_API_PUBLIC_BASE_URL；必須以 /api/v1 結尾",
    )
    parser.add_argument(
        "--timeout",
        type=_positive_float,
        default=DEFAULT_TIMEOUT,
        help=f"單次 HTTP 讀取逾時秒數，預設 {DEFAULT_TIMEOUT:g}",
    )
    parser.add_argument(
        "--report-file",
        type=Path,
        default=None,
        help="JSON 報告路徑，預設 test-results/ai-api-health/latest.json"
        "（--dry-run 時只有明確指定才寫報告）",
    )
    parser.add_argument(
        "--max-calls",
        type=_positive_int,
        default=120,
        help="單一檢查最多送幾個耗點請求，預設 120；超過就略過",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只印出會跑的檢查與用量估計，不送生成請求（仍會讀 /models 與 status）；"
        "不寫報告，除非明確指定 --report-file",
    )
    parser.add_argument("--fail-fast", action="store_true", help="第一個 FAIL 就停")
    parser.add_argument(
        "--strict", action="store_true", help="SKIP 也視為失敗（PR 合併後的正式驗收用）"
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="允許重負載檢查（combo.*、超過 120 秒的 retry-storm）",
    )
    return parser


def build_options(args: argparse.Namespace, values: dict[str, str]) -> HealthOptions:
    long_seconds = args.long_seconds
    if long_seconds is None:
        long_seconds = (
            FULL_LONG_SECONDS if args.profile == "full" else QUICK_LONG_SECONDS
        )
    return HealthOptions(
        profile=args.profile,
        model=args.model,
        long_model=args.long_model or args.model,
        queue_model=args.queue_model or args.model,
        unlimited_model=args.unlimited_model,
        capacity=merge_model_numbers(
            values.get(CAPACITY_ENV),
            args.capacity,
            env_name=CAPACITY_ENV,
            flag="--capacity",
        ),
        seats=merge_model_numbers(
            values.get(SEATS_ENV), args.seats, env_name=SEATS_ENV, flag="--seats"
        ),
        long_seconds=long_seconds,
        long_tokens_cap=args.long_tokens_cap,
        prompt_tokens=args.prompt_tokens,
        keepalive_after=args.keepalive_after,
        keepalive_interval=args.keepalive_interval,
        max_calls=args.max_calls,
        allow_admin=args.allow_admin,
        yes=args.yes,
        duration=args.duration if args.duration is not None else 60.0,
        queue_slack=args.queue_slack,
        per_key=args.per_key,
        dry_run=args.dry_run,
    )


def _warn_unknown_models(options: HealthOptions, models: Sequence[str]) -> list[str]:
    known = {m.lower() for m in models}
    warnings = [
        f"{name} 的 {label} 設定了 {model}，但 /models 沒有這個模型（暫時下線？）"
        for label, mapping, name in (
            ("容量", options.capacity, CAPACITY_ENV),
            ("席位", options.seats, SEATS_ENV),
        )
        for model in mapping
        if model not in known
    ]
    if options.unlimited_model and options.unlimited_model.lower() not in known:
        warnings.append(
            f"--unlimited-model 設定了 {options.unlimited_model}，"
            "但 /models 沒有這個模型（暫時下線？）"
        )
    return warnings


async def async_main(args: argparse.Namespace) -> int:
    checks = all_checks()
    suites = [name for group in args.suite for name in group]
    selected = select_checks(
        checks, profile=args.profile, suites=suites, only=args.only, skip=args.skip
    )
    values = load_local_values(args.env_file)
    options = build_options(args, values)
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
    secrets = tuple(credential.value for credential in credentials)
    connections = len(credentials) * 50
    started_at = utc_now()
    interrupted = False
    # 在這裡累積結果：run_checks 把結果收在函式內的區域變數，被取消時會整批丟掉，
    # 所以逐個呼叫它、每完成一個就存起來，中斷時已完成的檢查才不會遺失。
    results: list[CheckResult] = []
    stop_reason: str | None = None
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(args.timeout),
        limits=httpx.Limits(
            max_connections=connections, max_keepalive_connections=connections
        ),
    ) as client:
        ctx = HealthContext(
            client=client,
            proxy_url=proxy_url,
            credentials=credentials,
            options=options,
            secrets=secrets,
        )
        emit(
            f"AI API 健檢：{len(credentials)} 把 key，profile={args.profile}，"
            f"{len(selected)} 個檢查" + ("（dry-run）" if args.dry_run else "")
        )
        try:
            for check in selected:
                if stop_reason is not None:
                    result = CheckResult(
                        check.id, SKIP, stop_reason, skip_reason=stop_reason
                    )
                    emit(f"[{result.status}] {result.id} — {result.evidence}")
                    results.append(result)
                    continue
                batch = await run_checks([check], ctx, dry_run=args.dry_run)
                results.extend(batch)
                if batch and batch[0].status == FAIL and stop_reason is None:
                    if check.suite == "pre":
                        stop_reason = f"前置檢查失敗（{check.id}），其餘檢查不執行"
                    elif args.fail_fast:
                        stop_reason = "--fail-fast：前面已有檢查失敗"
        except asyncio.CancelledError:
            interrupted = True
        for warning in _warn_unknown_models(options, ctx.models):
            emit(f"[WARN] {warning}")
    report_file = (
        args.report_file if args.report_file is not None else DEFAULT_REPORT_FILE
    )
    # --dry-run 只印出檢查與用量估計，不覆蓋上一輪正式健檢的報告；
    # 只有使用者明確給 --report-file 時才寫。
    write_report_file = not args.dry_run or args.report_file is not None
    if write_report_file:
        report = build_report(
            results,
            proxy_url=proxy_url,
            options=options,
            selected=[check.id for check in selected],
            started_at=started_at,
            completed_at=utc_now(),
            secrets=secrets,
            interrupted=interrupted,
        )
        write_report(report_file, report)
    emit(summary_line(results))
    if write_report_file:
        emit(f"Report: {report_file}")
    emit("未由腳本驗證的手動項目：")
    for item in MANUAL_ITEMS:
        emit(f"  [ ] {item}")
    if interrupted:
        if write_report_file:
            sys.stderr.write("[ERROR] interrupted; partial results saved\n")
        else:
            sys.stderr.write("[ERROR] interrupted\n")
        return 130
    return exit_code(results, strict=args.strict)


def main(argv: Sequence[str] | None = None) -> int:
    args: Any = build_parser().parse_args(argv)
    if args.list:
        emit(format_list(all_checks()))
        return 0
    try:
        return asyncio.run(async_main(args))
    except (LoadConfigurationError, RemoteAPIError) as exc:
        sys.stderr.write(f"[ERROR] {exc}\n")
        return 2
    except KeyboardInterrupt:
        sys.stderr.write("[ERROR] interrupted\n")
        return 130
