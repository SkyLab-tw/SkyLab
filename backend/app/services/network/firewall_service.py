"""防火牆服務 — 整合 Proxmox 防火牆 API 與圖形化拓撲管理。

設計原則：
- Proxmox 是防火牆規則的 source of truth
- DB 只儲存圖形佈局（節點座標）
- 由 SkyLab 管理的規則以 `SkyLab:` 前綴作為 comment 標記
- 預設策略：policy_in=DROP, policy_out=ACCEPT（只出不進）
- 防火牆一旦啟用不允許關閉
"""

import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from sqlmodel import Session, col, select

from app.core.authorizers import can_bypass_resource_ownership
from app.core.i18n import t
from app.exceptions import BadRequestError, NotFoundError, ProxmoxError
from app.infrastructure.proxmox import get_proxmox_api_for_node
from app.infrastructure.proxmox.operations import ResourceType
from app.models.reverse_proxy_rule import ReverseProxyRule
from app.models.teaching_class import TeachingClass
from app.models.user import User
from app.repositories import firewall_layout as layout_repo
from app.repositories import resource as resource_repo
from app.schemas.firewall import (
    PortSpec,
    PublishedService,
    PublishedServiceCreate,
    PublishedServiceRef,
    TopologyEdge,
    TopologyNode,
    TopologyResponse,
)
from app.services.network.publish_target_policy import assert_publishable_vm_ip
from app.services.proxmox import proxmox_service
from app.services.resource import access as resource_access
from app.services.resource import kind as resource_kind
from app.services.resource import live_ip
from app.utils.hostname import from_punycode_hostname

logger = logging.getLogger(__name__)

# 預設佈局位置（首次開啟時自動排列）
_DEFAULT_GATEWAY_X = 800.0
_DEFAULT_GATEWAY_Y = 300.0

# 拓撲圖同時對 PVE 發出的防火牆查詢數；即時 IP 另由 live_ip 的執行緒池查，
# 兩邊加起來不超過 proxmoxer 的 requests 連線池（預設 10 條）
_TOPOLOGY_PVE_WORKERS = 6

# SkyLab 管理規則的 comment 前綴
_CC_PREFIX = "SkyLab:"
_GATEWAY_COMMENT = f"{_CC_PREFIX}gateway:default"
_BLOCK_EXTRA_PREFIX = f"{_CC_PREFIX}block-extra:"
_GATEWAY_FULL_ACCESS_COMMENT = f"{_CC_PREFIX}gateway:full-access"
# 主系統（IP 管理設定的 platform_ip）→ 機器的 SSH，導師檢查要靠它連進機器
_PLATFORM_SSH_COMMENT = f"{_CC_PREFIX}platform:ssh"
_PLATFORM_SSH_PORT = "22"
# 專案改名（campus-cloud → SkyLab）前寫進機器的封鎖規則，只在清理時認得
_LEGACY_BLOCK_EXTRA_PREFIX = "campus-cloud:block-extra:"
_LEGACY_BLOCK_LOCAL = "campus-cloud:block-local-subnet"


# ─── Proxmox 防火牆 API 封裝 ─────────────────────────────────────────────────


def _firewall_api(node: str, vmid: int, resource_type: ResourceType):
    """回傳 VM/LXC 的 proxmoxer 防火牆端點"""
    proxmox = get_proxmox_api_for_node(node)
    if resource_type == "qemu":
        return proxmox.nodes(node).qemu(vmid).firewall
    return proxmox.nodes(node).lxc(vmid).firewall


def _upsert_marker_rule(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    *,
    dest: str,
    comment: str,
) -> str:
    """冪等地建立/更新一條 out-DROP 規則，以 comment 為唯一標記。

    位置由 block_rule_insert_pos 決定：一定要排在「不限目的的 out ACCEPT」
    （gateway:default）之前，否則先匹配先贏，DROP 永遠輪不到。

    回傳 'created' / 'updated' / 'skipped'。
    """
    try:
        rules = _firewall_api(node, vmid, resource_type).rules.get() or []
    except Exception as e:
        # 不可 silent fallback：拿不到現有規則就直接 raise，避免重複插入或覆蓋既有規則
        logger.error(
            "取得 %s/%s 防火牆規則失敗，無法安全 upsert (comment=%s): %s",
            node, vmid, comment, e,
        )
        raise ProxmoxError(
            t("firewall.getRulesFailed", resourceType=resource_type, vmid=vmid, error=e)
        ) from e
    existing = next(
        (r for r in rules if (r.get("comment") or "").strip() == comment), None
    )
    if existing is None:
        _firewall_api(node, vmid, resource_type).rules.post(
            type="out", action="DROP", dest=dest, enable=1, comment=comment,
            pos=block_rule_insert_pos(rules),
        )
        return "created"
    result = "skipped"
    if (existing.get("dest") or "") != dest:
        _firewall_api(node, vmid, resource_type).rules(existing.get("pos")).put(
            type="out", action="DROP", dest=dest, enable=1, comment=comment,
        )
        result = "updated"
    # 已經存在但被不限目的的 out ACCEPT 壓在下面：往上搬到它前面
    try:
        cur_pos = int(existing.get("pos"))
        target = block_rule_insert_pos(rules)
        if cur_pos > target:
            _firewall_api(node, vmid, resource_type).rules(cur_pos).put(
                moveto=target,
            )
            result = "updated"
    except Exception as e:
        logger.warning(
            "重排 %s/%s 規則 pos 失敗 (comment=%s)，封鎖可能未生效: %s",
            node, vmid, comment, e,
        )
    return result


def block_rule_insert_pos(rules: list[dict]) -> int:
    """封鎖用的 out-DROP 該放在哪個 pos（純函式）。

    PVE 規則先匹配先贏。gateway:default 是不限目的的 out ACCEPT，DROP 排在它
    後面就等於沒有；所以放在第一條這種 ACCEPT 的位置（把它往下擠）。指定了
    dest 的 out ACCEPT（拓撲連線、課程互通的白名單）不算，它們本來就該在前面。
    沒有這種 ACCEPT 時放最後即可。
    """
    unrestricted = [
        int(r["pos"])
        for r in rules
        if r.get("type") == "out"
        and str(r.get("action") or "").upper() == "ACCEPT"
        and not r.get("dest")
        and r.get("pos") is not None
    ]
    return min(unrestricted) if unrestricted else len(rules)


def enforce_block_rule_order(node: str, vmid: int, resource_type: ResourceType) -> int:
    """把被「不限目的的 out ACCEPT」壓在下面的封鎖規則搬回前面，回傳搬了幾條。

    PVE 新增規則不給 pos 會插在最上面，所以每次新增往 Internet 的出站 ACCEPT
    之後都要呼叫一次；失敗只記錄，不擋住呼叫端原本的操作。
    """
    moved = 0
    try:
        api = _firewall_api(node, vmid, resource_type)
        # 每搬一條 pos 都會變，重抓再找下一條；上限防止 API 行為異常時空轉
        for _ in range(32):
            rules = api.rules.get() or []
            target = block_rule_insert_pos(rules)
            misplaced = next(
                (
                    r for r in rules
                    if (r.get("comment") or "").strip().startswith(_BLOCK_EXTRA_PREFIX)
                    and int(r.get("pos") or 0) > target
                ),
                None,
            )
            if misplaced is None:
                break
            api.rules(misplaced["pos"]).put(moveto=target)
            moved += 1
    except Exception as e:
        logger.warning("VM %s: 重排封鎖規則失敗，封鎖可能未生效: %s", vmid, e)
    return moved


def is_stale_block_comment(comment: str, desired: set[str]) -> bool:
    """這條規則是不是該清掉的舊封鎖規則（純函式）。

    - 現行前綴 block-extra：不在目前設定裡的就是孤兒。
    - 專案改名前留下的 campus-cloud:block-extra:* 與 block-local-subnet：
      現行程式不認得也不會再更新。block-local-subnet 封的是整個實驗室子網，
      留著的話，機器一旦沒有 gateway:default 就會連不到其他機器。
    campus-cloud:block-proxmox-host 不動：它保護的是 PVE 主機，寧可多留。
    """
    if comment.startswith(_BLOCK_EXTRA_PREFIX):
        return comment not in desired
    return comment.startswith(_LEGACY_BLOCK_EXTRA_PREFIX) or comment == _LEGACY_BLOCK_LOCAL


def _extra_block_comment(dest: str) -> str:
    """為單條額外封鎖規則產生穩定 comment（含 dest 雜湊）。"""
    import hashlib
    digest = hashlib.sha1(dest.encode("utf-8")).hexdigest()[:8]
    return f"{_BLOCK_EXTRA_PREFIX}{digest}"


def _apply_extra_block_rules(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    targets: list[str],
) -> dict[str, list]:
    """為單一 VM/LXC 同步 extra block 規則：upsert 目標清單 + 清除孤兒。"""
    stats: dict[str, list] = {"created": [], "updated": [], "skipped": [], "deleted": [], "errors": []}
    desired = {_extra_block_comment(t): t for t in targets}
    try:
        rules = _firewall_api(node, vmid, resource_type).rules.get() or []
    except Exception as e:
        stats["errors"].append({"vmid": vmid, "error": f"list rules failed: {e}"})
        return stats

    # 清除不在 desired 內的孤兒規則。由後往前刪：刪掉一條後面的 pos 會往前遞補，
    # 由前往後刪會刪錯條。
    for r in sorted(rules, key=lambda x: int(x.get("pos") or 0), reverse=True):
        comment = (r.get("comment") or "").strip()
        if is_stale_block_comment(comment, set(desired)):
            try:
                _firewall_api(node, vmid, resource_type).rules(r.get("pos")).delete()
                stats["deleted"].append(comment)
            except Exception as e:
                stats["errors"].append({"vmid": vmid, "error": f"delete orphan {comment}: {e}"})

    # upsert desired 規則
    for comment, dest in desired.items():
        try:
            action = _upsert_marker_rule(
                node, vmid, resource_type, dest=dest, comment=comment,
            )
            stats[action].append(dest)
        except Exception as e:
            stats["errors"].append({"vmid": vmid, "dest": dest, "error": str(e)})
    return stats


