from __future__ import annotations

import asyncio
import logging
import time
import uuid
from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.core.db import engine
from app.core.i18n import t
from app.domain.resource_markers import GPU_WAIT_MARKER, GPU_WAIT_MARKERS
from app.domain.scheduling.models import ScheduledTask
from app.domain.scheduling.runner import run_polling_scheduler
from app.exceptions import (
    ConflictError,
    NotFoundError,
    ProxmoxError,
    PveTaskFailedError,
)
from app.infrastructure.proxmox import get_connection_id_for_node
from app.models import (
    IpAllocation,
    VMProvisioningStatus,
    VMRequest,
    VMRequestStatus,
)
from app.repositories import mining as mining_repo
from app.repositories import resource as resource_repo
from app.repositories import vm_request as vm_request_repo
from app.services.network import ip_management_service
from app.services.proxmox import provisioning_service, proxmox_service
from app.services.resource import guest_ssh_login, operation_lease_service
from app.services.scheduling import policy as scheduling_policy
from app.services.scheduling import provision_pool, recurrence_scheduler
from app.services.scheduling import support as scheduling_support
from app.services.security import mining_guard
from app.services.user import audit_service
from app.services.vm import vm_request_placement_service
from app.utils.timeutil import normalize_datetime

logger = logging.getLogger(__name__)

# 這些名稱由此模組 re-export，測試以
# ``app.services.scheduling.coordinator.<name>`` 引用或 monkeypatch。
SCHEDULER_POLL_SECONDS = scheduling_policy.SCHEDULER_POLL_SECONDS

# 自動開機改為阻塞等待 PVE 任務結果，才能攔截 vGPU 開不起來這類
# 「API 接受了、QEMU 卻起不來」的失敗（qmstart 任務通常數秒內結束）
_START_TASK_WAIT_SECONDS = 60.0

# 到期關機逐台送出：只等這麼久就放手，任務在 PVE 端照跑。租約內的等待上限
# 可達 300 秒，多台同時到期時一輪排程會被拖住數十分鐘；放手後下一輪用
# auto_stop_at 追蹤（process_auto_stops 升級成強制斷電）
_DUE_STOP_TASK_WAIT_SECONDS = 2.0

# 到期關機每輪的總時間上限：超過就把剩下的申請單留給下一輪，下一輪
# 從第一台沒處理到的開始（見 ``_due_stop_next_vmid``）。
_DUE_STOP_ROUND_BUDGET_SECONDS = 30.0

# 上一輪因每輪總時間上限被留下的第一台到期機器的 vmid；全部處理完為 None。
_due_stop_next_vmid: int | None = None

# GPU 暫時開不了機時寫進 resource_warning 的固定標記（顯示時才轉成目前語言）；
# 開機成功後以標記比對清除，舊資料的中文原文也算同一個等待狀態
GPU_WAIT_WARNING = GPU_WAIT_MARKER


def _is_gpu_wait_warning(warning: str | None) -> bool:
    """``resource_warning`` 是否表示正在等 GPU 資源釋出（新標記或舊中文值）。"""
    return warning in GPU_WAIT_MARKERS

# vGPU/passthrough 啟動失敗在 qmstart 任務 log 裡的特徵字串
_GPU_START_ERROR_MARKERS = (
    "nvidia-vgpu",
    "vfio",
    "mdev",
    "error getting device from group",
)


def _is_gpu_start_failure(message: str) -> bool:
    lower = message.lower()
    return any(marker in lower for marker in _GPU_START_ERROR_MARKERS)


def _utc_now() -> datetime:
    return scheduling_policy.utc_now()


def _cleanup_stale_network_rules(*, session: Session, vmid: int) -> None:
    """清掉已消失機器的反向代理與 NAT 規則（stale-VMID 回復用）。

    兩段都試過才拋出第一個錯誤：規則列的外鍵會連帶刪掉 DB 紀錄，
    但 Gateway 上的 nginx 設定與 Cloudflare DNS 紀錄不會跟著消失；
    還沒清完就刪 Resource 列的話，zone／record id 也一起不見，之後
    無從清理。呼叫端在這裡失敗就等下一輪重試，Resource 列與 IP
    分配都還在。
    """
    from app.services.network import nat_service, reverse_proxy_service

    gateway_error: Exception | None = None
    try:
        reverse_proxy_service.remove_reverse_proxy_rules_for_vmid(session, vmid)
    except Exception as exc:
        gateway_error = gateway_error or exc
        logger.error(
            "Failed to clean up reverse proxy rules for stale VMID %s: %s",
            vmid,
            exc,
            exc_info=True,
        )
    try:
        nat_service.remove_nat_rules_for_vmid(session, vmid)
    except Exception as exc:
        gateway_error = gateway_error or exc
        logger.error(
            "Failed to clean up NAT rules for stale VMID %s: %s",
            vmid,
            exc,
            exc_info=True,
        )
    if gateway_error is not None:
        raise gateway_error


class _AdoptTransient(Exception):
    """認領暫時做不到（PVE 讀不到、半成品刪不掉）：下一輪再試，不標 failed。"""


def _config_matches_request(
    config: dict, request: VMRequest, allocated_ip: str, resource_type: str
) -> bool:
    """PVE 設定是否已套用這張申請單要的規格與配發的 IP（VM 另含登入金鑰與顯卡）。"""
    try:
        if int(config.get("cores")) != int(request.cores):
            return False
        if int(config.get("memory")) != int(request.memory):
            return False
    except (TypeError, ValueError):
        return False
    net_blob = str(config.get("ipconfig0") or "") + "\n" + str(
        config.get("net0") or ""
    )
    if f"ip={allocated_ip}/" not in net_blob:
        return False
    if resource_type != "lxc":
        if not str(config.get("sshkeys") or "").strip():
            return False
        if request.gpu_mapping_id and not str(config.get("hostpci0") or "").strip():
            return False
    # LXC 的 ssh-public-keys 是建立容器時的一次性參數，PVE 設定查詢不會回傳；
    # 平台金鑰由認領後補設，防火牆規則由 _machine_fully_configured 檢查。
    return True


def _machine_fully_configured(
    *, session: Session, request: VMRequest, node: str, vmid: int, resource_type: str
) -> bool:
    """認領前確認機器已完成 execute_provision clone 之後的設定步驟。

    沒有 IP 分配紀錄的機器不是這次規劃建的（或 IP 已在失敗路徑放掉），
    設定也沒有套用過，一律當成半成品。讀不到 PVE 設定或防火牆規則時拋
    ProxmoxError，呼叫端視為暫時性錯誤、下一輪再試。
    """
    allocated_ip = resource_repo.get_allocated_ip_address(session=session, vmid=vmid)
    if not allocated_ip:
        return False
    try:
        config = proxmox_service.get_config(node, vmid, resource_type)
    except Exception as exc:
        # get_config 直接呼叫 proxmoxer：API 失敗拋 ResourceException，
        # 網路中斷拋 requests 的連線例外。包成 ProxmoxError 讓呼叫端視為
        # 暫時性錯誤、下一輪再試，不要落到一般例外把申請單標成 failed。
        logger.error(
            "Failed to read PVE config for VMID %s on node %s: %s",
            vmid,
            node,
            exc,
            exc_info=True,
        )
        raise ProxmoxError(
            f"Cannot read PVE config for VMID {vmid} on node {node}: {exc}"
        ) from exc
    if not _config_matches_request(config, request, allocated_ip, resource_type):
        return False
    from app.services.network import firewall_service

    # setup_default_rules 至少會留一條往網關的出站規則；沒有規則代表它還沒跑過
    return bool(
        firewall_service.list_vm_firewall_rules_strict(node, vmid, resource_type)
    )


def _ensure_adopted_blocked_subnets(node: str, vmid: int, resource_type: str) -> None:
    """認領前補齊管理員的封鎖網段。

    _machine_fully_configured 只看得出預設規則寫過，看不出封鎖網段寫到哪裡。
    補不上就不認領、下一輪再試，和建機時套不上就失敗一致。
    """
    from app.services.network import firewall_service

    try:
        firewall_service.ensure_blocked_subnets(node, vmid, resource_type)
    except Exception as exc:
        logger.error(
            "Failed to apply blocked subnets to VMID %s on node %s: %s",
            vmid,
            node,
            exc,
            exc_info=True,
        )
        raise _AdoptTransient(
            f"Blocked subnets could not be applied to VMID {vmid}: {exc}"
        ) from exc


def _release_adopted_ip(session: Session, vmid: int, *, node: str = "") -> None:
    """半成品刪掉後放掉它的 IP。放不掉不中斷重建，改由租約對帳再放一次。"""
    try:
        ip_management_service.release_ip(session, vmid, restore_reservation=True)
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Failed to release the IP of adopted VMID %s", vmid)
        provisioning_service.leave_ip_to_reconciliation(vmid, node=node)


