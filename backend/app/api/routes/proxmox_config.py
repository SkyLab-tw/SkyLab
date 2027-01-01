"""Proxmox 連線、節點、Storage 與放置／排程策略管理 API（僅管理員）"""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select

from app.api.deps import AdminUser, SessionDep
from app.core.i18n import t
from app.exceptions import AppError, BadRequestError, ConflictError
from app.infrastructure.proxmox import (
    invalidate_proxmox_client,
    resolve_verify,
)
from app.infrastructure.proxmox.operations import list_connection_vms
from app.infrastructure.ssh import forget_host_key
from app.models import AuditAction, Resource, VMTemplate, VMTemplateStatus
from app.models.proxmox_storage import ProxmoxStorage
from app.models.trash import with_trashed
from app.repositories import proxmox_config as proxmox_config_repo
from app.repositories import proxmox_connection as proxmox_connection_repo
from app.repositories import proxmox_node as proxmox_node_repo
from app.repositories import proxmox_storage as proxmox_storage_repo
from app.schemas.common import Message
from app.schemas.proxmox_config import (
    ConnectionSyncResult,
    ProxmoxConfigPublic,
    ProxmoxConfigUpdate,
    ProxmoxConnectionCreate,
    ProxmoxConnectionPublic,
    ProxmoxConnectionTestResult,
    ProxmoxConnectionUpdateIn,
    ProxmoxNodePublic,
    ProxmoxNodeUpdate,
    ProxmoxStoragePublic,
    ProxmoxStorageUpdate,
    SyncNowResult,
)
from app.services.proxmox import connection_sync_service
from app.services.proxmox.tls_helpers import validate_ca_cert_pem
from app.services.user import audit_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/proxmox-config", tags=["proxmox-config"])


# ── 內部工具 ────────────────────────────────────────────────────────────────


def _to_public(config, *, is_configured: bool) -> ProxmoxConfigPublic:
    fields = {
        name: getattr(config, name)
        for name in ProxmoxConfigPublic.model_fields
        if name != "is_configured"
    }
    return ProxmoxConfigPublic(**fields, is_configured=is_configured)


def _connection_to_public(session, conn) -> ProxmoxConnectionPublic:
    node_count = len(
        proxmox_node_repo.get_all_nodes(session, connection_id=conn.id)
    )
    return ProxmoxConnectionPublic(
        id=conn.id,
        name=conn.name,
        host=conn.host,
        port=conn.port,
        user=conn.user,
        verify_ssl=conn.verify_ssl,
        api_timeout=conn.api_timeout,
        pool_name=conn.pool_name,
        iso_storage=conn.iso_storage,
        backup_storage=conn.backup_storage,
        task_check_interval=conn.task_check_interval,
        gateway_ip=conn.gateway_ip,
        default_node=conn.default_node,
        enabled=conn.enabled,
        is_default=conn.is_default,
        has_ca_cert=bool(conn.ca_cert),
        node_count=node_count,
        updated_at=conn.updated_at,
    )