def _platform_ssh_rule(platform_ip: str) -> dict[str, Any]:
    return {
        "type": "in",
        "action": "ACCEPT",
        "source": platform_ip,
        "proto": "tcp",
        "dport": _PLATFORM_SSH_PORT,
        "enable": 1,
        "comment": _PLATFORM_SSH_COMMENT,
    }


def _rule_matches(rule: dict[str, Any], desired: dict[str, Any]) -> bool:
    """PVE 回傳的規則欄位與期望值是否一致（PVE 會把數字回成字串或 int）。"""
    return all(
        str(rule.get(key) or "").strip().lower() == str(value).strip().lower()
        for key, value in desired.items()
    )


def _apply_platform_ssh_rule(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    platform_ip: str | None,
) -> str:
    """同步單台機器的「主系統 → SSH」入站 ACCEPT，回傳 created/updated/skipped/deleted。

    機器入站一律 policy_in=DROP，主系統（導師檢查）要 SSH 進來只能靠這一條。
    規則固定排在 pos 0：PVE 先匹配先贏，擁有者自己加的入站 DROP 不能蓋掉它。
    platform_ip 清空時把舊規則刪掉。讀不到現有規則就拋 ProxmoxError，
    不把「讀取失敗」當成「沒有規則」去重複建立。
    """
    api = _firewall_api(node, vmid, resource_type)
    rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
    existing = sorted(
        (r for r in rules if (r.get("comment") or "").strip() == _PLATFORM_SSH_COMMENT),
        key=lambda r: int(r.get("pos") or 0),
    )

    # 沒設主系統 IP 就全刪；有設只留第一條。由後往前刪，前面的 pos 才不會變。
    stale = existing if not platform_ip else existing[1:]
    for r in reversed(stale):
        api.rules(r.get("pos")).delete()
    if not platform_ip:
        return "deleted" if stale else "skipped"

    desired = _platform_ssh_rule(platform_ip)
    if not existing:
        api.rules.post(**desired, pos=0)
        return "created"

    result = "deleted" if stale else "skipped"
    current = existing[0]
    pos = int(current.get("pos") or 0)
    if not _rule_matches(current, desired):
        api.rules(pos).put(**desired)
        result = "updated"
    if pos != 0:
        api.rules(pos).put(moveto=0)
        result = "updated"
    return result


def ensure_platform_ssh_rule(
    session: Session, node: str, vmid: int, resource_type: ResourceType
) -> None:
    """機器開機時補上主系統 SSH 規則（沒設主系統 IP 就不動）。

    失敗只記 ERROR 不擋開機；管理員可以在 IP 管理重存設定整批重套。
    """
    from app.services.network import ip_management_service

    try:
        config = ip_management_service.get_subnet_config(session)
        platform_ip = config.platform_ip if config else None
        if not platform_ip:
            return
        _apply_platform_ssh_rule(node, vmid, resource_type, platform_ip)
    except Exception as e:
        logger.error("VM %s: 補上主系統 SSH 規則失敗，導師檢查會連不進來: %s", vmid, e)


def get_vm_firewall_rules(node: str, vmid: int, resource_type: ResourceType) -> list[dict]:
    """從 Proxmox 取得 VM 防火牆規則列表"""
    try:
        rules = _firewall_api(node, vmid, resource_type).rules.get()
        return rules or []
    except Exception as e:
        logger.warning(f"無法取得 VM {vmid} 防火牆規則: {e}")
        return []


def list_vm_firewall_rules_strict(
    node: str, vmid: int, resource_type: ResourceType
) -> list[dict]:
    """同 get_vm_firewall_rules，但讀不到時拋 ProxmoxError 而不是回空清單。

    給要依現有規則做差異同步的呼叫端用：把「讀取失敗」當成「沒有規則」會讓
    同步誤判而重複建立或漏刪規則。
    """
    try:
        rules = _firewall_api(node, vmid, resource_type).rules.get()
    except Exception as e:
        raise ProxmoxError(
            t(
                "firewall.getRulesFailed",
                resourceType=resource_type,
                vmid=vmid,
                error=e,
            )
        ) from e
    return rules or []


def create_rule(
    node: str, vmid: int, resource_type: ResourceType, rule: dict
) -> None:
    """在 Proxmox 建立防火牆規則"""
    try:
        _firewall_api(node, vmid, resource_type).rules.post(**rule)
    except Exception as e:
        raise ProxmoxError(t("firewall.createRuleFailed", error=e))


def update_rule(
    node: str, vmid: int, resource_type: ResourceType, pos: int, rule: dict
) -> None:
    """更新指定位置的防火牆規則"""
    try:
        _firewall_api(node, vmid, resource_type).rules(pos).put(**rule)
    except Exception as e:
        raise ProxmoxError(t("firewall.updateRuleFailed", pos=pos, error=e))


def delete_rule_by_pos(
    node: str, vmid: int, resource_type: ResourceType, pos: int
) -> None:
    """刪除指定位置的防火牆規則"""
    try:
        _firewall_api(node, vmid, resource_type).rules(pos).delete()
    except Exception as e:
        raise ProxmoxError(t("firewall.deleteRuleFailed", pos=pos, error=e))


def get_firewall_options(node: str, vmid: int, resource_type: ResourceType) -> dict:
    """取得 VM 防火牆選項（是否啟用、預設策略）"""
    try:
        return _firewall_api(node, vmid, resource_type).options.get()
    except Exception as e:
        logger.warning(f"無法取得 VM {vmid} 防火牆選項: {e}")
        return {}


def _set_firewall_options(
    node: str, vmid: int, resource_type: ResourceType, **options
) -> None:
    """設定 VM 防火牆選項"""
    try:
        _firewall_api(node, vmid, resource_type).options.put(**options)
    except Exception as e:
        raise ProxmoxError(t("firewall.setOptionsFailed", error=e))


# ─── 防火牆強制啟用 ────────────────────────────────────────────────────────────


def ensure_firewall_enabled(node: str, vmid: int, resource_type: ResourceType) -> None:
    """確保防火牆已啟用且入站仍為 DROP（VM 啟動時呼叫）。

    學生之間的隔離完全靠這兩件事：機器都在同一個 bridge、同一個 IP 子網，
    沒有 VLAN 隔離，擋下來的是每台自己的 policy_in=DROP。只檢查 enable
    不夠 —— 防火牆開著但 policy_in 被改成 ACCEPT 的話，這台就對整個實驗室
    子網敞開，拓樸的白名單也失去意義。

    policy_in 沒有值時代表沿用 PVE 預設（DROP），不需要處理。
    """
    try:
        opts = get_firewall_options(node, vmid, resource_type)
        fixes: dict[str, Any] = {}
        if not opts.get("enable"):
            fixes["enable"] = 1
        policy_in = opts.get("policy_in")
        if policy_in and str(policy_in).upper() != "DROP":
            fixes["policy_in"] = "DROP"
        if fixes:
            _set_firewall_options(node, vmid, resource_type, **fixes)
            logger.warning(f"VM {vmid}: 已回復防火牆設定 {fixes}")
    except Exception as e:
        logger.error(f"VM {vmid}: 確認防火牆啟用失敗: {e}")


def _load_subnet_settings() -> tuple[list[str], str | None, str | None]:
    """讀 IP 管理設定：(管理員設定的額外封鎖網段, Gateway VM IP, 主系統 IP)。"""
    from app.core.db import engine
    from app.services.network import ip_management_service

    with Session(engine) as s:
        subnet_config = ip_management_service.get_subnet_config(s)
        extra_blocks = ip_management_service.get_extra_blocked_subnets(subnet_config)
        gateway_vm_ip = subnet_config.gateway_vm_ip if subnet_config else None
        platform_ip = subnet_config.platform_ip if subnet_config else None
    return extra_blocks, gateway_vm_ip, platform_ip


