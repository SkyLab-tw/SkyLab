"""Operation-level access rules for personal and teaching-class resources.

師生關係只有一種來源：TeachingClass.owner_id 是老師，Resource.teaching_class_id
把機器掛到班級。老師對班級底下每台學生機器都有擁有者層級的管理權；學生對
課堂機只有使用權（開關機、主控台），防火牆、快照、規格這類設定不開放。
"""

import logging
import uuid
from typing import Any

from sqlmodel import Session, select

from app.core.authorizers import (
    can_bypass_resource_ownership,
    require_resource_access,
    require_teaching_access,
)
from app.core.i18n import t
from app.exceptions import NotFoundError, PermissionDeniedError
from app.models import (
    QuickPracticeSessionMachine,
    Resource,
    TeachingClass,
    TeachingClassStatus,
    VMRequest,
)
from app.repositories import resource as resource_repo

logger = logging.getLogger(__name__)


def ensure_not_in_recycle_bin(*, session: Session, vmid: int) -> None:
    """資源回收桶裡的機器對每個人都不存在，管理員也一樣。

    機器還在 PVE 上，管理員的檢查又不看資料列：少了這一步，管理員照樣能從
    網址或 API 開機、開主控台、改設定。要用就先到資源回收桶還原。

    「不看資料列就放行」的路都要呼叫：管理員放行、被分享的使用者。其他人的檢查
    本來就要先讀到資料列，而回收桶裡的資料列讀不到，自然過不了。
    """
    if resource_repo.is_resource_trashed(session=session, vmid=vmid):
        raise NotFoundError(t("access.resource_not_found", vmid=vmid))


def require_resource_ownership(*, session: Session, user: Any, vmid: int) -> None:
    """擁有者層級的存取（``api.deps.proxmox.check_resource_ownership`` 的本體）。

    管理員一律通過；課堂機的學生擁有者在班級仍 active 時可用，班級老師可用；
    個人機只看 ``user_id``。不符合時拋 PermissionDeniedError。
    """
    if can_bypass_resource_ownership(user):
        ensure_not_in_recycle_bin(session=session, vmid=vmid)
        return

    # Check if the resource exists in the database
    db_resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)

    if not db_resource:
        # Resource not in database - deny access for non-superusers
        logger.warning(
            f"User {user.email} attempted to access unregistered resource {vmid}"
        )
        raise PermissionDeniedError(t("resource_access.no_permission"))

    if db_resource.teaching_class_id:
        teaching_class = session.get(TeachingClass, db_resource.teaching_class_id)
        if teaching_class is None:
            raise PermissionDeniedError(
                t("resource_access.teaching_class_unassigned")
            )
        if db_resource.user_id != user.id:
            require_teaching_access(user, teaching_class.owner_id)
            return
        if teaching_class.status == TeachingClassStatus.active:
            return
        # 班級不是 active 時只擋學生。開班老師名下也有一套（「老師也要一套
        # 機器」），他管得了班上每台機器，自己那一套不能反而被當成學生擋下，
        # 所以照老師的判斷走；不是老師的人拿到的仍是「不開放學生使用」。
        require_teaching_access(
            user,
            teaching_class.owner_id,
            detail=t("resource_access.teaching_class_inactive"),
        )
        return

    if db_resource.allocation_scope == "teaching_class":
        raise PermissionDeniedError(t("resource_access.teaching_class_scope_lost"))

    try:
        require_resource_access(user, db_resource.user_id)
    except PermissionDeniedError:
        logger.warning(
            f"User {user.email} attempted to access resource {vmid} "
            f"owned by user {db_resource.user_id}"
        )
        raise


def require_resource_use(*, session: Session, user: Any, vmid: int) -> None:
    """使用層級的存取：擁有者／管理員之外，被分享的使用者也能開關機與開主控台。

    ``api.deps.proxmox.check_resource_control_access`` 與批次電源操作共用這一份。
    憑證、快照、規格、對外服務等擁有者層級的操作仍走 ``require_resource_ownership``。
    """
    try:
        require_resource_ownership(session=session, user=user, vmid=vmid)
        return
    except PermissionDeniedError:
        from app.services.resource import sharing_service

        # 分享紀錄不隨機器進資源回收桶移除，查分享時也不看機器的資料列：
        # 不先擋，被分享的人照樣能開關回收桶裡的機器
        ensure_not_in_recycle_bin(session=session, vmid=vmid)
        if sharing_service.user_has_share(session=session, vmid=vmid, user_id=user.id):
            return
        raise


def require_resource_console_access(*, session: Session, user: Any, vmid: int) -> None:
    """Check use permission and the personal resource's active usage window."""
    require_resource_use(session=session, user=user, vmid=vmid)
    if can_bypass_resource_ownership(user):
        return

    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise PermissionDeniedError(t("resource_access.no_permission"))
    # Teaching-class access follows the class lifecycle and after-class
    # practice policy; personal request windows do not apply to it.
    if resource.teaching_class_id:
        return
    # 到期日與核准時段由 start_window_state 統一判斷（與開機檢查同一份）。
    from app.services.resource.resource_service import start_window_state

    reason, _, _ = start_window_state(
        session=session, vmid=vmid, db_resource=resource
    )
    if reason is not None:
        raise PermissionDeniedError(t("resource_access.no_permission"))


