"""前置檢查：金鑰、模型清單、帳號狀態與點數視窗。所有 profile 必跑。"""

from __future__ import annotations

from .checks import (
    Check,
    HealthContext,
    Outcome,
    WindowNotClean,
    failed,
    passed,
)
from .http import _fetch_models
from .probe import read_status

# 測試帳號在後台的預設額度：學生 20 點、導師 50 點、同時 3（quota_policy.DEFAULT_AI_QUOTA_CONFIG）
EXPECTED_POINTS = (20, 50)
EXPECTED_IN_PROGRESS = 3


async def check_models(ctx: HealthContext) -> Outcome:
    catalogues: dict[int, tuple[str, ...]] = {}
    for credential in ctx.credentials:
        catalogues[credential.index] = await _fetch_models(
            ctx.client, ctx.proxy_url, credential
        )
    first_index, first = next(iter(catalogues.items()))
    for index, models in catalogues.items():
        if set(models) != set(first):
            return failed(
                f"key {index:02d} 的模型清單與 key {first_index:02d} 不同",
                keys=len(catalogues),
            )
    ctx.models = first
    return passed(
        f"{len(catalogues)} 把金鑰，{len(first)} 個模型一致", models=list(first)
    )


async def check_status(ctx: HealthContext) -> Outcome:
    statuses = await ctx.refresh_statuses()
    warnings: list[str] = []
    for index, status in statuses.items():
        label = f"key {index:02d}"
        if status.disabled or status.error:
            return failed(
                f"{label}: 額度功能不可用（disabled={status.disabled}，error={status.error}）"
            )
        if status.is_admin and not ctx.options.allow_admin:
            return failed(
                f"{label} 是管理員帳號；管理員不受額度限制（要測排隊請加 --allow-admin）"
            )
        if status.in_progress != 0:
            return failed(f"{label} 已有 {status.in_progress} 個請求進行中")
        if not status.is_admin:
            if status.source != "role_default":
                warnings.append(
                    f"{label}: 點數來源是 {status.source}（預期 role_default）"
                )
            if status.limit_per_minute not in EXPECTED_POINTS:
                warnings.append(
                    f"{label}: 每分鐘 {status.limit_per_minute} 點（預設為 20／50）"
                )
            if status.max_in_progress != EXPECTED_IN_PROGRESS:
                warnings.append(f"{label}: 同時數 {status.max_in_progress}（預設為 3）")
    admins = sum(s.is_admin for s in statuses.values())
    outcome = passed(
        f"{len(statuses)} 把金鑰狀態正常，同時數皆為 0"
        + (f"（含 {admins} 把管理員）" if admins else ""),
        keys=len(statuses),
        admins=admins,
    )
    outcome.warnings = warnings
    return outcome


async def check_window(ctx: HealthContext) -> Outcome:
    if ctx.options.dry_run:
        statuses = {
            c.index: await read_status(ctx.client, ctx.proxy_url, c)
            for c in ctx.credentials
        }
        dirty = [i for i, s in statuses.items() if not s.is_clean()]
        return passed(
            "dry-run：不等待；"
            + (
                f"key {', '.join(f'{i:02d}' for i in dirty)} 目前有已用點數"
                if dirty
                else "點數視窗皆乾淨"
            )
        )
    started = ctx.clock()
    try:
        await ctx.wait_all_clean()
    except WindowNotClean as exc:
        return failed(f"{exc}（上一輪測試的殘留？）")
    waited = ctx.clock() - started
    return passed(
        f"每個帳號的點數視窗乾淨（等待 {waited:.0f} 秒）", waited_seconds=round(waited)
    )


CHECKS = (
    Check("pre.models", "pre", check_models, "每把 key 的 /models 一致且非空", "0"),
    Check(
        "pre.status",
        "pre",
        check_status,
        "每把 key 的 status 結構正確、同時數為 0",
        "0",
    ),
    Check(
        "pre.window",
        "pre",
        check_window,
        "每個帳號的點數視窗是乾淨的（必要時等 ≤ 65 秒）",
        "0",
    ),
)