def sync_extra_block_rules() -> dict:
    """掃描所有 pool 內 VM/LXC，同步管理員設定的額外封鎖網段規則（含孤兒清理），
    以及主系統 SSH 規則（主系統 IP 改了就改、清空就刪）。

    回傳 ``{"extra_blocks": {...}, "platform_ssh": {...}}`` 統計，``errors`` 逐台
    列出失敗原因；主系統 SSH 規則的失敗也併進 ``extra_blocks.errors``（帶
    ``platform-ssh:`` 前綴），管理員才看得到。連 PVE 機器清單都拿不到時也不拋出，
    而是記成一筆 ``vmid=None`` 的錯誤，呼叫端（PUT /ip-management/subnet）才能把
    「有機器沒套到」原封不動回給管理員。
    """
    from app.infrastructure.proxmox.operations import (
        list_all_resources,
    )

    extra_blocks, _gateway_vm_ip, platform_ip = _load_subnet_settings()
    # 清單是空的也要跑：管理員把網段全拿掉時，機器上的舊 DROP 得跟著清掉

    extra_aggregate: dict[str, list] = {
        "created": [], "updated": [], "skipped": [], "deleted": [], "errors": [],
    }
    platform_aggregate: dict[str, list[int]] = {
        "created": [], "updated": [], "skipped": [], "deleted": [],
    }

    try:
        targets = list_all_resources()
    except Exception as e:
        logger.error(f"block-extra 同步：無法取得 PVE 機器清單: {e}")
        targets = []
        extra_aggregate["errors"].append({"vmid": None, "error": str(e)})

    for r in targets:
        vmid = int(r["vmid"])
        node = r.get("node")
        rtype: ResourceType = "lxc" if r.get("type") == "lxc" else "qemu"
        if not node:
            continue
        try:
            sub = _apply_extra_block_rules(node, vmid, rtype, extra_blocks)
            for k in extra_aggregate:
                extra_aggregate[k].extend(sub.get(k, []))
        except Exception as e:
            extra_aggregate["errors"].append({"vmid": vmid, "error": str(e)})
        try:
            action = _apply_platform_ssh_rule(node, vmid, rtype, platform_ip)
            platform_aggregate[action].append(vmid)
        except Exception as e:
            extra_aggregate["errors"].append(
                {"vmid": vmid, "error": f"platform-ssh: {e}"}
            )

    logger.info(
        "block-extra 同步 -> targets=%s: created=%d updated=%d skipped=%d deleted=%d errors=%d",
        extra_blocks,
        len(extra_aggregate["created"]), len(extra_aggregate["updated"]),
        len(extra_aggregate["skipped"]), len(extra_aggregate["deleted"]),
        len(extra_aggregate["errors"]),
    )
    logger.info(
        "platform-ssh 同步 -> platform_ip=%s: created=%d updated=%d skipped=%d deleted=%d",
        platform_ip,
        len(platform_aggregate["created"]), len(platform_aggregate["updated"]),
        len(platform_aggregate["skipped"]), len(platform_aggregate["deleted"]),
    )
    return {
        "extra_blocks": {"targets": extra_blocks, **extra_aggregate},
        "platform_ssh": {"platform_ip": platform_ip, **platform_aggregate},
    }


def setup_default_rules(node: str, vmid: int, resource_type: ResourceType) -> None:
    """VM 建立後設定預設防火牆規則：
    - 啟用防火牆
    - policy_in=DROP（預設拒絕入站）
    - policy_out=ACCEPT（允許出站）
    - 套用管理員設定的額外封鎖網段（來自 IP 管理設定）
    - 新增預設出站 ACCEPT 規則作為往網關的 topology 標記
    - 有設主系統 IP 時放行主系統 → 機器的 SSH（導師檢查用）
    """
    try:
        # 啟用防火牆並設定預設策略
        _set_firewall_options(
            node, vmid, resource_type,
            enable=1,
            policy_in="DROP",
            policy_out="ACCEPT",
        )
        logger.info(f"VM {vmid}: 設定防火牆預設策略 in=DROP, out=ACCEPT")

        # 新增預設出站規則（作為圖形介面的「往網關」連線標記）
        gateway_rule = {
            "type": "out",
            "action": "ACCEPT",
            "enable": 1,
            "comment": _GATEWAY_COMMENT,
        }
        _firewall_api(node, vmid, resource_type).rules.post(**gateway_rule)
        logger.info(f"VM {vmid}: 已新增預設出站規則（往網關）")

        # 額外封鎖網段、Gateway VM IP、主系統 IP 都在 IP 管理設定裡，讀一次給下面用；
        # 讀不到就全部略過（非致命，與各步驟失敗時的處理一致）
        try:
            extra_blocks, gw_ip, platform_ip = _load_subnet_settings()
        except Exception as e:
            logger.error(
                f"VM {vmid}: 讀取 IP 管理設定失敗，略過額外封鎖網段、Gateway 全埠與主系統 SSH 規則: {e}"
            )
            extra_blocks, gw_ip, platform_ip = [], None, None

        # 套用管理員設定的額外封鎖網段（多筆）。一定要在 gateway:default 之後做：
        # 那條 ACCEPT 不限目的，DROP 得排在它前面才會生效，順序反過來就白寫了。
        if extra_blocks:
            try:
                sub = _apply_extra_block_rules(node, vmid, resource_type, extra_blocks)
                logger.info(
                    f"VM {vmid}: extra-block 規則 created={len(sub['created'])} "
                    f"updated={len(sub['updated'])} deleted={len(sub['deleted'])} "
                    f"errors={len(sub['errors'])}"
                )
            except Exception as e:
                logger.warning(
                    f"VM {vmid}: 套用額外封鎖網段規則失敗 (非致命): {e}"
                )

        # 新增 Gateway VM → VM 全埠 ACCEPT 規則（1-65535 TCP+UDP）
        if gw_ip:
            try:
                for proto in ("tcp", "udp"):
                    gw_access_rule = {
                        "type": "in",
                        "action": "ACCEPT",
                        "source": gw_ip,
                        "dport": "1:65535",
                        "proto": proto,
                        "enable": 1,
                        "comment": _GATEWAY_FULL_ACCESS_COMMENT,
                    }
                    _firewall_api(node, vmid, resource_type).rules.post(**gw_access_rule)
                logger.info(
                    f"VM {vmid}: 已新增 Gateway VM ({gw_ip}) → VM 全埠 ACCEPT 規則"
                )
            except Exception as gw_err:
                logger.warning(f"VM {vmid}: 新增 Gateway 全埠規則失敗（非致命）: {gw_err}")

        # 主系統 → VM 的 SSH（只開 22），排在最前面
        if platform_ip:
            try:
                _firewall_api(node, vmid, resource_type).rules.post(
                    **_platform_ssh_rule(platform_ip), pos=0
                )
                logger.info(f"VM {vmid}: 已新增主系統 ({platform_ip}) → VM SSH 規則")
            except Exception as ssh_err:
                logger.error(
                    f"VM {vmid}: 新增主系統 SSH 規則失敗，導師檢查會連不進來: {ssh_err}"
                )

    except Exception as e:
        logger.error(f"VM {vmid}: 設定防火牆預設規則失敗: {e}")
        raise ProxmoxError(t("firewall.setupDefaultRulesFailed", vmid=vmid, error=e))


# ─── 連線管理（高階 API）─────────────────────────────────────────────────────


def _get_vm_ip(vmid: int, session: object = None) -> str | None:
    """取得 VM 的 IP 位址。
    優先從 Proxmox 即時查詢；若 VM 離線則回退到 DB 快取。
    查詢成功時自動更新 DB 快取。
    """
    ip: str | None = None
    try:
        resource = proxmox_service.find_resource(vmid)
        node = resource["node"]
        resource_type = resource["type"]
        ip = proxmox_service.get_ip_address(node, vmid, resource_type)
    except Exception as e:
        logger.debug(
            "VM %s 即時取 IP 失敗，將回退到 DB 快取: %s", vmid, e
        )

    if session is None:
        return ip

    # 有即時 IP 就寫回快取；Proxmox 取不到就回退 DB 快取（DB 出錯會自行 rollback）
    return resource_repo.sync_ip_cache(session=session, vmid=vmid, live_ip=ip)  # type: ignore[arg-type]


def _get_publishable_vm_ip(vmid: int, session: object = None) -> str | None:
    """拿來寫進防火牆 source/dest 與 Gateway nginx 設定的 VM IP。

    與 ``_get_vm_ip``（顯示用）不同：平台有配發紀錄時一律以配發的 IP 為準，
    guest agent 回報的值只在沒有配發紀錄（手動建的機器）時才採用。VM 擁有者
    在 VM 裡把介面改成同學的位址，不能因此把規則或發布指到別台機器。
    """
    if session is not None:
        try:
            allocated = resource_repo.get_allocated_ip_address(session=session, vmid=vmid)  # type: ignore[arg-type]
        except Exception as e:
            logger.debug("VM %s 讀取 IP 配發紀錄失敗: %s", vmid, e)
            allocated = None
        if allocated:
            return allocated
    return _get_vm_ip(vmid, session)


# 協定與端口的範圍和 PortSpec 一致（協定小寫英數加連字號、最多 16 字，port 不超過
# 65535），VMID 最多 9 位數（PVE 的上限）：平台自己只寫得出這個範圍內的 comment。
# 範圍外的是手寫的，不當成平台的連線規則，否則建 PortSpec 時驗證失敗、整張拓撲圖
# 回 500。反過來，API 收的協定（含 ipv6-icmp 這種有連字號的、數字開頭的）都要讀得
# 回來，否則規則看不到也刪不掉。
_CC_PROTOCOL = r"[a-z0-9-]{1,16}"
_CC_MAX_PORT = 65535
_CC_BLOCK_EXTRA_COMMENT = re.compile(
    rf"{re.escape(_BLOCK_EXTRA_PREFIX)}[0-9a-f]{{8}}"
)
_CC_CONNECTION = re.compile(
    r"(?P<source>[0-9]{1,9}|gateway)->(?P<target>[0-9]{1,9}|gateway)"
    rf":(?:(?P<port>[0-9]{{1,5}})/)?(?P<protocol>{_CC_PROTOCOL})"
)
# The scope is opaque legacy data, not necessarily a UUID: the original
# parser and existing rules accept forms such as ``abc`` and ``c1``. Current
# producers write an eight-character UUID prefix, but must not invalidate them.
_CC_ENVIRONMENT_NETWORK = re.compile(
    r"SkyLab:(?:class|practice)-net:[^:]+:([0-9]{1,9})>([0-9]{1,9}):"
    r"([a-z][a-z0-9-]{0,15})(?:/([0-9]{1,5}))?"
)