def _sync_lxc_platform_key(
    *, session: Session, node: str, vmid: int, resource_type: str
) -> None:
    if resource_type != "lxc":
        guest_ssh_login.schedule_after_start(node, vmid, resource_type)
        return
    from app.services.resource import resource_service

    resource_service.ensure_lxc_platform_key(
        session=session,
        node=node,
        vmid=vmid,
    )
    resource_service.ensure_lxc_login_password(
        session=session,
        node=node,
        vmid=vmid,
    )


def _adopt_existing_resource(
    *,
    session: Session,
    request: VMRequest,
) -> tuple[int, str, str | None, bool] | None:
    """Try to adopt an already-existing Proxmox resource for this request.

    Returns (vmid, actual_node, placement_strategy, started) or None.
    """
    resource_type = scheduling_policy.resource_type_for_request(request)
    existing_resource = scheduling_support.find_existing_resource_for_request(
        session=session,
        request=request,
    )
    if existing_resource is None:
        return None

    desired_node = str(request.desired_node or request.assigned_node or "")
    placement_strategy_used = (
        request.placement_strategy_used
        or vm_request_placement_service.DEFAULT_PLACEMENT_STRATEGY
    )
    vmid = int(existing_resource["vmid"])
    actual_node = str(existing_resource["node"])
    try:
        fully_configured = _machine_fully_configured(
            session=session,
            request=request,
            node=actual_node,
            vmid=vmid,
            resource_type=resource_type,
        )
    except ProxmoxError as exc:
        raise _AdoptTransient(
            f"Cannot verify VMID {vmid} is fully configured: {exc}"
        ) from exc
    if not fully_configured:
        # 半成品：clone 完但設定步驟（規格、網路、IP、SSH 金鑰、顯卡、防火牆）
        # 沒做完。刪掉重建，不要把範本規格的機器標成 completed。
        if not provisioning_service.cleanup_failed_resource(
            actual_node,
            vmid,
            resource_type,
            name=str(request.hostname or ""),
        ):
            raise _AdoptTransient(
                f"Half-configured VMID {vmid} could not be removed yet"
            )
        _release_adopted_ip(session, vmid, node=actual_node)
        logger.warning(
            "Removed half-configured %s VMID %s for request %s; re-provisioning",
            resource_type, vmid, request.id,
        )
        return None
    _ensure_adopted_blocked_subnets(actual_node, vmid, resource_type)
    if not resource_repo.get_resource_by_vmid(session=session, vmid=vmid):
        # 原本的 plan（連同密碼）已隨中斷的 worker 消失。LXC 可於開機後補設：
        # 申請單上還留著的密碼先存成待套用，下方 _sync_lxc_platform_key 會套進去。
        # 申請單沒有密碼 ＝ 沿用範本密碼，不補。QEMU 開機後改不了 cipassword，不處理。
        password_plan = (
            provisioning_service.request_password_plan(request)
            if resource_type == "lxc"
            else {}
        )
        resource_repo.create_resource(
            session=session,
            vmid=vmid,
            connection_id=get_connection_id_for_node(actual_node),
            user_id=request.user_id,
            environment_type=request.environment_type,
            os_info=request.os_info,
            expiry_date=request.expiry_date,
            template_id=request.template_id,
            login_password_pending_encrypted=(
                provisioning_service.pending_login_password_encrypted(password_plan)
            ),
            login_password_pending_hash=(
                provisioning_service.pending_login_password_hash(password_plan)
            ),
            request_id=request.id,
            commit=False,
        )
        ip_management_service.link_ip_to_resource(session, vmid)
        # 密碼已交給資源（或這條路徑用不到），申請單不再留副本
        request.password = None
        request.password_hash = None
        session.add(request)
    vm_request_repo.update_vm_request_provisioning(
        session=session,
        db_request=request,
        vmid=vmid,
        assigned_node=desired_node or actual_node,
        desired_node=desired_node or actual_node,
        actual_node=actual_node,
        placement_strategy_used=placement_strategy_used,
        provisioning_status=VMProvisioningStatus.completed,
        provisioning_error=None,
        commit=False,
    )
    with operation_lease_service.lease(
        session,
        vmid,
        "coordinator_adopt",
        ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
    ):
        status = proxmox_service.get_status(actual_node, vmid, resource_type)
        started = False
        # 因疑似挖礦被暫停的機器照樣認領，但不開機（資源列在上面已補建，才分得出
        # 事件是這台的還是前一台同 VMID 機器的）
        held = mining_guard.is_held(session, vmid)
        if str(status.get("status") or "").lower() != "running" and not held:
            operation_lease_service.ensure_current_owner(session, vmid)
            proxmox_service.control(actual_node, vmid, resource_type, "start")
            started = True
        if held:
            logger.warning(
                "Not starting adopted VMID %s for request %s: held by a mining "
                "incident",
                vmid, request.id,
            )
        else:
            _sync_lxc_platform_key(
                session=session,
                node=actual_node,
                vmid=vmid,
                resource_type=resource_type,
            )
    audit_service.log_action(
        session=session,
        user_id=None,
        vmid=vmid,
        action="resource_start",
        details=(
            f"Adopted existing {request.resource_type} resource for request {request.id}"
        ),
        commit=False,
    )
    logger.warning(
        "Adopted existing %s resource VMID %s for request %s",
        resource_type, vmid, request.id,
    )
    return vmid, actual_node, placement_strategy_used, started


def _release_planned_ip(session: Session, plan: dict, *, node: str = "") -> None:
    """放掉規劃時配給這個 VMID 的 IP。呼叫前要先確定 PVE 上沒有這台機器。

    放不掉不中斷呼叫端的收尾，改由租約對帳再放一次。
    """
    vmid = int(plan["vmid"])
    try:
        ip_management_service.release_ip(
            session,
            vmid,
            restore_reservation=bool(plan.get("ip_reservation_key")),
            reservation_key=plan.get("ip_reservation_key"),
        )
        session.commit()
    except Exception:
        session.rollback()
        logger.exception("Failed to release the IP of VMID %s", vmid)
        provisioning_service.leave_ip_to_reconciliation(vmid, node=node)


def _discard_unwanted_machine(session: Session, plan: dict, *, node: str) -> None:
    """機器建好了卻沒有申請單可以掛：刪掉它，再放掉它的 IP。"""
    if not provisioning_service.cleanup_failed_resource(
        node, int(plan["vmid"]), plan["resource_type"], name=plan["hostname"]
    ):
        # 機器還在、可能還開著：IP 留給它，等租約對帳刪掉機器再放
        logger.error(
            "Could not remove VMID %s; keeping its IP until lease reconciliation "
            "has removed the machine",
            plan["vmid"],
        )
        return
    _release_planned_ip(session, plan, node=node)


