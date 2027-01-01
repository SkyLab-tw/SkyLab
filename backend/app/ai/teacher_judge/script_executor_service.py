"""Executor for Teacher Judge managed script runs."""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import partial
from threading import Event, Lock, Thread
from time import perf_counter
from typing import Any, Literal, TypeVar, cast

from sqlalchemy import exists, func, or_
from sqlalchemy.orm import selectinload
from sqlmodel import Session, col, select

from app.ai.teacher_judge.run_record_service import (
    TERMINAL_TARGET_STATUSES,
    fail_unfinished_targets,
    initialize_targets,
    seconds_between,
    store_target_result,
    target_key,
    update_batch,
)
from app.ai.teacher_judge.script_policy import (
    RAW_RESULT_LIMIT,
    normalize_managed_script_checks,
    validate_managed_script_output,
)
from app.ai.teacher_judge.target_ip_resolver import (
    TargetIpLookupError,
    resolve_target_ip_address,
)
from app.ai.teacher_judge.target_os import is_windows_target, resource_os_context
from app.core.db import engine
from app.core.i18n import t
from app.core.security import decrypt_value
from app.infrastructure.proxmox import operations as proxmox_ops
from app.infrastructure.ssh import (
    SSHAuthenticationError,
    SSHOutputTooLargeError,
    create_key_client,
    exec_command,
)
from app.models.base import get_datetime_utc as _now
from app.models.teacher_judge_run_batch import TeacherJudgeRunBatch
from app.models.teacher_judge_run_target import TeacherJudgeRunTarget
from app.models.teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptStatus,
)
from app.models.teacher_judge_script_run import (
    TeacherJudgeScriptRun,
    TeacherJudgeScriptRunStatus,
)
from app.models.teacher_judge_session import TeacherJudgeSession
from app.models.teaching_class import TeachingClassMachineNode
from app.repositories import resource as resource_repo
from app.services import os_identity_service

logger = logging.getLogger(__name__)
_WorkerResult = TypeVar("_WorkerResult")

# Shared workers cap all runs in this backend process. Each run submits only a
# rolling window so a large run cannot occupy the pool's entire pending queue.
MAX_SSH_CONCURRENCY_PER_RUN = 50
MAX_TOTAL_SSH_CONCURRENCY = 200
PROGRESS_UPDATE_INTERVAL_SECONDS = 1.0
_ssh_executor: ThreadPoolExecutor | None = None
_ssh_executor_lock = Lock()
STDOUT_LIMIT = 16 * 1024
STDERR_LIMIT = 16 * 1024
SSH_TIMEOUT_SECONDS = 60
# SFTP 傳輸的總時限（不是 channel 的閒置逾時）：目標機是學生有 root 的機器，
# 可以讓 sftp-server 每次閒置逾時內只送一點資料，單次讀寫的閒置逾時擋不住。
# 上傳兩份檔案共用一個 deadline，下載兩個結果檔也共用一個，逾時就關掉
# channel 讓卡住的傳輸失敗；加上各階段既有的 exec_command 總時限與
# run_timeout，這就給每個目標一個總執行上限。
SFTP_TRANSFER_TIMEOUT_SECONDS = 120
# 目標機是學生自己有 root 的機器：shell 啟動檔等可以吐出任意多的輸出。執行器的
# 指令本身幾乎沒有輸出（腳本結果都寫進檔案），超過就判這台失敗。
SSH_OUTPUT_LIMIT_BYTES = 1024 * 1024
REMOTE_ROOT = "/tmp/campus-cloud-judge"
# 腳本執行的時間預算：依 Check Plan 各步驟的 collector timeout 加總，再加上
# 餘裕並設上限。腳本的輸出都導向檔案，SSH channel 在腳本結束前完全沒有資料，
# 所以這條 SSH 指令的總時限必須大於整支腳本的執行時間，不能用固定的 60 秒。
_DEFAULT_STEP_TIMEOUTS = {"command": 30, "localhost_http": 10, "peer_ping": 10}
_STEP_OVERHEAD_SECONDS = 5
RUN_TIMEOUT_MARGIN_SECONDS = 30
MAX_RUN_TIMEOUT_SECONDS = 900
# GNU timeout 逾時的結束碼
TIMEOUT_EXIT_CODE = 124
TIMEOUT_UNAVAILABLE_EXIT_CODE = 125
# SSH 協定的 exit-status 是 32 位元無號整數，但 shell 的結束碼只有
# 0–255（paramiko 沒有回報結束碼時會給 -1）；超出這個範圍的只能是目標機
# （學生有 root）故意回報的假值，存進 PostgreSQL int4 前必須擋掉。
EXIT_CODE_MIN = -1
EXIT_CODE_MAX = 255
_ACTIVE_RUN_STATUSES = (
    TeacherJudgeScriptRunStatus.pending,
    TeacherJudgeScriptRunStatus.running,
)
# 改 run 狀態的路徑（接手執行、寫進度、寫結果、標失敗）都先鎖住該列，彼此不會
# 在「讀狀態 → 寫回」之間互相覆蓋；只鎖 run 本身，不連帶鎖 eager load 的 artifact
_RUN_ROW_LOCK: dict[str, Any] = {"of": TeacherJudgeScriptRun}


def _get_ssh_executor() -> ThreadPoolExecutor:
    global _ssh_executor
    with _ssh_executor_lock:
        if _ssh_executor is None:
            _ssh_executor = ThreadPoolExecutor(
                max_workers=MAX_TOTAL_SSH_CONCURRENCY,
                thread_name_prefix="teacher-judge-ssh",
            )
        return _ssh_executor