def require_resource_management(
    *, session: Session, user: Any, vmid: int
) -> None:
    """Require ownership-level control, not merely class-member use access."""
    if can_bypass_resource_ownership(user):
        ensure_not_in_recycle_bin(session=session, vmid=vmid)
        return
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise PermissionDeniedError(t("resource_access.no_manage_permission"))
    if resource.teaching_class_id:
        teaching_class = session.get(TeachingClass, resource.teaching_class_id)
        if teaching_class is None:
            raise PermissionDeniedError(t("resource_access.teaching_class_unassigned"))
        require_teaching_access(
            user,
            teaching_class.owner_id,
            detail=t("resource_access.teaching_class_manage_forbidden"),
        )
        return
    if resource.allocation_scope == "teaching_class":
        raise PermissionDeniedError(t("resource_access.teaching_class_scope_lost"))
    require_resource_access(user, resource.user_id)


def _is_quick_practice_resource(*, session: Session, resource: Any) -> bool:
    """這台機器是不是快速練習機（與 ``resource.kind.classify`` 同一套判定）。

    班級機優先（有班級歸屬就不算快速練習）；其餘看申請單
    ``request_kind == "quick_template"``，或申請單出現在
    ``QuickPracticeSessionMachine``。沒有 ``request_id`` 的機器不是。
    """
    if resource is None:
        return False
    if getattr(resource, "teaching_class_id", None) or getattr(
        resource, "allocation_scope", None
    ) == "teaching_class":
        return False
    request_id = getattr(resource, "request_id", None)
    if request_id is None:
        return False
    request = session.get(VMRequest, request_id)
    if request is not None and getattr(request, "request_kind", None) == "quick_template":
        return True
    return (
        session.exec(
            select(QuickPracticeSessionMachine.vm_request_id).where(
                QuickPracticeSessionMachine.vm_request_id == request_id
            )
        ).first()
        is not None
    )


def require_firewall_management(*, session: Session, user: Any, vmid: int) -> None:
    """防火牆寫入專用的存取檢查：一般管理權之外，快速練習機一律拒絕。

    拓撲（``get_topology``／``_mark_manageable_nodes``）把快速練習機標成
    ``can_manage=False``，連管理員也一樣；防火牆的連線、規則、對外服務與
    反向代理寫入端點都要走這裡，否則擁有者照樣能把練習機對外發布或改掉
    環境原本的網路隔離。``require_resource_management`` 是一般管理權，
    憑證、快照、刪除等非防火牆操作不因此受限，仍走那一份。
    """
    require_resource_management(session=session, user=user, vmid=vmid)
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if _is_quick_practice_resource(session=session, resource=resource):
        raise PermissionDeniedError(
            t("resource_access.quick_practice_firewall_forbidden")
        )


def list_teaching_class_ids_owned_by(
    *, session: Session, user_id: uuid.UUID
) -> set[uuid.UUID]:
    """``user_id`` 擔任老師（owner）的班級 id 集合。"""
    stmt = select(TeachingClass.id).where(TeachingClass.owner_id == user_id)
    return set(session.exec(stmt).all())


def list_owned_teaching_class_ids(*, session: Session, user: Any) -> set[uuid.UUID]:
    """使用者擔任老師（owner）的班級 id 集合。"""
    return list_teaching_class_ids_owned_by(session=session, user_id=user.id)


def can_manage_resource(
    *, resource: Resource, user: Any, owned_class_ids: set[uuid.UUID]
) -> bool:
    """require_resource_management 的無例外版本，供清單批次標示 can_manage。

    規則必須與 require_resource_management 完全一致：
    - admin 一律可管
    - 課堂機只看班級老師，機器的 user_id（學生）不算
    - 失去班級歸屬的課堂機沒人能管，等管理員回收
    - 個人機只看 user_id
    """
    if can_bypass_resource_ownership(user):
        return True
    if resource.teaching_class_id:
        return resource.teaching_class_id in owned_class_ids
    if resource.allocation_scope == "teaching_class":
        return False
    return bool(resource.user_id == user.id)


def list_reachable_resources(*, session: Session, user: Any) -> list[Resource]:
    """防火牆／NAT／反向代理清單的可見範圍。

    自己的機器（含自己在課堂裡分到的機器）∪ 我擔任老師的班級底下所有學生機器；
    admin 看全部。老師對後者本來就有管理權（require_resource_management），
    這裡只是讓清單跟操作權一致，不然老師在拓撲上根本選不到學生的機器。
    """
    if can_bypass_resource_ownership(user):
        return resource_repo.get_all_resources(session=session)
    own = resource_repo.get_resources_by_user(session=session, user_id=user.id)
    class_ids = list_owned_teaching_class_ids(session=session, user=user)
    if not class_ids:
        return own
    taught = resource_repo.get_resources_by_teaching_classes(
        session=session, teaching_class_ids=class_ids
    )
    seen = {r.vmid for r in own}
    return own + [r for r in taught if r.vmid not in seen]


def list_reachable_vmids(*, session: Session, user: Any) -> set[int]:
    return {r.vmid for r in list_reachable_resources(session=session, user=user)}


__all__ = [
    "can_manage_resource",
    "ensure_not_in_recycle_bin",
    "list_owned_teaching_class_ids",
    "list_reachable_resources",
    "list_reachable_vmids",
    "list_teaching_class_ids_owned_by",
    "require_firewall_management",
    "require_resource_management",
    "require_resource_console_access",
    "require_resource_ownership",
    "require_resource_use",
]
