"""共享與轉移：授權別人操作我的機器、把機器交給別人。

共享只給「使用」層級（開關機、重開、主控台、監控）；擁有者層級的設定
（憑證、快照、規格、對外服務、刪除）仍只有擁有者與管理員能動。
轉移是直接改 ``resources.user_id``，原申請單保留給歷史紀錄。
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from functools import wraps
from typing import Any, ParamSpec, TypeVar

from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from app.core.authorizers import can_bypass_resource_ownership
from app.core.db import end_read_transaction
from app.core.i18n import t
from app.exceptions import BadRequestError, ConflictError, NotFoundError
from app.models import User
from app.models.quick_practice import QuickPracticeSession, QuickPracticeSessionMachine
from app.models.resource_share import SHARE_PERMISSION_CONTROL
from app.repositories import resource as resource_repo
from app.repositories import resource_share as share_repo
from app.repositories import spec_change_request as spec_request_repo
from app.repositories import user as user_repo
from app.schemas.resource_settings import (
    ResourceSharePublic,
    ResourceTransferResponse,
)
from app.services.proxmox import proxmox_service
from app.services.resource import operation_lease_service, quota_service
from app.services.user import audit_service
from app.services.vm import gpu_change_guard

logger = logging.getLogger(__name__)

# 轉移時作廢的規格調整申請，會把這句寫進 review_comment（稽核用英文，不在地化）
TRANSFER_CANCEL_MARKER = "Cancelled: resource ownership transferred"

P = ParamSpec("P")
R = TypeVar("R")


def _leased_transfer(func: Callable[P, R]) -> Callable[P, R]:
    @wraps(func)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        options: dict[str, Any] = dict(kwargs)
        session = options["session"]
        vmid = options["vmid"]
        with operation_lease_service.lease(
            session,
            vmid,
            "transfer",
            ttl_seconds=operation_lease_service.DEFAULT_TTL_SECONDS,
        ):
            return func(*args, **kwargs)

    return wrapped


def _get_personal_resource(session: Session, vmid: int):
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise NotFoundError(t("resource_settings.resourceNotRegistered", vmid=vmid))
    if resource.allocation_scope == "teaching_class" or resource.teaching_class_id:
        raise BadRequestError(t("resource_settings.classMachineNoSharing"))
    return resource


def _ensure_not_live_quick_practice(session: Session, resource) -> None:
    """仍屬於未回收快速練習的機器不能轉移（409）。

    練習結束或到期時，回收會以 ``request_id`` 找到整組機器並強制刪除，不看
    目前的擁有者；轉移只改 ``user_id``，新擁有者的資料一樣會被刪掉。判定沿用
    ``deletion_service._ensure_deletable_on_its_own`` 的條件：練習尚未
    ``reclaimed`` 才擋，練習回收完卻留下的機器仍可轉移。
    """
    request_id = getattr(resource, "request_id", None)
    if request_id is None:
        return
    in_live_practice = session.exec(
        select(QuickPracticeSessionMachine.id)
        .join(
            QuickPracticeSession,
            col(QuickPracticeSession.id) == col(QuickPracticeSessionMachine.session_id),
        )
        .where(
            QuickPracticeSessionMachine.vm_request_id == request_id,
            QuickPracticeSession.status != "reclaimed",
        )
    ).first()
    if in_live_practice is not None:
        raise ConflictError(t("resource_settings.practiceMachineNoTransfer"))


def _ensure_not_template_update_temp_vm(session: Session, resource: Any) -> None:
    """範本更新循環進行中的暫存母機不能轉移給別人。

    轉移只改 ``user_id``，更新完成／取消時用擁有者判斷是否還是同一台
    暫存母機：轉走之後完成更新永遠對不上，取消更新也不會回收這台。
    判斷共用刪除流程的 ``deletion_service.updating_template_of_temp_vm``。
    延後匯入：deletion_service 會反過來匯入本模組的相依服務。
    """
    from app.services.resource import deletion_service

    template = deletion_service.updating_template_of_temp_vm(session, resource)
    if template is not None:
        raise ConflictError(
            t("resource_settings.transfer_template_update_temp", name=template.name)
        )


def _find_target_user(session: Session, email: str) -> User:
    user = user_repo.get_user_by_email(session=session, email=email)
    if user is None or not user.is_active:
        raise NotFoundError(t("resource_settings.userNotFound", email=email))
    return user


def _to_public(share, user: User | None) -> ResourceSharePublic:
    return ResourceSharePublic(
        id=share.id,
        vmid=share.resource_vmid,
        user_id=share.user_id,
        user_email=user.email if user else None,
        user_full_name=user.full_name if user else None,
        permission=share.permission,
        created_at=share.created_at,
    )


def user_has_share(*, session: Session, vmid: int, user_id: uuid.UUID) -> bool:
    return share_repo.get_share(session=session, vmid=vmid, user_id=user_id) is not None


def list_shares(*, session: Session, vmid: int) -> list[ResourceSharePublic]:
    shares = share_repo.list_shares_for_resource(session=session, vmid=vmid)
    return [_to_public(share, session.get(User, share.user_id)) for share in shares]


def add_share(
    *, session: Session, vmid: int, actor: Any, email: str
) -> ResourceSharePublic:
    resource = _get_personal_resource(session, vmid)
    target = _find_target_user(session, email)
    if target.id == resource.user_id:
        raise BadRequestError(t("resource_settings.cannotShareWithOwner"))
    if share_repo.get_share(session=session, vmid=vmid, user_id=target.id):
        raise BadRequestError(t("resource_settings.alreadyShared", email=target.email))

    try:
        share = share_repo.create_share(
            session=session,
            vmid=vmid,
            user_id=target.id,
            granted_by=actor.id,
            permission=SHARE_PERMISSION_CONTROL,
            commit=False,
        )
        audit_service.log_action(
            session=session,
            user_id=actor.id,
            vmid=vmid,
            action="resource_share_update",
            details=f"Shared resource {vmid} with {target.email} (permission=control)",
            commit=False,
        )
        session.commit()
    except IntegrityError:
        # 兩個同時的請求都查不到既有共享時，後寫入的那個會在 flush／commit
        # 違反 uq_resource_share_user。先 rollback 讓 session 可用，再確認
        # 另一筆是否已寫入：已存在就是「已經共享」，不是伺服器錯誤。
        session.rollback()
        existing = share_repo.get_share(
            session=session, vmid=vmid, user_id=target.id
        )
        if existing is not None:
            raise BadRequestError(
                t("resource_settings.alreadyShared", email=target.email)
            ) from None
        raise
    session.refresh(share)
    return _to_public(share, target)


def remove_share(
    *, session: Session, vmid: int, share_id: uuid.UUID, actor: Any
) -> None:
    share = share_repo.get_share_by_id(session=session, share_id=share_id)
    if share is None or share.resource_vmid != vmid:
        raise NotFoundError(t("resource_settings.shareNotFound"))
    target = session.get(User, share.user_id)
    share_repo.delete_share(session=session, share=share, commit=False)
    audit_service.log_action(
        session=session,
        user_id=actor.id,
        vmid=vmid,
        action="resource_share_update",
        details=(
            f"Revoked share of resource {vmid} from "
            f"{target.email if target else share.user_id}"
        ),
        commit=False,
    )
    session.commit()


def _check_target_quota(
    session: Session,
    *,
    vmid: int,
    actor: Any,
    target_id: uuid.UUID,
    resource_info: dict[str, Any] | None,
) -> None:
    """轉入的機器要算進新擁有者的配額，超限就擋下（409）。

    否則擁有者可以把機器轉給任意同學（keep_access 保留操作權）來釋放自己
    的配額再開新機，同時把對方的配額塞滿。管理員代為轉移時不檢查。
    """
    if can_bypass_resource_ownership(actor):
        return
    info = resource_info
    if info is None:
        try:
            info = proxmox_service.find_resource(vmid)
        except Exception:
            # 查不到規格時仍檢查台數，與 check_quota 的 fail-open 精神一致
            logger.warning(
                "Live specs lookup failed for vmid=%s on transfer", vmid, exc_info=True
            )
            info = {}
    quota_service.check_quota_for_existing_resource(session, target_id, info)


@_leased_transfer
def transfer_ownership(
    *,
    session: Session,
    vmid: int,
    actor: Any,
    email: str,
    keep_access: bool,
    resource_info: dict[str, Any] | None = None,
) -> ResourceTransferResponse:
    # 轉移會作廢這台處理中的規格調整（含套用中的顯卡調整），作廢後互斥就失效：
    # 套用中一律擋下
    gpu_change_guard.ensure_not_applying(session, vmid)
    resource = _get_personal_resource(session, vmid)
    _ensure_not_live_quick_practice(session, resource)
    _ensure_not_template_update_temp_vm(session, resource)
    target = _find_target_user(session, email)
    if target.id == resource.user_id:
        raise BadRequestError(t("resource_settings.alreadyOwner", email=target.email))
    if isinstance(session, Session):
        end_read_transaction(session)
    operation_lease_service.ensure_current_owner(session, vmid)
    _check_target_quota(
        session,
        vmid=vmid,
        actor=actor,
        target_id=target.id,
        resource_info=resource_info,
    )

    previous_owner_id = resource.user_id
    previous_owner = session.get(User, previous_owner_id)
    resource.user_id = target.id
    # 通知標記記的是「已經通知過前擁有者」，換人之後要清掉，讓下一輪排程
    # 重新通知新擁有者；已排的關機與刪除時間不動。
    resource.expiry_notified_at = None
    resource.idle_notified_at = None
    session.add(resource)

    # 新擁有者原本若在共享名單，改成擁有者後就不需要那筆共享了
    existing = share_repo.get_share(session=session, vmid=vmid, user_id=target.id)
    if existing is not None:
        share_repo.delete_share(session=session, share=existing, commit=False)

    if keep_access and previous_owner_id != target.id:
        share_repo.create_share(
            session=session,
            vmid=vmid,
            user_id=previous_owner_id,
            granted_by=actor.id,
            permission=SHARE_PERMISSION_CONTROL,
            commit=False,
        )

    # 前擁有者送出的規格調整申請不能跟著機器走：核准／套用都會動到現在已經
    # 屬於別人的機器，配額也還算在前擁有者頭上。轉移時一併作廢。
    cancelled = spec_request_repo.cancel_open_spec_change_requests_for_vmid(
        session=session,
        vmid=vmid,
        comment=TRANSFER_CANCEL_MARKER,
        commit=False,
        lock_minutes=gpu_change_guard.apply_lock_minutes,
    )
    if cancelled:
        logger.info(
            "Cancelled %s open spec change request(s) on transfer of vmid=%s",
            cancelled,
            vmid,
        )

    audit_service.log_action(
        session=session,
        user_id=actor.id,
        vmid=vmid,
        action="resource_transfer",
        details=(
            f"Transferred resource {vmid} from "
            f"{previous_owner.email if previous_owner else previous_owner_id} "
            f"to {target.email} (keep_access={keep_access})"
        ),
        commit=False,
    )
    session.commit()
    logger.info("Resource %s transferred to %s by %s", vmid, target.email, actor.email)
    return ResourceTransferResponse(
        vmid=vmid,
        new_owner_id=target.id,
        new_owner_email=target.email,
        message=t("resource_settings.transferred", email=target.email),
    )


__all__ = [
    "add_share",
    "list_shares",
    "remove_share",
    "transfer_ownership",
    "user_has_share",
]