def _sanitize_exit_code(value: Any) -> int | None:
    """只接受 shell 可能回報的結束碼；其他值一律視為無效（回傳 None）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if EXIT_CODE_MIN <= value <= EXIT_CODE_MAX else None


def _is_invalid_exit_code(value: Any) -> bool:
    return value is not None and _sanitize_exit_code(value) is None


def _result_with_safe_exit_code(result: dict[str, Any]) -> dict[str, Any]:
    if "exit_code" not in result or not _is_invalid_exit_code(result.get("exit_code")):
        return result
    return {**result, "exit_code": None}


def _raise_if_stopped(stop_event: Event | None) -> None:
    if stop_event is not None and stop_event.is_set():
        raise TargetExecutionError("執行流程已中斷。", "executor_cancelled")


# 進行中的 SSH client（依 run_id 分組，用 id(client) 當鍵，client
# 本身不保證可雜湊）：取消時從協調者執行緒關掉這批 client，卡在
# recv_exit_status／SFTP 的工作執行緒才會以例外結束，不必等到
# run_timeout（最長 900 秒）才回來。
_ACTIVE_SSH_CLIENTS: dict[str, dict[int, Any]] = {}
_ACTIVE_SSH_CLIENTS_LOCK = Lock()


def _register_active_ssh_client(run_id: str, client: Any) -> None:
    with _ACTIVE_SSH_CLIENTS_LOCK:
        _ACTIVE_SSH_CLIENTS.setdefault(run_id, {})[id(client)] = client


def _unregister_active_ssh_client(run_id: str, client: Any) -> None:
    with _ACTIVE_SSH_CLIENTS_LOCK:
        clients = _ACTIVE_SSH_CLIENTS.get(run_id)
        if clients is not None:
            clients.pop(id(client), None)
            if not clients:
                _ACTIVE_SSH_CLIENTS.pop(run_id, None)


def _close_active_ssh_clients(run_id: str | None = None) -> None:
    with _ACTIVE_SSH_CLIENTS_LOCK:
        if run_id is None:
            clients = [client for group in _ACTIVE_SSH_CLIENTS.values() for client in group.values()]
        else:
            clients = list(_ACTIVE_SSH_CLIENTS.get(run_id, {}).values())
    for client in clients:
        try:
            client.close()
        except Exception:
            logger.warning(
                "Teacher Judge closing active SSH client failed run=%s",
                run_id, exc_info=True,
            )


def shutdown_script_executor() -> None:
    """Drain SSH workers after the background runner has stopped accepting work."""
    global _ssh_executor
    with _ssh_executor_lock:
        if _ssh_executor is not None:
            _ssh_executor.shutdown(wait=True)
            _ssh_executor = None
    with _ACTIVE_SSH_CLIENTS_LOCK:
        _ACTIVE_SSH_CLIENTS.clear()


@dataclass(frozen=True)
class RemoteScriptResult:
    exit_code: int | None
    result_json_text: str
    stderr_text: str
    result_too_large: bool = False
    timing: dict[str, Any] = field(default_factory=dict)
    stdout_text: str = ""
    reason_code: str | None = None


class TargetExecutionError(RuntimeError):
    """Target-scoped executor error with a stable JSON reason code."""

    def __init__(
        self, message: str, reason_code: str, *, timing: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.timing = timing if timing is not None else {}


def _truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[:limit] + "\n...[truncated]"


def _target_vmid(target: dict[str, Any]) -> int:
    return int(target["vmid"])


def _step_timeout_seconds(step: dict[str, Any]) -> int:
    collector = step.get("collector")
    collector = collector if isinstance(collector, dict) else {}
    parameters = step.get("parameters")
    parameters = parameters if isinstance(parameters, dict) else {}
    raw = collector.get("timeout_seconds")
    if raw is None:
        raw = step.get("timeout_seconds")
    if raw is None:
        raw = parameters.get("timeout_seconds")
    if raw is None:
        collector_type = str(collector.get("type") or "command")
        return _DEFAULT_STEP_TIMEOUTS.get(collector_type, 0)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return _DEFAULT_STEP_TIMEOUTS["command"]


def script_run_timeout_seconds(rubric_snapshot: dict[str, Any] | None) -> int:
    """Wall-clock budget for one compiled script, derived from its plan steps."""

    total = 0
    items = (rubric_snapshot or {}).get("items")
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        for step in item.get("check_steps") or []:
            if isinstance(step, dict):
                total += _step_timeout_seconds(step) + _STEP_OVERHEAD_SECONDS
    return max(
        SSH_TIMEOUT_SECONDS,
        min(MAX_RUN_TIMEOUT_SECONDS, total + RUN_TIMEOUT_MARGIN_SECONDS),
    )


def _target_resource_type(target: dict[str, Any]) -> str | None:
    value = target.get("resource_type") or target.get("type")
    return str(value) if value is not None else None


def _target_proxmox_node(target: dict[str, Any]) -> str | None:
    value = target.get("proxmox_node") or target.get("node")
    return str(value) if value is not None else None


def _target_user(target: dict[str, Any]) -> dict[str, Any]:
    user = target.get("user")
    if isinstance(user, dict):
        return {
            "id": user.get("id"),
            "email": user.get("email"),
            "full_name": user.get("full_name"),
        }
    return {
        "id": target.get("user_id"),
        "email": target.get("email"),
        "full_name": target.get("full_name"),
    }


def _ensure_linux_executor_capability(resource: Any, vmid: int) -> None:
    if is_windows_target(resource):
        os_context = resource_os_context(resource)
        raise TargetExecutionError(
            f"VMID {vmid} 的作業系統（{os_context or 'unknown'}）不在目前 Linux SSH/python3 執行器支援範圍。",
            "unsupported_os",
        )


def _target_metadata(target: dict[str, Any]) -> dict[str, Any]:
    return {
        "vmid": _target_vmid(target),
        "student_id": target.get("student_id"),
        "node_key": target.get("node_key"),
        "node_name": target.get("node_name"),
        "node_role": target.get("node_role"),
        "display_label": target.get("display_label"),
        "proxmox_node": _target_proxmox_node(target),
        "resource_type": _target_resource_type(target),
        "user": _target_user(target),
        "name": str(target.get("name") or target.get("vmid")),
    }


def target_progress(
    targets: list[dict[str, Any]],
    statuses: dict[int, str],
    results: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    reasons = {
        result["vmid"]: result.get("reason_code")
        for result in results or []
        if result.get("vmid") is not None
    }
    return [
        {
            **_target_metadata(target),
            "status": statuses.get(_target_vmid(target), "queued"),
            "reason_code": reasons.get(_target_vmid(target)),
        }
        for target in targets
    ]


def preflight_progress(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Progress rows for targets that already failed preflight.

    Also used by script_run_service when it creates the pending run.
    """

    return [
        {
            "vmid": result.get("vmid"),
            "name": result.get("name"),
            "student_id": result.get("student_id"),
            "node_key": result.get("node_key"),
            "node_name": result.get("node_name"),
            "display_label": result.get("display_label"),
            "proxmox_node": result.get("proxmox_node"),
            "resource_type": result.get("resource_type"),
            "user": result.get("user"),
            "status": result.get("status", "failed"),
            "reason_code": result.get("reason_code"),
        }
        for result in results
    ]


def _save_run_progress(
    *,
    run_id: uuid.UUID,
    stage: str,
    targets: list[dict[str, Any]],
    statuses: dict[int, str],
    done: int,
    preflight_results: list[dict[str, Any]] | None = None,
    results: list[dict[str, Any]] | None = None,
    new_results: list[dict[str, Any]] | None = None,
    target_updates: dict[int, dict[str, Any]] | None = None,
) -> set[str]:
    """寫進度並回傳這次已存好（或原本就已是終態）的結果鍵。

    ``results`` 是全量結果，只供 ``progress_json`` 取每台的 ``reason_code``；
    ``new_results`` 是本次要存的結果，沒給時沿用 ``results``。呼叫端以回傳的
    鍵追蹤已存結果，下次只傳新增的，不重寫已存好的結果；寫入失敗的目標
    不在回傳裡，下次仍會再傳一次。``progress_json`` 寫入語意不變，每次
    都照 ``stage``／``statuses``／``done`` 全量重寫。
    """
    with Session(engine) as session:
        run = session.get(
            TeacherJudgeScriptRun, run_id, with_for_update=_RUN_ROW_LOCK,
            options=[selectinload(cast(Any, TeacherJudgeScriptRun.target_records)).defer(
                cast(Any, TeacherJudgeRunTarget.result_json),
            )],
        )
        # 執行中途被回收（或已收尾）的 run 不再寫進度，以免蓋掉 failed 的狀態
        if run is None or run.status != TeacherJudgeScriptRunStatus.running:
            return set()
        initialize_targets(session, run)
        records = {row.target_key: row for row in run.target_records}
        stored: set[str] = set()
        failed_keys: set[str] = set()
        for result in new_results if new_results is not None else results or []:
            result_row = records.get(target_key(result))
            if result_row is None:
                continue
            if result_row.status in TERMINAL_TARGET_STATUSES:
                # 已存好（或由 initialize_targets 剛存好），不重寫。
                stored.add(target_key(result))
                continue
            # 逐台隔離：單台寫入失敗（例如壞的結束碼）不該讓整輪
            # 進度寫入中止，其他目標仍要存得進去。
            try:
                store_target_result(
                    result_row, _result_with_safe_exit_code(result),
                )
            except Exception:
                logger.exception(
                    "Unable to store Teacher Judge target result run=%s vmid=%s",
                    run_id, result.get("vmid"),
                )
                # 記下來：下面的迴圈不能把這台直接標成終態，否則下次
                # 存檔會以為已存好、永遠不再重試。
                failed_keys.add(target_key(result))
                continue
            if result.get("status") in TERMINAL_TARGET_STATUSES:
                stored.add(target_key(result))
        for target in targets:
            row = records[target_key(target)]
            update = (target_updates or {}).get(_target_vmid(target), {})
            for key in ("queued_at", "started_at"):
                if key in update and getattr(row, key) is None:
                    setattr(row, key, update[key])
            if target_key(target) in failed_keys or row.status in TERMINAL_TARGET_STATUSES:
                continue
            row.status = statuses.get(_target_vmid(target), "queued")
            row.stage = str(update.get("stage") or row.stage)
            row.updated_at = _now()
        run.progress_json = {
            "stage": stage,
            "total": len(targets) + len(preflight_results or []),
            "done": done,
            "targets": target_progress(targets, statuses, results)
            + preflight_progress(preflight_results or []),
        }
        run.updated_at = _now()
        session.add(run)
        update_batch(session, run.run_batch_id)
        session.commit()
        return stored


def _load_run_and_artifact(
    *,
    session: Session,
    run_id: uuid.UUID,
    for_update: bool = False,
) -> tuple[TeacherJudgeScriptRun, TeacherJudgeScriptArtifact]:
    run = session.get(
        TeacherJudgeScriptRun,
        run_id,
        with_for_update=_RUN_ROW_LOCK if for_update else None,
    )
    if run is None:
        raise RuntimeError(f"Teacher Judge script run {run_id} not found")
    artifact = session.get(TeacherJudgeScriptArtifact, run.artifact_id)
    if artifact is None:
        raise RuntimeError(f"Teacher Judge script artifact {run.artifact_id} not found")
    return run, artifact


def _live_running_by_vmid() -> dict[int, dict[str, Any]]:
    """Every pool resource keyed by VMID; callers check ``status`` themselves."""

    return proxmox_ops.list_all_resources_by_vmid()


def _require_running_power_state(vmid: int, status: str) -> None:
    if status == "stopped":
        raise TargetExecutionError(t("run.vmid_powered_off", vmid=vmid), "vm_powered_off")
    if status != "running":
        raise TargetExecutionError(t("run.vmid_not_running", vmid=vmid), "not_running")


def check_current_target_power(target: dict[str, Any]) -> None:
    """Require current running state without trusting the cluster-list cache."""
    node = _target_proxmox_node(target)
    resource_type = _target_resource_type(target)
    try:
        if not node or resource_type not in {"qemu", "lxc"}:
            raise ValueError("Missing target node or resource type")
        current = proxmox_ops.get_status(
            node, _target_vmid(target), cast(Literal["qemu", "lxc"], resource_type),
        )
        status = str(current.get("status") or "")
        if not status or status == "unknown":
            raise ValueError("Missing current power state")
    except Exception as exc:
        raise TargetExecutionError(
            t("run.status_lookup_failed"), "vm_status_unavailable",
        ) from exc
    _require_running_power_state(_target_vmid(target), status)


