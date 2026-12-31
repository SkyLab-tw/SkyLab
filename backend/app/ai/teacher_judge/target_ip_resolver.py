"""Teacher Judge target IP resolution helpers."""

from __future__ import annotations

import logging
from typing import Any, cast

from sqlmodel import Session

from app.infrastructure.proxmox import operations as proxmox_ops
from app.repositories import resource as resource_repo

logger = logging.getLogger(__name__)


class TargetIpLookupError(RuntimeError):
    """IP 查詢失敗（PVE／guest agent 查不到），不是機器真的沒有 IP。

    退路也沒有可用 IP 時往上拋，呼叫端據此顯示「暫時查不到 IP，
    請稍後重試」，不可和查不到 IP 的空字串混為一談。
    """

    reason_code = "ip_lookup_failed"


def _rollback_quietly(session: Session) -> None:
    rollback = getattr(session, "rollback", None)
    if rollback is not None:
        rollback()


def _allocated_ip_address(*, session: Session, vmid: int) -> str:
    """平台配發給這台機器的固定 IP；讀取失敗時記 ERROR、rollback 後拋出。

    查詢成功但沒有配發紀錄才回空字串交由後續來源接手；讀取失敗不可
    退回快取或機器內回報的 IP，因為那可能被學生改掉，且 session 已停在
    無效交易，必須先 rollback 讓呼叫端能繼續用同一個 session。
    """
    try:
        allocated = resource_repo.get_allocated_ip_address(session=session, vmid=vmid)
    except Exception as exc:
        _rollback_quietly(session)
        logger.error(
            "VMID %s allocated IP lookup failed: %s", vmid, exc, exc_info=True
        )
        raise TargetIpLookupError(
            f"VMID {vmid} IP 查詢失敗，請稍後再試。"
        ) from exc
    return (allocated or "").strip()


def _fallback_ip_address(*, session: Session, vmid: int) -> str:
    """即時查詢不可用時，退回 DB 快取，再沒有就退回 IP 配發紀錄。

    ``sync_ip_cache(live_ip=None)`` 會依序查快取與配發紀錄，且讀寫失敗
    時自行 rollback 後回傳 None，不會把錯誤往外拋。
    """
    return (
        resource_repo.sync_ip_cache(session=session, vmid=vmid, live_ip=None) or ""
    ).strip()


def resolve_target_ip_address(
    *,
    session: Session,
    vmid: int,
    live_resource: dict[str, Any] | None = None,
) -> str:
    """Resolve target IP, preferring the platform-allocated address.

    配發紀錄是佈建時寫進 ipconfig0／net0 的固定 IP，和
    ``firewall_service._get_publishable_vm_ip`` 一樣以它為準，不信任機器
    內回報的位址；沒有配發紀錄時才用快取，再用 Proxmox 即時查詢。
    即時查詢失敗或回空字串時，退回 ``sync_ip_cache(live_ip=None)`` 的
    快取／配發紀錄退路；退路也沒有時，查詢失敗拋
    :class:`TargetIpLookupError`，真的查不到 IP 才回空字串。
    """
    allocated_ip = _allocated_ip_address(session=session, vmid=vmid)
    if allocated_ip:
        return allocated_ip

    cached_ip = (
        resource_repo.get_cached_ip_address(session=session, vmid=vmid) or ""
    ).strip()
    if cached_ip:
        return cached_ip

    node = str((live_resource or {}).get("node") or "")
    resource_type = str((live_resource or {}).get("type") or "")
    if not node or resource_type not in {"qemu", "lxc"}:
        try:
            found = proxmox_ops.find_resource(vmid)
        except Exception as exc:
            logger.warning("VMID %s live resource lookup failed: %s", vmid, exc)
            fallback_ip = _fallback_ip_address(session=session, vmid=vmid)
            if fallback_ip:
                return fallback_ip
            raise TargetIpLookupError(
                f"VMID {vmid} IP 查詢失敗，請稍後再試。"
            ) from exc
        node = str(found.get("node") or "")
        resource_type = str(found.get("type") or "")

    if not node or resource_type not in {"qemu", "lxc"}:
        return _fallback_ip_address(session=session, vmid=vmid)

    try:
        live_ip = proxmox_ops.get_ip_address(
            node,
            vmid,
            cast(proxmox_ops.ResourceType, resource_type),
        )
    except Exception as exc:
        logger.warning("VMID %s live IP lookup failed: %s", vmid, exc)
        fallback_ip = _fallback_ip_address(session=session, vmid=vmid)
        if fallback_ip:
            return fallback_ip
        raise TargetIpLookupError(
            f"VMID {vmid} IP 查詢失敗，請稍後再試。"
        ) from exc

    live_ip = (live_ip or "").strip()
    if not live_ip:
        return _fallback_ip_address(session=session, vmid=vmid)

    # Writes the live IP back to the cache (rolling back quietly on failure)
    # and returns it unchanged.
    return (
        resource_repo.sync_ip_cache(session=session, vmid=vmid, live_ip=live_ip) or ""
    ).strip()
