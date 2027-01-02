import logging
import re
import time
import uuid
from collections.abc import Callable, Iterable
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import sqlalchemy as sa
from sqlmodel import Session, col, select

from app.core.i18n import t
from app.core.security import decrypt_value, encrypt_value
from app.domain import username_policy
from app.domain.placement import advisor as placement_advisor
from app.domain.placement.window import occupancy_window, open_ended_window_end
from app.exceptions import (
    BadRequestError,
    NotFoundError,
    ProxmoxError,
    UsernamePolicyError,
)
from app.infrastructure.proxmox import (
    get_connection_id_for_node,
    get_proxmox_settings_for_node,
)
from app.infrastructure.ssh.client import generate_ed25519_keypair
from app.models import VMProvisioningStatus, VMRequest
from app.repositories import resource as resource_repo
from app.repositories import vm_request as vm_request_repo
from app.schemas import (
    LXCCreateRequest,
    LXCCreateResponse,
    TemplateSchema,
    VMCreateRequest,
    VMCreateResponse,
    VMTemplateSchema,
)
from app.schemas.gpu import mdev_status_of
from app.services.network import firewall_service, ip_management_service, nic_config
from app.services.os_identity_service import (
    initial_guest_os as initial_guest_os_identity,
)
from app.services.proxmox import (
    gpu_assignment_service,
    gpu_service,
    proxmox_service,
)
from app.services.resource import (
    guest_ssh_login,
    lease_reconcile_service,
    operation_lease_service,
)
from app.services.template import password_policy
from app.services.user import audit_service
from app.services.vm import placement_support, vm_request_placement_service
from app.utils.hostname import to_punycode_hostname
from app.utils.login_password import hash_login_password, windows_password_issues

logger = logging.getLogger(__name__)



def _utc_now() -> datetime:
    return datetime.now(UTC)


def should_start_now(db_request) -> bool:
    if not getattr(db_request, "start_at", None):
        return True

    start_at = db_request.start_at
    end_at = getattr(db_request, "end_at", None)
    if start_at.tzinfo is None:
        start_at = start_at.replace(tzinfo=UTC)
    if end_at and end_at.tzinfo is None:
        end_at = end_at.replace(tzinfo=UTC)
    if end_at and end_at <= _utc_now():
        return False
    return start_at <= _utc_now()


def _ensure_resource_stopped(
    node: str,
    vmid: int,
    resource_type: str,
    *,
    timeout_seconds: float = 30.0,
) -> None:
    """Stop a resource and wait until Proxmox reports it as stopped."""
    try:
        status = proxmox_service.get_status(node, vmid, resource_type)
    except Exception:
        logger.warning("Failed to fetch %s %s status before stop", resource_type, vmid)
        return

    if status.get("status") != "running":
        return

    with _cleanup_lease(None, vmid):
        proxmox_service.control(node, vmid, resource_type, "stop")
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        time.sleep(1)
        try:
            status = proxmox_service.get_status(node, vmid, resource_type)
        except Exception:
            logger.debug(
                "Waiting for %s %s stop: status check failed",
                resource_type,
                vmid,
            )
            continue
        if status.get("status") == "stopped":
            return

    logger.warning(
        "%s %s still appears running after stop timeout", resource_type, vmid
    )
    raise ProxmoxError(f"{resource_type} {vmid} is still running after stop timeout")


def balloon_update_for_memory(node: str, vmid: int, memory: int | None) -> dict[str, int]:
    """克隆機沿用範本的 balloon：新 memory 比現況 balloon 小時，一併降到新 memory。

    PVE 拒絕 balloon 大於 memory 的整筆設定，所以要和 memory 放在同一筆
    ``update_config`` 裡。現況讀不到 balloon、或值不是數字時不寫這個鍵。
    """
    if not memory:
        return {}
    try:
        balloon = int(proxmox_service.get_config(node, vmid, "qemu").get("balloon"))
    except (TypeError, ValueError, AttributeError):
        return {}
    if balloon > memory:
        return {"balloon": memory}
    return {}