def _parse_connection_comment(comment: str) -> dict | None:
    """解析 SkyLab 管理的規則 comment，回傳連線資訊。
    格式（有端口）:
      SkyLab:{src}->gateway:{port}/{proto}   → gateway_connection
      SkyLab:gateway->{tgt}:{port}/{proto}   → internet_connection
      SkyLab:{src}->{tgt}:{port}/{proto}     → connection
    格式（無端口，如 icmp/esp 等）:
      SkyLab:{src}->gateway:{proto}          → gateway_connection  (port=0)
      SkyLab:gateway->{tgt}:{proto}          → internet_connection (port=0)
      SkyLab:{src}->{tgt}:{proto}            → connection          (port=0)
    """
    if not comment or not comment.startswith(_CC_PREFIX):
        return None

    payload = comment[len(_CC_PREFIX):]

    # 往網關的預設規則
    if payload == "gateway:default":
        return {"type": "gateway_default"}

    match = _CC_CONNECTION.fullmatch(payload)
    if not match:
        return None
    source, target = match.group("source"), match.group("target")
    port = int(match.group("port") or 0)
    if port > _CC_MAX_PORT or source == target == "gateway":
        return None
    endpoint = {"port": port, "protocol": match.group("protocol")}
    if target == "gateway":
        return {"type": "gateway_connection", "source_vmid": int(source), **endpoint}
    if source == "gateway":
        return {"type": "internet_connection", "target_vmid": int(target), **endpoint}
    return {
        "type": "connection",
        "source_vmid": int(source),
        "target_vmid": int(target),
        **endpoint,
    }


def _parse_environment_network_comment(comment: str) -> dict | None:
    """Parse a course or quick-practice topology rule for the firewall graph.

    Managed environment rules use either ``SkyLab:class-net:...`` or
    ``SkyLab:practice-net:...``. Keep them separate from
    ``_parse_connection_comment`` because that parser is also used by the
    regular connection deletion path; template rules must only be changed
    through their source environment.
    """
    match = _CC_ENVIRONMENT_NETWORK.fullmatch(comment or "")
    if not match:
        return None
    if match.group(4) and int(match.group(4)) > _CC_MAX_PORT:
        return None
    return {
        "type": "connection",
        "source_vmid": int(match.group(1)),
        "target_vmid": int(match.group(2)),
        "protocol": match.group(3),
        "port": int(match.group(4)) if match.group(4) else 0,
        "topology_managed": True,
    }


def _parse_topology_comment(comment: str) -> dict | None:
    """Parse any SkyLab-managed rule that belongs in the topology graph."""
    return _parse_connection_comment(comment) or _parse_environment_network_comment(
        comment
    )


def is_reserved_comment(comment: str | None) -> bool:
    """Whether an existing comment uses the reserved prefix at position zero.

    Do not strip here: leading whitespace is not a platform marker and must
    remain an ordinary, manageable rule. New comments are checked separately
    by ``ensure_comment_not_reserved``.
    """
    return bool(comment and comment.startswith(_CC_PREFIX))


def is_recognized_managed_comment(comment: str | None) -> bool:
    """Recognize rules that a platform-owned management path can handle.

    The topology parser is intentionally strict so malformed legacy values
    cannot become invalid ``PortSpec`` objects. Platform-owned marker families
    are included separately because their sync paths can still remove or
    update them even when the topology parser does not recognize their payload.
    Other reserved-prefix comments are malformed/legacy and need an audited
    administrator recovery path instead of an indefinite managed lock.
    """
    if not is_reserved_comment(comment):
        return False
    assert comment is not None
    if _parse_topology_comment(comment) is not None:
        return True
    if comment in {_GATEWAY_FULL_ACCESS_COMMENT, _PLATFORM_SSH_COMMENT}:
        return True
    return _CC_BLOCK_EXTRA_COMMENT.fullmatch(comment) is not None


def ensure_comment_not_reserved(comment: str | None) -> None:
    """使用者自己寫的規則備註不可用平台保留的開頭。

    新規則不能自己帶這個保留開頭：平台會以它識別受管規則，使用者自行建立
    不可由連線介面認得的格式會永遠鎖住。既有格式不認得的 reserved comment
    只能由管理員經稽核 recovery 處理。先去掉前後空白再比，免得備註存進 PVE
    再讀回來時少了開頭的空白，變成保留的開頭。
    """
    if comment is not None and comment.strip().startswith(_CC_PREFIX):
        raise BadRequestError(t("firewall.commentPrefixReserved"))


def _make_connection_comment(
    source: int | str, target: int | str, port: int, protocol: str
) -> str:
    """產生連線規則的 comment（port=0 表示無端口協定）。

    ``source`` / ``target`` 是 VMID，或 ``"gateway"`` 代表 Internet 端
    （格式見 _parse_connection_comment）。
    """
    if port == 0:
        return f"{_CC_PREFIX}{source}->{target}:{protocol}"
    return f"{_CC_PREFIX}{source}->{target}:{port}/{protocol}"


def _make_rule_fields(port: int, protocol: str) -> dict:
    """產生 Proxmox 防火牆規則的 proto/dport 欄位（無端口協定省略 dport）"""
    fields: dict = {"proto": protocol}
    if port != 0:
        fields["dport"] = str(port)
    return fields


def _rollback_gateway_rules(
    session: object, vmid: int, nat_rules: list, proxy_rules: list
) -> None:
    """撤掉同一次建立連線中、前面幾個 port 已建好的 NAT 與反向代理（含 DNS）。

    只撤這次建的那幾條；撤不掉記 ERROR，讓原本的錯誤照常往外拋。
    """
    if not nat_rules and not proxy_rules:
        return
    from app.services.network import nat_service, reverse_proxy_service

    if nat_rules:
        try:
            nat_service.remove_nat_rules(session, nat_rules)
        except Exception:
            logger.exception(
                "rollback：VM %s 這次建立的 %s 條 NAT 規則撤除失敗",
                vmid,
                len(nat_rules),
            )
    if proxy_rules:
        try:
            reverse_proxy_service.remove_reverse_proxy_rules(session, proxy_rules)
        except Exception:
            logger.exception(
                "rollback：VM %s 這次建立的 %s 條網域規則撤除失敗",
                vmid,
                len(proxy_rules),
            )


