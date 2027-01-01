"""統一克隆開通服務：所有「從範本開機器」都走這條路徑。

請求端（request_clone）做權限/配額校驗與任務入列；worker 端（run_clone_task）
執行 PVE 克隆：linked clone 優先、失敗自動退 full clone，克隆後重配置
hostname / IP / SSH 金鑰 / 隨機登入密碼 / 防火牆並寫入 Resource 紀錄。

登入密碼：每台克隆機各發一組隨機密碼。qemu 走 cloud-init ``cipassword``
（首次開機由 guest 內 cloud-init / cloudbase-init 套用到預設使用者）；
LXC 無 cloud-init，開機後 best-effort 以 ``pct exec chpasswd`` 設定 root
密碼，失敗則沿用範本內建憑證且不記錄密碼。
"""

from __future__ import annotations

import logging
import re
import shlex
import time
import uuid
from contextlib import ExitStack
from datetime import date
from typing import Any
from urllib.parse import quote

from sqlmodel import Session
from starlette.concurrency import run_in_threadpool

from app.core.authorizers import require_template_manage
from app.core.db import engine
from app.core.i18n import t
from app.core.security import decrypt_value, encrypt_value
from app.exceptions import BadRequestError, ConflictError, NotFoundError
from app.infrastructure.proxmox import (
    get_connection_id_for_node,
    get_proxmox_settings_for_node,
)
from app.infrastructure.proxmox import operations as proxmox_ops
from app.infrastructure.queue import enqueue_task, report_progress
from app.infrastructure.ssh.client import generate_ed25519_keypair
from app.models import TaskRecord, User, VMTemplate, VMTemplateStatus
from app.repositories import resource as resource_repo
from app.schemas.template import TemplateCloneRequest
from app.services.network import firewall_service, ip_management_service, nic_config
from app.services.resource import (
    guest_ssh_login,
    operation_lease_service,
    quota_service,
)
from app.services.template import password_policy, template_service
from app.utils.hostname import from_punycode_hostname, to_punycode_hostname
from app.utils.login_password import (
    generate_login_password,
    hash_login_password,
)

logger = logging.getLogger(__name__)

TASK_CLONE = "template.clone"

_LXC_PASSWORD_ATTEMPTS = 6
_LXC_PASSWORD_RETRY_SECONDS = 5.0


# ---------------------------------------------------------------------------
# 請求端：校驗 + 入列
# ---------------------------------------------------------------------------

# DNS label 上限 63（ACE 形式）
_LABEL_MAX = 63


def _slugify_template_name(name: str, max_ace_len: int) -> str:
    """把範本名稱（自由文字）轉成單一合法 hostname label。

    保留 Unicode 字母與數字（之後轉 Punycode），其餘字元一律換成 ``-``；
    從尾端逐字截短，直到 ACE 形式不超過 ``max_ace_len``。
    """
    slug = re.sub(r"[^\w-]+", "-", name.lower()).replace("_", "-")
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    while slug:
        try:
            if len(to_punycode_hostname(slug)) <= max_ace_len:
                return slug
        except ValueError:
            pass  # 單一 label 轉完超過 63 字元時 to_punycode_hostname 會丟錯
        slug = slug[:-1].rstrip("-")
    return "vm"


def _encode_label(label: str) -> str:
    """把單一 Unicode label 轉成 ACE；轉不過去就回 400。"""
    try:
        return to_punycode_hostname(label)
    except ValueError as exc:
        raise BadRequestError(t("clone.invalidHostname")) from exc


def _fit_first_label(first: str, suffix: str) -> str:
    """在 Unicode 形式把第一段截短到「接上序號後」ACE 長度不超過 63。

    序號必須先接在 Unicode 上再編碼：Punycode 以最後一個 ``-`` 分隔基本字元
    與編碼段，編碼完再接 ``-01`` 會讓 01 被當成編碼段，解不回來。
    """
    candidate = first
    while candidate:
        try:
            if len(to_punycode_hostname(candidate + suffix)) <= _LABEL_MAX:
                return candidate + suffix
        except ValueError:
            pass
        candidate = candidate[:-1].rstrip("-")
    return f"vm{suffix}"


def _build_hostnames(
    base: str | None, template_name: str, count: int
) -> list[str]:
    if not base:
        base_label = _slugify_template_name(template_name, _LABEL_MAX)
        if count == 1:
            return [_encode_label(base_label)]
        return [
            _encode_label(_fit_first_label(base_label, f"-{i + 1:02d}"))
            for i in range(count)
        ]
    # 序號只加在第一段（PVE 只取第一段當機器內的主機名稱），其餘段原樣保留；
    # 每段各自編碼，長度上限只套用在第一段。
    parts = base.split(".")
    first, rest = parts[0], parts[1:]
    rest_encoded = [_encode_label(label) for label in rest]
    domain = "." + ".".join(rest_encoded) if rest_encoded else ""
    if count == 1:
        return [_encode_label(first) + domain]
    # 第一區段可能是使用者直接給的 ACE 形式：先轉回 Unicode 再接序號，
    # 否則序號會接在編碼段後面、解不回來；截短的長度照轉換後的 ACE 算。
    first_unicode = from_punycode_hostname(first)
    return [
        _encode_label(_fit_first_label(first_unicode, f"-{i + 1:02d}")) + domain
        for i in range(count)
    ]


class CloneEnqueueResult(list):
    """已入列的任務清單，附上入列失敗的筆數。

    仍是 ``list``：舊呼叫端照常迭代；失敗筆數由屬性帶出，呼叫端據此
    告訴使用者「幾台已送出、幾台沒送出」，不要讓使用者重送整批。
    """

    def __init__(
        self, records: list[TaskRecord], *, failed_count: int
    ) -> None:
        super().__init__(records)
        self.failed_count = failed_count


