"""資源回收桶：清單、還原、永久刪除、保留期滿清除。

使用者按刪除的東西先到這裡，保留 ``RETENTION_DAYS`` 天。各類東西怎麼放進來、
怎麼真的刪掉由各功能自己的服務負責（見 ``handlers``）；這裡只管「誰看得到哪些、
誰能還原或永久刪除」與稽核。

看得到的範圍：每個人只看到自己刪的，管理員看到全部。只有管理員才刪得了的
東西（使用者帳號、使用者群組、意見回饋）不是管理員就一律看不到——曾經是管理員
的人降級之後，不該還能從回收桶把帳號還原回來。
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core.db import engine
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import ConflictError, NotFoundError
from app.models import AuditAction, User
from app.services.recycle_bin.core import (
    RETENTION_DAYS,
    TrashEntry,
    TrashHandler,
    TrashKind,
    expiry_cutoff,
)
from app.services.recycle_bin.handlers import HANDLERS
from app.services.security import mining_guard
from app.services.user import audit_service

logger = logging.getLogger(__name__)

#: 只有管理員能刪的東西：不是管理員的人在回收桶裡看不到，也動不了
ADMIN_ONLY_KINDS = frozenset(
    {TrashKind.user, TrashKind.user_group, TrashKind.feedback}
)

# 到期清除多久掃一次。排程每分鐘一輪，但保留期以天計，不必每輪都掃十幾張表；
# 也免得一筆清不掉的項目每分鐘記一次錯誤。
PURGE_SWEEP_INTERVAL_SECONDS = 600.0

_last_sweep_at: float | None = None


@dataclass(frozen=True)
class RecycleBinListing:
    entries: list[TrashEntry]
    #: 刪除者 id → (姓名, 信箱)；只有看得到全部的人（管理員）才有內容
    trashed_by: dict[uuid.UUID, tuple[str | None, str]]
    can_see_all: bool


@dataclass(frozen=True)
class RestoredItem:
    entry: TrashEntry
    #: 還原成功、但使用者還有事要處理時的提示（例如機器已到期，要申請延期）
    notice: str | None = None


def _visible_kinds(viewer: Any) -> list[TrashKind]:
    admin = is_admin(viewer)
    return [kind for kind in HANDLERS if admin or kind not in ADMIN_ONLY_KINDS]


def list_items(*, session: Session, viewer: Any) -> RecycleBinListing:
    """回收桶清單，新刪的在前。"""
    admin = is_admin(viewer)
    entries: list[TrashEntry] = []
    for kind in _visible_kinds(viewer):
        entries.extend(
            HANDLERS[kind].list_entries(
                session, trashed_by=None if admin else viewer.id
            )
        )
    entries.sort(key=lambda entry: entry.trashed_at, reverse=True)

    trashed_by: dict[uuid.UUID, tuple[str | None, str]] = {}
    if admin:
        ids = {entry.trashed_by_id for entry in entries if entry.trashed_by_id}
        if ids:
            rows = session.exec(
                select(User.id, User.full_name, User.email).where(col(User.id).in_(ids))
            ).all()
            trashed_by = {uid: (full_name, email) for uid, full_name, email in rows}
    return RecycleBinListing(entries=entries, trashed_by=trashed_by, can_see_all=admin)


def _require_item(
    *, session: Session, viewer: Any, kind: TrashKind, item_id: str
) -> tuple[TrashHandler, TrashEntry]:
    """找出這個人動得了的項目；不存在、不在回收桶、或不是他的都回 404。"""
    if kind not in _visible_kinds(viewer):
        raise NotFoundError(t("recycleBin.itemNotFound"))
    handler = HANDLERS[kind]
    entry = handler.get_entry(session, item_id)
    if entry is None:
        raise NotFoundError(t("recycleBin.itemNotFound"))
    if not is_admin(viewer) and entry.trashed_by_id != viewer.id:
        raise NotFoundError(t("recycleBin.itemNotFound"))
    return handler, entry


def _audit_vmid(entry: TrashEntry) -> int | None:
    return int(entry.item_id) if entry.kind == TrashKind.resource else None


def _label(entry: TrashEntry) -> str:
    return f"{entry.kind.value} '{entry.name}' ({entry.item_id})"


def restore_item(
    *, session: Session, viewer: Any, kind: TrashKind, item_id: str
) -> RestoredItem:
    """還原一筆。放不回去（名稱被用掉、上層不在了…）由各類的檢查拋錯，什麼都不改。"""
    handler, entry = _require_item(
        session=session, viewer=viewer, kind=kind, item_id=item_id
    )
    try:
        handler.restore(session, item_id, actor_id=viewer.id)
        audit_service.log_action(
            session=session,
            user_id=viewer.id,
            vmid=_audit_vmid(entry),
            action=AuditAction.recycle_bin_restore,
            details=f"Restored {_label(entry)} from the recycle bin",
            commit=False,
        )
        session.commit()
    except IntegrityError as exc:
        # 檢查通過之後、寫入之前被別的請求搶先（同名的群組、同一週的檢查）：
        # 唯一索引擋下來，回一個說得出原因的 409，不讓它變成 500
        session.rollback()
        logger.error(
            "Restoring %s from the recycle bin hit a constraint: %s",
            _label(entry),
            exc,
        )
        raise ConflictError(t("recycleBin.restoreConflict")) from exc
    except Exception:
        session.rollback()
        raise
    return RestoredItem(entry=entry, notice=_restore_notice(session, handler, entry))


def _restore_notice(
    session: Session, handler: TrashHandler, entry: TrashEntry
) -> str | None:
    """還原之後要提醒使用者的話。

    還原這時已經提交：取提示失敗只記錯誤、回應照樣是還原成功（沒有提示），否則使用者
    會以為沒還原成功。
    """
    try:
        return handler.restore_notice(session, entry.item_id)
    except Exception:
        logger.error(
            "Restored %s from the recycle bin but failed to build its notice",
            _label(entry),
            exc_info=True,
        )
        return None


def purge_item(
    *, session: Session, viewer: Any, kind: TrashKind, item_id: str
) -> TrashEntry:
    """永久刪除一筆：交給該功能原本的刪除流程。"""
    handler, entry = _require_item(
        session=session, viewer=viewer, kind=kind, item_id=item_id
    )
    if kind == TrashKind.resource:
        # 因疑似挖礦被扣住的機器只有管理員能永久刪除：刪掉會連存證快照
        # 與現場一起清掉。deletion_service.purge_trashed_machine 還會再查一次。
        mining_guard.ensure_start_allowed(
            session, int(entry.item_id), actor_id=viewer.id
        )
    try:
        handler.purge(session, item_id, actor_id=viewer.id)
    except Exception:
        session.rollback()
        raise
    audit_service.log_action(
        session=session,
        user_id=viewer.id,
        vmid=_audit_vmid(entry),
        action=AuditAction.recycle_bin_purge,
        details=f"Permanently deleted {_label(entry)} from the recycle bin",
    )
    return entry


def purge_expired(now: datetime | None = None) -> int:
    """把保留期滿的項目永久刪除；回傳清掉幾筆。

    一筆一個 session：某一筆刪不掉（PVE 連不上、還被別的東西引用）只記錯誤，
    不影響其他筆，下一次再試。
    """
    cutoff = expiry_cutoff(now)
    purged = 0
    for kind, handler in HANDLERS.items():
        with Session(engine) as session:
            try:
                expired = handler.list_entries(session, trashed_before=cutoff)
            except Exception:
                logger.error(
                    "Failed to list expired recycle bin items of kind %s",
                    kind.value,
                    exc_info=True,
                )
                continue
        for entry in expired:
            with Session(engine) as session:
                if kind == TrashKind.resource and mining_guard.is_held(
                    session, int(entry.item_id)
                ):
                    # 因疑似挖礦被扣住的機器延後永久刪除，等管理員判定；
                    # 這一輪略過，不算清掉，下一次掃描再看。
                    logger.warning(
                        "Deferring purge of held machine kind=%s id=%s",
                        kind.value,
                        entry.item_id,
                    )
                    continue
                try:
                    handler.purge(session, entry.item_id, actor_id=None)
                    audit_service.log_action(
                        session=session,
                        user_id=None,
                        vmid=_audit_vmid(entry),
                        action=AuditAction.recycle_bin_purge,
                        details=(
                            f"Permanently deleted {_label(entry)}: kept in the "
                            f"recycle bin for {RETENTION_DAYS} days"
                        ),
                    )
                    purged += 1
                except Exception:
                    session.rollback()
                    logger.error(
                        "Failed to purge expired recycle bin item kind=%s id=%s",
                        kind.value,
                        entry.item_id,
                        exc_info=True,
                    )
    if purged:
        logger.info("Purged %s expired recycle bin item(s)", purged)
    return purged


def purge_expired_task() -> int:
    """排程每輪呼叫；實際上每 ``PURGE_SWEEP_INTERVAL_SECONDS`` 才掃一次。"""
    global _last_sweep_at
    now = time.monotonic()
    if _last_sweep_at is not None and now - _last_sweep_at < PURGE_SWEEP_INTERVAL_SECONDS:
        return 0
    _last_sweep_at = now
    return purge_expired()


__all__ = [
    "ADMIN_ONLY_KINDS",
    "PURGE_SWEEP_INTERVAL_SECONDS",
    "RecycleBinListing",
    "RestoredItem",
    "list_items",
    "purge_expired",
    "purge_expired_task",
    "purge_item",
    "restore_item",
]