def create_connection(
    source_vmid: int | None,
    target_vmid: int | None,
    ports: list[PortSpec],
    direction: str = "one_way",
    session: object = None,
) -> None:
    """建立 VM 間連線（或 VM 到網關，或 Internet 入站）。

    Internet 入站（source_vmid=None）：在 target VM 上建立入站允許規則。
      - 若 port_spec.external_port 有值，額外建立 DNAT 規則（需傳入 session）。
      - 多個 port 全有或全無：任一個失敗，這次已建立的防火牆規則、NAT、
        網域（含 DNS）一併撤掉。
    往網關（target_vmid=None）：在 source VM 上建立出站允許規則。
    VM 間連線：在 target VM 上建立入站允許規則，source 為 source VM 的 IP。
    雙向連線：同時在兩個 VM 上建立規則。
    """
    if not ports:
        raise BadRequestError(t("firewall.atLeastOnePortRequired"))
    if source_vmid is not None and source_vmid == target_vmid:
        # 自己連自己沒有意義，卻會在自己的規則表最前面留一條指定 dest 的
        # out ACCEPT，可拿來繞過管理員的封鎖網段
        raise BadRequestError(t("firewall.sourceAndTargetMustDiffer"))

    # ── Internet → VM（入站開放）────────────────────────────────────────────
    if source_vmid is None:
        if target_vmid is None:
            raise BadRequestError(t("firewall.sourceAndTargetCannotBothBeGateway"))
        try:
            tgt_resource = proxmox_service.find_resource(target_vmid)
        except NotFoundError:
            raise BadRequestError(t("firewall.targetVmNotFound", vmid=target_vmid))
        tgt_node = tgt_resource["node"]
        tgt_type = tgt_resource["type"]

        # 判斷是否需要 Gateway VM（有 external_port 或 domain 的情況）
        needs_gateway = any(
            (p.external_port is not None and p.port != 0)
            or (p.domain is not None and p.port != 0)
            for p in ports
        )
        if needs_gateway:
            if session is None:
                raise BadRequestError(t("firewall.dbSessionRequiredForPortForwarding"))
            from app.repositories import gateway_config as gw_repo
            gw_cfg = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
            if gw_cfg is None or not gw_cfg.host or not gw_cfg.encrypted_private_key:
                raise BadRequestError(
                    t("firewall.gatewayNotConfiguredForExternalAccess")
                )

        # 取得 VM IP（NAT / 反向代理規則需要）——在建立任何規則前先驗證
        if needs_gateway:
            tgt_ip = _get_publishable_vm_ip(target_vmid, session)
            if tgt_ip is None:
                raise BadRequestError(
                    t("firewall.targetVmNoIpForExternalAccess", vmid=target_vmid)
                )
        else:
            tgt_ip = None

        # 記錄已建立的防火牆規則 comment 與 Gateway 規則，供失敗時 rollback：
        # 一次多個 port 時要全有或全無，前面 port 建好的 NAT／網域（含 DNS）也要撤掉
        created_comments: list[str] = []
        created_nat_rules: list = []
        created_proxy_rules: list = []
        try:
            for port_spec in ports:
                comment = _make_connection_comment(
                    "gateway", target_vmid, port_spec.port, port_spec.protocol
                )
                rule = {
                    "type": "in",
                    "action": "ACCEPT",
                    **_make_rule_fields(port_spec.port, port_spec.protocol),
                    "enable": 1,
                    "comment": comment,
                }
                create_rule(tgt_node, target_vmid, tgt_type, rule)
                created_comments.append(comment)

                if port_spec.port == 0 or session is None:
                    continue

                domain = port_spec.domain
                enable_https = port_spec.enable_https

                if domain:
                    # 🌐 反向代理（nginx http）
                    from app.services.network import (
                        reverse_proxy_service,
                    )
                    created_proxy_rules.append(
                        reverse_proxy_service.apply_reverse_proxy_rule_for_domain(
                            session=session,
                            vmid=target_vmid,
                            vm_ip=tgt_ip,
                            domain=domain,
                            internal_port=port_spec.port,
                            enable_https=enable_https,
                            allow_indexing=port_spec.allow_indexing,
                        )
                    )
                elif port_spec.external_port is not None:
                    # 🔌 Port 轉發（nginx stream）
                    from app.services.network import nat_service
                    created_nat_rules.append(
                        nat_service.apply_nat_rule(
                            session=session,
                            vmid=target_vmid,
                            vm_ip=tgt_ip,
                            external_port=port_spec.external_port,
                            internal_port=port_spec.port,
                            protocol=port_spec.protocol,
                        )
                    )
                # else: 🔓 僅開放防火牆，不需額外操作
        except Exception:
            # 回退：先撤掉前面 port 已上線的 Gateway 規則（失敗那個 port 自己會收回），
            # 再刪除已建立的 Proxmox 防火牆規則
            _rollback_gateway_rules(
                session, target_vmid, created_nat_rules, created_proxy_rules
            )
            if created_comments:
                try:
                    existing = get_vm_firewall_rules(tgt_node, target_vmid, tgt_type)
                    comment_set = set(created_comments)
                    to_delete = sorted(
                        [r["pos"] for r in existing if r.get("comment") in comment_set],
                        reverse=True,
                    )
                    for pos in to_delete:
                        try:
                            delete_rule_by_pos(tgt_node, target_vmid, tgt_type, pos)
                        except Exception as rb_err:
                            logger.warning(f"rollback 刪除規則 pos={pos} 失敗: {rb_err}")
                except Exception as rb_err:
                    logger.warning(f"rollback 取得規則列表失敗: {rb_err}")
            raise
        return

    try:
        src_resource = proxmox_service.find_resource(source_vmid)
    except NotFoundError:
        raise BadRequestError(t("firewall.sourceVmNotFound", vmid=source_vmid))

    src_node = src_resource["node"]
    src_type = src_resource["type"]

    # ── VM → Gateway（出站上網，含還原 gateway:default marker）──────────────
    if target_vmid is None:
        # 若 gateway:default marker 不存在則補建
        existing = get_vm_firewall_rules(src_node, source_vmid, src_type)
        has_default = any(
            r.get("comment") == _GATEWAY_COMMENT for r in existing
        )
        if not has_default:
            create_rule(src_node, source_vmid, src_type, {
                "type": "out",
                "action": "ACCEPT",
                "enable": 1,
                "comment": _GATEWAY_COMMENT,
            })
        for port_spec in ports:
            comment = _make_connection_comment(
                source_vmid, "gateway", port_spec.port, port_spec.protocol
            )
            rule = {
                "type": "out",
                "action": "ACCEPT",
                **_make_rule_fields(port_spec.port, port_spec.protocol),
                "enable": 1,
                "comment": comment,
            }
            create_rule(src_node, source_vmid, src_type, rule)
        # 上面新增的出站 ACCEPT 都不限目的，會插在最上面蓋掉封鎖網段的 DROP
        enforce_block_rule_order(src_node, source_vmid, src_type)
        return

    # ── VM → VM ─────────────────────────────────────────────────────────────
    src_ip = _get_publishable_vm_ip(source_vmid, session)
    if not src_ip:
        raise BadRequestError(
            t("firewall.sourceVmNoIp", vmid=source_vmid)
        )

    try:
        tgt_resource = proxmox_service.find_resource(target_vmid)
    except NotFoundError:
        raise BadRequestError(t("firewall.targetVmNotFound", vmid=target_vmid))

    tgt_node = tgt_resource["node"]
    tgt_type = tgt_resource["type"]

    tgt_ip = _get_publishable_vm_ip(target_vmid, session)
    if not tgt_ip:
        raise BadRequestError(
            t("firewall.targetVmNoIp", vmid=target_vmid)
        )

    # 兩端 IP 都會寫進對方的規則，和對外發布一樣要驗：不可是節點／網關，
    # 也不可指到封鎖網段或別台機器（拓撲連線以前沒做這道檢查）
    if session is not None:
        assert_publishable_vm_ip(session, src_ip, vmid=source_vmid)
        assert_publishable_vm_ip(session, tgt_ip, vmid=target_vmid)

    def _out_accept_pos(node: str, vmid: int, resource_type: ResourceType) -> int:
        # 指定 dest 的 out ACCEPT 要排在 gateway:default 之前才有效，但不能
        # 用固定 pos 0 蓋過管理員的封鎖網段 DROP
        return block_rule_insert_pos(get_vm_firewall_rules(node, vmid, resource_type))

    for port_spec in ports:
        comment_fwd = _make_connection_comment(source_vmid, target_vmid, port_spec.port, port_spec.protocol)
        rule_fields = _make_rule_fields(port_spec.port, port_spec.protocol)

        # 在目標 VM 建立入站允許規則
        create_rule(tgt_node, target_vmid, tgt_type, {
            "type": "in",
            "action": "ACCEPT",
            "source": src_ip,
            **rule_fields,
            "enable": 1,
            "comment": comment_fwd,
        })

        # 在來源 VM 建立出站允許規則（依 block_rule_insert_pos 放在不限目的的
        # gateway:default ACCEPT 之前，但不蓋過管理員的封鎖網段 DROP）
        create_rule(src_node, source_vmid, src_type, {
            "type": "out",
            "action": "ACCEPT",
            "pos": _out_accept_pos(src_node, source_vmid, src_type),
            "dest": tgt_ip,
            **rule_fields,
            "enable": 1,
            "comment": comment_fwd,
        })

        if direction == "bidirectional":
            comment_rev = _make_connection_comment(target_vmid, source_vmid, port_spec.port, port_spec.protocol)

            # 在來源 VM 建立反向入站規則
            create_rule(src_node, source_vmid, src_type, {
                "type": "in",
                "action": "ACCEPT",
                "source": tgt_ip,
                **rule_fields,
                "enable": 1,
                "comment": comment_rev,
            })

            # 在目標 VM 建立反向出站規則（位置同上，依 block_rule_insert_pos）
            create_rule(tgt_node, target_vmid, tgt_type, {
                "type": "out",
                "action": "ACCEPT",
                "pos": _out_accept_pos(tgt_node, target_vmid, tgt_type),
                "dest": src_ip,
                **rule_fields,
                "enable": 1,
                "comment": comment_rev,
            })


def delete_connection(
    source_vmid: int | None,
    target_vmid: int | None,
    ports: list[PortSpec] | None = None,
    session: object = None,
) -> None:
    """刪除 VM 間連線（透過 comment 前綴識別 SkyLab 管理的規則）。
    從最高 pos 開始刪除，避免 pos 位移問題。
    Internet→VM 時同步清理 NAT DB 記錄並更新 Gateway 上的 nginx 設定。
    """
    # ── Internet → VM 入站規則刪除 ─────────────────────────────────────────
    if source_vmid is None:
        if target_vmid is None:
            return
        try:
            tgt_resource = proxmox_service.find_resource(target_vmid)
        except NotFoundError:
            return
        _delete_matching_rules(
            node=tgt_resource["node"],
            vmid=target_vmid,
            resource_type=tgt_resource["type"],
            source_vmid=None,
            target_vmid=target_vmid,
            ports=ports,
        )
        # 同步清理 Gateway 規則（nginx stream + http）
        if session is not None:
            from app.services.network import (
                nat_service,
                reverse_proxy_service,
            )
            if ports is None:
                nat_service.remove_nat_rules_for_vmid(session, target_vmid)
                reverse_proxy_service.remove_reverse_proxy_rules_for_vmid(session, target_vmid)
            else:
                for port_spec in ports:
                    nat_service.remove_nat_rules_by_internal_port(
                        session, target_vmid, port_spec.port, port_spec.protocol
                    )
                    # 反向代理只有 TCP：撤下同 port 的 UDP 服務不可連帶刪掉網站
                    if port_spec.protocol == "tcp":
                        reverse_proxy_service.remove_reverse_proxy_rules_by_internal_port(
                            session, target_vmid, port_spec.port
                        )
        return

    # 決定要在哪個 VM 上刪除規則
    if target_vmid is None:
        # 刪除往網關的規則（在 source VM 的 out 規則）
        try:
            src_resource = proxmox_service.find_resource(source_vmid)
        except NotFoundError:
            return
        _delete_matching_rules(
            node=src_resource["node"],
            vmid=source_vmid,
            resource_type=src_resource["type"],
            source_vmid=source_vmid,
            target_vmid=None,
            ports=ports,
        )
    else:
        # VM-to-VM：刪除雙方所有相關規則（IN/OUT 四條，含雙向）
        try:
            tgt_resource = proxmox_service.find_resource(target_vmid)
        except NotFoundError:
            return
        try:
            src_resource = proxmox_service.find_resource(source_vmid)
        except NotFoundError:
            return

        # src→tgt：target 的 IN + source 的 OUT
        _delete_matching_rules(
            node=tgt_resource["node"], vmid=target_vmid,
            resource_type=tgt_resource["type"],
            source_vmid=source_vmid, target_vmid=target_vmid, ports=ports,
        )
        try:
            _delete_matching_rules(
                node=src_resource["node"], vmid=source_vmid,
                resource_type=src_resource["type"],
                source_vmid=source_vmid, target_vmid=target_vmid, ports=ports,
            )
        except Exception as e:
            logger.warning(
                "刪除 src=%s→tgt=%s OUT 規則失敗 (best-effort): %s",
                source_vmid, target_vmid, e,
            )

        # tgt→src（雙向反向）：source 的 IN + target 的 OUT
        try:
            _delete_matching_rules(
                node=src_resource["node"], vmid=source_vmid,
                resource_type=src_resource["type"],
                source_vmid=target_vmid, target_vmid=source_vmid, ports=ports,
            )
        except Exception as e:
            logger.warning(
                "刪除 tgt=%s→src=%s IN 規則失敗 (best-effort): %s",
                target_vmid, source_vmid, e,
            )
        try:
            _delete_matching_rules(
                node=tgt_resource["node"], vmid=target_vmid,
                resource_type=tgt_resource["type"],
                source_vmid=target_vmid, target_vmid=source_vmid, ports=ports,
            )
        except Exception as e:
            logger.warning(
                "刪除 tgt=%s→src=%s OUT 規則失敗 (best-effort): %s",
                target_vmid, source_vmid, e,
            )


