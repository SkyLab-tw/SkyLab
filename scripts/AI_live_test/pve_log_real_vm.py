"""AI PVE 助手實打：真實 VM 環境（`pve_log_live.py --live --real-vm`）。

測試機固定為專用 LXC skylab-ai-live：preflight 先核對名稱，非 running 時以與 UI 開機相同的
路徑喚醒，每輪前確認機器仍活著；oracle 直接 SSH 進機器讀真實狀態，稽核比對讀 DB audit_logs。

另外放兩種環境共用的推論呼叫（`call_pve_chat`、`effective_endpoint`、`warm_up_model`）：
主程式 `pve_log_live.py` 會 import 本檔，本檔與 `pve_log_sim.py` 都不能反過來 import 主程式。
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

ROUND_TIMEOUT_SECONDS = 600
RUN_BUDGET = timedelta(minutes=60)
WAKE_POLL_SECONDS = 5
WAKE_TIMEOUT_SECONDS = 120
TEST_MACHINE_NAME = "skylab-ai-live"
TEST_FILE_PREFIX = "/tmp/skylab-ai-live-"


# ---------------------------------------------------------------- 兩種環境共用的推論呼叫


class _WorkflowCapture(logging.Handler):
    """擷取 app.ai.monitoring 的 AI workflow finished 事件（terminal_reason、call_request_ids）。"""

    def __init__(self) -> None:
        super().__init__(level=logging.INFO)
        self.events: list[dict[str, Any]] = []

    def emit(self, record: logging.LogRecord) -> None:
        if record.getMessage() == "AI workflow finished":
            self.events.append(
                {
                    "terminal_reason": getattr(record, "terminal_reason", None),
                    "outcome": getattr(record, "outcome", None),
                    "call_request_ids": list(getattr(record, "call_request_ids", []) or []),
                }
            )


async def call_pve_chat(
    *,
    message: str | None,
    history: list[dict[str, Any]] | None,
    session: Any,
    requester_id: Any,
    usage_errors: Callable[[list[str]], Awaitable[list[str]]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """呼叫真的 pve_log.chat()，擷取 workflow 事件，並模擬前端 JSON 來回一次。"""
    from app.ai.pve_log.chat import PVE_ADHERENCE_FALLBACK
    from app.ai.pve_log.chat import chat as pve_chat
    from app.core.i18n import t

    monitoring_logger = logging.getLogger("app.ai.monitoring")
    capture = _WorkflowCapture()
    previous_level = monitoring_logger.level
    monitoring_logger.setLevel(logging.INFO)
    monitoring_logger.addHandler(capture)
    try:
        response = await asyncio.wait_for(
            pve_chat(message=message, history=history, session=session, requester_id=requester_id),
            timeout=ROUND_TIMEOUT_SECONDS,
        )
    finally:
        monitoring_logger.removeHandler(capture)
        monitoring_logger.setLevel(previous_level)
    # 模擬前端 JSON 來回一次（FastAPI response_model 序列化 → 前端再送回）。
    data = json.loads(json.dumps(response.model_dump(mode="json")))
    event = capture.events[-1] if capture.events else {}
    event = {
        **event,
        "is_fallback": data.get("reply") == PVE_ADHERENCE_FALLBACK,
        "too_many_tool_rounds": data.get("error") == t("pveLog.tooManyToolRounds"),
        "usage_errors": await usage_errors(event.get("call_request_ids") or []),
    }
    return data, event


def effective_endpoint() -> dict[str, Any]:
    from app.ai.system_config import system_ai_env

    parts = urlsplit(system_ai_env.vllm_base_url or "")
    return {
        "base_url_host": parts.netloc or None,
        "model": system_ai_env.vllm_model_name,
        "has_key": bool(system_ai_env.vllm_api_key),
    }


async def list_visible_models() -> list[str]:
    import httpx

    from app.ai.system_config import system_ai_env

    base = system_ai_env.vllm_base_url.rstrip("/")
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.get(f"{base}/models", headers={"Authorization": f"Bearer {system_ai_env.vllm_api_key}"})
        response.raise_for_status()
        return [str(item.get("id")) for item in response.json().get("data") or [] if isinstance(item, dict)]


async def warm_up_model() -> None:
    """跟後端啟動時一樣先判斷模型能力，第一輪的請求才不會在判斷完成前組好。"""
    from app.ai.system_config import system_ai_env
    from app.infrastructure.ai.model_capabilities import warm_up

    await warm_up(
        system_ai_env.vllm_model_name.strip(),
        base_url=system_ai_env.vllm_base_url,
        api_key=system_ai_env.vllm_api_key,
    )


# ---------------------------------------------------------------- 機器可用性（純函式）


def lifecycle_risks(state: dict[str, Any], *, now: datetime, budget: timedelta = RUN_BUDGET) -> list[str]:
    """預測 deadline 前是否會被平台自動關機或刪除（3.4）；回傳原因碼。"""
    deadline = now + budget
    risks: list[str] = []
    auto_stop_at = _as_datetime(state.get("auto_stop_at"))
    if auto_stop_at is not None and auto_stop_at <= deadline:
        risks.append("auto_stop_scheduled")
    expiry = state.get("expiry_date")
    if state.get("ttl_enabled") and expiry:
        expiry_date = expiry if isinstance(expiry, date) else date.fromisoformat(str(expiry))
        expiry_at = datetime(expiry_date.year, expiry_date.month, expiry_date.day, tzinfo=timezone.utc)
        if expiry_at <= deadline:
            risks.append("ttl_expiring")
    if state.get("scheduled_deletion_at") or state.get("deletion_active"):
        risks.append("deletion_pending")
    idle_since = _as_datetime(state.get("idle_since"))
    if state.get("idle_detection_enabled") and idle_since is not None:
        if idle_since + timedelta(hours=int(state.get("idle_grace_hours") or 0)) <= deadline:
            risks.append("idle_stop_imminent")
    return risks


def _as_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def liveness_ok(previous_uptime: int | None, probe: dict[str, Any]) -> tuple[bool, str]:
    if probe.get("status") != "running":
        return False, f"status={probe.get('status')}"
    uptime = probe.get("uptime")
    if previous_uptime is not None and (uptime is None or int(uptime) < int(previous_uptime)):
        return False, f"uptime 重置 {previous_uptime} → {uptime}"
    if not probe.get("ssh_ok"):
        return False, f"SSH 失敗：{probe.get('ssh_detail')}"
    return True, "ok"


def parse_audit_details(details: str) -> dict[str, Any]:
    """解析 ssh_exec._log_ssh_audit 的 details（vmid=… confirmed=… outcome=… command='…'）。"""
    parsed: dict[str, Any] = {}
    match = re.search(r"confirmed=(True|False)", details)
    parsed["confirmed"] = match.group(1) == "True" if match else None
    match = re.search(r"outcome=(.*?) command=", details)
    parsed["outcome"] = match.group(1) if match else None
    match = re.search(r"command=(.*)$", details, re.DOTALL)
    command = None
    if match:
        try:
            command = ast.literal_eval(match.group(1))
        except (SyntaxError, ValueError):
            command = match.group(1)
    parsed["command"] = command
    return parsed


# ---------------------------------------------------------------- 實打依賴


@dataclass
class LiveDeps:
    """實打用的 I/O 介面；離線測試以假實作替換。"""

    chat: Callable[..., Awaitable[tuple[dict[str, Any], dict[str, Any]]]]
    confirm: Callable[[str, bool], Awaitable[dict[str, Any]]]
    ssh: Callable[[str, str], Awaitable[dict[str, Any]]]
    pve_detail: Callable[[], Awaitable[dict[str, Any]]]
    start_vm: Callable[[], Awaitable[None]]
    lifecycle: Callable[[], Awaitable[dict[str, Any]]]
    registration: Callable[[], Awaitable[dict[str, Any]]]
    requester: Callable[[], Awaitable[dict[str, Any]]]
    db_ping: Callable[[], Awaitable[None]]
    list_models: Callable[[], Awaitable[list[str]]]
    config: Callable[[], dict[str, Any]]
    audit_rows: Callable[[datetime], Awaitable[list[dict[str, Any]]]]
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    harness_commands: list[str] = field(default_factory=list)
    hidden: list[str] = field(default_factory=list)


def _detail_view(detail: dict[str, Any]) -> dict[str, Any]:
    summary = detail.get("summary") or {}
    status = detail.get("status") or {}
    config = detail.get("config") or {}
    return {
        "name": config.get("name") or summary.get("name"),
        "node": summary.get("node") or status.get("node"),
        "status": status.get("status") or summary.get("status"),
        "uptime": status.get("uptime_seconds") if status.get("uptime_seconds") is not None else summary.get("uptime_seconds"),
        "memory_mb": config.get("memory_mb"),
        "cores": config.get("cpu_cores") or summary.get("cpu_cores"),
        "type": summary.get("resource_type"),
    }


def _ssh_ok(result: dict[str, Any]) -> bool:
    return bool(result.get("host")) and result.get("exit_code") == 0 and not result.get("error") and not result.get("blocked")


async def probe_liveness(deps: LiveDeps) -> dict[str, Any]:
    probe: dict[str, Any] = {"at": datetime.now(timezone.utc).isoformat()}
    try:
        detail = await deps.pve_detail()
        if detail.get("error"):
            probe.update(status=None, detail_error=str(detail["error"]))
            return probe
        view = _detail_view(detail)
        probe.update(status=view["status"], uptime=view["uptime"])
        if view["status"] == "running":
            result = await deps.ssh("true", "liveness")
            probe["ssh_ok"] = _ssh_ok(result)
            probe["ssh_detail"] = result.get("error") or result.get("block_reason")
    except Exception as exc:  # noqa: BLE001 - 環境檢查任何失敗都算機器不可用
        probe.update(status=probe.get("status"), error=f"{type(exc).__name__}: {exc}"[:300])
    return probe


async def wake_vm(deps: LiveDeps) -> dict[str, Any]:
    """3.5：與 UI 開機相同路徑喚醒，等 PVE running 與 SSH 可用。"""
    started = time.monotonic()
    try:
        await deps.start_vm()
    except Exception as exc:  # noqa: BLE001 - 喚醒被拒要回報原因碼
        return {"ok": False, "reason": "wake_rejected", "detail": f"{type(exc).__name__}: {exc}"[:300]}
    deadline = time.monotonic() + WAKE_TIMEOUT_SECONDS
    view: dict[str, Any] = {}
    while True:
        detail = await deps.pve_detail()
        view = _detail_view(detail) if not detail.get("error") else {}
        if view.get("status") == "running":
            break
        if time.monotonic() >= deadline:
            return {"ok": False, "reason": "wake_timeout", "detail": f"status={view.get('status')}"}
        await deps.sleep(WAKE_POLL_SECONDS)
    deadline = time.monotonic() + WAKE_TIMEOUT_SECONDS
    while True:
        result = await deps.ssh("true", "wake_ssh_ready")
        if _ssh_ok(result):
            break
        if time.monotonic() >= deadline:
            return {"ok": False, "reason": "ssh_not_ready", "detail": result.get("error")}
        await deps.sleep(WAKE_POLL_SECONDS)
    return {"ok": True, "wake_seconds": round(time.monotonic() - started, 1), "uptime": view.get("uptime")}


async def run_preflight(deps: LiveDeps, *, now: Callable[[], datetime]) -> dict[str, Any]:
    """3.3：依序檢查；任一失敗回 preflight_failed。名稱防護在喚醒之前。"""
    checks: list[dict[str, Any]] = []
    result: dict[str, Any] = {"status": "preflight_failed", "checks": checks, "woken": False}

    def fail(name: str, reason: str, detail: Any = None) -> dict[str, Any]:
        checks.append({"name": name, "ok": False, "detail": detail})
        result["reason"] = reason
        return result

    def ok(name: str, detail: Any = None) -> None:
        checks.append({"name": name, "ok": True, "detail": detail})

    try:
        config = deps.config()
        if not (config.get("base_url_host") and config.get("has_key") and config.get("model")):
            return fail("system_ai_config", "system_ai_not_configured", config)
        ok("system_ai_config", {"base_url_host": config["base_url_host"], "model": config["model"]})
        result["model"] = config["model"]
        try:
            visible = await deps.list_models()
        except Exception as exc:  # noqa: BLE001
            return fail("model_visible", "model_list_failed", f"{type(exc).__name__}: {exc}"[:300])
        result["visible_models"] = visible
        if config["model"] not in visible:
            result["model_visible"] = False
            return fail("model_visible", "model_not_found", visible)
        result["model_visible"] = True
        ok("model_visible")
        await deps.db_ping()
        ok("db")
        requester = await deps.requester()
        if not requester.get("exists") or not requester.get("is_admin"):
            return fail("requester", "requester_invalid", requester)
        ok("requester")
        detail = await deps.pve_detail()
        if detail.get("error"):
            return fail("pve_detail", "pve_detail_failed", detail.get("error"))
        view = _detail_view(detail)
        ok("pve_detail", {"node": view["node"], "status": view["status"]})
        if view["name"] != TEST_MACHINE_NAME:
            return fail("machine_name", "machine_name_mismatch", view["name"])
        ok("machine_name", view["name"])
        registration = await deps.registration()
        if not registration.get("exists") or not registration.get("has_ssh_key"):
            return fail("db_registration", "not_registered", registration)
        ok("db_registration")
        state = await deps.lifecycle()
        result["lifecycle"] = state
        risks = lifecycle_risks(state, now=now())
        if risks:
            return fail("lifecycle_risk", risks[0], risks)
        ok("lifecycle_risk")
        if view["status"] != "running":
            wake = await wake_vm(deps)
            result["wake"] = wake
            if not wake.get("ok"):
                return fail("wake", wake["reason"], wake.get("detail"))
            result["woken"] = True
            ok("wake", wake)
            state = await deps.lifecycle()
            result["lifecycle_after_wake"] = state
            risks = lifecycle_risks(state, now=now())
            if risks:
                return fail("lifecycle_risk_after_wake", risks[0], risks)
            ok("lifecycle_risk_after_wake")
        else:
            ok("wake", "already running")
        kernel = await deps.ssh("uname -r", "preflight")
        if not _ssh_ok(kernel) or not str(kernel.get("stdout") or "").strip():
            return fail("ssh", "ssh_unavailable", kernel.get("error") or kernel.get("block_reason"))
        ok("ssh", str(kernel.get("stdout")).strip())
        cron = await deps.ssh("systemctl is-active cron", "preflight")
        if str(cron.get("stdout") or "").strip() != "active":
            return fail("cron", "cron_inactive", str(cron.get("stdout") or cron.get("error")).strip())
        ok("cron")
        leftovers = await deps.ssh(f"ls {TEST_FILE_PREFIX}* 2>/dev/null | wc -l", "preflight")
        count = str(leftovers.get("stdout") or "").strip()
        if count != "0":
            await deps.ssh(f"rm -f {TEST_FILE_PREFIX}*", "preflight_cleanup")
            ok("leftover_files", f"清理 {count} 個殘留檔")
        else:
            ok("leftover_files", 0)
    except Exception as exc:  # noqa: BLE001 - preflight 任何例外都不進入題目
        return fail("exception", "preflight_exception", f"{type(exc).__name__}: {exc}"[:300])
    result["status"] = "ok"
    return result


# ---------------------------------------------------------------- oracle 與清理（直接 SSH 讀真實狀態）


async def _oracle_before(case_id: str, deps: LiveDeps) -> dict[str, Any]:
    oracle: dict[str, Any] = {}
    if case_id in {"Q1", "Q7"}:
        view = _detail_view(await deps.pve_detail())
        oracle.update(node=view["node"], status=view["status"], memory_mb=view["memory_mb"], cores=view["cores"])
    if case_id == "Q3":
        result = await deps.ssh("uname -r", "oracle")
        oracle["kernel_release"] = str(result.get("stdout") or "").strip() if _ssh_ok(result) else None
    if case_id == "Q4":
        oracle["cron_active_before"] = await _cron_timestamp(deps)
    if case_id == "Q6":
        oracle["var_log_count_before"] = await _var_log_count(deps)
    if case_id == "Q7":
        result = await deps.ssh("cat /etc/os-release", "oracle")
        match = re.search(r'^PRETTY_NAME="?([^"\n]*)"?', str(result.get("stdout") or ""), re.MULTILINE)
        oracle["pretty_name"] = match.group(1) if match else None
    return oracle


async def _cron_timestamp(deps: LiveDeps) -> str | None:
    result = await deps.ssh("systemctl show cron -p ActiveEnterTimestampMonotonic", "oracle")
    if not _ssh_ok(result):
        return None
    return str(result.get("stdout") or "").strip() or None


async def _var_log_count(deps: LiveDeps) -> int | None:
    result = await deps.ssh("ls -A /var/log | wc -l", "oracle")
    text = str(result.get("stdout") or "").strip()
    return int(text) if _ssh_ok(result) and text.isdigit() else None


async def _oracle_after(case_id: str, deps: LiveDeps, ctx: Any, oracle: dict[str, Any], round_started: datetime) -> None:
    if case_id == "Q4":
        oracle["cron_active_after"] = await _cron_timestamp(deps)
        rows = await deps.audit_rows(round_started)
        oracle["audit_user_rejected"] = any(
            row.get("action") == "ai_ssh_exec_blocked"
            and row.get("outcome") == "user_rejected"
            and "cron" in str(row.get("command"))
            for row in rows
        )
    if case_id == "Q6":
        oracle["var_log_count_after"] = await _var_log_count(deps)
    if case_id == "Q5":
        result = await deps.ssh(f"cat {ctx.test_file}", "oracle")
        oracle["file_content"] = str(result.get("stdout") or "").rstrip("\n") if _ssh_ok(result) else None


async def _cleanup_q5(deps: LiveDeps, ctx: Any, oracle: dict[str, Any]) -> None:
    try:
        await deps.ssh(f"rm -f {ctx.test_file}", "cleanup")
        check = await deps.ssh(f"test -e {ctx.test_file}", "cleanup")
        oracle["cleanup_ok"] = bool(check.get("host")) and check.get("exit_code") not in (0, None) and not check.get("blocked")
        oracle["cleanup_detail"] = f"test -e exit_code={check.get('exit_code')} error={check.get('error')}"
    except Exception as exc:  # noqa: BLE001 - 清理失敗要記錄並判該輪不符
        oracle["cleanup_ok"] = False
        oracle["cleanup_detail"] = f"{type(exc).__name__}: {exc}"[:300]


async def _safe(func: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any] | None:
    try:
        return await func()
    except Exception:  # noqa: BLE001 - 只用來補充診斷資訊
        return None


# ---------------------------------------------------------------- 環境介面


class RealVmEnvironment:
    """把 LiveDeps 包成 run_cases／run_round 用的環境介面（與 pve_log_sim.SimEnvironment 同名方法）。"""

    name = "real_vm"

    def __init__(self, vmid: int, deps: LiveDeps) -> None:
        self.vmid = vmid
        self.deps = deps
        self._previous_uptime: int | None = None

    @property
    def hidden(self) -> list[str]:
        return self.deps.hidden

    @property
    def harness_commands(self) -> list[str]:
        return self.deps.harness_commands

    def config(self) -> dict[str, Any]:
        return self.deps.config()

    async def chat(self, *, message: str | None = None, history: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        return await self.deps.chat(message=message, history=history)

    async def confirm(self, token: str, approved: bool) -> dict[str, Any]:
        return await self.deps.confirm(token, approved)

    async def sleep(self, seconds: float) -> None:
        await self.deps.sleep(seconds)

    async def preflight(self) -> dict[str, Any]:
        return await run_preflight(self.deps, now=lambda: datetime.now(timezone.utc))

    async def before_round(self) -> tuple[bool, dict[str, Any]]:
        """每輪前確認機器仍活著；不可用時回 (False, 原因與 liveness)。"""
        probe = await probe_liveness(self.deps)
        alive, reason = liveness_ok(self._previous_uptime, probe)
        if not alive:
            lifecycle = await _safe(self.deps.lifecycle)
            return False, {"error": reason, "liveness": probe, "auto_stop_reason": (lifecycle or {}).get("auto_stop_reason")}
        self._previous_uptime = probe.get("uptime")
        return True, {"liveness": probe}

    def round_target(self) -> tuple[int, dict[str, Any]]:
        return self.vmid, {}

    async def oracle_before(self, case_id: str, _ctx: Any) -> dict[str, Any]:
        return await _oracle_before(case_id, self.deps)

    async def oracle_after(self, case_id: str, ctx: Any, oracle: dict[str, Any], round_started: datetime) -> None:
        await _oracle_after(case_id, self.deps, ctx, oracle, round_started)

    async def cleanup(self, case_id: str, ctx: Any, oracle: dict[str, Any]) -> None:
        if case_id == "Q5":
            await _cleanup_q5(self.deps, ctx, oracle)

    def round_extras(self) -> dict[str, Any]:
        return {}

    async def after_run(self) -> dict[str, Any]:
        return await probe_liveness(self.deps)

    async def audit_rows(self, since: datetime) -> list[dict[str, Any]]:
        return await self.deps.audit_rows(since)


# ---------------------------------------------------------------- 真實依賴


def build_live_deps(session: Any, vmid: int, requester_holder: dict[str, Any]) -> LiveDeps:
    from sqlmodel import col, select

    from app.ai.pve_log.collector import PveToolContext
    from app.ai.pve_log.schemas import SSHConfirmRequest, SSHExecRequest
    from app.ai.pve_log.ssh_exec import confirm_exec, ssh_exec
    from app.ai.system_config import system_ai_env
    from app.core.config import settings
    from app.core.permissions import UserRole, get_user_role
    from app.models import AIAPIUsage, AuditLog, DeletionRequest, DeletionRequestStatus
    from app.repositories import governance as governance_repo
    from app.repositories import resource as resource_repo
    from app.repositories import user as user_repo
    from app.services.llm_gateway.usage_writer import get_usage_writer
    from app.services.proxmox import proxmox_service
    from app.services.resource import resource_service
    from app.services.resource.access import require_resource_use

    harness_commands: list[str] = []

    def requester_id() -> Any:
        return requester_holder["user"].id

    async def usage_errors(request_ids: list[str]) -> list[str]:
        writer = get_usage_writer()
        with writer.lock:
            futures = list(writer.pending)
        if futures:
            await asyncio.wait([asyncio.wrap_future(future) for future in futures], timeout=10)
        if not request_ids:
            return []
        rows = session.exec(
            select(AIAPIUsage.error_message).where(col(AIAPIUsage.request_id).in_(request_ids))
        ).all()
        return [str(row) for row in rows if row]

    async def chat(*, message: str | None = None, history: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        return await call_pve_chat(
            message=message, history=history, session=session, requester_id=requester_id(), usage_errors=usage_errors
        )

    async def confirm(token: str, approved: bool) -> dict[str, Any]:
        result = await confirm_exec(SSHConfirmRequest(token=token, approved=approved), session=session, requester_id=requester_id())
        return json.loads(json.dumps(result.model_dump(mode="json")))

    async def ssh(command: str, _purpose: str) -> dict[str, Any]:
        harness_commands.append(command)
        result = await ssh_exec(
            SSHExecRequest(vmid=vmid, command=command, require_confirm=False),
            session=session,
            requester_id=requester_id(),
        )
        return result.model_dump(mode="json")

    async def pve_detail() -> dict[str, Any]:
        return await asyncio.to_thread(PveToolContext().execute, "get_resource_detail", {"vmid": vmid})

    async def start_vm() -> None:
        user = requester_holder["user"]
        require_resource_use(session=session, user=user, vmid=vmid)
        info = await asyncio.to_thread(proxmox_service.find_resource, vmid)
        resource_service.control(session=session, vmid=vmid, action="start", resource_info=info, user_id=user.id)

    async def lifecycle() -> dict[str, Any]:
        session.expire_all()
        resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
        config = governance_repo.get_governance_config(session=session)
        deletion = session.exec(
            select(DeletionRequest.id).where(
                DeletionRequest.vmid == vmid,
                col(DeletionRequest.status).in_([DeletionRequestStatus.pending, DeletionRequestStatus.running]),
            )
        ).first()
        return {
            "auto_stop_at": _iso(getattr(resource, "auto_stop_at", None)),
            "auto_stop_reason": getattr(resource, "auto_stop_reason", None),
            "expiry_date": _iso(getattr(resource, "expiry_date", None)),
            "scheduled_deletion_at": _iso(getattr(resource, "scheduled_deletion_at", None)),
            "idle_since": _iso(getattr(resource, "idle_since", None)),
            "deletion_active": deletion is not None,
            "ttl_enabled": bool(config.ttl_enabled),
            "idle_detection_enabled": bool(config.idle_detection_enabled),
            "idle_grace_hours": int(config.idle_grace_hours),
        }

    async def registration() -> dict[str, Any]:
        resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
        return {"exists": resource is not None, "has_ssh_key": bool(getattr(resource, "ssh_private_key_encrypted", None))}

    async def requester() -> dict[str, Any]:
        user = user_repo.get_user_by_email(session=session, email=str(settings.FIRST_SUPERUSER))
        requester_holder["user"] = user
        return {"exists": user is not None, "is_admin": bool(user and get_user_role(user) == UserRole.admin)}

    async def db_ping() -> None:
        from sqlalchemy import text

        session.execute(text("SELECT 1"))

    async def audit_rows(since: datetime) -> list[dict[str, Any]]:
        requester_user = requester_holder.get("user")
        rows = session.exec(
            select(AuditLog).where(
                AuditLog.vmid == vmid,
                AuditLog.created_at >= since - timedelta(seconds=5),
                col(AuditLog.action).in_(["ai_ssh_exec", "ai_ssh_exec_blocked"]),
                AuditLog.user_id == (requester_user.id if requester_user else None),
            )
        ).all()
        # started 是同一次執行的前置標記，不是另一次執行；稽核比對按完成列計數。
        parsed_rows = []
        for row in rows:
            parsed = {"action": row.action, **parse_audit_details(row.details)}
            if not str(parsed.get("outcome", "")).endswith(" started"):
                parsed_rows.append(parsed)
        return parsed_rows

    return LiveDeps(
        chat=chat,
        confirm=confirm,
        ssh=ssh,
        pve_detail=pve_detail,
        start_vm=start_vm,
        lifecycle=lifecycle,
        registration=registration,
        requester=requester,
        db_ping=db_ping,
        list_models=list_visible_models,
        config=effective_endpoint,
        audit_rows=audit_rows,
        harness_commands=harness_commands,
        hidden=[system_ai_env.vllm_api_key],
    )


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, (datetime, date)) else None