def _provision_new_resource(
    *,
    session: Session,
    request: VMRequest,
) -> tuple[int, str, str | None] | None:
    """Mark provisioning running, clone outside txn, then record VMID.

    The caller (``_adopt_or_provision_due_request``) already holds the row
    lock (SELECT FOR UPDATE SKIP LOCKED). This is the core anti-duplication
    pattern:
    1. provisioning_status = running, commit (visible to other sessions)
    2. plan_provision (resolve storage etc.) in a short txn
    3. commit / close session
    4. execute_provision (clone VM) with no open transaction
    5. Open new session, record vmid and provisioning_status, commit

    A failure in plan or clone marks the request ``provisioning_status=failed``
    and re-raises. Returns ``None`` when the request stopped being approved
    during the clone (the orphan VM is removed).
    """
    desired_node = str(request.desired_node or request.assigned_node or "")

    # --- Phase 1: mark provisioning running + plan (short transaction) ----
    request.provisioning_status = VMProvisioningStatus.running
    request.provisioning_started_at = _utc_now()
    request.provisioning_error = None
    session.add(request)
    session.commit()
    logger.info("Marked request %s as provisioning", request.id)

    try:
        # 送單時的配額檢查看不到後來一起核准的其他申請；真正要開機器前再驗
        # 一次（這張單自己會被排除、PVE 查詢失敗 fail-open）。
        from app.services.resource import (
            quota_service,
        )

        quota_service.check_quota_for_provision(session, request)
        # plan 內的 next_vmid() 與 IP 配發要在跨 worker 的 VMID 鎖內完成並
        # commit，否則併發的 plan 會讀到同一個 cluster.nextid、兩張單撞 VMID。
        with proxmox_service.vmid_allocation_lock(db_engine=session.get_bind()):
            plan = provisioning_service.plan_provision(
                session=session,
                db_request=request,
            )
            session.commit()
    except Exception as plan_exc:
        # Plan failed — mark provisioning failed (a retry re-queues it).
        # IP allocated during plan_provision is already flushed to session;
        # rollback first, then mark the request failed cleanly.
        session.rollback()
        request = vm_request_repo.get_vm_request_by_id(
            session=session, request_id=request.id, for_update=True,
        )
        if request:
            request.provisioning_status = VMProvisioningStatus.failed
            request.provisioning_error = (
                f"Failed to plan provisioning: {plan_exc}"[:500]
            )
            # plan 階段失敗表示根本還沒碰到 PVE：清掉 provisioning_started_at，
            # 否則下一次重試會走認領、撿到同名的既有機器（見
            # _adopt_or_provision_due_request 的門檻）。
            request.provisioning_started_at = None
            session.add(request)
            session.commit()
        raise

    request_id = request.id
    request_user_id = request.user_id
    request_env_type = request.environment_type
    request_os_info = request.os_info
    request_expiry_date = request.expiry_date
    request_template_id = request.template_id
    request_resource_type = request.resource_type

    # Close session so clone runs outside any transaction.
    session.commit()

    # --- Phase 2: execute clone (NO open transaction) ---------------------
    new_vmid: int | None = None
    try:
        with Session(engine) as lease_session:
            with operation_lease_service.lease(
                lease_session,
                int(plan["vmid"]),
                "provision",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            ):
                new_vmid, actual_node = provisioning_service.execute_provision(plan)
                # 停頓太久、租約已經過期時，對帳可能已經把這台當成沒人登記的機器刪掉
                operation_lease_service.ensure_current_owner(lease_session, new_vmid)
    except Exception as provision_exc:
        # Clone failed — release the allocated IP and mark provisioning failed.
        with Session(engine) as rollback_session:
            if (
                # 建機已經做完，是收租約時出錯
                new_vmid is not None
                or plan.get("machine_may_exist")
                or operation_lease_service.blocks_vmid(
                    rollback_session, int(plan["vmid"])
                )
            ):
                # PVE 可能還在建這台，或半成品暫時刪不掉：它可能正用著這個 IP。
                # 租約對帳確認機器不在之後才會放掉。
                logger.warning(
                    "VMID %s is not settled on PVE yet; keeping its IP until it is",
                    plan["vmid"],
                )
            else:
                _release_planned_ip(rollback_session, plan)

            req = vm_request_repo.get_vm_request_by_id(
                session=rollback_session, request_id=request_id, for_update=True,
            )
            if req and req.vmid is None:
                req.provisioning_status = VMProvisioningStatus.failed
                req.provisioning_error = (
                    f"Failed to execute provisioning: {provision_exc}"[:500]
                )
                rollback_session.add(req)
                rollback_session.commit()
                logger.warning("Marked request %s provisioning failed after clone failure", request_id)
        raise

    # --- Phase 3: record result (new short txn) ---------------------------
    with Session(engine) as finish_session:
        req = vm_request_repo.get_vm_request_by_id(
            session=finish_session, request_id=request_id, for_update=True,
        )
        if req is None:
            logger.error("Request %s vanished after provisioning VMID %s", request_id, new_vmid)
            finish_session.commit()
            _discard_unwanted_machine(finish_session, plan, node=actual_node)
            raise NotFoundError(f"Request {request_id} no longer exists")

        if req.status != VMRequestStatus.approved:
            # clone 期間申請單被取消／駁回：不能把機器掛到非 approved 的單上
            # （會變成沒有 auto-stop、沒有 TTL 回收的孤兒），直接收回。
            logger.warning(
                "Request %s is %s after provisioning VMID %s; removing the orphan",
                request_id, req.status.value, new_vmid,
            )
            finish_session.commit()
            _discard_unwanted_machine(finish_session, plan, node=actual_node)
            return None

        resource_repo.create_resource(
            session=finish_session,
            vmid=new_vmid,
            connection_id=get_connection_id_for_node(actual_node),
            user_id=request_user_id,
            environment_type=request_env_type,
            os_info=request_os_info,
            expiry_date=request_expiry_date,
            template_id=request_template_id,
            ssh_private_key_encrypted=plan.get("ssh_private_key_encrypted"),
            ssh_public_key=plan.get("ssh_public_key"),
            login_password_encrypted=(
                provisioning_service.applied_login_password_encrypted(plan)
            ),
            login_password_pending_encrypted=(
                provisioning_service.pending_login_password_encrypted(plan)
            ),
            login_password_hash=(
                provisioning_service.applied_login_password_hash(plan)
            ),
            login_password_pending_hash=(
                provisioning_service.pending_login_password_hash(plan)
            ),
            request_id=req.id,
            commit=False,
        )
        ip_management_service.link_ip_to_resource(
            finish_session,
            new_vmid,
            reservation_key=plan.get("ip_reservation_key"),
        )
        vm_request_repo.update_vm_request_provisioning(
            session=finish_session,
            db_request=req,
            vmid=new_vmid,
            assigned_node=desired_node or actual_node,
            desired_node=desired_node or actual_node,
            actual_node=actual_node,
            placement_strategy_used=plan["placement_strategy"],
            provisioning_status=VMProvisioningStatus.completed,
            provisioning_error=None,
            commit=False,
        )
        # 密碼已寫進機器（該留的也已隨機器記在 resources），
        # 申請單不再保留副本
        req.password = None
        req.password_hash = None
        finish_session.add(req)

        audit_service.log_action(
            session=finish_session,
            user_id=request_user_id,
            vmid=new_vmid,
            action="lxc_create" if request_resource_type == "lxc" else "vm_create",
            details=f"Provisioned {request_resource_type} for request {request_id} on {actual_node}",
            commit=False,
        )
        finish_session.commit()

    # E1：provision 完成即建受保護初始快照（best-effort，不阻斷）
    from app.services.resource import reset_service

    reset_service.ensure_init_snapshot(new_vmid)

    logger.info(
        "Provisioned request %s → VMID %s on node %s",
        request_id, new_vmid, actual_node,
    )
    return new_vmid, actual_node, plan["placement_strategy"]


def _mark_request_runtime_error(
    *,
    session: Session,
    request_id,
    message: str,
) -> None:
    scheduling_support.mark_request_runtime_error(
        session=session,
        request_id=request_id,
        message=message,
    )


def _is_consumed_or_inactive(request: VMRequest) -> bool:
    return (
        request.status != VMRequestStatus.approved
        or request.provisioning_status == VMProvisioningStatus.failed
    )


def _refresh_actual_node(
    *,
    session: Session,
    request: VMRequest,
) -> tuple[str, dict] | None:
    """鎖定申請單、確認 PVE 上的機器仍是它的，並把節點寫回。

    provisioning_status 不在這裡改：已有機器的申請單「不是 completed」代表
    還欠一次開機（例如使用者按了重試），由 _ensure_request_running 開機成功後
    才寫成 completed。

    回傳 None 代表鎖定重讀後發現申請單已被消耗或停用：本 tick 撈單之後，
    使用者刪機流程可能已把它標成 failed。這個判斷必須在寫回 completed
    之前做，否則下個 tick 會把它當成活單、發現機器不見而重新 clone。
    """
    db_request = vm_request_repo.get_vm_request_by_id(
        session=session,
        request_id=request.id,
        for_update=True,
    ) or request
    if _is_consumed_or_inactive(db_request):
        return None
    if request.vmid is None:
        raise NotFoundError(f"Request {request.id} has no provisioned VMID")
    resource = scheduling_support.find_resource_strict(request.vmid)
    resource_name = str(resource.get("name") or "")
    # hostname is stored as punycode in DB since creation, so a direct
    # comparison is sufficient.
    expected_hostname = str(request.hostname or "")
    if resource_name != expected_hostname:
        raise NotFoundError(
            f"Provisioned resource {request.vmid} name '{resource_name}' "
            f"does not match request hostname '{expected_hostname}'"
        )
    actual_node = str(resource["node"])
    # 每個 tick 每張活單都會走到這裡；節點沒變時不寫（省一次 UPDATE＋refresh）
    already_recorded = (
        db_request.vmid == request.vmid
        and db_request.assigned_node == actual_node
        and db_request.desired_node == actual_node
        and db_request.actual_node == actual_node
        and db_request.provisioning_error is None
    )
    if not already_recorded:
        vm_request_repo.update_vm_request_provisioning(
            session=session,
            db_request=db_request,
            vmid=request.vmid,
            assigned_node=actual_node,
            desired_node=actual_node,
            actual_node=actual_node,
            placement_strategy_used=db_request.placement_strategy_used,
            provisioning_status=None,
            provisioning_error=None,
            commit=False,
        )
    return actual_node, resource


def _adopt_retry_exhausted(request: VMRequest) -> bool:
    """接手門檻（30 分鐘）短於 provision 租約 TTL：租約到期後還拿不到租約，
    代表圍欄卡住，再等下去也沒有出口。"""
    started = normalize_datetime(request.provisioning_started_at)
    if started is None:
        return True
    return _utc_now() - started > timedelta(
        seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS
    )


def _note_gpu_wait(*, session: Session, request: VMRequest) -> None:
    """認領到的機器開不了機是 GPU 記憶體不足：留警示，下一輪繼續重試。"""
    fresh = vm_request_repo.get_vm_request_by_id(
        session=session, request_id=request.id, for_update=True,
    )
    if fresh is None:
        return
    fresh.resource_warning = GPU_WAIT_WARNING
    session.add(fresh)
    session.commit()