async def request_clone(
    *,
    session: Session,
    user: User,
    template_id: uuid.UUID,
    data: TemplateCloneRequest,
) -> CloneEnqueueResult:
    # 校驗（DB、GPU mapping、配額）都是同步查詢，丟到 threadpool；
    # event loop 上只留入列
    template, payloads = await run_in_threadpool(
        _prepare_clone, session, user, template_id, data
    )
    # 準備階段可能已 commit，讓 user／template 屬性過期；入列要用的 id 也在
    # threadpool 內取好，迴圈內只用這兩個區域變數，不可再讀 ORM 屬性
    user_id, template_id_value = await run_in_threadpool(
        _clone_enqueue_ids, user, template
    )
    # 逐筆入列：中途某筆失敗時前面的已經入列了，繼續入列剩下的並記 ERROR；
    # 只有全部失敗才把例外往外丟，否則回傳已入列的任務，避免使用者看見
    # 「整體失敗」就重送一次、把已經建立中的機器重複開一遍。
    records: list[TaskRecord] = []
    failed_count = 0
    last_error: Exception | None = None
    for payload in payloads:
        try:
            record = await enqueue_task(
                session=session,
                task_type=TASK_CLONE,
                user_id=user_id,
                template_id=template_id_value,
                payload=payload,
            )
        except Exception as exc:
            failed_count += 1
            last_error = exc
            logger.exception(
                "Failed to enqueue clone task for hostname %s; continuing with the rest",
                payload.get("hostname"),
            )
            continue
        if record is not None:
            records.append(record)
    if not records and last_error is not None:
        raise last_error
    return CloneEnqueueResult(records, failed_count=failed_count)


def _clone_enqueue_ids(
    user: User, template: VMTemplate
) -> tuple[uuid.UUID, uuid.UUID]:
    """在 threadpool 內取出入列要用的 id：準備階段 commit 後屬性可能已過期。"""
    return user.id, template.id


def _prepare_clone(
    session: Session,
    user: User,
    template_id: uuid.UUID,
    data: TemplateCloneRequest,
) -> tuple[VMTemplate, list[dict[str, Any]]]:
    """request_clone 的同步部分：權限、GPU、配額校驗與每台機器的任務 payload。"""
    template = template_service.get_or_404(session, template_id)
    template_service.require_view(session, user, template)
    # 克隆開通僅限教師與管理員；學生要機器一律走申請審核流程。
    require_template_manage(user)
    if template.status != VMTemplateStatus.ready:
        raise ConflictError(
            t("clone.templateNotReady", status=template_service.describe_template_status(template.status))
        )

    if data.login_password and not template.password_settable:
        raise BadRequestError(t("clone.passwordChangeNotAllowed"))
    # 自訂密碼只以不可還原的形式進 payload；Windows 例外（見 password_policy）。
    # 判斷是不是 Windows 查不到就讓克隆失敗，不能猜
    sealed_password = password_policy.SealedPassword()
    if data.login_password:
        windows = False
        if template.resource_type != "lxc":
            from app.services.proxmox.provisioning_service import (
                template_is_windows,
            )

            windows = template_is_windows(template.pve_vmid)
        sealed_password = password_policy.seal_custom_password(
            data.login_password, windows=windows
        )
    if template.requires_gpu and not data.gpu_mapping_id:
        raise BadRequestError(t("clone.gpuRequired"))
    if data.gpu_mapping_id:
        if template.resource_type == "lxc":
            raise BadRequestError(t("clone.lxcGpuUnsupported"))
        from app.services.proxmox.provisioning_service import (
            _gpu_mapping_nodes,
        )

        gpu_nodes = _gpu_mapping_nodes(data.gpu_mapping_id, node=template.node)
        if template.node not in gpu_nodes:
            raise BadRequestError(
                t("clone.gpuNodeMismatch", node=template.node)
            )
        _ensure_gpu_slots_for_batch(
            mapping_id=str(data.gpu_mapping_id),
            node=template.node,
            count=data.count,
            mdev_profile=data.gpu_mdev_profile,
        )

    # 配額與其他開通路徑走同一個執法點。cores/memory 未指定時沿用範本規格，
    # 所以配額要以「實際會開出來的規格」計算，不能只看使用者填了什麼。
    spec_cores, spec_memory, spec_disk = template_service.resolve_effective_spec(
        template
    )
    quota_service.check_quota(
        session,
        user.id,
        delta_cores=(data.cores or spec_cores or 0) * data.count,
        delta_memory_mb=(data.memory or spec_memory or 0) * data.count,
        delta_disk_gb=(spec_disk or 0) * data.count,
        delta_instances=data.count,
    )

    hostnames = _build_hostnames(data.hostname, template.name, data.count)
    payloads = [
        {
            "template_id": str(template.id),
            "user_id": str(user.id),
            "hostname": hostname,
            "cores": data.cores,
            "memory": data.memory,
            # 磁碟不開放調整：固定沿用範本磁碟（batch 路徑仍可帶 disk）
            "start": data.start,
            "allow_password_reset": template.password_settable,
            # payload 會落 DB（TaskRecord.payload）：自訂密碼只放雜湊，
            # 只有 Windows 放加密後的明文
            "login_password_hash": sealed_password.crypt_hash,
            "login_password_enc": sealed_password.encrypted,
            "gpu_mapping_id": data.gpu_mapping_id,
            "gpu_mdev_profile": data.gpu_mdev_profile,
        }
        for hostname in hostnames
    ]
    return template, payloads


