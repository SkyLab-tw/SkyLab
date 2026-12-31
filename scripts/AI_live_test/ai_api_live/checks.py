"""檢查框架：登錄、選取、執行、報告與退出碼。

每個檢查是一個 ``Check``（ID 形如 ``points.exhaust``，ID 就是 CLI 選取的單位），
執行後得到 ``PASS``／``FAIL``／``SKIP`` 加上量到的數字（evidence）。
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import re
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .core import Credential, LoadConfigurationError, RemoteAPIError
from .probe import AccountStatus, ModelStatus, read_status
from .settings import HealthOptions

PASS = "PASS"
FAIL = "FAIL"
SKIP = "SKIP"
SUITES = ("pre", "points", "queue", "keepalive", "combo")
PROFILES = ("quick", "full")
_SECRET_RE = re.compile(r"ccai_[A-Za-z0-9_-]+")

# 腳本看不到的項目；結束時一律印出，不假裝已驗證
MANUAL_ITEMS = (
    "vLLM 斷線後 abort、num_requests_running 5 秒內下降（vLLM log／metrics）",
    "LiteLLM 429 次數 = 0；queue_full／queue_displaced 紀錄的 user_id 與 overflow 被拒者吻合（後端日誌與指標）",
    "PgBouncer cl_waiting 峰值 = 0、/api/v1/utils/health-check/ready 全程 200（健檢進行時另開終端探測）",
    "後台改個人覆寫、模型下線切換、角色預設後「下一個請求生效」（後台畫面＋status）",
    "後台 AI 用量頁：長請求耗時與狀態顯示",
    "健檢後復原確認：測試帳號 status 為預設值、in_progress == 0",
)


def emit(line: str = "") -> None:
    stream = sys.stdout
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        # 輸出被導向檔案或管線時，繁中 Windows 的 stdout 預設是 cp950，
        # 編不了 ≤／≥／−；先改成 UTF-8，編不了的字元以替換字元輸出而非當掉。
        reconfigure(encoding="utf-8", errors="replace")
    stream.write(line + "\n")
    stream.flush()


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "<redacted>")
    return _SECRET_RE.sub("<redacted>", text)


@dataclass
class Outcome:
    """檢查函式的回傳值。"""

    status: str
    evidence: str
    details: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


def passed(evidence: str, **details: Any) -> Outcome:
    return Outcome(PASS, evidence, details)


def failed(evidence: str, **details: Any) -> Outcome:
    return Outcome(FAIL, evidence, details)


def skipped(reason: str, **details: Any) -> Outcome:
    return Outcome(SKIP, reason, details)


@dataclass
class CheckResult:
    id: str
    status: str
    evidence: str
    duration_ms: int = 0
    skip_reason: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


class WindowNotClean(RemoteAPIError):
    """等不到點數視窗乾淨的金鑰。"""


class NoEligibleKey(RemoteAPIError):
    """沒有任何金鑰符合這個檢查要的帳號類型（檢查據此 SKIP）。"""


Sleep = Callable[[float], Awaitable[None]]


@dataclass
class HealthContext:
    client: httpx.AsyncClient
    proxy_url: str
    credentials: tuple[Credential, ...]
    options: HealthOptions
    secrets: tuple[str, ...] = ()
    models: tuple[str, ...] = ()
    statuses: dict[int, AccountStatus] = field(default_factory=dict)
    shared: dict[str, Any] = field(default_factory=dict)
    used_keys: dict[int, float] = field(default_factory=dict)
    model_warnings: list[str] = field(default_factory=list)
    sleep: Sleep = asyncio.sleep
    clock: Callable[[], float] = time.monotonic

    async def refresh_statuses(self) -> dict[int, AccountStatus]:
        self.statuses = {
            credential.index: await read_status(self.client, self.proxy_url, credential)
            for credential in self.credentials
        }
        return self.statuses

    def mark_used(self, credential: Credential) -> None:
        self.used_keys[credential.index] = self.clock()

    async def clean_credential(
        self,
        accept: Callable[[AccountStatus], bool] = lambda s: (
            not s.is_admin and s.limit_per_minute is not None
        ),
    ) -> tuple[Credential, AccountStatus]:
        """找一把點數視窗乾淨、沒有進行中請求的金鑰；優先用還沒用過的。

        全部都不乾淨時每 ``window_poll`` 秒重查，最多等 ``window_wait`` 秒。
        """
        deadline = self.clock() + self.options.window_wait
        while True:
            statuses = await self.refresh_statuses()
            ready = [
                (self.used_keys.get(c.index, -1.0), c.index, c)
                for c in self.credentials
                if accept(statuses[c.index])
                and statuses[c.index].in_progress == 0
                and statuses[c.index].is_clean()
            ]
            if ready:
                _, _, credential = min(ready, key=lambda item: item[:2])
                return credential, statuses[credential.index]
            eligible = [c for c in self.credentials if accept(statuses[c.index])]
            if not eligible:
                raise NoEligibleKey("no key matches the account type this check needs")
            if self.clock() >= deadline:
                raise WindowNotClean(
                    f"no key has a clean points window after {self.options.window_wait:g}s"
                )
            await self.sleep(self.options.window_poll)

    async def wait_all_clean(
        self, credentials: Sequence[Credential] | None = None
    ) -> None:
        """等指定金鑰（預設全部）的點數視窗歸零、沒有進行中的請求。"""
        targets = tuple(credentials or self.credentials)
        deadline = self.clock() + self.options.window_wait
        while True:
            statuses = {
                c.index: await read_status(self.client, self.proxy_url, c)
                for c in targets
            }
            self.statuses.update(statuses)
            dirty = [
                i for i, s in statuses.items() if s.in_progress != 0 or not s.is_clean()
            ]
            if not dirty:
                return
            if self.clock() >= deadline:
                raise WindowNotClean(
                    "key(s) "
                    + ", ".join(f"{i:02d}" for i in sorted(dirty))
                    + f" are not clean after {self.options.window_wait:g}s"
                )
            await self.sleep(self.options.window_poll)

    def available_limited_models(self, status: AccountStatus) -> list[ModelStatus]:
        """status 裡有限的模型，排除 /models 沒有的（DB 有設定、已下線的模型）。

        還沒拿到 /models 清單時（``self.models`` 為空）不做過濾，維持原樣；
        有被排除的模型時記一則 warning，``run_checks`` 會把它附在檢查結果上。
        """
        limited = status.limited_models()
        if not self.models:
            return limited
        known = {model.lower() for model in self.models}
        kept: list[ModelStatus] = []
        for item in limited:
            if item.model.lower() in known:
                kept.append(item)
            else:
                warning = (
                    f"模型 {item.model} 在 status 有設定（每人上限 {item.limit}），"
                    "但 /models 沒有，自動選模型時略過"
                )
                if warning not in self.model_warnings:
                    self.model_warnings.append(warning)
        return kept

    def default_model(self) -> str | None:
        """--model，沒給就取一般帳號 status 裡每人上限 N 最小的有限模型。

        自動選取只考慮 /models 上線的模型；DB 有設定但已從 LiteLLM 移除的
        模型不在候選之列，免得對不存在的模型送請求而誤判失敗。
        """
        if self.options.model:
            return self.options.model
        for status in self.statuses.values():
            if status.is_admin:
                continue
            limited = self.available_limited_models(status)
            if limited:
                return limited[0].model
        return None


CheckFn = Callable[[HealthContext], Awaitable[Outcome]]
PlanFn = Callable[[HealthContext], str]


@dataclass(frozen=True)
class Check:
    id: str
    suite: str
    run: CheckFn
    description: str
    cost: str = "0"
    profiles: frozenset[str] = frozenset(PROFILES)
    needs_yes: bool = False
    plan: PlanFn | None = None


def _matches(check_id: str, patterns: Iterable[str]) -> bool:
    return any(fnmatch.fnmatchcase(check_id, pattern) for pattern in patterns)


def select_checks(
    checks: Sequence[Check],
    *,
    profile: str,
    suites: Sequence[str] = (),
    only: Sequence[str] = (),
    skip: Sequence[str] = (),
) -> list[Check]:
    """``pre`` 一律保留；有 --only／--suite 時以它們為準（--only 優先於 profile）。"""
    if profile not in PROFILES:
        raise LoadConfigurationError(f"unknown profile: {profile}")
    for suite in suites:
        if suite not in SUITES:
            raise LoadConfigurationError(
                f"unknown suite: {suite} (choose from {', '.join(SUITES)})"
            )
    for flag, patterns in (("--only", only), ("--skip", skip)):
        for pattern in patterns:
            if not any(fnmatch.fnmatchcase(check.id, pattern) for check in checks):
                raise LoadConfigurationError(f"{flag} matches no check: {pattern}")
    if only or suites:
        chosen = [
            check
            for check in checks
            if check.suite != "pre"
            and (_matches(check.id, only) or check.suite in suites)
        ]
    else:
        chosen = [
            check
            for check in checks
            if check.suite != "pre" and profile in check.profiles
        ]
    pre = [check for check in checks if check.suite == "pre"]
    return [check for check in (*pre, *chosen) if not _matches(check.id, skip)]


def _line(result: CheckResult) -> str:
    return f"[{result.status}] {result.id} — {result.evidence}"


async def run_checks(
    checks: Sequence[Check],
    ctx: HealthContext,
    *,
    fail_fast: bool = False,
    dry_run: bool = False,
    out: Callable[[str], None] = emit,
) -> list[CheckResult]:
    """依序執行；前置（pre.*）有 FAIL 就不跑其餘檢查（它們的前提不成立）。"""
    results: list[CheckResult] = []
    stop_reason: str | None = None
    for check in checks:
        if stop_reason is not None:
            result = CheckResult(check.id, SKIP, stop_reason, skip_reason=stop_reason)
        elif check.needs_yes and not ctx.options.yes and not dry_run:
            reason = "需要 --yes 才會執行（重負載）"
            result = CheckResult(check.id, SKIP, reason, skip_reason=reason)
        else:
            result = await _run_one(check, ctx, dry_run=dry_run)
            if ctx.model_warnings:
                for warning in ctx.model_warnings:
                    if warning not in result.warnings:
                        result.warnings.append(warning)
                ctx.model_warnings.clear()
        out(_line(result))
        for warning in result.warnings:
            out(f"       ! {warning}")
        results.append(result)
        if result.status == FAIL and stop_reason is None:
            if check.suite == "pre":
                stop_reason = f"前置檢查失敗（{check.id}），其餘檢查不執行"
            elif fail_fast:
                stop_reason = "--fail-fast：前面已有檢查失敗"
    return results


async def _run_one(check: Check, ctx: HealthContext, *, dry_run: bool) -> CheckResult:
    started = time.perf_counter()
    if dry_run and check.suite != "pre":
        text = check.plan(ctx) if check.plan else check.cost
        return CheckResult(check.id, SKIP, f"dry-run：{text}", skip_reason="dry-run")
    try:
        outcome = await check.run(ctx)
    except asyncio.CancelledError:
        raise
    except (RemoteAPIError, httpx.HTTPError, LoadConfigurationError) as exc:
        outcome = failed(f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # 單一檢查出錯不拖垮整份報告
        outcome = failed(f"unexpected {type(exc).__name__}: {exc}")
    duration = round((time.perf_counter() - started) * 1000)
    return CheckResult(
        id=check.id,
        status=outcome.status,
        evidence=redact(outcome.evidence, ctx.secrets),
        duration_ms=duration,
        skip_reason=redact(outcome.evidence, ctx.secrets)
        if outcome.status == SKIP
        else None,
        details=json.loads(
            redact(json.dumps(outcome.details, default=str), ctx.secrets)
        ),
        warnings=[redact(w, ctx.secrets) for w in outcome.warnings],
    )


def exit_code(results: Sequence[CheckResult], *, strict: bool = False) -> int:
    """0 全 PASS（或只有 SKIP）、1 有 FAIL（--strict 時 SKIP 也算）。"""
    if any(r.status == FAIL for r in results):
        return 1
    if strict and any(r.status == SKIP for r in results):
        return 1
    return 0


def summary_line(results: Sequence[CheckResult]) -> str:
    count = {
        name: sum(r.status == name for r in results) for name in (PASS, FAIL, SKIP)
    }
    return f"Totals: PASS={count[PASS]} FAIL={count[FAIL]} SKIP={count[SKIP]}"


def build_report(
    results: Sequence[CheckResult],
    *,
    proxy_url: str,
    options: HealthOptions,
    selected: Sequence[str],
    started_at: datetime,
    completed_at: datetime,
    secrets: Iterable[str] = (),
    interrupted: bool = False,
) -> dict[str, Any]:
    """報告只含主機名稱與檢查結果；金鑰一律遮蔽。"""
    options_dict = {
        key: value
        for key, value in asdict(options).items()
        if key not in {"capacity", "seats"} or value
    }
    report = {
        "started_at": started_at.isoformat(),
        "completed_at": completed_at.isoformat(),
        "host": urlsplit(proxy_url).hostname,
        "profile": options.profile,
        "selected": list(selected),
        "options": options_dict,
        "interrupted": interrupted,
        "summary": {
            name: sum(r.status == name for r in results) for name in (PASS, FAIL, SKIP)
        },
        "results": [asdict(r) for r in results],
        "manual_items": list(MANUAL_ITEMS),
    }
    return json.loads(redact(json.dumps(report, default=str), secrets))


def write_report(path: Path, report: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    temp.replace(path)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)
