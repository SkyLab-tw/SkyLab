"""平台健康判定（``services/monitoring/health_policy``）的不變量。

這個模組全是純函式：任務／迴圈狀態、Gateway 與 LiteLLM 探測結果、整體狀態、
登入檢查、系統告警的開與收。
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from app.services.monitoring import health_policy as hp

COMPONENT_STATUSES = ["ok", "down", "disabled", "unknown", "attention", "pending"]
COMPONENT_NAMES = [
    "database", "redis", "worker", "pve", "pve:main", "pve:lab", "gateway",
    hp.AI_GATEWAY_COMPONENT, f"{hp.AI_MODEL_PREFIX}gpt", "ai_api", "influx",
]  # fmt: skip
TASK_STATUSES = ["ok", "warning", "failing", "stale", "pending"]
LOOP_STATUSES = ["ok", "stale", "pending"]
_RANK = {"ok": 0, "degraded": 1, "down": 2}

components = st.lists(
    st.fixed_dictionaries(
        {
            "name": st.sampled_from(COMPONENT_NAMES),
            "status": st.sampled_from(COMPONENT_STATUSES),
        },
        optional={
            "label": st.text(max_size=8),
            "detail": st.one_of(st.none(), st.text(max_size=8)),
            "alert_message": st.text(min_size=1, max_size=8),
        },
    ),
    max_size=8,
)
loops = st.lists(
    st.fixed_dictionaries(
        {
            "loop": st.sampled_from(["scheduler", "push", "wireguard"]),
            "status": st.sampled_from(LOOP_STATUSES),
        }
    ),
    max_size=4,
)
tasks = st.lists(
    st.fixed_dictionaries(
        {
            "loop": st.sampled_from(["scheduler", "push"]),
            "task": st.sampled_from(["auto_stop", "ttl", "idle", "mining", "alerts"]),
            "status": st.sampled_from(TASK_STATUSES),
            "consecutive_failures": st.integers(0, 9),
            "interval_seconds": st.one_of(st.none(), st.floats(0, 3600)),
        },
        optional={"last_error": st.text(max_size=8)},
    ),
    max_size=6,
)
intervals = st.one_of(st.none(), st.floats(0, 10_000, allow_nan=False))
times = st.floats(1.0, 2e9, allow_nan=False)


# ── 任務／迴圈狀態 ────────────────────────────────────────────────────────


@given(interval=intervals, bigger=st.floats(0, 10_000))
def test_stale_threshold_has_a_floor_and_never_shrinks(
    interval: float | None, bigger: float
) -> None:
    """停擺門檻至少 10 分鐘，間隔越長門檻越長（不會因為間隔變長反而變短）。"""
    threshold = hp.stale_after_seconds(interval)
    assert threshold >= hp.STALE_MIN_SECONDS
    assert threshold >= float(interval or 0) * hp.STALE_INTERVAL_MULTIPLIER
    longer = float(interval or 0) + bigger
    assert hp.stale_after_seconds(longer) >= threshold
    assert hp.stale_after_seconds(None) == hp.stale_after_seconds(0)


@given(
    last_run=st.one_of(st.none(), times),
    failures=st.one_of(st.none(), st.integers(0, 20)),
    interval=intervals,
    now=times,
)
def test_task_status_follows_its_documented_ladder(
    last_run: float | None, failures: int | None, interval: float | None, now: float
) -> None:
    """任務狀態：沒跑過 pending；連續失敗 ≥ 門檻 failing；太久沒跑 stale；偶發失敗 warning。"""
    entry = {"last_run_at": last_run, "consecutive_failures": failures}
    status = hp.task_status(entry, interval_seconds=interval, now=now)
    count = failures or 0
    too_old = last_run is not None and now - last_run > hp.stale_after_seconds(interval)
    if last_run is None:
        assert status == "pending"
    elif count >= hp.FAILING_THRESHOLD:
        assert status == "failing"
    elif too_old:
        assert status == "stale"
    elif count > 0:
        assert status == "warning"
    else:
        assert status == "ok"


@given(
    last_run=times,
    failures=st.integers(0, hp.FAILING_THRESHOLD - 1),
    interval=intervals,
    now=times,
    later=st.floats(0, 1e7),
)
def test_a_stale_task_stays_stale_as_time_passes(
    last_run: float, failures: int, interval: float | None, now: float, later: float
) -> None:
    """沒有新的執行紀錄時，已經判成停擺的任務不會因為時間再往後走而恢復。"""
    entry = {"last_run_at": last_run, "consecutive_failures": failures}
    if hp.task_status(entry, interval_seconds=interval, now=now) == "stale":
        assert hp.task_status(entry, interval_seconds=interval, now=now + later) == "stale"


@given(last_tick=st.one_of(st.none(), times), interval=intervals, now=times)
def test_loop_status_agrees_with_the_task_rule(
    last_tick: float | None, interval: float | None, now: float
) -> None:
    """迴圈的停擺判定與「從沒失敗過的任務」用同一套門檻。"""
    loop = hp.loop_status(
        {"leader_last_tick_at": last_tick, "interval_seconds": interval}, now=now
    )
    task = hp.task_status(
        {"last_run_at": last_tick, "consecutive_failures": 0},
        interval_seconds=interval,
        now=now,
    )
    assert loop == task
    assert loop in LOOP_STATUSES


# ── Gateway ───────────────────────────────────────────────────────────────

service_states = st.one_of(st.none(), st.sampled_from(["active", "inactive", "failed"]))
cert_offsets = st.lists(
    st.one_of(st.none(), st.floats(-400 * 86400, 400 * 86400, allow_nan=False)),
    max_size=5,
)
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _probe(
    nginx: str | None, wireguard: str | None, valid: bool | None, offsets: list
) -> dict:
    return {
        "nginx": nginx,
        "wireguard": wireguard,
        "config_valid": valid,
        "certificates": [
            {
                "name": f"cert{i}",
                "expires_at": None if off is None else NOW + timedelta(seconds=off),
            }
            for i, off in enumerate(offsets)
        ],
    }


def _days_left(probe: dict) -> list[float]:
    return [
        (cert["expires_at"] - NOW).total_seconds() / 86400
        for cert in probe["certificates"]
        if cert["expires_at"] is not None
    ]


@given(
    nginx=service_states,
    wireguard=service_states,
    valid=st.one_of(st.none(), st.booleans()),
    offsets=cert_offsets,
)
def test_gateway_status_classification(
    nginx: str | None, wireguard: str | None, valid: bool | None, offsets: list
) -> None:
    """服務停了或設定壞掉一律 down；否則只有憑證 14 天內到期才 attention。"""
    probe = _probe(nginx, wireguard, valid, offsets)
    status, detail, alert = hp.gateway_status(probe, now=NOW)
    broken = nginx != "active" or wireguard != "active" or valid is False
    expiring = any(d < hp.GATEWAY_CERT_WARN_DAYS for d in _days_left(probe))
    if broken:
        assert status == "down"
    elif expiring:
        assert status == "attention"
    else:
        assert (status, detail, alert) == ("ok", None, None)
    if status != "ok":
        assert detail and alert and detail in alert


@given(offsets=cert_offsets.filter(lambda offs: any(o is not None for o in offs)))
def test_certificate_countdown_never_says_zero_or_negative_days(offsets: list) -> None:
    """憑證倒數不會寫「剩 0 天」或負的天數；過期的寫「已過期」。

    Regression: ec9fdf70 剩不到一天時無條件捨去成 0，卡片上寫「剩 0 天到期」。
    """
    probe = _probe("active", "active", True, offsets)
    status, detail, _ = hp.gateway_status(probe, now=NOW)
    if status == "ok":
        return
    assert detail is not None
    for days in re.findall(r"剩 (-?\d+) 天", detail):
        assert 1 <= int(days) < hp.GATEWAY_CERT_WARN_DAYS
    assert ("已過期" in detail) == any(d < 0 for d in _days_left(probe))


# ── LiteLLM ───────────────────────────────────────────────────────────────

aliases = st.text(alphabet="abcxyz-", min_size=1, max_size=5)
counts = st.fixed_dictionaries(
    {
        "healthy": st.one_of(st.none(), st.integers(0, 4)),
        "unhealthy": st.one_of(st.none(), st.integers(0, 4)),
    }
)


@given(
    reachable=st.booleans(),
    db=st.one_of(st.none(), st.sampled_from(["connected", "disconnected"])),
    models=st.one_of(st.none(), st.lists(aliases, max_size=4)),
    deployments=st.one_of(st.none(), st.dictionaries(aliases, counts, max_size=4)),
)
def test_ai_components_cover_every_alias_once(
    reachable: bool, db: str | None, models: list | None, deployments: dict | None
) -> None:
    """連得到時：第一個是 gateway，之後每個公開模型或有部署的 alias 剛好一個，依名稱排序。"""
    result = hp.ai_components(
        {"reachable": reachable, "db": db, "models": models, "deployments": deployments}
    )
    if not reachable:
        assert [c["status"] for c in result] == ["down"]
        assert result[0]["name"] == hp.AI_GATEWAY_COMPONENT
        return
    assert result[0]["name"] == hp.AI_GATEWAY_COMPONENT
    # DB 連上但 models／deployments 為 None 是查詢失敗，不是真的沒有模型：
    # gateway 標 attention，不能和查詢成功時的 ok 混為一談。
    if db != "connected":
        expected_gateway = "down"
    elif models is None or deployments is None:
        expected_gateway = "attention"
    else:
        expected_gateway = "ok"
    assert result[0]["status"] == expected_gateway
    expected = sorted(set(models or []) | set(deployments or {}))
    names = [c["name"] for c in result[1:]]
    assert names == [f"{hp.AI_MODEL_PREFIX}{alias}" for alias in expected]
    for alias, component in zip(expected, result[1:], strict=True):
        c = (deployments or {}).get(alias) or {}
        healthy, unhealthy = c.get("healthy") or 0, c.get("unhealthy") or 0
        if healthy + unhealthy == 0:
            assert component["status"] == "pending"
        elif unhealthy == 0:
            assert component["status"] == "ok"
        elif healthy == 0:
            assert component["status"] == "down"
        else:
            assert component["status"] == "attention"
        # 有問題的模型一定帶告警文字；正常與等待中的不帶
        assert ("alert_message" in component) == (
            component["status"] in ("down", "attention")
        )


# ── 整體狀態 ──────────────────────────────────────────────────────────────


@given(cs=components, ls=loops, ts=tasks, data=st.data())
def test_overall_status_ignores_order(
    cs: list, ls: list, ts: list, data: st.DataObject
) -> None:
    """整體狀態只看有哪些東西，不看排列順序。"""
    before = hp.overall_status(cs, ls, ts)
    after = hp.overall_status(
        data.draw(st.permutations(cs)),
        data.draw(st.permutations(ls)),
        data.draw(st.permutations(ts)),
    )
    assert before == after


@given(cs=components, ls=loops, ts=tasks, more_c=components, more_l=loops, more_t=tasks)
def test_more_problems_never_improve_the_overall_status(
    cs: list, ls: list, ts: list, more_c: list, more_l: list, more_t: list
) -> None:
    """多看到幾個元件／迴圈／任務，整體狀態只會不變或變差，不會變好。"""
    base = hp.overall_status(cs, ls, ts)
    more = hp.overall_status(cs + more_c, ls + more_l, ts + more_t)
    assert _RANK[more] >= _RANK[base]


@given(cs=components, ls=loops, ts=tasks)
def test_overall_status_definition(cs: list, ls: list, ts: list) -> None:
    """DB 或 Redis 掛掉才是 down；pending、disabled、偶發失敗（warning）不拉低整體。"""
    status = hp.overall_status(cs, ls, ts)
    critical_down = any(
        c["status"] == "down" and c["name"] in hp.CRITICAL_COMPONENTS for c in cs
    )
    bad = (
        any(c["status"] in ("down", "unknown", "attention") for c in cs)
        or any(loop["status"] == "stale" for loop in ls)
        or any(t["status"] in ("failing", "stale") for t in ts)
    )
    assert status == ("down" if critical_down else "degraded" if bad else "ok")


# ── 登入檢查 ──────────────────────────────────────────────────────────────


@given(cs=components, data=st.data())
def test_preflight_has_fixed_items_and_ignores_order(
    cs: list, data: st.DataObject
) -> None:
    """登入檢查永遠是固定的六項、固定順序；結果與元件排列順序無關。"""
    checks = hp.preflight_checks(cs)
    assert [c["key"] for c in checks] == list(hp.PREFLIGHT_CHECKS)
    assert {c["status"] for c in checks} <= {"ok", "fail", "skipped"}
    shuffled = hp.preflight_checks(data.draw(st.permutations(cs)))
    assert [c["status"] for c in shuffled] == [c["status"] for c in checks]


@given(cs=components, status=st.sampled_from(COMPONENT_STATUSES))
def test_a_single_ai_model_never_blocks_login(cs: list, status: str) -> None:
    """個別 AI 模型的狀態不影響任何一項登入檢查。"""
    base = [c["status"] for c in hp.preflight_checks(cs)]
    extra = cs + [{"name": f"{hp.AI_MODEL_PREFIX}m", "status": status}]
    assert [c["status"] for c in hp.preflight_checks(extra)] == base


@given(cs=components, status=st.sampled_from(["down", "unknown", "pending"]))
def test_one_bad_pve_connection_fails_the_pve_check(cs: list, status: str) -> None:
    """多個 PVE 連線中只要一個不正常（含查不到），PVE 這一項就算失敗。"""
    checks = hp.preflight_checks(cs + [{"name": "pve:extra", "status": status}])
    assert next(c for c in checks if c["key"] == "pve")["status"] == "fail"


# ── 系統告警 ──────────────────────────────────────────────────────────────


@given(cs=components, ls=loops, ts=tasks)
def test_findings_cover_exactly_the_problems(cs: list, ls: list, ts: list) -> None:
    """每個有問題的任務、停擺的迴圈、down／attention 的非 DB 元件各一筆告警，不多不少。

    unknown／pending 的元件、迴圈與任務各產生一筆 undetermined 標記
    （不開告警，只防止把已開的告警誤判為已恢復）。
    """
    findings = hp.build_findings(cs, ls, ts)
    alertable = [f for f in findings if not f.undetermined]
    expected = (
        sum(t["status"] in ("failing", "stale") for t in ts)
        + sum(loop["status"] == "stale" for loop in ls)
        + sum(
            c["status"] in ("down", "attention") and c["name"] != "database" for c in cs
        )
    )
    assert len(alertable) == expected
    assert len([f for f in findings if f.undetermined]) == (
        sum(t["status"] == "pending" for t in ts)
        + sum(loop["status"] == "pending" for loop in ls)
        + sum(
            c["status"] in ("unknown", "pending") and c["name"] != "database"
            for c in cs
        )
    )
    assert "component:database" not in {f.target for f in findings}
    for finding in findings:
        assert finding.message
        # 停擺任務的分鐘數至少是門檻的 10 分鐘，不會寫成「0 分鐘」
        for minutes in re.findall(r"已超過 (\d+) 分鐘", finding.message):
            assert int(minutes) >= hp.STALE_MIN_SECONDS // 60


targets = st.sampled_from([f"task:t{i}" for i in range(6)] + ["component:redis"])


def _finding(target: str) -> hp.SystemFinding:
    return hp.SystemFinding(target=target, value=0.0, threshold=1.0, message=target)


@given(
    finding_targets=st.lists(targets, max_size=6),
    seen_extra=st.lists(targets, max_size=4),
    open_targets=st.lists(targets, max_size=6),
    last_created=st.dictionaries(targets, st.floats(0, 2000)),
    cooldown=st.floats(0, 1000),
    now=st.floats(0, 3000),
    pass_current=st.booleans(),
)
def test_alert_decision_invariants(
    finding_targets: list[str],
    seen_extra: list[str],
    open_targets: list[str],
    last_created: dict[str, float],
    cooldown: float,
    now: float,
    pass_current: bool,
) -> None:
    """新開的不是已開的；收掉的都是已開的且這輪沒看到；冷卻期內不重開。

    Regression: 3c4c25ac 收告警原本只看「已確認」的問題，行程重啟後確認計數
    歸零的第一輪，仍在發生的告警全部被當成已恢復而收掉；現在以這一輪實際看到
    的目標（``current_targets``）為準。
    """
    findings = [_finding(t) for t in finding_targets]
    current = set(finding_targets) | set(seen_extra) if pass_current else None
    decision = hp.evaluate_system_alerts(
        findings,
        open_targets=open_targets,
        last_created=last_created,
        cooldown_seconds=cooldown,
        now=now,
        current_targets=current,
    )
    new_targets = [f.target for f in decision.new_findings]
    open_set = set(open_targets)
    still_present = set(finding_targets) if current is None else current
    assert not set(new_targets) & open_set
    assert len(new_targets) == len(set(new_targets))
    assert set(new_targets) <= set(finding_targets)
    assert set(decision.resolved_targets) <= open_set
    assert decision.resolved_targets == sorted(set(decision.resolved_targets))
    assert not set(decision.resolved_targets) & still_present
    # 已開、而且這一輪實際看得到的告警絕不收掉（即使沒有被確認成 finding）
    assert set(decision.resolved_targets) == open_set - still_present
    for target in new_targets:
        last = last_created.get(target)
        assert last is None or now - last >= cooldown


@given(
    finding_targets=st.lists(targets, max_size=6),
    open_targets=st.lists(targets, max_size=6),
    now=st.floats(0, 3000),
)
def test_applying_a_decision_reaches_a_fixed_point(
    finding_targets: list[str], open_targets: list[str], now: float
) -> None:
    """照決定開好、收好之後，同一份問題清單再判一次不會再開或再收任何告警。"""
    findings = [_finding(t) for t in finding_targets]
    first = hp.evaluate_system_alerts(
        findings, open_targets=open_targets, last_created={}, cooldown_seconds=0, now=now
    )
    opened = (set(open_targets) | {f.target for f in first.new_findings}) - set(
        first.resolved_targets
    )
    second = hp.evaluate_system_alerts(
        findings, open_targets=opened, last_created={}, cooldown_seconds=0, now=now
    )
    assert second.new_findings == []
    assert second.resolved_targets == []
