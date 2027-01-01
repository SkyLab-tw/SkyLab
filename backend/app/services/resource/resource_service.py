import logging
import math
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import wraps
from types import SimpleNamespace
from typing import Any, Literal, NoReturn, ParamSpec, TypeVar

from sqlmodel import Session, col, select

from app.core.authorizers import can_bypass_resource_ownership
from app.core.db import end_read_transaction
from app.core.i18n import t
from app.core.permissions import get_user_role
from app.core.security import decrypt_value
from app.domain.resource_markers import (
    RESOURCE_DELETED_BY_USER_MARKER,
    RESOURCE_DELETED_MARKERS,
    RESOURCE_DELETED_ORPHAN_MARKER,
)
from app.exceptions import (
    AppError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.infrastructure.proxmox.operations import PAUSED_QMP_STATES
from app.models import (
    BatchProvisionJob,
    CourseEnvironment,
    CourseEnvironmentVersion,
    Resource,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStatus,
    User,
    UserRole,
    VMTemplate,
    VMTemplateStatus,
)
from app.models.quick_practice import QuickPracticeSession, QuickPracticeSessionMachine
from app.models.trash import with_trashed
from app.models.vm_request import VMProvisioningStatus, VMRequest, VMRequestStatus
from app.repositories import batch_provision as batch_provision_repo
from app.repositories import resource as resource_repo
from app.repositories import resource_share as share_repo
from app.repositories import reverse_proxy as rp_repo
from app.repositories import spec_change_request as spec_request_repo
from app.repositories import vm_request as vm_request_repo
from app.schemas import ResourcePublic
from app.schemas.resource import (
    BatchActionResponse,
    BatchActionResultItem,
    ExtendSessionResponse,
    ResourceStatus,
    SessionStatusResponse,
)
from app.services.governance.lifecycle_policy import expiry_datetime
from app.services.network import firewall_service
from app.services.proxmox import proxmox_service
from app.services.resource import guest_ssh_login, live_ip, operation_lease_service
from app.services.resource import kind as resource_kind
from app.services.resource.access import (
    list_owned_teaching_class_ids,
    list_teaching_class_ids_owned_by,
    require_resource_management,
    require_resource_use,
)
from app.services.scheduling.recurrence import (
    get_schedule_policy,
    is_in_window,
)
from app.services.security import mining_guard
from app.services.user import audit_service
from app.services.vm import gpu_change_guard, pending_capacity
from app.utils.hostname import from_punycode_hostname

logger = logging.getLogger(__name__)


def _release_read_transaction(session: Session) -> None:
    """在長時間 PVE 等待之前結束外層的讀取交易（測試替身不是真 Session 時跳過）。"""
    if isinstance(session, Session):
        end_read_transaction(session)


def _is_converting_to_template(session: Session, vmid: int) -> bool:
    """這台機器正在轉成範本（範本列是 ``creating``，含資源回收桶裡的）。

    ``platform_template_vmids`` 只認 ready／updating，轉換中的母機要另外查；
    轉換失敗（``failed``）的機器照舊是一般機器，可以開機。
    測試替身不是真 Session 時跳過（呼叫端已以其他方式擋下套用中的範本）。
    """
    if not isinstance(session, Session):
        return False
    statement = with_trashed(
        select(VMTemplate.id)
        .where(VMTemplate.pve_vmid == vmid)
        .where(VMTemplate.status == VMTemplateStatus.creating)
    )
    return session.exec(statement).first() is not None


def _utc_now() -> datetime:
    return datetime.now(UTC)


_START_BLOCK_MESSAGES = {
    "class_inactive": "resource.teaching_class_not_active",
    "expired": "resource.start_expired",
    "window_not_started": "resource.start_window_not_started",
    "window_ended": "resource.start_window_ended",
}


def _enforce_start_window(*, session: Session, vmid: int) -> None:
    # 與卡片的 start_blocked_reason 共用 start_window_state：班級狀態、
    # 到期日與核准時段都在那裡判斷，這裡只把原因翻成訊息。
    reason, _start_at, _end_at = start_window_state(session=session, vmid=vmid)
    _raise_start_blocked(reason)


StartBlockReason = Literal[
    "class_inactive", "expired", "window_not_started", "window_ended"
]


def _raise_start_blocked(reason: StartBlockReason | None) -> None:
    if reason is not None:
        raise BadRequestError(t(_START_BLOCK_MESSAGES[reason]))


_UNSET: Any = object()


def _is_active_teaching_class_status(status: Any) -> bool:
    return getattr(status, "value", status) == TeachingClassStatus.active


def start_window_state(
    *,
    session: Session,
    vmid: int,
    db_resource: Any | None = None,
    latest_request: Any = _UNSET,
    teaching_class_status: Any = _UNSET,
) -> tuple[StartBlockReason | None, datetime | None, datetime | None]:
    """不能開機的原因：回傳（原因, 時段起, 時段迄）。

    開機檢查（_enforce_start_window）與機器資料（ResourcePublic.start_blocked_reason）
    共用這一份判斷，卡片上「能不能開」才會跟實際按下去的結果一致。
    班級機：班級不是 active 就擋（class_inactive）；active 時不受申請時段與
    到期日限制（上課時段只管自動開關機、課後練習照常開機），回 (None, None, None)。
    個人機：到期日已過就擋（expired，與主控台檢查同一條界線），否則看核准時段。
    ``latest_request`` 給清單頁傳入批次查好的結果（None 表示查過、沒有）；
    ``teaching_class_status`` 給清單頁傳入批次查好的班級狀態（沒有就自己查）。
    """
    if db_resource is None:
        db_resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if db_resource is not None and getattr(db_resource, "teaching_class_id", None):
        if teaching_class_status is _UNSET:
            teaching_class = session.get(
                TeachingClass, db_resource.teaching_class_id
            )
            if teaching_class is None:
                return "class_inactive", None, None
            teaching_class_status = teaching_class.status
        if not _is_active_teaching_class_status(teaching_class_status):
            return "class_inactive", None, None
        return None, None, None
    expiry_date = getattr(db_resource, "expiry_date", None)
    if expiry_date is not None and _utc_now() >= expiry_datetime(expiry_date):
        return "expired", None, None
    # 時段看機器自己的來源申請（resources.request_id）；沒有才找同 VMID 尚未
    # 結案的 approved 申請（見 vm_request_repo.get_window_request_for_vmid）
    request = (
        vm_request_repo.get_window_request_for_vmid(
            session=session,
            vmid=vmid,
            source_request_id=getattr(db_resource, "request_id", None),
        )
        if latest_request is _UNSET
        else latest_request
    )
    # 機器刪除／轉範本後申請單仍是 approved、也保留 vmid（稽核用）；PVE 會把同一個
    # VMID 配給下一台新機器，不能拿已結案申請的時段去擋那台新機器開機與主控台
    if getattr(request, "resource_warning", None) in RESOURCE_DELETED_MARKERS:
        return None, None, None
    if not request or not request.start_at or not request.end_at:
        return None, None, None

    start_at = _ensure_utc(request.start_at)
    end_at = _ensure_utc(request.end_at)
    now = _utc_now()
    if now < start_at:
        return "window_not_started", start_at, end_at
    if now >= end_at:
        return "window_ended", start_at, end_at
    return None, start_at, end_at


@operation_lease_service.leased_writer("lxc_platform_key")
def ensure_lxc_platform_key(*, session: Session, node: str, vmid: int) -> bool:
    """Ensure the DB-managed platform key is present after an LXC start.

    LXC template clones may be created while stopped, so the clone worker cannot
    use ``pct exec`` to write ``authorized_keys``.  Managed start and reset
    paths call this helper; the underlying write is idempotent and has its own
    startup retry window.  Failure is logged but does not undo a successful PVE
    start.
    """
    try:
        resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
        public_key = str(getattr(resource, "ssh_public_key", None) or "").strip()
        if not public_key:
            logger.warning(
                "Cannot sync platform SSH key for LXC %s: DB public key missing",
                vmid,
            )
            return False

        from app.services.template.clone_service import (
            inject_lxc_platform_key,
        )

        operation_lease_service.ensure_current_owner(session, vmid)
        # SSH 寫入可能等一陣子：外層讀取交易先結束，租約的續約用獨立連線
        _release_read_transaction(session)
        synced = inject_lxc_platform_key(node, vmid, public_key)
        if not synced:
            logger.warning("Platform SSH key sync did not complete for LXC %s", vmid)
        return synced
    except ConflictError:
        raise
    except Exception:
        logger.warning(
            "Platform SSH key sync failed for LXC %s", vmid, exc_info=True
        )
        return False


@operation_lease_service.leased_writer("lxc_login_password")
def ensure_lxc_login_password(
    *,
    session: Session,
    node: str,
    vmid: int,
    reapply_recorded: bool = False,
) -> bool:
    """Write the recorded root password into an LXC after it starts.

    An LXC cloned from a template only accepts a password through ``pct exec``
    once it is running. Machines created while stopped (class machines with a
    schedule) keep the password in a pending column; the first managed start
    applies it and promotes it to the matching recorded column.

    Two kinds of password are recorded: one the platform generated (encrypted,
    shown on the credentials card) and one the user chose (SHA-512 crypt hash
    only, written with ``chpasswd -e``). A resource holds at most one of them.

    ``reapply_recorded`` is for the reset path: a snapshot rollback restores the
    guest's ``/etc/shadow``, which may predate the applied password, so the
    recorded password is written again. Ordinary starts never re-apply — that
    would silently undo a password the user changed inside the guest.

    Best-effort like the key sync: failure is logged, the pending value is kept
    for the next start, and a successful PVE start is never turned into an error.
    """
    try:
        resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
        if resource is None:
            return False
        pending_plain = resource.login_password_pending_encrypted
        pending_hash = resource.login_password_pending_hash
        if pending_plain:
            secret, hashed = decrypt_value(pending_plain), False
        elif pending_hash:
            secret, hashed = pending_hash, True
        elif reapply_recorded and resource.login_password_encrypted:
            secret, hashed = decrypt_value(resource.login_password_encrypted), False
        elif reapply_recorded and resource.login_password_hash:
            secret, hashed = resource.login_password_hash, True
        else:
            return False

        from app.services.template.clone_service import (
            set_lxc_root_password,
        )

        operation_lease_service.ensure_current_owner(session, vmid)
        # SSH 寫入可能等一陣子：外層讀取交易先結束，租約的續約用獨立連線
        _release_read_transaction(session)
        if not set_lxc_root_password(node, vmid, secret, hashed=hashed):
            logger.warning("Login password was not applied to LXC %s", vmid)
            return False
        if pending_plain or pending_hash:
            if not _promote_pending_login_password(
                session=session, resource=resource, vmid=vmid
            ):
                return False
            logger.info("Applied pending login password to LXC %s", vmid)
        return True
    except ConflictError:
        raise
    except Exception:
        logger.warning(
            "Login password sync failed for LXC %s", vmid, exc_info=True
        )
        return False


def _promote_pending_login_password(
    *, session: Session, resource: Any, vmid: int
) -> bool:
    """已寫進機器的待套用密碼轉成正式欄位並 commit；失敗只撤銷自己這一步。

    寫入包在 savepoint 裡：flush 失敗只回滾這段，呼叫端的 session 與它之前的
    變更都還能用（開機流程後面還要寫 auto-stop 與稽核）。COMMIT 本身失敗時
    整個交易已作廢，只能回滾讓 session 回到可用狀態。兩種情況 DB 的待套用
    密碼都還在，下次受管開機會再套用一次（同一組密碼，重寫無害）。
    """
    try:
        with _savepoint(session):
            if resource.login_password_pending_encrypted:
                resource.login_password_encrypted = (
                    resource.login_password_pending_encrypted
                )
                resource.login_password_hash = None
            else:
                resource.login_password_hash = resource.login_password_pending_hash
                resource.login_password_encrypted = None
            resource.login_password_pending_encrypted = None
            resource.login_password_pending_hash = None
            session.add(resource)
    except Exception:
        if not getattr(session, "is_active", True):
            session.rollback()
        logger.error(
            "Failed to record the applied login password for LXC %s; keeping it "
            "pending for the next start",
            vmid,
            exc_info=True,
        )
        return False
    try:
        session.commit()
    except Exception:
        session.rollback()
        logger.error(
            "Failed to commit the applied login password for LXC %s; keeping it "
            "pending for the next start",
            vmid,
            exc_info=True,
        )
        return False
    return True


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _resource_type_for_request(resource_type: str | None) -> str:
    return "qemu" if resource_type == "vm" else (resource_type or "")


def _normalize_live_resource_status(value: object) -> ResourceStatus:
    status = str(value or "").strip().lower()
    if status in PAUSED_QMP_STATES:
        # 停在開機前、或系統自己睡眠的 VM 也一樣：按「啟動」才會恢復執行
        return "paused"
    if status in {"running", "stopped"}:
        return status  # type: ignore[return-value]
    return "unknown"


def _mark_booting(items: list[ResourcePublic]) -> None:
    """PVE 說 running 但開機 task 還在跑的機器改標 ``starting``（主控台尚不可用）。"""
    running = [item for item in items if item.status == "running" and item.vmid]
    if not running:
        return
    booting = proxmox_service.list_booting_vmids(item.node for item in running)
    for item in running:
        if item.vmid in booting:
            item.status = "starting"


def _allocation_scope(value: object) -> Literal["personal", "teaching_class"]:
    return "teaching_class" if value == "teaching_class" else "personal"


def _control_policy(value: object) -> Literal["owner", "class_member"]:
    return "class_member" if value == "class_member" else "owner"


def _placeholder_resource_status(req) -> ResourceStatus:
    if req.provisioning_status == VMProvisioningStatus.failed or req.provisioning_error:
        return "failed"
    start_at = _ensure_utc(req.start_at)
    if start_at is not None and start_at > _utc_now():
        return "scheduled"
    return "provisioning"


def _placeholder_public(req: VMRequest) -> ResourcePublic:
    """已核准、機器還沒出現在 PVE 的申請：清單上的佔位列（已排程／開通中／建立失敗）。"""
    return ResourcePublic(
        vmid=req.vmid,
        request_id=req.id,
        name=from_punycode_hostname(req.hostname),
        status=_placeholder_resource_status(req),
        node=req.actual_node or req.assigned_node or req.desired_node or "",
        type=_resource_type_for_request(req.resource_type),
        is_placeholder=True,
        can_control=False,
        environment_type=req.environment_type,
        os_info=req.os_info,
        expiry_date=req.expiry_date,
        created_at=_ensure_utc(req.created_at),
        maxcpu=req.cores,
        maxmem=req.memory * 1024 * 1024 if req.memory else None,
    )


def _pending_placeholders_for_admin(
    *,
    session: Session,
    shown_vmids: set[int],
    node: str | None,
    viewer_id: uuid.UUID | None,
) -> list[ResourcePublic]:
    """管理員清單：全站已核准、機器還沒建出來的申請（新到舊）。

    只列「真的還沒有機器」的：vmid 已出現在 PVE 的略過；已有 Resource 列的也略過
    （機器建過了，PVE 沒列出來是節點離線之類，不能標成開通中）。
    """
    statement = select(VMRequest).where(
        VMRequest.status == VMRequestStatus.approved,
        col(VMRequest.resource_warning).is_(None)
        | col(VMRequest.resource_warning).not_in(sorted(RESOURCE_DELETED_MARKERS)),
    )
    if shown_vmids:
        statement = statement.where(
            col(VMRequest.vmid).is_(None)
            | col(VMRequest.vmid).not_in(sorted(shown_vmids))
        )
    requests = [
        req
        for req in session.exec(
            statement.order_by(col(VMRequest.created_at).desc())
        ).all()
        if not (req.vmid and req.vmid in shown_vmids)
        and req.resource_warning not in RESOURCE_DELETED_MARKERS
    ]
    request_vmids = sorted({req.vmid for req in requests if req.vmid})
    if request_vmids:
        built_vmids = {
            row.vmid
            for row in session.exec(
                select(Resource).where(col(Resource.vmid).in_(request_vmids))
            ).all()
        }
        requests = [req for req in requests if req.vmid not in built_vmids]
    if not requests:
        return []

    names = resource_kind.user_display_names(
        session, {req.user_id for req in requests}
    )
    placeholders: list[ResourcePublic] = []
    for req in requests:
        public = _placeholder_public(req)
        if node and public.node != node:
            continue
        # 來源徽章：申請單種類就夠判斷（快速練習／課程實驗／個人申請）
        public.machine_kind = resource_kind.classify(
            SimpleNamespace(teaching_class_id=None, allocation_scope="personal"),
            request_kind=req.request_kind,
        )
        # 同 list_all：自己的不標擁有者（owner_name「機器不是自己的時才有值」）
        if req.user_id != viewer_id:
            public.owner_name = names.get(req.user_id)
        placeholders.append(public)
    return placeholders


def _is_practice_resource(
    session: Session,
    db_resource,
    known_ids: set[uuid.UUID] | None,
) -> bool:
    """機器是否為快速練習機器（規格被環境版本鎖定）。

    清單頁傳入預先批次查好的 ``known_ids``（``resource_kind.practice_request_ids``）；
    單筆查詢傳 None，就只查這一張申請單。
    """
    request_id = getattr(db_resource, "request_id", None)
    if request_id is None:
        return False
    if known_ids is not None:
        return request_id in known_ids
    return (
        session.exec(
            select(QuickPracticeSessionMachine.vm_request_id).where(
                QuickPracticeSessionMachine.vm_request_id == request_id
            )
        ).first()
        is not None
    )


def _public_url(rule) -> str:
    scheme = "https" if rule.enable_https else "http"
    return f"{scheme}://{rule.domain}"


def public_urls_by_vmid(
    session: Session, vmids: Iterable[int | None]
) -> dict[int, list[str]]:
    """每台機器的對外網址（反向代理規則組出的 URL）。

    清單頁一次查完所有機器，沒有網址的機器不會出現在結果裡。
    只讀 DB 的反向代理紀錄，不打 Proxmox；查不到（DB 出錯）時回空，
    不讓「我的資源」整頁掛掉。
    """
    wanted = sorted({int(vmid) for vmid in vmids if vmid is not None})
    if not wanted:
        return {}
    try:
        rules = rp_repo.list_rules_by_vmids(session, wanted)
    except Exception as exc:
        logger.warning(
            "Failed to load reverse proxy rules for %s vmid(s): %s", len(wanted), exc
        )
        try:
            session.rollback()
        except Exception:
            pass  # 連線已壞時 rollback 也會失敗；此處只是盡力清理，回空結果即可
        return {}
    urls: dict[int, list[str]] = {}
    for rule in sorted(rules, key=lambda r: (r.vmid, r.internal_port, r.domain)):
        urls.setdefault(rule.vmid, []).append(_public_url(rule))
    return urls


def _teaching_display_names(
    *, session: Session, db_resources: Iterable[Any]
) -> dict[int, str]:
    """幫沒有 os_info 的舊班級機器，關聯回老師拓撲的顯示名。

    commit 87bd0880 之前供裝的機器 DB 沒有 os_info，清單只能退回
    cls-xxx-2-1 這種主機名。這裡沿既有外鍵關聯回查，只讀不寫：

    1. Resource.batch_job_id → TeachingClassMachineNode.batch_job_id，
       直接對上老師拓撲的那台機器（node.name）。
    2. 節點被重新佈建後 batch_job_id 會指向新 job，對不上的 job 改由
       template_params 的 ip_reservation_prefix（``{class_id}:{node_key}``，
       node_key 跨重試穩定）反查。
    3. 最後以 source_template_id / Resource.template_id → VMTemplate.name
       的範本名收尾。

    查不到的機器不補名，呼叫端維持原本的主機名顯示。
    """
    targets = [
        r
        for r in db_resources
        if r is not None
        and not ((getattr(r, "os_info", None) or "").strip())
        and getattr(r, "teaching_class_id", None)
        and (
            getattr(r, "batch_job_id", None) or getattr(r, "template_id", None)
        )
    ]
    if not targets:
        return {}

    class_ids = {getattr(r, "teaching_class_id", None) for r in targets}
    nodes = list(
        session.exec(
            select(TeachingClassMachineNode).where(
                col(TeachingClassMachineNode.class_id).in_(class_ids)
            )
        ).all()
    )
    node_by_job = {n.batch_job_id: n for n in nodes if n.batch_job_id}
    node_by_class_key = {(n.class_id, n.node_key): n for n in nodes}

    # 重新佈建過的節點：batch_job_id 對不上時，用 job 的 node_key 反查
    params_by_job: dict[uuid.UUID, dict[str, Any]] = {}
    jobs_needed = [
        job_id
        for job_id in {
            getattr(r, "batch_job_id", None) for r in targets
            if getattr(r, "batch_job_id", None)
        }
        if job_id not in node_by_job
    ]
    if jobs_needed:
        for job in session.exec(
            select(BatchProvisionJob).where(
                col(BatchProvisionJob.id).in_(jobs_needed)
            )
        ).all():
            params = batch_provision_repo.job_params(job)
            prefix = params.get("ip_reservation_prefix")
            if isinstance(prefix, str) and ":" in prefix:
                params_by_job[job.id] = params

    def _node_for(resource: Any) -> TeachingClassMachineNode | None:
        batch_job_id = getattr(resource, "batch_job_id", None)
        if not batch_job_id:
            return None
        node = node_by_job.get(batch_job_id)
        if node is not None:
            return node
        prefix = (params_by_job.get(batch_job_id) or {}).get(
            "ip_reservation_prefix"
        )
        if not isinstance(prefix, str) or ":" not in prefix:
            return None
        node_key = prefix.split(":", 1)[1]
        return node_by_class_key.get(
            (getattr(resource, "teaching_class_id", None), node_key)
        )

    # 範本名：節點綁定的系統範本（老師拓撲選的）＋ qemu 克隆來源範本
    template_ids = {
        n.source_template_id for n in nodes if n.source_template_id is not None
    }
    pve_vmids = {
        getattr(r, "template_id", None) for r in targets
        if getattr(r, "template_id", None)
    }
    tpl_name_by_id: dict[uuid.UUID, str] = {}
    tpl_name_by_pve: dict[int, str] = {}
    if template_ids:
        for template in session.exec(
            select(VMTemplate).where(col(VMTemplate.id).in_(template_ids))
        ).all():
            tpl_name_by_id[template.id] = template.name
    if pve_vmids:
        for template in session.exec(
            select(VMTemplate).where(
                col(VMTemplate.pve_vmid).in_(pve_vmids),
                # 同一 VMID 可能有已刪除的舊範本列（partial unique），只取現役的
                VMTemplate.status != VMTemplateStatus.deleted,
            )
        ).all():
            tpl_name_by_pve[template.pve_vmid] = template.name

    display: dict[int, str] = {}
    for r in targets:
        node = _node_for(r)
        name = None
        if node is not None:
            name = (node.name or "").strip() or None
            if name is None and node.source_template_id:
                name = tpl_name_by_id.get(node.source_template_id)
        template_id = getattr(r, "template_id", None)
        if name is None and template_id:
            name = tpl_name_by_pve.get(template_id)
        if name:
            display[getattr(r, "vmid", None)] = name
    return display


@dataclass
class _ListPrefetch:
    """清單頁一次批次查好的資料，_build_resource_public 逐台組裝時直接取用。"""

    ips: dict[int, str | None] = field(default_factory=dict)
    teaching_classes: dict[uuid.UUID, TeachingClass] = field(default_factory=dict)
    source_requests: dict[uuid.UUID, VMRequest] = field(default_factory=dict)
    window_requests: dict[int, VMRequest] = field(default_factory=dict)
    environment_names: dict[int, str] = field(default_factory=dict)


def _prefetch_list(
    session: Session, pairs: list[tuple[dict, Any]]
) -> _ListPrefetch:
    entries = [entry for entry, _db in pairs if entry.get("vmid") is not None]
    # guest agent 沒回應的機器一台要卡 3 秒，live_ip 限時查、來不及的用快取
    live = live_ip.probe_live_ips(entries, proxmox_service.get_ip_address)
    db_rows = [db for _entry, db in pairs if db is not None]
    class_ids = {
        db.teaching_class_id
        for db in db_rows
        if db.allocation_scope == "teaching_class" and db.teaching_class_id
    }
    request_ids = {db.request_id for db in db_rows if db.request_id}
    window_rows = [
        db for db in db_rows if not getattr(db, "teaching_class_id", None)
    ]
    teaching_classes = (
        {
            tc.id: tc
            for tc in session.exec(
                select(TeachingClass).where(col(TeachingClass.id).in_(class_ids))
            ).all()
        }
        if class_ids
        else {}
    )
    source_requests = (
        {
            req.id: req
            for req in session.exec(
                select(VMRequest).where(col(VMRequest.id).in_(request_ids))
            ).all()
        }
        if request_ids
        else {}
    )
    # 使用時段與 start_window_state 同一套規則：有來源申請就用它，其餘才依
    # VMID 找尚未結案的 approved 申請
    window_requests: dict[int, VMRequest] = {}
    for db in window_rows:
        source = source_requests.get(db.request_id) if db.request_id else None
        if source is not None and source.vmid == db.vmid:
            window_requests[db.vmid] = source
    window_requests.update(
        vm_request_repo.get_latest_approved_vm_requests_by_vmids(
            session=session,
            vmids=[db.vmid for db in window_rows if db.vmid not in window_requests],
            skip_closed=True,
        )
    )
    return _ListPrefetch(
        ips=resource_repo.sync_ip_cache_many(session=session, live_ips=live),
        teaching_classes=teaching_classes,
        source_requests=source_requests,
        window_requests=window_requests,
        environment_names=_course_environment_names(session, db_rows, teaching_classes),
    )


def _course_environment_names(
    session: Session,
    db_rows: list,
    teaching_classes: dict[uuid.UUID, TeachingClass],
) -> dict[int, str]:
    """機器依據的課程環境名稱（vmid → 名稱），清單頁整批查，最多兩次查詢。

    班級機看班級釘選的版本，快速練習機看練習場次的版本；個人申請、共享機器沒有課程環境。
    環境沒取名的不放進結果，呼叫端維持主機名。
    """
    version_by_vmid: dict[int, uuid.UUID] = {}
    practice_vmid_by_request: dict[uuid.UUID, int] = {}
    for db in db_rows:
        if db.vmid is None:
            continue
        teaching_class = (
            teaching_classes.get(db.teaching_class_id)
            if db.allocation_scope == "teaching_class" and db.teaching_class_id
            else None
        )
        if teaching_class is not None:
            if teaching_class.course_version_id:
                version_by_vmid[db.vmid] = teaching_class.course_version_id
        elif db.request_id:
            # 只有快速練習的申請單在練習場次裡有對應，其他申請單查不到就沒有環境名稱
            practice_vmid_by_request[db.request_id] = db.vmid
    if practice_vmid_by_request:
        for request_id, version_id in session.exec(
            select(
                QuickPracticeSessionMachine.vm_request_id,
                QuickPracticeSession.environment_version_id,
            )
            .join(
                QuickPracticeSession,
                QuickPracticeSessionMachine.session_id == QuickPracticeSession.id,
            )
            .where(
                col(QuickPracticeSessionMachine.vm_request_id).in_(
                    list(practice_vmid_by_request)
                )
            )
        ).all():
            if version_id is not None:
                version_by_vmid[practice_vmid_by_request[request_id]] = version_id
    if not version_by_vmid:
        return {}
    names = dict(
        session.exec(
            select(CourseEnvironmentVersion.id, CourseEnvironment.name)
            .join(
                CourseEnvironment,
                CourseEnvironment.id == CourseEnvironmentVersion.environment_id,
            )
            .where(col(CourseEnvironmentVersion.id).in_(set(version_by_vmid.values())))
        ).all()
    )
    result: dict[int, str] = {}
    for vmid, version_id in version_by_vmid.items():
        name = (names.get(version_id) or "").strip()
        if name:
            result[vmid] = name
    return result


def _build_resource_public(
    resource: dict,
    db_resource,
    node: str,
    vm_type: str,
    session: Session,
    known_practice_ids: set[uuid.UUID] | None = None,
    public_urls: dict[int, list[str]] | None = None,
    display_names: dict[int, str] | None = None,
    prefetch: _ListPrefetch | None = None,
) -> ResourcePublic:
    vmid = resource.get("vmid")
    # 清單頁會先把所有機器的對外網址批次查好傳進來；單筆查詢就現查這一台。
    if public_urls is None and vmid is not None:
        public_urls = public_urls_by_vmid(session, [vmid])
    # 清單頁批次查好 IP／班級／申請單；單筆查詢就只查這一台
    if prefetch is None:
        prefetch = _prefetch_list(session, [(resource, db_resource)])
    class_governed = bool(
        db_resource and db_resource.allocation_scope == "teaching_class"
    )
    # 課堂與快速練習的機器都照課程環境版本建立，規格不接受個別調整。
    is_practice = _is_practice_resource(session, db_resource, known_practice_ids)
    spec_fixed = class_governed or is_practice
    class_available = not class_governed
    teaching_class_name: str | None = None
    teaching_class: TeachingClass | None = None
    if class_governed and db_resource.teaching_class_id:
        teaching_class = prefetch.teaching_classes.get(db_resource.teaching_class_id)
        class_available = bool(
            teaching_class
            and teaching_class.status == TeachingClassStatus.active
        )
        teaching_class_name = teaching_class.name if teaching_class else None
    # 線上：即時 IP（已寫回快取）；離線：DB 快取或佈建時分配的 IP
    ip_address = prefetch.ips.get(vmid) if vmid is not None else None
    course_environment_name = (
        prefetch.environment_names.get(vmid)
        if db_resource is not None and vmid is not None
        else None
    )
    start_blocked_reason, window_start_at, window_end_at = (None, None, None)
    if vmid is not None:
        start_blocked_reason, window_start_at, window_end_at = start_window_state(
            session=session,
            vmid=vmid,
            db_resource=db_resource,
            latest_request=(
                prefetch.window_requests.get(vmid) if db_resource is not None else _UNSET
            ),
            teaching_class_status=(
                teaching_class.status if teaching_class is not None else _UNSET
            ),
        )
    quick_practice_limited = False
    source_kind: str | None = None
    if db_resource and db_resource.request_id:
        source_request = prefetch.source_requests.get(db_resource.request_id)
        source_kind = source_request.request_kind if source_request else None
        quick_practice_limited = source_kind == "quick_template"
    return ResourcePublic(
        vmid=resource.get("vmid"),
        request_id=db_resource.request_id if db_resource else None,
        teaching_class_id=db_resource.teaching_class_id if db_resource else None,
        allocation_scope=_allocation_scope(
            db_resource.allocation_scope if db_resource else None
        ),
        control_policy=_control_policy(
            db_resource.control_policy if db_resource else None
        ),
        name=from_punycode_hostname(resource.get("name", "")),
        status=_normalize_live_resource_status(resource.get("status")),
        node=node,
        type=vm_type,
        can_control=class_available,
        can_delete=not class_governed,
        can_request_spec_change=not spec_fixed,
        can_extend=class_available and not quick_practice_limited,
        environment_type=db_resource.environment_type if db_resource else None,
        os_info=(
            (db_resource.os_info or (display_names or {}).get(vmid))
            if db_resource
            else None
        ),
        guest_os=getattr(db_resource, "guest_os", None) if db_resource else None,
        expiry_date=db_resource.expiry_date if db_resource else None,
        created_at=_ensure_utc(getattr(db_resource, "created_at", None)),
        ip_address=ip_address,
        ssh_public_key=db_resource.ssh_public_key if db_resource else None,
        has_login_password=bool(
            db_resource.login_password_encrypted if db_resource else None
        ),
        cpu=resource.get("cpu"),
        maxcpu=resource.get("maxcpu"),
        mem=resource.get("mem"),
        maxmem=resource.get("maxmem"),
        uptime=resource.get("uptime"),
        auto_stop_at=(
            _ensure_utc(getattr(db_resource, "auto_stop_at", None)) if db_resource else None
        ),
        auto_stop_reason=(
            getattr(db_resource, "auto_stop_reason", None) if db_resource else None
        ),
        idle_since=_ensure_utc(db_resource.idle_since) if db_resource else None,
        scheduled_deletion_at=(
            _ensure_utc(getattr(db_resource, "scheduled_deletion_at", None))
            if db_resource
            else None
        ),
        mining_exempt=bool(db_resource.mining_exempt) if db_resource else False,
        machine_kind=resource_kind.classify(
            db_resource, is_practice=is_practice, request_kind=source_kind
        ),
        teaching_class_name=teaching_class_name,
        course_environment_name=course_environment_name,
        public_urls=list((public_urls or {}).get(vmid, [])) if vmid is not None else [],
        start_blocked_reason=start_blocked_reason,
        window_start_at=window_start_at,
        window_end_at=window_end_at,
    )


def _mark_shared(public: ResourcePublic, db_resource, session: Session) -> None:
    """被分享的機器只能「用」，擁有者層級的動作全部關掉。"""
    owner = session.get(User, db_resource.user_id)
    public.access_role = "shared"
    public.machine_kind = "shared"
    public.can_manage = False
    public.can_delete = False
    public.can_request_spec_change = False
    public.can_extend = False
    public.owner_email = owner.email if owner else None
    public.owner_name = (owner.full_name or owner.email) if owner else None


def annotate_access_for_user(
    *, session: Session, public: ResourcePublic, user
) -> ResourcePublic:
    """替單筆資源標上目前使用者的關係（擁有者／被分享／課堂成員／管理員）與可管理與否。"""
    if public.vmid is None:
        return public
    db_resource = resource_repo.get_resource_by_vmid(session=session, vmid=public.vmid)
    if db_resource is None:
        public.access_role = "admin" if can_bypass_resource_ownership(user) else "owner"
        return public

    owned_class_ids = list_owned_teaching_class_ids(session=session, user=user)
    public.class_relation = resource_kind.class_relation_for(
        db_resource, viewer_id=user.id, owned_class_ids=owned_class_ids
    )
    if db_resource.user_id != user.id:
        public.owner_name = resource_kind.user_display_names(
            session, [db_resource.user_id]
        ).get(db_resource.user_id)

    if db_resource.user_id == user.id:
        public.access_role = (
            "class_member"
            if db_resource.allocation_scope == "teaching_class"
            else "owner"
        )
    elif public.class_relation == "teacher":
        public.access_role = "class_teacher"
    elif can_bypass_resource_ownership(user):
        public.access_role = "admin"
    elif share_repo.get_share(session=session, vmid=public.vmid, user_id=user.id):
        _mark_shared(public, db_resource, session)
        return public
    else:
        public.access_role = "admin"

    try:
        require_resource_management(session=session, user=user, vmid=public.vmid)
        public.can_manage = True
    except PermissionDeniedError:
        public.can_manage = False
    return public


def get_by_vmid(
    *, session: Session, vmid: int, resource_info: dict,
) -> ResourcePublic:
    """Get a single resource with merged Proxmox + DB data."""
    vm_type = resource_info.get("type", "")
    vm_node = resource_info.get("node", "")
    db_resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    display_names = (
        _teaching_display_names(session=session, db_resources=[db_resource])
        if db_resource is not None
        else {}
    )
    public = _build_resource_public(
        resource_info, db_resource, vm_node, vm_type, session,
        display_names=display_names,
    )
    _mark_booting([public])
    return public


def _apply_deleting_overlay(
    *, session: Session, items: list[ResourcePublic]
) -> None:
    """把刪除佇列中（pending/running）的機器標成 ``deleting`` 並關掉操作權。

    刪除走背景佇列，機器在 PVE 上還留一段時間；不疊這層，清單重抓後機器
    會以原本的狀態（執行中／已關機）復活，使用者會以為刪除沒有成功。
    ``list_by_user`` 與管理員的 ``list_all`` 共用同一份判斷。
    """
    vmids = [item.vmid for item in items if item.vmid is not None]
    if not vmids:
        return
    from app.services.resource import deletion_service

    deleting_map = deletion_service.list_active_for_vmids(
        session=session, vmids=vmids
    )
    for item in items:
        if item.vmid in deleting_map:
            item.status = "deleting"
            item.can_control = False


def list_all(
    *, session: Session, node: str | None = None, viewer_id: uuid.UUID | None = None
) -> list[ResourcePublic]:
    try:
        # 範本母機不是機器：PVE 範本看旗標，平台範本（PVE 端未轉換）看 DB
        template_vmids = proxmox_service.platform_template_vmids()
        # 資源回收桶裡的機器還在 PVE 上，但資料列查不到：不排除的話會被當成
        # 「PVE 上有、平台沒登記」的機器列出來
        trashed_vmids = resource_repo.trashed_vmids(session=session)
        # 寬鬆清單：部分連線失敗時只回回答得上來的連線，沒答上來的
        # 連線下面要補成 unknown，不可讓那條連線上的機器從清單消失。
        all_resources, unreachable_connections = (
            proxmox_service.list_all_resources_with_unreachable()
        )
        resources = [
            r
            for r in all_resources
            if r.get("template") != 1
            and r.get("vmid") not in template_vmids
            and r.get("vmid") not in trashed_vmids
        ]
        known_practice_ids = resource_kind.practice_request_ids(session)
        public_urls = public_urls_by_vmid(
            session, [r.get("vmid") for r in resources]
        )
        result = []
        owner_ids: dict[int, uuid.UUID] = {}
        entries = [r for r in resources if not (node and r.get("node") != node)]
        db_by_vmid = resource_repo.get_resources_by_vmids(
            session=session, vmids=[r.get("vmid") for r in entries]
        )
        pairs: list[tuple[dict, Any]] = []
        for r in entries:
            vmid = r.get("vmid")
            db_resource = db_by_vmid.get(vmid)
            pairs.append((r, db_resource))
            if db_resource is not None:
                owner_ids[vmid] = db_resource.user_id
        display_names = _teaching_display_names(
            session=session, db_resources=[db for _, db in pairs]
        )
        prefetch = _prefetch_list(session, pairs)
        for r, db_resource in pairs:
            result.append(
                _build_resource_public(
                    r, db_resource, r.get("node", ""), r.get("type", ""),
                    session, known_practice_ids,
                    public_urls=public_urls,
                    display_names=display_names,
                    prefetch=prefetch,
                )
            )
        # 管理員視角：別人的機器都標擁有者；自己的跳過，
        # 維持 owner_name「機器不是自己的時才有值」的合約（前端徽章靠它分我的／別人的）
        names = resource_kind.user_display_names(session, owner_ids.values())
        for public in result:
            if public.vmid in owner_ids and owner_ids[public.vmid] != viewer_id:
                public.owner_name = names.get(owner_ids[public.vmid])
        placeholder_shown_vmids = {
            r.get("vmid") for r in resources if r.get("vmid") is not None
        }
        if unreachable_connections:
            # 有連線沒答上來：資料庫有列、PVE 清單沒有的機器補成
            # unknown（與 list_by_user 相同），不可消失，也不可變成
            # 開通中的佔位列。範本母機與回收桶裡的機器不補。
            missing_rows = [
                row
                for row in resource_repo.get_all_resources(session=session)
                if row.vmid not in placeholder_shown_vmids
                and row.vmid not in template_vmids
                and row.vmid not in trashed_vmids
            ]
            unknown_names = resource_kind.user_display_names(
                session, [row.user_id for row in missing_rows]
            )
            for row in missing_rows:
                public = _unknown_public(
                    session=session,
                    db_row=row,
                    display_names={},
                    shared_rows={},
                    taught_rows={},
                    taught_owner_names={},
                )
                if node and public.node != node:
                    continue
                if row.user_id != viewer_id:
                    public.owner_name = unknown_names.get(row.user_id)
                result.append(public)
                # 補列的 vmid 也要算進佔位列比對，否則同一台會重複出現
                placeholder_shown_vmids.add(row.vmid)
        _mark_booting(result)
        _apply_deleting_overlay(session=session, items=result)
        # 已核准、機器還沒建出來的申請放最前面：管理員核准後在這裡就看得到開通進度，
        # 不必等機器出現在 PVE（與「我的資源」的佔位列同一套狀態）
        placeholders = _pending_placeholders_for_admin(
            session=session,
            # 用整份 PVE 清單比對（不受 node 篩選影響）：別的節點上已經建好的機器不算開通中
            shown_vmids=placeholder_shown_vmids,
            node=node,
            viewer_id=viewer_id,
        )
        return [*placeholders, *result]
    except AppError:
        raise
    except Exception:
        logger.exception("Failed to get resources")
        raise ProxmoxError(t("resource.listFailed"))


def _linked_request_for_consumption(
    *, session: Session, vmid: int
) -> Any | None:
    """這台機器要標成已消耗的申請單。

    優先用資源列的來源申請（``resources.request_id``，機器在回收桶裡也
    查得到）：VMID 會被回收，依 VMID 取「最近核准」會挑到前一台已結案
    的申請，真正的申請沒被標、排程還會重建它。沒有來源申請時才依 VMID
    取尚未結案的 approved 申請。來源申請本身已結案時直接回 None，不回
    退去標別一張同 VMID 的申請。
    """
    resource = resource_repo.get_resource_with_trashed(session=session, vmid=vmid)
    source_request_id = getattr(resource, "request_id", None) if resource else None
    if source_request_id is not None:
        candidate = vm_request_repo.get_window_request_for_vmid(
            session=session,
            vmid=vmid,
            source_request_id=source_request_id,
        )
        if candidate is None:
            return None
        if getattr(candidate, "id", None) != source_request_id:
            # 來源申請已不指向這個 VMID：get_window 已回退到同 VMID
            # 尚未結案的 approved 申請，照用。
            return candidate
        if (
            getattr(candidate, "status", None) == VMRequestStatus.approved
            and getattr(candidate, "resource_warning", None)
            not in RESOURCE_DELETED_MARKERS
        ):
            return candidate
        return None
    return vm_request_repo.get_latest_approved_vm_request_by_vmid(
        session=session, vmid=vmid,
    )


def mark_linked_request_consumed(
    *, session: Session, vmid: int, marker: str, commit: bool = False
) -> dict[str, Any] | None:
    """把連結到 vmid 的 approved 申請單標為已消耗（機器已刪除或轉為範本）。

    provisioning_status=failed 讓排程器不再接管該申請單；marker 寫入
    resource_warning / review_comment 讓資源頁與審核頁不再顯示它。

    回傳標記前的欄位快照（供 ``restore_linked_request`` 在 Proxmox 端刪除
    失敗時還原）；沒有連結的申請單時回傳 None。
    """
    linked_request = _linked_request_for_consumption(session=session, vmid=vmid)
    if linked_request is None:
        return None
    snapshot: dict[str, Any] = {
        "request": linked_request,
        "provisioning_status": linked_request.provisioning_status,
        "provisioning_error": linked_request.provisioning_error,
        "resource_warning": linked_request.resource_warning,
        "review_comment": linked_request.review_comment,
    }
    linked_request.provisioning_status = VMProvisioningStatus.failed
    linked_request.provisioning_error = marker
    linked_request.resource_warning = marker
    linked_request.review_comment = marker
    session.add(linked_request)
    if commit:
        session.commit()
    return snapshot


def _savepoint(session: Session):
    """刪除流程的 best-effort 清理步驟各自包一層 savepoint：一步失敗只回滾自己，
    不會用 session.rollback() 把前面已 flush 的 IP 釋放、NAT 清理一起撤銷。
    （測試用的假 session 沒有 begin_nested 時退回無交易的 context。）"""
    begin_nested = getattr(session, "begin_nested", None)
    return begin_nested() if begin_nested is not None else nullcontext()


def _cancel_open_spec_change_requests(
    *, session: Session, vmid: int, marker: str
) -> None:
    """機器刪除時作廢該 vmid 處理中的規格調整申請。

    機器真的不見了，連套用鎖定期內的申請也要作廢：刪除已持有租約，套用中
    的任務不會再跑，只剩時間戳記的殘單；留著會擋住拿到同一個 VMID 的新機器。

    失敗會回滾這一步的 savepoint 並往外拋出，明確中止後續清理；
    呼叫端可以重試孤兒 DB 清理，不要靜默留下開著的申請單。
    """
    try:
        with _savepoint(session):
            cancelled = spec_request_repo.cancel_open_spec_change_requests_for_vmid(
                session=session,
                vmid=vmid,
                comment=marker,
                commit=False,
                cancel_in_flight=True,
            )
        if cancelled:
            logger.info(
                "Cancelled %s open spec change request(s) for vmid=%s", cancelled, vmid
            )
    except Exception:
        logger.exception(
            "Failed to cancel spec change requests for vmid=%s; aborting cleanup",
            vmid,
        )
        raise


def restore_linked_request(
    *, session: Session, snapshot: dict[str, Any] | None
) -> None:
    """還原 ``mark_linked_request_consumed`` 寫入的標記（刪除在 Proxmox 端失敗時用）。"""
    if not snapshot:
        return
    request = snapshot["request"]
    request.provisioning_status = snapshot["provisioning_status"]
    request.provisioning_error = snapshot["provisioning_error"]
    request.resource_warning = snapshot["resource_warning"]
    request.review_comment = snapshot["review_comment"]
    session.add(request)
    session.commit()


def _new_session() -> Session:
    """開一個新的 session（還原重試用，舊 session 可能已壞）。"""
    from app.core.db import engine

    return Session(engine)


def _restore_snapshot_in_fresh_session(
    session: Session, snapshot: dict[str, Any]
) -> None:
    """用新 session 依 id 重新撈申請單再還原（snapshot 裡的物件屬於舊 session）。"""
    request = snapshot["request"]
    fresh_request = None
    request_id = getattr(request, "id", None)
    if request_id is not None:
        fresh_request = session.get(VMRequest, request_id)
    target = fresh_request if fresh_request is not None else request
    target.provisioning_status = snapshot["provisioning_status"]
    target.provisioning_error = snapshot["provisioning_error"]
    target.resource_warning = snapshot["resource_warning"]
    target.review_comment = snapshot["review_comment"]
    session.add(target)
    session.commit()


def _restore_after_failed_delete(
    *, session: Session, snapshot: dict[str, Any] | None, vmid: int
) -> bool:
    """刪除在 Proxmox 端失敗時還原申請單；成功回 True，兩次都失敗回 False。

    還原失敗代表機器還活著、申請單卻停在已消耗的狀態，排程不再接管；
    這種狀況不能只記 warning：第一次失敗記 ERROR 並帶 traceback，改用新
    session 重試一次，仍失敗再記 ERROR，由呼叫端把失敗附加到往外拋的錯誤。
    """
    if snapshot is None:
        return True
    try:
        session.rollback()
        restore_linked_request(session=session, snapshot=snapshot)
        return True
    except Exception:
        logger.error(
            "Failed to restore linked request after aborted delete of %s; retrying "
            "with a fresh session",
            vmid,
            exc_info=True,
        )
    try:
        with _new_session() as fresh_session:
            _restore_snapshot_in_fresh_session(fresh_session, snapshot)
        return True
    except Exception:
        logger.error(
            "Failed to restore linked request after aborted delete of %s "
            "on retry; the request may remain marked consumed",
            vmid,
            exc_info=True,
        )
        return False


def _raise_unrestored_delete_error(exc: Exception, *, vmid: int) -> NoReturn:
    """刪除失敗且申請單也還原不了時，把兩件事都寫進往外拋的錯誤。

    原因取原本例外的訊息（AppError 有 message）；其他例外（例如 PVE 以
    HTTP 錯誤拒絕刪除時的 ResourceException）不帶平台的訊息，用通用的
    刪除失敗訊息代替，再接上申請單沒還原的說明。
    """
    if isinstance(exc, AppError):
        reason = exc.message
    else:
        reason = t("resource.deleteFailed", vmid=vmid)
    raise ProxmoxError(
        f"{reason} {t('resource.deleteRequestNotRestored')}"
    ) from exc


_OLDEST = datetime.min.replace(tzinfo=UTC)


def _sort_newest_first(resources: list[ResourcePublic]) -> None:
    """我的資源：建立時間新到舊，同一時間再比 VMID；查不到時間的排最後。

    PVE ``/cluster/resources`` 不保證順序，照它排每次刷新列都可能換位置。
    """
    resources.sort(
        key=lambda item: (item.created_at or _OLDEST, item.vmid or 0),
        reverse=True,
    )


def _unknown_public(
    *,
    session: Session,
    db_row: Any,
    display_names: dict[int, str],
    shared_rows: dict[int, Any],
    taught_rows: dict[int, Any],
    taught_owner_names: dict[uuid.UUID, str],
) -> ResourcePublic:
    """PVE 清單沒有這台（連線失敗或沒列到）時的 unknown 列。

    有 Resource 列的機器狀態只能是 unknown，不能降級成佔位列的
    provisioning，也不能直接消失：它還在 PVE 上，只是這次看不到。
    關係標示與 live 組裝一致（共享唯讀、任教班級的管理權）。
    """
    request = (
        session.get(VMRequest, db_row.request_id) if db_row.request_id else None
    )
    public = ResourcePublic(
        vmid=db_row.vmid,
        request_id=db_row.request_id,
        teaching_class_id=db_row.teaching_class_id,
        allocation_scope=_allocation_scope(db_row.allocation_scope),
        control_policy=_control_policy(db_row.control_policy),
        name=(
            from_punycode_hostname(request.hostname)
            if request
            else f"vm-{db_row.vmid}"
        ),
        status="unknown",
        node=getattr(request, "actual_node", None)
        or getattr(request, "assigned_node", None)
        or "",
        type=_resource_type_for_request(getattr(request, "resource_type", None)),
        can_control=False,
        can_delete=False,
        can_request_spec_change=False,
        can_extend=False,
        environment_type=db_row.environment_type,
        os_info=db_row.os_info or display_names.get(db_row.vmid),
        guest_os=getattr(db_row, "guest_os", None),
        expiry_date=db_row.expiry_date,
        created_at=_ensure_utc(getattr(db_row, "created_at", None)),
        ssh_public_key=db_row.ssh_public_key,
        has_login_password=bool(db_row.login_password_encrypted),
    )
    if db_row.vmid in shared_rows:
        _mark_shared(public, db_row, session)
    elif db_row.vmid in taught_rows:
        public.access_role = "class_teacher"
        public.class_relation = "teacher"
        public.can_manage = True
        public.owner_name = taught_owner_names.get(db_row.user_id)
    elif db_row.allocation_scope == "teaching_class":
        public.access_role = "class_member"
        public.class_relation = "student"
        public.can_manage = False
    return public


def list_by_user(
    *, session: Session, user_id: uuid.UUID
) -> list[ResourcePublic]:
    try:
        result: list[ResourcePublic] = []
        shown_vmids: set[int] = set()

        # 1. Live resources owned by the user (from Proxmox + DB join),
        #    plus machines other owners shared with them (use-only access).
        user_resources = resource_repo.get_resources_by_user(
            session=session, user_id=user_id
        )
        owned_vmids = {r.vmid: r for r in user_resources}
        shared_rows: dict[int, Any] = resource_repo.get_resources_by_vmids(
            session=session,
            vmids=[
                share.resource_vmid
                for share in share_repo.list_shares_for_user(
                    session=session, user_id=user_id
                )
                if share.resource_vmid not in owned_vmids
            ],
        )
        # 老師：所帶班級底下學生的機器也列進來（有管理權，標示為「學生機器」）
        taught_rows: dict[int, Any] = {}
        owned_class_ids = list_teaching_class_ids_owned_by(
            session=session, user_id=user_id
        )
        if owned_class_ids:
            for taught in resource_repo.get_resources_by_teaching_classes(
                session=session, teaching_class_ids=owned_class_ids
            ):
                if taught.vmid not in owned_vmids and taught.vmid not in shared_rows:
                    taught_rows[taught.vmid] = taught
        taught_owner_names = resource_kind.user_display_names(
            session, [row.user_id for row in taught_rows.values()]
        )
        if user_resources or shared_rows or taught_rows:
            known_practice_ids = resource_kind.practice_request_ids(session)
            public_urls = public_urls_by_vmid(
                session, [*owned_vmids, *shared_rows, *taught_rows]
            )
            display_names = _teaching_display_names(
                session=session,
                db_resources=[*owned_vmids.values(), *shared_rows.values(), *taught_rows.values()],
            )
            # 叢集清單走全域 single-flight 鎖，整班同時開頁面時會排隊；排隊期間
            # 別抱著 DB 連線（持鎖那一方重連 PVE 時還要再取連線）
            end_read_transaction(session)
            # 只對 PVE 清單的 ProxmoxError 做 unknown 退路；本地組裝
            # （_prefetch_list、_build_resource_public）的錯誤不吞，交給外層
            # 轉成 ProxmoxError，否則會把 KeyError 等誤記成 Proxmox unavailable。
            try:
                live_resources = proxmox_service.list_all_resources()
            except ProxmoxError:
                logger.error(
                    "Proxmox unavailable; marking resources as unknown",
                    exc_info=True,
                )
                live_resources = None
            if live_resources is None:
                for db_row in (
                    *owned_vmids.values(),
                    *shared_rows.values(),
                    *taught_rows.values(),
                ):
                    if db_row.vmid not in shown_vmids:
                        result.append(
                            _unknown_public(
                                session=session,
                                db_row=db_row,
                                display_names=display_names,
                                shared_rows=shared_rows,
                                taught_rows=taught_rows,
                                taught_owner_names=taught_owner_names,
                            )
                        )
                        shown_vmids.add(db_row.vmid)
            else:
                pairs: list[tuple[dict, Any]] = []
                for r in live_resources:
                    if r.get("template") == 1:
                        continue
                    vmid = r.get("vmid")
                    db_row = (
                        owned_vmids.get(vmid)
                        or shared_rows.get(vmid)
                        or taught_rows.get(vmid)
                    )
                    if db_row is not None:
                        pairs.append((r, db_row))
                prefetch = _prefetch_list(session, pairs)
                for r, db_row in pairs:
                    vmid = r.get("vmid")
                    public = _build_resource_public(
                        r,
                        db_row,
                        r.get("node", ""),
                        r.get("type", ""),
                        session,
                        known_practice_ids,
                        public_urls=public_urls,
                        display_names=display_names,
                        prefetch=prefetch,
                    )
                    if vmid in shared_rows:
                        _mark_shared(public, db_row, session)
                    elif vmid in taught_rows:
                        public.access_role = "class_teacher"
                        public.class_relation = "teacher"
                        public.can_manage = True
                        public.owner_name = taught_owner_names.get(db_row.user_id)
                    elif db_row.allocation_scope == "teaching_class":
                        public.access_role = "class_member"
                        public.class_relation = "student"
                        public.can_manage = False
                    result.append(public)
                    shown_vmids.add(vmid)
                # PVE 清單成功但沒列到（例如不在 pool 內）的既有機器：
                # 補成 unknown，不能落到第 2 段變成佔位列或直接消失。
                for db_row in (
                    *owned_vmids.values(),
                    *shared_rows.values(),
                    *taught_rows.values(),
                ):
                    if db_row.vmid not in shown_vmids:
                        result.append(
                            _unknown_public(
                                session=session,
                                db_row=db_row,
                                display_names=display_names,
                                shared_rows=shared_rows,
                                taught_rows=taught_rows,
                                taught_owner_names=taught_owner_names,
                            )
                        )
                        shown_vmids.add(db_row.vmid)

        # 2. Approved requests not yet visible in Proxmox.
        pending_requests = list(
            session.exec(
                select(VMRequest).where(
                    VMRequest.user_id == user_id,
                    VMRequest.status == VMRequestStatus.approved,
                )
            ).all()
        )
        # 機器轉移後原申請單仍掛在前擁有者名下（user_id、vmid 都不變），
        # 若不排除，前擁有者會永遠看到一張「建立中」的佔位卡。Resource 列
        # 已存在且屬於別人 → 這台已經不是他的了；尚無 Resource 列（克隆中）
        # 才保留佔位。
        request_vmids = {req.vmid for req in pending_requests if req.vmid}
        foreign_vmids: set[int] = set()
        if request_vmids:
            foreign_vmids = {
                row.vmid
                for row in session.exec(
                    select(Resource).where(col(Resource.vmid).in_(request_vmids))
                ).all()
                if row.user_id != user_id
            }
        for req in pending_requests:
            if req.vmid and req.vmid in shown_vmids:
                continue
            if req.vmid and req.vmid in foreign_vmids:
                continue
            # Approved requests whose live resource was deleted by the user
            # are kept on disk for audit but must NOT resurrect as "failed"
            # placeholders in the resources list.
            if req.resource_warning in RESOURCE_DELETED_MARKERS:
                continue
            result.append(_placeholder_public(req))
            if req.vmid:
                shown_vmids.add(req.vmid)

        _mark_booting(result)

        # 3. Overlay in-progress deletions (shared with list_all).
        _apply_deleting_overlay(session=session, items=result)

        _sort_newest_first(result)
        return result
    except AppError:
        raise
    except Exception:
        logger.exception("Failed to get user resources")
        raise ProxmoxError(t("resource.listForUserFailed"))


# Proxmox 的 config 原封不動回傳等於把 cloud-init 的 ``cipassword``（雖是
# hash）、``sshkeys``、``ciuser`` 與 ``ipconfig*`` 的內網位址全都吐給前端，
# 連唯讀的共享對象也看得到。改成白名單：只放行「顯示規格」需要的欄位，
# 新欄位預設不外流。
_CONFIG_ALLOWED_KEYS = frozenset(
    {
        # 規格
        "cores",
        "sockets",
        "cpu",
        "memory",
        "balloon",
        "swap",
        # 識別
        "name",
        "hostname",
        "description",
        "tags",
        # 平台
        "ostype",
        "arch",
        "machine",
        "bios",
        "boot",
        "bootdisk",
        "onboot",
        "agent",
        "vga",
        "unprivileged",
        "features",
        # 磁碟
        "rootfs",
        "efidisk0",
    }
)

# 具編號的裝置欄位（scsi0、virtio0、ide2、sata0、net0…）：只有儲存區／
# 橋接器與 MAC，沒有憑證，逐一列舉沒意義，改用前綴 + 數字判斷。
_CONFIG_ALLOWED_DEVICE_PREFIXES = ("scsi", "virtio", "ide", "sata", "net")


def _is_allowed_device_key(key: str) -> bool:
    return any(
        key.startswith(prefix) and key[len(prefix) :].isdigit()
        for prefix in _CONFIG_ALLOWED_DEVICE_PREFIXES
    )


def _filter_config(raw: dict) -> dict:
    return {
        key: value
        for key, value in (raw or {}).items()
        if key in _CONFIG_ALLOWED_KEYS or _is_allowed_device_key(key)
    }


def get_config(*, vmid: int, resource_info: dict) -> dict:
    try:
        node = resource_info["node"]
        resource_type = resource_info["type"]
        raw = proxmox_service.get_config(node, vmid, resource_type)
    except AppError:
        raise
    except Exception:
        logger.exception("Failed to get config for %s", vmid)
        raise ProxmoxError(t("resource.configFailed", vmid=vmid))
    return _filter_config(raw)


_TRANSLATED_ACTIONS = {"start", "stop", "reboot", "shutdown", "reset", "delete"}


def _translated_action(action: str) -> str:
    """電源／批次動作在使用者訊息裡的名稱：不可直接帶入英文代碼。"""
    if action not in _TRANSLATED_ACTIONS:
        return action
    return t(f"resource.action.{action}")


def _auto_stop_snapshot(
    *, session: Session, vmid: int
) -> tuple[Any, Any] | None:
    """開機前先記下既有的 auto-stop，送出開機失敗時才能還原。"""
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        return None
    return (
        getattr(resource, "auto_stop_at", None),
        getattr(resource, "auto_stop_reason", None),
    )


def _restore_auto_stop_after_failed_start(
    *,
    session: Session,
    node: str,
    vmid: int,
    resource_type: str,
    previous: tuple[Any, Any],
) -> None:
    """送出開機失敗時處理先寫好的 auto-stop。

    只有確認機器沒在跑才還原舊值。查不到狀態、或機器已在執行時都保留
    新期限：等待任務逾時或連線中斷時 PVE 的開機任務不會取消，機器隨時
    可能開起來，少了期限就沒人會自動關它。
    """
    try:
        status = proxmox_service.get_status(node, vmid, resource_type).get(
            "status"
        )
    except Exception:
        logger.exception(
            "Could not confirm status of %s after a failed start; keeping "
            "the pre-written auto-stop",
            vmid,
        )
        return
    if status == "running":
        return
    try:
        resource_repo.set_auto_stop(
            session=session,
            vmid=vmid,
            auto_stop_at=previous[0],
            auto_stop_reason=previous[1],
        )
    except Exception:
        logger.exception(
            "Failed to restore the previous auto-stop for %s after a failed "
            "start",
            vmid,
        )


# 互動式優雅關機只等這麼久就放手：客體不理 ACPI 時 PVE 任務要約 60 秒
# 才結束，等到做完才回應會卡住前端逾時，也讓後面想按強制停止的人拿到
# 409。逾時代表關機已送出、任務在 PVE 端照跑，圍欄留著由對帳接手；
# 強制停止則可接手這筆已送出的關機（見 leased_writer 的接手條件）。
_INTERACTIVE_SHUTDOWN_WAIT_SECONDS = 10.0


def _pve_power_action(
    node: str, vmid: int, resource_type: str, action: str, listed_status: str | None
) -> str:
    """實際要送給 PVE 的動作：對暫停中的 VM 按「啟動」要送 ``resume``。

    暫停中的 VM 行程還在，PVE 會以「already running」拒絕 ``start``，而介面對它只提供
    「啟動」。叢集清單的狀態會慢幾秒，清單說暫停時再看一次現況，已經關機的才送
    ``start``。其他情況都送 ``resume``：QMP 一時沒回應時現況看起來像在執行，而 PVE 對
    真的在執行的 VM 收到 ``resume`` 不做事。
    """
    if (
        action == "start"
        and resource_type == "qemu"
        and listed_status in PAUSED_QMP_STATES
        and proxmox_service.get_status(node, vmid, "qemu").get("status") != "stopped"
    ):
        return "resume"
    return action


@operation_lease_service.leased_writer(
    "resource_control", supersede_shutdown_on_stop=True
)
def control(
    *,
    session: Session,
    vmid: int,
    action: str,
    resource_info: dict,
    user_id: uuid.UUID,
) -> dict:
    """Control a resource: start, stop, reboot, shutdown, reset."""
    valid_actions = {"start", "stop", "reboot", "shutdown", "reset"}
    if action not in valid_actions:
        raise BadRequestError(f"Invalid action: {action}")
    # 顯卡調整套用中（關機、拔卡、搬移、掛卡、開機）任何電源操作都會打斷它；
    # 放在 try 之外，ConflictError 才不會被包成 ProxmoxError
    gpu_change_guard.ensure_not_applying(session, vmid)
    if (
        action in {"start", "reboot", "reset"}
        and vmid in proxmox_service.platform_template_vmids()
    ):
        # 平台範本的母機在 PVE 端是一般機器；開機會改到範本內容（cloud-init
        # 已重設、IP 已回收），只能走範本頁的更新循環。關機／停止不擋。
        raise ConflictError(t("resource.template_guest_power_blocked"))
    if action in {"start", "reboot", "reset"} and _is_converting_to_template(
        session, vmid
    ):
        # 正在轉成範本的母機還看起來是一般機器：開機讓 cloud-init 重新
        # 初始化、產生新的身分，轉換任務卻只會把範本標成 ready。關機／停止不擋。
        raise ConflictError(t("resource.template_guest_power_blocked"))
    if action in {"start", "reboot", "reset"}:
        # 因疑似挖礦被暫停的機器只有管理員能開；停止與關機不會讓它恢復執行，不擋
        mining_guard.ensure_start_allowed(session, vmid, actor_id=user_id)

    try:
        node = resource_info["node"]
        resource_type = resource_info["type"]

        if action == "reset" and resource_type == "lxc":
            # PVE 的 LXC 沒有 reset 端點（只有 qemu 有）；送出去必定失敗，先擋下並說明
            raise BadRequestError(t("resource.reset_not_supported_lxc"))

        if action in {"start", "reboot", "reset"}:
            _enforce_start_window(session=session, vmid=vmid)

        operation_lease_service.ensure_current_owner(session, vmid)
        # 先把自動關機期限寫好再送出開機：等待任務逾時或連線中斷時
        # PVE 的開機任務不會取消，機器可能已在跑，事後才寫就來不及了。
        previous_auto_stop = None
        if action == "start":
            previous_auto_stop = _auto_stop_snapshot(session=session, vmid=vmid)
            _set_auto_stop_for_user_start(session=session, vmid=vmid)
        # 等 PVE 任務的期間外層交易不能抱著連線：租約的取得／續約／釋放都另開
        # 連線，整班同時開機時會把 PgBouncer 的 server 連線占滿。自動關機
        # 期限已先寫好（寫入時已 commit），放掉讀取交易不影響它。
        _release_read_transaction(session)
        try:
            if action == "shutdown":
                try:
                    with proxmox_service.task_wait_ceiling(
                        _INTERACTIVE_SHUTDOWN_WAIT_SECONDS
                    ):
                        proxmox_service.control(node, vmid, resource_type, action)
                except TimeoutError:
                    # 關機已送出、任務在 PVE 端照跑：等不及任務結束不是
                    # 送不出去，照送出處理並回應；圍欄由對帳接手。
                    logger.warning(
                        "Shutdown of %s was still running after %ss; "
                        "submitted, leaving the fence for reconciliation",
                        vmid,
                        _INTERACTIVE_SHUTDOWN_WAIT_SECONDS,
                    )
            else:
                proxmox_service.control(
                    node,
                    vmid,
                    resource_type,
                    _pve_power_action(
                        node, vmid, resource_type, action, resource_info.get("status")
                    ),
                )
        except Exception as exc:
            if action == "start" and previous_auto_stop is not None:
                # 等待逾時、續約失敗或連線中斷時任務仍可能在 PVE 上跑，
                # get_status 回 stopped 也不能證明機器不會開起來：只有 PVE
                # 明確拒絕、且沒有未結任務時才還原舊期限。
                if isinstance(exc, TimeoutError) or (
                    operation_lease_service.has_unresolved_tasks()
                ):
                    logger.warning(
                        "Start of %s is still unresolved after %s; keeping "
                        "the pre-written auto-stop",
                        vmid,
                        type(exc).__name__,
                    )
                else:
                    _restore_auto_stop_after_failed_start(
                        session=session,
                        node=node,
                        vmid=vmid,
                        resource_type=resource_type,
                        previous=previous_auto_stop,
                    )
            raise

        if action == "start" and resource_type == "lxc":
            ensure_lxc_platform_key(session=session, node=node, vmid=vmid)
            ensure_lxc_login_password(session=session, node=node, vmid=vmid)
        elif action == "start":
            guest_ssh_login.schedule_after_start(node, vmid, resource_type)

        # 啟動時確保防火牆仍為啟用狀態
        if action == "start":
            firewall_service.ensure_firewall_enabled(node, vmid, resource_type)
            firewall_service.ensure_platform_ssh_rule(session, node, vmid, resource_type)
        elif action == "stop":
            # stop 的任務已在租約內等到結束，確認停止後才清排程；
            # window_grace 例外：留到排程確認停止後再清（既有行為）。
            db_resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
            if db_resource is None or db_resource.auto_stop_reason != "window_grace":
                resource_repo.set_auto_stop(
                    session=session,
                    vmid=vmid,
                    auto_stop_at=None,
                    auto_stop_reason=None,
                )
        # shutdown 一律保留既有 auto_stop_at：guest 可能忽略 ACPI，
        # 送出關機不等於已停止；等排程確認停止後再清（見
        # recurrence_scheduler._stop_one_unlocked）。

        action_map = {
            "start": "resource_start",
            "stop": "resource_stop",
            "reboot": "resource_reboot",
            "shutdown": "resource_shutdown",
            "reset": "resource_reset",
        }
        audit_service.log_action(
            session=session,
            user_id=user_id,
            vmid=vmid,
            action=action_map[action],
            details=f"{action.capitalize()} {resource_type} {resource_info.get('name', vmid)}",
        )

        logger.info(f"Resource {vmid} {action}")
        return {"message": f"Resource {vmid} {action}"}
    except AppError:
        raise
    except Exception:
        logger.exception("Failed to %s resource %s", action, vmid)
        raise ProxmoxError(
            t(
                "resource.controlFailed",
                vmid=vmid,
                action=_translated_action(action),
            )
        )


def _wait_until_stopped(
    node: str,
    vmid: int,
    resource_type: str,
    *,
    timeout_seconds: int,
    poll_interval: float = 2.0,
) -> bool:
    """Poll resource status until it reports ``stopped`` or the timeout elapses.

    Transient status-query errors are tolerated (keep polling); they must NOT
    be treated as "stopped", otherwise we would attempt to delete a VM that is
    still running.
    """
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            status = proxmox_service.get_status(node, vmid, resource_type)
            if status.get("status") == "stopped":
                return True
        except Exception as exc:
            logger.warning(
                "Status poll failed for resource %s while waiting for stop: %s",
                vmid, exc,
            )
        time.sleep(poll_interval)
    return False


def _ensure_delete_lease(vmid: int) -> None:
    """Renew the current deletion lease in a short independent transaction."""
    from app.core.db import engine

    with Session(engine) as session:
        operation_lease_service.ensure_current_owner(session, vmid)


def _ensure_stopped_before_delete(
    node: str,
    vmid: int,
    resource_type: str,
    *,
    force: bool,
    shutdown_timeout: int = 60,
    stop_timeout: int = 30,
) -> None:
    """Shut down a running resource before deletion.

    Graceful ``shutdown`` first; if it doesn't stop within ``shutdown_timeout``
    (e.g. no guest agent / hung OS) fall back to a hard ``stop``. With
    ``force=True`` the graceful phase is skipped. Raises ``ProxmoxError`` if
    the resource is still running afterwards — deletion must never proceed on
    a running resource.
    """
    if not force:
        # A lease error is not a guest shutdown failure: never silently fall
        # back to a hard stop after the lease cannot be renewed.
        _ensure_delete_lease(vmid)
        try:
            proxmox_service.control(node, vmid, resource_type, "shutdown")
            if _wait_until_stopped(
                node, vmid, resource_type, timeout_seconds=shutdown_timeout
            ):
                return
            logger.warning(
                "Resource %s did not stop within %ss after graceful shutdown; "
                "falling back to hard stop",
                vmid, shutdown_timeout,
            )
        except Exception as exc:
            logger.warning(
                "Graceful shutdown of resource %s failed (%s); "
                "falling back to hard stop",
                vmid, exc,
            )

    _ensure_delete_lease(vmid)
    proxmox_service.control(node, vmid, resource_type, "stop")
    if not _wait_until_stopped(
        node, vmid, resource_type, timeout_seconds=stop_timeout
    ):
        raise ProxmoxError(
            f"Resource {vmid} is still running after shutdown/stop; "
            "aborting deletion"
        )


P = ParamSpec("P")
R = TypeVar("R")


def _leased_resource_delete(func: Callable[P, R]) -> Callable[P, R]:
    @wraps(func)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        options: dict[str, Any] = dict(kwargs)
        session = options["session"]
        vmid = options["vmid"]
        with operation_lease_service.lease(
            session,
            vmid,
            "delete",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            operation_lease_service.ensure_current_owner(session, vmid)
            return func(*args, **kwargs)

    return wrapped


def _is_vm_confirmed_absent(vmid: int) -> bool:
    """嚴格確認機器已不在任何 PVE 上：只有 ``find_resource(strict=True)``
    逐一確認所有連線都沒有這台才回 True。

    查詢本身失敗（連不上、無法確認）一律回 False：拿「查不到」當「已刪除」
    會把還活著的機器誤清，寧可照原路徑失敗重試。
    """
    try:
        proxmox_service.find_resource(vmid, strict=True)
    except NotFoundError:
        return True
    except Exception as exc:
        logger.warning(
            "Could not confirm vmid=%s is gone from Proxmox: %s", vmid, exc
        )
        return False
    return False


@_leased_resource_delete
def delete(
    *,
    session: Session,
    vmid: int,
    resource_info: dict,
    user_id: uuid.UUID,
    purge: bool = True,
    force: bool = False,
) -> dict:
    tracked_resource = resource_repo.get_resource_by_vmid(
        session=session, vmid=vmid
    )
    teaching_class_id = (
        tracked_resource.teaching_class_id if tracked_resource else None
    )
    try:
        node = resource_info["node"]
        resource_type = resource_info["type"]

        # 先把連結的申請單標成已消耗並 commit，再碰 Proxmox。排程器每個 tick
        # 都以「approved 且未 failed」撈單；若機器先在 Proxmox 消失而標記還沒
        # 落地，stale-VMID 回復路徑會把同名機器重新 clone 出來（會復活）。
        # 標記先落地，任何找不到機器的 tick 重讀 DB 都會看到 failed 而放手；
        # 同時也避免關機等待期間被排程器自動開機。Proxmox 端失敗時再還原。
        consumed = mark_linked_request_consumed(
            session=session,
            vmid=vmid,
            marker=RESOURCE_DELETED_BY_USER_MARKER,
            commit=True,
        )

        already_gone = False
        try:
            # Re-check live status: deletion runs from a queue, so the snapshot
            # in resource_info may be stale by the time we execute.
            try:
                current_status = proxmox_service.get_status(
                    node, vmid, resource_type
                ).get("status", "")
            except Exception as exc:
                # 先前一次刪除可能已把 PVE 機器刪掉、只剩資料庫收尾沒做完：
                # 嚴格確認機器真的不存在就直接走收尾，不要再送刪除、也不要
                # 還原申請單，否則重試永遠在不存在的機器上失敗。
                if _is_vm_confirmed_absent(vmid):
                    already_gone = True
                    current_status = ""
                else:
                    logger.warning(
                        "Failed to fetch live status for resource %s before delete: %s",
                        vmid, exc,
                    )
                    current_status = resource_info.get("status", "")

            if current_status == "running" and not already_gone:
                operation_lease_service.ensure_current_owner(session, vmid)
                _ensure_stopped_before_delete(
                    node, vmid, resource_type, force=force
                )
        except Exception as exc:
            # 關機失敗時機器也可能已不在 PVE：確認不存在就直接走收尾；
            # 還在的話刪除還沒送出，把申請單還原成可排程狀態，否則使用者
            # 會看到機器活著但申請單已被隱藏、也不再自動關機。
            if _is_vm_confirmed_absent(vmid):
                already_gone = True
            elif not _restore_after_failed_delete(
                session=session, snapshot=consumed, vmid=vmid
            ):
                # 還原也失敗：刪除單的 error_message 必須看得到這件事，
                # 否則管理員只看到 PVE 的錯誤，不知道申請單狀態也壞了。
                _raise_unrestored_delete_error(exc, vmid=vmid)
            else:
                raise

        if not already_gone:
            # Delete the resource
            delete_params = {}
            if purge:
                delete_params["purge"] = 1
                if resource_type == "qemu":
                    delete_params["destroy-unreferenced-disks"] = 1

            try:
                operation_lease_service.ensure_current_owner(session, vmid)
                proxmox_service.delete_resource(
                    node, vmid, resource_type, **delete_params
                )
            except Exception as exc:
                # 機器已確認不存在（例如前一次刪除已刪掉 PVE 機器、資料庫
                # 收尾失敗）：維持已消耗狀態直接走收尾，不要還原成可排程。
                if _is_vm_confirmed_absent(vmid):
                    already_gone = True
                # 逾時或結果不明時 PVE 仍可能把機器刪完：維持已消耗狀態，
                # 讓租約對帳接手，絕不能還原成可排程，否則排程會把同名機器
                # 重新建出來。任務已結束（失敗）或 PVE 明確拒絕時機器還在，
                # 才還原申請單。
                elif isinstance(exc, TimeoutError) or (
                    operation_lease_service.has_unresolved_tasks()
                ):
                    logger.error(
                        "Delete of %s left the PVE result unresolved; keeping the "
                        "linked request consumed for reconciliation",
                        vmid,
                        exc_info=True,
                    )
                    raise
                elif not _restore_after_failed_delete(
                    session=session, snapshot=consumed, vmid=vmid
                ):
                    _raise_unrestored_delete_error(exc, vmid=vmid)
                else:
                    raise

        # PVE 的 purge 不會刪備份檔，而 VMID 會被重用：連同這台機器的備份一起清。
        # 擁有者代碼要在資源列刪掉之前取得，待重試紀錄才分得出舊主人的備份。
        owner_token: int | None = None
        if tracked_resource is not None and getattr(tracked_resource, "created_at", None):
            from app.services.resource import backup_service as _backup_service

            owner_token = _backup_service._owner_token(tracked_resource.created_at)
        _purge_backups_best_effort(
            node=node,
            vmid=vmid,
            session=session,
            user_id=user_id,
            owner_token=owner_token,
        )

        _cleanup_after_resource_removed(
            session=session,
            vmid=vmid,
            teaching_class_id=teaching_class_id,
            marker=RESOURCE_DELETED_BY_USER_MARKER,
        )

        # The linked approval record was already marked consumed (and
        # committed) before touching Proxmox; it stays on disk for
        # audit/review reporting but is no longer schedulable.
        audit_service.log_action(
            session=session,
            user_id=user_id,
            vmid=vmid,
            action="resource_delete",
            details=(
                f"Deleted {resource_type} {resource_info.get('name', vmid)} "
                f"(purge={purge}, force={force})"
            ),
        )

        logger.info(f"Resource {vmid} deleted")
        return {"message": f"Resource {vmid} deleted successfully"}
    except AppError:
        raise
    except Exception:
        logger.exception("Failed to delete resource %s", vmid)
        raise ProxmoxError(t("resource.deleteFailed", vmid=vmid))


def delete_orphan_db_record(
    *,
    session: Session,
    vmid: int,
    user_id: uuid.UUID,
) -> None:
    """Clean up a DB resource record whose Proxmox VM no longer exists.

    Runs only the non-Proxmox cleanup steps (IP release, reverse proxy,
    batch task unlinking, DB row deletion, VM request scheduling stop, audit log).
    Safe to call when the VM is already gone from Proxmox.
    """
    tracked_resource = resource_repo.get_resource_by_vmid(
        session=session, vmid=vmid
    )
    teaching_class_id = (
        tracked_resource.teaching_class_id if tracked_resource else None
    )

    # 比照 delete()：先把申請單標成已消耗並 commit，再碰 Gateway 等外部
    # 清理。清理花時間或拋錯時，排程器重讀 DB 都會看到 failed 而放手，
    # 不會把這台消失的機器重新 clone 出來。
    mark_linked_request_consumed(
        session=session,
        vmid=vmid,
        marker=RESOURCE_DELETED_ORPHAN_MARKER,
        commit=True,
    )

    _cleanup_after_resource_removed(
        session=session,
        vmid=vmid,
        teaching_class_id=teaching_class_id,
        marker=RESOURCE_DELETED_ORPHAN_MARKER,
        log_prefix="Orphan cleanup: ",
    )

    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="resource_delete",
        details=f"Orphan DB cleanup for vmid={vmid} (VM not found in Proxmox)",
    )
    logger.info("Orphan DB record for vmid=%s cleaned up", vmid)


def _purge_backups_best_effort(
    *,
    node: str,
    vmid: int,
    session: Session | None = None,
    user_id: uuid.UUID | None = None,
    owner_token: int | None = None,
) -> None:
    """機器已從 PVE 刪除：清掉 SkyLab 為它建立的備份；失敗只記 log，不擋刪除。

    清不掉的份數留下待重試的紀錄（見 ``backup_service.record_pending_backup_purge``），
    由排程補清——機器列刪掉之後 VMID 會被重用，沒留紀錄就再也找不到這些備份。
    """
    try:
        from app.services.resource import backup_service

        _removed, failures = backup_service.purge_backups_for_removed_machine_report(
            node=node, vmid=vmid
        )
        if failures:
            logger.error(
                "Backup purge incomplete for deleted resource %s: %s", vmid, failures
            )
            if session is not None and user_id is not None:
                backup_service.record_pending_backup_purge(
                    session=session,
                    node=node,
                    vmid=vmid,
                    user_id=user_id,
                    failures=failures,
                    owner_token=owner_token,
                )
    except Exception:
        logger.error(
            "Failed to purge backups of deleted resource %s", vmid, exc_info=True
        )


def _cleanup_after_resource_removed(
    *,
    session: Session,
    vmid: int,
    teaching_class_id: uuid.UUID | None,
    marker: str,
    log_prefix: str = "",
) -> None:
    """Proxmox 端已經沒有這台機器之後的 DB／網路收尾（刪除與孤兒清理共用）。

    Gateway 規則清理與 IP 釋放失敗時往外拋出，明確中止後續步驟：規則還在
    DB 裡、資源列還在，呼叫端重試時找得到規則再同步一次，IP 也不會被釋放
    出去給下一台機器，Gateway 上殘留的轉發才不會指向別人。其他收尾步驟
    各自吞掉錯誤只記 log；規格申請作廢失敗則往外拋出。
    申請單標記（mark_linked_request_consumed）與稽核紀錄不在這裡：
    兩條路徑做這兩件事的時機不同，留給呼叫端。
    """
    gateway_error: Exception | None = None
    # Clean up reverse proxy rules and Cloudflare DNS records for this VM
    try:
        from app.services.network import reverse_proxy_service
        reverse_proxy_service.remove_reverse_proxy_rules_for_vmid(session, vmid)
    except Exception as exc:
        gateway_error = gateway_error or exc
        logger.error(
            "%sFailed to clean up reverse proxy rules for VM %s: %s",
            log_prefix, vmid, exc,
            exc_info=True,
        )

    # NAT 規則的 vmid 外鍵會連帶刪除 DB 紀錄，但不會重寫 Gateway 上的
    # nginx 設定；不明確清一次，轉發會留在原地指向已釋放的 IP。
    try:
        from app.services.network import nat_service
        nat_service.remove_nat_rules_for_vmid(session, vmid)
    except Exception as exc:
        gateway_error = gateway_error or exc
        logger.error(
            "%sFailed to clean up NAT rules for VM %s: %s",
            log_prefix, vmid, exc,
            exc_info=True,
        )

    if gateway_error is not None:
        # 兩段清理都試過了才中止：資源列與規則都還在，下一次重試會從頭
        # 再同步一次；已成功的另一段重試時查不到規則，自然跳過。
        raise gateway_error

    # Release IP allocation（savepoint：後面的清理步驟失敗時不能把這步一起回滾，
    # 否則資源刪掉了 IP 卻一直佔著）；釋放失敗也要中止：資源列還在，重試時
    # 才有機會把這筆分配釋放掉。
    try:
        from app.services.network import ip_management_service
        with _savepoint(session):
            ip_management_service.release_ip(session, vmid)
    except Exception as exc:
        logger.error(
            "%sFailed to release IP for VM %s: %s",
            log_prefix, vmid, exc,
            exc_info=True,
        )
        raise

    # Unlink deleted VMID from historical batch tasks so class job status won't
    # accidentally match a future resource that reuses the same VMID.
    try:
        with _savepoint(session):
            cleared_count = batch_provision_repo.clear_task_vmid_references(
                session=session,
                vmid=vmid,
                commit=False,
            )
        if cleared_count:
            logger.info(
                "Cleared VMID %s from %s batch task(s)", vmid, cleared_count
            )
    except Exception as exc:
        # 只回滾這一步的 savepoint；整個 session.rollback() 會把前面已 flush
        # 的 NAT 清理與 IP 釋放一起撤銷
        logger.warning(
            "%sFailed to clear batch task VMID references for VM %s: %s",
            log_prefix, vmid, exc,
        )

    # 規格調整申請也要跟著作廢：VMID 會被新機器回收，留著會核准／套用到
    # 別人的機器上。resource_vmid 的 SET NULL 只擋審核，這裡把狀態收掉。
    # 作廢失敗只回滾它自己的 savepoint 並往外拋出，後續資源列刪除不執行；
    # 先前已 flush 的其他收尾不被整個 session rollback。
    _cancel_open_spec_change_requests(session=session, vmid=vmid, marker=marker)

    # 資源列刪掉之後就查不到建它的工作：先認出是不是補加學生的機器
    late_join = _built_by_late_join_job(session=session, vmid=vmid)
    # Remove the resource record; audit_logs.resource_vmid is ON DELETE SET NULL,
    # so audit history is kept (just unlinked)
    resource_repo.delete_resource(session=session, vmid=vmid)
    _mark_class_reclaimed_if_empty(
        session=session, teaching_class_id=teaching_class_id, late_join=late_join
    )


def _built_by_late_join_job(*, session: Session, vmid: int) -> bool:
    """這台機器是不是補加學生的工作建的（建它的工作有 ``late_join_node_id``）。"""
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    batch_job_id = getattr(resource, "batch_job_id", None)
    if batch_job_id is None:
        return False
    job = session.get(BatchProvisionJob, batch_job_id)
    return job is not None and job.late_join_node_id is not None


def _mark_class_reclaimed_if_empty(
    *,
    session: Session,
    teaching_class_id: uuid.UUID | None,
    late_join: bool = False,
) -> None:
    """班級機器刪掉後：班級標成部分失敗；只有已封存且名下沒有機器時才記
    資源已回收。

    ``resources_reclaimed_at`` 會擋住封存回收的重試（排程與班級頁都看它）：
    未封存的班級中途清空過一次、之後又重建了機器，這個欄位若已寫入，
    封存時回收失敗就再也沒有重試機會。所以未封存時一律清成 None，連舊版
    寫入的殘值也一併清掉；已封存但還有機器（回收桶裡的也算）同樣清成 None。
    ``late_join``：刪掉的是補加學生的機器，班級狀態不變；補加學生的名單列會
    顯示失敗，由他自己的重試補回，不能因為一個人讓全班離開可以上課。
    """
    if teaching_class_id is None:
        return
    teaching_class = session.get(TeachingClass, teaching_class_id)
    if teaching_class is None:
        return
    if teaching_class.status != TeachingClassStatus.archived and not late_join:
        teaching_class.status = TeachingClassStatus.partial_failed
        teaching_class.updated_at = _utc_now()
    # 資源回收桶裡的班級機器還在 PVE 上，也算還沒回收完
    if resource_repo.get_resources_by_teaching_class(
        session=session, teaching_class_id=teaching_class_id, include_trashed=True
    ):
        teaching_class.resources_reclaimed_at = None
        session.add(teaching_class)
        session.commit()
        return
    if teaching_class.status == TeachingClassStatus.archived:
        teaching_class.resources_reclaimed_at = _utc_now()
    else:
        teaching_class.resources_reclaimed_at = None
    session.add(teaching_class)
    session.commit()



def get_current_stats(*, vmid: int, resource_info: dict) -> dict:
    try:
        node = resource_info["node"]
        resource_type = resource_info["type"]
        s = proxmox_service.get_status(node, vmid, resource_type)
        return {
            "cpu": s.get("cpu"),
            "maxcpu": s.get("cpus") or s.get("maxcpu"),
            "mem": s.get("mem"),
            "maxmem": s.get("maxmem"),
            "disk": s.get("disk"),
            "maxdisk": s.get("maxdisk"),
            "netin": s.get("netin"),
            "netout": s.get("netout"),
            "uptime": s.get("uptime"),
            "status": s.get("status", "unknown"),
        }
    except AppError:
        raise
    except Exception:
        logger.exception("Failed to get current stats for %s", vmid)
        raise ProxmoxError(t("resource.statsFailed", vmid=vmid))


def get_rrd_stats(
    *, vmid: int, resource_info: dict, timeframe: str
) -> list[dict]:
    valid_timeframes = ["hour", "day", "week", "month", "year"]
    if timeframe not in valid_timeframes:
        raise BadRequestError(
            f"Invalid timeframe. Must be one of: {valid_timeframes}"
        )
    try:
        node = resource_info["node"]
        resource_type = resource_info["type"]
        return proxmox_service.get_rrd_data(node, vmid, resource_type, timeframe)
    except AppError:
        raise
    except Exception:
        logger.exception("Failed to get RRD stats for %s", vmid)
        raise ProxmoxError(t("resource.rrdStatsFailed", vmid=vmid))


def _ensure_no_open_spec_change_request(*, session: Session, vmid: int) -> None:
    existing = spec_request_repo.get_open_spec_change_request_by_vmid(
        session=session, vmid=vmid
    )
    if existing is not None:
        raise ConflictError(
            t(
                "spec_change.duplicate_open_request",
                status=getattr(existing.status, "value", existing.status),
            )
        )


def _leased_direct_spec_update(func: Callable[P, R]) -> Callable[P, R]:
    @wraps(func)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        session = kwargs["session"]
        vmid = int(kwargs["vmid"])
        # 容量分配鎖只保護開頭的檢查（顯卡套用中與鎖順序）：檢查完就
        # commit 放掉全平台的鎖，再取得 per-VM lease 做 PVE 操作。resize
        # 等待期間若還握著鎖，全平台的申請核准與規格調整都會被卡住。
        # 開放中的規格申請檢查留在 lease 內的函式本體。
        pending_capacity.lock_allocation(session)
        gpu_change_guard.ensure_not_applying(session, vmid)
        session.commit()
        with operation_lease_service.lease(
            session,
            vmid,
            "spec_direct_update",
            ttl_seconds=operation_lease_service.DEFAULT_TTL_SECONDS,
        ):
            return func(*args, **kwargs)

    return wrapped


@_leased_direct_spec_update
def direct_update_spec(
    *,
    session: Session,
    vmid: int,
    resource_info: dict,
    user_id: uuid.UUID,
    cores: int | None = None,
    memory: int | None = None,
    disk_size: str | None = None,
    requested_disk: int | None = None,
) -> dict:
    """Admin direct spec update (no approval needed).

    ``requested_disk`` is an absolute target in GB.  It lets the backend read
    the current disk immediately before calculating Proxmox's incremental
    resize, instead of trusting a possibly stale browser increment.
    """
    # 裝飾器已放掉容量分配鎖；開放中的規格申請檢查留在 lease 內。
    _ensure_no_open_spec_change_request(session=session, vmid=vmid)
    # 容量分配鎖已在裝飾器裡 commit 放掉，這裡只有純讀取：結束讀取交易再
    # 送 PVE，不要在 resize 等待期間抱著外層連線（租約續約用獨立連線）。
    _release_read_transaction(session)
    try:
        node = resource_info["node"]
        resource_type = resource_info["type"]

        if disk_size is not None:
            raise BadRequestError(
                "disk_size is deprecated; use requested_disk with an absolute target"
            )
        if requested_disk is not None:
            specs = proxmox_service.get_current_specs(node, vmid, resource_type)
            current_disk = specs.get("disk")
            if current_disk is None:
                raise ProxmoxError(
                    t("spec_change.disk_current_unknown", vmid=vmid)
                )
            if requested_disk <= current_disk:
                raise BadRequestError(
                    t("spec_change.disk_increase_only", current=current_disk)
                )
            disk_size = f"+{requested_disk - current_disk}G"

        changes = []
        applied_labels = []
        config_params = {}

        if cores is not None:
            config_params["cores"] = cores
            changes.append(f"CPU: {cores} cores")
            applied_labels.append(t("resource.specChange.cpu", cores=cores))
        if memory is not None:
            config_params["memory"] = memory
            if resource_type == "qemu":
                # 現況 balloon 大於新 memory 時 PVE 會拒絕整筆設定，要和
                # memory 放在同一筆 update_config 裡一併降下來（LXC 沒有
                # balloon）。讀目前設定失敗時例外往上拋，不可吞掉後照寫。
                # 函式內匯入，比照 spec_change_service 的寫法，避免頂層
                # 匯入和 provisioning_service 的匯入關係互相牽連。
                from app.services.proxmox import provisioning_service

                config_params.update(
                    provisioning_service.balloon_update_for_memory(
                        node, vmid, memory
                    )
                )
            changes.append(f"Memory: {memory}MB")
            applied_labels.append(t("resource.specChange.memory", memory=memory))

        if not config_params and not disk_size:
            raise BadRequestError(
                "At least one specification must be provided"
            )

        disk_name: str | None = None
        if disk_size:
            # 放大的是主磁碟：VM 的開機磁碟不一定是 scsi0（Windows 沒裝 VirtIO
            # 驅動時常見 sata0／ide0）。先找到再動手，找不到就整筆不做。
            disk_name = proxmox_service.main_disk_key(node, vmid, resource_type)
            if disk_name is None:
                raise ProxmoxError(f"Resource {vmid} has no boot disk to resize")

        config_applied = False
        if config_params:
            operation_lease_service.ensure_current_owner(session, vmid)
            proxmox_service.update_config(
                node, vmid, resource_type, **config_params
            )
            config_applied = True

        if disk_size and disk_name:
            operation_lease_service.ensure_current_owner(session, vmid)
            try:
                proxmox_service.resize_disk(
                    node, vmid, resource_type, disk_name, disk_size
                )
            except Exception as exc:
                if not config_applied:
                    raise
                # CPU／記憶體已經寫進機器：先記一筆部分生效的稽核再拋錯，
                # 否則管理員以為什麼都沒改，稽核也查不到是誰改的。
                try:
                    audit_service.log_action(
                        session=session,
                        user_id=user_id,
                        vmid=vmid,
                        action="spec_direct_update",
                        details=(
                            f"Direct spec update (partial, disk resize failed): "
                            f"{', '.join(changes)}; disk {disk_size} not applied: {exc}"
                        ),
                    )
                except Exception:
                    logger.error(
                        "Failed to audit partial spec update for %s", vmid, exc_info=True
                    )
                raise ProxmoxError(
                    t(
                        "resource.specUpdatePartialDiskFailed",
                        vmid=vmid,
                        applied=", ".join(applied_labels or changes),
                    )
                ) from exc
            changes.append(f"Disk: {disk_size}")

        audit_service.log_action(
            session=session,
            user_id=user_id,
            vmid=vmid,
            action="spec_direct_update",
            details=f"Direct spec update: {', '.join(changes)}",
        )

        return {"message": f"Spec updated: {', '.join(changes)}"}
    except AppError:
        raise
    except Exception:
        logger.exception("Failed to update spec for %s", vmid)
        raise ProxmoxError(t("resource.specUpdateFailed", vmid=vmid))


# ─── Auto-stop / practice session helpers ─────────────────────────────────────


def _exempt_from_practice_quota(session: Session, resource: Any) -> bool:
    """手動開機後要不要略過「練習時段到了自動關機」。

    練習時段只管以學生身分拿到的機器。課堂機看的是關係不是帳號角色：開這個班
    的人自己那一套（示範機）不排；名單上的人不管帳號是學生還是老師（老師可以當
    別人班上的學生），都照學生規則。個人機沒有班級可以比對，看擁有者的角色：
    老師／管理員自己的機器（含共享給學生的那些）手動開機不該被排 3 小時後關機。
    找不到擁有者或班級時維持保守（照學生規則）。
    """
    owner_id = getattr(resource, "user_id", None)
    if owner_id is None:
        return False
    class_id = getattr(resource, "teaching_class_id", None)
    if class_id is not None:
        teaching_class = session.get(TeachingClass, class_id)
        return teaching_class is not None and teaching_class.owner_id == owner_id
    owner = session.get(User, owner_id)
    return owner is not None and get_user_role(owner) != UserRole.student


def _set_auto_stop_for_user_start(*, session: Session, vmid: int) -> None:
    """Decide the ``auto_stop_at`` to write when a student manually starts a VM.

    Inside a course window: keep the window-grace stop (until window_end + grace).
    Outside any window: practice quota (now + practice_session_hours).
    """
    policy = get_schedule_policy(session=session)
    now = _utc_now()

    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource and resource.teaching_class_id and resource.batch_job_id:
        job = session.get(BatchProvisionJob, resource.batch_job_id)
        if job and is_in_window(job.next_window_start, job.next_window_end, now):
            resource_repo.set_auto_stop(
                session=session,
                vmid=vmid,
                auto_stop_at=job.next_window_end,
                auto_stop_reason="window_grace",
            )
            return

    request = vm_request_repo.get_window_request_for_vmid(
        session=session,
        vmid=vmid,
        source_request_id=getattr(resource, "request_id", None),
    )
    if request and is_in_window(
        request.next_window_start, request.next_window_end, now
    ):
        # In course window — the scheduler already set window_grace; don't shorten it.
        return

    if _exempt_from_practice_quota(session, resource):
        return

    # Outside any window: enforce practice-quota auto-stop.
    auto_stop_at = now + timedelta(hours=policy.practice_session_hours)
    # 核准時段剩沒多久時，自動關機不能排到時段結束之後：顯示的倒數要和
    # 時段檢查擋下開機的界線一致，接近結束時前端才會跳警告。已結案（機器刪除／
    # 轉範本）的申請單 start_window_state 會略過、開機會放行，它的 end_at
    # 可能已過，不能拿來夾住，否則寫進去的時間是過去、下一輪排程立刻關機。
    if (
        request is not None
        and getattr(request, "resource_warning", None) not in RESOURCE_DELETED_MARKERS
        and getattr(request, "end_at", None) is not None
    ):
        window_end = _ensure_utc(request.end_at)
        if window_end is not None:
            auto_stop_at = min(auto_stop_at, window_end)
    resource_repo.set_auto_stop(
        session=session,
        vmid=vmid,
        auto_stop_at=auto_stop_at,
        auto_stop_reason="practice_quota",
    )


def _approved_window_end(
    *, session: Session, vmid: int, source_request_id: Any
) -> datetime | None:
    """這台機器的核准使用時段結束時間（沒有核准時段就回 None）。"""
    window_request = vm_request_repo.get_window_request_for_vmid(
        session=session,
        vmid=vmid,
        source_request_id=source_request_id,
    )
    if window_request is None:
        return None
    return _ensure_utc(window_request.end_at)


def extend_session(
    *,
    session: Session,
    vmid: int,
    user_id: uuid.UUID,
) -> ExtendSessionResponse:
    """Extend an active personal or teaching-class machine session.

    Only allowed when:
    - Caller owns the resource
    - An auto-stop is scheduled for either a practice quota or course window

    The configured practice-session duration is added after the later of now
    and the current stop time, so extending early never shortens the session.
    The new stop time is capped by the approved usage window (``end_at``) and
    by ``now`` plus two practice-session durations, so repeated calls cannot
    push the auto-stop arbitrarily far into the future. ``extended_minutes``
    reports the actual increase, which is smaller when a cap applies.
    """
    resource = resource_repo.get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        raise BadRequestError("Resource not found")
    if resource.user_id != user_id:
        raise BadRequestError("Not the owner of this resource")
    request_id = getattr(resource, "request_id", None)
    request = session.get(VMRequest, request_id) if request_id else None
    if request and request.request_kind == "quick_template":
        raise BadRequestError("Quick-practice sessions have a fixed time limit.")
    if resource.auto_stop_reason not in {"practice_quota", "window_grace"}:
        raise BadRequestError(
            "Session can only be extended while an automatic stop is scheduled."
        )

    policy = get_schedule_policy(session=session)
    now = _utc_now()
    window_end = _approved_window_end(
        session=session, vmid=vmid, source_request_id=request_id
    )
    if window_end is not None and window_end <= now:
        raise BadRequestError(t("resource.session_extend_window_ended"))
    current_stop = _ensure_utc(resource.auto_stop_at)
    extension_base = max(now, current_stop) if current_stop else now
    duration = timedelta(hours=policy.practice_session_hours)
    new_stop = extension_base + duration
    limit = now + 2 * duration
    if window_end is not None:
        limit = min(limit, window_end)
    new_stop = min(new_stop, limit)
    extended_minutes = int((new_stop - extension_base).total_seconds() // 60)
    if extended_minutes <= 0:
        raise BadRequestError(t("resource.session_extend_at_limit"))
    resource_repo.set_auto_stop(
        session=session,
        vmid=vmid,
        auto_stop_at=new_stop,
        auto_stop_reason="practice_quota",
    )
    audit_service.log_action(
        session=session,
        user_id=user_id,
        vmid=vmid,
        action="resource_extend_session",
        details=f"Extended practice session to {new_stop.isoformat()}",
    )
    return ExtendSessionResponse(
        vmid=vmid,
        auto_stop_at=new_stop,
        extended_minutes=extended_minutes,
    )


def get_session_status(
    *,
    session: Session,
    vmid: int,
    resource_info: dict,
) -> SessionStatusResponse:
    """Live session info for the student UI (polled every ~30s).

    Reports whichever warning is more urgent:
    - ``warn_reason="auto_stop"``: VM has an ``auto_stop_at`` within the
      configured warning window (class practice quota or course-window grace).
    - ``warn_reason="expiry"``: VM's ``expiry_date`` is within
      ``policy.expiry_warning_hours`` (admin-configurable, defaults to 24 h).

    auto_stop wins when both apply, since it's typically minutes away while
    expiry is at least hours.
    """
    name, resource_type = _pve_identity(resource_info)
    return _session_status(
        session=session,
        vmid=vmid,
        resource=resource_repo.get_resource_by_vmid(session=session, vmid=vmid),
        running=resource_info.get("status") == "running",
        policy=get_schedule_policy(session=session),
        name=name,
        resource_type=resource_type,
    )


def list_my_session_statuses(
    *, session: Session, user_id: uuid.UUID
) -> list[SessionStatusResponse]:
    """本人所有執行中機器的 session 狀態（學生 UI 的關機警告一次輪詢完）。

    原本前端每 30 秒對每台執行中的機器各打一次 ``/{vmid}/session-status``，
    每次都要 find_resource；這裡一份叢集清單、一份排程政策就算完。
    """
    resources = resource_repo.get_resources_by_user(session=session, user_id=user_id)
    if not resources:
        return []
    end_read_transaction(session)
    pve_by_vmid = proxmox_service.list_all_resources_by_vmid()
    policy = get_schedule_policy(session=session)
    statuses: list[SessionStatusResponse] = []
    for resource in resources:
        entry = pve_by_vmid.get(resource.vmid)
        if entry is None or entry.get("status") != "running":
            continue
        name, resource_type = _pve_identity(entry)
        statuses.append(
            _session_status(
                session=session,
                vmid=resource.vmid,
                resource=resource,
                running=True,
                policy=policy,
                name=name,
                resource_type=resource_type,
            )
        )
    return statuses


def _pve_identity(
    entry: dict | None,
) -> tuple[str | None, Literal["qemu", "lxc"] | None]:
    """從既有的 PVE 條目（單台查詢的 ``find_resource`` 或清單項目）取名稱與類型。

    名稱比照資源清單把 Punycode 還原成 Unicode 顯示；拿不到或不是
    ``qemu``／``lxc`` 時回 None，讓前端退回 VMID，不猜類型。
    """
    if not isinstance(entry, dict):
        return None, None
    raw_name = entry.get("name")
    name = (
        from_punycode_hostname(raw_name)
        if isinstance(raw_name, str) and raw_name.strip()
        else None
    )
    raw_type = entry.get("type")
    resource_type = raw_type if raw_type in {"qemu", "lxc"} else None
    return name, resource_type


def _session_status(
    *,
    session: Session,
    vmid: int,
    resource: Resource | None,
    running: bool,
    policy: Any,
    name: str | None = None,
    resource_type: Literal["qemu", "lxc"] | None = None,
) -> SessionStatusResponse:
    auto_stop_at = resource.auto_stop_at if resource else None
    auto_stop_reason = resource.auto_stop_reason if resource else None
    request_id = getattr(resource, "request_id", None) if resource else None
    request = session.get(VMRequest, request_id) if request_id else None
    quick_practice_limited = bool(
        request and request.request_kind == "quick_template"
    )

    minutes_until_stop: int | None = None
    auto_stop_warn = False
    if running and auto_stop_at:
        delta = auto_stop_at - _utc_now()
        # 無條件進位且至少 1：最後一分鐘、或時間到了但排程器（每 60 秒一輪）還沒關機時，
        # 曾顯示「約 0 分鐘後自動關機」
        minutes_until_stop = max(math.ceil(delta.total_seconds() / 60), 1)
        auto_stop_warn = minutes_until_stop <= policy.practice_warning_minutes

    expiry_at: datetime | None = None
    hours_until_expiry: int | None = None
    expiry_warn = False
    if running and resource and resource.expiry_date and resource.batch_job_id is None:
        expiry_at = expiry_datetime(resource.expiry_date)
        delta_h = (expiry_at - _utc_now()).total_seconds() / 3600
        hours_until_expiry = max(math.ceil(delta_h), 0)
        expiry_warn = 0 < delta_h <= policy.expiry_warning_hours

    # auto_stop is more urgent (minutes vs hours), so it takes priority.
    if auto_stop_warn:
        warn_reason: Literal["auto_stop", "expiry"] | None = "auto_stop"
    elif expiry_warn:
        warn_reason = "expiry"
    else:
        warn_reason = None

    # Practice and teaching-window sessions can both be extended by the owner.
    # Expiry extensions go through spec_change_requests, not this endpoint.
    # The same limits as extend_session apply: the approved usage window and
    # now plus two practice-session durations. Without a session (only the
    # property tests call it that way) the window cannot be looked up, so the
    # basic judgement is kept.
    can_extend = bool(
        running
        and not quick_practice_limited
        and auto_stop_reason in {"practice_quota", "window_grace"}
    )
    if can_extend and session is not None:
        window_end = _approved_window_end(
            session=session, vmid=vmid, source_request_id=request_id
        )
        now = _utc_now()
        if window_end is not None and window_end <= now:
            can_extend = False
        elif auto_stop_at is not None:
            limit = now + timedelta(
                hours=2 * policy.practice_session_hours
            )
            if window_end is not None:
                limit = min(limit, window_end)
            if _ensure_utc(auto_stop_at) >= limit:
                can_extend = False

    return SessionStatusResponse(
        vmid=vmid,
        name=name if isinstance(name, str) and name.strip() else None,
        resource_type=resource_type if resource_type in {"qemu", "lxc"} else None,
        running=running,
        auto_stop_at=auto_stop_at,
        auto_stop_reason=auto_stop_reason,
        minutes_until_stop=minutes_until_stop,
        expiry_at=expiry_at,
        hours_until_expiry=hours_until_expiry,
        should_warn=warn_reason is not None,
        warn_reason=warn_reason,
        can_extend=can_extend,
    )


def batch_action(
    *,
    session: Session,
    vmids: list[int],
    action: str,
    user: User,
) -> BatchActionResponse:
    """Batch control/delete for multiple resources.

    每個 vmid 的授權規則與單機端點完全相同（不要在這裡另寫一份 ``user_id`` 比對：
    課堂機的 ``user_id`` 是學生，只比對 user_id 會讓學生刪掉老師佈建的班級機）：
    - 電源操作走使用層級 ``require_resource_use``（擁有者／管理員／
      班級老師／被分享者，與單機端點的 ``check_resource_control_access`` 同一份規則）。
    - 刪除走管理層級 ``require_resource_management``，並和單機刪除走同一個入口
      （``deletion_service.request_deletion``）：移到資源回收桶，不直接 purge/force。
    """
    from app.services.resource import deletion_service

    results: list[BatchActionResultItem] = []
    # rollback 後 user 物件會過期，先把 id 取出來給後面的機器用
    actor_id = user.id

    for vmid in vmids:
        trashed = False
        try:
            if action == "delete":
                # 和單機刪除同一個入口：平台上登記的機器移到資源回收桶
                require_resource_management(session=session, user=user, vmid=vmid)
                created = deletion_service.request_deletion(
                    session=session, user=user, vmid=vmid
                )
                trashed = bool(created.trashed)
                message = (
                    f"Resource {vmid} moved to recycle bin"
                    if trashed
                    else f"Resource {vmid} deletion queued"
                )

            else:
                resource_info = proxmox_service.find_resource(vmid)
                require_resource_use(session=session, user=user, vmid=vmid)
                control(
                    session=session,
                    vmid=vmid,
                    action=action,
                    resource_info=resource_info,
                    user_id=actor_id,
                )
                message = f"Resource {vmid} {action} succeeded"

            results.append(
                BatchActionResultItem(
                    vmid=vmid, success=True, message=message, trashed=trashed
                )
            )
        except PermissionDeniedError:
            # 失敗的那台可能已 flush 尚未 commit，先還原再處理下一台，
            # 否則未提交的變更會被下一台的 commit 一起寫進去
            session.rollback()
            results.append(
                BatchActionResultItem(
                    vmid=vmid, success=False, message="Permission denied"
                )
            )
        except AppError as e:
            session.rollback()
            logger.warning("Batch %s failed for vmid=%s: %s", action, vmid, e.message)
            results.append(
                BatchActionResultItem(
                    vmid=vmid, success=False, message=e.message
                )
            )
        except Exception:
            # 資料庫例外會讓 session 停在失效的交易，不 rollback 下一台
            # 第一個查詢就會拋 PendingRollbackError；內部訊息不回給使用者
            session.rollback()
            logger.exception("Batch %s failed for vmid=%s", action, vmid)
            results.append(
                BatchActionResultItem(
                    vmid=vmid,
                    success=False,
                    message=t(
                        "resource.batchActionFailed",
                        vmid=vmid,
                        action=_translated_action(action),
                    ),
                )
            )

    succeeded = sum(1 for r in results if r.success)
    return BatchActionResponse(
        total=len(results),
        succeeded=succeeded,
        failed=len(results) - succeeded,
        results=results,
    )
