"""防火牆管理 API 路由"""

import logging
from typing import Any

from fastapi import APIRouter, HTTPException

from app.api.deps import (
    CurrentUser,
    ResourceInfoDep,
    SessionDep,
    check_firewall_access,
)
from app.core.authorizers import require_admin_access
from app.core.i18n import t
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    ProxmoxError,
)
from app.models import AuditAction
from app.repositories import firewall_layout as layout_repo
from app.schemas import Message
from app.schemas.firewall import (
    ConnectionCreate,
    ConnectionDelete,
    FirewallOptionsPublic,
    FirewallRuleCreate,
    FirewallRulePublic,
    FirewallRuleUpdate,
    LayoutUpdate,
    PublishedService,
    PublishedServiceCreate,
    PublishedServiceIndexingUpdate,
    PublishedServiceRef,
    PublishedServiceUpdate,
    TopologyResponse,
)
from app.services.network import (
    firewall_service,
    removed_uplink,
    reverse_proxy_service,
)
from app.services.network.block_rule_policy import (
    is_admin_allow_comment,
    same_rule,
)
from app.services.user import audit_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/firewall", tags=["firewall"])


def _check_endpoint_access(
    session: SessionDep, current_user: CurrentUser, *vmids: int | None
) -> None:
    """依序對連線兩端中有指定的 VM 做防火牆權限檢查（None＝Internet／網關，略過）"""
    for vmid in vmids:
        if vmid is not None:
            check_firewall_access(
                vmid=vmid, current_user=current_user, session=session
            )


def _is_managed_rule(rule: dict[str, Any]) -> bool:
    """Whether a platform-owned management path recognizes this rule."""
    return firewall_service.is_recognized_managed_comment(
        str(rule.get("comment") or "")
    )


def _is_malformed_reserved_rule(rule: dict[str, Any]) -> bool:
    """Reserved-prefix rules outside the recognized managed formats."""
    comment = str(rule.get("comment") or "")
    return (
        firewall_service.is_reserved_comment(comment)
        and not _is_managed_rule(rule)
        and not is_admin_allow_comment(comment)
    )


def _require_admin_for_admin_rule(rule: dict[str, Any], user: CurrentUser) -> None:
    """管理員放行到封鎖網段的規則只有管理員能改或刪。"""
    if is_admin_allow_comment(str(rule.get("comment") or "")):
        require_admin_access(user)


def _get_rule_at(
    resource_info: dict[str, Any], vmid: int, pos: int
) -> dict[str, Any]:
    """取得指定位置的規則；對不到就 404。

    規則位置是會變動的（刪一條後面全往前挪），對不到就別讓 Proxmox 去
    改／刪到剛好遞補到這個位置的別條規則。用嚴格讀取：讀不到要拋
    ProxmoxError（全域 handler 回 502），不能當成「沒有規則」回 404。
    """
    rules = firewall_service.list_vm_firewall_rules_strict(
        resource_info["node"], vmid, resource_info["type"]
    )
    target_rule = next((r for r in rules if r.get("pos") == pos), None)
    if target_rule is None:
        raise NotFoundError(t("firewall.rule_not_found_at_pos", pos=pos))
    return target_rule


# ─── 拓撲 ─────────────────────────────────────────────────────────────────────


@router.get("/topology", response_model=TopologyResponse)
def get_topology(session: SessionDep, current_user: CurrentUser):
    """取得當前使用者有權限的 VM 防火牆拓撲（節點 + 連線）"""
    try:
        return firewall_service.get_topology(user=current_user, session=session)
    except (NotFoundError, BadRequestError) as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)
    except ProxmoxError as e:
        logger.error(f"Proxmox error in get_topology: {e}")
        raise HTTPException(status_code=502, detail=t("firewall.proxmox_unavailable"))
    except Exception:
        logger.exception("取得拓撲失敗")
        raise HTTPException(status_code=500, detail=t("firewall.get_topology_failed"))