@contextmanager
def _cleanup_lease(session: Session | None, vmid: int):
    """Run cleanup under a lease, reusing the current owner when present."""
    if session is not None:
        if operation_lease_service.current_owner() is not None:
            operation_lease_service.ensure_current_owner(session, vmid)
            yield
        else:
            with operation_lease_service.lease(
                session,
                vmid,
                "cleanup_failed_resource",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            ):
                yield
        return

    with operation_lease_service.current_lease_session() as current_session:
        if current_session is not None:
            operation_lease_service.ensure_current_owner(current_session, vmid)
            yield
            return

    # Standalone background callers do not inherit a request session.  Use a
    # short independent session rather than performing an unleased PVE write.
    from app.core.db import engine

    with Session(engine) as cleanup_session:
        with operation_lease_service.lease(
            cleanup_session,
            vmid,
            "cleanup_failed_resource",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            yield


def cleanup_failed_resource(
    node: str,
    vmid: int,
    resource_type: str,
    *,
    session: Session | None = None,
    name: str | None = None,
) -> bool:
    """Best-effort cleanup for a partially provisioned resource.

    回傳機器是否已經刪掉。刪不掉不拋例外，而是留下紀錄，之後由租約對帳再刪。
    知道機器名稱就要給 ``name``：沒給時得向 PVE 查，連不上 PVE 就留不下紀錄。
    """
    try:
        with _cleanup_lease(session, vmid):
            try:
                _ensure_resource_stopped(
                    node,
                    vmid,
                    resource_type,
                    timeout_seconds=45.0,
                )
            except Exception:
                logger.warning(
                    "Failed to stop %s %s during cleanup", resource_type, vmid
                )

            delete_params = {"purge": 1}
            if resource_type == "qemu":
                delete_params["destroy-unreferenced-disks"] = 1
            try:
                with _cleanup_lease(session, vmid):
                    proxmox_service.delete_resource(
                        node, vmid, resource_type, **delete_params
                    )
            except Exception:
                logger.exception(
                    "Failed to clean up partially provisioned %s %s",
                    resource_type,
                    vmid,
                )
                # 要在租約結束前登記；租約可能是這個函式自己開的
                _hand_over_for_removal(node, vmid, resource_type, name=name)
                return False
            logger.info("Cleaned up partially provisioned %s %s", resource_type, vmid)
            if resource_type == "qemu":
                # 這台可能剛掛上顯卡就失敗：刪掉之後用量快取還留著它的 hostpci，
                # 下一台的名額檢查會看到一張已經不存在的卡
                gpu_service.invalidate_caches()
            return True
    except Exception:
        # 拿不到租約，或呼叫端的租約裡還有結果不明的任務
        logger.exception(
            "Failed to clean up partially provisioned %s %s", resource_type, vmid
        )
        _hand_over_for_removal(node, vmid, resource_type, name=name)
        return False


def _hand_over_for_removal(
    node: str, vmid: int, resource_type: str, *, name: str | None = None
) -> None:
    """現在刪不掉的半成品機器：登記在它的租約上，等 PVE 做完再由對帳刪掉。

    ``name`` 沒給就讀機器現在的名稱；對帳靠它確認要刪的是同一台。
    """
    if operation_lease_service.current_lease_vmid() != vmid:
        # 沒有租約就沒有地方登記；呼叫端已經把失敗記成 ERROR
        return
    try:
        if name is None:
            config = proxmox_service.get_config(node, vmid, resource_type)
            name = str(config["hostname" if resource_type == "lxc" else "name"])
        operation_lease_service.abandon_created_guest(
            node, resource_type=resource_type, name=name
        )
    except Exception:
        logger.exception(
            "Failed to record leftover %s %s on %s for later removal",
            resource_type,
            vmid,
            node,
        )


def cleanup_provisioned_resource(
    vmid: int, *, session: Session | None = None
) -> None:
    """Find and delete a resource created during a failed approval workflow."""
    resource = proxmox_service.find_resource(vmid)
    if session is not None:
        with _cleanup_lease(session, vmid):
            cleanup_failed_resource(resource["node"], vmid, resource["type"])
    else:
        cleanup_failed_resource(resource["node"], vmid, resource["type"])


def discard_failed_attempt(vmid: int) -> None:
    """複製失敗、要用同一個 VMID 再複製一次之前，清掉上一次可能留下的殘骸。

    清不掉也不擋重試。安全性不靠這一步：殘骸還在的話 PVE 會以 VMID 重複拒絕；刪除
    的結果不明時，租約不讓同一個 VMID 再建一次；上一次的建立紀錄留在租約上，這次
    建機最後仍然失敗、又確認不了 PVE 上沒有機器時，由對帳接手。
    """
    try:
        cleanup_provisioned_resource(vmid)
    except NotFoundError:
        logger.debug("No leftover of VMID %s before the retry", vmid)
    except Exception:
        logger.exception("Failed to clean up leftover VMID %s before the retry", vmid)


def _rollback_created_resource(
    node: str, vmid: int, resource_type: str, *, session: Session | None = None
) -> bool:
    """建機中途失敗：先盡力清掉這個 VMID 的防火牆規則，再刪除半成品機器。

    回傳機器是否已經刪掉。
    """
    with _cleanup_lease(session, vmid):
        try:
            rules = firewall_service.get_vm_firewall_rules(node, vmid, resource_type)
            for rule in sorted(rules, key=lambda r: r.get("pos", 0), reverse=True):
                pos = rule.get("pos")
                if pos is None:
                    continue
                try:
                    firewall_service.delete_rule_by_pos(
                        node, vmid, resource_type, int(pos)
                    )
                except Exception as fw_err:
                    logger.debug(
                        "Rollback of %s %s: firewall rule pos=%s cleanup failed: %s",
                        resource_type,
                        vmid,
                        pos,
                        fw_err,
                    )
        except Exception as fw_err:
            logger.debug(
                "Rollback of %s %s: firewall rule listing failed: %s",
                resource_type,
                vmid,
                fw_err,
            )
        return cleanup_failed_resource(node, vmid, resource_type)


def undo_failed_creation(
    node: str, vmid: int, resource_type: str, *, name: str, created: bool
) -> bool:
    """建機失敗後收掉機器；回傳這個 VMID 是不是已經沒有機器、IP 可以放掉了。

    必須在這台機器的租約裡呼叫。等待逾時或跟 PVE 斷線時，任務可能還在跑，這時
    不能動那台機器，也不能當成「沒建出來」就把 IP 放掉：租約會留著，等 PVE 做完
    再由對帳刪掉機器並釋放 IP（``lease_reconcile_service``）。

    回 True 之後呼叫端仍要確定 IP 是這次建機提交的，才可以放。
    """
    removed = True
    if created and not operation_lease_service.has_unresolved_tasks():
        try:
            removed = _rollback_created_resource(node, vmid, resource_type) is not False
        except Exception:
            # 例如租約已經不在手上；不能讓收尾的錯誤蓋掉建機失敗的原因
            logger.exception("Failed to roll back %s %s", resource_type, vmid)
            removed = False
    if removed and not operation_lease_service.has_unresolved_tasks():
        try:
            left_nothing = _creation_left_nothing(
                node, vmid, resource_type, name=name
            )
        except Exception:
            # 確認不了 PVE 上有沒有機器時當成還有；不能讓收尾的錯誤蓋掉建機失敗的原因
            logger.exception("Failed to confirm %s %s is gone", resource_type, vmid)
            left_nothing = False
        if left_nothing:
            return True
    if created:
        # 還沒建出來的（created 為 False）不必登記，建立任務自己的圍欄就是紀錄
        _hand_over_for_removal(node, vmid, resource_type, name=name)
    return False


# 既有呼叫端與測試用的名稱
_undo_failed_creation = undo_failed_creation


def _creation_left_nothing(
    node: str, vmid: int, resource_type: str, *, name: str
) -> bool:
    """確定這次建機沒有在 PVE 上留下機器，而且這個 VMID 還是我們的。

    建立任務回報失敗時 PVE 通常會自己收乾淨，但只有問了才知道。問不到就當成還有。
    """
    with operation_lease_service.current_lease_session() as session:
        if session is None:
            # 還沒拿到租約就失敗了：什麼都沒送出
            return True
        try:
            # 停頓太久、租約已經過期時，對帳可能已經把這個 VMID 連同 IP 放掉，
            # 現在用 VMID 找到的 IP 可能是別台的
            operation_lease_service.ensure_current_owner(session, vmid)
            if not operation_lease_service.created_guest_may_exist():
                return True
            if lease_reconcile_service.failed_creation_left_guest(
                session, vmid, node, resource_type=resource_type, name=name
            ):
                return False
        except Exception:
            logger.exception(
                "Cannot tell whether %s %s is gone; keeping its IP until lease "
                "reconciliation has checked",
                resource_type,
                vmid,
            )
            if not operation_lease_service.created_guest_may_exist():
                # 沒有建立紀錄會留在租約上，另外記一筆，IP 才有人放
                leave_ip_to_reconciliation(vmid, node=node)
            return False
    operation_lease_service.confirm_created_guest_absent()
    return True


def leave_ip_to_reconciliation(vmid: int, *, node: str = "") -> None:
    """機器已經不在，IP 卻放不掉：留下紀錄擋住 VMID，由租約對帳再放一次。"""
    try:
        with _cleanup_lease(None, vmid):
            operation_lease_service.leave_ip_to_reconciliation(node)
    except Exception:
        logger.exception("Failed to record the unreleased IP of VMID %s", vmid)


def _release_ip_after_failure(
    bind, vmid: int | None, reservation_key: str | None, *, label: str
) -> None:
    """建機失敗時用獨立 session 釋放已配發的 IP（主 session 已 rollback）。

    只能在確定 PVE 上沒有這台機器之後呼叫。放不掉的留給租約對帳。
    """
    try:
        with Session(bind) as cleanup_session:
            if vmid is not None:
                ip_management_service.release_ip(
                    cleanup_session,
                    vmid,
                    restore_reservation=bool(reservation_key),
                    reservation_key=reservation_key,
                )
            cleanup_session.commit()
    except Exception:
        logger.exception("Failed to release IP for %s %s during cleanup", label, vmid)
        if vmid is not None:
            leave_ip_to_reconciliation(vmid)


def _lxc_net0(net_cfg: dict, ip: str) -> str:
    """LXC 的 net0：固定 IP、閘道並開啟防火牆（子網設了 VLAN 時帶 tag）。"""
    return nic_config.lxc_net0(net_cfg, ip)


def _vm_net_config(net_cfg: dict, ip: str) -> dict[str, str]:
    """VM 的 net0／ipconfig0（cloud-init 固定 IP），有設定 DNS 時一併帶 nameserver。"""
    config = {
        "net0": nic_config.qemu_net0(net_cfg),
        "ipconfig0": f"ip={ip}/{net_cfg['prefix_len']},gw={net_cfg['gateway']}",
    }
    if net_cfg.get("dns_servers"):
        config["nameserver"] = net_cfg["dns_servers"]
    return config


def ensure_ciuser_allowed(username: str | None) -> None:
    """寫進 cloud-init ``ciuser`` 前再驗一次命名政策，違規就在呼叫 PVE 前擋下。

    API schema 已驗過，但 DB 裡政策上線前的舊申請單、內部建構的請求不會再經
    schema；放行的話 VM 開得起來卻無法登入（例如 ``admin`` 撞到既有群組）。
    """
    if not username:
        return
    errors = username_policy.errors_of(username_policy.validate_username(username))
    if errors:
        raise UsernamePolicyError(
            "；".join(v.message for v in errors), [v.code for v in errors]
        )


def _is_windows_ostype(ostype: str | None) -> bool:
    """PVE 的 Windows ostype（wxp/w2k*/wvista/win7~11）皆以 w 開頭，Linux 為 l24/l26。"""
    return bool(ostype and ostype.startswith("w"))


# PVE mdev 型別名稱只會是 nvidia-123 / i915-GVTg_V5_4 這類 token，
# 不含逗號、等號或空白（那些字元在 hostpci 字串裡是選項分隔符）。
# 和顯卡調整共用 gpu_service 的同一條，這裡保留舊名
_MDEV_PROFILE_RE = gpu_service.MDEV_PROFILE_RE


def _gpu_occupancy_window(occupied_until: datetime | None) -> tuple[datetime, datetime]:
    """要掛的卡會佔用的時段：從現在（卡一寫進設定就佔住）到 ``occupied_until``。

    None 是無期限。結束時間已經過了的機器什麼時候收掉不知道，也當成無期限。
    """
    start = _utc_now()
    _start, end = occupancy_window(start, occupied_until)
    if end is None or end <= start:
        end = open_ended_window_end(start)
    return start, end


def _build_gpu_hostpci(
    mapping_id: str,
    mdev_profile: str | None,
    *,
    node: str | None = None,
    vm_request_id: uuid.UUID | None = None,
    occupied_until: datetime | None = None,
) -> str:
    """驗證 GPU 可用額度與 vGPU 規格，回傳 hostpci 設定字串。

    profile 的 creatable 是即時的（NVIDIA 只回報還放得下的規格），
    克隆前這裡是最後一道防線。可用額度要再扣掉已核准、還沒套用的顯卡調整
    預留的名額，克隆才不會把已經答應給顯卡調整的卡拿走。

    vGPU 卡還要扣掉同時段其他已核准、還沒建機的申請。正在替申請單建機時要帶
    ``vm_request_id``：那張申請自己也還沒記下 VMID，不排除就會被算兩次，只剩
    一個名額時永遠建不出來。``occupied_until`` 是那張申請的結束時間。

    vGPU 卡（profiles 非空）未指定規格時，自動配「最小可建規格」——
    不帶 mdev 的裸 VF 對 NVIDIA vGPU 是不可用的，不能落回 raw passthrough。
    """
    # hostpci 是逗號分隔的 key=value 字串：mdev 值若含 ',' 或 '=' 就能夾帶
    # romfile/rombar 等額外選項，必須先做格式白名單，再對照 PVE 回報的規格。
    # mapping id 同理：它會被組進 ``mapping=<id>``，且查詢時當成 URL 路徑片段
    # （'a/../gpu0' 會被正規化成 gpu0 而通過存在性檢查），所以查詢前就要擋。
    if not gpu_service.is_valid_mapping_id(mapping_id):
        raise ProxmoxError(
            t("provisioning.gpu_mapping_id_invalid", mapping_id=mapping_id)
        )
    if mdev_profile and not _MDEV_PROFILE_RE.fullmatch(mdev_profile):
        raise ProxmoxError(
            t("provisioning.gpu_mdev_profile_invalid", profile=mdev_profile)
        )

    # 最後一道防線要看 PVE 現在的用量：範本克隆或別的行程剛掛上的卡，不會讓這個
    # 行程的快取失效
    gpu_service.invalidate_caches()
    try:
        if node is not None:
            # mapping ID 只在單一叢集內唯一；建機必須在實際目標節點所在的
            # 連線上重新讀 mapping 與用量，不能先拿其他叢集的同名 mapping。
            gpu_detail = gpu_service.get_gpu_mapping(mapping_id, node=node)
        else:
            # The service rejects this legacy unscoped form instead of guessing
            # a cluster; older test doubles may still provide a scoped detail.
            gpu_detail = gpu_service.get_gpu_mapping(mapping_id)
        mdev_status = mdev_status_of(gpu_detail)
        is_mdev = mdev_status == "mdev"
        has_status = hasattr(gpu_detail, "mdev_status")
        profile_aware = node is not None and (
            (has_status and mdev_status == "mdev")
            or (not has_status and bool(getattr(gpu_detail, "has_mdev", False)))
        )
        if mdev_status == "unknown":
            raise ProxmoxError(
                t(
                    "provisioning.gpu_verification_failed",
                    mapping_id=mapping_id,
                    error="mdev status is unknown",
                )
            )
        if is_mdev and not gpu_detail.profiles:
            # has_mdev=true但沒有 profile catalog：不可退回 raw mapping=。
            raise ProxmoxError(
                t("provisioning.gpu_memory_full", mapping_id=mapping_id)
            )
        if profile_aware:
            reserved = 0
        elif node is not None:
            reserved = gpu_assignment_service.reserved_total(
                mapping_id,
                node=node,
                connection_id=get_connection_id_for_node(node),
            )
        else:
            reserved = gpu_assignment_service.reserved_total(mapping_id)
        if not profile_aware and gpu_detail.available_count - reserved <= 0:
            # 已用數含顯卡調整的預留，被預留擋下時才看得出原因
            raise ProxmoxError(
                t(
                    "provisioning.gpu_no_available_quota",
                    mapping_id=mapping_id,
                    used=min(
                        gpu_detail.capacity_count, gpu_detail.used_count + reserved
                    ),
                    capacity=gpu_detail.capacity_count,
                )
            )
        if mdev_profile:
            match = next(
                (p for p in gpu_detail.profiles if p.mdev_type == mdev_profile),
                None,
            )
            # 裸直通卡（profiles 為空）不接受任何 mdev 規格；vGPU 卡則必須命中
            if match is None:
                raise ProxmoxError(
                    t(
                        "provisioning.gpu_profile_not_found",
                        mapping_id=mapping_id,
                        profile=mdev_profile,
                    )
                )
            if not match.creatable:
                raise ProxmoxError(
                    t(
                        "provisioning.gpu_profile_not_creatable",
                        profile=match.name or mdev_profile,
                    )
                )
        elif gpu_detail.profiles:
            creatable = [
                p for p in gpu_detail.profiles if p.creatable and p.vram_mb > 0
            ]
            if not creatable:
                raise ProxmoxError(
                    t("provisioning.gpu_memory_full", mapping_id=mapping_id)
                )
            auto = min(creatable, key=lambda p: p.vram_mb)
            logger.info(
                "GPU %s 未指定 vGPU 規格，自動配最小可用規格 %s (%s)",
                mapping_id, auto.name or auto.mdev_type, auto.mdev_type,
            )
            mdev_profile = auto.mdev_type
        if profile_aware:
            assert node is not None
            with Session(gpu_assignment_service.engine) as session:
                remaining = gpu_assignment_service.free_slots_by_node(
                    mapping_id,
                    session=session,
                    node=node,
                    vmid=-1,
                    window=_gpu_occupancy_window(occupied_until),
                    exclude_vm_request_id=vm_request_id,
                    requested=[
                        gpu_assignment_service.GpuSpec(mapping_id, mdev_profile)
                    ],
                    # 上面讀 mapping 時的用量比申請單舊，中間別的行程可能剛掛好一台
                    fresh_usage=True,
                ).get(node, -1)
            if remaining < 0:
                raise ProxmoxError(
                    t(
                        "provisioning.gpu_no_available_quota",
                        mapping_id=mapping_id,
                        used=gpu_detail.used_count,
                        capacity=gpu_detail.capacity_count,
                    )
                )
    except ProxmoxError:
        raise
    except Exception as e:
        logger.error("GPU 可用性檢查失敗 (%s): %s", mapping_id, e)
        raise ProxmoxError(
            t("provisioning.gpu_verification_failed", mapping_id=mapping_id, error=e)
        )

    if mdev_profile:
        return f"mapping={mapping_id},mdev={mdev_profile}"
    return f"mapping={mapping_id}"


# 判斷移到 gpu_assignment_service（顯卡調整也要用），這裡保留舊名
_is_q35_machine = gpu_assignment_service.is_q35_machine


def build_gpu_hostpci_for_vm(
    node: str,
    vmid: int,
    mapping_id: str,
    mdev_profile: str | None,
    *,
    vm_request_id: uuid.UUID | None = None,
    occupied_until: datetime | None = None,
) -> str:
    """要寫進這台 VM 的 GPU hostpci 字串；q35 機型會啟用 PCI-Express。

    ``pcie=1`` 只有 q35 機型能用，其他機型帶了會開不了機，所以依這台機器
    （克隆後沿用範本的機型）實際的 ``machine`` 決定。機型讀不到就讓建機
    失敗，不猜。

    依申請單建的機器要帶 ``vm_request_id`` 與 ``occupied_until``（申請的結束
    時間），見 ``_build_gpu_hostpci``；直接建立或克隆的機器沒有申請單，不帶。
    """
    hostpci = _build_gpu_hostpci(
        mapping_id,
        mdev_profile,
        node=node,
        vm_request_id=vm_request_id,
        occupied_until=occupied_until,
    )
    machine = proxmox_service.get_config(node, vmid, "qemu").get("machine")
    if _is_q35_machine(machine):
        return f"{hostpci},pcie=1"
    logger.warning(
        "VM %s 的機型是 %s（不是 q35），GPU %s 以一般 PCI 掛載，未啟用 PCIe",
        vmid,
        machine or "PVE 預設的 i440fx",
        mapping_id,
    )
    return hostpci


def _gpu_mapping_nodes(
    mapping_id: str | None, *, node: str | None = None
) -> set[str]:
    if not mapping_id:
        return set()

    if node is None:
        # The service rejects this legacy unscoped form instead of guessing a
        # cluster; older test doubles may still provide a scoped detail.
        mapping = gpu_service.get_gpu_mapping(str(mapping_id))
    else:
        # 同名 mapping 可能存在於多個叢集；指定 node 時只查它的連線。
        mapping = gpu_service.get_gpu_mapping(str(mapping_id), node=node)
    return {str(item.node).strip() for item in mapping.maps if str(item.node).strip()}


def _template_node_accepts_gpu(plan: dict, template_node: str) -> bool:
    """範本節點能否承接這次建機的 GPU 需求（退回範本節點前的最後把關）。

    不需要 GPU 時一律放行。查詢 mapping 失敗時回 False —— 無法確認就不退回，
    寧可讓建機明確失敗，也不要建出一台掛不上 GPU 的機器。
    """
    mapping_id = plan.get("gpu_mapping_id")
    if not mapping_id:
        return True
    try:
        return str(template_node) in _gpu_mapping_nodes(
            str(mapping_id), node=str(template_node)
        )
    except Exception as exc:
        logger.warning(
            "Unable to verify GPU mapping '%s' on template node %s: %s",
            mapping_id,
            template_node,
            exc,
        )
        return False


def _select_request_placement(
    *,
    session: Session,
    db_request,
    placement_request,
    placement_strategy: str,
):
    mapping_id = getattr(db_request, "gpu_mapping_id", None)
    pinned_node = getattr(db_request, "desired_node", None) or getattr(
        db_request, "assigned_node", None
    )

    def _node_compatible(node: str) -> bool:
        if not mapping_id:
            return True
        return str(node) in _gpu_mapping_nodes(str(mapping_id), node=str(node))

    # 模板節點白名單（None = 不受限）：vztmpl 只在部分節點可見、
    # VM 克隆不可跨連線，指定節點與自動選擇都必須落在白名單內。
    template_nodes = placement_support.allowed_template_nodes_for_request(
        placement_request
    )

    def _template_node_error(node: str) -> ProxmoxError:
        template_label = (
            getattr(db_request, "ostemplate", None)
            or getattr(db_request, "template_id", None)
            or "unknown"
        )
        nodes_text = ", ".join(sorted(template_nodes)) or t(
            "provisioning.no_nodes_available"
        )
        return ProxmoxError(
            t(
                "provisioning.template_node_unavailable",
                node=node,
                template=template_label,
                nodes=nodes_text,
            )
        )

    if pinned_node:
        if not _node_compatible(str(pinned_node)):
            raise ProxmoxError(
                f"Pinned node '{pinned_node}' is not compatible with GPU mapping "
                f"'{getattr(db_request, 'gpu_mapping_id', '')}'."
            )
        if template_nodes is not None and str(pinned_node) not in template_nodes:
            raise _template_node_error(str(pinned_node))

        nodes, resources = placement_support.load_cluster_state()
        cpu_overcommit_ratio, disk_overcommit_ratio = (
            vm_request_placement_service.get_overcommit_ratios(session)
        )
        node_capacities = placement_support.build_live_node_capacities(
            nodes=nodes,
            resources=resources,
            cpu_overcommit_ratio=cpu_overcommit_ratio,
            disk_overcommit_ratio=disk_overcommit_ratio,
            memory_overcommit_ratio=(
                vm_request_placement_service.get_memory_overcommit_ratio(session)
            ),
        )
        node_capacities = [
            item for item in node_capacities if item.node == str(pinned_node)
        ]
        effective_resource_type, resource_type_reason = (
            placement_advisor.decide_resource_type(placement_request)
        )
        gpu_free_by_node = None
        if getattr(placement_request, "gpu_required", 0):
            # 與時段選點同一套逐檢查點算法：只扣當下生效的預留，不把
            # 整段時段所有重疊預約加總。
            window_start, window_end = occupancy_window(
                getattr(db_request, "start_at", None),
                getattr(db_request, "end_at", None),
            )
            if window_start and window_end:
                reserved_requests = [
                    item
                    for item in vm_request_repo.get_approved_vm_requests_overlapping_window(
                        session=session,
                        window_start=window_start,
                        window_end=window_end,
                    )
                    if item.id != db_request.id
                ]
                gpu_free_by_node = placement_support.gpu_free_by_node_over_window(
                    session=session,
                    request=placement_request,
                    node_names=[item.node for item in node_capacities],
                    reserved_requests=reserved_requests,
                    start_at=window_start,
                    end_at=window_end,
                )
        placement = vm_request_placement_service.CurrentPlacementSelection(
            node=str(pinned_node),
            strategy=placement_strategy,
            plan=vm_request_placement_service.build_plan(
                session=session,
                request=placement_request,
                node_capacities=node_capacities,
                effective_resource_type=effective_resource_type,
                resource_type_reason=resource_type_reason,
                placement_strategy=placement_strategy,
                node_priorities=vm_request_placement_service.get_node_priorities(
                    session
                ),
                gpu_free_by_node=gpu_free_by_node,
            ),
        )
        if not placement.plan.feasible or not placement.node:
            reserved_requests = []
            # 無期限的申請（沒有 end_at）也有時段：從開始時間起一直佔著
            window_start, window_end = occupancy_window(
                getattr(db_request, "start_at", None),
                getattr(db_request, "end_at", None),
            )
            if window_start and window_end:
                reserved_requests = [
                    item
                    for item in vm_request_repo.get_approved_vm_requests_overlapping_window(
                        session=session,
                        window_start=window_start,
                        window_end=window_end,
                    )
                    if item.id != db_request.id
                ]
            fallback = vm_request_placement_service.select_reserved_target_node(
                session=session,
                db_request=db_request,
                reserved_requests=reserved_requests,
            )
            if fallback.node and fallback.plan.feasible:
                if not _node_compatible(str(fallback.node)):
                    raise ProxmoxError(
                        f"No feasible GPU-compatible node for mapping "
                        f"'{getattr(db_request, 'gpu_mapping_id', '')}' in the selected time window."
                    )
                if (
                    template_nodes is not None
                    and str(fallback.node) not in template_nodes
                ):
                    raise _template_node_error(str(fallback.node))
                logger.warning(
                    "Reserved node %s is no longer feasible for request %s; falling back to %s",
                    pinned_node,
                    getattr(db_request, "id", "unknown"),
                    fallback.node,
                )
                return fallback
        return placement

    selection = vm_request_placement_service.select_current_target_node(
        session=session,
        db_request=db_request,
    )
    if selection.node and not _node_compatible(str(selection.node)):
        raise ProxmoxError(
            f"Selected node '{selection.node}' is not compatible with GPU mapping "
            f"'{getattr(db_request, 'gpu_mapping_id', '')}'."
        )
    if (
        template_nodes is not None
        and selection.node
        and str(selection.node) not in template_nodes
    ):
        raise _template_node_error(str(selection.node))
    return selection


def get_lxc_target_node() -> str:
    return proxmox_service.pick_target_node()


def get_vm_target_node(template_id: int) -> str:
    template = proxmox_service.find_vm_template(template_id)
    return template["node"]


class _NoSuitableStorageError(ProxmoxError):
    """受管挑選沒有符合條件的儲存區（例如沒有共享儲存）。

    只用在這種「明確沒有合適儲存區」的情況：跨節點建機退回範本節點時只接
    這個子類別，連線不可用、節點登記讀不到等其他 ``ProxmoxError`` 必須往上拋，
    不能被當成沒有共享儲存。
    """


# 單次 plan_provision 內的儲存挑選快取：鍵為 (node, resource_type, disk_gb,
# shared_only)。只在 plan_provision 建立並傳入；同一請求的 requested_storage
# 與 required_content 固定，所以鍵不含這兩者。跨請求不共用，離開
# plan_provision 後就丟棄；只快取成功結果，挑選失敗仍照舊往上拋。
_StoragePickCache = dict[tuple[str, str, int, bool], str]


def _resolve_managed_storage(
    *,
    session: Session,
    node: str,
    resource_type: str,
    requested_storage: str | None,
    disk_gb: int,
    required_content: str,
    shared_only: bool = False,
    storage_cache: _StoragePickCache | None = None,
) -> str:
    cache_key = (node, resource_type, disk_gb, shared_only)
    if storage_cache is not None and cache_key in storage_cache:
        return storage_cache[cache_key]
    preferred_storage = vm_request_placement_service.select_best_storage_name(
        session=session,
        node_name=node,
        resource_type=resource_type,
        disk_gb=disk_gb,
        fallback_storage=requested_storage,
        shared_only=shared_only,
    )
    if preferred_storage is None:
        raise _NoSuitableStorageError(
            f"No enabled managed storage is available on node {node} for {resource_type}"
        )
    resolved = proxmox_service.resolve_target_storage(
        node,
        preferred_storage,
        required_content=required_content,
    )
    if resolved != preferred_storage:
        # resolve_target_storage 找不到指定的儲存區時會退回節點上第一個相容的，
        # 那個未必符合受管挑選的啟用狀態、用途與容量。平台有受管儲存紀錄時
        # 不接受退回（shared_only 更是會讓跨節點 clone 被 PVE 拒絕）；只有平台
        # 沒有登記任何受管儲存時，才保留 PVE 自己的退回行為。
        _pools, has_managed_storage = placement_support.build_storage_pool_state(
            session=session, node_names=[node]
        )
        if has_managed_storage:
            raise _NoSuitableStorageError(
                f"Managed storage {preferred_storage} is unavailable on node {node}"
            )
    if storage_cache is not None:
        storage_cache[cache_key] = resolved
    return resolved


def _cross_node_template_storage(
    *,
    session: Session,
    template_node: str,
    target_node: str,
    resource_type: str,
    requested_storage: str | None,
    disk_gb: int,
    required_content: str,
    storage_cache: _StoragePickCache | None = None,
) -> str | None:
    """範本要 clone 到別台節點時的目標儲存區；做不到就回 None（改在範本節點建）。

    PVE 跨節點 clone 只接受共享儲存當目標，範本母機本身放在哪不影響。
    有受管儲存紀錄時照容量挑共享儲存；沒有紀錄時直接問 PVE 那台節點上
    哪些儲存區是共享的。
    """
    if not target_node or target_node == template_node:
        return None
    try:
        _pools, has_managed_storage = placement_support.build_storage_pool_state(
            session=session, node_names=[target_node]
        )
        if not has_managed_storage:
            return _pve_shared_storage(
                target_node,
                requested_storage,
                required_content=required_content,
            )
        return _resolve_managed_storage(
            session=session,
            node=target_node,
            resource_type=resource_type,
            requested_storage=requested_storage,
            disk_gb=disk_gb,
            required_content=required_content,
            shared_only=True,
            storage_cache=storage_cache,
        )
    except (_NoSuitableStorageError, BadRequestError) as exc:
        # 明確的「沒有符合條件的共享儲存」才是退回範本節點的理由；連線不可用、
        # 節點登記讀不到、PVE 逾時與資料庫錯誤往上拋，讓這台建置失敗後重試，
        # 不假裝沒有共享儲存
        logger.info(
            "No shared storage on %s for a %s clone from %s; using the template node: %s",
            target_node,
            resource_type,
            template_node,
            exc,
        )
        return None
    except Exception:
        logger.exception(
            "Failed to check shared storage on %s for a %s clone from %s",
            target_node,
            resource_type,
            template_node,
        )
        raise


def _pve_shared_storage(
    node: str, requested_storage: str | None, *, required_content: str
) -> str | None:
    """PVE 上這台節點可用的共享儲存；申請指定的那個是共享的就用它。"""
    shared = [
        str(storage.get("storage") or "")
        for storage in proxmox_service.list_node_storages(node)
        if str(storage.get("shared", 0)) in {"1", "True", "true"}
        and storage.get("enabled", 1) not in (0, "0", False)
        and storage.get("active", 1) not in (0, "0", False)
        and required_content
        in {part.strip() for part in str(storage.get("content") or "").split(",")}
    ]
    shared = [name for name in shared if name]
    if requested_storage and requested_storage in shared:
        return requested_storage
    return shared[0] if shared else None


def _dedupe_templates(templates: Iterable[dict]) -> list[dict]:
    unique: dict[str, dict] = {}
    for template in templates:
        volid = template.get("volid")
        if volid:
            unique[volid] = template
    return list(unique.values())


def allocate_free_vmid(session: Session) -> int:
    """挑一個 PVE 與 DB 都還沒佔用的 VMID。

    呼叫端必須持有 ``proxmox_service.vmid_allocation_lock``。排程的
    ``plan_provision`` 在鎖內只把 VMID 寫進 DB（IP 配發紀錄）就放鎖，
    PVE 上的 clone 稍後才送出，這段時間 cluster.nextid 仍會回同一個號碼；
    所以每個配發 VMID 的路徑都要跳過 DB 已預留（IP 配發紀錄／資源列）的號碼。
    操作租約還擋著的號碼也要跳過：配出去也拿不到租約，會每次都撞在同一個號碼上。
    """
    new_vmid = proxmox_service.next_vmid()
    while (
        resource_repo.get_allocated_ip_address(session=session, vmid=new_vmid)
        or resource_repo.get_resource_by_vmid(session=session, vmid=new_vmid)
        or operation_lease_service.blocks_vmid(session, new_vmid)
    ):
        new_vmid += 1
    return new_vmid


def _open_lxc_ssh_login(node: str, vmid: int, public_key: str) -> None:
    """ostemplate 建出的 LXC 開機後開放 sshd 的 root／密碼登入（best-effort）。

    建立時已帶 ssh-public-keys，這裡借公鑰同步（冪等）的 ``pct exec``
    一併改 sshd；失敗只記 warning，不能讓建好的機器被 rollback。
    """
    try:
        from app.services.template import clone_service

        clone_service.inject_lxc_platform_key(node, vmid, public_key)
    except Exception:
        logger.warning("SSH login setup failed for CT %s", vmid, exc_info=True)


def create_lxc(
    *,
    session: Session,
    lxc_data: LXCCreateRequest,
    user_id: uuid.UUID,
    batch_job_id: uuid.UUID | None = None,
    ip_reservation_key: str | None = None,
    target_node: str | None = None,
) -> LXCCreateResponse:
    """建立 LXC。

    ``target_node`` 由呼叫端指定時優先採用 —— 課堂機器以此把整班鎖在同一個
    叢集內（預設的 pick_target_node 會在所有連線間自由挑選）。
    """
    target_node = target_node or get_lxc_target_node()
    target_storage = _resolve_managed_storage(
        session=session,
        node=target_node,
        resource_type="lxc",
        requested_storage=lxc_data.storage,
        disk_gb=int(lxc_data.rootfs_size or 8),
        required_content="rootdir",
    )
    # 取得網路配置並分配 IP
    net_cfg = ip_management_service.get_network_config_for_vm(session)
    vmid: int | None = None
    allocated_ip: str | None = None
    ip_committed = False
    guest_name = ""
    created = False
    lease_stack = ExitStack()
    operation_lease_service.settle_abandoned_leases(session)
    try:
        # 挑 VMID 到把它寫進 DB（IP 配發紀錄、操作租約）必須在同一個跨 worker
        # 鎖內，否則不同批次執行緒仍可能讀到相同的 cluster.nextid。
        with proxmox_service.vmid_allocation_lock(
            db_engine=session.get_bind()
        ):
            vmid = allocate_free_vmid(session)
            allocated_ip = ip_management_service.allocate_ip(
                session, vmid, "lxc", reservation_key=ip_reservation_key
            )

            # Generate SSH key pair for platform access
            private_key_pem, public_key = generate_ed25519_keypair()

            guest_name = to_punycode_hostname(lxc_data.hostname)
            config = {
                "vmid": vmid,
                "hostname": guest_name,
                "ostemplate": lxc_data.ostemplate,
                "cores": lxc_data.cores,
                "memory": lxc_data.memory,
                "swap": 512,
                "rootfs": f"{target_storage}:{lxc_data.rootfs_size}",
                "password": lxc_data.password,
                "net0": _lxc_net0(net_cfg, allocated_ip),
                # 送給 PVE 一律非特權：特權容器的 root 就是主機的 root，請求
                # 帶什麼值都不照做（上游已擋，這裡是最後一道防線）
                "unprivileged": 1,
                # 一律先建成關機狀態：套完預設防火牆才開機（見下方）
                "start": 0,
                "pool": get_proxmox_settings_for_node(target_node).pool_name,
                "features": "nesting=1",
                "ssh-public-keys": public_key,
            }
            if net_cfg.get("dns_servers"):
                config["nameserver"] = net_cfg["dns_servers"]

            # VMID 與 IP 先寫進 DB 再放鎖，別的建機就會跳過它們；建立可能要很久，
            # 不能讓全平台的 VMID 與 IP 配發都等這一台
            session.commit()
            ip_committed = True
            # Keep the allocation lock first, then hold the VM lease through
            # the first PVE write and every later cleanup writer.
            lease_stack.enter_context(
                operation_lease_service.lease(
                    session,
                    vmid,
                    "provision_lxc",
                    ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
                )
            )

        result = proxmox_service.create_lxc(target_node, **config)
        created = True

        with operation_lease_service.lease(
            session,
            vmid,
            "provision_lxc",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            firewall_service.setup_default_rules(target_node, vmid, "lxc")
            if lxc_data.start:
                # 開機失敗走下方 except 整台回滾，與範本克隆路徑一致
                proxmox_service.control(target_node, vmid, "lxc", "start")
                _open_lxc_ssh_login(target_node, vmid, public_key)
            # 停頓太久、租約已經過期時，對帳可能已經把這台當成沒人登記的機器刪掉
            operation_lease_service.ensure_current_owner(session, vmid)

        db_lxc_resource = resource_repo.create_resource(
            session=session,
            vmid=vmid,
            connection_id=get_connection_id_for_node(target_node),
            user_id=user_id,
            environment_type=lxc_data.environment_type,
            os_info=lxc_data.os_info,
            expiry_date=lxc_data.expiry_date,
            ssh_private_key_encrypted=encrypt_value(private_key_pem),
            ssh_public_key=public_key,
            login_password_encrypted=encrypt_value(lxc_data.password),
            batch_job_id=batch_job_id,
            commit=False,
        )
        # LXC ostype 是真實發行版欄位，建置當下立即寫入身份（medium）
        _guest_os_hint = initial_guest_os_identity(
            resource_type="lxc", node=target_node, vmid=vmid
        )
        if _guest_os_hint is not None:
            db_lxc_resource.guest_os = _guest_os_hint
        ip_management_service.link_ip_to_resource(
            session,
            vmid,
            reservation_key=ip_reservation_key,
        )

        audit_service.log_action(
            session=session,
            user_id=user_id,
            vmid=vmid,
            action="lxc_create",
            details=(
                f"Created LXC '{lxc_data.hostname}': "
                f"{lxc_data.cores} cores, {lxc_data.memory}MB RAM, "
                f"{lxc_data.rootfs_size}GB disk"
            ),
            commit=False,
        )
        session.commit()

        logger.info(f"Created LXC container {vmid}: {lxc_data.hostname}")
        return LXCCreateResponse(
            vmid=vmid,
            upid=result,
            message=f"Container {lxc_data.hostname} created successfully with VMID {vmid}",
        )
    except Exception as e:
        session.rollback()
        # IP 還沒提交就失敗時沒有東西要收。VMID 配發鎖這時已經放開，同一個號碼可能
        # 剛配給別台，用 VMID 去放會放掉別台的 IP
        if ip_committed and vmid is not None and undo_failed_creation(
            target_node,
            vmid,
            "lxc",
            name=guest_name,
            created=created,
        ):
            _release_ip_after_failure(
                session.get_bind(), vmid, ip_reservation_key, label="LXC"
            )
        logger.error(f"Failed to create LXC container: {e}")
        raise ProxmoxError(f"Failed to create LXC container: {e}")
    finally:
        # The exception handler above runs before this close, so rollback PVE
        # writes remain inside the outer lease.
        lease_stack.close()


def _ensure_template_node_not_disabled(template_node: str) -> None:
    """退回範本節點建機前，確認它沒被管理員停用（停用＝不再接收新 VM）。

    選點時已排除停用節點，退回範本節點是繞過選點的捷徑，必須自己再把關。
    """
    if str(template_node) in proxmox_service.admin_disabled_node_names():
        raise ProxmoxError(
            t("provisioning.template_node_disabled", node=template_node)
        )


def _clone_vm_to_node(
    *,
    template_node: str,
    template_id: int,
    new_vmid: int,
    clone_config: dict[str, Any],
    cross_node: str | None,
    cross_node_storage: str | None,
    fallback_storage: str | None = None,
    fallback_guard: Callable[[Exception], None] | None = None,
    on_fallback: Callable[[], None] | None = None,
) -> tuple[str, str]:
    """full clone 一台 VM；有指定別台節點就跨節點，失敗退回範本節點。回傳 (UPID, 節點)。

    跨節點失敗時，先確認不是撞號、租約沒有結果不明的任務、退回的把關都通過，
    再清掉目標節點可能留下的半成品，才用同一個 VMID 在範本節點重來。
    ``fallback_guard`` 在退回前最後把關（例如 GPU 節點相容性），拋例外就不要退回；
    ``on_fallback`` 在開始退回的複製之前呼叫，給呼叫端把實際節點改成範本節點。
    """
    if cross_node and cross_node_storage:
        try:
            upid = proxmox_service.clone_vm(
                template_node,
                template_id,
                **{**clone_config, "storage": cross_node_storage, "target": cross_node},
            )
            return upid, cross_node
        except Exception as exc:
            from app.services.template import clone_service

            if clone_service._is_vmid_collision(exc):
                raise
            if operation_lease_service.has_unresolved_tasks():
                # 不知道這次 clone 的結果，PVE 可能還在建這個 VMID：
                # 不能清掉它，也不能用同一個號碼再建一台
                raise
            if fallback_guard is not None:
                fallback_guard(exc)
            _ensure_template_node_not_disabled(template_node)
            logger.warning(
                "Cross-node clone of VM template %s -> %s on %s failed (%s); "
                "falling back to the template node %s",
                template_id,
                new_vmid,
                cross_node,
                exc,
                template_node,
            )
            discard_failed_attempt(new_vmid)
            fallback_config = {**clone_config}
            fallback_config.pop("target", None)
            if fallback_storage:
                fallback_config["storage"] = fallback_storage
            if on_fallback is not None:
                on_fallback()
            return (
                proxmox_service.clone_vm(template_node, template_id, **fallback_config),
                template_node,
            )
    return proxmox_service.clone_vm(template_node, template_id, **clone_config), template_node


def _source_applies_cloud_init(session: Session, template_id: int) -> bool | None:
    """來源範本有沒有會套用平台設定的 cloud-init；不是平台註冊的範本回 None（不知道）。

    給 ``firewall_service.setup_default_rules`` 決定要不要限制來源 IP。PVE 設定看不出來：
    平台一律會寫 IP，``cipassword`` 與 cloud-init 磁碟則會跟著母機複製過來。
    """
    template = password_policy.find_template(session, pve_vmid=template_id)
    return None if template is None else template.password_settable


def create_vm(
    *,
    session: Session,
    vm_data: VMCreateRequest,
    user_id: uuid.UUID,
    batch_job_id: uuid.UUID | None = None,
    ip_reservation_key: str | None = None,
    target_node: str | None = None,
) -> VMCreateResponse:
    """從 PVE 範本建一台 VM。

    ``target_node``：班級批次建機照容量預留排好的節點。不是範本節點時，
    有共享儲存就跨節點 full clone 過去，失敗或沒有共享儲存就在範本節點建。
    """
    ensure_ciuser_allowed(vm_data.username)
    # 密碼不合 Windows 複雜度時才去查範本是不是 Windows（省一次 PVE 查詢）
    if windows_password_issues(vm_data.password) and template_is_windows(
        vm_data.template_id
    ):
        password_policy.require_windows_password(vm_data.password)
    template_node = get_vm_target_node(vm_data.template_id)
    applies_cloud_init = _source_applies_cloud_init(session, vm_data.template_id)
    target_storage = _resolve_managed_storage(
        session=session,
        node=template_node,
        resource_type="vm",
        requested_storage=vm_data.storage,
        disk_gb=int(vm_data.disk_size or 20),
        required_content="images",
    )
    cross_node_storage = (
        _cross_node_template_storage(
            session=session,
            template_node=template_node,
            target_node=target_node,
            resource_type="vm",
            requested_storage=vm_data.storage,
            disk_gb=int(vm_data.disk_size or 20),
            required_content="images",
        )
        if target_node
        else None
    )
    cross_node_target = target_node if cross_node_storage else None
    if target_node and target_node != template_node and cross_node_storage is None:
        # 指定的節點沒有共享儲存，只能退回範本節點建；範本節點被停用時不能退回
        _ensure_template_node_not_disabled(template_node)
    # clone 完之後所有操作都在機器實際所在的節點上做（失敗回滾也是）
    target_node = template_node

    # 取得網路配置並分配 IP
    net_cfg = ip_management_service.get_network_config_for_vm(session)
    new_vmid: int | None = None
    allocated_ip: str | None = None
    ip_committed = False
    guest_name = ""
    created = False
    lease_stack = ExitStack()
    operation_lease_service.settle_abandoned_leases(session)
    try:
        with proxmox_service.vmid_allocation_lock(
            db_engine=session.get_bind()
        ):
            new_vmid = allocate_free_vmid(session)
            allocated_ip = ip_management_service.allocate_ip(
                session, new_vmid, "vm", reservation_key=ip_reservation_key
            )

            # Generate SSH key pair for platform access
            private_key_pem, public_key = generate_ed25519_keypair()

            guest_name = to_punycode_hostname(vm_data.hostname)
            clone_config = {
                "newid": new_vmid,
                "name": guest_name,
                "full": 1,
                "storage": target_storage,
                "pool": get_proxmox_settings_for_node(target_node).pool_name,
            }

            # VMID 與 IP 先寫進 DB 再放鎖，別的建機就會跳過它們；複製可能要很久，
            # 不能讓全平台的 VMID 與 IP 配發都等這一台
            session.commit()
            ip_committed = True
            lease_stack.enter_context(
                operation_lease_service.lease(
                    session,
                    new_vmid,
                    "provision_vm",
                    ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
                )
            )

        result, target_node = _clone_vm_to_node(
            template_node=template_node,
            template_id=vm_data.template_id,
            new_vmid=new_vmid,
            clone_config=clone_config,
            cross_node=cross_node_target,
            cross_node_storage=cross_node_storage,
        )
        created = True

        with operation_lease_service.lease(
            session,
            new_vmid,
            "provision_vm",
            ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
        ):
            config_updates = {
                "cores": vm_data.cores,
                # clone 會沿用範本的 sockets，總 vCPU 是 sockets × cores；
                # 只寫 cores 會讓多 socket 範本開出好幾倍的 vCPU
                "sockets": 1,
                "memory": vm_data.memory,
                "cipassword": vm_data.password,
                "sshkeys": quote(public_key, safe=""),
                "ciupgrade": 0,
                **_vm_net_config(net_cfg, allocated_ip),
            }
            # Windows 範本不帶 username（帳號由 cloudbase-init 設定檔固定）
            if vm_data.username:
                config_updates["ciuser"] = vm_data.username
            gpu_mapping_id = getattr(vm_data, "gpu_mapping_id", None)
            if gpu_mapping_id:
                config_updates["hostpci0"] = build_gpu_hostpci_for_vm(
                    target_node,
                    new_vmid,
                    gpu_mapping_id,
                    getattr(vm_data, "gpu_mdev_profile", None),
                )
            # 克隆機沿用範本的 balloon，範本 balloon 大於新 memory 時
            # PVE 會拒絕整筆設定；和 memory 放在同一筆寫入裡降下來
            config_updates.update(
                balloon_update_for_memory(target_node, new_vmid, vm_data.memory)
            )
            _ensure_resource_stopped(target_node, new_vmid, "qemu")
            proxmox_service.update_config(
                target_node, new_vmid, "qemu", **config_updates
            )
            if gpu_mapping_id:
                # 顯卡調整、申請表單與管理頁馬上看到新的用量
                gpu_service.invalidate_caches()

            _resize_clone_disk_if_needed(
                target_node, new_vmid, vm_data.template_id, vm_data.disk_size
            )

            firewall_service.setup_default_rules(
                target_node, new_vmid, "qemu", applies_cloud_init=applies_cloud_init
            )

            if vm_data.start:
                proxmox_service.control(target_node, new_vmid, "qemu", "start")
                guest_ssh_login.schedule_after_start(target_node, new_vmid, "qemu")
            # 理由見 create_lxc
            operation_lease_service.ensure_current_owner(session, new_vmid)

        db_vm_resource = resource_repo.create_resource(
            session=session,
            vmid=new_vmid,
            connection_id=get_connection_id_for_node(target_node),
            user_id=user_id,
            environment_type=vm_data.environment_type,
            os_info=vm_data.os_info,
            expiry_date=vm_data.expiry_date,
            template_id=vm_data.template_id,
            ssh_private_key_encrypted=encrypt_value(private_key_pem),
            ssh_public_key=public_key,
            login_password_encrypted=encrypt_value(vm_data.password),
            batch_job_id=batch_job_id,
            commit=False,
        )
        # Guest OS 身份首次寫入（QEMU config ostype 僅 family hint；
        # 讀不到不阻擋建置，之後靠 lazy 補偵測）
        _guest_os_hint = initial_guest_os_identity(
            resource_type="qemu", node=target_node, vmid=new_vmid
        )
        if _guest_os_hint is not None:
            db_vm_resource.guest_os = _guest_os_hint
        ip_management_service.link_ip_to_resource(
            session,
            new_vmid,
            reservation_key=ip_reservation_key,
        )

        audit_service.log_action(
            session=session,
            user_id=user_id,
            vmid=new_vmid,
            action="vm_create",
            details=(
                f"Created VM '{vm_data.hostname}' from template {vm_data.template_id}: "
                f"{vm_data.cores} cores, {vm_data.memory}MB RAM, "
                f"{vm_data.disk_size or 'default'} disk"
            ),
            commit=False,
        )
        session.commit()

        logger.info(f"Created VM {new_vmid} from template {vm_data.template_id}")
        return VMCreateResponse(
            vmid=new_vmid,
            upid=result,
            message=f"VM {vm_data.hostname} created successfully with VMID {new_vmid}",
        )
    except Exception as e:
        session.rollback()
        # IP 還沒提交就失敗時不能用 VMID 去放 IP，理由見 create_lxc
        if ip_committed and new_vmid is not None and undo_failed_creation(
            target_node,
            new_vmid,
            "qemu",
            name=guest_name,
            created=created,
        ):
            _release_ip_after_failure(
                session.get_bind(), new_vmid, ip_reservation_key, label="VM"
            )
        logger.error(f"Failed to create VM: {e}")
        raise ProxmoxError(f"Failed to create VM: {e}")
    finally:
        lease_stack.close()


# 這些申請單的密碼是系統代發的（快速練習）或根本沒有（Course Lab）；
# 其餘申請單的密碼都是申請人自己填的
_GENERATED_PASSWORD_REQUEST_KINDS = frozenset({"quick_template", "course"})


def request_password_plan(db_request) -> dict:
    """申請單上的登入密碼，整理成 plan 用的三個鍵。

    兩個密碼鍵都 None（Course Lab、範本密碼平台設不了）→ 不覆寫範本憑證。
    ``password`` 是明文（系統代發，或 Windows 的自訂密碼）；``password_hash``
    是其餘自訂密碼的 SHA-512 crypt 雜湊，直接寫進機器。``password_custom``
    決定建完後記成什麼：自訂的只留雜湊，系統代發的才存回資源給擁有者看。
    """
    encrypted = getattr(db_request, "password", None)
    return {
        "password": decrypt_value(encrypted) if encrypted else None,
        "password_hash": getattr(db_request, "password_hash", None),
        "password_custom": getattr(db_request, "request_kind", "")
        not in _GENERATED_PASSWORD_REQUEST_KINDS,
    }


def plan_provision(*, session: Session, db_request) -> dict:
    """Plan a provisioning: resolve placement + storage. Returns a plan dict.

    This reads the DB but does NOT create resources or call Proxmox mutating APIs.
    The caller should commit/close the session before executing the plan.
    Must run inside ``proxmox_service.vmid_allocation_lock`` and the caller
    must commit before releasing it: the IP allocation below is what other
    planners use to see that this VMID is already taken before PVE knows.
    """
    if db_request.resource_type != "lxc":
        ensure_ciuser_allowed(db_request.username)
    new_vmid = allocate_free_vmid(session)
    placement_request = vm_request_placement_service._to_placement_request(db_request)
    placement_strategy = str(
        db_request.placement_strategy_used
        or vm_request_placement_service.DEFAULT_PLACEMENT_STRATEGY
    )
    placement = _select_request_placement(
        session=session,
        db_request=db_request,
        placement_request=placement_request,
        placement_strategy=placement_strategy,
    )
    if not placement.plan.feasible or not placement.node:
        raise ProxmoxError(
            f"No feasible placement is available for request {getattr(db_request, 'id', 'unknown')}"
        )
    target_node = placement.node
    resource_type = "lxc" if db_request.resource_type == "lxc" else "qemu"

    # Generate SSH key pair for platform access
    private_key_pem, public_key = generate_ed25519_keypair()

    # 取得網路配置並分配 IP（需在 session 中完成）
    net_cfg = ip_management_service.get_network_config_for_vm(session)
    purpose = "lxc" if db_request.resource_type == "lxc" else "vm"
    ip_reservation_key: str | None = None
    if getattr(db_request, "request_kind", "") == "quick_template":
        # Multi-machine quick-practice reserves every IP in one launch
        # transaction. Resolve the stable key from the request-to-session map
        # so the generic VMRequest schema does not expose infrastructure data.
        from app.models import QuickPracticeSessionMachine

        practice_machine = session.exec(
            select(QuickPracticeSessionMachine).where(
                QuickPracticeSessionMachine.vm_request_id == db_request.id
            )
        ).first()
        if practice_machine is not None:
            ip_reservation_key = (
                f"quick:{practice_machine.session_id}:{practice_machine.node_key}"
            )
    allocated_ip = ip_management_service.allocate_ip(
        session,
        new_vmid,
        purpose,
        reservation_key=ip_reservation_key,
    )

    plan: dict = {
        "request_id": getattr(db_request, "id", None),
        "vmid": new_vmid,
        "target_node": target_node,
        "placement_strategy": placement.strategy,
        "resource_type": resource_type,
        "hostname": db_request.hostname,
        "cores": db_request.cores,
        "memory": db_request.memory,
        **request_password_plan(db_request),
        "start_immediately": should_start_now(db_request),
        "user_id": db_request.user_id,
        "environment_type": db_request.environment_type,
        "os_info": db_request.os_info,
        "expiry_date": db_request.expiry_date,
        "storage": db_request.storage,
        "ssh_private_key_encrypted": encrypt_value(private_key_pem),
        "ssh_public_key": public_key,
        "allocated_ip": allocated_ip,
        "ip_reservation_key": ip_reservation_key,
        "net_cfg": net_cfg,
    }

    # 單次規劃內的儲存挑選快取：同一個 (node, resource_type, disk_gb,
    # shared_only) 只挑一次；下面各分支共用同一份，離開本函式即丟棄。
    storage_cache: _StoragePickCache = {}

    if db_request.resource_type == "lxc" and getattr(db_request, "template_id", None):
        # LXC 範本克隆路徑：平台範本一律 full clone，排程挑到同叢集的其他節點、
        # 而且那台有共享儲存時直接 clone 過去；做不到就在範本節點建。
        from app.models import VMTemplate, VMTemplateStatus

        template_row = session.exec(
            select(VMTemplate).where(
                VMTemplate.pve_vmid == db_request.template_id,
                VMTemplate.status != VMTemplateStatus.deleted,
            )
        ).first()
        if template_row is None:
            raise ProxmoxError(
                f"LXC template VMID {db_request.template_id} is not registered"
            )
        rootfs_gb = int(db_request.rootfs_size or 8)
        template_storage = _resolve_managed_storage(
            session=session,
            node=template_row.node,
            resource_type="lxc",
            requested_storage=db_request.storage,
            disk_gb=rootfs_gb,
            required_content="rootdir",
            storage_cache=storage_cache,
        )
        cross_node_storage = _cross_node_template_storage(
            session=session,
            template_node=template_row.node,
            target_node=target_node,
            resource_type="lxc",
            requested_storage=db_request.storage,
            disk_gb=rootfs_gb,
            required_content="rootdir",
            storage_cache=storage_cache,
        )
        plan["lxc_clone"] = True
        plan["template_id"] = db_request.template_id
        plan["template_node"] = template_row.node
        if cross_node_storage:
            plan["target_node"] = target_node
            plan["target_storage"] = cross_node_storage
            plan["fallback_storage"] = template_storage
            plan["cross_node_clone"] = True
        else:
            _ensure_template_node_not_disabled(template_row.node)
            plan["target_node"] = template_row.node
            plan["target_storage"] = template_storage
        plan["rootfs_size"] = db_request.rootfs_size or 8
        plan["template_disk_gb"] = int(template_row.default_disk or 0)
    elif db_request.resource_type == "lxc":
        # 早期防線：vzcreate 前確認目標節點真的看得到這個 vztmpl，
        # 避免 PVE 端 volume does not exist 的晚期失敗（映射整批查詢
        # 失敗時為空 map，此時不擋、交由 PVE 把關）。
        template_node_map = proxmox_service.get_lxc_template_node_map()
        if (
            db_request.ostemplate
            and template_node_map
            and target_node
            not in template_node_map.get(str(db_request.ostemplate), set())
        ):
            nodes_text = ", ".join(
                sorted(template_node_map.get(str(db_request.ostemplate), set()))
            ) or t("provisioning.no_nodes_available")
            raise ProxmoxError(
                t(
                    "provisioning.lxc_template_node_unavailable",
                    node=target_node,
                    template=db_request.ostemplate,
                    nodes=nodes_text,
                )
            )
        plan["target_storage"] = _resolve_managed_storage(
            session=session,
            node=target_node,
            resource_type="lxc",
            requested_storage=db_request.storage,
            disk_gb=int(db_request.rootfs_size or 8),
            required_content="rootdir",
            storage_cache=storage_cache,
        )
        plan["ostemplate"] = db_request.ostemplate
        plan["rootfs_size"] = db_request.rootfs_size or 8
        plan["unprivileged"] = db_request.unprivileged
    else:
        template = proxmox_service.find_vm_template(db_request.template_id)
        plan["template_id"] = db_request.template_id
        plan["template_node"] = template["node"]
        plan["disk_size"] = db_request.disk_size
        plan["username"] = db_request.username
        plan["applies_cloud_init"] = _source_applies_cloud_init(
            session, db_request.template_id
        )
        if db_request.gpu_mapping_id:
            plan["gpu_mapping_id"] = db_request.gpu_mapping_id
            # 掛卡前算名額用：這張申請佔用顯卡到什麼時候（None＝無期限）
            plan["gpu_occupied_until"] = getattr(db_request, "end_at", None)
            if getattr(db_request, "gpu_mdev_profile", None):
                plan["gpu_mdev_profile"] = db_request.gpu_mdev_profile
        cross_node_storage = _cross_node_template_storage(
            session=session,
            template_node=template["node"],
            target_node=target_node,
            resource_type="vm",
            requested_storage=db_request.storage,
            disk_gb=int(db_request.disk_size or 20),
            required_content="images",
            storage_cache=storage_cache,
        )
        if (
            target_node != template["node"]
            and cross_node_storage is None
            and _template_node_accepts_gpu(plan, template["node"])
        ):
            # 目標節點沒有共享儲存，跨節點 clone 一定被 PVE 拒絕：直接在範本
            # 節點建，不先送一次注定失敗的 clone。範本節點掛不上指定的 GPU
            # 時不改，讓下面的跨節點失敗明確回報 GPU 不相容。
            _ensure_template_node_not_disabled(template["node"])
            target_node = template["node"]
            plan["target_node"] = target_node
        plan["target_storage"] = cross_node_storage or _resolve_managed_storage(
            session=session,
            node=target_node,
            resource_type="vm",
            requested_storage=db_request.storage,
            disk_gb=int(db_request.disk_size or 20),
            required_content="images",
            storage_cache=storage_cache,
        )
        # Pre-resolve fallback storage for cross-node clone failure.
        if target_node != template["node"]:
            plan["fallback_storage"] = _resolve_managed_storage(
                session=session,
                node=template["node"],
                resource_type="vm",
                requested_storage=db_request.storage,
                disk_gb=int(db_request.disk_size or 20),
                required_content="images",
                storage_cache=storage_cache,
            )

    return plan


# 遠小於 scheduling.policy.PROVISIONING_STALE_MINUTES（30 分鐘）
_PROVISIONING_HEARTBEAT_SECONDS = 300.0


def _provisioning_heartbeat(request_id: uuid.UUID) -> Callable[[], None]:
    """等 PVE 複製、或排隊等同一個範本的前一台時，定期更新 ``provisioning_started_at``。

    排程看到 running 超過 30 分鐘就當成建機中斷，接手認領或再建一台。大磁碟的
    複製可以跑更久，不回報的話同一張申請單會建出兩台，或把還在複製的機器開機。
    行程死掉就不再回報，排程照舊接手。
    """
    last_beat = time.monotonic()

    def beat() -> None:
        nonlocal last_beat
        now = time.monotonic()
        if now - last_beat < _PROVISIONING_HEARTBEAT_SECONDS:
            return
        last_beat = now
        from app.core.db import engine

        try:
            with Session(engine) as session:
                session.execute(
                    sa.update(VMRequest)
                    .where(
                        col(VMRequest.id) == request_id,
                        col(VMRequest.provisioning_status)
                        == VMProvisioningStatus.running,
                        col(VMRequest.vmid).is_(None),
                    )
                    .values(provisioning_started_at=_utc_now())
                )
                session.commit()
        except Exception:
            # 回報不了不代表複製失敗；下一輪會再試
            logger.exception("Failed to refresh provisioning of request %s", request_id)

    return beat


def execute_provision(plan: dict) -> tuple[int, str]:
    """Execute a provisioning plan — Proxmox-only, NO database session needed.

    Returns (vmid, actual_node).  The caller is responsible for recording the
    result in the database afterwards.  When this raises,
    ``plan["machine_may_exist"]`` tells whether PVE may still have the machine; its
    IP must not be released then.
    """
    new_vmid = plan["vmid"]
    target_node = plan["target_node"]
    resource_type = plan["resource_type"]
    if resource_type != "lxc":
        ensure_ciuser_allowed(plan.get("username"))
    hostname = plan["hostname"]
    pool_name = get_proxmox_settings_for_node(target_node).pool_name
    created = False
    actual_node = target_node
    net_cfg = plan.get("net_cfg", {})
    allocated_ip = plan.get("allocated_ip")
    # 各分支真的把密碼寫進機器後翻成 True；呼叫端據此決定密碼要記成
    # 已生效還是待套用（見 applied_* / pending_* 四個 helper）
    plan["login_password_applied"] = False
    # 要寫進機器的值：明文，或自訂密碼的雜湊（PVE 與 chpasswd -e 都收雜湊）
    login_secret = plan.get("password") or plan.get("password_hash")
    login_secret_hashed = not plan.get("password") and bool(plan.get("password_hash"))

    lease_stack = ExitStack()
    try:
        # Always join the per-VM lease context.  A nested context rejects a
        # different VMID instead of inheriting another machine's owner; for a
        # matching coordinator lease it also rechecks and renews ownership.
        from app.core.db import engine

        lease_session = Session(engine)
        lease_stack.callback(lease_session.close)
        operation_lease_service.settle_abandoned_leases(lease_session)
        lease_stack.enter_context(
            operation_lease_service.lease(
                lease_session,
                new_vmid,
                "provision",
                ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
            )
        )
        if plan.get("request_id"):
            lease_stack.enter_context(
                proxmox_service.task_poll_hook(
                    _provisioning_heartbeat(plan["request_id"])
                )
            )
        if resource_type == "lxc":
            if not allocated_ip or not net_cfg or not net_cfg.get("bridge_name"):
                raise ProxmoxError(
                    t(
                        "provisioning.lxc_network_incomplete",
                        vmid=new_vmid,
                        allocated_ip=repr(allocated_ip),
                        net_cfg=repr(net_cfg),
                    )
                )
            net0_parts = _lxc_net0(net_cfg, allocated_ip)

            if plan.get("lxc_clone"):
                # LXC 範本克隆（linked 優先退 full），克隆後重配置。
                # LXC 無 cloud-init：登入密碼須待啟動後以 pct exec 設定
                # （set_lxc_root_password）；沒有密碼（Course Lab）時沿用
                # 範本內烘焙的憑證。
                from app.services.template import clone_service

                # 計畫找到別台節點的共享儲存時才跨節點 clone，失敗退回範本節點
                cross_node = bool(plan.get("cross_node_clone"))
                _mode, actual_node = clone_service.clone_to_node(
                    template_node=plan["template_node"],
                    template_vmid=plan["template_id"],
                    new_vmid=new_vmid,
                    hostname=hostname,
                    resource_type="lxc",
                    target_node=target_node if cross_node else None,
                    target_storage=plan["target_storage"] if cross_node else None,
                    fallback_storage=plan.get("fallback_storage", plan["target_storage"]),
                )
                created = True
                clone_updates = {
                    "cores": plan["cores"],
                    "memory": plan["memory"],
                    "net0": net0_parts,
                }
                if net_cfg.get("dns_servers"):
                    clone_updates["nameserver"] = net_cfg["dns_servers"]
                proxmox_service.update_config(
                    actual_node, new_vmid, "lxc", **clone_updates
                )
                # 停機狀態下先放大 rootfs，再套防火牆與啟動
                _resize_clone_rootfs_if_needed(
                    actual_node,
                    new_vmid,
                    plan.get("rootfs_size"),
                    int(plan.get("template_disk_gb") or 0),
                )
                firewall_service.setup_default_rules(actual_node, new_vmid, "lxc")
                apply_password = bool(login_secret)
                if plan["start_immediately"]:
                    proxmox_service.control(actual_node, new_vmid, "lxc", "start")
                    if apply_password:
                        plan["login_password_applied"] = bool(
                            clone_service.set_lxc_root_password(
                                actual_node,
                                new_vmid,
                                login_secret,
                                hashed=login_secret_hashed,
                            )
                        )
                    public_key = str(plan.get("ssh_public_key") or "").strip()
                    if public_key:
                        clone_service.inject_lxc_platform_key(
                            actual_node, new_vmid, public_key
                        )
                elif apply_password:
                    logger.warning(
                        "CT %s not started at provision time; root password "
                        "stays pending until the next managed start",
                        new_vmid,
                    )
                logger.info("Provisioned lxc VMID %s on node %s", new_vmid, actual_node)
                return new_vmid, actual_node

            config = {
                "vmid": new_vmid,
                "hostname": plan["hostname"],
                "ostemplate": plan["ostemplate"],
                "cores": plan["cores"],
                "memory": plan["memory"],
                "swap": 512,
                "rootfs": f"{plan['target_storage']}:{plan['rootfs_size']}",
                "net0": net0_parts,
                # 送給 PVE 一律非特權：plan 存的是請求的值，特權容器不建
                "unprivileged": 1,
                # 先建成關機狀態，套完預設防火牆才開機，不留沒有防火牆的開機空窗
                "start": 0,
                "pool": pool_name,
                "features": "nesting=1",
                "ssh-public-keys": plan.get("ssh_public_key", ""),
            }
            if net_cfg.get("dns_servers"):
                config["nameserver"] = net_cfg["dns_servers"]
            if login_secret:
                # PVE 把 $6$ 開頭的值當成已雜湊的密碼原樣寫進 /etc/shadow
                config["password"] = login_secret
                plan["login_password_applied"] = True
            proxmox_service.create_lxc(target_node, **config)
            created = True
            firewall_service.setup_default_rules(target_node, new_vmid, "lxc")
            if plan["start_immediately"]:
                # 開機失敗由下方 except 整台回滾（與 LXC 範本克隆路徑一致）
                proxmox_service.control(target_node, new_vmid, "lxc", "start")
                _open_lxc_ssh_login(target_node, new_vmid, config["ssh-public-keys"])
        else:
            template_node = plan["template_node"]
            if target_node == template_node:
                # 範本系統 2.0 統一克隆路徑：linked clone 優先、失敗退 full
                from app.services.template import clone_service

                clone_service.clone_with_fallback(
                    node=template_node,
                    template_vmid=plan["template_id"],
                    new_vmid=new_vmid,
                    hostname=hostname,
                    resource_type="qemu",
                    full_kwargs={"storage": plan["target_storage"]},
                )
                actual_node = template_node
            else:
                # 跨節點只能 full clone（linked clone 需與範本同 storage）。
                # 失敗退回範本節點的把關、撞號判斷與半成品清理共用
                # _clone_vm_to_node：退回範本節點會繞過 _select_request_placement
                # 做過的 GPU 節點相容性檢查，範本節點未必有這張卡；範本節點
                # 被停用時由 _clone_vm_to_node 的退路把關。
                clone_config = {
                    "newid": new_vmid,
                    "name": hostname,
                    "full": 1,
                    "storage": plan["target_storage"],
                    "pool": pool_name,
                }

                def _guard_template_node_fallback(exc: Exception) -> None:
                    if not _template_node_accepts_gpu(plan, template_node):
                        raise ProxmoxError(
                            t(
                                "provisioning.gpu_fallback_node_incompatible",
                                target_node=target_node,
                                template_node=template_node,
                                mapping_id=plan.get("gpu_mapping_id"),
                            )
                        ) from exc

                def _note_fallback() -> None:
                    nonlocal actual_node
                    actual_node = template_node

                _, actual_node = _clone_vm_to_node(
                    template_node=template_node,
                    template_id=plan["template_id"],
                    new_vmid=new_vmid,
                    clone_config=clone_config,
                    cross_node=target_node,
                    cross_node_storage=plan["target_storage"],
                    fallback_storage=plan.get(
                        "fallback_storage", plan["target_storage"]
                    ),
                    fallback_guard=_guard_template_node_fallback,
                    on_fallback=_note_fallback,
                )
            created = True

            config_updates = {
                "cores": plan["cores"],
                # clone 會沿用範本的 sockets，總 vCPU 是 sockets × cores；
                # 只寫 cores 會讓多 socket 範本開出好幾倍的 vCPU
                "sockets": 1,
                "memory": plan["memory"],
                "sshkeys": quote(plan.get("ssh_public_key", ""), safe=""),
                "ciupgrade": 0,
            }
            if login_secret:
                # cloud-init 首次開機套用；沒有密碼時沿用範本內建帳密。
                # Linux 範本給雜湊，PVE 原樣存；Windows 一定是明文
                config_updates["cipassword"] = login_secret
                plan["login_password_applied"] = True
            # Windows 範本不帶 username（帳號由 cloudbase-init 設定檔固定）
            if plan.get("username"):
                config_updates["ciuser"] = plan["username"]
            if allocated_ip and net_cfg and net_cfg.get("bridge_name"):
                config_updates.update(_vm_net_config(net_cfg, allocated_ip))
            else:
                raise ProxmoxError(
                    t("provisioning.vm_network_incomplete", vmid=new_vmid)
                )
            if plan.get("gpu_mapping_id"):
                config_updates["hostpci0"] = build_gpu_hostpci_for_vm(
                    actual_node,
                    new_vmid,
                    plan["gpu_mapping_id"],
                    plan.get("gpu_mdev_profile"),
                    vm_request_id=plan.get("request_id"),
                    occupied_until=plan.get("gpu_occupied_until"),
                )
            # 克隆機沿用範本的 balloon，範本 balloon 大於新 memory 時
            # PVE 會拒絕整筆設定；和 memory 放在同一筆寫入裡降下來
            config_updates.update(
                balloon_update_for_memory(actual_node, new_vmid, plan["memory"])
            )
            _ensure_resource_stopped(actual_node, new_vmid, "qemu")
            proxmox_service.update_config(
                actual_node, new_vmid, "qemu", **config_updates
            )
            if plan.get("gpu_mapping_id"):
                # 記下 VMID 之後，這張申請就不再算「還沒建機」：顯卡調整與申請表單
                # 要從 PVE 的用量看到這張卡，不能讀掛卡前的快取
                gpu_service.invalidate_caches()

            _resize_clone_disk_if_needed(
                actual_node, new_vmid, plan["template_id"], plan.get("disk_size")
            )

            firewall_service.setup_default_rules(
                actual_node,
                new_vmid,
                "qemu",
                applies_cloud_init=plan.get("applies_cloud_init"),
            )
            if plan["start_immediately"]:
                proxmox_service.control(actual_node, new_vmid, "qemu", "start")
                guest_ssh_login.schedule_after_start(actual_node, new_vmid, "qemu")
    except Exception:
        # 呼叫端據此決定能不能放掉這個 VMID 的 IP
        plan["machine_may_exist"] = not undo_failed_creation(
            actual_node, new_vmid, resource_type, name=hostname, created=created
        )
        raise
    finally:
        # Direct callers close their own lease after rollback; coordinator
        # callers already own an outer lease and have an empty stack here.
        lease_stack.close()

    logger.info(
        "Provisioned %s VMID %s on node %s", resource_type, new_vmid, actual_node
    )
    return new_vmid, actual_node


def _generated_plan_password(plan: dict) -> str | None:
    """plan 裡系統代發的明文密碼；自訂密碼（含 Windows 的明文）一律回 None。"""
    if plan.get("password") and not plan.get("password_custom"):
        return str(plan["password"])
    return None


def _custom_plan_password_hash(plan: dict) -> str | None:
    """plan 裡自訂密碼的雜湊；只拿到明文（Windows、改版前送出的申請單）就當場算。"""
    if plan.get("password_hash"):
        return str(plan["password_hash"])
    if plan.get("password") and plan.get("password_custom"):
        return hash_login_password(str(plan["password"]))
    return None


def applied_login_password_encrypted(plan: dict) -> str | None:
    """execute_provision 已寫進機器的系統代發密碼（加密後），供寫入 resources。

    沒套用（Course Lab 沿用範本憑證、LXC 未啟動無法 pct exec）時回 None，
    憑證卡片就不會顯示一組其實登不進去的密碼。自訂密碼不走這裡，
    平台不保存可還原的副本。
    """
    password = _generated_plan_password(plan)
    if plan.get("login_password_applied") and password:
        return encrypt_value(password)
    return None


def pending_login_password_encrypted(plan: dict) -> str | None:
    """已產生但還沒寫進機器的系統代發密碼（加密後），供下次受管開機補設。

    只有 LXC 範本克隆會落到這裡（建立時未啟動、或 pct exec 失敗）。
    Course Lab 沒有密碼，維持沿用範本憑證、不補設。
    """
    password = _generated_plan_password(plan)
    if password and not plan.get("login_password_applied"):
        return encrypt_value(password)
    return None


def applied_login_password_hash(plan: dict) -> str | None:
    """已寫進機器的自訂密碼雜湊；LXC 一鍵重置後靠它把密碼補回去。"""
    if plan.get("login_password_applied"):
        return _custom_plan_password_hash(plan)
    return None


def pending_login_password_hash(plan: dict) -> str | None:
    """還沒寫進機器的自訂密碼雜湊（LXC 建立時未啟動），下次受管開機補設。"""
    if not plan.get("login_password_applied"):
        return _custom_plan_password_hash(plan)
    return None


def get_lxc_templates() -> list[TemplateSchema]:
    # 兩者共用同一份節點快取，不會各自再逐節點打一輪 PVE
    node_map = proxmox_service.get_lxc_template_node_map()
    templates = _dedupe_templates(proxmox_service.list_lxc_templates())
    return [
        TemplateSchema(
            volid=t["volid"],
            format=t.get("format", ""),
            size=t.get("size", 0),
            nodes=sorted(node_map.get(str(t["volid"]), set())),
        )
        for t in templates
        if t.get("content") == "vztmpl"
    ]


def _template_disk_gb(template: dict) -> int:
    """cluster resource 的 maxdisk 換算 GB（無條件進位）；缺值回 0。"""
    maxdisk = template.get("maxdisk")
    return -(-int(maxdisk) // (1024**3)) if maxdisk else 0


def template_disk_floor_gb(template_id: int) -> int:
    """未註冊 PVE 範本的磁碟大小（GB）；查不到就拋 ``ProxmoxError``。

    克隆磁碟只能放大，所以範本大小就是克隆機的下限。呼叫端拿它把申請值
    提高到實際會開出來的大小，避免配額與實體資源對不上；查不到大小時
    不能退回節點填的值記帳，否則會把比範本小的數字永久寫進班級節點。
    只有 ``_resize_clone_disk_if_needed`` 可以接住這個例外：它照舊 resize，
    交由 PVE 端把關縮小。
    """
    try:
        floor = _template_disk_gb(
            proxmox_service.find_vm_template(int(template_id))
        )
    except Exception as exc:
        logger.exception("Unable to determine template %s disk size", template_id)
        raise ProxmoxError(
            t(
                "provisioning.template_disk_size_unavailable",
                template=template_id,
            )
        ) from exc
    if not floor:
        logger.error(
            "Template %s has no disk size reported by PVE", template_id
        )
        raise ProxmoxError(
            t(
                "provisioning.template_disk_size_unavailable",
                template=template_id,
            )
        )
    return floor


def clone_source_disk_gb(session: Session, node) -> int:
    """機器節點磁碟的實際大小，含來源範本下限。

    克隆機不可能小於來源範本（PVE 只能放大不能縮小），所以節點上填的值
    低於範本時，實際開出來的是範本大小。配額、班級容量預檢與申請單都必
    須用這個值，否則會發生「記 20 GB、實際開 40 GB」的超賣。``node`` 是
    課程模板節點或班級機器節點——兩者的來源欄位同形。
    """
    floor = 0
    if node.source_type == "template" and node.source_template_id:
        from app.models import VMTemplate

        template = session.get(VMTemplate, node.source_template_id)
        if template is not None:
            floor = int(template.default_disk or 0)
    elif str(node.resource_type).lower() != "lxc" and node.custom_image_ref:
        # 自訂規格的 VM 來源就是一台未註冊的 PVE 範本，下限只能問 PVE。
        # 問不到就讓建立失敗，不可用節點填的值代替範本大小記帳；
        # custom_image_ref 不是 VMID 時沒有範本可問，維持不設下限。
        try:
            ref = int(node.custom_image_ref)
        except ValueError:
            floor = 0
        else:
            floor = template_disk_floor_gb(ref)
    return max(int(node.disk_gb), floor)


def _resize_clone_disk_if_needed(
    node: str, vmid: int, template_id: int, disk_size: int | None
) -> None:
    """克隆磁碟只能放大：requested <= 範本大小時跳過 resize。

    PVE 對縮小磁碟直接報錯；範本本體大於申請值時（例如範本超過表單
    上限）克隆機天生就是範本大小，跳過即可。範本查不到時照舊 resize，
    交由 PVE 端把關。
    """
    if not disk_size:
        return
    try:
        template_gb = template_disk_floor_gb(template_id)
    except Exception:
        # 這裡是唯一可以放棄下限的呼叫端：照舊 resize，縮小會被 PVE 擋下。
        logger.exception(
            "Unable to determine template %s disk size; resizing VM %d anyway",
            template_id,
            vmid,
        )
        template_gb = 0
    if template_gb and int(disk_size) <= template_gb:
        logger.info(
            "Skip disk resize for VM %d: requested %dG <= template %dG",
            vmid,
            int(disk_size),
            template_gb,
        )
        return
    proxmox_service.resize_disk(
        node, vmid, "qemu", _clone_boot_disk_key(node, vmid), f"{int(disk_size)}G"
    )


def _clone_boot_disk_key(node: str, vmid: int) -> str:
    """克隆機的開機磁碟 key（與 clone_service._grow_qemu_boot_disk 同一套判斷）。

    開機磁碟不一定是 scsi0（virtio0／sata0／ide0 的範本也存在），寫死 scsi0
    會讓 PVE 找不到磁碟而整台回滾。讀不到 config 時照舊用 scsi0：猜錯 PVE
    會直接報錯，不會悄悄略過放大。
    """
    from app.services.template import template_service

    try:
        boot_disk = template_service.qemu_boot_disk(
            proxmox_service.get_config(node, vmid, "qemu")
        )
    except Exception:
        logger.warning(
            "Unable to read boot disk of VM %s; assuming scsi0", vmid, exc_info=True
        )
        return "scsi0"
    return boot_disk[0] if boot_disk else "scsi0"


_LXC_ROOTFS_SIZE_UNITS = {"K": 1 / 1024**2, "M": 1 / 1024, "G": 1.0, "T": 1024.0}


def _lxc_rootfs_gb(node: str, vmid: int) -> int:
    """讀 LXC 目前的 rootfs 大小（GB）；讀不到或格式看不懂回 0。"""
    try:
        rootfs = str(proxmox_service.get_config(node, vmid, "lxc").get("rootfs") or "")
    except Exception:
        logger.debug("Unable to read rootfs size for CT %s", vmid, exc_info=True)
        return 0
    match = re.search(r"size=(\d+(?:\.\d+)?)([KMGT])", rootfs)
    if not match:
        return 0
    return int(float(match.group(1)) * _LXC_ROOTFS_SIZE_UNITS[match.group(2)])


def _resize_clone_rootfs_if_needed(
    node: str, vmid: int, rootfs_size: int | None, template_gb: int
) -> None:
    """LXC 克隆的 rootfs 同樣只能放大：requested <= 範本大小時跳過。

    沒有這一步，從範本克隆的 LXC 會一律停在範本大小，申請單上的磁碟值
    形同虛設，卻照樣計入配額與班級容量。範本大小以註冊資料為準，缺值時
    改讀克隆機自己的 rootfs（克隆是範本的副本，大小相同）；兩者都問不到
    就跳過 —— 不知道下限時貿然 resize，縮小會直接讓整個開機失敗。
    """
    if not rootfs_size:
        return
    floor = template_gb or _lxc_rootfs_gb(node, vmid)
    if not floor:
        logger.warning(
            "Skip rootfs resize for CT %d: template size unknown", vmid
        )
        return
    if int(rootfs_size) <= floor:
        logger.info(
            "Skip rootfs resize for CT %d: requested %dG <= template %dG",
            vmid,
            int(rootfs_size),
            floor,
        )
        return
    proxmox_service.resize_disk(node, vmid, "lxc", "rootfs", f"{int(rootfs_size)}G")


def _template_ostype(vm: dict) -> str | None:
    """讀範本 config 的 ostype；讀不到不阻擋清單（回 None）。"""
    try:
        config = proxmox_service.get_config(vm["node"], int(vm["vmid"]), "qemu")
    except Exception:
        return None
    ostype = config.get("ostype")
    return str(ostype) if ostype else None


def is_windows_template(template_id: int) -> bool:
    """範本 ostype 是否為 Windows（w 開頭）；查不到一律當非 Windows。

    Windows 範本的帳號由 cloudbase-init 設定檔固定，申請單可不帶 username。
    """
    try:
        template = proxmox_service.find_vm_template(template_id)
    except Exception:
        return False
    return _is_windows_ostype(_template_ostype(template))


def template_is_windows(template_id: int) -> bool:
    """同 ``is_windows_template``，但讀不到 ostype 時直接拋錯。

    決定自訂密碼要存雜湊還是明文時用：猜錯會把雜湊字串當成 Windows 的明文
    密碼寫進去，所以不能把「查不到」當成非 Windows。
    """
    template = proxmox_service.find_vm_template(template_id)
    config = proxmox_service.get_config(
        template["node"], int(template["vmid"]), "qemu"
    )
    ostype = config.get("ostype")
    return _is_windows_ostype(str(ostype) if ostype else None)


def get_vm_templates() -> list[VMTemplateSchema]:
    """VM 來源用的 PVE 範本清單。

    pool 內的 LXC 範本同樣是 template=1，但它們不能當 VM 來源（ostype 也讀
    不到），所以在這裡就濾掉，避免出現在申請表單的虛擬機清單裡。
    """
    all_vms = [
        vm
        for vm in proxmox_service.get_vm_templates()
        if str(vm.get("type") or "qemu").lower() != "lxc"
    ]
    templates: list[VMTemplateSchema] = []
    for vm in all_vms:
        if "vmid" not in vm or "node" not in vm:
            # 欄位不全的條目（例如節點離線時的殘缺統計）不能讓整份清單失敗
            logger.warning(
                "Skipping template entry without vmid/node: %s", vm
            )
            continue
        ostype = _template_ostype(vm)
        # cluster resources 的 maxcpu/maxmem/maxdisk 即範本自身規格
        maxcpu = vm.get("maxcpu")
        maxmem = vm.get("maxmem")
        templates.append(
            VMTemplateSchema(
                vmid=vm["vmid"],
                # 節點離線時 PVE 只回少數欄位，name 來自該節點的統計資料，
                # 沒有時退回 VMID，整份清單仍要列得出來
                name=str(vm.get("name") or vm["vmid"]),
                node=vm["node"],
                ostype=ostype,
                is_windows=_is_windows_ostype(ostype),
                cores=int(maxcpu) if maxcpu else None,
                memory_mb=int(maxmem) // (1024 * 1024) if maxmem else None,
                # 磁碟無條件進位：克隆後 resize 只能放大，下限不可低估
                disk_gb=_template_disk_gb(vm) or None,
            )
        )
    return templates
