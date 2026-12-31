"""資源回收桶：使用者按刪除的東西保留 30 天，可以還原或永久刪除。

三支都是同步路由（跑在 threadpool）：永久刪除會把機器、範本的刪除工作排進佇列，
那一步不能在 event loop 上做。
"""

from fastapi import APIRouter

from app.api.deps import CurrentUser, SessionDep
from app.core.i18n import t
from app.schemas import Message
from app.schemas.recycle_bin import (
    RecycleBinItem,
    RecycleBinPublic,
    RecycleBinRestored,
)
from app.services.recycle_bin import service as recycle_bin_service
from app.services.recycle_bin.core import RETENTION_DAYS, TrashKind

router = APIRouter(prefix="/recycle-bin", tags=["recycle-bin"])


@router.get("", response_model=RecycleBinPublic)
def list_recycle_bin(session: SessionDep, current_user: CurrentUser) -> RecycleBinPublic:
    """自己刪的東西（管理員看到全部），新刪的在前。"""
    listing = recycle_bin_service.list_items(session=session, viewer=current_user)
    items = []
    for entry in listing.entries:
        name, email = listing.trashed_by.get(entry.trashed_by_id, (None, None))
        items.append(
            RecycleBinItem(
                kind=entry.kind.value,
                id=entry.item_id,
                name=entry.name,
                detail=entry.detail,
                trashed_at=entry.trashed_at,
                expires_at=entry.expires_at,
                trashed_by_name=name,
                trashed_by_email=email,
            )
        )
    return RecycleBinPublic(
        items=items,
        retention_days=RETENTION_DAYS,
        can_see_all=listing.can_see_all,
    )


@router.post("/{kind}/{item_id}/restore", response_model=RecycleBinRestored)
def restore_recycle_bin_item(
    kind: TrashKind, item_id: str, session: SessionDep, current_user: CurrentUser
) -> RecycleBinRestored:
    """還原；放不回去（名稱已被用掉等）回 4xx 並說明原因。

    還原成功但還有事要處理時（機器已到期或快到期，要申請延期）``notice`` 有值。
    """
    restored = recycle_bin_service.restore_item(
        session=session, viewer=current_user, kind=kind, item_id=item_id
    )
    return RecycleBinRestored(
        message=t("recycleBin.restored"), notice=restored.notice
    )


@router.delete("/{kind}/{item_id}", response_model=Message)
def purge_recycle_bin_item(
    kind: TrashKind, item_id: str, session: SessionDep, current_user: CurrentUser
) -> Message:
    """永久刪除，無法復原。機器與範本是排進刪除工作，稍後才會從 PVE 上消失。"""
    recycle_bin_service.purge_item(
        session=session, viewer=current_user, kind=kind, item_id=item_id
    )
    return Message(message=t("recycleBin.purged"))