def _matches_ports(parsed: dict, ports: list[PortSpec] | None) -> bool:
    """``ports`` 為 None 代表不限 port；否則任一個 port／協定對得上就算符合。"""
    if ports is None:
        return True
    return any(
        parsed.get("port") == spec.port and parsed.get("protocol") == spec.protocol
        for spec in ports
    )


def _delete_matching_rules(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    source_vmid: int | None,
    target_vmid: int | None,
    ports: list[PortSpec] | None,
) -> None:
    """刪除符合條件的 SkyLab 管理規則（從最高 pos 開始）"""
    rules = get_vm_firewall_rules(node, vmid, resource_type)

    # 找到要刪除的規則 pos（從高到低排序）
    to_delete = []
    for rule in rules:
        comment = rule.get("comment", "") or ""
        parsed = _parse_connection_comment(comment)
        if not parsed:
            continue

        if source_vmid is None and target_vmid is not None:
            # 刪除 internet→VM 入站規則
            if (
                parsed["type"] == "internet_connection"
                and parsed.get("target_vmid") == target_vmid
                and _matches_ports(parsed, ports)
            ):
                to_delete.append(rule["pos"])
        elif target_vmid is None:
            # 匹配往網關的規則：不限 port 時連 gateway_default 一起刪，
            # 指定 port 時只刪對應的 gateway_connection
            if parsed["type"] == "gateway_default":
                if ports is None:
                    to_delete.append(rule["pos"])
            elif (
                parsed["type"] == "gateway_connection"
                and parsed.get("source_vmid") == source_vmid
                and _matches_ports(parsed, ports)
            ):
                to_delete.append(rule["pos"])
        else:
            # 匹配 VM 間連線規則
            if (
                parsed.get("source_vmid") == source_vmid
                and parsed.get("target_vmid") == target_vmid
                and _matches_ports(parsed, ports)
            ):
                to_delete.append(rule["pos"])

    # 從最大 pos 開始刪除（避免位移）
    for pos in sorted(set(to_delete), reverse=True):
        try:
            delete_rule_by_pos(node, vmid, resource_type, pos)
        except Exception as e:
            logger.warning(f"刪除規則 pos={pos} 失敗: {e}")


# ─── 拓撲資料聚合 ─────────────────────────────────────────────────────────────


def _add_edge_port(edge: TopologyEdge, port: int, protocol: str) -> None:
    # VM 間連線的同一個 comment 同時寫在目標的入站與來源的出站規則上，
    # 兩台都看得到時會讀到兩次，同一條 edge 上的 port 只列一次
    if any(p.port == port and p.protocol == protocol for p in edge.ports):
        return
    edge.ports.append(PortSpec(port=port, protocol=protocol))


def get_connections_from_rules(vmids: list[int]) -> list[TopologyEdge]:
    """從 VM 的防火牆規則中解析出 SkyLab 管理的連線（edges）"""
    rules_by_vmid: dict[int, list[dict]] = {}
    for vmid in vmids:
        try:
            resource = proxmox_service.find_resource(vmid)
            rules_by_vmid[vmid] = get_vm_firewall_rules(
                resource["node"], vmid, resource["type"]
            )
        except Exception as e:
            logger.warning(
                "讀取 VMID=%s 防火牆規則失敗，拓撲圖將略過該節點連線: %s",
                vmid, e,
            )
    return _edges_from_rules(rules_by_vmid)


def _edges_from_rules(rules_by_vmid: dict[int, list[dict]]) -> list[TopologyEdge]:
    """把各 VM 已讀到的防火牆規則解析成 SkyLab 管理的連線（edges）。"""
    edges: dict[str, TopologyEdge] = {}

    for vmid, rules in rules_by_vmid.items():
        for rule in rules:
            comment = rule.get("comment", "") or ""
            parsed = _parse_topology_comment(comment)
            if not parsed:
                continue

            if parsed["type"] == "gateway_default":
                # 預設網關規則（無特定 port）
                edge_key = f"{vmid}->None"
                if edge_key not in edges:
                    edges[edge_key] = TopologyEdge(
                        source_vmid=vmid,
                        target_vmid=None,
                        ports=[],
                        direction="one_way",
                    )
            elif parsed["type"] == "gateway_connection":
                # 有特定 port 的往網關規則
                src = parsed["source_vmid"]
                port = parsed["port"]
                proto = parsed["protocol"]
                edge_key = f"{src}->None"
                if edge_key not in edges:
                    edges[edge_key] = TopologyEdge(
                        source_vmid=src,
                        target_vmid=None,
                        ports=[],
                        direction="one_way",
                    )
                _add_edge_port(edges[edge_key], port, proto)
            elif parsed["type"] == "internet_connection":
                tgt = parsed["target_vmid"]
                port = parsed["port"]
                proto = parsed["protocol"]
                edge_key = f"None->{tgt}"
                if edge_key not in edges:
                    edges[edge_key] = TopologyEdge(
                        source_vmid=None,
                        target_vmid=tgt,
                        ports=[],
                        direction="one_way",
                    )
                _add_edge_port(edges[edge_key], port, proto)
            elif parsed["type"] == "connection":
                src = parsed["source_vmid"]
                tgt = parsed["target_vmid"]
                port = parsed["port"]
                proto = parsed["protocol"]
                edge_key = f"{src}->{tgt}"
                if edge_key not in edges:
                    edges[edge_key] = TopologyEdge(
                        source_vmid=src,
                        target_vmid=tgt,
                        ports=[],
                        direction="one_way",
                    )
                if parsed.get("topology_managed"):
                    edges[edge_key].topology_managed = True
                _add_edge_port(edges[edge_key], port, proto)

    return list(edges.values())


def _enrich_edges_from_db(
    edges: list[TopologyEdge], session: Session
) -> None:
    """將 Internet→VM edge 中的 port specs 充實 DB 資訊。
    - NatRule → 填入 external_port
    - ReverseProxyRule → 填入 domain + enable_https + allow_indexing
    """
    from app.repositories import nat_rule as nat_repo
    from app.repositories import reverse_proxy as rp_repo

    # 只處理 Internet→VM edges（source_vmid=None）
    inbound_edges = [e for e in edges if e.source_vmid is None and e.target_vmid is not None]
    if not inbound_edges:
        return

    # 一次載入所有相關 VM 的 NAT / Reverse Proxy 規則
    vmids = {e.target_vmid for e in inbound_edges}
    nat_rules = nat_repo.list_rules_by_vmids(session, list(vmids))
    rp_rules = rp_repo.list_rules_by_vmids(session, list(vmids))

    # 建立快查 dict：(vmid, internal_port, protocol) → NatRule
    nat_lookup: dict[tuple[int, int, str], object] = {}
    for r in nat_rules:
        if r.vmid in vmids:
            nat_lookup[(r.vmid, r.internal_port, r.protocol)] = r

    # 建立快查 dict：(vmid, internal_port) → ReverseProxyRule
    rp_lookup: dict[tuple[int, int], ReverseProxyRule] = {}
    for proxy_rule in rp_rules:
        if proxy_rule.vmid in vmids:
            rp_lookup[(proxy_rule.vmid, proxy_rule.internal_port)] = proxy_rule

    # 充實 port specs
    for edge in inbound_edges:
        tgt = edge.target_vmid
        for port_spec in edge.ports:
            # 先查 reverse proxy（只有 TCP，同 port 的 UDP 服務不是網域）
            rp_rule = (
                rp_lookup.get((tgt, port_spec.port))
                if port_spec.protocol == "tcp"
                else None
            )
            if rp_rule:
                port_spec.domain = rp_rule.domain
                port_spec.enable_https = rp_rule.enable_https
                port_spec.allow_indexing = rp_rule.allow_indexing
                continue

            # 再查 NAT
            nat_key = (tgt, port_spec.port, port_spec.protocol)
            nat_rule = nat_lookup.get(nat_key)
            if nat_rule:
                port_spec.external_port = nat_rule.external_port


def _describe_resource_origins(
    *, session: Session, resources: list[Any], viewer_id: Any
) -> tuple[dict[Any, str], dict[Any, str]]:
    """批次查出節點要標示的班級名稱與擁有者名稱（不是自己的機器才帶擁有者）。"""
    class_ids = {r.teaching_class_id for r in resources if r.teaching_class_id}
    owner_ids = {r.user_id for r in resources if r.user_id != viewer_id}
    class_names: dict[Any, str] = {}
    owner_names: dict[Any, str] = {}
    if class_ids:
        class_stmt = select(TeachingClass.id, TeachingClass.name).where(
            col(TeachingClass.id).in_(list(class_ids))
        )
        class_names = dict(session.exec(class_stmt).all())
    if owner_ids:
        owner_stmt = select(User.id, User.full_name, User.email).where(
            col(User.id).in_(list(owner_ids))
        )
        owner_names = {
            uid: (full_name or email)
            for uid, full_name, email in session.exec(owner_stmt).all()
        }
    return class_names, owner_names