# ─── 佈局管理 ──────────────────────────────────────────────────────────────────


@router.put("/layout", response_model=Message)
def save_layout(
    layout_update: LayoutUpdate,
    session: SessionDep,
    current_user: CurrentUser,
):
    """批次儲存圖形佈局節點位置"""
    nodes = [
        {
            "vmid": node.vmid,
            "node_type": node.node_type,
            "position_x": node.position_x,
            "position_y": node.position_y,
        }
        for node in layout_update.nodes
    ]
    layout_repo.upsert_layout_batch(
        session=session, user_id=current_user.id, nodes=nodes
    )
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        action=AuditAction.firewall_layout_update,
        details=f"Saved firewall layout ({len(nodes)} nodes)",
    )
    return Message(message=t("firewall.layout_saved"))


# ─── 連線管理（高階）─────────────────────────────────────────────────────────


@router.post("/connections", response_model=Message)
def create_connection(
    conn: ConnectionCreate,
    session: SessionDep,
    current_user: CurrentUser,
):
    """建立 VM 間連線（或 VM 到網關）

    - 來源 VM 必須為當前使用者有權限的機器
    - 目標 VM（如果有）也必須在當前使用者的可見範圍內
    """
    _check_endpoint_access(session, current_user, conn.source_vmid, conn.target_vmid)

    firewall_service.create_connection(
        source_vmid=conn.source_vmid,
        target_vmid=conn.target_vmid,
        ports=conn.ports,
        direction=conn.direction,
        session=session,
    )
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        vmid=conn.source_vmid or conn.target_vmid,
        action=AuditAction.firewall_connection_create,
        details=(
            removed_uplink.CREATED_PREFIX
            + removed_uplink.describe_connection(
                conn.source_vmid, conn.target_vmid, conn.ports
            )
            + f" dir={conn.direction}"
        ),
    )
    return Message(message=t("firewall.connection_created"))


@router.delete("/connections", response_model=Message)
def delete_connection(
    conn: ConnectionDelete,
    session: SessionDep,
    current_user: CurrentUser,
):
    """刪除 VM 間連線"""
    _check_endpoint_access(session, current_user, conn.source_vmid, conn.target_vmid)

    firewall_service.delete_connection(
        source_vmid=conn.source_vmid,
        target_vmid=conn.target_vmid,
        ports=conn.ports,
        session=session,
    )
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        vmid=conn.source_vmid or conn.target_vmid,
        action=AuditAction.firewall_connection_delete,
        details=(
            removed_uplink.DELETED_PREFIX
            + removed_uplink.describe_connection(
                conn.source_vmid, conn.target_vmid, conn.ports
            )
        ),
    )
    return Message(message=t("firewall.connection_deleted"))


# ─── 單一 VM 防火牆規則 ───────────────────────────────────────────────────────


@router.get("/{vmid}/rules", response_model=list[FirewallRulePublic])
def list_rules(
    vmid: int,
    resource_info: ResourceInfoDep,
):
    """列出 VM 防火牆規則（包含 SkyLab 管理的規則）

    用嚴格讀取：PVE 讀不到時拋 ProxmoxError（全域 handler 回 502），
    不能回 200 空清單讓前端把讀取失敗當成「沒有任何規則」。
    """
    rules = firewall_service.list_vm_firewall_rules_strict(
        resource_info["node"], vmid, resource_info["type"]
    )
    return [
        FirewallRulePublic(
            pos=r.get("pos", i),
            type=r.get("type", "in"),
            action=r.get("action", "DROP"),
            source=r.get("source"),
            dest=r.get("dest"),
            proto=r.get("proto"),
            dport=r.get("dport"),
            sport=r.get("sport"),
            macro=r.get("macro"),
            iface=r.get("iface"),
            enable=r.get("enable", 1),
            comment=r.get("comment"),
            is_managed=_is_managed_rule(r),
        )
        for i, r in enumerate(rules)
    ]