def _ensure_gpu_slots_for_batch(
    *, mapping_id: str, node: str, count: int, mdev_profile: str | None
) -> None:
    """入列前先確認直通 GPU 的名額夠開 ``count`` 台，避免做完 full clone 才在掛卡失敗。

    只處理直通卡：vGPU 卡的名額是 profile 層級的（同一張實體卡能切出多個
    vGPU），不能用實體卡數判斷，留給掛卡時的 profile-aware 檢查。讀不到
    mapping 就讓例外往外丟，不猜名額夠不夠。
    """
    if count <= 1 or mdev_profile:
        return
    from app.services.proxmox import gpu_assignment_service, gpu_service

    detail = gpu_service.get_gpu_mapping(mapping_id, node=node)
    if getattr(detail, "profiles", None) or getattr(
        detail, "mdev_status", None
    ) == "mdev":
        return
    reserved = gpu_assignment_service.reserved_total(
        mapping_id,
        node=node,
        connection_id=get_connection_id_for_node(node),
    )
    available = detail.capacity_count - detail.used_count - reserved
    if count > available:
        raise BadRequestError(
            t(
                "clone.gpuInsufficientForCount",
                mapping_id=mapping_id,
                count=count,
                available=max(available, 0),
            )
        )


def _recheck_clone_quota(
    session: Session,
    *,
    user_id: uuid.UUID,
    task_id: uuid.UUID,
    cores: int | None,
    memory: int | None,
    disk: int | None,
) -> None:
    """建機前再檢查一次配額（入列後到執行之間配額可能已變）。

    ``exclude_clone_task_id`` 把自己扣掉；排隊中／執行中的其他克隆由
    ``quota_service`` 算進用量。班級批次路徑已在批次層檢查，不走這裡。
    """
    quota_service.check_quota(
        session,
        user_id,
        delta_cores=cores or 0,
        delta_memory_mb=memory or 0,
        delta_disk_gb=disk or 0,
        delta_instances=1,
        exclude_clone_task_id=task_id,
    )


# ---------------------------------------------------------------------------
# worker 端：克隆 + 重配置（同步，tasks.py 以 to_thread 呼叫）
# ---------------------------------------------------------------------------

def clone_with_fallback(
    *,
    node: str,
    template_vmid: int,
    new_vmid: int,
    hostname: str,
    resource_type: proxmox_ops.ResourceType,
    full_kwargs: dict[str, Any] | None = None,
) -> str:
    """linked clone 優先，失敗退 full clone。回傳實際模式（linked/full）。

    ``full_kwargs`` 只在 full clone 時併入（例如指定 storage——
    linked clone 必須與範本同 storage，不能帶該參數）。
    平台範本的母機不是 PVE 範本，linked clone 必定失敗，直接 full clone。
    """
    pool = get_proxmox_settings_for_node(node).pool_name
    name_key = "hostname" if resource_type == "lxc" else "name"
    clone_fn = (
        proxmox_ops.clone_lxc if resource_type == "lxc" else proxmox_ops.clone_vm
    )
    base_config: dict[str, Any] = {
        "newid": new_vmid,
        name_key: hostname,
        "pool": pool,
    }
    if proxmox_ops.find_resource(template_vmid).get("template") != 1:
        clone_fn(node, template_vmid, full=1, **base_config, **(full_kwargs or {}))
        return "full"
    try:
        clone_fn(node, template_vmid, full=0, **base_config)
        return "linked"
    except Exception as exc:
        # A VMID collision is not a linked-clone capability failure.  Retrying
        # full clone with the same ID would fail again, and the old cleanup
        # path could delete the other worker's already-created machine.
        if _is_vmid_collision(exc):
            logger.error(
                "Proxmox rejected clone %s -> %s because the VMID already exists; "
                "skip fallback/cleanup and let the caller roll back its own reservation",
                template_vmid,
                new_vmid,
            )
            raise
        logger.warning(
            "Linked clone of template %s -> %s failed (%s); falling back to full clone",
            template_vmid,
            new_vmid,
            exc,
        )
        # linked clone 失敗可能留下殘骸，先盡力清掉再以同 VMID full clone
        from app.services.proxmox import provisioning_service

        provisioning_service.discard_failed_attempt(new_vmid)
        clone_fn(node, template_vmid, full=1, **base_config, **(full_kwargs or {}))
        return "full"


