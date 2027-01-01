"""SSH 遠端執行服務

流程：
  1. 黑名單過濾（ssh_guard）
  2. 若 require_confirm=True → 產生 pending token，等待使用者確認
  3. 執行時由 _resolve_vm_info_from_db 直接查 DB 取 IP / SSH key
     （DB 無 IP 快取時才向 Proxmox 查即時 IP）
  4. paramiko SSH 連線並執行指令，回傳 SSHExecResult

設計重點：
  - 呼叫端（routes/ai_pve_log、pve_log.chat）一律傳入 DB session
  - pending token 存於內存 dict，TTL 5 分鐘（適合 dev 環境）
  - 使用 asyncio.to_thread 包裝同步 paramiko，不阻塞 event loop
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlmodel import Session

from app.ai.pve_log.config import settings
from app.ai.pve_log.guest_diagnostics import (
    ERROR_CODE_COMMAND_FAILED,
    ERROR_CODE_CONNECTION_FAILED,
    ERROR_CODE_PROBE_TIMEOUT,
    ERROR_CODE_RESOLVE_FAILED,
    GuestProbe,
    ProbeResult,
    redact_sensitive_text,
)
from app.ai.pve_log.schemas import SSHConfirmRequest, SSHExecRequest, SSHExecResult
from app.ai.pve_log.ssh_guard import check_command
from app.core.db import end_read_transaction, engine, run_db_in_threadpool
from app.core.i18n import t
from app.core.security import decrypt_value
from app.infrastructure.ssh import create_key_client
from app.repositories import resource as resource_repo
from app.services.proxmox import proxmox_service
from app.services.user import audit_service

logger = logging.getLogger(__name__)

# 稽核只留指令開頭，長指令（heredoc、base64 blob）不該把整包塞進 audit_logs
_AUDIT_COMMAND_CHARS = 200

# ---------------------------------------------------------------------------
# 稽核
# ---------------------------------------------------------------------------


def _log_ssh_audit(
    *,
    session: Session | None,
    requester_id: uuid.UUID | None,
    vmid: int,
    ssh_user: str,
    command: str,
    blocked: bool,
    confirmed: bool,
    outcome: str,
) -> None:
    """把 AI 代打的 SSH 指令寫進稽核。

    模型可以在別人的機器上跑指令，事後一定要查得到「誰、在哪台、跑了什麼、
    有沒有經過人工確認」。沒有 session 時（僅單元測試）不寫稽核。
    稽核寫失敗不影響執行結果，但要留下痕跡。
    """
    if session is None:
        return
    details = (
        f"vmid={vmid} ssh_user={ssh_user} confirmed={confirmed} "
        f"outcome={outcome} command={command[:_AUDIT_COMMAND_CHARS]!r}"
    )
    try:
        audit_service.log_action(
            session=session,
            user_id=requester_id,
            vmid=vmid,
            action="ai_ssh_exec_blocked" if blocked else "ai_ssh_exec",
            details=details,
        )
        # log_action 的 commit 後還會 refresh，SELECT 又開了一筆讀取交易；
        # 不結束的話，SSH 執行期間連線會一直 idle in transaction。
        end_read_transaction(session)
    except Exception:
        session.rollback()
        logger.error("SSH 稽核寫入失敗 vmid=%s", vmid, exc_info=True)


async def _log_ssh_audit_async(
    *,
    session: Session | None,
    requester_id: uuid.UUID | None,
    vmid: int,
    ssh_user: str,
    command: str,
    blocked: bool,
    confirmed: bool,
    outcome: str,
) -> None:
    """把稽核寫入移交 worker thread，避免在 event loop 上做同步 DB 寫入。

    同一個 session 依序交給 threadpool 執行（``run_db_in_threadpool`` 會
    鎖住取消、等寫入完成），不會與 loop 上的其他 DB 操作並行使用。
    """
    await run_db_in_threadpool(
        _log_ssh_audit,
        session=session,
        requester_id=requester_id,
        vmid=vmid,
        ssh_user=ssh_user,
        command=command,
        blocked=blocked,
        confirmed=confirmed,
        outcome=outcome,
    )


# ---------------------------------------------------------------------------
# Pending token 暫存（內存，TTL 5 分鐘）
# ---------------------------------------------------------------------------

_PENDING_TTL = 300  # 秒
_MAX_OUTPUT_CHARS = 16 * 1024
# ssh_exec 讀取時保留的原始位元組上限（超過部分只 drain 不保留）。
_MAX_EXEC_OUTPUT_BYTES = 256 * 1024
_pending_store: dict[str, dict[str, Any]] = {}  # token → {request, created_at}
_completed_store: dict[str, dict[str, Any]] = {}


def _store_pending(
    req: SSHExecRequest,
    *,
    allowed_vmids: set[int] | None = None,
    requester_id: uuid.UUID | None = None,
    scope_type: str | None = None,
    scope_id: uuid.UUID | None = None,
    requested_ssh_user: str | None = None,
    ssh_user_auto_resolved: bool = False,
) -> str:
    """儲存待確認請求，回傳 token。"""
    token = str(uuid.uuid4())
    _pending_store[token] = {
        "request": req,
        "created_at": time.monotonic(),
        "allowed_vmids": set(allowed_vmids) if allowed_vmids is not None else None,
        "requester_id": requester_id,
        "scope_type": scope_type,
        "scope_id": scope_id,
        # requested_ssh_user 是模型原始要求的帳號（自動解析前），
        # request.ssh_user 是確認視窗看到、實際登入要用的帳號；
        # 接續歷史驗證仍比對原始要求，解析出的帳號由執行時的
        # 重新解析比對把關，兩邊都不可只比其中一個。
        "requested_ssh_user": requested_ssh_user
        if requested_ssh_user is not None
        else req.ssh_user,
        "ssh_user_auto_resolved": ssh_user_auto_resolved,
    }
    _cleanup_expired()
    return token


def _pop_pending(token: str) -> dict[str, Any] | None:
    """取出待確認請求（同時從 store 移除）。"""
    _cleanup_expired()
    return _pending_store.pop(token, None)


def _peek_pending(token: str) -> dict[str, Any] | None:
    _cleanup_expired()
    return _pending_store.get(token)


def bind_pending_tool_call(token: str, tool_call_id: str) -> bool:
    """Bind a pending confirmation token to the assistant tool-call id."""
    entry = _peek_pending(token)
    if entry is None or not tool_call_id:
        return False
    entry["tool_call_id"] = tool_call_id
    return True


def _store_completed(
    token: str,
    *,
    entry: dict[str, Any],
    result: SSHExecResult,
) -> None:
    _completed_store[token] = {
        "token": token,
        "created_at": time.monotonic(),
        "request": entry.get("request"),
        "tool_call_id": entry.get("tool_call_id"),
        "requester_id": entry.get("requester_id"),
        "scope_type": entry.get("scope_type"),
        "scope_id": entry.get("scope_id"),
        "allowed_vmids": entry.get("allowed_vmids"),
        "requested_ssh_user": entry.get("requested_ssh_user"),
        "ssh_user_auto_resolved": entry.get("ssh_user_auto_resolved", False),
        "result": result.model_dump(mode="json"),
        "consumed": False,
    }


def peek_completed_confirmation(token: str) -> dict[str, Any] | None:
    """Read a just-consumed confirmation result for one history continuation."""
    _cleanup_expired()
    return _completed_store.get(token)


def consume_completed_confirmation(token: str) -> dict[str, Any] | None:
    """Mark a confirmation result as consumed after history validation."""
    _cleanup_expired()
    entry = _completed_store.get(token)
    if entry is None or entry.get("consumed"):
        return None
    entry["consumed"] = True
    return entry


def find_completed_confirmation_by_tool_call(
    tool_call_id: str,
) -> dict[str, Any] | None:
    """Find a confirmation record by its immutable assistant tool-call id."""
    _cleanup_expired()
    for entry in _completed_store.values():
        if entry.get("tool_call_id") == tool_call_id:
            return entry
    return None


def _cleanup_expired() -> None:
    now = time.monotonic()
    expired = [k for k, v in _pending_store.items() if now - v["created_at"] > _PENDING_TTL]
    for k in expired:
        _pending_store.pop(k, None)
    completed_expired = [
        k for k, v in _completed_store.items()
        if now - v["created_at"] > _PENDING_TTL
    ]
    for k in completed_expired:
        _completed_store.pop(k, None)


# ---------------------------------------------------------------------------
# SSH 執行（同步，供 asyncio.to_thread 包裝）
# ---------------------------------------------------------------------------


class _SSHCommandTimeoutError(Exception):
    """指令已送出，但超過總時限仍未執行完；實際結果不明。"""


def _ssh_exec_sync(
    host: str,
    port: int,
    username: str,
    private_key_pem: str,
    command: str,
    timeout: int,
) -> tuple[int, str, str]:
    """建立 SSH 連線並執行指令，回傳 (exit_code, stdout, stderr)。

    使用 infrastructure 共用的 create_key_client：
    首次連線記錄 host key（trust-on-first-use），之後 key 變更會拒絕連線。

    必須先把 stdout/stderr 讀到 EOF 再等 exit status：paramiko 只在應用端
    讀取時才放大 channel window，輸出超過 window（約 2 MB）時若先呼叫
    recv_exit_status()，遠端會卡在寫入、exit status 永遠不會到，worker
    thread 與 SSH 連線就此洩漏。stdout 與 stderr 輪流讀：先把 stdout 讀到
    EOF，stderr 一多就塞滿 window，遠端卡在寫 stderr、這端卡在等 stdout，
    兩邊互相等待。讀取時只保留前 _MAX_EXEC_OUTPUT_BYTES，其餘持續 drain
    掉；``timeout`` 是整支指令的總時限（以 time.monotonic() 計算），不是
    單次讀取的閒置時間：超過就關掉 channel 並拋 _SSHCommandTimeoutError，
    呼叫端回傳明確的逾時錯誤與 exit_code=-1（連線階段的逾時不算在內，
    照一般連線失敗處理）。保留的位元組遠多於最終回傳的 _MAX_OUTPUT_CHARS，
    被截斷時 _redact_and_truncate 一定也會標記 truncated。
    """
    client = create_key_client(
        host,
        port,
        username,
        private_key_pem,
        timeout=timeout,
    )
    deadline = time.monotonic() + timeout
    try:
        _, stdout, stderr = client.exec_command(command, timeout=timeout)
        try:
            out_text, _, err_text, _ = _collect_interleaved(
                stdout,
                stderr,
                max_bytes=_MAX_EXEC_OUTPUT_BYTES,
                deadline=deadline,
            )
        except TimeoutError as exc:
            raise _SSHCommandTimeoutError from exc
        exit_code = stdout.channel.recv_exit_status()
        return exit_code, out_text, err_text
    finally:
        client.close()


def _redact_and_truncate(value: str) -> tuple[str, bool]:
    """遮蔽敏感資訊（與 guest 診斷共用同一套規則）後截斷到 _MAX_OUTPUT_CHARS。"""
    redacted = redact_sensitive_text(value)
    if len(redacted) <= _MAX_OUTPUT_CHARS:
        return redacted, False
    return redacted[:_MAX_OUTPUT_CHARS] + "\n...[truncated]", True


# ---------------------------------------------------------------------------
# Server-owned guest probe batch runner（供 get_guest_diagnostic_summary 使用）
# ---------------------------------------------------------------------------


class _LimitedBuffer:
    """只保留前 max_bytes 個位元組，其餘 drain 掉；最後一次解碼。"""

    def __init__(self, max_bytes: int) -> None:
        self._max_bytes = max_bytes
        self._buf = bytearray()
        self.truncated = False

    def append(self, data: bytes) -> None:
        if not data or self.truncated:
            return
        room = self._max_bytes - len(self._buf)
        if len(data) <= room:
            self._buf.extend(data)
            return
        if room > 0:
            self._buf.extend(data[:room])
        self.truncated = True

    def text(self) -> str:
        # 先累積位元組、讀完再一次解碼：UTF-8 多位元組字元跨在區塊邊界上時，
        # 逐塊解碼會把前後兩段都變成 U+FFFD。
        return bytes(self._buf).decode(errors="replace")


def _channel_finished(channel: Any) -> bool:
    """EOF 已到、緩衝清空且結束碼就緒（比照 infrastructure/ssh/client.py）。"""
    if not (channel.eof_received or channel.closed):
        return False
    if channel.recv_ready() or channel.recv_stderr_ready():
        return False
    return bool(channel.exit_status_ready())


def _collect_interleaved(
    stdout: Any, stderr: Any, *, max_bytes: int, deadline: float
) -> tuple[str, bool, str, bool]:
    """輪流讀 stdout／stderr 到 EOF，各自最多保留 max_bytes。

    超過 max_bytes 只 drain 不保留，仍讀到 EOF 或總時限 ``deadline``
    （time.monotonic()）。到期就關掉 channel 並拋 TimeoutError，避免持續
    輸出的指令（ping、yes）把 worker thread 與 SSH 連線永遠佔住。stderr
    參數只為呼叫端對稱寫法保留，實際資料一律經 stdout.channel 讀取
    （paramiko 的 stdout／stderr 共用同一個 channel）。
    """
    del stderr
    channel = stdout.channel
    out_buf = _LimitedBuffer(max_bytes)
    err_buf = _LimitedBuffer(max_bytes)
    delay = 0.005
    try:
        while True:
            received = False
            if channel.recv_ready():
                out_buf.append(channel.recv(65536))
                received = True
            if channel.recv_stderr_ready():
                err_buf.append(channel.recv_stderr(65536))
                received = True
            if not received and _channel_finished(channel):
                return (
                    out_buf.text(),
                    out_buf.truncated,
                    err_buf.text(),
                    err_buf.truncated,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("SSH command deadline exceeded")
            if received:
                delay = 0.005
                continue
            time.sleep(min(delay, remaining))
            delay = min(delay * 2, 0.05)
    except BaseException:
        # 逾時或讀取失敗時遠端可能還在跑；關掉 channel，別讓它繼續佔著連線。
        channel.close()
        raise


def _is_root_login_refusal(text: str) -> bool:
    """cloud-init 對 root 登入的拒絕訊息（應改用 ciuser 登入）。"""
    return "please login as the user" in text.lower()


def _execute_single_probe(client: Any, probe: GuestProbe) -> ProbeResult:
    deadline = time.monotonic() + probe.exec_timeout
    try:
        _, stdout_ch, stderr_ch = client.exec_command(
            probe.command, timeout=probe.exec_timeout
        )
        stdout, stdout_truncated, stderr, stderr_truncated = _collect_interleaved(
            stdout_ch,
            stderr_ch,
            max_bytes=probe.max_output_bytes,
            deadline=deadline,
        )
        if _is_root_login_refusal(stdout) or _is_root_login_refusal(stderr):
            # 非 0 且有 stdout 會被當成 partial、再被 parser 解析成假資料；
            # root 拒絕訊息不是 probe 的輸出，直接標成失敗。
            return ProbeResult(name=probe.name, error_code=ERROR_CODE_COMMAND_FAILED)
        exit_code = stdout_ch.channel.recv_exit_status()
        return ProbeResult(
            name=probe.name,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            truncated=stdout_truncated or stderr_truncated,
        )
    except TimeoutError:
        logger.warning("Guest probe %s 執行逾時", probe.name)
        return ProbeResult(name=probe.name, error_code=ERROR_CODE_PROBE_TIMEOUT)
    except Exception as exc:
        logger.warning("Guest probe %s 執行失敗：%s", probe.name, exc)
        return ProbeResult(name=probe.name, error_code=ERROR_CODE_COMMAND_FAILED)


def _probe_command_for_user(probe: GuestProbe, ssh_user: str) -> str:
    """非 root 登入時，系統層 probe 以 sudo -n 執行；root 不加前綴。"""
    if ssh_user != "root" and probe.requires_privilege:
        return f"sudo -n -- {probe.command}"
    return probe.command


def _run_probe_batch_sync(
    host: str,
    private_key_pem: str,
    probes: Sequence[GuestProbe],
    *,
    connect_timeout: int,
    ssh_user: str,
    ssh_port: int,
) -> dict[str, ProbeResult]:
    """一次 SSH connection 逐項執行固定 probes（同步，供 to_thread 包裝）。"""
    client = create_key_client(
        host,
        ssh_port,
        ssh_user,
        private_key_pem,
        timeout=connect_timeout,
    )
    try:
        return {
            probe.name: _execute_single_probe(
                client,
                # 以 sudo 執行的 probe 仍以原 probe 身分回傳結果。
                GuestProbe(
                    name=probe.name,
                    command=_probe_command_for_user(probe, ssh_user),
                    max_output_bytes=probe.max_output_bytes,
                    exec_timeout=probe.exec_timeout,
                    requires_privilege=probe.requires_privilege,
                ),
            )
            for probe in probes
        }
    finally:
        client.close()


def _resolve_guest_ssh_user(vmid: int) -> str:
    """依機器類型決定 Guest 診斷的登入帳號（同步 PVE 查詢，須在 worker thread）。

    LXC 固定 root；VM 讀 cloud-init 的 ciuser。平台新建的 Linux VM 帳號
    一定不是 root，拿 root 登入只會被 cloud-init 的強制指令拒絕。
    查不到 ciuser 或機器不存在時拋錯，呼叫端改回 resolveFailed，
    不可退回 root 猜登入。
    """
    info = proxmox_service.find_resource(vmid)
    resource_type = str(info.get("type") or "")
    if resource_type == "lxc":
        return "root"
    if resource_type != "qemu":
        raise RuntimeError(f"VMID={vmid} 的資源類型未知：{resource_type!r}")
    node = str(info.get("node") or "")
    if not node:
        raise RuntimeError(f"VMID={vmid} 沒有節點資訊，無法讀取 ciuser")
    ciuser = proxmox_service.get_config(node, vmid, "qemu").get("ciuser")
    if not ciuser:
        raise RuntimeError(f"VMID={vmid} 沒有 cloud-init 的 ciuser")
    return str(ciuser)


def _is_default_ssh_user(ssh_user: str) -> bool:
    return ssh_user == getattr(settings, "ssh_default_user", "root")


async def _resolve_auto_ssh_user(req: SSHExecRequest) -> SSHExecRequest:
    """未指定帳號（或就是預設帳號）時，依機器類型解析實際登入帳號。

    待確認與實際執行共用這一支解析：確認視窗看到的帳號與登入用的
    帳號必須是同一次解析的結果，不可待確認顯示預設帳號、執行時
    才換成 ciuser。明確指定的帳號不解析，原樣保留。
    """
    if not _is_default_ssh_user(req.ssh_user):
        return req
    return req.model_copy(
        update={
            "ssh_user": await asyncio.to_thread(_resolve_guest_ssh_user, req.vmid)
        }
    )


def _probe_audit_status(result: ProbeResult) -> str:
    """單一 probe 在稽核裡的狀態：只留結果代碼，不留輸出內容。"""
    if result.error_code:
        return result.error_code
    if result.exit_code not in (None, 0):
        return f"exit_code={result.exit_code}"
    return "ok"


def _guest_diagnostic_outcome(results: Mapping[str, ProbeResult]) -> str:
    if not results or all(
        _probe_audit_status(result) == "ok" for result in results.values()
    ):
        return "success"
    if all(
        _probe_audit_status(result) != "ok" for result in results.values()
    ):
        return "failed"
    return "partial"


def _log_guest_diagnostic_audit_sync(
    *,
    requester_id: uuid.UUID | None,
    vmid: int,
    ssh_user: str,
    results: Mapping[str, ProbeResult],
    outcome: str | None = None,
) -> None:
    """Guest 診斷批次寫一筆稽核（同步，須在 worker thread 執行）。

    稽核用獨立的短交易寫入並提交：不能用呼叫端的 session，否則
    log_action 的 commit 會把呼叫端尚未提交的交易一起送出，寫入
    失敗時 rollback 也會把呼叫端的修改丟掉。寫入失敗只回滾這個
    短交易並記 ERROR，診斷結果照常回傳。
    """
    details_parts = [f"vmid={vmid}"]
    if ssh_user:
        details_parts.append(f"ssh_user={ssh_user}")
    details_parts.append(
        f"outcome={outcome if outcome is not None else _guest_diagnostic_outcome(results)}"
    )
    details_parts.append(f"probes={','.join(results)}")
    details_parts.append(
        "probe_statuses="
        + ",".join(
            f"{name}:{_probe_audit_status(result)}"
            for name, result in results.items()
        )
    )
    try:
        with Session(engine) as audit_session:
            try:
                audit_service.log_action(
                    session=audit_session,
                    user_id=requester_id,
                    vmid=vmid,
                    action="ai_guest_diagnostic",
                    details=" ".join(details_parts),
                )
            except Exception:
                audit_session.rollback()
                raise
    except Exception:
        logger.error("Guest 診斷稽核寫入失敗 vmid=%s", vmid, exc_info=True)


async def _log_guest_diagnostic_audit(
    *,
    requester_id: uuid.UUID | None,
    vmid: int,
    ssh_user: str,
    results: Mapping[str, ProbeResult],
    outcome: str | None = None,
) -> None:
    """把 Guest 診斷稽核寫入移交 worker thread，避免在 event loop 上做同步 DB 寫入。"""
    await run_db_in_threadpool(
        _log_guest_diagnostic_audit_sync,
        requester_id=requester_id,
        vmid=vmid,
        ssh_user=ssh_user,
        results=results,
        outcome=outcome,
    )


async def run_guest_probe_batch(
    vmid: int,
    probes: Sequence[GuestProbe],
    *,
    session: Session | None = None,
    allowed_vmids: set[int] | None = None,
    requester_id: uuid.UUID | None = None,
) -> dict[str, ProbeResult]:
    """Server-owned guest 診斷 probe 批次執行。

    模型不可控：probes 由後端固定產生，SSH user/port 由後端決定，
    IP 與金鑰沿用既有授權解析。單一 probe 失敗不影響其他 probe。
    每批執行（包含解析與連線失敗）寫一筆稽核，稽核寫入失敗不影響結果。
    """
    if allowed_vmids is not None and vmid not in allowed_vmids:
        raise ValueError(t("pveLog.scopeRestricted"))
    ssh_user = ""
    try:
        # 登入帳號依機器類型決定（LXC root、VM 的 ciuser），查不到就
        # 視為解析失敗，不可用 root 猜登入。
        ssh_user = await asyncio.to_thread(_resolve_guest_ssh_user, vmid)
        host, private_key = await _resolve_vm_credentials(vmid, session=session)
    except Exception as exc:
        logger.error("Guest probe VMID=%s 解析失敗：%s", vmid, exc)
        results = {
            probe.name: ProbeResult(
                name=probe.name, error_code=ERROR_CODE_RESOLVE_FAILED
            )
            for probe in probes
        }
        await _log_guest_diagnostic_audit(
            requester_id=requester_id,
            vmid=vmid,
            ssh_user=ssh_user,
            results=results,
        )
        return results
    logger.info(
        "Guest probe batch vmid=%s host=%s probes=%s", vmid, host, len(probes)
    )
    try:
        results = await asyncio.to_thread(
            _run_probe_batch_sync,
            host,
            private_key,
            probes,
            connect_timeout=settings.ssh_timeout,
            ssh_user=ssh_user,
            ssh_port=22,
        )
    except asyncio.CancelledError:
        # 呼叫端逾時取消時 worker thread 仍可能已登入並繼續讀資料；
        # except Exception 接不到 CancelledError，先留一筆取消稽核再重新拋出。
        # 只記 probe 名稱與狀態，不含任何輸出內容。
        cancelled_results = {
            probe.name: ProbeResult(name=probe.name, error_code="cancelled")
            for probe in probes
        }
        await _log_guest_diagnostic_audit(
            requester_id=requester_id,
            vmid=vmid,
            ssh_user=ssh_user,
            results=cancelled_results,
            outcome="cancelled",
        )
        raise
    except Exception as exc:
        logger.error("Guest probe batch VMID=%s 連線失敗：%s", vmid, exc)
        results = {
            probe.name: ProbeResult(
                name=probe.name, error_code=ERROR_CODE_CONNECTION_FAILED
            )
            for probe in probes
        }
        await _log_guest_diagnostic_audit(
            requester_id=requester_id,
            vmid=vmid,
            ssh_user=ssh_user,
            results=results,
        )
        return results
    await _log_guest_diagnostic_audit(
        requester_id=requester_id,
        vmid=vmid,
        ssh_user=ssh_user,
        results=results,
    )
    return results


# ---------------------------------------------------------------------------
# VM 連線資訊解析（DB 查詢）
# ---------------------------------------------------------------------------

def _lookup_live_ip(vmid: int) -> str | None:
    """向 Proxmox 查 VM 即時 IP（阻塞 HTTP／guest agent，須在 worker thread 執行）。"""
    try:
        vm_info = proxmox_service.find_resource(vmid)
        vm_node = str(vm_info.get("node") or "")
        vm_type = str(vm_info.get("type") or "")
        if vm_node and vm_type in {"qemu", "lxc"}:
            live_ip = proxmox_service.get_ip_address(vm_node, vmid, vm_type)
            return str(live_ip).strip() if live_ip else None
    except Exception as exc:
        logger.warning("VMID=%s 即時 IP 解析失敗：%s", vmid, exc)
    return None


def _cache_live_ip(vmid: int, live_ip: str) -> None:
    """把即時 IP 寫回快取並 commit，請求結束才不會被回滾丟掉。

    ``update_ip_address`` 只 flush，寫入用獨立的短交易提交：不能用
    呼叫端的 session commit／rollback，否則會把呼叫端尚未提交的修改
    一起送出或丟掉。寫入失敗只回滾這個短交易，呼叫端仍能用即時 IP。
    """
    try:
        with Session(engine) as cache_session:
            try:
                resource_repo.update_ip_address(
                    session=cache_session,
                    vmid=vmid,
                    ip_address=live_ip,
                )
                cache_session.commit()
            except Exception:
                cache_session.rollback()
                raise
    except Exception:
        logger.warning(
            "更新 VMID=%s IP 快取失敗（ip=%s）",
            vmid,
            live_ip,
            exc_info=True,
        )


def _resolve_vm_info_sync(session: Session, vmid: int) -> tuple[str, str]:
    """同步取得 VM IP 與 SSH private key（須在 worker thread 執行）。

    回傳 (host_ip, private_key_pem)。取完後呼叫 ``end_read_transaction``
    結束讀取交易（快取寫入已在 ``_cache_live_ip`` 內 commit），讓後續
    SSH／probe 與模型呼叫的 await 期間不佔住 DB 連線。加密金鑰在結束交易
    前先取出成區域變數，避免交易結束後再讀 ORM 物件屬性。沒有快取 IP 時，
    向 Proxmox 查即時 IP 前也要先結束讀取交易，否則即時查詢期間連線被
    佔住，``_cache_live_ip`` 還會再取一條，兩條同時被佔住。
    """
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if not resource:
        end_read_transaction(session)
        raise RuntimeError(t("pveLog.vmNotRegistered", vmid=vmid))
    encrypted_key = resource.ssh_private_key_encrypted

    host = (resource_repo.get_cached_ip_address(session=session, vmid=vmid) or "").strip()
    if not host:
        # 對齊 /resources/{vmid} 行為：DB 無快取時，向 Proxmox 取即時 IP。
        end_read_transaction(session)
        live_ip = _lookup_live_ip(vmid)
        if live_ip:
            host = live_ip
            _cache_live_ip(vmid, live_ip)

    if not host:
        end_read_transaction(session)
        raise RuntimeError(t("pveLog.noIpAddressCached", vmid=vmid))
    if not encrypted_key:
        end_read_transaction(session)
        raise RuntimeError(t("pveLog.sshKeyNotRegistered", vmid=vmid))
    end_read_transaction(session)
    return host, decrypt_value(encrypted_key)


async def _resolve_vm_info_from_db(session: Session, vmid: int) -> tuple[str, str]:
    """從資料庫取得 VM IP 與 SSH private key。

    DB 查詢與 Proxmox 即時 IP 查詢都是阻塞 I/O，一律經
    ``run_db_in_threadpool`` 依序移交 worker thread，event loop 不會被
    佔住；交易也在同步工作結束前釋放，後續 SSH 等待不再 idle in
    transaction。
    """
    return await run_db_in_threadpool(_resolve_vm_info_sync, session, vmid)


async def _resolve_vm_credentials(vmid: int, *, session: Session | None) -> tuple[str, str]:
    """取得 VM 的 (host_ip, private_key_pem)；一律走 DB 查詢。

    production 呼叫端都會傳入 session；沒有 session 表示呼叫端接錯，直接報錯
    （由 _do_exec／run_guest_probe_batch 轉成錯誤結果）。
    """
    if session is None:
        raise RuntimeError("SSH 連線資訊解析需要 DB session")
    return await _resolve_vm_info_from_db(session, vmid)


# ---------------------------------------------------------------------------
# 主要公開函式
# ---------------------------------------------------------------------------

async def ssh_exec(
    req: SSHExecRequest,
    *,
    session: Session | None = None,
    allowed_vmids: set[int] | None = None,
    requester_id: uuid.UUID | None = None,
    scope_type: str | None = None,
    scope_id: uuid.UUID | None = None,
) -> SSHExecResult:
    """SSH 執行主入口。

    呼叫端透過 SSHExecRequest.require_confirm 控制是否需要二次確認：
    - False（預設）：直接執行
    - True：回傳 pending=True + confirm_token，等待 /ssh/confirm 確認
    """
    # ── 層一：黑名單過濾 ──────────────────────────────────────────────────
    guard = check_command(req.command)
    if not guard.allowed:
        logger.warning("指令被黑名單攔截 vmid=%s cmd=%r reason=%s", req.vmid, req.command, guard.reason)
        await _log_ssh_audit_async(
            session=session,
            requester_id=requester_id,
            vmid=req.vmid,
            ssh_user=req.ssh_user,
            command=req.command,
            blocked=True,
            confirmed=False,
            outcome=f"guard:{guard.reason}",
        )
        return SSHExecResult(
            vmid=req.vmid,
            host="",
            ssh_user=req.ssh_user,
            command=req.command,
            blocked=True,
            block_reason=guard.reason,
        )

    if allowed_vmids is not None and req.vmid not in allowed_vmids:
        await _log_ssh_audit_async(
            session=session,
            requester_id=requester_id,
            vmid=req.vmid,
            ssh_user=req.ssh_user,
            command=req.command,
            blocked=True,
            confirmed=False,
            outcome="scope_restricted",
        )
        return SSHExecResult(
            vmid=req.vmid,
            host="",
            ssh_user=req.ssh_user,
            command=req.command,
            blocked=True,
            block_reason=t("pveLog.scopeRestricted"),
        )

    # ── 層二：執行前確認（AI 呼叫時） ────────────────────────────────────
    if req.require_confirm:
        # 待確認前先解析出實際登入帳號：管理員確認的帳號必須就是
        # 之後登入用的帳號，解析失敗就不要產生待確認項目。
        try:
            effective_req = await _resolve_auto_ssh_user(req)
        except Exception as exc:
            logger.error("SSH 待確認帳號解析失敗 vmid=%s: %s", req.vmid, exc)
            await _log_ssh_audit_async(
                session=session,
                requester_id=requester_id,
                vmid=req.vmid,
                ssh_user=req.ssh_user,
                command=req.command,
                blocked=False,
                confirmed=False,
                outcome=f"ssh_user_resolve_failed:{type(exc).__name__}",
            )
            return SSHExecResult(
                vmid=req.vmid,
                host="",
                ssh_user=req.ssh_user,
                command=req.command,
                error=str(exc) or type(exc).__name__,
            )
        token = _store_pending(
            effective_req,
            allowed_vmids=allowed_vmids,
            requester_id=requester_id,
            scope_type=scope_type,
            scope_id=scope_id,
            requested_ssh_user=req.ssh_user,
            ssh_user_auto_resolved=_is_default_ssh_user(req.ssh_user),
        )
        logger.info(
            "SSH 待確認 vmid=%s cmd=%r token=%s", req.vmid, req.command, token
        )
        return SSHExecResult(
            vmid=req.vmid,
            host="",
            ssh_user=effective_req.ssh_user,
            command=req.command,
            pending=True,
            confirm_token=token,
        )

    return await _do_exec(
        req,
        session=session,
        allowed_vmids=allowed_vmids,
        requester_id=requester_id,
        confirmed=False,
    )


async def confirm_exec(
    confirm_req: SSHConfirmRequest,
    *,
    session: Session | None = None,
    requester_id: uuid.UUID | None = None,
    scope_type: str | None = None,
    scope_id: uuid.UUID | None = None,
    allowed_vmids: set[int] | None = None,
) -> SSHExecResult:
    """處理使用者確認（允許 or 拒絕）。"""
    token = confirm_req.token or confirm_req.confirm_token
    if not token:
        return SSHExecResult(
            vmid=0,
            host="",
            ssh_user="",
            command="",
            error=t("pveLog.missingConfirmToken"),
        )
    entry = _peek_pending(token)
    if entry is None:
        return SSHExecResult(
            vmid=0,
            host="",
            ssh_user="",
            command="",
            error=t("pveLog.confirmTokenInvalid"),
        )
    req = entry["request"]
    stored_vmids = entry.get("allowed_vmids")
    if (
        entry.get("requester_id") != requester_id
        or entry.get("scope_type") != scope_type
        or entry.get("scope_id") != scope_id
        or (
            allowed_vmids is not None
            and stored_vmids is not None
            and set(allowed_vmids) != set(stored_vmids)
        )
    ):
        return SSHExecResult(
            vmid=req.vmid,
            command=req.command,
            error=t("pveLog.confirmTokenScopeMismatch"),
        )
    # Only a successfully re-authorized caller may consume the one-time token.
    entry = _pop_pending(token)
    if entry is None:
        return SSHExecResult(
            vmid=req.vmid,
            command=req.command,
            error=t("pveLog.confirmTokenInvalid"),
        )
    allowed_vmids = stored_vmids

    def _completed(result: SSHExecResult) -> SSHExecResult:
        _store_completed(token, entry=entry, result=result)
        return result

    if not confirm_req.approved:
        logger.info("使用者拒絕執行 vmid=%s cmd=%r", req.vmid, req.command)
        await _log_ssh_audit_async(
            session=session,
            requester_id=requester_id,
            vmid=req.vmid,
            ssh_user=req.ssh_user,
            command=req.command,
            blocked=True,
            confirmed=False,
            outcome="user_rejected",
        )
        return _completed(SSHExecResult(
            vmid=req.vmid,
            host="",
            ssh_user=req.ssh_user,
            command=req.command,
            error=t("pveLog.userRejected"),
        ))

    override_command = (confirm_req.command or "").strip()
    if override_command:
        guard = check_command(override_command)
        if not guard.allowed:
            logger.warning(
                "使用者覆寫指令被黑名單攔截 vmid=%s cmd=%r reason=%s",
                req.vmid,
                override_command,
                guard.reason,
            )
            await _log_ssh_audit_async(
                session=session,
                requester_id=requester_id,
                vmid=req.vmid,
                ssh_user=req.ssh_user,
                command=override_command,
                blocked=True,
                confirmed=True,
                outcome=f"guard:{guard.reason}",
            )
            return _completed(SSHExecResult(
                vmid=req.vmid,
                host="",
                ssh_user=req.ssh_user,
                command=override_command,
                blocked=True,
                block_reason=guard.reason,
            ))
        req = req.model_copy(update={"command": override_command})

    if entry.get("ssh_user_auto_resolved"):
        # 待確認時已解析出帳號，執行前再用同一支函式重新解析：
        # 機器類型或 ciuser 在確認後改變時，實際帳號與確認過的
        # 不同，就不要用新帳號執行，要求重新確認。解析失敗也要
        # 停下，不可退回確認時的帳號猜登入。
        try:
            current_user = await asyncio.to_thread(
                _resolve_guest_ssh_user, req.vmid
            )
        except Exception as exc:
            logger.error("SSH 確認帳號重新解析失敗 vmid=%s: %s", req.vmid, exc)
            await _log_ssh_audit_async(
                session=session,
                requester_id=requester_id,
                vmid=req.vmid,
                ssh_user=req.ssh_user,
                command=req.command,
                blocked=False,
                confirmed=True,
                outcome=f"ssh_user_resolve_failed:{type(exc).__name__}",
            )
            return _completed(
                SSHExecResult(
                    vmid=req.vmid,
                    host="",
                    ssh_user=req.ssh_user,
                    command=req.command,
                    error=str(exc) or type(exc).__name__,
                )
            )
        if current_user != req.ssh_user:
            logger.warning(
                "SSH 確認帳號已變更 vmid=%s confirmed=%s current=%s",
                req.vmid,
                req.ssh_user,
                current_user,
            )
            await _log_ssh_audit_async(
                session=session,
                requester_id=requester_id,
                vmid=req.vmid,
                ssh_user=req.ssh_user,
                command=req.command,
                blocked=True,
                confirmed=True,
                outcome="ssh_user_changed",
            )
            return _completed(
                SSHExecResult(
                    vmid=req.vmid,
                    host="",
                    ssh_user=req.ssh_user,
                    command=req.command,
                    error=t("pveLog.sshUserChangedReconfirm"),
                )
            )

    result = await _do_exec(
        req,
        session=session,
        allowed_vmids=allowed_vmids,
        requester_id=requester_id,
        confirmed=True,
    )
    return _completed(result)


async def _do_exec(
    req: SSHExecRequest,
    *,
    session: Session | None = None,
    allowed_vmids: set[int] | None = None,
    requester_id: uuid.UUID | None = None,
    confirmed: bool = False,
) -> SSHExecResult:
    """實際執行 SSH 指令（通過安全檢查後）；IP 與金鑰由 DB 解析。"""
    timeout = settings.ssh_timeout
    host = ""

    async def _audit(*, blocked: bool, outcome: str) -> None:
        await _log_ssh_audit_async(
            session=session,
            requester_id=requester_id,
            vmid=req.vmid,
            ssh_user=req.ssh_user,
            command=req.command,
            blocked=blocked,
            confirmed=confirmed,
            outcome=outcome,
        )

    try:
        if allowed_vmids is not None and req.vmid not in allowed_vmids:
            await _audit(blocked=True, outcome="scope_restricted")
            return SSHExecResult(
                vmid=req.vmid,
                host="",
                ssh_user=req.ssh_user,
                command=req.command,
                blocked=True,
                block_reason=t("pveLog.scopeRestricted"),
            )

        if not confirmed and _is_default_ssh_user(req.ssh_user):
            # 沒指定帳號（或就是預設）時依機器類型決定：LXC 用 root，
            # VM 用 cloud-init 的 ciuser，拿 root 登入 VM 只會被
            # cloud-init 的強制指令拒絕。查不到就報錯，不退回 root 猜。
            # 經過確認的請求帳號已在待確認時解析、確認時重新比對過，
            # 這裡不再解析：解析出的帳號可能仍等於預設帳號（LXC 的
            # root），再解析一次就可能換成確認過以外的帳號執行。
            req = await _resolve_auto_ssh_user(req)

        host, private_key = await _resolve_vm_credentials(
            req.vmid, session=session
        )

        # 執行前先寫一筆 started 稽核並 commit：指令一旦送出，執行中後端
        # 重啟或指令不結束時，稽核表仍留得下「誰在哪台跑了什麼」。解析
        # 已結束讀取交易，這裡的寫入與後續 SSH 等待互不佔連線。
        await _audit(blocked=False, outcome=f"host={host} started")

        # 4. SSH 連線執行（同步操作放進 thread）
        logger.info(
            "SSH 執行 vmid=%s host=%s user=%s cmd=%r",
            req.vmid, host, req.ssh_user, req.command,
        )
        exit_code, stdout, stderr = await asyncio.to_thread(
            _ssh_exec_sync,
            host,
            req.ssh_port,
            req.ssh_user,
            private_key,
            req.command,
            timeout,
        )

        await _audit(blocked=False, outcome=f"host={host} exit_code={exit_code}")

        stdout, stdout_truncated = await asyncio.to_thread(
            _redact_and_truncate, stdout
        )
        stderr, stderr_truncated = await asyncio.to_thread(
            _redact_and_truncate, stderr
        )
        return SSHExecResult(
            vmid=req.vmid,
            host=host,
            ssh_user=req.ssh_user,
            command=req.command,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
        )

    except _SSHCommandTimeoutError:
        logger.warning(
            "SSH 指令逾時 vmid=%s host=%s：%s 秒內沒有執行完",
            req.vmid, host, timeout,
        )
        await _audit(blocked=False, outcome=f"host={host} timeout")
        return SSHExecResult(
            vmid=req.vmid,
            host=host,
            ssh_user=req.ssh_user,
            command=req.command,
            exit_code=-1,
            error=t("pveLog.sshExecTimeout", seconds=timeout),
        )

    except Exception as exc:
        logger.error("SSH 執行失敗 vmid=%s host=%s: %s", req.vmid, host, exc)
        await _audit(blocked=False, outcome=f"host={host} error:{type(exc).__name__}")
        # 失敗一律帶 exit_code=-1，不能沿用預設的 0 讓模型當成成功；
        # socket.timeout 之類的例外 str() 是空字串，改用例外類別名稱。
        return SSHExecResult(
            vmid=req.vmid,
            host=host,
            ssh_user=req.ssh_user,
            command=req.command,
            exit_code=-1,
            error=str(exc) or type(exc).__name__,
        )
