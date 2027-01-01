"""Guest 內的探測與指令執行：QEMU 走 guest agent，LXC 走 node SSH ``pct exec``。

- QEMU：agent ping（丟例外或回 bool 兩種版本）、``get-osinfo``，以及
  agent exec + exec-status 輪詢執行指令；執行前先 ping，agent 未回應回可讀的 400。
- LXC：SSH 到容器所在節點本身（``pct`` 只能操作本機容器）後以 ``pct exec``
  執行 shell 指令；憑節點歸屬路由到正確連線的帳密。
"""

from __future__ import annotations

import logging
import shlex
import time
from typing import Any

import requests
from paramiko import BadHostKeyException
from proxmoxer import AuthenticationError
from proxmoxer.core import ResourceException

from app.core.i18n import t
from app.exceptions import AppError, ProxmoxError
from app.infrastructure.proxmox import (
    get_active_host,
    get_connection_id_for_node,
    get_node_host,
    get_proxmox_api_for_node,
    get_proxmox_settings,
)
from app.infrastructure.ssh import create_password_client, exec_command

logger = logging.getLogger(__name__)


def _agent_ping(node: str, vmid: int) -> None:
    """送出 agent ping；agent 未回應時由 PVE 拋出原始例外。"""
    get_proxmox_api_for_node(node).nodes(node).qemu(vmid).agent("ping").post()


# PVE 回的這些狀態碼代表請求沒到 guest agent（連不上、逾時、代理層失敗），
# 不是 agent 未回應；401／403 是權限問題。把這類錯誤包成「agent 未回應」會
# 掩蓋真正的故障（例如 get-osinfo 逾時後把 Windows 母機當成 Linux 處理）。
_UPSTREAM_ERROR_STATUSES = frozenset({401, 403, 408, 502, 503, 504})
# agent 本身未安裝、未啟動或不支援某個指令時，PVE 回的訊息會帶這些字樣。
# 這份字樣是「guest agent 不可用」的唯一來源，operations.py 的 IP 查詢
# 也共用同一份，避免兩邊判斷不一致。
AGENT_UNAVAILABLE_MARKERS = (
    "not supported",
    "unsupported",
    "not implemented",
    "unknown command",
    "command not found",
    "no such command",
    "not running",
    "no qemu guest agent configured",
    "has not been found",
    "has been disabled",
)


def _is_upstream_error(exc: Exception) -> bool:
    """例外是不是連線／認證／權限／PVE 代理層錯誤，而不是 guest agent 的問題。"""
    if isinstance(
        exc,
        (
            AppError,
            AuthenticationError,
            requests.exceptions.RequestException,
        ),
    ):
        return True
    if isinstance(exc, ResourceException):
        try:
            status = int(exc.status_code)
        except (TypeError, ValueError):
            return False
        return status in _UPSTREAM_ERROR_STATUSES or 595 <= status < 600
    return False


# ping 期間這些狀態碼代表 PVE／代理層暫時問不到 guest agent（逾時、
# 閘道暫時錯誤或入口節點轉發失敗），等一下再問通常就能成功；401／403
# 與認證錯誤重試也沒用，應立即往外拋。
_TRANSIENT_PING_STATUSES = frozenset({408, 502, 503, 504})


def is_transient_agent_ping_error(exc: Exception) -> bool:
    """agent ping 的例外是不是暫時性的連線錯誤，值得在等待迴圈裡再試一次。

    requests 的連線／逾時錯誤與 ``ProxmoxError``（502）都算；PVE 回的
    408／502／503／504 與 595～599（入口節點轉發失敗）也算。401／403、
    認證錯誤與其他狀態碼不算，呼叫端應直接往外拋。
    """
    if isinstance(exc, (requests.exceptions.RequestException, ProxmoxError)):
        return True
    if isinstance(exc, ResourceException):
        try:
            status = int(exc.status_code)
        except (TypeError, ValueError):
            return False
        return status in _TRANSIENT_PING_STATUSES or 595 <= status < 600
    return False


def _is_agent_unavailable(exc: Exception) -> bool:
    """PVE 回報的錯誤是不是 agent 未啟動或不支援這個指令。"""
    if isinstance(exc, ResourceException):
        try:
            if int(exc.status_code) == 501:
                return True
        except (TypeError, ValueError):
            pass
    text = str(exc).lower()
    return any(marker in text for marker in AGENT_UNAVAILABLE_MARKERS)


def _ping_agent(node: str, vmid: int) -> None:
    try:
        _agent_ping(node, vmid)
    except Exception as exc:
        if _is_upstream_error(exc):
            logger.error(
                "Guest agent ping for VM %s on %s failed with upstream error: %s",
                vmid,
                node,
                exc,
            )
            raise
        raise AppError(
            t("guest.agentNotResponding", vmid=vmid),
            400,
        ) from exc