def clone_to_node(
    *,
    template_node: str,
    template_vmid: int,
    new_vmid: int,
    hostname: str,
    resource_type: proxmox_ops.ResourceType,
    target_node: str | None = None,
    target_storage: str | None = None,
    fallback_storage: str | None = None,
) -> tuple[str, str]:
    """把範本 clone 到同叢集的指定節點；回傳 (clone 模式, 實際所在節點)。

    跨節點只能 full clone，而且 PVE 要求目標儲存區是共享儲存（Ceph 等），
    範本母機本身放在哪不影響。呼叫端沒給共享的 ``target_storage``、或跨節點
    clone 失敗時，退回範本節點建（``fallback_storage`` 為空時沿用母機的儲存區）
    ——整班仍在同一個叢集，網路與防火牆都照常運作，只是少分散到一台。
    """
    if target_node and target_node != template_node and target_storage:
        cross_node_config: dict[str, Any] = {
            "newid": new_vmid,
            "hostname" if resource_type == "lxc" else "name": hostname,
            "full": 1,
            "storage": target_storage,
            "target": target_node,
            "pool": get_proxmox_settings_for_node(template_node).pool_name,
        }
        clone_fn = (
            proxmox_ops.clone_lxc if resource_type == "lxc" else proxmox_ops.clone_vm
        )
        try:
            clone_fn(template_node, template_vmid, **cross_node_config)
            return "full", target_node
        except Exception as exc:
            if _is_vmid_collision(exc):
                raise
            from app.services.proxmox import provisioning_service

            provisioning_service._ensure_template_node_not_disabled(template_node)
            logger.warning(
                "Cross-node clone of %s -> %s on %s failed (%s); "
                "falling back to the template node %s",
                template_vmid,
                new_vmid,
                target_node,
                exc,
                template_node,
            )
            # 跨節點 clone 失敗可能在目標節點留下半成品，清掉才能用同一個 VMID 重來
            provisioning_service.discard_failed_attempt(new_vmid)
    elif target_node and target_node != template_node:
        # 指定了別台節點卻沒有共享儲存，沒嘗試跨節點 clone，直接退回範本節點；
        # 範本節點被停用時不能退回
        from app.services.proxmox import provisioning_service

        provisioning_service._ensure_template_node_not_disabled(template_node)

    mode = clone_with_fallback(
        node=template_node,
        template_vmid=template_vmid,
        new_vmid=new_vmid,
        hostname=hostname,
        resource_type=resource_type,
        full_kwargs={"storage": fallback_storage} if fallback_storage else None,
    )
    return mode, template_node


def _is_vmid_collision(exc: Exception) -> bool:
    """判斷 PVE 的「CT/VM <id> already exists」而非一般克隆失敗。"""
    return bool(
        re.search(
            r"\b(?:ct|vm)\s+\d+\s+already\s+exists\b",
            str(exc),
            flags=re.IGNORECASE,
        )
    )


def _reconfigure_qemu(
    *,
    node: str,
    vmid: int,
    hostname: str,
    cores: int | None,
    memory: int | None,
    disk: int | None,
    public_key: str,
    login_password: str | None,
    net_cfg: dict[str, Any],
    allocated_ip: str,
) -> None:
    config_updates: dict[str, Any] = {
        "name": hostname,
        "sshkeys": quote(public_key, safe=""),
        "ciupgrade": 0,
        "net0": nic_config.qemu_net0(net_cfg),
        "ipconfig0": (
            f"ip={allocated_ip}/{net_cfg['prefix_len']},gw={net_cfg['gateway']}"
        ),
    }
    if login_password is not None:
        # cloud-init 首次開機套用密碼（PVE 存 hash）；範本禁止改密碼時
        # 完全不帶 cipassword，沿用範本內建帳密
        config_updates["cipassword"] = login_password
    if cores:
        # 平台的 cores 是總 vCPU 數，PVE 的 cores 卻是每個 socket 的核心數；
        # 克隆機沿用範本的 sockets，只寫 cores 會讓多 socket 範本開出好幾倍的 vCPU
        config_updates["cores"] = cores
        config_updates["sockets"] = 1
    if memory:
        config_updates["memory"] = memory
        # 克隆機沿用範本的 balloon；PVE 拒絕 balloon 大於新的 memory，
        # 要在同一筆設定裡把 balloon 一併降到新的 memory 以內
        from app.services.proxmox import provisioning_service

        config_updates.update(
            provisioning_service.balloon_update_for_memory(node, vmid, memory)
        )
    if net_cfg.get("dns_servers"):
        config_updates["nameserver"] = net_cfg["dns_servers"]
    proxmox_ops.update_config(node, vmid, "qemu", **config_updates)
    if disk:
        _grow_qemu_boot_disk(node=node, vmid=vmid, disk_gb=disk)


def _grow_qemu_boot_disk(*, node: str, vmid: int, disk_gb: int) -> None:
    """把克隆機的開機磁碟放大到 disk_gb；已經夠大就不動。

    開機磁碟不一定是 scsi0（virtio0／sata0／ide0 的範本也存在），寫死
    scsi0 會讓 PVE 找不到磁碟而整台回滾；PVE 也不接受縮小磁碟，要求的
    大小不大於現況時直接略過。
    """
    config = proxmox_ops.get_config(node, vmid, "qemu")
    boot_disk = template_service.qemu_boot_disk(config)
    if boot_disk is None:
        logger.warning(
            "Clone %s has no recognizable boot disk; skipping resize to %sG",
            vmid, disk_gb,
        )
        return
    disk_key, raw = boot_disk
    current_gb = template_service._parse_disk_size_gb(raw)
    if current_gb is not None and disk_gb <= current_gb:
        return
    proxmox_ops.resize_disk(node, vmid, "qemu", disk_key, f"{disk_gb}G")


def _reconfigure_lxc(
    *,
    node: str,
    vmid: int,
    hostname: str,
    cores: int | None,
    memory: int | None,
    disk: int | None = None,
    net_cfg: dict[str, Any],
    allocated_ip: str,
) -> None:
    # LXC 無 cloud-init：PVE config API 無法在克隆後注入 SSH 金鑰，root 密碼
    # 亦只能於開機後以 pct exec 設定（見 _set_lxc_root_password）；平台公鑰
    # 於開機後以 pct exec 寫入 authorized_keys（見 inject_lxc_platform_key）。
    config_updates: dict[str, Any] = {
        "hostname": hostname,
        "net0": nic_config.lxc_net0(net_cfg, allocated_ip),
    }
    if cores:
        config_updates["cores"] = cores
    if memory:
        config_updates["memory"] = memory
    if net_cfg.get("dns_servers"):
        config_updates["nameserver"] = net_cfg["dns_servers"]
    proxmox_ops.update_config(node, vmid, "lxc", **config_updates)
    if disk:
        # 克隆出來的 rootfs 是範本的大小；節點要的大於範本時開機前放大，
        # 只放大不縮小。template_gb 傳 0 讓它改讀克隆機自己的 rootfs 當下限，
        # 讀不到就跳過並記 warning，不貿然 resize。
        from app.services.proxmox import provisioning_service

        provisioning_service._resize_clone_rootfs_if_needed(node, vmid, disk, 0)