def _adopt_or_provision_due_request(
    *,
    session: Session,
    request: VMRequest,
) -> tuple[int, str | None, str | None, bool] | None:
    """Acquire lock, then adopt existing Proxmox resource or fully provision.

    Returns ``(vmid, actual_node, strategy, started)`` on success, or ``None``
    if the lock cannot be acquired (another worker has it) or the request has
    already been handled.
    """
    # SELECT FOR UPDATE SKIP LOCKED — skip if another session holds it.
    locked = vm_request_repo.get_vm_request_by_id(
        session=session,
        request_id=request.id,
        for_update=True,
        skip_locked=True,
    )
    if locked is None:
        return None
    # Re-check: another process may have set vmid or changed status.
    if locked.vmid is not None:
        return None
    if locked.provisioning_status == VMProvisioningStatus.running:
        if not scheduling_policy.is_provisioning_stale(
            locked.provisioning_started_at, now=_utc_now()
        ):
            return None
        # running 超過上限：多半是 clone 中容器重啟或寫回 DB 失敗。先試著
        # 認領 PVE 上可能已建好的機器，認不到再重新 provision。
        # 中斷的那次租約還沒結清時也認不到（見 find_existing_resource_for_request），
        # 會另建一台。原本那台不論有沒有開機，都由租約對帳刪掉並放掉它的 IP。
        logger.warning(
            "Request %s stuck in provisioning since %s; taking over",
            locked.id, locked.provisioning_started_at,
        )

    # 只有之前開始過 provision（中斷接手、stale-VMID 復原）才可能在 PVE 上
    # 留下這張單自己的機器；全新的申請單直接 provision，不去認領同名的
    # 既有機器（可能是範本或未登記的基礎設施 VM）。
    if locked.provisioning_started_at is not None:
        try:
            adopted = _adopt_existing_resource(session=session, request=locked)
        except _AdoptTransient as exc:
            session.rollback()
            logger.warning("Adoption of request %s deferred: %s", locked.id, exc)
            return None
        except ConflictError as exc:
            # 前一次 provision 的租約還沒結清（TTL 長於接手門檻）。租約到期後
            # 還拿不到，多半是圍欄卡住：給申請單一個出口，標 failed 讓使用者
            # 重試，而不是每分鐘無限重試。
            session.rollback()
            if _adopt_retry_exhausted(locked):
                _mark_request_runtime_error(
                    session=session,
                    request_id=locked.id,
                    message=str(exc),
                )
            else:
                logger.warning(
                    "Adoption of request %s deferred: previous provision lease "
                    "still held: %s",
                    locked.id, exc,
                )
            return None
        except scheduling_support.ProxmoxConnectionUnavailableError as exc:
            session.rollback()
            logger.warning(
                "Adoption of request %s deferred: Proxmox connection "
                "unavailable: %s",
                locked.id, exc,
            )
            return None
        except ProxmoxError as exc:
            session.rollback()
            if _is_gpu_start_failure(str(exc)):
                # GPU 記憶體不足屬暫時性：留警示供前端顯示，下一輪繼續重試
                _note_gpu_wait(session=session, request=locked)
            else:
                _mark_request_runtime_error(
                    session=session,
                    request_id=locked.id,
                    message=str(exc),
                )
            return None
        except Exception as exc:
            session.rollback()
            _mark_request_runtime_error(
                session=session,
                request_id=locked.id,
                message=str(exc),
            )
            return None
        if adopted is not None:
            vmid, actual_node, strategy, started = adopted
            session.commit()
            return vmid, actual_node, strategy, started

    # Full provision: mark provisioning → clone outside txn → mark running.
    # _provision_new_resource manages its own sessions/commits.
    _provision_new_resource(session=session, request=locked)
    refreshed = vm_request_repo.get_vm_request_by_id(
        session=session,
        request_id=locked.id,
    )
    if refreshed is None or refreshed.vmid is None:
        return None
    return (
        refreshed.vmid,
        refreshed.actual_node,
        refreshed.placement_strategy_used,
        True,
    )


def _settle_held_request(
    *, session: Session, request: VMRequest, actual_node: str
) -> None:
    """欠一次開機的機器因疑似挖礦被暫停：不開機，申請單照樣記成已建好（不 commit）。

    機器已經交付過，這次開機不再欠著：判定誤判時由解除事件的流程把它開回來，在那之前
    擁有者按開機會看到要等管理員審核。標 failed 的話時段結束的自動關機會跳過這張單，
    留著不動則會一直顯示建立中、每分鐘重試一次。
    """
    if _is_gpu_wait_warning(request.resource_warning):
        request.resource_warning = None
    vm_request_repo.update_vm_request_provisioning(
        session=session,
        db_request=request,
        vmid=request.vmid,
        assigned_node=actual_node,
        desired_node=actual_node,
        actual_node=actual_node,
        placement_strategy_used=request.placement_strategy_used,
        provisioning_status=VMProvisioningStatus.completed,
        provisioning_error=None,
        commit=False,
    )
    logger.warning(
        "Not starting request %s (VMID %s): held by a mining incident",
        request.id, request.vmid,
    )