def ping_qemu_agent(node: str, vmid: int) -> bool:
    """agent ping；未回應回 False（不丟例外），供開機後輪詢等待用。

    連線／權限錯誤往上拋並記 ERROR，不當成「agent 未回應」。
    """
    try:
        _agent_ping(node, vmid)
        return True
    except Exception as exc:
        if _is_upstream_error(exc):
            logger.error(
                "Guest agent ping for VM %s on %s failed with upstream error: %s",
                vmid,
                node,
                exc,
            )
            raise
        logger.warning(
            "Guest agent ping for VM %s on %s did not respond: %s",
            vmid,
            node,
            exc,
        )
        return False


def get_osinfo_qemu(node: str, vmid: int) -> dict[str, Any] | None:
    """agent get-osinfo；agent 不支援此指令時回 None（舊版 agent）。

    正常回傳如 {"id": "mswindows", "name": "Microsoft Windows", ...}。
    連線／權限錯誤與其他 PVE 錯誤往上拋並記 ERROR，不回 None：回 None 會讓
    呼叫端把問不到的機器當成 Linux（走 /bin/sh），Windows 母機的
    Cloudbase-Init 重設就會失敗。
    """
    try:
        resp = (
            get_proxmox_api_for_node(node)
            .nodes(node)
            .qemu(vmid)
            .agent("get-osinfo")
            .get()
        )
    except Exception as exc:
        if _is_upstream_error(exc) or not _is_agent_unavailable(exc):
            logger.error(
                "get-osinfo for VM %s on %s failed: %s",
                vmid,
                node,
                exc,
                exc_info=True,
            )
            raise
        logger.warning(
            "get-osinfo not available for VM %s on %s: %s",
            vmid,
            node,
            exc,
        )
        return None
    if isinstance(resp, dict):
        result = resp.get("result", resp)
        if isinstance(result, dict):
            return result
    return None


def exec_qemu(
    node: str,
    vmid: int,
    command: list[str],
    *,
    timeout: float = 60.0,
    poll_interval: float = 1.0,
) -> tuple[int, str, str]:
    """透過 guest agent 在 VM 內執行指令，輪詢至結束。

    回傳 (exitcode, stdout, stderr)；PVE 端已解碼 out-data/err-data。
    agent 未回應丟 AppError(400)，逾時丟 AppError(504)。
    """
    _ping_agent(node, vmid)
    api = get_proxmox_api_for_node(node).nodes(node).qemu(vmid)
    started = api.agent("exec").post(command=command)
    pid = int(started["pid"])
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = api.agent("exec-status").get(pid=pid)
        if status.get("exited"):
            return (
                int(status.get("exitcode", -1)),
                str(status.get("out-data") or ""),
                str(status.get("err-data") or ""),
            )
        time.sleep(poll_interval)
    raise AppError(t("guest.execTimeout", vmid=vmid, timeout=f"{timeout:.0f}"), 504)


def exec_lxc(
    node: str,
    vmid: int,
    command: str,
    *,
    timeout: float = 60.0,
    stdin: str | None = None,
) -> tuple[int, str, str]:
    """SSH 到容器所在節點，以 ``pct exec`` 在容器內執行 shell 指令。

    ``stdin`` 會餵進容器內的指令（``pct exec`` 會轉接標準輸入）。密碼一類
    的機密要走這條路，不要串進 command —— 指令列在節點上是公開資訊。
    """
    client = _node_ssh_client(node)
    try:
        return exec_command(
            client,
            f"pct exec {int(vmid)} -- /bin/sh -c {shlex.quote(command)}",
            timeout=timeout,
            stdin=stdin,
        )
    finally:
        client.close()


def _node_ssh_client(node: str) -> Any:
    """SSH 到指定節點本身；未知節點時退回其連線的 active host。"""
    connection_id = get_connection_id_for_node(node)
    cfg = get_proxmox_settings(connection_id)
    host = get_node_host(node) or get_active_host(connection_id)
    ssh_user = cfg.user.split("@")[0] if "@" in cfg.user else cfg.user
    try:
        return create_password_client(host, 22, ssh_user, cfg.password, timeout=30)
    except BadHostKeyException as exc:
        # 節點重灌後 host key 會變，TOFU 釘選的舊 key 會拒絕連線。不可自動
        # 清掉舊 key 重連（那會讓 TOFU 的中間人偵測失效）；記 ERROR 並轉成
        # 可讀的 502，等待管理員重設該節點的 host key。
        logger.error(
            "SSH host key for node %s (%s) does not match the pinned key: %s",
            node,
            host,
            exc,
        )
        raise ProxmoxError(t("guest.nodeHostKeyChanged", node=node)) from exc