def _set_lxc_root_password(
    node: str, vmid: int, password: str, *, hashed: bool = False
) -> bool:
    """開機後以 ``pct exec chpasswd`` 設定 root 密碼（容器啟動需時，重試等待）。

    LXC config API 不接受 password（僅限建立時），只能進容器內改。
    密碼由 stdin 餵給 ``chpasswd``，不放進指令列 —— 指令列會出現在節點的
    ps 與 shell 紀錄裡，同一台節點上的其他人看得到。
    ``hashed``：``password`` 是 SHA-512 crypt 雜湊（使用者自訂的密碼平台只有
    雜湊），改用 ``chpasswd -e`` 原樣寫進 ``/etc/shadow``。
    回傳是否成功；失敗方（呼叫端）不得記錄未生效的密碼。
    """
    return _exec_lxc_with_retry(
        node,
        vmid,
        "chpasswd -e" if hashed else "chpasswd",
        stdin=f"root:{password}\n",
        what="set root password",
    )


def _exec_lxc_with_retry(
    node: str,
    vmid: int,
    command: str,
    *,
    stdin: str | None = None,
    what: str,
) -> bool:
    """以 ``pct exec`` 在剛開機的容器內執行指令，容器還沒起來就重試等待。

    最多試 ``_LXC_PASSWORD_ATTEMPTS`` 次、每次間隔 ``_LXC_PASSWORD_RETRY_SECONDS``；
    全部失敗時以 ``what`` 描述記 warning 並回 False。
    """
    from app.infrastructure.proxmox import guest

    exec_kwargs: dict[str, Any] = {} if stdin is None else {"stdin": stdin}
    last_error: str = ""
    for attempt in range(_LXC_PASSWORD_ATTEMPTS):
        if attempt:
            time.sleep(_LXC_PASSWORD_RETRY_SECONDS)
        try:
            code, _out, err = guest.exec_lxc(node, vmid, command, **exec_kwargs)
        except Exception as exc:
            last_error = str(exc)
            continue
        if code == 0:
            return True
        last_error = (err or "").strip()
    logger.warning("Failed to %s for CT %s: %s", what, vmid, last_error[:300])
    return False


def _inject_lxc_platform_key(node: str, vmid: int, public_key: str) -> bool:
    """開機後以 ``pct exec`` 寫入平台公鑰（容器啟動需時，重試等待）。

    LXC 無 cloud-init，PVE config API 無法在克隆後注入 ``ssh-public-keys``，
    故在此沿用 credentials_service 的 authorized_keys 寫法直接寫檔。
    已存在則不重複追加；回傳是否成功，失敗由呼叫端記 warning（DB 仍落庫，
    管理員可用 regenerate-ssh-key 補救）。

    同一次 ``pct exec`` 也開放 sshd 的 root／密碼登入（見 guest_ssh_login），
    那段一律以 0 結束，回傳值只反映公鑰有沒有寫成。
    """
    key = public_key.strip()
    if not key:
        return False
    script = _lxc_platform_key_script(key)
    return _exec_lxc_with_retry(
        node, vmid, script, what="inject platform SSH key"
    )


def _lxc_platform_key_script(
    key: str, *, home: str = "/root", login_script: str | None = None
) -> str:
    """寫入平台公鑰的 ``pct exec`` 腳本（POSIX sh）。

    附加前先確認檔尾已有換行，否則新公鑰會黏在前一行的後面、sshd 不認得；
    寫入與 chmod 包成一組以 ``&&`` 連接，寫入失敗時結束碼反映失敗，
    不會被後面的 chmod 蓋過去。``home``／``login_script`` 只給測試把路徑
    與 sshd 設定換到暫存目錄。
    """
    if login_script is None:
        login_script = guest_ssh_login.ssh_login_script()
    ssh_dir = f"{home}/.ssh"
    auth_keys = f"{ssh_dir}/authorized_keys"
    append = (
        f"{{ if [ -s {auth_keys} ] && [ -n \"$(tail -c 1 {auth_keys})\" ]; "
        f"then printf '\\n' >> {auth_keys} || exit 1; fi; "
        f"printf %s {shlex.quote(key + chr(10))} >> {auth_keys};}}"
    )
    return (
        f"{login_script}; "
        f"mkdir -p {ssh_dir} && chmod 700 {ssh_dir} && "
        f"touch {auth_keys} && "
        f"{{ grep -qxF {shlex.quote(key)} {auth_keys} 2>/dev/null || {append}; }} && "
        f"chmod 600 {auth_keys}"
    )


def set_lxc_root_password(
    node: str, vmid: int, password: str, *, hashed: bool = False
) -> bool:
    """Public wrapper used by managed LXC start / reset paths."""
    return _set_lxc_root_password(node, vmid, password, hashed=hashed)


def inject_lxc_platform_key(node: str, vmid: int, public_key: str) -> bool:
    """Public entry point for start paths that need to sync a guest key."""
    return _inject_lxc_platform_key(node, vmid, public_key)