@router.post("/{vmid}/rules", response_model=Message)
def create_rule(
    vmid: int,
    rule: FirewallRuleCreate,
    session: SessionDep,
    current_user: CurrentUser,
    resource_info: ResourceInfoDep,
):
    """在 VM 上建立防火牆規則（備註不可用 SkyLab: 開頭，那是平台管理的規則）"""
    check_firewall_access(vmid=vmid, current_user=current_user, session=session)
    firewall_service.ensure_comment_not_reserved(rule.comment)
    rule_dict = {k: v for k, v in rule.model_dump().items() if v is not None}
    firewall_service.create_custom_rule(
        resource_info["node"],
        vmid,
        resource_info["type"],
        rule_dict,
        user=current_user,
    )
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        vmid=vmid,
        action=AuditAction.firewall_rule_create,
        details=f"Created firewall rule on VM {vmid}: {rule_dict}",
    )
    return Message(message=t("firewall.rule_created"))


@router.put("/{vmid}/rules/{pos}", response_model=Message)
def update_rule(
    vmid: int,
    pos: int,
    rule: FirewallRuleUpdate,
    session: SessionDep,
    current_user: CurrentUser,
    resource_info: ResourceInfoDep,
):
    """更新 VM 防火牆規則（不可修改 SkyLab 管理的規則，也不可把備註改成 SkyLab: 開頭）"""
    check_firewall_access(vmid=vmid, current_user=current_user, session=session)
    firewall_service.ensure_comment_not_reserved(rule.comment)
    existing_rule = _get_rule_at(resource_info, vmid, pos)
    if _is_managed_rule(existing_rule):
        raise HTTPException(
            status_code=400,
            detail=t("firewall.rule_managed_no_modify"),
        )
    _require_admin_for_admin_rule(existing_rule, current_user)
    recovery = _is_malformed_reserved_rule(existing_rule)
    if recovery:
        # A malformed reserved comment may be an old platform rule whose
        # parser is no longer recognized. Only an administrator may recover
        # it; ordinary resource managers must not delete platform markers.
        require_admin_access(current_user)
    # 只看呼叫端真的傳了的欄位：明確傳 null 的可清除欄位是要清掉它，PVE
    # 用空字串表示清除（block_rule_policy.merge_rule 也依此判斷）；沒傳的
    # 欄位不在 exclude_unset 裡，不會被誤清。以前濾掉所有 None，明確清除
    # 會被當成沒傳，照樣回「規則已更新」但 PVE 上沒變。action 與 enable
    # 沒有「清除」的意義（PVE 的 action 有字元樣式、enable 是整數），
    # 它們為 null 時照舊略過，轉成空字串只會被 PVE 拒絕。
    clearable_fields = {"source", "dest", "proto", "dport", "sport", "comment"}
    rule_dict = {
        k: ("" if v is None else v)
        for k, v in rule.model_dump(exclude_unset=True).items()
        if v is not None or k in clearable_fields
    }
    firewall_service.update_custom_rule(
        resource_info["node"],
        vmid,
        resource_info["type"],
        existing_rule,
        rule_dict,
        user=current_user,
    )
    details = f"Updated firewall rule pos={pos} on VM {vmid}: {rule_dict}"
    if recovery:
        details += "; recovered malformed reserved comment"
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        vmid=vmid,
        action=AuditAction.firewall_rule_update,
        details=details,
    )
    return Message(message=t("firewall.rule_updated"))


