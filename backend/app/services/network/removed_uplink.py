"""上網線已經刪掉的機器，出站預設要真的是擋下。

刪掉機器到「網際網路」的整條線，``firewall_service.delete_connection`` 會把出站預設
（``policy_out``）改成 DROP。兩種情況會變成線已經不見、機器卻照樣連得出去：

- 2027 年 1 月以前只刪規則、沒有改出站預設（一直是 ACCEPT）。
- 還原備份把防火牆選項整份換回備份當時的樣子，那時線還在、出站預設是 ACCEPT。

只看 PVE 分不出「有人刪了線」和「從來沒有這條規則」（自行匯入、很早以前建的機器），
後者擋下去就是無故斷網，所以以稽核紀錄為準：這台機器最後一次動到上網線是刪掉整條，
而且 PVE 上也確實沒有往網關的放行，才改成 DROP。重新建立「讓機器能上網」就會恢復。

稽核的文字由 :func:`describe_connection` 統一產生，查詢靠它比對，改格式要兩邊一起看。
"""

import logging
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import or_
from sqlmodel import Session, col, select

from app.infrastructure.proxmox.operations import ResourceType
from app.models import AuditAction, AuditLog, Resource
from app.services.network import firewall_service
from app.services.proxmox import proxmox_service
from app.services.user import audit_service

logger = logging.getLogger(__name__)

CREATED_PREFIX = "Firewall connection: "
DELETED_PREFIX = "Deleted firewall connection: "

# 沒擋下的機器多半只有升級後第一次要處理；之後是防備份還原，不必每分鐘問 PVE
_CHECK_INTERVAL_SECONDS = 600.0


class _Schedule:
    next_check_at: float = 0.0


def describe_connection(
    source_vmid: int | None, target_vmid: int | None, ports: Any
) -> str:
    """連線的稽核描述（接在 ``CREATED_PREFIX``／``DELETED_PREFIX`` 後面）。"""
    return f"src={source_vmid} → dst={target_vmid} ports={ports}"


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def removed_vmids(session: Session, *, vmid: int | None = None) -> set[int]:
    """最後一次動到上網線是「刪掉整條」的機器；``vmid`` 有給就只查那一台。

    只刪其中幾個 port 不算（``gateway:default`` 還在，仍能上網）。VMID 之前那台
    機器留下的紀錄也不算：刪線的時間要晚於現在這台的建立時間。
    """
    statement = (
        select(AuditLog.vmid, AuditLog.action, AuditLog.created_at, Resource.created_at)
        .join(Resource, col(Resource.vmid) == col(AuditLog.vmid))
        .where(
            or_(
                (col(AuditLog.action) == AuditAction.firewall_connection_create.value)
                & col(AuditLog.details).like(f"{CREATED_PREFIX}src=% → dst=None ports=%"),
                (col(AuditLog.action) == AuditAction.firewall_connection_delete.value)
                & col(AuditLog.details).like(
                    f"{DELETED_PREFIX}src=% → dst=None ports=None"
                ),
            )
        )
        .order_by(col(AuditLog.created_at))
    )
    if vmid is not None:
        statement = statement.where(AuditLog.vmid == vmid)
    removed: set[int] = set()
    for logged_vmid, action, logged_at, machine_created_at in session.exec(statement):
        if logged_vmid is None or _as_utc(logged_at) < _as_utc(machine_created_at):
            continue
        if action == AuditAction.firewall_connection_delete.value:
            removed.add(int(logged_vmid))
        else:
            removed.discard(int(logged_vmid))
    return removed


def _block_outbound(
    session: Session, node: str, vmid: int, resource_type: ResourceType
) -> bool:
    """擋下一台並記稽核；有改才回 True，讀不到或寫不進去就拋例外。"""
    if not firewall_service.block_outbound_without_uplink(node, vmid, resource_type):
        return False
    logger.warning("VM %s: 上網線已刪除但出站預設仍是允許，已改成擋下", vmid)
    audit_service.log_action(
        session=session,
        user_id=None,
        vmid=vmid,
        action=AuditAction.firewall_rule_update,
        details=(
            f"Outbound policy on VM {vmid} changed to DROP: "
            "its internet connection was deleted earlier"
        ),
    )
    return True


def ensure_restored_machine(
    node: str, vmid: int, resource_type: ResourceType
) -> bool:
    """還原備份之後確認一台：上網線已刪除的機器不會因此又能上網。

    不拋例外：沒做到會記 ERROR 並回傳 False（還原照樣算成功，排程會再檢查）。
    """
    from app.core.db import engine

    try:
        with Session(engine) as session:
            if vmid in removed_vmids(session, vmid=vmid):
                _block_outbound(session, node, vmid, resource_type)
    except Exception:
        logger.exception("VM %s: 還原後確認出站預設失敗", vmid)
        return False
    return True


def enforce_removed_uplinks() -> int:
    """排程：把上網線已刪除、卻還連得出去的機器擋下，回傳改了幾台。"""
    from app.core.db import engine

    now = time.monotonic()
    if now < _Schedule.next_check_at:
        return 0
    _Schedule.next_check_at = now + _CHECK_INTERVAL_SECONDS

    with Session(engine) as session:
        vmids = removed_vmids(session)
    if not vmids:
        return 0
    guests = proxmox_service.list_all_resources_by_vmid()
    changed = 0
    for vmid in sorted(vmids):
        guest = guests.get(vmid)
        if guest is None or not guest.get("node"):
            # 連線暫時列不出這台：下一次再看
            continue
        try:
            with Session(engine) as session:
                changed += _block_outbound(
                    session,
                    str(guest["node"]),
                    vmid,
                    "lxc" if guest.get("type") == "lxc" else "qemu",
                )
        except Exception:
            logger.exception("VM %s: 確認出站預設失敗，下一次再試", vmid)
    return changed


__all__ = [
    "CREATED_PREFIX",
    "DELETED_PREFIX",
    "describe_connection",
    "enforce_removed_uplinks",
    "ensure_restored_machine",
    "removed_vmids",
]