def _ensure_clone_owner_active(session: Session, user_id: uuid.UUID) -> None:
    """克隆執行時確認擁有者帳號還在、且啟用中。

    入列後到執行之間帳號可能已被刪除（刪除檢查只看已寫入的 Resource，
    排隊中的克隆還沒有），帳號是軟刪除、外鍵擋不下後續寫入；這裡不擋，
    機器會建在已刪除的帳號名下、也沒有人能管理。

    例外：還沒完成註冊的帳號（``is_unregistered``）雖然 ``is_active`` 為
    False，仍要放行——老師可以先把學生加進班級名單，平台替信箱留一個待
    註冊的帳號，機器照常建好等學生註冊後接手。停用、待審或被拒絕等其他
    停用帳號照樣擋下。
    """
    from app.services.user import roster_invite_service

    owner = session.get(User, user_id)
    if owner is None or owner.deleted_at is not None:
        raise NotFoundError(t("clone.ownerUnavailable"))
    if not owner.is_active and not roster_invite_service.is_unregistered(owner):
        raise NotFoundError(t("clone.ownerUnavailable"))


def _parse_expiry(raw: Any) -> date | None:
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw))
    except ValueError:
        return None


def _record_allocated_vmid(task_id: uuid.UUID, new_vmid: int, node: str) -> None:
    """把配到的 VMID 與節點寫進任務 payload，IP 提交後、複製開始前就留下來。

    租約圍欄才是回收半成品的主要依據；這筆紀錄讓任務本身也說得出中斷時
    佔著哪個 VMID。寫不進去只記 ERROR：租約已先取得，複製照常進行，
    不能因為一筆輔助紀錄寫失敗就放棄整台克隆。
    """
    try:
        with Session(engine) as session:
            record = session.get(TaskRecord, task_id)
            if record is None or not isinstance(record.payload, dict):
                return
            record.payload = {
                **record.payload,
                "allocated_vmid": new_vmid,
                "allocated_node": node,
            }
            session.add(record)
            session.commit()
    except Exception:
        logger.exception(
            "Failed to record allocated VMID %s on clone task %s",
            new_vmid,
            task_id,
        )


def _attach_gpu_under_allocation_lock(
    *,
    node: str,
    vmid: int,
    gpu_mapping_id: str,
    gpu_mdev_profile: str | None,
) -> None:
    """檢查顯卡名額並寫入 hostpci0，兩步放在同一把容量分配鎖內。

    ``build_gpu_hostpci_for_vm`` 會重新讀用量，但檢查與寫入之間若沒有鎖，
    兩台克隆都可能讀到同一個剩餘名額並寫上同一張卡。鎖是交易層級的：
    PVE 寫入完成後 commit 才釋放，後一台進鎖時用量掃描才看得到前一台的卡。
    寫入成功後清用量快取，避免其他行程繼續看到舊用量。
    """
    from app.services.proxmox import provisioning_service
    from app.services.vm import pending_capacity

    with Session(engine) as lock_session:
        pending_capacity.lock_allocation(lock_session)
        try:
            hostpci = provisioning_service.build_gpu_hostpci_for_vm(
                node,
                vmid,
                str(gpu_mapping_id),
                str(gpu_mdev_profile) if gpu_mdev_profile else None,
            )
            proxmox_ops.update_config(node, vmid, "qemu", hostpci0=hostpci)
        except Exception:
            lock_session.rollback()
            raise
        lock_session.commit()
    provisioning_service.gpu_service.invalidate_caches()