@router.delete("/{vmid}/rules/{pos}", response_model=Message)
def delete_rule(
    vmid: int,
    pos: int,
    session: SessionDep,
    current_user: CurrentUser,
    resource_info: ResourceInfoDep,
):
    """刪除 VM 防火牆規則（不可刪除 SkyLab 管理的規則，請使用連線刪除 API）"""
    check_firewall_access(vmid=vmid, current_user=current_user, session=session)
    existing_rule = _get_rule_at(resource_info, vmid, pos)
    if _is_managed_rule(existing_rule):
        raise HTTPException(
            status_code=400,
            detail=t("firewall.rule_managed_use_connection_ui"),
        )
    _require_admin_for_admin_rule(existing_rule, current_user)
    recovery = _is_malformed_reserved_rule(existing_rule)
    if recovery:
        require_admin_access(current_user)
    # 依剛讀到的那一條刪除：delete_picked_rules 每次寫入都帶整份規則表的
    # digest，規則表在檢查之後被別人改過時 PVE 會拒絕，不會刪到遞補上來
    # 的別條規則。pick 只認「同位置且 digest／內容都還是剛讀到的那一條」；
    # PVE 回應沒帶 digest 時改比內容。刪不到（已變動）就回 409，不假裝成功。
    seen_digest = existing_rule.get("digest")

    def _pick_seen_rule(rules: list[dict[str, Any]]) -> dict[str, Any] | None:
        for candidate in rules:
            if candidate.get("pos") != pos:
                continue
            if seen_digest:
                if candidate.get("digest") == seen_digest:
                    return candidate
            elif same_rule(candidate, existing_rule):
                return candidate
        return None

    deleted = firewall_service.delete_picked_rules(
        resource_info["node"],
        vmid,
        resource_info["type"],
        _pick_seen_rule,
    )
    if deleted == 0:
        raise ConflictError(t("firewall.rulesChangedMeanwhile", vmid=vmid))
    details = f"Deleted firewall rule pos={pos} on VM {vmid}"
    if recovery:
        details += "; recovered malformed reserved comment"
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        vmid=vmid,
        action=AuditAction.firewall_rule_delete,
        details=details,
    )
    return Message(message=t("firewall.rule_deleted"))


# ─── 單台 VM：迷你拓撲與對外服務 ──────────────────────────────────────────────


@router.get("/{vmid}/topology", response_model=TopologyResponse)
def get_vm_topology(
    vmid: int,
    session: SessionDep,
    current_user: CurrentUser,
    _resource_info: ResourceInfoDep,
):
    """以這台 VM 為中心的迷你拓撲（Internet、這台 VM、與它有連線的其他 VM）

    每台機器帶 can_manage（目前使用者能不能改它的防火牆），前端據此決定能不能拉線、刪線。
    """
    return firewall_service.get_vm_topology(vmid, session, user=current_user)


@router.get("/{vmid}/services", response_model=list[PublishedService])
def list_published_services(
    vmid: int,
    session: SessionDep,
    _resource_info: ResourceInfoDep,
):
    """列出這台 VM 的對外服務（對外網址 / port 轉發 / 僅開放防火牆）"""
    return firewall_service.list_vm_published_services(vmid, session)


@router.post("/{vmid}/services", response_model=PublishedService)
def publish_service(
    vmid: int,
    body: PublishedServiceCreate,
    session: SessionDep,
    current_user: CurrentUser,
    _resource_info: ResourceInfoDep,
):
    """發布一條對外服務：先開 Proxmox 防火牆，再依模式套反向代理或 NAT"""
    check_firewall_access(vmid=vmid, current_user=current_user, session=session)
    service = firewall_service.publish_vm_service(vmid, body, session)
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        vmid=vmid,
        action=AuditAction.firewall_connection_create,
        details=(
            f"Published service on VM {vmid}: {body.port}/{body.protocol} "
            f"mode={body.mode} domain={body.domain} external_port={body.external_port}"
        ),
    )
    return service