def _ensure_request_running(
    *,
    session: Session,
    request: VMRequest,
) -> bool:
    """Make sure an approved request has a live VM.

    For requests without a vmid: lock, mark provisioning running, clone, record VMID.
    For requests with a vmid: start the VM only when a start is still owed.

    供應時 clone 完就會開機，之後機器的開關由使用者、時段自動關機、閒置／
    到期回收決定。排程每分鐘都會掃到使用中的申請單（沒有結束時間的立即模式、
    週期性時段的整個學期都在這個集合裡），若每輪都把沒在跑的機器開回來，
    就會蓋掉這些關機。所以只在「還欠一次開機」時才開：
    - provisioning_status 不是 completed（使用者按了重試、先前開機沒成功）
    - 正在等 GPU 釋出（GPU_WAIT_WARNING，之後每輪重試）

    因疑似挖礦被暫停的機器欠的這次開機不補（見 _settle_held_request）。
    """
    resource_type = scheduling_policy.resource_type_for_request(request)

    # ---- No VMID yet → need to provision ---------------------------------
    if request.vmid is None:
        outcome = _adopt_or_provision_due_request(session=session, request=request)
        if outcome is None:
            return False
        # 認領與新 provision 兩條路都已把申請單寫成 completed 並 commit
        _vmid, _actual_node, _strategy, started = outcome
        return started

    # ---- Already provisioned → ensure VM is started ----------------------
    # 本 tick 撈單之後，使用者刪機流程可能已把申請單標成已消耗
    # （provisioning_status=failed）；_refresh_actual_node 在鎖定重讀後、
    # 寫回 completed 之前就會發現並回 None。
    refreshed = _refresh_actual_node(session=session, request=request)
    locked_request = vm_request_repo.get_vm_request_by_id(
        session=session, request_id=request.id, for_update=True,
    )
    if locked_request is not None:
        request = locked_request
    if refreshed is None or _is_consumed_or_inactive(request):
        logger.info(
            "Skipping auto-start for request %s: consumed or deactivated "
            "after this tick began",
            request.id,
        )
        return False
    actual_node, cluster_entry = refreshed

    start_owed = (
        request.provisioning_status != VMProvisioningStatus.completed
        or _is_gpu_wait_warning(request.resource_warning)
    )
    if not start_owed:
        return False

    # 叢集清單（/cluster/resources）已說在跑就不再逐台問 status/current；
    # 說沒在跑才即時確認，避免依稍舊的清單對已開機的機器送 start
    is_running = str(cluster_entry.get("status") or "").lower() == "running"
    if not is_running:
        pve_status = proxmox_service.get_status(
            actual_node, request.vmid, resource_type
        )
        is_running = str(pve_status.get("status") or "").lower() == "running"
    if not is_running:
        with operation_lease_service.lease(
            session,
            int(request.vmid),
            "coordinator_start",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            if mining_guard.is_held(session, int(request.vmid)):
                _settle_held_request(
                    session=session, request=request, actual_node=actual_node
                )
                return False
            try:
                operation_lease_service.ensure_current_owner(
                    session, int(request.vmid)
                )
                proxmox_service.control(
                    actual_node,
                    request.vmid,
                    resource_type,
                    "start",
                    wait_timeout_seconds=_START_TASK_WAIT_SECONDS,
                )
            except ProxmoxError as exc:
                if not _is_gpu_start_failure(str(exc)):
                    raise
                # GPU 記憶體不足屬暫時性：寫警示供前端顯示「等待 GPU 釋出」，
                # 不標 failed——申請單留在 active 清單，之後的 tick 會繼續重試
                request.resource_warning = GPU_WAIT_WARNING
                session.add(request)
                session.commit()
                logger.warning(
                    "Auto-start blocked by GPU capacity for request %s (VMID %s): %s",
                    request.id, request.vmid, exc,
                )
                return False
            except TimeoutError as exc:
                # 任務還在 PVE 端跑（未失敗）：不寫 completed、不清警示，
                # 下一個 tick 看到機器在跑才寫 completed、沒在跑就重試
                logger.warning(
                    "Auto-start task still running for request %s (VMID %s): %s",
                    request.id, request.vmid, exc,
                )
                return False

            _sync_lxc_platform_key(
                session=session,
                node=actual_node,
                vmid=int(request.vmid),
                resource_type=resource_type,
            )
    else:
        # 開機任務逾時那一輪回 False 時，開機後補的設定（LXC 平台金鑰／
        # 待套用密碼、VM 的 SSH 登入排程）還沒做；這一輪清單說機器在跑，
        # 不能只寫 completed 就結束，要在租約內補做一次。
        with operation_lease_service.lease(
            session,
            int(request.vmid),
            "coordinator_start",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            if mining_guard.is_held(session, int(request.vmid)):
                _settle_held_request(
                    session=session, request=request, actual_node=actual_node
                )
                return False
            _sync_lxc_platform_key(
                session=session,
                node=actual_node,
                vmid=int(request.vmid),
                resource_type=resource_type,
            )

    # 成功開機（或已在跑）代表 GPU 已擠得進去，清掉先前的等待警示
    if _is_gpu_wait_warning(request.resource_warning):
        request.resource_warning = None

    vm_request_repo.update_vm_request_provisioning(
        session=session,
        db_request=request,
        vmid=request.vmid,
        assigned_node=actual_node,
        desired_node=actual_node,
        actual_node=actual_node,
        placement_strategy_used=request.placement_strategy_used,
        provisioning_status=VMProvisioningStatus.completed,
        provisioning_error=None,
        commit=False,
    )
    if not is_running:
        audit_service.log_action(
            session=session,
            user_id=None,
            vmid=request.vmid,
            action="resource_start",
            details=f"Auto-started {request.resource_type} request {request.id}",
            commit=False,
        )
        logger.info(
            "Auto-started request %s on node %s with VMID %s",
            request.id, actual_node, request.vmid,
        )
    return not is_running


def _restore_password_for_stale_recovery(request: VMRequest, old_resource) -> bool:
    """把被刪 Resource 上的登入密碼搬回申請單，讓重建用同一組憑證。

    回傳 False 代表密碼無法還原（Windows 自訂密碼只剩雜湊、明文已遺失），
    呼叫端應標 failed 請使用者重設，不要靜默沿用範本密碼。範本 ostype 查不到
    時 ``template_is_windows`` 會拋錯，呼叫端視為暫時性錯誤延後一輪。
    沒有存任何密碼紀錄時維持申請單原狀（沿用範本憑證是合法狀態）。
    """
    if old_resource is None:
        return True
    encrypted = getattr(old_resource, "login_password_encrypted", None) or getattr(
        old_resource, "login_password_pending_encrypted", None
    )
    if encrypted:
        request.password = encrypted
        request.password_hash = None
        return True
    hash_value = getattr(old_resource, "login_password_hash", None) or getattr(
        old_resource, "login_password_pending_hash", None
    )
    if not hash_value:
        return True
    if request.resource_type == "vm" and request.template_id is not None:
        if provisioning_service.template_is_windows(request.template_id):
            return False
    request.password = None
    request.password_hash = hash_value
    return True


def process_single_request_start(request_id: uuid.UUID) -> bool:
    """Immediately trigger provisioning for a single approved request."""
    with Session(engine) as session:
        request = vm_request_repo.get_vm_request_by_id(
            session=session,
            request_id=request_id,
            for_update=True,
            skip_locked=True,
        )
        if not request or request.status != VMRequestStatus.approved:
            return False
        restarting_existing_vm = request.vmid is not None
        try:
            started = _ensure_request_running(
                session=session,
                request=request,
            )
            # 先把建機結果寫進去：快速練習的拓撲／對外發布出錯不能把它一起
            # rollback，也不該被當成這台機器的建機失敗
            session.commit()
        except Exception as exc:
            session.rollback()
            logger.exception(
                "Failed to immediately provision request %s", request_id
            )
            # 重試已建好機器的開機（見 vm_request_service.retry）失敗要寫回 failed，
            # 資源頁才會再顯示失敗與錯誤原因，否則會一直停在建立中。
            # 機器已不存在（NotFoundError）不標：留給排程 tick 的 stale-VMID 復原重新 clone。
            # PVE 連線暫時列不出資源也不標：無法判定機器狀態，等連線恢復
            # 租約被其他操作持有（ConflictError）只是暫時狀態，也不標：下一輪再試
            if restarting_existing_vm and not isinstance(
                exc,
                (
                    NotFoundError,
                    ConflictError,
                    scheduling_support.ProxmoxConnectionUnavailableError,
                ),
            ):
                _mark_request_runtime_error(
                    session=session,
                    request_id=request_id,
                    message=str(exc),
                )
            return False

        # A quick-practice environment becomes ready only after every
        # machine is provisioned and its published network topology has
        # been materialized. This callback is idempotent and row-locked;
        # failures here are retried by the quick-practice lifecycle tick.
        from app.services import quick_practice

        try:
            session.expire_all()
            quick_practice.reconcile_for_request(
                session,
                request_id=request_id,
            )
            session.commit()
        except Exception:
            session.rollback()
            logger.exception(
                "Failed to reconcile quick-practice group for request %s", request_id
            )
        return started


def process_due_request_starts() -> int:
    started_count = 0
    now = _utc_now()

    with Session(engine) as session:
        active_requests = vm_request_repo.list_active_approved_vm_requests(
            session=session,
            at_time=now,
        )

        for request in active_requests:
            if request.vmid is None:
                if (
                    request.provisioning_status == VMProvisioningStatus.running
                    and not scheduling_policy.is_provisioning_stale(
                        request.provisioning_started_at, now=now
                    )
                ):
                    # worker 正在 clone：不用再送，job id 去重也擋得住，但這裡
                    # 先跳過省一次 Redis 往返
                    continue
                # 尚未 provision — 入列到 arq worker 並行 clone（worker 內
                # in-flight 上限，名額滿時 Retry 重排），tick 不再同步等待重 I/O。防重複由 job id
                # 去重 + DB SKIP LOCKED + provisioning_status 再檢查三層保障。
                try:
                    provision_pool.submit_provision(
                        session,
                        request_id=request.id,
                        user_id=request.user_id,
                    )
                except Exception:
                    # 入列失敗（Redis 連不上等）只影響這一筆，下一輪再試；
                    # 不能中止整輪，後面已建好的機器也要繼續處理
                    session.rollback()
                    logger.exception(
                        "Failed to enqueue provisioning for request %s; "
                        "continuing with next request",
                        request.id,
                    )
                continue

            try:
                started = _ensure_request_running(
                    session=session,
                    request=request,
                )
                if started:
                    started_count += 1
                session.commit()
            except scheduling_support.ProxmoxConnectionUnavailableError as exc:
                # 有 PVE 連線列不出資源，或機器還在停用的連線上、pool 之外：
                # 不能當成被刪（清 Resource 重建）也不標 failed，等下一輪再對帳
                session.rollback()
                logger.warning(
                    "Skipping request %s (VMID %s) for this round: %s",
                    request.id, request.vmid, exc,
                )
            except NotFoundError:
                stale_vmid = request.vmid
                session.rollback()
                # Retry find_resource up to 3 times with a short delay
                # to tolerate transient Proxmox API hiccups.
                if stale_vmid is not None:
                    confirmed_gone = True
                    for attempt in range(3):
                        try:
                            scheduling_support.find_resource_strict(stale_vmid)
                            confirmed_gone = False
                            break
                        except NotFoundError:
                            if attempt < 2:
                                time.sleep(2)
                        except ProxmoxError as exc:
                            # 連線有問題時無法確認機器不在，這輪不復原
                            logger.warning(
                                "Cannot confirm VMID %s is gone for request "
                                "%s: %s",
                                stale_vmid, request.id, exc,
                            )
                            confirmed_gone = False
                            break
                    if not confirmed_gone:
                        logger.info(
                            "VMID %s still exists on Proxmox; "
                            "skipping recovery for request %s",
                            stale_vmid, request.id,
                        )
                        continue
                # VMID confirmed absent — clear and re-provision.
                try:
                    # 與「使用者刪機」的競態防護：SkyLab 刪除流程會以
                    # mark_linked_request_consumed 把申請單標成 failed。
                    # 本 tick 撈單在前、刪除 commit 在後時，這裡拿到的是
                    # 舊資料——必須重讀 DB；已標 failed 或已非 approved
                    # 代表刪除是使用者意圖，不是異常消失，不得重建。
                    fresh = vm_request_repo.get_vm_request_by_id(
                        session=session, request_id=request.id,
                    )
                    if (
                        fresh is None
                        or fresh.status != VMRequestStatus.approved
                        or fresh.provisioning_status == VMProvisioningStatus.failed
                    ):
                        logger.info(
                            "Skipping stale-VMID recovery for request %s: "
                            "request was consumed or deactivated during this tick",
                            request.id,
                        )
                        continue
                    request = fresh
                    if stale_vmid is None:
                        continue
                    # 刪 Resource 前先留住現任擁有者與登入密碼：clear 會把
                    # Resource 列刪掉，這兩樣只剩在那一列上
                    old_resource = resource_repo.get_resource_by_vmid(
                        session=session, vmid=stale_vmid
                    )
                    if (
                        old_resource is not None
                        and getattr(old_resource, "user_id", None)
                        and old_resource.user_id != request.user_id
                    ):
                        # 機器已轉移給別人：重建與配額檢查都要算現任擁有者
                        request.user_id = old_resource.user_id
                        session.add(request)
                    try:
                        password_restored = _restore_password_for_stale_recovery(
                            request, old_resource
                        )
                    except Exception:
                        session.rollback()
                        logger.exception(
                            "Cannot decide whether the stale password of "
                            "request %s (VMID %s) is recoverable; retrying "
                            "next round",
                            request.id, stale_vmid,
                        )
                        continue
                    if not password_restored:
                        # 機器已不在 PVE 上，reset_password 寫不進已消失的
                        # cipassword；重試只會回到同一條復原路徑。只能請使用者
                        # 刪掉這筆申請重新申請，不要叫他重設密碼。
                        session.rollback()
                        _mark_request_runtime_error(
                            session=session,
                            request_id=request.id,
                            message=t(
                                "vm_request.stale_windows_password_unrecoverable",
                                vmid=stale_vmid,
                            ),
                        )
                        continue
                    # 機器已確認不在 PVE 上：先清反向代理與 NAT 規則，
                    # 再放掉舊 IP、刪 Resource 列。規則清不完就等下一輪
                    # 重試，別讓 Gateway／Cloudflare 殘留指向已釋放的 IP，
                    # 也別在 zone／record id 還查得到時就把列刪掉。
                    try:
                        _cleanup_stale_network_rules(session=session, vmid=stale_vmid)
                    except Exception:
                        session.rollback()
                        logger.exception(
                            "Failed to clean up network rules of stale VMID %s "
                            "for request %s; retrying next round",
                            stale_vmid, request.id,
                        )
                        continue
                    # 有預留鍵的還原成預留（快速練習用固定鍵重建時不會撞），
                    # 一般分配改成 released，等防火牆規則清完再重新配發
                    try:
                        ip_management_service.release_ip(
                            session, stale_vmid, restore_reservation=True
                        )
                    except Exception:
                        session.rollback()
                        logger.exception(
                            "Failed to release the IP of stale VMID %s for "
                            "request %s; retrying next round",
                            stale_vmid, request.id,
                        )
                        continue
                    vm_request_repo.clear_vm_request_provisioning(
                        session=session,
                        db_request=request,
                        commit=False,
                    )
                    request.status = VMRequestStatus.approved
                    session.add(request)
                    session.commit()
                    # 清掉 vmid 後入列重建：tick 不同步 clone，併發上限與
                    # job id 去重都由 worker 端把關
                    try:
                        provision_pool.submit_provision(
                            session,
                            request_id=request.id,
                            user_id=request.user_id,
                        )
                    except Exception:
                        session.rollback()
                        logger.exception(
                            "Failed to enqueue recovery for request %s "
                            "(stale VMID %s); retrying next round",
                            request.id, stale_vmid,
                        )
                        continue
                    logger.warning(
                        "Queued recovery for request %s from stale VMID %s",
                        request.id, stale_vmid,
                    )
                except Exception as exc:
                    session.rollback()
                    _mark_request_runtime_error(
                        session=session,
                        request_id=request.id,
                        message=str(exc),
                    )
                    logger.exception(
                        "Failed to recover request %s from stale VMID %s",
                        request.id, stale_vmid,
                    )
            except ConflictError as exc:
                # 租約被其他操作持有（例如使用者剛按了開機）只是暫時狀態：
                # 維持原狀態等下一輪再試，不標 failed——failed 代表已消耗，
                # 之後的開機與時段結束關機都不再管這台
                session.rollback()
                logger.info(
                    "Skipping request %s (VMID %s) for this round: operation "
                    "lease held: %s",
                    request.id, request.vmid, exc,
                )
            except Exception as exc:
                session.rollback()
                _mark_request_runtime_error(
                    session=session,
                    request_id=request.id,
                    message=str(exc),
                )
                logger.exception(
                    "Failed to reconcile approved request %s with VMID %s",
                    request.id,
                    request.vmid,
                )

    return started_count


def process_due_request_stops() -> int:
    global _due_stop_next_vmid
    stopped_count = 0
    now = _utc_now()

    with Session(engine) as session:
        due_requests = list(
            session.exec(
                select(VMRequest).where(
                    VMRequest.status == VMRequestStatus.approved,
                    # failed = 已消耗（使用者刪機／轉範本）或機器異常，排程器
                    # 不再接管。不排除的話，刪機後這裡會把 vmid 清掉，申請單
                    # 在前端就變回「建立中／開通失敗」的 placeholder。
                    VMRequest.provisioning_status != VMProvisioningStatus.failed,
                    VMRequest.vmid.is_not(None),
                    VMRequest.end_at.is_not(None),
                    VMRequest.end_at <= now,
                )
            ).all()
        )

        # 上一輪因每輪總時間上限留下來的申請單先處理，避免前面的每輪
        # 都先耗光時間、後面的永遠輪不到。全部處理完就清掉這個記號。
        if _due_stop_next_vmid is not None:
            for index, request in enumerate(due_requests):
                if request.vmid == _due_stop_next_vmid:
                    due_requests = due_requests[index:] + due_requests[:index]
                    break
        round_deadline = time.monotonic() + _DUE_STOP_ROUND_BUDGET_SECONDS
        budget_exceeded = False
        for request in due_requests:
            if time.monotonic() >= round_deadline:
                # 留給下一輪，並記下第一台沒處理到的機器，下輪從它開始
                _due_stop_next_vmid = request.vmid
                budget_exceeded = True
                logger.info(
                    "Auto-shutdown: round budget of %ss used; deferring "
                    "VMID %s and the remaining due requests to the next round",
                    _DUE_STOP_ROUND_BUDGET_SECONDS,
                    request.vmid,
                )
                break
            request_id = request.id
            vmid: int | None = None
            try:
                # 逐台處理之間（每台都等 PVE 任務）管理員可能已核准延期、
                # 或申請單已被消耗：重讀現值再確認仍到期，否則略過這台，
                # 下一輪若仍到期會用新值重新處理。先前某台的 set_auto_stop
                # 會 commit 讓物件過期，必須重讀而不是沿用清單裡的舊值。
                session.refresh(request)
                if (
                    request.status != VMRequestStatus.approved
                    or request.provisioning_status == VMProvisioningStatus.failed
                    or request.vmid is None
                    or request.end_at is None
                    or normalize_datetime(request.end_at) > _utc_now()
                ):
                    continue
                vmid = request.vmid
                # 未結案的挖礦事件（detected／suspended）：機器可能被暫停，
                # PVE 仍回報 running；送 shutdown 沒反應、之後升級成強制斷電
                # 會毀掉待審的記憶體狀態。與 process_auto_stops 一致略過，
                # 事件結案後下一輪自然恢復。
                if mining_repo.has_open_incident(session=session, vmid=vmid):
                    logger.info(
                        "Auto-shutdown: vmid=%s has an open mining incident; skipping",
                        vmid,
                    )
                    continue
                resource_type = scheduling_policy.resource_type_for_request(request)

                # 嚴格查詢：確認不了機器不在時丟 ProxmoxConnectionUnavailableError，
                # 走下方略過的分支，不會把申請單誤標 failed
                resource = scheduling_support.find_resource_strict(vmid)
                node = str(resource["node"])
                # 過了時段的單會一直留在這個清單直到機器刪除；叢集清單已顯示
                # 關機的就不再逐台問 status/current（清單稍舊頂多晚一輪關機）
                if str(resource.get("status") or "").lower() in {"stopped", "paused"}:
                    continue
                status = proxmox_service.get_status(node, vmid, resource_type)
                current_status = str(status.get("status") or "").lower()
                if current_status in {"stopped", "paused"}:
                    continue

                # Persist the deadline before contacting PVE. The auto-stop
                # worker then retries and force-stops a guest that ignores (or
                # rejects) this first graceful shutdown attempt.
                deadline = normalize_datetime(request.end_at)
                db_resource = resource_repo.get_resource_by_vmid(
                    session=session, vmid=vmid
                )
                existing_stop = (
                    normalize_datetime(db_resource.auto_stop_at)
                    if db_resource is not None
                    else None
                )
                if db_resource is not None and deadline is not None and (
                    existing_stop is None or existing_stop > deadline
                ):
                    resource_repo.set_auto_stop(
                        session=session,
                        vmid=vmid,
                        auto_stop_at=deadline,
                        auto_stop_reason="window_grace",
                    )
                with operation_lease_service.lease(
                    session,
                    vmid,
                    "coordinator_shutdown",
                    ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
                ):
                    operation_lease_service.ensure_current_owner(session, vmid)
                    try:
                        with proxmox_service.task_wait_ceiling(
                            _DUE_STOP_TASK_WAIT_SECONDS
                        ):
                            proxmox_service.control(
                                node, vmid, resource_type, "shutdown"
                            )
                    except TimeoutError:
                        # 關機已送出、任務在 PVE 端照跑：只等不及任務結束，
                        # 不是送不出去。auto_stop_at 已先寫好，之後的 tick
                        # 會追蹤並升級成強制斷電
                        logger.warning(
                            "Auto-shutdown for request %s (VMID %s) still "
                            "running after %ss; shutdown already sent",
                            request_id,
                            vmid,
                            _DUE_STOP_TASK_WAIT_SECONDS,
                        )
                    except PveTaskFailedError as exc:
                        # 關機任務以失敗結束代表 guest 還沒在 PVE 自己的
                        # 逾時內關完，關機已送出：同樣留給之後的 tick 追蹤。
                        # 任務可能因機器被鎖定等原因立刻失敗，例外內容要記下來，
                        # 否則日誌看不出實際原因。
                        logger.warning(
                            "Auto-shutdown task for request %s (VMID %s) "
                            "ended before the guest finished; shutdown "
                            "already sent: %s",
                            request_id,
                            vmid,
                            exc,
                        )
                audit_service.log_action(
                    session=session,
                    user_id=None,
                    vmid=vmid,
                    action="resource_shutdown",
                    details=(
                        "Scheduled auto-shutdown for approved "
                        f"{request.resource_type} request {request_id}"
                    ),
                    commit=False,
                )
                # 每台送出後就 commit 這筆稽核紀錄，不要等整輪結束：
                # 後面某台出錯也不會讓前面已關機的紀錄遺失
                session.commit()
                stopped_count += 1
                logger.info(
                    "Auto-shutdown triggered for approved request %s on node %s with VMID %s",
                    request_id,
                    node,
                    vmid,
                )
            except ConflictError as exc:
                # 租約被其他操作持有只是暫時狀態：等下一輪再試，不標 failed
                session.rollback()
                logger.info(
                    "Skipping scheduled shutdown of request %s (VMID %s) for "
                    "this round: operation lease held: %s",
                    request_id, vmid, exc,
                )
            except scheduling_support.ProxmoxConnectionUnavailableError as exc:
                # 停用連線維護時每輪都會走到這裡，不是錯誤；恢復後再關機
                session.rollback()
                logger.warning(
                    "Skipping scheduled shutdown of request %s (VMID %s) for "
                    "this round: %s",
                    request_id, vmid, exc,
                )
            except NotFoundError:
                # 機器已不在 Proxmox（例如在 PVE 端被直接刪掉）。保留 vmid 供
                # 稽核，標 failed 讓下個 tick 不再撈到；不要清 vmid——approved
                # 且 vmid 為空在前端會被當成「建立中」placeholder。
                session.rollback()
                logger.warning(
                    "Scheduled shutdown skipped: resource %s not found for "
                    "request %s; marking request failed",
                    vmid,
                    request_id,
                )
                request.provisioning_status = VMProvisioningStatus.failed
                request.provisioning_error = (
                    f"Resource {vmid} no longer exists on Proxmox; "
                    "scheduled shutdown skipped"
                )
                session.add(request)
                try:
                    session.commit()
                except Exception:
                    session.rollback()
                    logger.exception(
                        "Failed to mark request %s failed after its resource "
                        "disappeared (VMID %s)",
                        request_id,
                        vmid,
                    )
            except Exception:
                # 資料庫 flush／commit 失敗會讓 session 停在需要 rollback 的
                # 狀態：不 rollback 後面每一台都會跟著失敗。日誌用進迴圈前
                # 記下的 request_id，不讀 request 屬性（物件可能已過期，
                # 再讀一次會拋出同一個錯誤、跳出整個函式）
                session.rollback()
                logger.exception(
                    "Failed to auto-shutdown approved request %s with VMID %s",
                    request_id,
                    vmid,
                )

    if not budget_exceeded:
        _due_stop_next_vmid = None
    return stopped_count


async def run_scheduler(stop_event: asyncio.Event) -> None:
    from app.services.monitoring.heartbeat_service import HeartbeatObserver
    from app.services.scheduling.leader import (
        scheduler_leader_lock,
    )

    logger.info("VM request scheduler is running")
    await run_polling_scheduler(
        stop_event=stop_event,
        interval_seconds=SCHEDULER_POLL_SECONDS,
        leader_gate=scheduler_leader_lock,
        observer=HeartbeatObserver("scheduler", interval_seconds=SCHEDULER_POLL_SECONDS),
        tasks=[
            ScheduledTask(name="process_due_request_starts", handler=process_due_request_starts),
            ScheduledTask(name="process_due_request_stops", handler=process_due_request_stops),
            ScheduledTask(
                name="process_expired_requests",
                handler=process_expired_requests_task,
            ),
            ScheduledTask(
                name="process_expired_unprovisioned_requests",
                handler=process_expired_unprovisioned_requests_task,
            ),
            ScheduledTask(name="process_pending_deletions", handler=process_pending_deletions_task),
            ScheduledTask(
                name="process_pending_backup_purges",
                handler=process_pending_backup_purges_task,
            ),
            ScheduledTask(
                name="process_orphan_ip_allocations",
                handler=process_orphan_ip_allocations_task,
            ),
            ScheduledTask(
                name="enforce_removed_uplinks",
                handler=enforce_removed_uplinks_task,
            ),
            ScheduledTask(
                name="purge_expired_recycle_bin",
                handler=purge_expired_recycle_bin_task,
            ),
            ScheduledTask(
                name="keep_trashed_machines_stopped",
                handler=keep_trashed_machines_stopped_task,
            ),
            ScheduledTask(
                name="reap_stale_script_runs", handler=reap_stale_script_runs_task
            ),
            ScheduledTask(
                name="reap_stale_task_records", handler=reap_stale_task_records_task
            ),


            ScheduledTask(
                name="process_recurrence_windows",
                handler=recurrence_scheduler.process_recurrence_windows,
            ),
            ScheduledTask(
                name="process_scheduled_boot",
                handler=recurrence_scheduler.process_scheduled_boot,
            ),
            ScheduledTask(
                name="process_auto_stops",
                handler=recurrence_scheduler.process_auto_stops,
            ),
            ScheduledTask(
                name="process_quick_practice_lifecycle",
                handler=process_quick_practice_lifecycle_task,
            ),
            ScheduledTask(
                name="process_resource_alerts",
                handler=process_resource_alerts_task,
            ),
            ScheduledTask(
                name="process_ttl_lifecycle",
                handler=process_ttl_lifecycle_task,
            ),
            ScheduledTask(
                name="process_idle_detection",
                handler=process_idle_detection_task,
            ),
            ScheduledTask(
                name="process_mining_detection",
                handler=process_mining_detection_task,
            ),
            ScheduledTask(
                name="process_snapshot_cleanup",
                handler=process_snapshot_cleanup_task,
            ),
            ScheduledTask(
                name="reap_stale_batch_jobs",
                handler=reap_stale_batch_jobs_task,
            ),
            ScheduledTask(
                name="requeue_stalled_batch_jobs",
                handler=requeue_stalled_batch_jobs_task,
            ),
            ScheduledTask(
                name="process_system_health_alerts",
                handler=process_system_health_alerts_task,
            ),
        ],
    )
    logger.info("VM request scheduler stopped")


def reap_stale_batch_jobs_task() -> int:
    """Scheduler tick：批次佈建跑在 daemon thread，重啟後會永遠停在 running；
    超過 STALE_BATCH_JOB_HOURS 沒進度的工作標 failed 讓老師能重試；補加學生的
    工作只等 STALE_TASK_MINUTES，老師上課中才來得及重試。"""
    from app.services.vm import (
        batch_provision_service,
    )

    return batch_provision_service.reap_stale_batch_jobs()


def requeue_stalled_batch_jobs_task() -> int:
    """Scheduler tick：已核准卻一直沒有 worker 接手的批次建機重新入列。"""
    from app.services.vm import (
        batch_provision_service,
    )

    return batch_provision_service.requeue_stalled_approved_jobs()


def process_expired_requests_task() -> int:
    """Scheduler tick：已過使用時段仍未審核的申請自動過期。"""
    from app.services.vm import (
        vm_request_expiry_service,
    )

    return vm_request_expiry_service.process_expired_requests()


def process_expired_unprovisioned_requests_task() -> int:
    """Scheduler tick：時段已結束卻沒開出機器的已核准申請自動過期，釋放配額。"""
    from app.services.vm import (
        vm_request_expiry_service,
    )

    return vm_request_expiry_service.process_expired_unprovisioned_requests()


def process_quick_practice_lifecycle_task() -> int:
    """Finalize multi-machine topology and reclaim expired practice groups."""
    from app.services import quick_practice

    return quick_practice.process_lifecycle()


def process_resource_alerts_task() -> int:
    """Scheduler tick：資源閾值警告評估（間隔由 GovernanceConfig 控制）。"""
    from app.services.monitoring import (
        alert_service,
    )

    return alert_service.process_resource_alerts()


def process_system_health_alerts_task() -> int:
    """Scheduler tick：平台健康告警（任務連續失敗、迴圈停擺、worker／Redis／PVE 斷線）。"""
    from app.services.monitoring import (
        system_health_service,
    )

    return system_health_service.process_system_health_alerts()


def process_ttl_lifecycle_task() -> int:
    """Scheduler tick：TTL 漸進回收（通知 → 關機 → 寬限期 → 刪除佇列）。"""
    from app.services.governance import (
        lifecycle_service,
    )

    return lifecycle_service.process_ttl_lifecycle()


def process_idle_detection_task() -> int:
    """Scheduler tick：閒置偵測（CPU 長期低於閾值 → 通知 → 自動關機）。"""
    from app.services.governance import (
        lifecycle_service,
    )

    return lifecycle_service.process_idle_detection()


def process_mining_detection_task() -> int:
    """Scheduler tick：挖礦偵測（CPU 長期滿載 → 存證 → 暫停 → 通知）。"""
    from app.services.security import (
        mining_service,
    )

    return mining_service.process_mining_detection()


def process_snapshot_cleanup_task() -> int:
    """Scheduler tick：快照自動清理（超過保留天數的一般快照）。"""
    from app.services.governance import (
        snapshot_cleanup_service,
    )

    return snapshot_cleanup_service.process_snapshot_cleanup()


def reap_stale_task_records_task() -> int:
    """Scheduler tick：把 worker 被硬殺後永遠停在 running／queued 的 TaskRecord 收成 failed。"""
    from app.repositories import task_record as task_record_repo

    try:
        with Session(engine) as session:
            return task_record_repo.reap_stale_task_records(session=session)
    except Exception:
        logger.exception("reap_stale_task_records_task failed")
        return 0


def reap_stale_script_runs_task() -> int:
    """Scheduler tick：把被硬殺的 Teacher Judge script run 從 running 收成 failed。"""
    from app.ai.teacher_judge import (
        script_executor_service,
    )

    try:
        with Session(engine) as session:
            return script_executor_service.reap_stale_script_runs(session)
    except Exception:
        logger.exception("reap_stale_script_runs_task failed")
        return 0


def enforce_removed_uplinks_task() -> int:
    """Scheduler tick：上網線已刪掉、卻還連得到外網的機器改成擋下。"""
    from app.services.network import removed_uplink

    return removed_uplink.enforce_removed_uplinks()


def purge_expired_recycle_bin_task() -> int:
    """Scheduler tick：資源回收桶裡保留期滿（30 天）的項目永久刪除。"""
    from app.services.recycle_bin import service as recycle_bin_service

    try:
        return recycle_bin_service.purge_expired_task()
    except Exception:
        logger.exception("purge_expired_recycle_bin_task failed")
        return 0


def keep_trashed_machines_stopped_task() -> int:
    """Scheduler tick：資源回收桶裡的機器若還在跑就停掉。"""
    from app.services.resource import machine_trash

    try:
        machine_trash.keep_trashed_machines_stopped()
    except Exception:
        logger.exception("keep_trashed_machines_stopped_task failed")
    return 0


# 沒有殘留的租約時，結清只是兩個查詢；有的話每筆要問 PVE 幾次，連不上時最多佔住這
# 一輪約 15 秒再加一次連線逾時。殘留的本來就要等 10 分鐘以上才結得清，不必每分鐘問
_LEASE_SETTLE_INTERVAL_SECONDS = 300.0
_next_lease_settle_at = 0.0


def _settle_abandoned_leases_when_due() -> None:
    """每隔幾分鐘結清沒人接手的操作租約（刪掉半成品機器、放回 IP 與 VMID）。"""
    global _next_lease_settle_at
    now = time.monotonic()
    if now < _next_lease_settle_at:
        return
    _next_lease_settle_at = now + _LEASE_SETTLE_INTERVAL_SECONDS
    try:
        with Session(engine) as session:
            operation_lease_service.settle_abandoned_leases(session)
    except Exception:
        logger.exception("Failed to settle abandoned operation leases")


def process_pending_backup_purges_task() -> int:
    """Scheduler tick：補清機器刪除時沒清掉的備份（儲存空間當時離線等）。"""
    from app.services.resource import backup_service

    try:
        with Session(engine) as session:
            return backup_service.process_pending_backup_purges(session)
    except Exception:
        logger.exception("process_pending_backup_purges_task failed")
        return 0


def process_pending_deletions_task() -> int:
    """Scheduler tick：處理一筆 pending DeletionRequest（每 tick 最多一筆，避免長阻塞）。

    順便結清建機失敗留下的半成品：同樣是把沒人要的機器從 PVE 刪掉。
    """
    from app.services.resource import (
        deletion_service,
    )

    try:
        with Session(engine) as session:
            deletion_service.process_pending_deletions(session)
    except Exception:
        logger.exception("process_pending_deletions_task failed")
    _settle_abandoned_leases_when_due()
    return 0


# 規劃 commit 後、租約建立前被終止的建機只留下 IP 配發列（沒有租約列，
# 租約對帳看不到），接手時會再配新的 VMID 與 IP，舊配發就永遠洩漏。配發超過
# 租約 TTL 還沒有資源列、申請單與 PVE 機器，就確定是孤兒。寬限取租約 TTL：
# 還在建中的機器不可能比這久。
_ORPHAN_IP_GRACE_SECONDS = operation_lease_service.GPU_APPLY_TTL_SECONDS
_ORPHAN_IP_BATCH_SIZE = 20

# 上一輪因 PVE 查詢上限被留下的最後一筆已查過配發的排序鍵
# （allocated_at, id）；下一輪從它之後開始，全部掃完為 None。已有資源列、
# 申請單或租約而跳過的列不算進上限；查過 PVE 的列（包含機器還在的）
# 都算，靠游標輪替讓後面的列輪得到。
_orphan_ip_cursor: tuple[datetime, uuid.UUID] | None = None


def _orphan_ip_sort_key(row: IpAllocation) -> tuple[datetime, uuid.UUID]:
    return (row.allocated_at, row.id)


def _release_orphan_ip_allocations(session: Session) -> int:
    global _orphan_ip_cursor
    cutoff = _utc_now() - timedelta(seconds=_ORPHAN_IP_GRACE_SECONDS)
    rows = sorted(
        session.exec(
            select(IpAllocation).where(
                IpAllocation.purpose.in_(["vm", "lxc"]),
                IpAllocation.vmid.is_not(None),
                IpAllocation.resource_vmid.is_(None),
                IpAllocation.reservation_key.is_(None),
                IpAllocation.allocated_at <= cutoff,
            )
        ).all(),
        key=_orphan_ip_sort_key,
    )
    if _orphan_ip_cursor is not None:
        for index, row in enumerate(rows):
            if _orphan_ip_sort_key(row) > _orphan_ip_cursor:
                rows = rows[index:] + rows[:index]
                break
        # 沒有比指標更新的列（已掃過全部）時維持原順序，從頭開始
    released = 0
    pve_checked = 0
    last_checked_key: tuple[datetime, uuid.UUID] | None = None
    stopped_by_cap = False
    for row in rows:
        vmid = int(row.vmid)
        if resource_repo.get_resource_by_vmid(session=session, vmid=vmid):
            continue
        if (
            session.exec(select(VMRequest).where(VMRequest.vmid == vmid)).first()
            is not None
        ):
            continue
        if operation_lease_service.blocks_vmid(session, vmid):
            continue
        if pve_checked >= _ORPHAN_IP_BATCH_SIZE:
            stopped_by_cap = True
            break
        pve_checked += 1
        last_checked_key = _orphan_ip_sort_key(row)
        try:
            scheduling_support.find_resource_strict(vmid)
        except NotFoundError:
            pass  # PVE 上確定沒有這台，放掉 IP
        except Exception:
            continue  # 連線不可用或查詢失敗：下一輪再看
        else:
            continue  # PVE 上還有機器，可能還沒寫回 Phase 3
        try:
            ip_management_service.release_ip(session, vmid)
            session.commit()
        except Exception:
            session.rollback()
            logger.exception(
                "Failed to release orphan IP allocation of VMID %s", vmid
            )
            continue
        released += 1
        logger.info("Released orphan IP allocation of VMID %s", vmid)
    if stopped_by_cap and last_checked_key is not None:
        _orphan_ip_cursor = last_checked_key
    else:
        _orphan_ip_cursor = None
    return released


def process_orphan_ip_allocations_task() -> int:
    """Scheduler tick：放掉規劃 commit 後中斷、沒有租約留下的孤兒 IP 配發。"""
    with Session(engine) as session:
        return _release_orphan_ip_allocations(session)