def run_clone_task(task_id: uuid.UUID, payload: dict[str, Any]) -> dict[str, Any]:
    """克隆一台：分配 IP → clone（linked→full）→ 重配置 → 防火牆 → Resource 紀錄。

    選用 payload 鍵（batch provision 走同一條路徑時傳入）：
    batch_job_id / environment_type / expiry_date。
    """
    template_id = uuid.UUID(payload["template_id"])
    user_id = uuid.UUID(payload["user_id"])
    hostname = str(payload["hostname"])
    cores = payload.get("cores")
    memory = payload.get("memory")
    disk = payload.get("disk")
    start = bool(payload.get("start", True))
    allow_password_reset = bool(payload.get("allow_password_reset", True))
    login_password_enc = payload.get("login_password_enc")
    login_password_hash = payload.get("login_password_hash")
    gpu_mapping_id = payload.get("gpu_mapping_id")
    gpu_mdev_profile = payload.get("gpu_mdev_profile")
    raw_batch = payload.get("batch_job_id")
    batch_job_id = uuid.UUID(str(raw_batch)) if raw_batch else None
    environment_type = payload.get("environment_type")
    expiry_date = _parse_expiry(payload.get("expiry_date"))
    ip_reservation_key = payload.get("ip_reservation_key")

    with Session(engine) as session:
        template = session.get(VMTemplate, template_id)
        if template is None or template.status != VMTemplateStatus.ready:
            raise NotFoundError(t("clone.templateMissingOrNotReady"))
        _ensure_clone_owner_active(session, user_id)
        template_vmid = template.pve_vmid
        template_name = template.name
        node = template.node
        resource_type: proxmox_ops.ResourceType = (
            "lxc" if template.resource_type == "lxc" else "qemu"
        )
        cores = cores or template.default_cores
        memory = memory or template.default_memory
        disk = disk or template.default_disk
        if batch_job_id is None:
            _recheck_clone_quota(
                session,
                user_id=user_id,
                task_id=task_id,
                cores=cores,
                memory=memory,
                disk=disk,
            )
        # 告訴防火牆來源有沒有 cloud-init。舊任務沒有這個欄位就是不知道，不能像上面
        # 發密碼那樣當成有；入列後範本更新過、現在這一版沒有了，也不能照舊的說有。
        # 反過來（入列時沒有、現在這一版有）照入列時的說沒有：這次沒有發密碼，之後
        # 從平台開機時 ip_filter 看機器的紀錄也只會當成沒有。這裡說有的話，母機帶著
        # cipassword 時會建立限制（沒帶就只是多一則警告），卻只留到下一次開機。這種
        # 機器因此不受來源 IP 限制，和其他沒發密碼的機器一樣
        settable_when_queued = payload.get("allow_password_reset")
        applies_cloud_init = (
            None
            if settable_when_queued is None
            else bool(settable_when_queued) and template.password_settable
        )

    new_vmid: int | None = None
    allocated_ip: str | None = None
    ip_committed = False
    created = False
    lease_stack = ExitStack()
    # provisioning_service 會延遲 import 本模組，這裡也延遲 import 避免循環
    from app.services.proxmox import provisioning_service

    try:
        # ``next_vmid`` 只讀 PVE 的 nextid，在 PVE 看到新機器之前都會回同一個號碼；
        # ``allocate_free_vmid`` 另外跳過 DB 已預留（IP 配發紀錄／資源列）與租約還
        # 擋著的 VMID。所以挑 VMID、拿租約、配 IP 並提交這幾步要在同一個跨 worker
        # 的鎖裡；提交之後 DB 的 IP 配發紀錄與租約都會擋住別人挑到同一個號碼，
        # 複製（可能數分鐘）不持鎖，出鎖後再 clone。
        # 租約要先於 IP 配發取得：配發提交後、拿租約前被殺掉時，租約對帳看不到
        # 這筆 IP，孤兒 IP 掃除也要等寬限期才會放。租約在手之後，配發提交後
        # 被殺掉的情形由 ``_fence_leftover_ips`` 接手，複製中被殺掉則由送出
        # 任務前的圍欄接手，兩者都會刪半成品並放 IP。
        with proxmox_ops.vmid_allocation_lock():
            with Session(engine) as session:
                new_vmid = provisioning_service.allocate_free_vmid(session)
                net_cfg = ip_management_service.get_network_config_for_vm(session)

            lease_session = Session(engine)
            lease_stack.callback(lease_session.close)
            lease_stack.enter_context(
                operation_lease_service.lease(
                    lease_session,
                    new_vmid,
                    "template_clone",
                    ttl_seconds=operation_lease_service.GPU_APPLY_TTL_SECONDS,
                )
            )

            with Session(engine) as session:
                purpose = "lxc" if resource_type == "lxc" else "vm"
                allocated_ip = ip_management_service.allocate_ip(
                    session,
                    new_vmid,
                    purpose,
                    reservation_key=ip_reservation_key,
                )
                # 先提交 IP 分配，避免克隆期間（可能數分鐘）併發任務撞 IP
                session.commit()
                ip_committed = True
            _record_allocated_vmid(task_id, new_vmid, node)

        report_progress(task_id, 10)
        operation_lease_service.ensure_current_owner(lease_session, new_vmid)
        # 班級批次建機會指定節點與儲存區（與容量預留同一份分配）；沒指定時
        # 照舊在範本節點、沿用母機的儲存區
        clone_mode, node = clone_to_node(
            template_node=node,
            template_vmid=template_vmid,
            new_vmid=new_vmid,
            hostname=hostname,
            resource_type=resource_type,
            target_node=payload.get("target_node"),
            target_storage=payload.get("target_storage"),
            fallback_storage=payload.get("fallback_storage"),
        )
        created = True

        report_progress(task_id, 60)

        private_key_pem, public_key = generate_ed25519_keypair()
        # 範本的密碼平台設不了時完全不重設，沿用範本內建帳密；
        # 設得了時優先用使用者自訂密碼，未填才發隨機密碼。
        # login_password 是要寫進機器的值：自訂密碼是雜湊（Windows 才是明文），
        # 隨機密碼是明文
        login_password: str | None = None
        password_hashed = False
        password_custom = False
        if allow_password_reset:
            if login_password_hash:
                login_password = str(login_password_hash)
                password_hashed = True
                password_custom = True
            elif login_password_enc:
                login_password = decrypt_value(str(login_password_enc))
                password_custom = True
            else:
                login_password = generate_login_password()
        password_applied = False
        if resource_type == "qemu":
            _reconfigure_qemu(
                node=node,
                vmid=new_vmid,
                hostname=hostname,
                cores=cores,
                memory=memory,
                disk=disk,
                public_key=public_key,
                login_password=login_password,
                net_cfg=net_cfg,
                allocated_ip=allocated_ip,
            )
            # cipassword 已寫入 config，首次開機由 cloud-init 套用
            password_applied = login_password is not None
            if gpu_mapping_id:
                # 容量與 vGPU 規格以掛載當下重新驗證（與申請流程同一套檢查）；
                # 檢查與寫入放在同一把容量分配鎖內，避免兩台同時搶同一張卡
                _attach_gpu_under_allocation_lock(
                    node=node,
                    vmid=new_vmid,
                    gpu_mapping_id=str(gpu_mapping_id),
                    gpu_mdev_profile=gpu_mdev_profile,
                )
        else:
            _reconfigure_lxc(
                node=node,
                vmid=new_vmid,
                hostname=hostname,
                cores=cores,
                memory=memory,
                disk=disk,
                net_cfg=net_cfg,
                allocated_ip=allocated_ip,
            )
        report_progress(task_id, 75)

        firewall_service.setup_default_rules(
            node, new_vmid, resource_type, applies_cloud_init=applies_cloud_init
        )
        if start:
            proxmox_ops.control(node, new_vmid, resource_type, "start")
            if resource_type == "lxc" and login_password is not None:
                password_applied = _set_lxc_root_password(
                    node, new_vmid, login_password, hashed=password_hashed
                )
            if resource_type == "lxc":
                # 範本 LXC 無 cloud-init：開機後以 pct exec 注入平台公鑰。
                # 注入失敗僅警告（DB 仍落庫，Teacher Judge 的缺 key 檢查會過，
                # 後續可用 regenerate-ssh-key 補寫 guest 內 authorized_keys）。
                _inject_lxc_platform_key(
                    node, new_vmid, public_key
                )
            else:
                guest_ssh_login.schedule_after_start(node, new_vmid, resource_type)
        elif resource_type == "lxc":
            logger.warning(
                "CT %s not started at clone time; platform SSH key recorded in DB "
                "only; a later LXC start must sync guest authorized_keys",
                new_vmid,
            )
        report_progress(task_id, 90)

        # 系統代發的密碼加密後存起來給擁有者看；自訂密碼只留雜湊
        # （LXC 一鍵重置後靠它補回去），平台沒有可還原的副本
        generated_encrypted: str | None = None
        custom_hash: str | None = None
        if login_password is not None:
            if not password_custom:
                generated_encrypted = encrypt_value(login_password)
            elif password_hashed:
                custom_hash = login_password
            else:
                custom_hash = hash_login_password(login_password)

        # 停頓太久、租約已經過期時，對帳可能已經把這台當成沒人登記的機器刪掉
        operation_lease_service.ensure_current_owner(lease_session, new_vmid)
        with Session(engine) as session:
            # 建機期間帳號也可能被刪除：寫入 Resource 前再確認一次，
            # 這裡擋下會走上面的失敗清理，把剛建好的機器刪掉
            _ensure_clone_owner_active(session, user_id)
            resource_repo.create_resource(
                session=session,
                vmid=new_vmid,
                connection_id=get_connection_id_for_node(node),
                user_id=user_id,
                environment_type=environment_type or f"範本 {template_name}",
                expiry_date=expiry_date,
                template_id=template_vmid,
                ssh_private_key_encrypted=encrypt_value(private_key_pem),
                ssh_public_key=public_key,
                login_password_encrypted=(
                    generated_encrypted if password_applied else None
                ),
                # 沒寫進機器（LXC 建立時未開機、或 chpasswd 失敗）就留作待套用，
                # 下次受管開機由 ensure_lxc_login_password 補設；不直接當成
                # 已生效的密碼顯示，避免給出一組登不進去的密碼
                login_password_pending_encrypted=(
                    None if password_applied else generated_encrypted
                ),
                login_password_hash=custom_hash if password_applied else None,
                login_password_pending_hash=(
                    None if password_applied else custom_hash
                ),
                batch_job_id=batch_job_id,
                commit=False,
            )
            ip_management_service.link_ip_to_resource(
                session,
                new_vmid,
                reservation_key=ip_reservation_key,
            )
            session.commit()
    except Exception:
        # 失敗清理：撤防火牆規則 → 刪除半成品 → 確定 PVE 上沒有機器了才釋放 IP。
        # 結果不明或刪不掉的由租約對帳接手，機器刪掉之後才放 IP。
        # IP 還沒提交就失敗時沒有東西要收：VMID 配發鎖這時已經放開，同一個號碼可能
        # 剛配給別的任務，用 VMID 去放會放掉那個任務的 IP
        if (
            ip_committed
            and new_vmid is not None
            and provisioning_service.undo_failed_creation(
                node, new_vmid, resource_type, name=hostname, created=created
            )
        ):
            try:
                with Session(engine) as cleanup_session:
                    ip_management_service.release_ip(
                        cleanup_session,
                        new_vmid,
                        restore_reservation=bool(ip_reservation_key),
                        reservation_key=ip_reservation_key,
                    )
                    cleanup_session.commit()
            except Exception:
                logger.exception("Failed to release the IP of VMID %s", new_vmid)
                provisioning_service.leave_ip_to_reconciliation(new_vmid, node=node)
        raise
    finally:
        # The exception cleanup above runs before the lease is closed.
        lease_stack.close()

    if login_password_enc or login_password_hash:
        _scrub_task_password(task_id)
    return {
        "vmid": new_vmid,
        "clone_mode": clone_mode,
        "ip": allocated_ip,
        "hostname": hostname,
        "login_password_set": password_applied,
    }


def _scrub_task_password(task_id: uuid.UUID) -> None:
    """機器建好後把任務 payload 裡的自訂密碼拿掉，不留在任務紀錄裡。

    只在成功後清：失敗的任務留著，重送時才不會悄悄變成隨機密碼。
    清不掉不影響已建好的機器，記 ERROR 讓人知道有殘留。
    """
    try:
        with Session(engine) as session:
            record = session.get(TaskRecord, task_id)
            if record is None or not isinstance(record.payload, dict):
                return
            record.payload = {
                **record.payload,
                "login_password_enc": None,
                "login_password_hash": None,
            }
            session.add(record)
            session.commit()
    except Exception:
        logger.error(
            "Failed to scrub login password from clone task %s",
            task_id,
            exc_info=True,
        )


__all__ = [
    "CloneEnqueueResult",
    "TASK_CLONE",
    "clone_with_fallback",
    "generate_login_password",
    "inject_lxc_platform_key",
    "request_clone",
    "run_clone_task",
]