def _internet_node(x: float, y: float) -> TopologyNode:
    """拓撲圖上代表 Internet／網關的節點（vmid=None）。"""
    return TopologyNode(
        vmid=None,
        name="Internet",
        node_type="gateway",
        status="online",
        ip_address=None,
        firewall_enabled=True,
        position_x=x,
        position_y=y,
    )


def _pve_resources_for(vmids: list[int]) -> dict[int, dict]:
    """一次列出所有連線的 pool 資源，回傳 vmid → cluster/resources 條目。

    跨連線撞號的 VMID 與 find_resource 一樣不猜，直接略過。
    """
    matches: dict[int, list[dict]] = {}
    for entry in proxmox_service.list_all_resources():
        if entry.get("vmid") is not None:
            matches.setdefault(int(entry["vmid"]), []).append(entry)

    found: dict[int, dict] = {}
    for vmid in vmids:
        entries = matches.get(vmid, [])
        if len(entries) == 1:
            found[vmid] = entries[0]
        elif not entries:
            logger.warning("拓撲圖跳過 VMID=%s（無法在 Proxmox 找到資源）", vmid)
        else:
            logger.warning(
                "拓撲圖跳過 VMID=%s（同時出現在多個 Proxmox 連線: %s）",
                vmid,
                ", ".join(str(e.get("node")) for e in entries),
            )
    return found


def _probe_topology_vm(resource: dict) -> tuple[bool, list[dict]]:
    """查一台 VM 的防火牆是否啟用與規則；失敗一律降級不拋。

    只碰 PVE、不碰 DB session，才能丟到執行緒池平行跑。即時 IP 不在這裡查：
    guest agent 沒回應的機器一台要卡 3 秒，交給 live_ip 限時處理。
    """
    vmid = int(resource["vmid"])
    node = resource["node"]
    resource_type = resource["type"]

    firewall_enabled = False
    try:
        opts = get_firewall_options(node, vmid, resource_type)
        firewall_enabled = bool(opts.get("enable", False))
    except Exception as e:
        logger.debug(
            "拓撲圖 VMID=%s 防火牆狀態查詢失敗（將顯示為 disabled）: %s", vmid, e
        )

    return firewall_enabled, get_vm_firewall_rules(node, vmid, resource_type)


def _probe_topology_vms(
    resources: list[dict],
) -> dict[int, tuple[bool, list[dict]]]:
    """平行查多台 VM 的防火牆狀態（每台 2 次 PVE 呼叫，串行時幾十台就會逾時）。"""
    if not resources:
        return {}
    workers = min(_TOPOLOGY_PVE_WORKERS, len(resources))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fw-topology") as pool:
        results = pool.map(_probe_topology_vm, resources)
        return {
            int(resource["vmid"]): result
            for resource, result in zip(resources, results, strict=True)
        }


def get_topology(user: User, session: Session) -> TopologyResponse:
    """取得使用者的防火牆拓撲（節點 + 連線）

    可見範圍（resource_access.list_reachable_resources）：
    - admin: 所有 VM
    - 老師: 自己的 VM + 自己班級底下所有學生機器（可管理）
    - 學生: 自己的 VM，其中課堂機唯讀（can_manage=False）
    """
    reachable = resource_access.list_reachable_resources(session=session, user=user)
    owned_class_ids = resource_access.list_owned_teaching_class_ids(
        session=session, user=user
    )
    target_vmids = [r.vmid for r in reachable]
    resource_by_vmid = {r.vmid: r for r in reachable}
    class_names, owner_names = _describe_resource_origins(
        session=session, resources=reachable, viewer_id=user.id
    )
    kinds = resource_kind.classify_many(session, reachable)

    # 取得使用者的佈局記錄
    layout_records = layout_repo.get_layout(session=session, user_id=user.id)
    layout_map: dict[str, tuple[float, float]] = {}
    for rec in layout_records:
        key = f"{rec.vmid}:{rec.node_type}"
        layout_map[key] = (rec.position_x, rec.position_y)

    # 建立節點清單
    nodes: list[TopologyNode] = []

    # 自動排列起始位置
    col_x = 100.0
    row_y_step = 120.0

    # 整份叢集清單只抓一次；逐台 find_resource 每次都會重抓整個
    # /cluster/resources，機器一多光這步就要上百次 PVE 呼叫
    pve_resources = _pve_resources_for(target_vmids)
    present = [vmid for vmid in target_vmids if vmid in pve_resources]
    present_resources = [pve_resources[vmid] for vmid in present]
    # 即時 IP 先送出去查，讀防火牆的同時在背景跑，期限內沒回的這次用快取
    live_ip_batch = live_ip.start_live_ip_probes(
        present_resources, proxmox_service.get_ip_address
    )
    probes = _probe_topology_vms(present_resources)
    live_ips = live_ip_batch.collect()
    # 有即時 IP 就寫回快取（獨立短交易），否則回退 DB 快取或分配紀錄
    ips = resource_repo.sync_ip_cache_many(
        session=session, live_ips={vmid: live_ips.get(vmid) for vmid in present}
    )
    rules_by_vmid: dict[int, list[dict]] = {}

    for i, vmid in enumerate(target_vmids):
        resource = pve_resources.get(vmid)
        if resource is None:
            continue
        firewall_enabled, rules_by_vmid[vmid] = probes[vmid]

        node_name = from_punycode_hostname(resource.get("name", f"VM-{vmid}"))
        status = resource.get("status", "unknown")
        ip_address = ips.get(vmid)

        layout_key = f"{vmid}:vm"
        if layout_key in layout_map:
            px, py = layout_map[layout_key]
        else:
            px = col_x
            py = 100.0 + i * row_y_step

        db_resource = resource_by_vmid[vmid]
        machine_kind = kinds.get(vmid, "personal")
        nodes.append(
            TopologyNode(
                vmid=vmid,
                name=node_name,
                node_type="vm",
                vm_type=resource.get("type", "qemu"),
                status=status,
                ip_address=ip_address,
                firewall_enabled=firewall_enabled,
                position_x=px,
                position_y=py,
                can_manage=(
                    machine_kind != "quick_practice"
                    and resource_access.can_manage_resource(
                        resource=db_resource,
                        user=user,
                        owned_class_ids=owned_class_ids,
                    )
                ),
                owner_name=owner_names.get(db_resource.user_id),
                teaching_class_name=class_names.get(db_resource.teaching_class_id),
                machine_kind=machine_kind,  # type: ignore[arg-type]
                class_relation=resource_kind.class_relation_for(  # type: ignore[arg-type]
                    db_resource, viewer_id=user.id, owned_class_ids=owned_class_ids
                ),
            )
        )

    # 新增網關節點
    gw_key = "None:gateway"
    gw_x, gw_y = layout_map.get(gw_key, (_DEFAULT_GATEWAY_X, _DEFAULT_GATEWAY_Y))
    nodes.append(_internet_node(gw_x, gw_y))

    # 解析連線並充實 DB 資訊（external_port / domain）
    edges = _edges_from_rules(rules_by_vmid)
    _enrich_edges_from_db(edges, session)

    return TopologyResponse(nodes=nodes, edges=edges)


# ─── 單台 VM：對外服務與迷你拓撲 ──────────────────────────────────────────────


def _service_url(domain: str | None, enable_https: bool) -> str | None:
    if not domain:
        return None
    scheme = "https" if enable_https else "http"
    return f"{scheme}://{domain}"


def _service_from_spec(
    spec: PortSpec, *, firewall_rule_present: bool
) -> PublishedService:
    if spec.domain:
        mode = "domain"
    elif spec.external_port is not None:
        mode = "port_forward"
    else:
        mode = "firewall_only"
    return PublishedService(
        port=spec.port,
        protocol=spec.protocol,
        mode=mode,
        domain=spec.domain,
        enable_https=spec.enable_https,
        allow_indexing=bool(spec.domain) and spec.allow_indexing,
        external_port=spec.external_port,
        url=_service_url(spec.domain, spec.enable_https),
        firewall_rule_present=firewall_rule_present,
    )


def list_vm_published_services(
    vmid: int, session: Session
) -> list[PublishedService]:
    """列出這台 VM 的所有 Internet 入站發布（對外網址 / port 轉發 / 僅開放）。

    以 Proxmox 上 ``SkyLab:gateway->{vmid}`` 規則為主；DB 裡有反向代理或
    NAT 紀錄但 Proxmox 上找不到對應規則的（例如舊版反向代理頁直接建的網址），
    也一併列出並標記 ``firewall_rule_present=False``，讓使用者看得到、刪得掉。
    """
    from app.repositories import nat_rule as nat_repo
    from app.repositories import reverse_proxy as rp_repo

    edges = get_connections_from_rules([vmid])
    _enrich_edges_from_db(edges, session)

    services: list[PublishedService] = []
    seen: set[tuple[int, str]] = set()
    for edge in edges:
        if edge.source_vmid is not None or edge.target_vmid != vmid:
            continue
        for spec in edge.ports:
            key = (spec.port, spec.protocol)
            if key in seen:
                continue
            seen.add(key)
            services.append(_service_from_spec(spec, firewall_rule_present=True))

    for rp_rule in rp_repo.list_rules_by_vmid(session, vmid):
        key = (rp_rule.internal_port, "tcp")
        if key in seen:
            continue
        seen.add(key)
        services.append(
            _service_from_spec(
                PortSpec(
                    port=rp_rule.internal_port,
                    protocol="tcp",
                    domain=rp_rule.domain,
                    enable_https=rp_rule.enable_https,
                    allow_indexing=rp_rule.allow_indexing,
                ),
                firewall_rule_present=False,
            )
        )

    for nat_rule in nat_repo.list_rules_by_vmid(session, vmid):
        key = (nat_rule.internal_port, nat_rule.protocol)
        if key in seen:
            continue
        seen.add(key)
        services.append(
            _service_from_spec(
                PortSpec(
                    port=nat_rule.internal_port,
                    protocol=nat_rule.protocol,
                    external_port=nat_rule.external_port,
                ),
                firewall_rule_present=False,
            )
        )

    services.sort(key=lambda s: (s.port, s.protocol))
    return services