@router.put("/{vmid}/services", response_model=PublishedService)
def replace_published_service(
    vmid: int,
    body: PublishedServiceUpdate,
    session: SessionDep,
    current_user: CurrentUser,
    _resource_info: ResourceInfoDep,
):
    """把一條服務換成新的發布方式（先撤下舊的再重新發布）"""
    check_firewall_access(vmid=vmid, current_user=current_user, session=session)
    try:
        service = firewall_service.replace_vm_service(
            vmid, body.current, body.replacement, session
        )
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail=e.message)
    except BadRequestError as e:
        raise HTTPException(status_code=400, detail=e.message)
    except ProxmoxError as e:
        logger.error("VM %s: 換發布服務失敗: %s", vmid, e)
        raise HTTPException(status_code=502, detail=t("firewall.proxmox_unavailable"))
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        vmid=vmid,
        action=AuditAction.firewall_connection_create,
        details=(
            f"Replaced published service on VM {vmid}: "
            f"{body.current.port}/{body.current.protocol} -> "
            f"{body.replacement.port}/{body.replacement.protocol} "
            f"mode={body.replacement.mode} domain={body.replacement.domain} "
            f"external_port={body.replacement.external_port}"
        ),
    )
    return service


@router.delete("/{vmid}/services", response_model=Message)
def unpublish_service(
    vmid: int,
    body: PublishedServiceRef,
    session: SessionDep,
    current_user: CurrentUser,
    _resource_info: ResourceInfoDep,
):
    """撤下一條對外服務（刪防火牆入站規則並清 NAT / 反向代理）"""
    check_firewall_access(vmid=vmid, current_user=current_user, session=session)
    firewall_service.unpublish_vm_service(vmid, body, session)
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        vmid=vmid,
        action=AuditAction.firewall_connection_delete,
        details=f"Unpublished service on VM {vmid}: {body.port}/{body.protocol}",
    )
    return Message(message=t("firewall.serviceUnpublished"))


@router.patch("/{vmid}/services/indexing", response_model=Message)
def set_service_indexing(
    vmid: int,
    body: PublishedServiceIndexingUpdate,
    session: SessionDep,
    current_user: CurrentUser,
    _resource_info: ResourceInfoDep,
) -> Message:
    """切換一條對外網址是否讓搜尋引擎收錄（只改 Gateway 的回應標頭，網址與 DNS 不動）"""
    check_firewall_access(vmid=vmid, current_user=current_user, session=session)
    try:
        reverse_proxy_service.set_rule_indexing(
            session, vmid, body.port, body.allow_indexing
        )
    except NotFoundError as e:
        raise HTTPException(status_code=404, detail=e.message)
    except BadRequestError as e:
        raise HTTPException(status_code=400, detail=e.message)
    except ProxmoxError as e:
        logger.error("VM %s: 切換收錄設定失敗: %s", vmid, e)
        raise HTTPException(status_code=502, detail=t("firewall.proxmox_unavailable"))
    audit_service.log_action(
        session=session,
        user_id=current_user.id,
        vmid=vmid,
        action=AuditAction.reverse_proxy_rule_update,
        details=(
            f"Set search indexing on VM {vmid}: {body.port}/tcp "
            f"allow_indexing={body.allow_indexing}"
        ),
    )
    return Message(message=t("firewall.serviceIndexingUpdated"))


@router.get("/{vmid}/options", response_model=FirewallOptionsPublic)
def get_options(
    vmid: int,
    resource_info: ResourceInfoDep,
):
    """取得 VM 防火牆選項（是否啟用、預設策略）

    用會拋錯的讀法：PVE 讀不到時回 502，不能回空 dict 套用預設值讓
    前端把讀取失敗當成「防火牆未啟用」。PVE 正常回空 dict（沒設定）
    時才套用預設值。
    """
    try:
        opts = firewall_service._read_firewall_options(
            resource_info["node"], vmid, resource_info["type"]
        )
    except ProxmoxError:
        raise
    except Exception as e:
        logger.error("VM %s: 取得防火牆選項失敗: %s", vmid, e)
        raise ProxmoxError(
            t("firewall.getOptionsFailed", resourceType=resource_info["type"], vmid=vmid)
        ) from e
    return FirewallOptionsPublic(
        enable=bool(opts.get("enable", False)),
        policy_in=opts.get("policy_in", "DROP"),
        policy_out=opts.get("policy_out", "ACCEPT"),
    )