class _ResourceCheckUnavailable(AppError):
    """刪除連線前問不到該 PVE 底下有哪些機器（503）。

    與「確認仍有機器」的 400 分開，前端才能只在這種情況提供「強制刪除」
    （``DELETE /connections/{id}?force=true``）。
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, 503)


def _template_vmids_on_connection(session, node_names: set[str]) -> list[int]:
    """回傳節點屬於這個連線、尚未 deleted 的範本母機 pve_vmid。

    機器轉成平台範本後 Resource 列會被刪除，母機只剩 vm_templates 一列，
    node 是純字串、沒有連線外鍵，只能以 node 屬於這組節點判定。回收桶裡的
    範本母機還在 PVE 上，也要算進來。
    """
    if not node_names:
        return []
    rows = session.exec(
        with_trashed(
            select(VMTemplate.pve_vmid).where(
                col(VMTemplate.node).in_(node_names),
                VMTemplate.status != VMTemplateStatus.deleted,
            )
        )
    ).all()
    return sorted(int(v) for v in rows)


def _resource_vmids_on_connection(
    session, connection_id: int, node_names: set[str]
) -> list[int]:
    """回傳仍屬於這個連線的 SkyLab Resource 與範本母機 vmid。

    新資源建立時會記下 connection_id，直接查 DB；舊資料沒有這個欄位，
    仍要問這組連線的 PVE「現在叢集上有哪些機器」再與 resources 表取交集。
    範本母機只剩 vm_templates 一列（見 ``_template_vmids_on_connection``），
    只從 DB 查，不依賴 PVE 能否連上。
    PVE 問不到時：DB 已確認有機器或範本就直接回傳（照樣 400 擋下），
    否則視為不安全（丟 ``_ResourceCheckUnavailable``，回 503），以免把底下
    還有機器或範本的連線刪掉、讓它們再也路由不到。

    資源回收桶裡的機器與範本也算：它們還在 PVE 上，連線刪掉後還原不回來、
    也刪不掉。
    """
    recorded = {
        int(v)
        for v in session.exec(
            with_trashed(
                select(Resource.vmid).where(Resource.connection_id == connection_id)
            )
        ).all()
    }
    templates = set(_template_vmids_on_connection(session, node_names))
    try:
        on_pve = _resource_vmids_on_pve(session, connection_id, node_names)
    except _ResourceCheckUnavailable:
        if recorded or templates:
            return sorted(recorded | templates)
        raise
    return sorted(recorded | set(on_pve) | templates)


def _resource_vmids_on_pve(
    session, connection_id: int, node_names: set[str]
) -> list[int]:
    """問這組連線的 PVE 現在有哪些機器，回傳其中有 SkyLab Resource 記錄的 vmid。

    直接詢問要刪除的這組連線本身（不論是否停用、不套 pool 篩選——手動搬出
    pool 的機器仍是這個連線的）；跨連線彙總的 list_all_resources() 不能用：
    它略過停用與連不上的連線。問不到時丟 ``_ResourceCheckUnavailable``。
    只認 connection_id 未填（舊資料）或屬於這個連線的 Resource：vmid 多連線
    下要搭配連線才能確定是哪台，別條連線同號的機器不算這條連線的。
    """
    if not node_names:
        return []

    try:
        cluster_resources = list_connection_vms(connection_id)
    except Exception as e:
        logger.warning(f"刪除連線前無法列出 PVE 機器: {e}")
        raise _ResourceCheckUnavailable(
            t("proxmoxConfig.connectionResourceCheckFailed")
        ) from e

    candidate_vmids: set[int] = set()
    for r in cluster_resources:
        try:
            candidate_vmids.add(int(r["vmid"]))
        except (KeyError, TypeError, ValueError):
            continue
    if not candidate_vmids:
        return []

    rows = session.exec(
        with_trashed(
            select(Resource.vmid).where(
                col(Resource.vmid).in_(candidate_vmids),
                or_(
                    col(Resource.connection_id).is_(None),
                    Resource.connection_id == connection_id,
                ),
            )
        )
    ).all()
    return sorted(int(vmid) for vmid in rows)


def _node_to_public(node) -> ProxmoxNodePublic:
    return ProxmoxNodePublic(
        id=node.id,
        name=node.name,
        host=node.host,
        port=node.port,
        is_primary=node.is_primary,
        is_online=node.is_online,
        last_checked=node.last_checked,
        priority=node.priority,
        enabled=getattr(node, "enabled", True),
    )


ConnMap = dict[str, tuple[int | None, str | None]]


def _cluster_node_names(node_name: str, conn_map: ConnMap) -> set[str]:
    """回傳與 ``node_name`` 屬於同一 PVE 連線（叢集）的所有節點名稱。

    未歸屬連線的節點（舊版單連線資料）彼此視為同一叢集。
    """
    conn_id = conn_map.get(node_name, (None, None))[0]
    return {name for name, (cid, _) in conn_map.items() if cid == conn_id} | {node_name}


def _dedupe_shared_storages(
    storages: list[ProxmoxStorage], conn_map: ConnMap
) -> list[ProxmoxStoragePublic]:
    """共享 Storage 每個叢集只保留一筆代表，其餘節點併入 ``node_names``。

    共享 Storage 是整個叢集共用同一份實體儲存，PVE 會在每個節點各回報一次；
    非共享（local / local-lvm 之類）則是各節點獨立的實體儲存，仍逐一列出。
    """
    result: list[ProxmoxStoragePublic] = []
    shared_index: dict[tuple[int | None, str], ProxmoxStoragePublic] = {}

    for s in storages:
        node_name = str(s.node_name)
        if not s.is_shared:
            result.append(_storage_to_public(s, conn_map))
            continue

        conn_id = conn_map.get(node_name, (None, None))[0]
        key = (conn_id, str(s.storage))
        existing = shared_index.get(key)
        if existing is None:
            public = _storage_to_public(s, conn_map)
            shared_index[key] = public
            result.append(public)
        else:
            existing.node_names.append(node_name)

    # 同連線內：叢集級共享排在各節點的本機儲存之前
    result.sort(
        key=lambda p: (
            p.connection_name or "",
            not p.is_shared,
            "" if p.is_shared else p.node_name,
            p.storage,
        )
    )
    return result


def _storage_to_public(
    s: ProxmoxStorage,
    conn_map: ConnMap | None = None,
    node_names: list[str] | None = None,
) -> ProxmoxStoragePublic:
    conn = (conn_map or {}).get(str(s.node_name))
    assert s.id is not None, "已持久化的 Storage 記錄必有主鍵"
    return ProxmoxStoragePublic(
        id=s.id,
        node_name=s.node_name,
        node_names=node_names or [s.node_name],
        connection_id=conn[0] if conn else None,
        connection_name=conn[1] if conn else None,
        storage=s.storage,
        storage_type=s.storage_type,
        total_gb=s.total_gb,
        used_gb=s.used_gb,
        avail_gb=s.avail_gb,
        can_vm=s.can_vm,
        can_lxc=s.can_lxc,
        can_iso=s.can_iso,
        can_backup=s.can_backup,
        is_shared=s.is_shared,
        active=s.active,
        enabled=s.enabled,
        speed_tier=s.speed_tier,
        user_priority=s.user_priority,
    )


def _validate_threshold_ordering(
    *,
    loadavg_warn: float,
    loadavg_max: float,
    disk_warn: float,
    disk_high: float,
    cpu_peak_warn: float,
    cpu_peak_high: float,
    memory_peak_warn: float,
    memory_peak_high: float,
) -> None:
    """成對的警戒／上限閾值必須嚴格遞增。

    PUT / 要檢查：評分函式雖然會用 max(high, warn + 0.01) 兜底，
    但存進 DB 的順序若顛倒，管理員看到的數字就與實際生效的不一致。
    PUT 是部分更新，呼叫端要傳入「合併後」的生效值再驗，
    只送一半的成對欄位也擋得住順序顛倒。
    """
    if loadavg_max <= loadavg_warn:
        raise BadRequestError(t("proxmoxConfig.loadavgMaxMustExceedWarn"))
    if disk_high <= disk_warn:
        raise BadRequestError(t("proxmoxConfig.diskHighMustExceedWarn"))
    if cpu_peak_high <= cpu_peak_warn:
        raise BadRequestError(t("proxmoxConfig.cpuPeakHighMustExceedWarn"))
    if memory_peak_high <= memory_peak_warn:
        raise BadRequestError(t("proxmoxConfig.memoryPeakHighMustExceedWarn"))


def _failed_node_warnings(failed_nodes: dict[str, str]) -> list[str]:
    """把同步讀不到 Storage 的節點整理成給管理員看的警告訊息。

    節點名稱排序後輸出，訊息帶上原因；呼叫端把這些放進回應的 ``warnings``
    並寫進稽核，主同步仍算成功（該節點保留舊資料）。
    """
    return [
        t("proxmoxConfig.syncNodeStorageFailed", node=name, error=reason)
        for name, reason in sorted(failed_nodes.items())
    ]


def _changed_host_warnings(
    changed_hosts: dict[str, tuple[str, str]],
) -> list[str]:
    """把同步改掉的節點位址整理成給管理員看的警告訊息。

    節點名稱排序後輸出，帶上舊位址與新位址；呼叫端把這些放進回應的
    ``warnings`` 並寫進稽核。位址變動不是 Storage 讀取失敗，不可混進
    失敗節點的計數裡。
    """
    return [
        t(
            "proxmoxConfig.syncNodeAddressChanged",
            node=name,
            old=old_host,
            new=new_host,
        )
        for name, (old_host, new_host) in sorted(changed_hosts.items())
    ]


def _reuses_stored_password_elsewhere(existing, updates: dict) -> bool:
    """改了連線目標（host／port／user）或弱化 TLS 驗證，卻沒重新輸入密碼。

    這時若沿用已存的密碼，之後按「測試」或「同步」會把解密後的帳密送到新的
    （可能是呼叫者自己架的）主機，等於把 GET 端點刻意不回傳的密碼送出去；
    因此一律要求重新輸入。比照 LDAP 設定對同樣情況的防護。
    """
    if updates.get("password") or not getattr(existing, "encrypted_password", None):
        return False
    for field in ("host", "port", "user"):
        new_value = updates.get(field)
        if new_value is None:
            continue
        current_value = getattr(existing, field, None)
        if isinstance(new_value, str) and isinstance(current_value, str):
            if new_value.strip() != current_value.strip():
                return True
        elif new_value != current_value:
            return True
    if updates.get("verify_ssl") is False and existing.verify_ssl:
        return True
    if updates.get("ca_cert") == "" and existing.ca_cert:
        return True
    return False


# ── Endpoints ────────────────────────────────────────────────────────────────


@router.get("/", response_model=ProxmoxConfigPublic)
def get_proxmox_config(session: SessionDep, current_user: AdminUser) -> Any:
    """取得放置／排程策略（PVE 連線本身見 /connections）"""
    config = proxmox_config_repo.get_proxmox_config(session)
    if config is None:
        return ProxmoxConfigPublic(is_configured=False)
    return _to_public(config, is_configured=True)


@router.put("/", response_model=ProxmoxConfigPublic)
def update_proxmox_config(
    session: SessionDep, current_user: AdminUser, config_in: ProxmoxConfigUpdate
) -> Any:
    """新增或更新放置／排程策略。

    **部分更新**：payload 沒帶的欄位維持 DB 現值；尚無設定列時以預設值建立。
    """
    provided = config_in.model_dump(exclude_unset=True)
    existing = proxmox_config_repo.get_proxmox_config(session)

    def merged(name: str):
        """生效值：payload 有帶用帶的，否則沿用現值，初次建立退回 schema 預設"""
        if name in provided:
            return provided[name]
        if existing is not None:
            return getattr(existing, name)
        return getattr(config_in, name)

    _validate_threshold_ordering(
        loadavg_warn=merged("placement_loadavg_warn_per_core"),
        loadavg_max=merged("placement_loadavg_max_per_core"),
        disk_warn=merged("placement_disk_contention_warn_share"),
        disk_high=merged("placement_disk_contention_high_share"),
        cpu_peak_warn=merged("placement_cpu_peak_warn_share"),
        cpu_peak_high=merged("placement_cpu_peak_high_share"),
        memory_peak_warn=merged("placement_memory_peak_warn_share"),
        memory_peak_high=merged("placement_memory_peak_high_share"),
    )

    config = proxmox_config_repo.upsert_proxmox_config(session, **provided)

    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.proxmox_config_update,
        details=f"Updated Proxmox config fields: {', '.join(sorted(provided)) or '(none)'}",
    )

    return _to_public(config, is_configured=True)


@router.get("/nodes", response_model=list[ProxmoxNodePublic])
def get_nodes(session: SessionDep, current_user: AdminUser) -> list[ProxmoxNodePublic]:
    """取得所有已儲存的叢集節點清單。"""
    nodes = proxmox_node_repo.get_all_nodes(session)
    return [_node_to_public(n) for n in nodes]


@router.put("/nodes/{node_id}", response_model=ProxmoxNodePublic)
def update_node(
    node_id: int,
    session: SessionDep,
    current_user: AdminUser,
    node_in: ProxmoxNodeUpdate,
) -> ProxmoxNodePublic:
    """更新單一節點的連線設定與優先級（**部分更新**，沒帶的欄位維持現值）。

    只送 priority／enabled 時不會把沒帶到的欄位重設成預設值（例如 enabled
    預設 True 會把剛停用的節點重新啟用），也不必回送整份節點資料。
    """
    # 節點位址由同步從 PVE 寫入（upsert_nodes），手動改 host／port 會讓
    # HA 探測拿著連線帳密去連新位址（client.try_connect），等於把已存密碼
    # 送到呼叫者指定的主機；所以位址只能靠同步更新，這裡只接受 priority／
    # enabled 的變更。找不到現有節點時直接 404。
    updates = node_in.model_dump(exclude_unset=True)
    existing_node = next(
        (
            n
            for n in proxmox_node_repo.get_all_nodes(session)
            if n.id == node_id
        ),
        None,
    )
    if existing_node is None:
        raise HTTPException(status_code=404, detail="Node not found")
    if "priority" in updates and updates["priority"] is None:
        # priority 是非空欄位：明確送 null 時沿用現值，不要寫入 None
        updates["priority"] = existing_node.priority
    if (
        ("host" in updates and updates["host"] != existing_node.host)
        or ("port" in updates and updates["port"] != existing_node.port)
    ):
        raise BadRequestError(t("proxmoxConfig.nodeAddressFromSyncOnly"))
    # 沒帶的欄位以現值補齊再寫入：位址本來就不接受手動變更，補現值與
    # 只寫帶到的欄位效果相同
    node = proxmox_node_repo.update_node(
        session,
        node_id=node_id,
        host=updates.get("host", existing_node.host),
        port=updates.get("port", existing_node.port),
        priority=updates.get("priority", existing_node.priority),
        enabled=updates.get("enabled", getattr(existing_node, "enabled", True)),
    )
    if node is None:
        raise HTTPException(status_code=404, detail="Node not found")
    # 節點 host/port 會被快取決定 SSH 連哪台（client.py），改完要清掉，
    # 否則最多 60 秒內仍連到舊位址。
    invalidate_proxmox_client()
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.proxmox_node_update,
        details=(
            f"Updated node {node.name}: "
            + ", ".join(f"{key}={updates[key]}" for key in sorted(updates))
        ),
    )
    return _node_to_public(node)


@router.post("/nodes/{node_id}/reset-host-key", response_model=Message)
def reset_node_host_key(
    node_id: int,
    session: SessionDep,
    current_user: AdminUser,
) -> Message:
    """清除節點的 pinned SSH host key（節點重灌後 host key 變更時使用）。

    節點重灌後以相同名稱與 IP 加回叢集時，TOFU 釘選的舊 key 會讓所有
    ``pct exec`` 失敗；管理員確認變更為預期後清除，下次連線重新記錄。
    """
    node = next(
        (
            n
            for n in proxmox_node_repo.get_all_nodes(session)
            if n.id == node_id
        ),
        None,
    )
    if node is None:
        raise HTTPException(status_code=404, detail="Node not found")
    forget_host_key(node.host)
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.proxmox_node_update,
        details=f"Reset pinned SSH host key for node {node.name} ({node.host})",
    )
    return Message(
        message=t("proxmoxConfig.nodeHostKeyReset", node=node.name, host=node.host)
    )


@router.get("/storages", response_model=list[ProxmoxStoragePublic])
def get_storages(
    session: SessionDep, current_user: AdminUser
) -> list[ProxmoxStoragePublic]:
    """取得 Storage 清單（共享 Storage 每個叢集只列一筆）。"""
    storages = proxmox_storage_repo.get_all_storages(session)
    conn_map = proxmox_node_repo.get_node_connection_map(session)
    return _dedupe_shared_storages(storages, conn_map)


@router.put("/storages/{storage_id}", response_model=ProxmoxStoragePublic)
def update_storage(
    storage_id: int,
    session: SessionDep,
    current_user: AdminUser,
    storage_in: ProxmoxStorageUpdate,
) -> ProxmoxStoragePublic:
    """更新 Storage 的使用者設定（enabled, speed_tier, user_priority）。

    **部分更新**：只送要改的欄位，沒帶的欄位維持現值，不用整份三欄回送
    把其他管理員剛改好的設定蓋回去。共享 Storage 會把設定套用到同叢集
    所有節點上的同名記錄。
    """
    conn_map = proxmox_node_repo.get_node_connection_map(session)
    target = proxmox_storage_repo.get_storage(session, storage_id)
    if target is None:
        raise HTTPException(status_code=404, detail="Storage not found")

    updates = storage_in.model_dump(exclude_unset=True)
    peer_node_names = _cluster_node_names(str(target.node_name), conn_map)
    result = proxmox_storage_repo.update_storage_settings(
        session,
        storage_id=storage_id,
        enabled=updates.get("enabled"),
        speed_tier=updates.get("speed_tier"),
        user_priority=updates.get("user_priority"),
        peer_node_names=peer_node_names,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Storage not found")
    s, applied_nodes = result
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.proxmox_storage_update,
        details=(
            f"Updated storage {s.storage} on {len(applied_nodes)} node(s) "
            f"[{', '.join(applied_nodes)}]: "
            + ", ".join(f"{key}={updates[key]}" for key in sorted(updates))
        ),
    )
    return _storage_to_public(s, conn_map, node_names=applied_nodes)


# ── PVE 連線管理（多入口） ───────────────────────────────────────────────────


@router.get("/connections", response_model=list[ProxmoxConnectionPublic])
def list_connections(
    session: SessionDep, current_user: AdminUser
) -> list[ProxmoxConnectionPublic]:
    """取得所有 PVE 連線（預設連線優先）。"""
    connections = proxmox_connection_repo.get_all_connections(session)
    return [_connection_to_public(session, c) for c in connections]


@router.post("/connections", response_model=ProxmoxConnectionPublic)
def create_connection(
    session: SessionDep, current_user: AdminUser, conn_in: ProxmoxConnectionCreate
) -> ProxmoxConnectionPublic:
    """新增一組 PVE 連線（單台主機或叢集入口）。"""
    validate_ca_cert_pem(conn_in.ca_cert)

    existing = proxmox_connection_repo.get_all_connections(session)
    if any(c.name == conn_in.name for c in existing):
        raise ConflictError(t("proxmoxConfig.connectionNameExists"))

    # 第一筆連線自動成為預設
    is_default = conn_in.is_default or not existing
    try:
        conn = proxmox_connection_repo.create_connection(
            session,
            name=conn_in.name,
            host=conn_in.host,
            port=conn_in.port,
            user=conn_in.user,
            password=conn_in.password,
            verify_ssl=conn_in.verify_ssl,
            ca_cert=conn_in.ca_cert,
            api_timeout=conn_in.api_timeout,
            pool_name=conn_in.pool_name,
            iso_storage=conn_in.iso_storage,
            backup_storage=conn_in.backup_storage,
            task_check_interval=conn_in.task_check_interval,
            gateway_ip=conn_in.gateway_ip,
            default_node=conn_in.default_node,
            enabled=conn_in.enabled,
            is_default=is_default,
        )
    except IntegrityError:
        # 寫入前查重擋不住競態（兩筆同名同時建立）；唯一約束仍是最後防線，
        # 撞到時 rollback 並回 409，不要落到通用 500。
        session.rollback()
        raise ConflictError(t("proxmoxConfig.connectionNameExists")) from None
    invalidate_proxmox_client()
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.proxmox_config_update,
        details=f"Created Proxmox connection: {conn.name} ({conn.host})",
    )
    return _connection_to_public(session, conn)


@router.put("/connections/{connection_id}", response_model=ProxmoxConnectionPublic)
def update_connection(
    connection_id: int,
    session: SessionDep,
    current_user: AdminUser,
    conn_in: ProxmoxConnectionUpdateIn,
) -> ProxmoxConnectionPublic:
    """更新一組 PVE 連線設定（**部分更新**，payload 沒帶的欄位維持現值）。"""
    validate_ca_cert_pem(conn_in.ca_cert)

    updates = conn_in.model_dump(exclude_unset=True)
    existing = proxmox_connection_repo.get_connection(session, connection_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    if (
        updates.get("name") is not None
        and updates["name"] != existing.name
        and any(
            c.id != connection_id and c.name == updates["name"]
            for c in proxmox_connection_repo.get_all_connections(session)
        )
    ):
        raise ConflictError(t("proxmoxConfig.connectionNameExists"))
    if existing.is_default and updates.get("is_default") is False:
        # 取消目前預設的標記會讓全系統沒有預設連線（get_default_connection
        # 會退回名稱排序第一筆），也讓刪除預設的保護跟著失效。
        raise BadRequestError(t("proxmoxConfig.cannotUnsetDefault"))
    if _reuses_stored_password_elsewhere(existing, updates):
        raise BadRequestError(t("proxmoxConfig.passwordRequiredForNewTarget"))
    # repository 會就地修改 existing 並回傳同一個物件，更新後
    # existing.host 已是新值；先存舊值，更新成功後才比對得出來
    previous_host = existing.host
    try:
        conn = proxmox_connection_repo.update_connection(
            session, connection_id, updates=updates
        )
    except IntegrityError:
        session.rollback()
        raise ConflictError(t("proxmoxConfig.connectionNameExists")) from None
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    if updates.get("host") and updates["host"] != previous_host:
        # 入口主機換了：舊主機釘選的 SSH host key 已不再適用，清除讓
        # 下次連線重新記錄（新主機的 key 尚未釘選，不用處理）
        forget_host_key(previous_host)
    invalidate_proxmox_client()
    changed_fields = sorted(f for f in updates if f != "password")
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.proxmox_config_update,
        details=(
            f"Updated Proxmox connection: {conn.name} ({conn.host}) "
            f"fields: {', '.join(changed_fields) or '(none)'}"
            + (", password" if "password" in updates and conn_in.password else "")
        ),
    )
    return _connection_to_public(session, conn)


@router.delete("/connections/{connection_id}")
def delete_connection(
    connection_id: int,
    session: SessionDep,
    current_user: AdminUser,
    force: bool = False,
) -> dict:
    """刪除一組 PVE 連線（其節點與 Storage 記錄一併移除）。

    ``force=true`` 只用在 PVE 已永久無法連線、無從確認底下機器的情況：
    略過「連不上」這一關（503，會寫入稽核），確認到仍有機器時（400）一樣
    會擋下。前端在收到 503 時才提供二次確認的強制刪除。
    """
    conn = proxmox_connection_repo.get_connection(session, connection_id)
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    others = [
        c for c in proxmox_connection_repo.get_all_connections(session)
        if c.id != connection_id
    ]
    if conn.is_default and others:
        raise BadRequestError(t("proxmoxConfig.cannotDeleteDefault"))

    connection_nodes = proxmox_node_repo.get_all_nodes(
        session, connection_id=connection_id
    )
    node_names = {n.name for n in connection_nodes}
    # 連線一刪，節點記錄跟著 CASCADE 消失，還掛在上面的機器就再也路由不到
    # （get_proxmox_api_for_node 找不到節點）。先擋下來，要管理員自己決定
    # 是先搬機器還是先刪機器。
    check_skipped = False
    try:
        in_use_vmids = _resource_vmids_on_connection(
            session, connection_id, node_names
        )
    except _ResourceCheckUnavailable:
        if not force:
            raise
        logger.warning(
            "Force-deleting Proxmox connection %s without resource check",
            connection_id,
        )
        in_use_vmids = []
        check_skipped = True
    if in_use_vmids:
        raise BadRequestError(
            t(
                "proxmoxConfig.connectionHasResources",
                name=conn.name,
                count=len(in_use_vmids),
                vmids=", ".join(str(v) for v in in_use_vmids[:10]),
            )
        )

    # 連線刪掉後這些節點的 pinned SSH host key 就失去對應，清除避免
    # 之後同位址的新節點因舊 key 不符被拒連（入口主機本身也算一筆）
    for node in connection_nodes:
        forget_host_key(node.host)
    forget_host_key(conn.host)

    # 先清掉該連線的節點對應 Storage 記錄，再刪節點與連線
    if node_names:
        proxmox_storage_repo.upsert_storages(
            session, [], scope_node_names=node_names
        )
    proxmox_connection_repo.delete_connection(session, connection_id)
    invalidate_proxmox_client()
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.proxmox_config_update,
        details=(
            f"Deleted Proxmox connection: {conn.name} ({conn.host})"
            + (
                " [forced: PVE unreachable, resource check skipped]"
                if check_skipped
                else ""
            )
        ),
    )
    return {"success": True}


@router.post(
    "/connections/{connection_id}/test", response_model=ProxmoxConnectionTestResult
)
def test_connection_by_id(
    connection_id: int, session: SessionDep, current_user: AdminUser
) -> ProxmoxConnectionTestResult:
    """測試指定連線。"""
    conn = proxmox_connection_repo.get_connection(session, connection_id)
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    try:
        password = proxmox_connection_repo.get_decrypted_password(conn)
        verify_ssl = resolve_verify(
            conn.host, conn.verify_ssl, conn.ca_cert, port=conn.port
        )
        node_names = connection_sync_service.probe_node_names(
            conn.host,
            port=conn.port,
            user=conn.user,
            password=password,
            verify_ssl=verify_ssl,
            timeout=conn.api_timeout,
        )
        return ProxmoxConnectionTestResult(
            success=True,
            message=t("proxmoxConfig.connectionSuccess", nodes=", ".join(node_names)),
        )
    except Exception as e:
        logger.warning(f"Proxmox connection test failed for {connection_id}: {e}")
        return ProxmoxConnectionTestResult(
            success=False, message=t("proxmoxConfig.connectionFailed")
        )


@router.post(
    "/connections/{connection_id}/sync", response_model=ConnectionSyncResult
)
def sync_connection(
    connection_id: int, session: SessionDep, current_user: AdminUser
) -> ConnectionSyncResult:
    """同步指定連線的節點與 Storage。

    個別節點讀不到 Storage 時主同步仍成功（該節點保留舊資料），但要把
    失敗的節點放進 ``warnings`` 並寫進稽核，管理員才知道哪些節點還沒有
    Storage 紀錄，而不是只看到「同步完成」。
    """
    conn = proxmox_connection_repo.get_connection(session, connection_id)
    if conn is None:
        raise HTTPException(status_code=404, detail="Connection not found")
    try:
        result = connection_sync_service.sync_connection_inventory(session, conn)
        saved_nodes, storage_count = result
        failed_nodes = getattr(result, "failed_nodes", None) or {}
        changed_hosts = getattr(result, "changed_hosts", None) or {}
    except ValueError as e:
        return ConnectionSyncResult(
            success=False, connection_id=connection_id, nodes=[],
            storage_count=0, error=str(e),
        )
    except Exception as e:
        logger.warning(f"Connection sync failed for {connection_id}: {e}")
        return ConnectionSyncResult(
            success=False, connection_id=connection_id, nodes=[],
            storage_count=0, error=t("proxmoxConfig.syncFailed"),
        )

    warnings = _failed_node_warnings(failed_nodes)
    warnings.extend(_changed_host_warnings(changed_hosts))
    invalidate_proxmox_client()
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.proxmox_sync_nodes,
        details=(
            f"Synced connection {conn.name}: {len(saved_nodes)} nodes, "
            f"{storage_count} storages"
            + (
                f"; {len(failed_nodes)} node(s) with storage errors: "
                f"{', '.join(sorted(failed_nodes))}"
                if failed_nodes
                else ""
            )
            + (
                f"; {len(changed_hosts)} node(s) with address changes: "
                + ", ".join(
                    f"{name} {old} -> {new}"
                    for name, (old, new) in sorted(changed_hosts.items())
                )
                if changed_hosts
                else ""
            )
        ),
    )
    return ConnectionSyncResult(
        success=True,
        connection_id=connection_id,
        nodes=[_node_to_public(n) for n in saved_nodes],
        storage_count=storage_count,
        warnings=warnings,
    )


@router.post("/sync-now", response_model=SyncNowResult)
def sync_now(
    session: SessionDep, current_user: AdminUser
) -> SyncNowResult:
    """
    同步所有啟用連線的節點與各節點的 Storage 到資料庫。
    節點既有的 priority 設定會被保留。
    Storage 既有的 enabled/speed_tier/user_priority 設定會被保留。
    """
    connections = proxmox_connection_repo.get_all_connections(
        session, enabled_only=True
    )

    if not connections:
        return SyncNowResult(
            success=False, nodes=[], storage_count=0,
            error=t("proxmoxConfig.notConfigured"),
        )

    # 先把 id 與名稱取成區域變數：同步會 commit、失敗時 session 會把所有
    # 物件過期，迴圈裡再讀 conn.name 會觸發重新查詢並拋 PendingRollbackError。
    connection_refs = [(conn.id, conn.name) for conn in connections]

    all_nodes: list = []
    total_storages = 0
    errors: list[str] = []
    warnings: list[str] = []
    storage_error_count = 0
    changed_host_entries: list[tuple[str, str, str]] = []
    for connection_id, conn_name in connection_refs:
        try:
            conn = proxmox_connection_repo.get_connection(session, connection_id)
            if conn is None:
                errors.append(
                    t("proxmoxConfig.connectionSyncFailed", name=conn_name)
                )
                continue
            result = connection_sync_service.sync_connection_inventory(session, conn)
            saved_nodes, storage_count = result
            # 立即轉成公開物件，後面一輪 rollback 讓 ORM 物件過期也不影響已收的結果
            all_nodes.extend(_node_to_public(n) for n in saved_nodes)
            total_storages += storage_count
            # 部分失敗（個別節點讀不到 Storage）不算整條連線失敗：
            # 收進 warnings 讓管理員知道哪些節點還沒有 Storage 紀錄
            failed_nodes = getattr(result, "failed_nodes", None) or {}
            warnings.extend(_failed_node_warnings(failed_nodes))
            storage_error_count += len(failed_nodes)
            changed_hosts = getattr(result, "changed_hosts", None) or {}
            warnings.extend(_changed_host_warnings(changed_hosts))
            changed_host_entries.extend(
                (name, old, new)
                for name, (old, new) in sorted(changed_hosts.items())
            )
        except ValueError as e:
            session.rollback()
            errors.append(str(e))
        except Exception as e:
            session.rollback()
            logger.error(
                "sync-now failed for connection %s: %s", conn_name, e, exc_info=True
            )
            errors.append(t("proxmoxConfig.connectionSyncFailed", name=conn_name))

    invalidate_proxmox_client()

    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.proxmox_sync_now,
        details=(
            f"Sync-now: {len(all_nodes)} nodes, "
            f"{total_storages} storages, {len(errors)} errors"
            + (
                f", {storage_error_count} node(s) with storage errors"
                if storage_error_count
                else ""
            )
            + (
                f", {len(changed_host_entries)} node(s) with address changes: "
                + ", ".join(
                    f"{name} {old} -> {new}"
                    for name, old, new in changed_host_entries
                )
                if changed_host_entries
                else ""
            )
        ),
    )

    if not all_nodes and errors:
        return SyncNowResult(
            success=False, nodes=[], storage_count=0,
            error="；".join(errors), warnings=warnings,
        )

    return SyncNowResult(
        success=True,
        nodes=all_nodes,
        storage_count=total_storages,
        error="；".join(errors) if errors else None,
        warnings=warnings,
    )