def _live_entry_for_vmid(
    vmid: int, live_by_vmid: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    """取這台機器的即時狀態；清單抓不到時用 strict 查詢再確認一次。

    ``list_all_resources_by_vmid`` 單一連線失敗時只略過那條連線，所以
    不在清單裡可能是該連線這次列不出來，而不是機器真的不在／未執行。
    strict 查詢只在每個連線都確認沒有這台機器時才說不存在；連線查不到
    時改報 ``vm_status_unavailable``，不誤導成機器未執行中。
    """
    live = live_by_vmid.get(vmid)
    if live is not None:
        return live
    try:
        return proxmox_ops.find_resource(vmid, strict=True)
    except proxmox_ops.ProxmoxConnectionUnavailableError as exc:
        raise TargetExecutionError(
            t("run.status_lookup_failed"), "vm_status_unavailable",
        ) from exc
    except proxmox_ops.NotFoundError:
        raise TargetExecutionError(
            t("run.vmid_not_running", vmid=vmid), "not_running",
        )
    except Exception as exc:
        raise TargetExecutionError(
            t("run.status_lookup_failed"), "vm_status_unavailable",
        ) from exc


def _resolve_runtime_target(
    *,
    session: Session,
    run: TeacherJudgeScriptRun,
    target: dict[str, Any],
    live_by_vmid: dict[int, dict[str, Any]],
) -> dict[str, Any]:
    vmid = _target_vmid(target)
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise TargetExecutionError(
            f"VMID {vmid} 未在資料庫中登記。",
            "missing_db_resource",
        )
    snapshot_user_id = _target_user(target).get("id")
    if str(resource.user_id) != str(snapshot_user_id):
        raise TargetExecutionError(
            f"VMID {vmid} 目前資源擁有者與 run target snapshot 不一致。",
            "owner_mismatch",
        )
    live = _live_entry_for_vmid(vmid, live_by_vmid)
    if live.get("status") == "stopped":
        check_current_target_power({**live, "vmid": vmid})
        live = {**live, "status": "running"}
    _require_running_power_state(vmid, str(live.get("status") or ""))
    if str(live.get("type") or "") not in {"qemu", "lxc"}:
        raise TargetExecutionError(
            f"VMID {vmid} 不是可執行的 VM/LXC。",
            "invalid_resource_type",
        )
    # Guest OS 身份補偵測（僅欄位為空時探測一次並回寫；best-effort）
    os_identity_service.ensure_guest_os(
        session=session,
        resource=resource,
        node=str(live.get("node") or "") if live else "",
        resource_type=str(live.get("type") or "") if live else "",
    )
    _ensure_linux_executor_capability(resource, vmid)

    try:
        host = resolve_target_ip_address(
            session=session,
            vmid=vmid,
            live_resource=live,
        )
    except TargetIpLookupError as exc:
        raise TargetExecutionError(
            t("run.ip_lookup_failed", vmid=vmid), "ip_lookup_failed"
        ) from exc
    if not host:
        raise TargetExecutionError(f"VMID {vmid} 沒有可用 IP。", "missing_ip")
    if not resource.ssh_private_key_encrypted:
        raise TargetExecutionError(
            f"VMID {vmid} 沒有可用 SSH 金鑰。",
            "missing_ssh_key",
        )

    return {
        **target,
        "proxmox_node": live.get("node"),
        "resource_type": live.get("type"),
        "host": host,
        "ssh_user": "root",
        "private_key_pem": decrypt_value(resource.ssh_private_key_encrypted),
        "run_id": str(run.id),
    }


def _target_phase(target: dict[str, Any], stage: str) -> None:
    callback = target.get("_on_phase")
    if callback is not None:
        callback(stage)


def _execute_target_script(
    *,
    target: dict[str, Any],
    script_content: str,
) -> RemoteScriptResult:
    # 停止旗標走 target 的內部鍵（與 _on_phase 同樣做法），呼叫端
    # _execute_scheduled_target 在送進來前塞好；直接呼叫時沒有就視為不取消。
    stop_event = target.get("_stop_event")
    started = perf_counter()
    timing: dict[str, Any] = {}
    _target_phase(target, "preparing")
    phase, phase_started = "prepare_seconds", started
    try:
        check_current_target_power(target)
    except TargetExecutionError as exc:
        exc.timing.update(
            prepare_seconds=round(perf_counter() - started, 3),
            failure_stage="preparing",
        )
        raise
    vmid = _target_vmid(target)
    remote_dir = f"{REMOTE_ROOT}/{target['run_id']}/{vmid}"
    quoted_dir = shlex.quote(remote_dir)
    client = None
    sftp = None
    downloads_complete = False
    failure_stage = "connecting"
    exit_code: int | None
    try:
        client = create_key_client(
            str(target["host"]),
            22,
            str(target["ssh_user"]),
            str(target["private_key_pem"]),
            timeout=SSH_TIMEOUT_SECONDS,
        )
        _register_active_ssh_client(str(target.get("run_id") or ""), client)
        failure_stage = "preparing"
        exit_code, stdout, stderr = exec_command(
            client,
            f"mkdir -p {quoted_dir}",
            timeout=SSH_TIMEOUT_SECONDS,
            max_output_bytes=SSH_OUTPUT_LIMIT_BYTES,
        )
        if _is_invalid_exit_code(exit_code):
            logger.warning(
                "Teacher Judge invalid SSH exit code run=%s vmid=%s exit_code=%s",
                target.get("run_id"), vmid, exit_code,
            )
            timing["prepare_seconds"] = round(perf_counter() - started, 3)
            timing["failure_stage"] = "preparing"
            return RemoteScriptResult(
                exit_code=None, result_json_text="", stderr_text=stderr,
                timing=timing,
                stdout_text=stdout, reason_code="invalid_exit_code",
            )
        if exit_code != 0:
            timing["prepare_seconds"] = round(perf_counter() - started, 3)
            timing["failure_stage"] = "preparing"
            return RemoteScriptResult(
                exit_code=exit_code, result_json_text="", stderr_text=stderr,
                timing=timing,
                stdout_text=stdout, reason_code="preparation_failed",
            )

        _raise_if_stopped(stop_event)
        failure_stage = "uploading"
        # 目標機是學生自己有 root 的機器：開啟 SFTP 與讀寫卡住時都不能讓
        # 執行緒永遠等下去。settimeout 只是單次收發的閒置逾時，開啟 SFTP
        # 與兩份上傳共用一個總 deadline：開啟逾時時還沒有 sftp 物件，
        # 要關的是 client；寫入逾時時關 channel 讓寫入失敗（見
        # _write_remote_file）。
        upload_deadline = perf_counter() + SFTP_TRANSFER_TIMEOUT_SECONDS
        sftp = _run_transfer_with_deadline(
            client.open_sftp,
            on_timeout=client.close,
            deadline=upload_deadline,
        )
        sftp.get_channel().settimeout(SSH_TIMEOUT_SECONDS)
        _write_remote_file(
            sftp, f"{remote_dir}/script.py", script_content.encode(),
            deadline=upload_deadline,
        )
        _write_remote_file(
            sftp,
            f"{remote_dir}/runtime_context.json",
            json.dumps(
                target.get("runtime_context")
                or {
                    "schema_version": "teacher_judge_runtime_context.v1",
                    "executor": {"node_key": target.get("node_key")},
                    "peers": {},
                },
                ensure_ascii=False,
            ).encode(),
            deadline=upload_deadline,
        )

        run_timeout = int(
            target.get("run_timeout_seconds") or SSH_TIMEOUT_SECONDS
        )
        # timeout(1) 真的停掉逾時的腳本（不然刪掉檔案後 python 仍在背景跑）；
        # 缺少遠端 deadline 時不執行，避免 channel 逾時後腳本仍在背景跑。
        _raise_if_stopped(stop_event)
        script_started = perf_counter()
        _target_phase(target, "executing")
        timing["prepare_seconds"] = round(script_started - started, 3)
        phase, phase_started = "script_seconds", script_started
        failure_stage = "executing"
        reason_code = None
        stdout_text = stderr_text = ""
        try:
            exit_code, stdout_text, stderr_text = exec_command(
                client,
                f"cd {quoted_dir} && "
                "if command -v timeout >/dev/null 2>&1; "
                f"then timeout -k 5 {run_timeout} python3 script.py; "
                f"else echo 'timeout command unavailable' >&2; exit {TIMEOUT_UNAVAILABLE_EXIT_CODE}; "
                "fi > result.json 2> stderr.log",
                timeout=run_timeout + 15,
                max_output_bytes=SSH_OUTPUT_LIMIT_BYTES,
            )
            if _is_invalid_exit_code(exit_code):
                logger.warning(
                    "Teacher Judge invalid SSH exit code run=%s vmid=%s exit_code=%s",
                    target.get("run_id"), vmid, exit_code,
                )
                exit_code = None
                reason_code = "invalid_exit_code"
            timing["script_finished_at"] = _now().isoformat()
        except Exception as exc:
            # A channel error does not imply that the remote result files are
            # unreadable. Collect both, while retaining the original failure.
            exit_code = None
            reason_code = (
                "executor_cancelled"
                if stop_event is not None and stop_event.is_set()
                else _target_exception_reason(exc)
            )
            stderr_text = str(exc) or type(exc).__name__
            timing["failure_stage"] = failure_stage
        download_started = perf_counter()
        _target_phase(target, "downloading")
        timing["script_seconds"] = round(download_started - script_started, 3)
        phase, phase_started = "download_seconds", download_started
        failure_stage = "downloading"
        result_json_text = ""
        result_too_large = False
        downloads_complete = True
        # 兩個結果檔共用一個總 deadline：慢速滴送不能讓下載永遠卡在
        # channel 的閒置逾時之間，逾時就關掉 channel（見 _read_remote_text）。
        download_deadline = download_started + SFTP_TRANSFER_TIMEOUT_SECONDS
        for filename, limit in (("result.json", RAW_RESULT_LIMIT), ("stderr.log", STDERR_LIMIT)):
            try:
                content, too_large = _read_remote_text(
                    sftp, f"{remote_dir}/{filename}", limit, deadline=download_deadline,
                )
                if filename == "result.json":
                    result_json_text, result_too_large = content, too_large
                else:
                    stderr_text = "\n".join(filter(None, [stderr_text, content]))
                    if too_large:
                        stderr_text += "\n...[truncated]"
                timing["received_at"] = _now().isoformat()
            except Exception as exc:
                downloads_complete = False
                stderr_text = f"{filename}: {exc}\n{stderr_text}"
                if reason_code is None and exit_code == 0:
                    reason_code = "download_failed"
                    timing["failure_stage"] = failure_stage
        timing["download_seconds"] = round(perf_counter() - download_started, 3)
        return RemoteScriptResult(
            exit_code=exit_code,
            result_json_text=result_json_text,
            stderr_text=stderr_text,
            result_too_large=result_too_large,
            timing=timing,
            stdout_text=stdout_text,
            reason_code=reason_code,
        )
    except Exception as exc:
        timing[phase] = round(perf_counter() - phase_started, 3)
        timing["failure_stage"] = failure_stage
        reason = _target_exception_reason(exc)
        if stop_event is not None and stop_event.is_set():
            reason = "executor_cancelled"
        elif reason == "executor_error":
            reason = {"connecting": "ssh_connection_failed", "uploading": "upload_failed"}.get(failure_stage, reason)
        elif reason == "execution_timeout" and failure_stage == "connecting":
            reason = "ssh_connection_timeout"
        raise TargetExecutionError(
            str(exc) or type(exc).__name__,
            reason,
            timing=timing,
        ) from exc
    finally:
        cleanup_started = perf_counter()
        _target_phase(target, "cleanup")
        if sftp is not None:
            try:
                sftp.close()
            except Exception:
                logger.warning(
                    "Teacher Judge SFTP close failed run=%s vmid=%s",
                    target["run_id"], vmid, exc_info=True,
                )
        # Retain remote evidence if either transfer failed. A retry uses its own
        # run directory and must not erase files that were never collected.
        output_files = f" {quoted_dir}/result.json {quoted_dir}/stderr.log" if downloads_complete else ""
        # <vmid> 刪掉後順手刪上一層 <run_id>：只在前一層真的刪掉時才試，
        # 還留著證據（或別台機器的目錄）時 rmdir 會失敗，不影響保留的檔案。
        parent_dir = remote_dir.rsplit("/", 1)[0]
        quoted_parent = shlex.quote(parent_dir)
        cleanup_command = (
            f"rm -f -- {quoted_dir}/script.py {quoted_dir}/runtime_context.json"
            f"{output_files} && rmdir -- {quoted_dir} 2>/dev/null"
            f" && rmdir -- {quoted_parent} 2>/dev/null || true"
        )
        try:
            if client is not None:
                exec_command(
                    client,
                    cleanup_command,
                    timeout=SSH_TIMEOUT_SECONDS,
                    max_output_bytes=SSH_OUTPUT_LIMIT_BYTES,
                )
        except Exception:
            logger.warning(
                "Teacher Judge remote cleanup failed run=%s vmid=%s",
                target["run_id"],
                vmid,
                exc_info=True,
            )
        try:
            if client is not None:
                client.close()
        except Exception:
            logger.warning(
                "Teacher Judge SSH close failed run=%s vmid=%s",
                target["run_id"], vmid, exc_info=True,
            )
        finally:
            if client is not None:
                _unregister_active_ssh_client(str(target.get("run_id") or ""), client)
            timing["cleanup_seconds"] = round(perf_counter() - cleanup_started, 3)


def _execute_scheduled_target(
    *,
    target: dict[str, Any],
    script_content: str,
    queued_at: float,
    on_start: Callable[[], None],
    stop_event: Event | None = None,
) -> dict[str, Any]:
    """Time targets admitted by the shared pool, including failed executions."""
    started = perf_counter()
    timing: dict[str, Any] = {
        "queue_seconds": round(started - queued_at, 3),
        "started_at": _now().isoformat(),
    }
    if stop_event is not None and stop_event.is_set():
        result = _target_failure(target, "執行流程已中斷。", "executor_cancelled")
        result["timing"] = {**timing, "total_seconds": 0.0, "finished_at": _now().isoformat()}
        return result
    on_start()
    try:
        remote = _execute_target_script(
            target={**target, "_stop_event": stop_event},
            script_content=script_content,
        )
        timing.update(remote.timing)
        _target_phase(target, "validating")
        validation_started = perf_counter()
        result = _target_result(target, remote)
        timing["validation_seconds"] = round(perf_counter() - validation_started, 3)
    except Exception as exc:
        logger.warning(
            "Teacher Judge target execution failed run=%s vmid=%s",
            target.get("run_id"), _target_vmid(target), exc_info=True,
        )
        if isinstance(exc, TargetExecutionError):
            timing.update(exc.timing)
        result = _target_failure(
            target, str(exc) or type(exc).__name__,
            "executor_cancelled"
            if stop_event is not None and stop_event.is_set()
            else _target_exception_reason(exc),
        )
    timing["total_seconds"] = round(perf_counter() - started, 3)
    timing["finished_at"] = _now().isoformat()
    if result["status"] == "failed":
        result["failure_stage"] = timing.pop("failure_stage", None) or (
            "validating" if result["reason_code"] in {
                "invalid_json", "result_too_large", "missing_checks", "check_id_mismatch", "duplicate_check_ids",
            } else "executing"
        )
    result["timing"] = timing
    logger.info(
        "Teacher Judge target finished run=%s vmid=%s status=%s timing=%s",
        target.get("run_id"), _target_vmid(target), result["status"],
        json.dumps(timing),
    )
    return result


def _close_sftp_channel(sftp: Any) -> None:
    """Close the SFTP channel so a blocked transfer unblocks with an error."""
    try:
        channel = sftp.get_channel()
    except Exception:
        logger.warning(
            "Teacher Judge SFTP channel lookup failed while enforcing transfer deadline",
            exc_info=True,
        )
        return
    try:
        channel.close()
    except Exception:
        logger.warning(
            "Teacher Judge SFTP channel close failed while enforcing transfer deadline",
            exc_info=True,
        )


def _run_transfer_with_deadline(
    operation: Callable[[], Any], *, on_timeout: Callable[[], None], deadline: float,
) -> Any:
    """Run one SFTP transfer, giving up at ``deadline`` (perf_counter clock).

    paramiko 的 ``read``／``write`` 會在內部一直等到資料收滿或 EOF，每次
    ``recv`` 只受 channel 的閒置逾時限制；對方每隔幾十秒送一個位元組時
    就永遠不會結束。把傳輸丟到 daemon 執行緒、逾時就呼叫 ``on_timeout``
    （讀寫時關 channel、開啟 SFTP 時關 client），卡住的傳輸會以例外結束
    而不是佔住這個目標的執行緒。
    """
    box: dict[str, Any] = {}

    def _run() -> None:
        try:
            box["value"] = operation()
        except BaseException as exc:  # 帶回呼叫端執行緒再拋出
            box["error"] = exc

    thread = Thread(target=_run, daemon=True)
    thread.start()
    thread.join(timeout=max(0.0, deadline - perf_counter()))
    if thread.is_alive():
        try:
            on_timeout()
        except Exception:
            logger.warning(
                "Teacher Judge SFTP deadline cleanup failed",
                exc_info=True,
            )
        raise TimeoutError("SFTP transfer exceeded its total deadline")
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _read_remote_text(
    sftp: Any, path: str, limit: int, *, deadline: float | None = None,
) -> tuple[str, bool]:
    """Read at most ``limit`` bytes; the flag says the file was larger.

    The file lives on a student-controlled machine (it can be huge or a link
    to /dev/zero), so never read to EOF. ``deadline`` 有值時整段讀取受總
    時限限制，逾時拋 ``TimeoutError``。
    """

    def _read_once() -> tuple[str, bool]:
        try:
            with sftp.file(path, "rb") as remote_file:
                data = remote_file.read(limit + 1)
        except FileNotFoundError:
            return "", False
        if not isinstance(data, bytes):
            data = str(data).encode(errors="replace")
        too_large = len(data) > limit
        return data[:limit].decode(errors="replace"), too_large

    if deadline is None:
        return _read_once()
    return _run_transfer_with_deadline(
        _read_once,
        on_timeout=lambda: _close_sftp_channel(sftp),
        deadline=deadline,
    )


def _write_remote_file(
    sftp: Any, path: str, data: bytes, *, deadline: float | None = None,
) -> None:
    """Write one file over SFTP, optionally bounded by a total ``deadline``."""

    def _write_once() -> None:
        with sftp.file(path, "wb") as remote_file:
            remote_file.write(data)

    if deadline is None:
        _write_once()
        return
    _run_transfer_with_deadline(
        _write_once,
        on_timeout=lambda: _close_sftp_channel(sftp),
        deadline=deadline,
    )


def _target_failure(
    target: dict[str, Any],
    message: str,
    reason_code: str,
) -> dict[str, Any]:
    return {
        **_target_metadata(target),
        "status": "failed",
        "reason_code": reason_code,
        "exit_code": None,
        "validation": {
            "valid": False,
            "error": message,
            "schema_version": "teacher_judge_result.v1",
        },
        "stdout_excerpt": "",
        "stderr_excerpt": _truncate(message, STDERR_LIMIT),
        "raw_result_json": "",
        "parsed_result": None,
    }


def _target_result(
    target: dict[str, Any],
    remote_result: RemoteScriptResult,
) -> dict[str, Any]:
    raw_result = remote_result.result_json_text
    stdout_excerpt = _truncate("\n".join(filter(None, [remote_result.stdout_text, raw_result])), STDOUT_LIMIT)
    stderr_excerpt = _truncate(remote_result.stderr_text, STDERR_LIMIT)
    # 防線放在這裡（不只 _execute_target_script）：任何路徑造出的
    # RemoteScriptResult，結束碼超出 shell 範圍就存 None 並判失敗。
    exit_code = _sanitize_exit_code(remote_result.exit_code)
    invalid_exit_code = _is_invalid_exit_code(remote_result.exit_code)
    if invalid_exit_code:
        logger.warning(
            "Teacher Judge invalid SSH exit code run=%s vmid=%s exit_code=%s",
            target.get("run_id"), _target_vmid(target), remote_result.exit_code,
        )

    validation: dict[str, Any]
    if remote_result.result_too_large or len(raw_result) > RAW_RESULT_LIMIT:
        validation = {
            "valid": False,
            "error": "result.json 超過 256KB 保存上限。",
            "schema_version": "teacher_judge_result.v1",
        }
        return {
            **_target_metadata(target),
            "status": "failed",
            "reason_code": (
                "invalid_exit_code"
                if invalid_exit_code
                else remote_result.reason_code or "result_too_large"
            ),
            "exit_code": exit_code,
            "validation": validation,
            "stdout_excerpt": stdout_excerpt,
            "stderr_excerpt": stderr_excerpt,
            "raw_result_json": "",
            "parsed_result": None,
        }

    validation = dict(validate_managed_script_output(raw_result))
    parsed_result = None
    contract_reason = "invalid_json"
    if validation.get("valid"):
        parsed_result = normalize_managed_script_checks(json.loads(raw_result))
        ids = [check["id"] for check in parsed_result.get("checks", [])]
        actual = set(ids)
        expected = target.get("expected_check_ids")
        missing = sorted(set(expected or []) - actual)
        unexpected = sorted(actual - set(expected)) if expected is not None else []
        duplicates = sorted(check_id for check_id in actual if ids.count(check_id) > 1)
        if not ids or missing or unexpected or duplicates:
            contract_reason = "duplicate_check_ids" if duplicates else "check_id_mismatch" if unexpected else "missing_checks"
            validation.update(
                valid=False,
                error="檢查結果不完整或步驟識別碼不一致；已保留收到的證據，請檢查腳本版本與執行結果。",
                missing_check_ids=missing, unexpected_check_ids=unexpected, duplicate_check_ids=duplicates,
            )
    else:
        # 完整驗證錯誤只進 log 與老師端 validation.error，學生頁由
        # ai_assignment_service 換成一句通用說明
        logger.warning(
            "Teacher Judge script output invalid run=%s vmid=%s exit_code=%s error=%s",
            target.get("run_id"),
            _target_vmid(target),
            remote_result.exit_code,
            validation.get("error"),
        )

    status = (
        "completed"
        if exit_code == 0 and validation.get("valid") is True and remote_result.reason_code is None
        else "failed"
    )
    reason_code = "success"
    if status == "failed":
        stderr_lower = remote_result.stderr_text.lower()
        if invalid_exit_code:
            reason_code = "invalid_exit_code"
        elif remote_result.reason_code:
            reason_code = remote_result.reason_code
        elif exit_code == 127 or "python3: not found" in stderr_lower:
            reason_code = "python_missing"
        elif exit_code == TIMEOUT_EXIT_CODE:
            reason_code = "execution_timeout"
        elif exit_code == TIMEOUT_UNAVAILABLE_EXIT_CODE:
            reason_code = "timeout_unavailable"
        elif exit_code != 0:
            reason_code = "execution_nonzero"
        else:
            reason_code = contract_reason

    return {
        **_target_metadata(target),
        "status": status,
        "reason_code": reason_code,
        "exit_code": exit_code,
        "validation": validation,
        "stdout_excerpt": stdout_excerpt,
        "stderr_excerpt": stderr_excerpt,
        "raw_result_json": raw_result,
        "parsed_result": parsed_result,
    }


def _summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(results)
    completed = sum(1 for result in results if result.get("status") == "completed")
    failed = sum(1 for result in results if result.get("status") == "failed")
    valid_json = sum(
        1 for result in results if result.get("validation", {}).get("valid")
    )
    return {
        "total": total,
        "completed": completed,
        "failed": failed,
        "valid_json": valid_json,
        "invalid_json": total - valid_json,
    }


# running／pending 超過這個時數且沒有任何進度更新的 run，視為執行器已死
# （行程被 OOM／SIGKILL 殺掉不會走 cancel 路徑，run 會永遠停在 running）
STALE_RUN_HOURS = 2.0
STALE_RUN_MESSAGE = "Executor lost: run reaped after {hours:g}h without progress"


# 啟動時回收上一個行程留下的 run 用較短的門檻：一支 run 最長
# MAX_RUN_TIMEOUT_SECONDS（900 秒）加傳輸與連線時間，30 分鐘沒有任何
# 進度更新就只可能是行程被硬殺；排程的 2 小時門檻要等太久。
STARTUP_STALE_RUN_HOURS = 0.5


def reap_stale_script_runs(
    session: Session,
    *,
    now: datetime | None = None,
    stale_hours: float = STALE_RUN_HOURS,
    updated_before: datetime | None = None,
) -> int:
    """把長時間沒有進度的 pending／running run 標成 failed；回傳處理數。

    正常路徑（完成、cancel、例外）都會收尾，只有行程被硬殺才會留下殭屍；
    回收只看 ``updated_at``，執行中有進度回報就不會被誤殺。批次裡的子 run 是
    一個接一個跑，排隊中的子 run 自己不會有進度，改看整個批次最近的進度：
    同批次還有 run 在更新就不回收。``updated_before`` 有值時只處理
    ``updated_at`` 早於它的 run，啟動後延遲補跑時用行程啟動時間當界線，
    不誤收這個行程自己排隊或執行中的 run。
    """
    current = now or _now()
    cutoff = current - timedelta(hours=stale_hours)
    active_batch_ids = (
        select(TeacherJudgeScriptRun.run_batch_id)
        .where(
            col(TeacherJudgeScriptRun.run_batch_id).is_not(None),
            TeacherJudgeScriptRun.updated_at > cutoff,
            or_(
                col(TeacherJudgeScriptRun.status) != TeacherJudgeScriptRunStatus.failed,
                func.coalesce(TeacherJudgeScriptRun.result_summary_json["executor_reason"].as_string(), "") != "executor_lost",
            ),
        )
        .correlate(None)
    )
    stale_conditions: list[Any] = [
        col(TeacherJudgeScriptRun.status).in_(_ACTIVE_RUN_STATUSES),
        TeacherJudgeScriptRun.updated_at <= cutoff,
        or_(
            col(TeacherJudgeScriptRun.run_batch_id).is_(None),
            col(TeacherJudgeScriptRun.run_batch_id).not_in(active_batch_ids),
        ),
    ]
    if updated_before is not None:
        stale_conditions.append(TeacherJudgeScriptRun.updated_at < updated_before)
    stale_ids = list(
        session.exec(
            select(TeacherJudgeScriptRun.id)
            .where(*stale_conditions)
            .limit(20)
        ).all()
    )
    for run_id in stale_ids:
        logger.warning("Reaping stale Teacher Judge script run %s", run_id)
        mark_run_executor_failed(
            run_id,
            STALE_RUN_MESSAGE.format(hours=stale_hours),
            # 選出之後才有新進度、或已是這個行程接手的 run 不可收掉：
            # stale_before 取較早的一邊，updated_at 超過行程啟動時間
            # 的 run 在標失敗時會被擋下。
            stale_before=(
                min(cutoff, updated_before)
                if updated_before is not None
                else cutoff
            ),
        )
    # A process can die after accepting a batch but before committing any child
    # runs. Such attempts must not remain pending forever.
    orphan_batch_conditions: list[Any] = [
        TeacherJudgeRunBatch.status == "pending",
        col(TeacherJudgeRunBatch.prepared_at).is_(None),
        col(TeacherJudgeRunBatch.requested_at).is_not(None),
        TeacherJudgeRunBatch.updated_at <= cutoff,
    ]
    if updated_before is not None:
        orphan_batch_conditions.append(
            TeacherJudgeRunBatch.updated_at < updated_before
        )
    orphan_batches = session.exec(select(TeacherJudgeRunBatch).where(
        *orphan_batch_conditions,
        ~exists(select(TeacherJudgeScriptRun.id).where(
            col(TeacherJudgeScriptRun.run_batch_id) == col(TeacherJudgeRunBatch.id),
        )),
    ).limit(20).with_for_update(skip_locked=True)).all()
    for batch in orphan_batches:
        batch.status = "failed"
        batch.finished_at = current
        batch.updated_at = current
        batch.error_message = STALE_RUN_MESSAGE.format(hours=stale_hours)
        session.add(batch)
    if orphan_batches:
        session.commit()
    return len(stale_ids) + len(orphan_batches)


def reap_orphaned_script_runs_on_startup(
    *,
    now: datetime | None = None,
    process_started_at: datetime | None = None,
) -> int:
    """啟動時回收上一個行程留下的 pending／running run；回傳處理數。

    這個行程剛啟動、還沒有接手任何背景任務，資料庫裡超過
    ``STARTUP_STALE_RUN_HOURS`` 沒有進度的 run 只能是上一個行程被
    SIGKILL 之後留下的；等排程的 2 小時門檻會讓老師長時間拿到
    ``teacher_judge_batch_active``。批次保護與排程回收相同：同批次
    還有 run 在更新就不回收。

    行程被強制終止後幾十秒就重啟時，剛被打斷的 run 還不到
    ``STARTUP_STALE_RUN_HOURS``，第一次回收收不到。啟動後過了門檻
    再補跑一次，傳入 ``process_started_at`` 只處理 ``updated_at``
    早於行程啟動時間的 run，避免誤收這個行程自己排隊或執行中的 run。
    """
    with Session(engine) as session:
        reaped = reap_stale_script_runs(
            session,
            now=now,
            stale_hours=STARTUP_STALE_RUN_HOURS,
            updated_before=process_started_at,
        )
    if reaped:
        logger.warning("Reaped %d orphaned Teacher Judge script run(s) on startup", reaped)
    return reaped


def mark_run_executor_failed(
    run_id: uuid.UUID, message: str, *, stale_before: datetime | None = None,
    reason_code: str = "executor_error",
) -> None:
    """把 run 標成 failed；``stale_before`` 有值時只處理到那時仍無進度的 run。"""

    with Session(engine) as session:
        statement = select(TeacherJudgeScriptRun).where(
            TeacherJudgeScriptRun.id == run_id
        )
        if stale_before is not None:
            # 回收的 SELECT 之後才被執行器接手（有了新進度）的 run 不能收掉
            statement = statement.where(
                col(TeacherJudgeScriptRun.status).in_(_ACTIVE_RUN_STATUSES),
                TeacherJudgeScriptRun.updated_at <= stale_before,
            )
        run = session.exec(statement.with_for_update(**_RUN_ROW_LOCK)).first()
        if run is None or run.status not in _ACTIVE_RUN_STATUSES:
            return
        targets = list(run.target_snapshot_json.get("targets") or [])
        preflight_results = list(
            run.target_snapshot_json.get("preflight_results") or []
        )
        initialize_targets(session, run)
        finished_at = _now()
        fail_unfinished_targets(run, message, "executor_lost" if stale_before else reason_code, finished_at)
        results = run.results_document.get("targets") or []
        statuses = {int(result["vmid"]): str(result["status"]) for result in results if result.get("vmid") is not None}
        run.status = TeacherJudgeScriptRunStatus.failed
        run.progress_json = {
            "stage": "failed",
            "total": len(targets) + len(preflight_results),
            "done": len(results),
            "targets": target_progress(targets, statuses, results)
            + preflight_progress(preflight_results),
        }
        run.result_summary_json = {
            **_summary(results),
            "executor_error": message,
            "executor_reason": "executor_lost" if stale_before else reason_code,
            "preflight_failed": len(preflight_results),
        }
        run.finished_at = finished_at
        run.result_summary_json = {
            **run.result_summary_json,
            **_run_execution_summary(run, run.finished_at),
        }
        run.updated_at = run.finished_at
        session.add(run)
        artifact = session.get(TeacherJudgeScriptArtifact, run.artifact_id)
        if artifact is not None:
            _touch_judge_session(session, artifact)
        update_batch(session, run.run_batch_id)
        session.commit()


def _touch_judge_session(
    session: Session,
    artifact: TeacherJudgeScriptArtifact,
) -> None:
    if artifact.session_id is None:
        return
    judge_session = session.get(TeacherJudgeSession, artifact.session_id)
    if judge_session is None:
        return
    judge_session.last_activity_at = _now()
    judge_session.updated_at = judge_session.last_activity_at
    session.add(judge_session)


def _target_exception_reason(exc: BaseException) -> str:
    # 逾時／輸出過大只讓這一台失敗，訊息來自 SSH 層（含秒數或上限）
    if isinstance(exc, TargetExecutionError):
        return exc.reason_code
    if isinstance(exc, SSHAuthenticationError):
        return "ssh_authentication_failed"
    if isinstance(exc, TimeoutError):
        return "execution_timeout"
    if isinstance(exc, SSHOutputTooLargeError):
        return "output_too_large"
    return "executor_error"


@dataclass(frozen=True)
class _ExecutedTargets:
    results: list[dict[str, Any]]


def _execute_targets(
    run_id: uuid.UUID, *, stop_event: Event | None = None,
) -> _ExecutedTargets | None:
    """Own all synchronous target execution and its Sessions in one worker."""
    with Session(engine) as session:
        if stop_event is not None and stop_event.is_set():
            return None
        run, artifact = _load_run_and_artifact(
            session=session, run_id=run_id, for_update=True
        )
        if run.status != TeacherJudgeScriptRunStatus.pending:
            # 排隊期間已被回收（或已執行、已收尾）的 run 不再執行，也不覆寫它
            logger.warning(
                "Skipping Teacher Judge script run %s: status is already %s",
                run_id,
                run.status.value,
            )
            return None
        if artifact.status != TeacherJudgeScriptStatus.approved:
            run.status = TeacherJudgeScriptRunStatus.failed
            run.result_summary_json = {"error": "只有已核准的腳本可以執行。"}
            run.finished_at = _now()
            run.result_summary_json = {
                **run.result_summary_json,
                **_run_execution_summary(run, run.finished_at),
            }
            run.updated_at = _now()
            initialize_targets(session, run)
            fail_unfinished_targets(run, str(run.result_summary_json["error"]), "artifact_not_approved", run.finished_at)
            session.add(run)
            _touch_judge_session(session, artifact)
            update_batch(session, run.run_batch_id)
            session.commit()
            return None

        targets = list(run.target_snapshot_json.get("targets") or [])
        preflight_results = list(
            run.target_snapshot_json.get("preflight_results") or []
        )
        if not targets and not preflight_results:
            run.status = TeacherJudgeScriptRunStatus.failed
            run.result_summary_json = {"error": "執行目標數量不合法。"}
            run.finished_at = _now()
            run.result_summary_json = {
                **run.result_summary_json,
                **_run_execution_summary(run, run.finished_at),
            }
            run.updated_at = _now()
            session.add(run)
            _touch_judge_session(session, artifact)
            update_batch(session, run.run_batch_id)
            session.commit()
            return None

        statuses = {_target_vmid(target): "queued" for target in targets}
        run.status = TeacherJudgeScriptRunStatus.running
        run.started_at = run.started_at or _now()
        initialize_targets(session, run)
        session.add(run)
        update_batch(session, run.run_batch_id)
        session.commit()
        session.refresh(run)
        saved_result_keys: set[str] = set()

        def save_progress_incremental(
            *, stage: str, statuses: dict[int, str], done: int,
            results: list[dict[str, Any]],
            target_updates: dict[int, dict[str, Any]] | None = None,
        ) -> None:
            # 只把尚未存好的結果交給 _save_run_progress 存；results 仍傳全量，
            # 讓 progress_json 每次都帶齊每台的 reason_code。寫入失敗的
            # 目標不在回傳裡，下次存檔仍會再傳。
            new_results = [
                result for result in results
                if target_key(result) not in saved_result_keys
            ]
            stored = _save_run_progress(
                run_id=run_id,
                stage=stage,
                targets=targets,
                statuses=statuses,
                done=done,
                preflight_results=preflight_results,
                results=results,
                new_results=new_results,
                target_updates=target_updates,
            )
            if stored:
                saved_result_keys.update(stored)

        save_progress_incremental(
            stage="executing",
            statuses=statuses,
            done=len(preflight_results),
            results=[],
        )
        live_by_vmid = _live_running_by_vmid() if targets else {}

        # 先把 SSH 階段要用的值複製成區域變數：下面會 commit 並關掉這個
        # Session，SSH fan-out 期間不能佔著交易（PgBouncer transaction
        # pooling 下會一路釘住一條 server 連線）。
        script_content = artifact.script_content
        coverage = (artifact.policy_check_result_json or {}).get("coverage")
        expected_check_ids = (
            sorted({str(mapping["check_id"]) for mapping in (coverage.get("mappings") or [])
                    if isinstance(mapping, dict) and mapping.get("check_id")})
            if isinstance(coverage, dict) else None
        )
        run_timeout_seconds = script_run_timeout_seconds(artifact.rubric_snapshot_json)
        runtime_targets: list[dict[str, Any]] = []
        early_results: list[dict[str, Any]] = []
        for target in targets:
            if stop_event is not None and stop_event.is_set():
                session.commit()
                return None
            vmid = _target_vmid(target)
            try:
                runtime_target = _resolve_runtime_target(
                    session=session,
                    run=run,
                    target=target,
                    live_by_vmid=live_by_vmid,
                )
                runtime_targets.append(
                    {**runtime_target, "run_timeout_seconds": run_timeout_seconds,
                     "expected_check_ids": expected_check_ids}
                )
            except Exception as exc:
                statuses[vmid] = "failed"
                if isinstance(exc, TargetExecutionError):
                    reason_code = exc.reason_code
                else:
                    # 非預期的例外（DB、解密等）原本完全不寫 log，連例外
                    # 類別都遺失；str() 為空的例外（如 InvalidToken）還會
                    # 讓老師端看到空白訊息。
                    logger.error(
                        "Teacher Judge target resolution failed run=%s vmid=%s",
                        run_id, vmid, exc_info=True,
                    )
                    reason_code = "executor_error"
                failure = _target_failure(
                    target, str(exc) or type(exc).__name__, reason_code,
                )
                failure["failure_stage"] = "resolving_target"
                failure["timing"] = {"finished_at": _now().isoformat()}
                early_results.append(failure)
        # 收掉解析目標時開的交易（含 ensure_guest_os 只 flush 的補偵測結果）
        session.commit()

    save_progress_incremental(
        stage="executing",
        statuses=statuses,
        done=len(preflight_results) + len(early_results),
        results=early_results,
    )

    results = list(preflight_results) + early_results
    progress_lock = Lock()
    target_updates: dict[int, dict[str, Any]] = {}

    def mark_started(target: dict[str, Any]) -> None:
        with progress_lock:
            statuses[_target_vmid(target)] = "running"
            target_updates.setdefault(_target_vmid(target), {}).update(
                stage="preparing", started_at=_now(),
            )

    def mark_phase(target: dict[str, Any], stage: str) -> None:
        with progress_lock:
            target_updates.setdefault(_target_vmid(target), {})["stage"] = stage

    if runtime_targets:
        executor = _get_ssh_executor()
        remaining = iter(runtime_targets)
        pending: dict[Future[dict[str, Any]], dict[str, Any]] = {}
        # Include waiting behind this run's window as well as the shared pool.
        queued_at = perf_counter()
        queued_timestamp = _now()
        target_updates = {
            _target_vmid(target): {"stage": "queued", "queued_at": queued_timestamp}
            for target in runtime_targets
        }
        last_progress_at = queued_at

        def submit_next() -> bool:
            if stop_event is not None and stop_event.is_set():
                return False
            target = next(remaining, None)
            if target is None:
                return False
            future = executor.submit(
                _execute_scheduled_target,
                target={**target, "_on_phase": partial(mark_phase, target)},
                script_content=script_content,
                queued_at=queued_at,
                on_start=partial(mark_started, target),
                stop_event=stop_event,
            )
            pending[future] = target
            return True

        interrupted = False
        try:
            for _ in range(MAX_SSH_CONCURRENCY_PER_RUN):
                if not submit_next():
                    break
            while pending:
                if stop_event is not None and stop_event.is_set():
                    # 排隊中的 future 可以取消，執行中的 SSH 指令不行；
                    # 關掉這批 run 的 client 讓它們以例外結束，而不是
                    # 等到 run_timeout 才回來。
                    _close_active_ssh_clients(str(run_id))
                    for future in list(pending):
                        if future.cancel():
                            pending.pop(future)
                    if not pending:
                        break
                finished, _ = wait(
                    pending,
                    timeout=PROGRESS_UPDATE_INTERVAL_SECONDS,
                    return_when=FIRST_COMPLETED,
                )
                for future in finished:
                    target = pending.pop(future)
                    target_result = future.result()
                    results.append(target_result)
                    with progress_lock:
                        statuses[_target_vmid(target)] = str(target_result["status"])
                    submit_next()

                current = perf_counter()
                if current - last_progress_at >= PROGRESS_UPDATE_INTERVAL_SECONDS:
                    with progress_lock:
                        snapshot = dict(statuses)
                        updates = {key: dict(value) for key, value in target_updates.items()}
                    save_progress_incremental(
                        stage="executing",
                        statuses=snapshot,
                        done=len(results),
                        results=results,
                        target_updates=updates,
                    )
                    last_progress_at = current
        except BaseException:
            interrupted = True
            if stop_event is not None:
                stop_event.set()
            raise
        finally:
            # On coordinator failure, stop queued work and drain running SSH
            # before the caller marks failure; no progress may arrive afterward.
            if stop_event is not None and stop_event.is_set():
                _close_active_ssh_clients(str(run_id))
            running = [future for future in pending if not future.cancel()]
            wait(running)
            # A cancelled coordinator still saves successfully drained targets.
            if pending:
                for future in running:
                    if future.exception() is None:
                        result = future.result()
                        results.append(result)
                        statuses[_target_vmid(result)] = str(result["status"])
            if pending or interrupted or (stop_event is not None and stop_event.is_set() and results):
                try:
                    save_progress_incremental(
                        stage="finalizing",
                        statuses=statuses,
                        done=len(results),
                        results=results,
                        target_updates=target_updates,
                    )
                except Exception:
                    logger.exception("Unable to persist drained targets run=%s", run_id)

    if stop_event is not None and stop_event.is_set():
        return None
    results.sort(key=lambda item: int(item.get("vmid") or 0))
    save_progress_incremental(
        stage="finalizing",
        statuses=statuses,
        done=len(results),
        results=results,
        target_updates=target_updates,
    )
    return _ExecutedTargets(results=results)


def _save_results(run_id: uuid.UUID, results: list[dict[str, Any]]) -> None:
    with Session(engine) as session:
        run, artifact = _load_run_and_artifact(
            session=session, run_id=run_id, for_update=True
        )
        if run.status != TeacherJudgeScriptRunStatus.running:
            # 執行中途被回收成 failed：保留回收結果，不改回 completed
            logger.warning(
                "Discarding Teacher Judge script run %s results: status is already %s",
                run_id,
                run.status.value,
            )
            return
        targets = list(run.target_snapshot_json.get("targets") or [])
        preflight_results = list(
            run.target_snapshot_json.get("preflight_results") or []
        )
        statuses = {
            _target_vmid(result): str(result["status"])
            for result in results
            if result.get("vmid") is not None
        }
        finished_at = _now()
        initialize_targets(session, run)
        records = {row.target_key: row for row in run.target_records}
        for result in results:
            timing = result.get("timing")
            if isinstance(timing, dict) and timing.get("received_at"):
                timing["finalize_wait_seconds"] = seconds_between(
                    datetime.fromisoformat(timing["received_at"]), finished_at
                )
            row = records.get(target_key(result))
            if row is not None and row.status != "cancelled":
                try:
                    store_target_result(row, _result_with_safe_exit_code(result))
                except Exception:
                    logger.exception(
                        "Unable to store Teacher Judge target result run=%s vmid=%s",
                        run_id, result.get("vmid"),
                    )
                    continue
                row.timing_json = {**row.timing_json, "run_wait_seconds": seconds_between(row.finished_at, finished_at)}
        # results arrive already sorted by vmid from _execute_targets
        run.result_summary_json = {
            **_summary(results),
            **_run_execution_summary(run, finished_at),
        }
        run.progress_json = {
            "stage": "completed",
            "total": len(targets) + len(preflight_results),
            "done": len(results),
            "targets": target_progress(targets, statuses, results)
            + preflight_progress(preflight_results),
        }
        run.status = TeacherJudgeScriptRunStatus.completed
        run.finished_at = finished_at
        run.updated_at = finished_at
        session.add(run)
        _touch_judge_session(session, artifact)
        update_batch(session, run.run_batch_id)
        session.commit()


def _run_execution_summary(
    run: TeacherJudgeScriptRun, finished_at: datetime,
) -> dict[str, Any]:
    return {
        "ssh_concurrency_per_run": MAX_SSH_CONCURRENCY_PER_RUN,
        "ssh_concurrency_total": MAX_TOTAL_SSH_CONCURRENCY,
        "timing": {
            "queue_seconds": seconds_between(run.prepared_at or run.created_at, run.started_at),
            "preparation_seconds": seconds_between(run.created_at, run.prepared_at),
            "execution_seconds": seconds_between(run.started_at, finished_at),
            "total_seconds": seconds_between(run.created_at, finished_at),
        },
    }


async def _run_cancel_hook(on_cancel: Callable[[], None]) -> None:
    """Run a synchronous cancellation hook, surviving further cancels."""
    hook = asyncio.create_task(asyncio.to_thread(on_cancel))
    while not hook.done():
        try:
            await asyncio.shield(hook)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if not hook.cancelled() and hook.exception() is not None:
        exc = hook.exception()
        logger.error(
            "Teacher Judge cancellation hook failed: %s",
            exc, exc_info=(type(exc), exc, exc.__traceback__),
        )


async def _await_worker(
    worker: asyncio.Task[_WorkerResult], *, stop_event: Event | None = None,
    on_interrupt: Callable[[], None] | None = None,
) -> _WorkerResult:
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        if stop_event is not None:
            stop_event.set()
        if on_interrupt is not None:
            # 只關連線讓卡住的 SSH 儘早以例外結束；記失敗要等排空完，
            # 否則工作執行緒還在寫進度時就先把 run 標成 failed，兩邊
            # 會同時寫同一筆。記失敗由呼叫端在排空後處理。
            await _run_cancel_hook(on_interrupt)
        # Cancelling the coroutine cannot stop an SSH thread. Drain the worker
        # before returning so it cannot write progress after termination.
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not worker.cancelled():
            worker.exception()
        raise


async def _execute_script_run(run_id: uuid.UUID) -> None:
    stop_event = Event()

    def _interrupt_run() -> None:
        # 取消時先關連線、讓工作執行緒儘早結束；記失敗由
        # execute_script_run 在 _await_worker 排空後統一處理。
        _close_active_ssh_clients(str(run_id))

    collected = await _await_worker(
        asyncio.create_task(
            asyncio.to_thread(_execute_targets, run_id, stop_event=stop_event)
        ),
        stop_event=stop_event,
        on_interrupt=_interrupt_run,
    )
    if collected is None:
        return
    await _await_worker(
        asyncio.create_task(asyncio.to_thread(_save_results, run_id, collected.results)),
        on_interrupt=_interrupt_run,
    )


async def execute_script_run(run_id: uuid.UUID) -> None:
    """Background task entrypoint that always records executor-level failures."""
    try:
        await _execute_script_run(run_id)
    except asyncio.CancelledError:
        await _await_worker(
            asyncio.create_task(
                asyncio.to_thread(
                    mark_run_executor_failed,
                    run_id,
                    "執行流程已中斷；請檢查目標狀態後再重試。",
                    reason_code="executor_cancelled",
                )
            )
        )
        raise
    except Exception as exc:
        logger.exception("Teacher Judge script run executor failed run=%s", run_id)
        await _await_worker(
            asyncio.create_task(
                asyncio.to_thread(mark_run_executor_failed, run_id, str(exc))
            )
        )


def _batch_run_ids(run_batch_id: uuid.UUID) -> list[uuid.UUID]:
    with Session(engine) as session:
        rows = list(
            session.exec(
                select(TeacherJudgeScriptRun, TeacherJudgeScriptArtifact).join(
                    TeacherJudgeScriptArtifact,
                    col(TeacherJudgeScriptArtifact.id)
                    == col(TeacherJudgeScriptRun.artifact_id),
                ).where(
                    TeacherJudgeScriptRun.run_batch_id == run_batch_id
                )
            ).all()
        )
        class_ids = {artifact.teaching_class_id for _run, artifact in rows}
        node_order: dict[tuple[uuid.UUID, str], tuple[int, str]] = {}
        for class_id in class_ids:
            nodes = session.exec(
                select(TeachingClassMachineNode).where(
                    TeachingClassMachineNode.class_id == class_id
                )
            ).all()
            for node in nodes:
                node_order[(class_id, node.node_key)] = (
                    node.sort_order,
                    node.node_key,
                )
        rows.sort(
            key=lambda row: (
                node_order.get(
                    (
                        row[1].teaching_class_id,
                        str(row[1].target_node_key or ""),
                    ),
                    (10**9, str(row[1].target_node_key or "")),
                ),
                str(row[0].artifact_id),
            )
        )
        return [run.id for run, _artifact in rows]


def _prepare_script_run_batch(run_batch_id: uuid.UUID, *, stop_event: Event) -> None:
    from app.ai.teacher_judge.script_run_service import prepare_script_run_batch

    with Session(engine) as session:
        prepare_script_run_batch(session, run_batch_id, stop_event=stop_event)


def _batch_child_run_ids(run_batch_id: uuid.UUID) -> list[uuid.UUID]:
    """Fallback lookup by batch id only, without the ordering join."""
    with Session(engine) as session:
        return list(
            session.exec(
                select(TeacherJudgeScriptRun.id).where(
                    TeacherJudgeScriptRun.run_batch_id == run_batch_id
                )
            ).all()
        )


def _mark_run_batch_failed(run_batch_id: uuid.UUID, message: str) -> None:
    """Mark a batch that has no child runs to fail (no-op if already settled)."""
    with Session(engine) as session:
        batch = session.get(TeacherJudgeRunBatch, run_batch_id, with_for_update=True)
        if batch is None or batch.status not in {"pending", "running"}:
            return
        batch.status = "failed"  # type: ignore[assignment]
        batch.finished_at = _now()
        batch.updated_at = batch.finished_at
        batch.error_message = message[:4000]
        session.add(batch)
        session.commit()


async def _fail_batch_runs(
    run_batch_id: uuid.UUID,
    run_ids: list[uuid.UUID],
    message: str,
    *,
    reason_code: str,
) -> None:
    """Mark every child run failed; if ``run_ids`` is unknown, re-query by batch.

    Used from cancellation／exception handlers, so a failure of the first
    ``_batch_run_ids`` query must not leave children stuck in pending.
    """
    target_ids = list(run_ids)
    if not target_ids:
        try:
            target_ids = await _await_worker(asyncio.create_task(
                asyncio.to_thread(_batch_child_run_ids, run_batch_id)
            ))
        except Exception:
            logger.exception(
                "Teacher Judge batch child lookup failed batch=%s", run_batch_id,
            )
    for run_id in target_ids:
        await _await_worker(asyncio.create_task(asyncio.to_thread(
            mark_run_executor_failed, run_id, message, reason_code=reason_code,
        )))
    if not target_ids:
        # 沒有子 run 的批次（例如子 run 還沒建好就出錯）也要收尾，
        # 否則會一直停在 pending 等回收。
        await _await_worker(asyncio.create_task(asyncio.to_thread(
            _mark_run_batch_failed, run_batch_id, message,
        )))


async def execute_script_run_batch(run_batch_id: uuid.UUID) -> None:
    """Execute child runs sequentially so total SSH concurrency stays bounded."""

    run_ids: list[uuid.UUID] = []
    stop_event = Event()
    try:
        run_ids = await asyncio.to_thread(_batch_run_ids, run_batch_id)
        await _await_worker(asyncio.create_task(asyncio.to_thread(
            _prepare_script_run_batch, run_batch_id, stop_event=stop_event,
        )), stop_event=stop_event)
        for run_id in run_ids:
            await execute_script_run(run_id)
    except asyncio.CancelledError:
        await _fail_batch_runs(
            run_batch_id, run_ids,
            "整批執行流程已中斷。", reason_code="executor_cancelled",
        )
        raise
    except Exception:
        logger.exception("Teacher Judge batch preparation failed batch=%s", run_batch_id)
        await _fail_batch_runs(
            run_batch_id, run_ids,
            "批次前置處理失敗，請稍後重試。", reason_code="preparation_failed",
        )