def publish_vm_service(
    vmid: int, data: PublishedServiceCreate, session: Session
) -> PublishedService:
    """發布一條對外服務：走 ``create_connection``（先開防火牆，再套 NAT / 反向代理）。"""
    existing = {
        (s.port, s.protocol) for s in list_vm_published_services(vmid, session)
    }
    if (data.port, data.protocol) in existing:
        raise BadRequestError(
            t(
                "firewall.servicePortAlreadyPublished",
                port=data.port,
                protocol=data.protocol,
            )
        )
    if data.mode == "domain" and data.domain:
        from app.services.network import reverse_proxy_service

        reverse_proxy_service.assert_domain_available(session, data.domain)
    spec = data.to_port_spec()
    create_connection(
        source_vmid=None, target_vmid=vmid, ports=[spec], session=session
    )
    return _service_from_spec(spec, firewall_rule_present=True)


def unpublish_vm_service(
    vmid: int, ref: PublishedServiceRef, session: Session
) -> None:
    """撤下一條對外服務：刪 Proxmox 入站規則並清 NAT / 反向代理紀錄。"""
    delete_connection(
        source_vmid=None,
        target_vmid=vmid,
        ports=[PortSpec(port=ref.port, protocol=ref.protocol)],
        session=session,
    )


def replace_vm_service(
    vmid: int,
    current: PublishedServiceRef,
    replacement: PublishedServiceCreate,
    session: Session,
) -> PublishedService:
    """換掉一條服務的發布方式：先撤下舊的，再依新設定發布。

    新設定能先檢查的（對外 port 是否可用、網域是否被占用）都在撤下舊的之前
    檢查；發布新設定仍失敗時，把原本的服務發布回去，不讓一次失敗的編輯
    把原本好好的服務弄丟。
    """
    existing = {
        (s.port, s.protocol): s for s in list_vm_published_services(vmid, session)
    }
    old_service = existing.get((current.port, current.protocol))
    if old_service is None:
        raise NotFoundError(
            t("firewall.serviceNotFound", port=current.port, protocol=current.protocol)
        )
    same_port = (current.port, current.protocol) == (
        replacement.port,
        replacement.protocol,
    )
    if not same_port and (replacement.port, replacement.protocol) in existing:
        raise BadRequestError(
            t(
                "firewall.servicePortAlreadyPublished",
                port=replacement.port,
                protocol=replacement.protocol,
            )
        )
    if replacement.mode == "domain" and replacement.domain:
        from app.repositories import reverse_proxy as rp_repo
        from app.services.network import reverse_proxy_service

        # 同一條服務沿用原本網域時，不能把自己的紀錄算成衝突
        own_rule = next(
            (
                r
                for r in rp_repo.list_rules_by_vmid(session, vmid)
                if r.internal_port == current.port
                and r.domain == replacement.domain
            ),
            None,
        )
        reverse_proxy_service.assert_domain_available(
            session,
            replacement.domain,
            exclude_rule_id=own_rule.id if own_rule else None,
        )
    if replacement.mode == "port_forward" and replacement.external_port is not None:
        # 沿用原本的對外 port 時，那筆紀錄撤下後就會釋出，不算衝突
        keeps_own_port = (
            old_service.external_port == replacement.external_port
            and old_service.protocol == replacement.protocol
        )
        if not keeps_own_port:
            from app.services.network import nat_service

            nat_service.check_port_available(
                replacement.external_port, replacement.protocol, session
            )

    old_spec = PortSpec(
        port=old_service.port,
        protocol=old_service.protocol,
        external_port=old_service.external_port,
        domain=old_service.domain,
        enable_https=old_service.enable_https,
        allow_indexing=old_service.allow_indexing,
    )
    unpublish_vm_service(vmid, current, session)
    spec = replacement.to_port_spec()
    try:
        create_connection(
            source_vmid=None, target_vmid=vmid, ports=[spec], session=session
        )
    except Exception:
        try:
            create_connection(
                source_vmid=None, target_vmid=vmid, ports=[old_spec], session=session
            )
        except Exception:
            logger.exception(
                "VM %s 的服務 %s/%s 換新設定失敗，還原原本的發布也失敗",
                vmid,
                old_service.port,
                old_service.protocol,
            )
        raise
    return _service_from_spec(spec, firewall_rule_present=True)


def _topology_node_for_vm(
    vmid: int,
    resource: dict,
    session: Session | None,
    *,
    x: float,
    y: float,
    with_details: bool,
) -> TopologyNode:
    ip_address: str | None = None
    firewall_enabled = False
    if with_details:
        try:
            ip_address = _get_vm_ip(vmid, session)
        except Exception as e:  # pragma: no cover - 防禦性
            logger.debug("VMID=%s IP 查詢失敗: %s", vmid, e)
        try:
            opts = get_firewall_options(resource["node"], vmid, resource["type"])
            firewall_enabled = bool(opts.get("enable", False))
        except Exception as e:
            logger.debug("VMID=%s 防火牆狀態查詢失敗: %s", vmid, e)
    return TopologyNode(
        vmid=vmid,
        name=from_punycode_hostname(resource.get("name", f"VM-{vmid}")),
        node_type="vm",
        vm_type=resource.get("type", "qemu"),
        status=resource.get("status", "unknown"),
        ip_address=ip_address,
        firewall_enabled=firewall_enabled,
        position_x=x,
        position_y=y,
    )


_MINI_PEER_X = 0.0
_MINI_CENTER_X = 340.0
_MINI_GATEWAY_X = 680.0
_MINI_ROW_H = 110.0


def _mark_manageable_nodes(
    nodes: list[TopologyNode], session: Session, user: User
) -> None:
    """迷你拓撲的每台機器標上「這個人能不能管它的防火牆」。

    規則與完整拓撲（get_topology）一致：快速練習機不能管，其餘看
    resource_access.can_manage_resource。連線要寫兩端的規則，另一端是別人的機器時
    前端據此不給拉線、不給刪線，不必等送出才吃 403。
    """
    vm_nodes = [node for node in nodes if node.vmid is not None]
    if not vm_nodes:
        return
    rows = resource_repo.get_resources_by_vmids(
        session=session, vmids=[node.vmid for node in vm_nodes]
    )
    owned_class_ids = resource_access.list_owned_teaching_class_ids(
        session=session, user=user
    )
    kinds = resource_kind.classify_many(session, list(rows.values()))
    # 資源回收桶裡的機器資源列也查不到，但它不是平台外建的：誰都不能動
    trashed_vmids = resource_repo.trashed_vmids(session=session)
    for node in vm_nodes:
        row = rows.get(node.vmid)
        # 沒有 Resource 列的機器（平台外建的）只有管理員能動
        node.can_manage = (
            can_bypass_resource_ownership(user) and node.vmid not in trashed_vmids
            if row is None
            else kinds.get(node.vmid) != "quick_practice"
            and resource_access.can_manage_resource(
                resource=row, user=user, owned_class_ids=owned_class_ids
            )
        )


def get_vm_topology(
    vmid: int, session: Session, user: User | None = None
) -> TopologyResponse:
    """以單台 VM 為中心的迷你拓撲：這台 VM、Internet 節點、有連線關係的其他 VM。

    只讀這台 VM 自己的防火牆規則：VM 對 VM 的連線在雙方都會留下同一組
    ``SkyLab:{src}->{tgt}`` 註解，所以從單邊就能還原所有跟它有關的連線。
    給了 user 就把每台機器標上 can_manage（這個人能不能改它的防火牆）。
    """
    resource = proxmox_service.find_resource(vmid)
    edges = get_connections_from_rules([vmid])
    _enrich_edges_from_db(edges, session)

    peer_vmids = sorted(
        {
            v
            for edge in edges
            for v in (edge.source_vmid, edge.target_vmid)
            if v is not None and v != vmid
        }
    )

    nodes: list[TopologyNode] = []
    known: set[int | None] = {None, vmid}
    for i, peer in enumerate(peer_vmids):
        try:
            peer_resource = proxmox_service.find_resource(peer)
        except Exception as e:
            logger.debug("迷你拓撲略過 VMID=%s（找不到資源）: %s", peer, e)
            continue
        nodes.append(
            _topology_node_for_vm(
                peer,
                peer_resource,
                session,
                x=_MINI_PEER_X,
                y=40.0 + i * _MINI_ROW_H,
                with_details=False,
            )
        )
        known.add(peer)

    rows = max(len(peer_vmids), 1)
    center_y = 40.0 + (rows - 1) * _MINI_ROW_H / 2
    nodes.append(
        _topology_node_for_vm(
            vmid,
            resource,
            session,
            x=_MINI_CENTER_X,
            y=center_y,
            with_details=True,
        )
    )
    nodes.append(_internet_node(_MINI_GATEWAY_X, center_y))
    if user is not None:
        _mark_manageable_nodes(nodes, session, user)

    visible_edges = [
        edge
        for edge in edges
        if edge.source_vmid in known and edge.target_vmid in known
    ]
    return TopologyResponse(nodes=nodes, edges=visible_edges)
