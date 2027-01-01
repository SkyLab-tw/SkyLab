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
import uuid
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from typing import Any

from sqlalchemy import text
from sqlmodel import Session, col, select

from app.core.authorizers import can_bypass_resource_ownership
from app.core.i18n import t
from app.core.permissions import is_admin
from app.exceptions import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    ProxmoxError,
)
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
from app.services.network import block_rule_policy, ip_filter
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
_BLOCK_EXTRA_PREFIX = block_rule_policy.BLOCK_EXTRA_PREFIX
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


def _post_rule_then_move(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    fields: dict,
    *,
    target_of: Callable[[list[dict]], int],
) -> None:
    """新增一條規則，並把它搬到 ``target_of`` 算出的最終位置。

    PVE 的 ``create_rule`` 不讀 ``pos``，一律插在最上面，所以只能先新增、
    重讀規則找到剛建的那條，再用 ``moveto`` 搬。往下搬時 ``moveto`` 是「插到
    原本那個索引的規則前面」，實際落在 ``moveto - 1``，要用目標位置加一；
    往上搬則 ``moveto`` 就是目標位置。重讀不到、找不到或搬不動就拋
    ``ProxmoxError``，不把「插在最上面」當成已排好。
    """
    comment = str(fields.get("comment") or "").strip()
    try:
        _firewall_api(node, vmid, resource_type).rules.post(**fields)
    except Exception as e:
        logger.error("VM %s: 建立防火牆規則失敗: %s", vmid, e)
        raise ProxmoxError(t("firewall.createRuleFailed")) from e
    after = list_vm_firewall_rules_strict(node, vmid, resource_type)
    created_index = next(
        (
            i
            for i, r in enumerate(after)
            if (r.get("comment") or "").strip() == comment
        ),
        None,
    )
    if created_index is None or after[created_index].get("pos") is None:
        logger.error(
            "VM %s: 新增規則後重讀找不到 comment=%s 的規則，無法搬到目標位置",
            vmid,
            comment,
        )
        raise ProxmoxError(
            t("firewall.getRulesFailed", resourceType=resource_type, vmid=vmid)
        )
    cur_pos = int(after[created_index]["pos"])
    others = [
        {**r, "pos": i}
        for i, r in enumerate(
            r for j, r in enumerate(after) if j != created_index
        )
    ]
    target = target_of(others)
    if cur_pos == target:
        return
    moveto = target + 1 if cur_pos < target else target
    try:
        _firewall_api(node, vmid, resource_type).rules(cur_pos).put(
            moveto=moveto, **_digest_field(after[created_index])
        )
    except Exception as e:
        logger.error(
            "VM %s: 新增規則後搬到 pos %s 失敗 (comment=%s): %s",
            vmid,
            target,
            comment,
            e,
        )
        raise ProxmoxError(t("firewall.updateRuleFailed", pos=cur_pos)) from e


def _insert_pos_for_block(rules: list[dict], dest: str) -> int:
    """新封鎖 DROP 的位置：要排在會蓋過它的 out ACCEPT 前面。

    不限目的與非平台管理的 ACCEPT 一律算數；平台連線與管理員例外雖然是
    受信任的，但目的和這條封鎖重疊時也算數——封鎖是剛新增的，較早的例外
    不能蓋過它。目的不重疊的受信任放行排在前面不影響封鎖，原地不動。
    """
    pseudo_block = [{"comment": _BLOCK_EXTRA_PREFIX, "dest": dest}]
    shadowing = [
        int(r["pos"])
        for r in rules
        if r.get("pos") is not None
        and block_rule_policy.is_out_accept(r)
        and (
            not r.get("dest")
            or not _is_trusted_accept(r)
            or block_rule_policy.may_overlap_blocks(
                str(r.get("dest") or ""), pseudo_block
            )
        )
    ]
    return min(shadowing) if shadowing else len(rules)


def _upsert_marker_rule(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    *,
    dest: str,
    comment: str,
) -> str:
    """冪等地建立/更新一條 out-DROP 規則，以 comment 為唯一標記。

    位置由 block_rule_insert_pos 決定：一定要排在會蓋過它的 out ACCEPT
    （gateway:default、使用者自己寫的放行）之前，否則先匹配先贏，DROP 永遠輪不到。
    同一條規則被改成別的動作或停用時也一併改回來。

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
            t("firewall.getRulesFailed", resourceType=resource_type, vmid=vmid)
        ) from e
    existing = next(
        (r for r in rules if (r.get("comment") or "").strip() == comment), None
    )
    if existing is None:
        # PVE 新增一律插在最上面、忽略 pos：新增後重讀再用 moveto 搬到
        # 目標位置，搬不動就拋錯而不是回報 created
        _post_rule_then_move(
            node,
            vmid,
            resource_type,
            {
                "type": "out",
                "action": "DROP",
                "dest": dest,
                "enable": 1,
                "comment": comment,
            },
            target_of=lambda others: _insert_pos_for_block(others, dest),
        )
        return "created"
    result = "skipped"
    if (
        (existing.get("dest") or "") != dest
        or existing.get("type") != "out"
        or str(existing.get("action") or "").upper() != "DROP"
        or not block_rule_policy.is_enabled(existing)
    ):
        _firewall_api(node, vmid, resource_type).rules(existing.get("pos")).put(
            type="out",
            action="DROP",
            dest=dest,
            enable=1,
            comment=comment,
            **_digest_field(existing),
        )
        result = "updated"
    # 已經存在但被會蓋過它的 out ACCEPT 壓在下面：往上搬到它前面
    # 搬不動就拋 ProxmoxError，讓 _apply_extra_block_rules 收進 errors 回報
    # 管理員，不可只記 warning 還回 skipped／updated
    # 前面 PUT 過的話 digest 已作廢：重讀規則表、重新找這條再帶新 digest 搬，
    # 免得依過期位置把遞補上來的別條搬走
    fresh_rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
    current = next(
        (r for r in fresh_rules if (r.get("comment") or "").strip() == comment),
        None,
    )
    if current is None:
        logger.error(
            "重排 %s/%s 規則 pos 失敗 (comment=%s)，重讀後找不到這條規則",
            node, vmid, comment,
        )
        raise ProxmoxError(
            t("firewall.getRulesFailed", resourceType=resource_type, vmid=vmid)
        )
    try:
        cur_pos = int(current.get("pos"))
    except (TypeError, ValueError) as e:
        logger.error(
            "重排 %s/%s 規則 pos 失敗 (comment=%s)，既有規則沒有 pos: %s",
            node, vmid, comment, e,
        )
        raise ProxmoxError(
            t("firewall.getRulesFailed", resourceType=resource_type, vmid=vmid)
        ) from e
    target = block_rule_insert_pos(fresh_rules)
    if cur_pos > target:
        try:
            _firewall_api(node, vmid, resource_type).rules(cur_pos).put(
                moveto=target, **_digest_field(current)
            )
        except Exception as e:
            logger.error(
                "重排 %s/%s 規則 pos 失敗 (comment=%s)，封鎖可能未生效: %s",
                node, vmid, comment, e,
            )
            raise ProxmoxError(t("firewall.updateRuleFailed", pos=cur_pos)) from e
        result = "updated"
    return result


def block_rule_insert_pos(rules: list[dict]) -> int:
    """封鎖用的 out-DROP 該放在哪個 pos（純函式）。

    PVE 規則先匹配先贏，DROP 排在會蓋過它的 out ACCEPT 後面就等於沒有；所以放在
    第一條這種 ACCEPT 的位置（把它往下擠）。沒有這種 ACCEPT 時放最後即可。
    哪些 ACCEPT 算數見 ``_may_shadow_blocks``。
    """
    shadowing = [
        int(r["pos"])
        for r in rules
        if r.get("pos") is not None and _may_shadow_blocks(r)
    ]
    return min(shadowing) if shadowing else len(rules)


def _may_shadow_blocks(rule: dict) -> bool:
    """這條規則排在封鎖 DROP 前面時會不會讓封鎖失效（純函式）。

    不限目的的 out ACCEPT（gateway:default、只開特定埠的往網關規則）一定會。
    指定了 dest 的只信任兩種，它們本來就該在前面：平台建立的機器間連線（拓撲、
    課程互通），以及管理員明確放行的例外。其餘是機器擁有者自己寫的，dest 可以
    直接填封鎖網段，一律要排到 DROP 後面。
    """
    return block_rule_policy.is_out_accept(rule) and not _is_trusted_accept(rule)


def _is_trusted_accept(rule: Mapping[str, Any]) -> bool:
    """可以排在封鎖 DROP 前面的 out ACCEPT：管理員的例外、平台建立的機器間連線。"""
    if not block_rule_policy.is_out_accept(rule) or not rule.get("dest"):
        return False
    comment = str(rule.get("comment") or "")
    if block_rule_policy.is_admin_allow_comment(comment):
        return True
    parsed = _parse_topology_comment(comment)
    return parsed is not None and parsed["type"] == "connection"


def _lift_shadowed_blocks(
    node: str, vmid: int, resource_type: ResourceType
) -> list[str]:
    """把被 out ACCEPT 壓在下面的封鎖規則搬回前面，回傳搬了哪幾條（comment）。

    可信任的放行（管理員的例外、平台連線）原本排在封鎖規則前面的，會跟著一起搬，
    不會因為重排就被封鎖蓋掉。失敗只記錄，不擋住呼叫端原本的操作。
    """
    moved: list[str] = []
    try:
        api = _firewall_api(node, vmid, resource_type)
        steps = 0
        while True:
            # 每搬一條 pos 都會變，重抓再找下一條
            rules = api.rules.get() or []
            move = block_rule_policy.next_block_lift(
                rules, block_rule_insert_pos(rules), _is_trusted_accept
            )
            if move is None:
                break
            # 每條規則最多搬一次；超過就是有人同時在改（或 API 行為異常），不要空轉
            if steps >= len(rules):
                logger.warning("VM %s: 封鎖規則重排不完，封鎖可能未生效", vmid)
                break
            steps += 1
            pos, target = move
            lifted = next(r for r in rules if int(r["pos"]) == pos)
            api.rules(pos).put(moveto=target, **_digest_field(lifted))
            if block_rule_policy.is_block_rule(lifted):
                moved.append(str(lifted["comment"]).strip())
    except Exception as e:
        logger.warning("VM %s: 重排封鎖規則失敗，封鎖可能未生效: %s", vmid, e)
    return moved


def enforce_block_rule_order(node: str, vmid: int, resource_type: ResourceType) -> int:
    """把機器上原本就有的錯誤順序修回來，回傳搬了幾條封鎖規則。

    新增出站 ACCEPT 一律走 ``create_rule_behind_blocks``，不靠這裡補救。
    """
    return len(_lift_shadowed_blocks(node, vmid, resource_type))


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


def _delete_stale_block_rules(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    initial_rules: list[dict],
    desired: set[str],
) -> tuple[list[str], list[dict]]:
    """刪掉不在 ``desired`` 內的孤兒封鎖規則，回傳 (已刪 comment, 錯誤)。

    每刪一條就重讀規則表再挑下一條，並帶讀清單當下的 digest：PVE 的 digest
    是整份規則表的雜湊，刪一條之後舊 digest 就作廢，沿用舊清單與舊 pos 刪
    下一條會刪到遞補上來的別條規則。刪失敗的記進錯誤並跳過它，繼續處理
    其他孤兒；規則表在途中被別人改過時 PVE 會拒絕帶 digest 的刪除。
    """
    api = _firewall_api(node, vmid, resource_type)
    deleted: list[str] = []
    errors: list[dict] = []
    attempted: set[tuple[int, str]] = set()
    rules = initial_rules
    while True:
        stale = [
            r
            for r in sorted(rules, key=lambda x: int(x.get("pos") or 0), reverse=True)
            if is_stale_block_comment((r.get("comment") or "").strip(), desired)
            and (int(r.get("pos") or 0), (r.get("comment") or "").strip())
            not in attempted
        ]
        if not stale:
            return deleted, errors
        rule = stale[0]
        pos = int(rule.get("pos") or 0)
        comment = (rule.get("comment") or "").strip()
        attempted.add((pos, comment))
        try:
            api.rules(pos).delete(**_digest_field(rule))
        except Exception as e:
            errors.append({"vmid": vmid, "error": f"delete orphan {comment}: {e}"})
            continue
        deleted.append(comment)
        try:
            rules = api.rules.get() or []
        except Exception as e:
            errors.append({"vmid": vmid, "error": f"list rules failed: {e}"})
            return deleted, errors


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
    # 由前往後刪會刪錯條；每刪一條就重讀並帶 digest（見 _delete_stale_block_rules）。
    deleted, orphan_errors = _delete_stale_block_rules(
        node, vmid, resource_type, rules, set(desired)
    )
    stats["deleted"].extend(deleted)
    stats["errors"].extend(orphan_errors)

    # 先整份依原本的順序排好，再逐條 upsert：_upsert_marker_rule 一次只看一條，由它
    # 來搬的話會跳過排在中間的管理員例外與平台連線，讓它們失效
    lifted = _lift_shadowed_blocks(node, vmid, resource_type)

    # upsert desired 規則
    for comment, dest in desired.items():
        try:
            action = _upsert_marker_rule(
                node, vmid, resource_type, dest=dest, comment=comment,
            )
            if action == "skipped" and comment in lifted:
                action = "updated"
            stats[action].append(dest)
        except Exception as e:
            stats["errors"].append({"vmid": vmid, "dest": dest, "error": str(e)})
    return stats


def _require_extra_block_rules(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    targets: list[str],
) -> None:
    """套用額外封鎖網段；有任何一筆沒套上就拋 ProxmoxError。"""
    if not targets:
        return
    stats = _apply_extra_block_rules(node, vmid, resource_type, targets)
    if stats["errors"]:
        raise ProxmoxError(
            f"VM {vmid}: extra-block rules not fully applied: {stats['errors']}"
        )
    logger.info(
        "VM %s: extra-block 規則 created=%s updated=%s deleted=%s",
        vmid,
        len(stats["created"]),
        len(stats["updated"]),
        len(stats["deleted"]),
    )


def ensure_blocked_subnets(node: str, vmid: int, resource_type: ResourceType) -> None:
    """確認管理員的封鎖網段都在這台機器上，缺的補上；補不上就拋例外。

    給認領既有機器用：建機行程可能在寫完第一條預設規則、還沒寫封鎖網段時中斷，
    只看「有沒有規則」分不出來。
    """
    extra_blocks, _gateway_vm_ip, _platform_ip = _load_subnet_settings()
    _require_extra_block_rules(node, vmid, resource_type, extra_blocks)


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

    def _matching(rules: list[dict]) -> list[dict]:
        return sorted(
            (
                r
                for r in rules
                if (r.get("comment") or "").strip() == _PLATFORM_SSH_COMMENT
            ),
            key=lambda r: int(r.get("pos") or 0),
        )

    if not platform_ip:
        # 逐條重讀、帶 digest 刪：刪一條後舊 digest 就作廢，沿用舊 pos
        # 會刪到遞補上來的別條規則
        deleted = delete_picked_rules(
            node,
            vmid,
            resource_type,
            lambda rules: _matching(rules)[-1] if _matching(rules) else None,
        )
        return "deleted" if deleted else "skipped"

    # 有設只留 pos 最小的一條；重複的用 delete_picked_rules 逐條重讀刪除
    duplicates_deleted = delete_picked_rules(
        node,
        vmid,
        resource_type,
        lambda rules: (
            _matching(rules)[-1] if len(_matching(rules)) > 1 else None
        ),
    )
    # 刪過重複（或一開始就沒有）之後重讀：後面 PUT／moveto 只能帶新讀到的 digest
    existing = _matching(list_vm_firewall_rules_strict(node, vmid, resource_type))
    if not existing:
        api.rules.post(**_platform_ssh_rule(platform_ip), pos=0)
        return "created"

    desired = _platform_ssh_rule(platform_ip)
    result = "deleted" if duplicates_deleted else "skipped"
    current = existing[0]
    if not _rule_matches(current, desired):
        api.rules(int(current.get("pos") or 0)).put(
            **desired, **_digest_field(current)
        )
        result = "updated"
        # PUT 會讓整份規則表的 digest 作廢，搬移前重讀再找這條
        existing = _matching(
            list_vm_firewall_rules_strict(node, vmid, resource_type)
        )
        if not existing:
            logger.error(
                "VM %s: 更新主系統 SSH 規則後重讀找不到 comment=%s 的規則",
                vmid,
                _PLATFORM_SSH_COMMENT,
            )
            raise ProxmoxError(
                t("firewall.getRulesFailed", resourceType=resource_type, vmid=vmid)
            )
        current = existing[0]
    pos = int(current.get("pos") or 0)
    if pos != 0:
        api.rules(pos).put(moveto=0, **_digest_field(current))
        result = "updated"
    return result


def _gateway_full_access_rule(gateway_ip: str, proto: str) -> dict[str, Any]:
    return {
        "type": "in",
        "action": "ACCEPT",
        "source": gateway_ip,
        "dport": "1:65535",
        "proto": proto,
        "enable": 1,
        "comment": _GATEWAY_FULL_ACCESS_COMMENT,
    }


def _apply_gateway_full_access_rule(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    gateway_ip: str | None,
) -> str:
    """同步單台機器的「Gateway → 全埠 ACCEPT」規則，回傳 created/updated/skipped/deleted。

    建機時寫入的規則 source 是當時的 Gateway VM IP，Gateway 換 IP 後既有機器
    必須跟著改，否則經 Gateway SNAT 進來的流量會被 policy_in=DROP 擋下。
    每個協定只留一條、source 改了就更新、重複的刪掉；gateway_ip 清空時
    把舊規則全刪。讀不到現有規則就拋 ProxmoxError，不把「讀取失敗」當成
    「沒有規則」去重複建立。
    """
    api = _firewall_api(node, vmid, resource_type)

    def _matching(rules: list[dict]) -> list[dict]:
        return sorted(
            (
                r
                for r in rules
                if (r.get("comment") or "").strip() == _GATEWAY_FULL_ACCESS_COMMENT
            ),
            key=lambda r: int(r.get("pos") or 0),
        )

    if not gateway_ip:
        # 逐條重讀、帶 digest 刪：刪一條後舊 digest 就作廢，沿用舊 pos
        # 會刪到遞補上來的別條規則
        deleted = delete_picked_rules(
            node,
            vmid,
            resource_type,
            lambda rules: _matching(rules)[-1] if _matching(rules) else None,
        )
        return "deleted" if deleted else "skipped"

    def _stale(rules: list[dict]) -> list[dict]:
        # 未知協定的與重複的（同協定只留 pos 最小的一條）都刪
        seen: set[str] = set()
        stale: list[dict] = []
        for r in _matching(rules):
            proto = str(r.get("proto") or "").lower()
            if proto not in ("tcp", "udp") or proto in seen:
                stale.append(r)
            else:
                seen.add(proto)
        return stale

    # 先逐條重讀刪掉重複與未知協定：刪一條後舊 digest 就作廢，
    # 不能沿用刪之前的清單與 pos
    deleted = delete_picked_rules(
        node,
        vmid,
        resource_type,
        lambda rules: _stale(rules)[-1] if _stale(rules) else None,
    )

    created = updated = False
    for proto in ("tcp", "udp"):
        # 每個協定都重讀規則表再挑這條：前一個協定的 PUT 或 POST 都會讓
        # 整份規則表的 digest 作廢，舊清單的 pos 與 digest 都不能沿用
        current = next(
            (
                r
                for r in _matching(
                    list_vm_firewall_rules_strict(node, vmid, resource_type)
                )
                if str(r.get("proto") or "").lower() == proto
            ),
            None,
        )
        desired = _gateway_full_access_rule(gateway_ip, proto)
        if current is None:
            api.rules.post(**desired)
            created = True
            continue
        if not _rule_matches(current, desired):
            api.rules(int(current.get("pos") or 0)).put(
                **desired, **_digest_field(current)
            )
            updated = True
    if created:
        return "created"
    if updated:
        return "updated"
    return "deleted" if deleted else "skipped"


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
        logger.error("VM %s: 取得防火牆規則失敗: %s", vmid, e)
        raise ProxmoxError(
            t("firewall.getRulesFailed", resourceType=resource_type, vmid=vmid)
        ) from e
    return rules or []


def create_rule(
    node: str, vmid: int, resource_type: ResourceType, rule: dict
) -> None:
    """在 Proxmox 建立防火牆規則"""
    try:
        _firewall_api(node, vmid, resource_type).rules.post(**rule)
    except Exception as e:
        logger.error("VM %s: 建立防火牆規則失敗: %s", vmid, e)
        raise ProxmoxError(t("firewall.createRuleFailed")) from e


def update_rule(
    node: str, vmid: int, resource_type: ResourceType, pos: int, rule: dict
) -> None:
    """更新指定位置的防火牆規則"""
    try:
        _firewall_api(node, vmid, resource_type).rules(pos).put(**rule)
    except Exception as e:
        logger.error("VM %s: 更新防火牆規則 pos %s 失敗: %s", vmid, pos, e)
        raise ProxmoxError(t("firewall.updateRuleFailed", pos=pos)) from e


def delete_rule_by_pos(
    node: str, vmid: int, resource_type: ResourceType, pos: int
) -> None:
    """刪除指定位置的防火牆規則"""
    try:
        _firewall_api(node, vmid, resource_type).rules(pos).delete()
    except Exception as e:
        logger.error("VM %s: 刪除防火牆規則 pos %s 失敗: %s", vmid, pos, e)
        raise ProxmoxError(t("firewall.deleteRuleFailed", pos=pos)) from e


# ─── 自訂規則：不可蓋過管理員的封鎖網段 ───────────────────────────────────────

# 寫入途中別人剛好改了同一台的規則時，最多重來幾次
_MAX_RULE_CONFLICTS = 10


def _digest_field(rule: dict) -> dict[str, str]:
    """PVE 在每條規則上附的整份規則 digest；寫回時帶上，內容變了 PVE 會拒絕。"""
    digest = rule.get("digest")
    return {"digest": digest} if digest else {}


def _rules_changed_since(
    node: str, vmid: int, resource_type: ResourceType, rule: dict
) -> bool:
    """讀到 ``rule`` 之後，這台的規則表有沒有被別人改過。"""
    seen = _digest_field(rule)
    if not seen:
        return False
    latest = list_vm_firewall_rules_strict(node, vmid, resource_type)
    return seen != (_digest_field(latest[0]) if latest else {})


def _update_unchanged_rule(
    node: str, vmid: int, resource_type: ResourceType, rule: dict, changes: dict
) -> None:
    """修改剛讀到的 ``rule``；規則表在這之後被改過就不寫，回報衝突請使用者重試。"""
    try:
        update_rule(
            node,
            vmid,
            resource_type,
            int(rule["pos"]),
            {**changes, **_digest_field(rule)},
        )
    except ProxmoxError as e:
        if _rules_changed_since(node, vmid, resource_type, rule):
            raise ConflictError(t("firewall.rulesChangedMeanwhile", vmid=vmid)) from e
        raise


def _write_behind_blocks(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    *,
    matches: Callable[[dict], bool],
    changes: dict,
) -> None:
    """先讓封鎖規則都排到目標規則前面，確認排好了才把 ``changes`` 寫進去。

    位置在別人新增／刪除規則時會變，所以每一步都重新用 ``matches`` 找目標，並帶
    PVE 的 digest：最後那次寫入成立時，規則表一定還是「封鎖都在前面」的那一份。
    先寫再重排的話，中間那段時間規則已經生效，趁機建立的連線之後也不會斷。
    """
    step = 0
    while True:
        rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
        target = next((r for r in rules if matches(r)), None)
        # 每條規則最多搬一次；超過就是一直有人在改（或 API 行為異常），不要空轉
        if target is None or step > len(rules) + _MAX_RULE_CONFLICTS:
            raise ConflictError(t("firewall.rulesChangedMeanwhile", vmid=vmid))
        step += 1
        pos = int(target["pos"])
        move = block_rule_policy.next_block_move(rules, pos, _is_trusted_accept)
        at, fields = (pos, changes) if move is None else (move[0], {"moveto": move[1]})
        try:
            update_rule(
                node, vmid, resource_type, at, {**fields, **_digest_field(target)}
            )
        except ProxmoxError:
            if not _rules_changed_since(node, vmid, resource_type, target):
                raise
            continue
        if move is None:
            return


def _discard_pending_rule(
    node: str, vmid: int, resource_type: ResourceType, comment: str
) -> None:
    """收掉還沒啟用的暫存規則；收不掉只記 ERROR（它是停用的，不會放行任何流量）。"""
    try:
        for _ in range(_MAX_RULE_CONFLICTS):
            rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
            pending = next((r for r in rules if r.get("comment") == comment), None)
            if pending is None:
                return
            try:
                # 帶 digest 刪：位置在途中變了就重找，不能刪到遞補上來的別條規則
                _firewall_api(node, vmid, resource_type).rules(pending["pos"]).delete(
                    **_digest_field(pending)
                )
            except Exception as e:
                logger.warning(
                    "VM %s: 刪除暫存規則 %s 失敗，重試: %s", vmid, comment, e
                )
        logger.error("VM %s: 停用中的暫存規則 %s 刪不掉，留在規則表上", vmid, comment)
    except Exception:
        logger.exception(
            "VM %s: 收掉暫存規則 %s 失敗，可能留在規則表上（停用中）", vmid, comment
        )


def delete_picked_rules(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    pick: Callable[[list[dict]], dict | None],
) -> int:
    """逐條刪掉 ``pick`` 從規則表挑出來的規則，直到挑不出來；回傳刪了幾條。

    給沒有人在旁邊看結果的清理用：讀不到或刪不掉都會拋例外。每刪一條就重讀一次、
    重新挑，並帶 digest 刪，規則表在途中被別人改過時不會刪到遞補上來的別條規則。
    """
    deleted = 0
    rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
    # 每條規則最多刪一次，再加上被別人搶先改動的重試；超過就不要空轉
    for _ in range(len(rules) + _MAX_RULE_CONFLICTS):
        target = pick(rules)
        if target is None:
            return deleted
        pos = int(target["pos"])
        try:
            _firewall_api(node, vmid, resource_type).rules(pos).delete(
                **_digest_field(target)
            )
            deleted += 1
        except Exception as e:
            if not _rules_changed_since(node, vmid, resource_type, target):
                logger.error("VM %s: 刪除防火牆規則 pos %s 失敗: %s", vmid, pos, e)
                raise ProxmoxError(t("firewall.deleteRuleFailed", pos=pos)) from e
        rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
    if pick(rules) is not None:
        raise ConflictError(t("firewall.rulesChangedMeanwhile", vmid=vmid))
    return deleted


def create_rule_behind_blocks(
    node: str, vmid: int, resource_type: ResourceType, rule: dict
) -> None:
    """建立一條 out ACCEPT，從生效的第一刻起就排在所有封鎖規則後面。

    PVE 新增的規則一律在最上面，所以先以停用狀態建立、排好位置才啟用；途中失敗就
    把那條停用的規則收掉。
    """
    pending = f"skylab-pending-{uuid.uuid4().hex}"
    create_rule(
        node, vmid, resource_type, {**rule, "enable": 0, "comment": pending}
    )
    wanted = block_rule_policy.merge_rule({}, rule)
    changes: dict[str, Any] = {"enable": wanted.get("enable", 1)}
    if "comment" in wanted:
        changes["comment"] = wanted["comment"]
    else:
        changes["delete"] = "comment"
    try:
        _write_behind_blocks(
            node,
            vmid,
            resource_type,
            matches=lambda r: r.get("comment") == pending,
            changes=changes,
        )
    except Exception:
        _discard_pending_rule(node, vmid, resource_type, pending)
        raise


def _ensure_dest_not_blocked(rule: dict, rules: list[dict]) -> None:
    """目的整個在封鎖網段裡的放行規則不會有作用，直接退回並說明原因。"""
    dest = rule.get("dest")
    if (
        dest
        and block_rule_policy.is_enabled(rule)
        and block_rule_policy.is_inside_blocks(dest, rules)
    ):
        raise BadRequestError(t("firewall.destInBlockedSubnet", dest=dest))


def create_custom_rule(
    node: str, vmid: int, resource_type: ResourceType, rule: dict, *, user: Any
) -> None:
    """建立使用者自己寫的規則。

    出站放行不能蓋過管理員的封鎖網段：整個指向封鎖網段的退回，其餘排在封鎖規則
    後面。管理員不受限，指到封鎖網段的規則會標成「管理員放行」，之後同步封鎖
    網段時才不會被當成繞過而排到後面。
    """
    wanted = block_rule_policy.merge_rule({}, rule)
    if not block_rule_policy.is_out_accept(wanted):
        create_rule(node, vmid, resource_type, rule)
        return
    rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
    if is_admin(user):
        dest = wanted.get("dest")
        if dest and block_rule_policy.may_overlap_blocks(dest, rules):
            comment = block_rule_policy.admin_allow_comment(rule.get("comment"))
            create_rule(node, vmid, resource_type, {**rule, "comment": comment})
            return
    else:
        _ensure_dest_not_blocked(wanted, rules)
    create_rule_behind_blocks(node, vmid, resource_type, rule)


def _update_admin_exception(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    existing: dict,
    changes: dict,
    *,
    grants: bool,
) -> None:
    """管理員放行到封鎖網段：標記備註，並確保它排在封鎖規則前面。

    先在原位寫好內容才往前搬：反過來的話，搬到前面的是還沒改的舊規則，寫入一失敗，
    範圍更大的舊放行就留在封鎖規則前面。搬不動時只是例外還沒生效，不會多放行。

    ``grants`` 是 False（只開關、只改備註）時留在原位：之後才新增的封鎖網段蓋過了
    這個例外的話，不能因為改個備註就讓它重新生效。
    """
    note = changes.get("comment")
    changes = {
        **changes,
        "comment": block_rule_policy.admin_allow_comment(
            existing.get("comment") if note is None else note
        ),
    }
    _update_unchanged_rule(node, vmid, resource_type, existing, changes)
    if not grants:
        return
    written = block_rule_policy.merge_rule(existing, changes)
    # PVE 只記得啟用或停用，讀回來一律是 1 或 0
    written["enable"] = int(block_rule_policy.is_enabled(written))
    for _ in range(_MAX_RULE_CONFLICTS):
        rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
        target = next(
            (r for r in rules if block_rule_policy.same_rule(r, written)), None
        )
        if target is None:
            break
        pos = int(target["pos"])
        if not any(
            block_rule_policy.is_block_rule(r) and int(r["pos"]) < pos for r in rules
        ):
            return
        try:
            _update_unchanged_rule(node, vmid, resource_type, target, {"moveto": 0})
        except ConflictError:
            continue
        return
    raise ConflictError(t("firewall.rulesChangedMeanwhile", vmid=vmid))


def update_custom_rule(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    existing: dict,
    changes: dict,
    *,
    user: Any,
) -> None:
    """修改使用者自己寫的規則；``existing`` 是呼叫端查過、確定不是受管規則的那一條。

    改完是出站放行時套用和 ``create_custom_rule`` 一樣的限制。寫入時帶 ``existing``
    的 digest：檢查之後規則表變了就由 PVE 拒絕，不會改到遞補上來的別條（例如封鎖
    規則本身）。
    """
    wanted = block_rule_policy.merge_rule(existing, changes)
    if not block_rule_policy.is_out_accept(wanted):
        _update_unchanged_rule(node, vmid, resource_type, existing, changes)
        return
    rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
    if is_admin(user):
        # 單純啟用／停用不算放行，否則幫學生打開一條規則就等於核准它繞過封鎖
        grants = changes.get("dest") is not None or changes.get("action") is not None
        if wanted.get("dest") and (
            block_rule_policy.is_admin_allow_comment(existing.get("comment"))
            or (grants and block_rule_policy.may_overlap_blocks(wanted["dest"], rules))
        ):
            _update_admin_exception(
                node, vmid, resource_type, existing, changes, grants=grants
            )
            return
    else:
        _ensure_dest_not_blocked(wanted, rules)
    _write_behind_blocks(
        node,
        vmid,
        resource_type,
        matches=lambda r: block_rule_policy.same_rule(r, existing),
        changes=changes,
    )


def get_firewall_options(node: str, vmid: int, resource_type: ResourceType) -> dict:
    """取得 VM 防火牆選項（是否啟用、預設策略）"""
    try:
        return _firewall_api(node, vmid, resource_type).options.get()
    except Exception as e:
        logger.warning(f"無法取得 VM {vmid} 防火牆選項: {e}")
        return {}


def _read_firewall_options(node: str, vmid: int, resource_type: ResourceType) -> dict:
    """讀 VM 防火牆選項，讀不到就拋例外。

    ``get_firewall_options`` 讀不到時回空的 dict，和「什麼都沒設定」分不出來；要靠
    內容決定機器安不安全的呼叫端用這個。
    """
    return _firewall_api(node, vmid, resource_type).options.get() or {}


def _set_firewall_options(
    node: str, vmid: int, resource_type: ResourceType, **options
) -> None:
    """設定 VM 防火牆選項"""
    try:
        _firewall_api(node, vmid, resource_type).options.put(**options)
    except Exception as e:
        logger.error("VM %s: 設定防火牆選項失敗: %s", vmid, e)
        raise ProxmoxError(t("firewall.setOptionsFailed")) from e


def block_outbound_without_uplink(
    node: str, vmid: int, resource_type: ResourceType
) -> bool:
    """沒有往網關的放行、出站預設卻是允許時改成 DROP；有改才回 True。

    只看得到 PVE 的現況，分不出是誰刪的還是從來沒有：要不要擋由呼叫端決定
    （見 ``removed_uplink``）。規則或選項讀不到就拋例外，不當成沒有。
    """
    for rule in list_vm_firewall_rules_strict(node, vmid, resource_type):
        parsed = _parse_connection_comment(rule.get("comment") or "")
        if parsed and parsed["type"] in ("gateway_default", "gateway_connection"):
            return False
    options = _read_firewall_options(node, vmid, resource_type)
    # 沒有值代表沿用 PVE 的預設（允許）
    if str(options.get("policy_out") or "ACCEPT").upper() != "ACCEPT":
        return False
    _set_firewall_options(node, vmid, resource_type, policy_out="DROP")
    return True


# ─── 防火牆強制啟用 ────────────────────────────────────────────────────────────


def ensure_firewall_enabled(node: str, vmid: int, resource_type: ResourceType) -> bool:
    """確保防火牆已啟用且入站仍為 DROP（VM 啟動時、還原備份之後呼叫）。

    不拋例外：哪一步沒做到會記 ERROR 並回傳 False，機器照樣能開。

    學生之間的隔離完全靠這兩件事：機器都在同一個 bridge、同一個 IP 子網，
    沒有 VLAN 隔離，擋下來的是每台自己的 policy_in=DROP。只檢查 enable
    不夠 —— 防火牆開著但 policy_in 被改成 ACCEPT 的話，這台就對整個實驗室
    子網敞開，拓樸的白名單也失去意義。

    policy_in 沒有值時代表沿用 PVE 預設（DROP），不需要處理。讀不到現況時不知道
    缺哪一項，兩項都直接寫：寫得進去就等於確認了，寫不進去才回傳 False。

    白名單看的是來源 IP，所以也在這裡讓機器只能用配發給它的 IP（見 ip_filter）。
    """
    done = True
    try:
        fixes: dict[str, Any] = {}
        try:
            opts = _read_firewall_options(node, vmid, resource_type)
        except Exception as e:
            logger.error("VM %s: 讀不到防火牆選項，直接寫入啟用與入站 DROP: %s", vmid, e)
            fixes = {"enable": 1, "policy_in": "DROP"}
        else:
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
        done = False
    try:
        ip_filter.sync(
            _firewall_api(node, vmid, resource_type), node, vmid, resource_type
        )
    except Exception as e:
        logger.error("VM %s: 限制來源 IP 失敗，下次開機或存子網設定時再試: %s", vmid, e)
        done = False
    return done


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


# 全機封鎖網段同步的序列化鎖 key（pg_advisory_xact_lock 只吃 bigint）。
_EXTRA_BLOCK_SYNC_LOCK_KEY = 0x534B_5943_5347  # "SKYCSG"


@contextmanager
def _extra_block_sync_lock() -> Iterator[bool]:
    """全機封鎖網段同步的互斥鎖：回傳是否取得，離開 context 即釋放。

    同步逐台呼叫 PVE 要跑很久，管理員瀏覽器逾時後再存一次就會有兩次同步
    同時跑，較早那次會拿舊設定蓋回去、還可能依過期位置刪錯規則。用獨立
    連線的 ``pg_try_advisory_xact_lock`` 持有到同步結束（交易層級，PgBouncer
    transaction pooling 下不會殘留在池裡的連線上）。非 PostgreSQL（測試用
    SQLite）直接視為取得。拿不到鎖時呼叫端應回報「已有同步進行中」，不可
    併行再跑一次。
    """
    from app.core.db import engine

    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect() as connection:
        acquired = bool(
            connection.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"),
                {"key": _EXTRA_BLOCK_SYNC_LOCK_KEY},
            ).scalar()
        )
        try:
            yield acquired
        finally:
            try:
                connection.rollback()
            except Exception:
                # 連線關閉時交易結束，xact-level advisory lock 一樣會釋放
                logger.warning(
                    "釋放封鎖網段同步鎖失敗", exc_info=True
                )


def sync_extra_block_rules() -> dict:
    """掃描所有 pool 內 VM/LXC，同步管理員設定的額外封鎖網段規則（含孤兒清理），
    以及主系統 SSH 規則（主系統 IP 改了就改、清空就刪）、Gateway 全埠規則
    （Gateway VM IP 改了就改、清空就刪）、來源 IP 限制（見 ip_filter）。

    整段用 ``_extra_block_sync_lock`` 序列化，拿到鎖後才讀設定；已有同步
    進行中時不併行重跑，回一筆 ``vmid=None`` 的錯誤請管理員稍後再存。

    回傳 ``{"extra_blocks": {...}, "platform_ssh": {...}, "gateway": {...}}``
    統計，``errors`` 逐台列出失敗原因；主系統 SSH、Gateway 與來源 IP 限制
    的失敗也併進 ``extra_blocks.errors``（帶 ``platform-ssh:``、``gateway:``、
    ``ip-filter:`` 前綴），管理員才看得到。連 PVE 機器清單都拿不到時也不拋出，
    而是記成一筆 ``vmid=None`` 的錯誤，呼叫端（PUT /ip-management/subnet）才能把
    「有機器沒套到」原封不動回給管理員。傳 ``require_complete=True`` 後
    任何一條連線列不出來就拋錯，所以部分連線失敗時整批都不套、錯誤一樣
    會回報（寬鬆清單會漏掉那條連線上的機器，孤兒清理還會誤刪別台的規則）。
    """
    from app.infrastructure.proxmox.operations import (
        list_all_resources,
    )

    with _extra_block_sync_lock() as acquired:
        if not acquired:
            logger.warning("block-extra 同步：已有同步進行中，本次略過")
            return {
                "extra_blocks": {
                    "targets": [],
                    "created": [],
                    "updated": [],
                    "skipped": [],
                    "deleted": [],
                    "errors": [
                        {
                            "vmid": None,
                            "error": t("firewall.blockSyncInProgress"),
                        }
                    ],
                },
                "platform_ssh": {
                    "platform_ip": None,
                    "created": [],
                    "updated": [],
                    "skipped": [],
                    "deleted": [],
                },
                "gateway": {
                    "gateway_ip": None,
                    "created": [],
                    "updated": [],
                    "skipped": [],
                    "deleted": [],
                },
            }

        extra_blocks, gateway_vm_ip, platform_ip = _load_subnet_settings()
        # 清單是空的也要跑：管理員把網段全拿掉時，機器上的舊 DROP 得跟著清掉

        extra_aggregate: dict[str, list] = {
            "created": [], "updated": [], "skipped": [], "deleted": [], "errors": [],
        }
        platform_aggregate: dict[str, list[int]] = {
            "created": [], "updated": [], "skipped": [], "deleted": [],
        }
        gateway_aggregate: dict[str, list[int]] = {
            "created": [], "updated": [], "skipped": [], "deleted": [],
        }

        try:
            targets = list_all_resources(require_complete=True)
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
            try:
                action = _apply_gateway_full_access_rule(
                    node, vmid, rtype, gateway_vm_ip
                )
                gateway_aggregate[action].append(vmid)
            except Exception as e:
                extra_aggregate["errors"].append(
                    {"vmid": vmid, "error": f"gateway: {e}"}
                )
            try:
                ip_filter.sync(_firewall_api(node, vmid, rtype), node, vmid, rtype)
            except Exception as e:
                extra_aggregate["errors"].append(
                    {"vmid": vmid, "error": f"ip-filter: {e}"}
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
        logger.info(
            "gateway 同步 -> gateway_ip=%s: created=%d updated=%d skipped=%d deleted=%d",
            gateway_vm_ip,
            len(gateway_aggregate["created"]), len(gateway_aggregate["updated"]),
            len(gateway_aggregate["skipped"]), len(gateway_aggregate["deleted"]),
        )
        return {
            "extra_blocks": {"targets": extra_blocks, **extra_aggregate},
            "platform_ssh": {"platform_ip": platform_ip, **platform_aggregate},
            "gateway": {"gateway_ip": gateway_vm_ip, **gateway_aggregate},
        }


def _clear_existing_firewall_rules(
    node: str, vmid: int, resource_type: ResourceType
) -> int:
    """刪掉機器上已有的全部防火牆規則，回傳刪了幾條。

    PVE 克隆會把來源範本母機的整份規則複製過來（``clone_vmfw_conf``），
    母機試過的入站放行、VM 對 VM 連線與平台規則都會跟著出現。建機寫入
    預設規則前先全清，再從零寫入，克隆機才不會帶著母機的放行規則。
    每刪一條就重讀規則表再挑下一條，並帶讀清單當下的 digest，避免刪到
    遞補上來的別條規則；讀取或刪除失敗就拋 ``ProxmoxError``，讓建機回滾，
    不把「清不乾淨」當成建好了。
    """
    api = _firewall_api(node, vmid, resource_type)
    attempted: set[tuple[int, str]] = set()
    deleted = 0
    while True:
        rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
        candidate = None
        for r in sorted(rules, key=lambda x: int(x.get("pos") or 0), reverse=True):
            try:
                pos = int(r.get("pos"))
            except (TypeError, ValueError) as e:
                raise ProxmoxError(
                    t("firewall.getRulesFailed", resourceType=resource_type, vmid=vmid)
                ) from e
            key = (pos, str(r.get("comment") or ""))
            if key not in attempted:
                candidate = (pos, r)
                break
        if candidate is None:
            return deleted
        pos, rule = candidate
        attempted.add((pos, str(rule.get("comment") or "")))
        try:
            api.rules(pos).delete(**_digest_field(rule))
        except Exception as e:
            logger.error("VM %s: 清除既有防火牆規則 pos %s 失敗: %s", vmid, pos, e)
            raise ProxmoxError(t("firewall.deleteRuleFailed", pos=pos)) from e
        deleted += 1


def setup_default_rules(
    node: str,
    vmid: int,
    resource_type: ResourceType,
    *,
    applies_cloud_init: bool | None = None,
) -> None:
    """VM 建立後設定預設防火牆規則：
    - 啟用防火牆
    - policy_in=DROP（預設拒絕入站）
    - policy_out=ACCEPT（允許出站）
    - 套用管理員設定的額外封鎖網段（來自 IP 管理設定）；套不上就讓建機失敗
    - 新增預設出站 ACCEPT 規則作為往網關的 topology 標記
    - 有設主系統 IP 時放行主系統 → 機器的 SSH（導師檢查用）
    - 限制機器只能用配發的 IP（``FIREWALL_IPFILTER_ENABLED`` 開啟時，見 ip_filter）

    要在平台把 IP 寫進機器設定之後、開機之前呼叫。

    ``applies_cloud_init``：來源範本裡有沒有會套用平台設定的 cloud-init／cloudbase-init
    （``VMTemplate.password_settable``）。False 就不限制它的來源 IP（限制了會斷網），
    True 才依配發的 IP 建立；None 是呼叫端不知道，由 ip_filter 依平台的紀錄推斷，
    推斷不出來就不限制並記 WARNING。容器的 IP 由 PVE 寫入，不看這個值。
    """
    try:
        # 先清掉克隆複製來的既有規則（範本母機的放行規則會跟著克隆機走）；
        # 清不乾淨就拋錯讓建機回滾，不可帶著母機的規則繼續寫預設規則
        _clear_existing_firewall_rules(node, vmid, resource_type)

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

        # 額外封鎖網段、Gateway VM IP、主系統 IP 都在 IP 管理設定裡，讀一次給下面用。
        # 讀不到就讓建立失敗：不知道有沒有封鎖網段，不能當成沒有設定
        extra_blocks, gw_ip, platform_ip = _load_subnet_settings()

        # 套用管理員設定的額外封鎖網段（多筆）。一定要在 gateway:default 之後做：
        # 那條 ACCEPT 不限目的，DROP 得排在它前面才會生效，順序反過來就白寫了。
        # 有一筆沒套上就讓建立失敗，不可交出一台連得到封鎖網段的機器
        _require_extra_block_rules(node, vmid, resource_type, extra_blocks)

        # 新增 Gateway VM → VM 全埠 ACCEPT 規則（1-65535 TCP+UDP）
        if gw_ip:
            try:
                _apply_gateway_full_access_rule(node, vmid, resource_type, gw_ip)
                logger.info(
                    f"VM {vmid}: 已新增 Gateway VM ({gw_ip}) → VM 全埠 ACCEPT 規則"
                )
            except Exception as gw_err:
                logger.error(f"VM {vmid}: 新增 Gateway 全埠規則失敗（非致命）: {gw_err}")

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

        # 失敗就讓建立失敗：從別台複製來的限制會讓它沒有網路，該有的限制沒套上則能冒用 IP
        ip_filter.sync(
            _firewall_api(node, vmid, resource_type),
            node, vmid, resource_type, just_created=True,
            applies_cloud_init=applies_cloud_init,
        )

    except Exception as e:
        logger.error(f"VM {vmid}: 設定防火牆預設規則失敗: {e}")
        raise ProxmoxError(t("firewall.setupDefaultRulesFailed", vmid=vmid)) from e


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


def _ensure_gateway_protocol(spec: PortSpec) -> None:
    """要經 Gateway 發布的 port：網域（反向代理）只能是 tcp，轉發只能是 tcp／udp。"""
    if spec.domain:
        if spec.protocol != "tcp":
            raise BadRequestError(
                t("firewall.domainRequiresTcp", protocol=spec.protocol)
            )
    elif spec.external_port is not None:
        from app.services.network import nat_service

        nat_service.ensure_forward_protocol(spec.protocol)


def _delete_rules_by_comments(
    node: str, vmid: int, resource_type: ResourceType, comments: list[str]
) -> None:
    """撤掉這次建立、後來失敗時留下的規則（依 comment 刪，best effort）。

    呼叫端建立前已確認同 comment 的規則不存在，所以同 comment 的規則都是
    這次建的，刪掉不會誤傷原本就有的規則。刪不掉只記 warning，讓原本的錯誤
    照常往外拋。
    """
    if not comments:
        return
    try:
        existing = get_vm_firewall_rules(node, vmid, resource_type)
    except Exception as rb_err:
        logger.warning(f"rollback 取得規則列表失敗: {rb_err}")
        return
    comment_set = set(comments)
    to_delete = sorted(
        [
            r["pos"]
            for r in existing
            if (r.get("comment") or "").strip() in comment_set
        ],
        reverse=True,
    )
    for pos in to_delete:
        try:
            delete_rule_by_pos(node, vmid, resource_type, pos)
        except Exception as rb_err:
            logger.warning(f"rollback 刪除規則 pos={pos} 失敗: {rb_err}")


def create_connection(
    source_vmid: int | None,
    target_vmid: int | None,
    ports: list[PortSpec],
    direction: str = "one_way",
    session: object = None,
    *,
    enforce_pool: bool = True,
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
        # 在建立任何規則前先驗：Gateway 的轉發只有 TCP／UDP、網域只有 TCP
        for port_spec in ports:
            _ensure_gateway_protocol(port_spec)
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

        # 建立前先確認同 comment 的規則不存在：重複建立會插第二條，回滾時依
        # comment 刪就會把機器原本就有的那條一起刪掉。已有就回 400，不建立任何規則
        existing_comments = {
            (r.get("comment") or "").strip()
            for r in list_vm_firewall_rules_strict(tgt_node, target_vmid, tgt_type)
        }
        for port_spec in ports:
            if (
                _make_connection_comment(
                    "gateway", target_vmid, port_spec.port, port_spec.protocol
                )
                in existing_comments
            ):
                raise BadRequestError(
                    t(
                        "firewall.connectionAlreadyExists",
                        port=port_spec.port,
                        protocol=port_spec.protocol,
                    )
                )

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
                # 先記帳再建立：PVE 寫入成功但回應逾時時也要回滾得掉；
                # 實際沒建成時依 comment 刪會找不到東西（建立前已確認不存在），無害
                created_comments.append(comment)
                create_rule(tgt_node, target_vmid, tgt_type, rule)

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
                            enforce_pool=enforce_pool,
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
        # 嚴格讀取：讀不到就失敗，不可當成沒有規則而重複建立；已有的 comment
        # 直接略過，重試時不會累積重複規則
        known_comments = {
            (r.get("comment") or "").strip()
            for r in list_vm_firewall_rules_strict(src_node, source_vmid, src_type)
        }
        created_comments: list[str] = []
        try:
            # 這些出站 ACCEPT 都不限目的，PVE 又把新規則插在最上面：一條一條排到封鎖網段
            # 的 DROP 後面才啟用，中途有 port 失敗也不會留下蓋過封鎖的規則
            if _GATEWAY_COMMENT not in known_comments:
                # 先記帳再建立：建立到一半失敗時也要回滾得掉（見下方 port 規則）
                created_comments.append(_GATEWAY_COMMENT)
                create_rule_behind_blocks(src_node, source_vmid, src_type, {
                    "type": "out",
                    "action": "ACCEPT",
                    "enable": 1,
                    "comment": _GATEWAY_COMMENT,
                })
                known_comments.add(_GATEWAY_COMMENT)
            for port_spec in ports:
                comment = _make_connection_comment(
                    source_vmid, "gateway", port_spec.port, port_spec.protocol
                )
                if comment in known_comments:
                    continue
                rule = {
                    "type": "out",
                    "action": "ACCEPT",
                    **_make_rule_fields(port_spec.port, port_spec.protocol),
                    "enable": 1,
                    "comment": comment,
                }
                # 先記帳再建立：create_rule_behind_blocks 寫入後啟用失敗時
                # 規則可能已在機器上，記在呼叫之後就回滾不到
                created_comments.append(comment)
                create_rule_behind_blocks(src_node, source_vmid, src_type, rule)
                known_comments.add(comment)
        except Exception:
            # 全有或全無：前面 port 已建好的撤掉，免得重試時累積重複規則
            _delete_rules_by_comments(
                src_node, source_vmid, src_type, created_comments
            )
            raise
        # 刪除整條往網關連線時會把 policy_out 設成 DROP（見 delete_connection）；
        # 規則都建好之後才設回 ACCEPT：建到一半失敗、規則已回滾時，出站預設
        # 仍是 DROP，不會在使用者以為失敗的情況下留著全開的出站。
        _set_firewall_options(
            src_node, source_vmid, src_type, policy_out="ACCEPT"
        )
        # 順便把以前留下、還壓在封鎖規則前面的出站 ACCEPT 排到後面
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

    # 先讀兩端現有規則：已有的 comment 直接略過（重試時不重複建立），
    # 讀不到就失敗，不可當成沒有規則而重複寫入
    known_src = {
        (r.get("comment") or "").strip()
        for r in list_vm_firewall_rules_strict(src_node, source_vmid, src_type)
    }
    known_tgt = {
        (r.get("comment") or "").strip()
        for r in list_vm_firewall_rules_strict(tgt_node, target_vmid, tgt_type)
    }
    created: list[tuple[str, int, ResourceType, str]] = []
    try:
        for port_spec in ports:
            comment_fwd = _make_connection_comment(source_vmid, target_vmid, port_spec.port, port_spec.protocol)
            rule_fields = _make_rule_fields(port_spec.port, port_spec.protocol)

            # 在目標 VM 建立入站允許規則
            if comment_fwd not in known_tgt:
                # 先記帳再建立：PVE 寫入成功但回應逾時時也要回滾得掉；
                # 實際沒建成時依 comment 刪會找不到東西（建立前已確認不存在），無害
                created.append((tgt_node, target_vmid, tgt_type, comment_fwd))
                create_rule(tgt_node, target_vmid, tgt_type, {
                    "type": "in",
                    "action": "ACCEPT",
                    "source": src_ip,
                    **rule_fields,
                    "enable": 1,
                    "comment": comment_fwd,
                })
                known_tgt.add(comment_fwd)

            # 在來源 VM 建立出站允許規則（依 block_rule_insert_pos 放在不限目的的
            # gateway:default ACCEPT 之前，但不蓋過管理員的封鎖網段 DROP）。
            # PVE 新增忽略 pos、只會插在最上面，所以新增後重讀再用 moveto 搬
            if comment_fwd not in known_src:
                # 先記帳再建立：_post_rule_then_move 先新增、再用 moveto 搬；
                # 搬移失敗時規則已在機器上（插在最上面），記在呼叫之後就回滾不到
                created.append((src_node, source_vmid, src_type, comment_fwd))
                _post_rule_then_move(
                    src_node,
                    source_vmid,
                    src_type,
                    {
                        "type": "out",
                        "action": "ACCEPT",
                        "dest": tgt_ip,
                        **rule_fields,
                        "enable": 1,
                        "comment": comment_fwd,
                    },
                    target_of=block_rule_insert_pos,
                )
                known_src.add(comment_fwd)

            if direction == "bidirectional":
                comment_rev = _make_connection_comment(target_vmid, source_vmid, port_spec.port, port_spec.protocol)

                # 在來源 VM 建立反向入站規則
                if comment_rev not in known_src:
                    # 先記帳再建立（理由同正向入站規則）
                    created.append((src_node, source_vmid, src_type, comment_rev))
                    create_rule(src_node, source_vmid, src_type, {
                        "type": "in",
                        "action": "ACCEPT",
                        "source": tgt_ip,
                        **rule_fields,
                        "enable": 1,
                        "comment": comment_rev,
                    })
                    known_src.add(comment_rev)

                # 在目標 VM 建立反向出站規則（位置同上，依 block_rule_insert_pos）
                if comment_rev not in known_tgt:
                    # 先記帳再建立（理由同正向出站規則）
                    created.append((tgt_node, target_vmid, tgt_type, comment_rev))
                    _post_rule_then_move(
                        tgt_node,
                        target_vmid,
                        tgt_type,
                        {
                            "type": "out",
                            "action": "ACCEPT",
                            "dest": src_ip,
                            **rule_fields,
                            "enable": 1,
                            "comment": comment_rev,
                        },
                        target_of=block_rule_insert_pos,
                    )
                    known_tgt.add(comment_rev)
    except Exception:
        # 全有或全無：前面 port 已建好的逐一撤掉再拋出原本的錯誤
        by_machine: dict[tuple[str, int, ResourceType], list[str]] = {}
        for node, vmid, rtype, comment in created:
            by_machine.setdefault((node, vmid, rtype), []).append(comment)
        for (node, vmid, rtype), comments in by_machine.items():
            _delete_rules_by_comments(node, vmid, rtype, comments)
        raise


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
        # strict：連不上時不可把「說不準在不在」當成「已經刪掉」就回成功；
        # 確定機器不存在時 PVE 規則跟著機器一起沒了，但 NAT／反向代理與 DNS 還要清
        try:
            tgt_resource = proxmox_service.find_resource(target_vmid, strict=True)
        except NotFoundError:
            logger.info("機器 %s 已不存在，只清 Gateway 規則", target_vmid)
            tgt_resource = None
        # 先清 Gateway（NAT、反向代理與 DNS），成功後才刪 PVE 入站規則：
        # 清理中途失敗（例如 Cloudflare 刪除逾時）時 PVE 入站規則還在，
        # 原本的服務完全沒動、可以重試；反過來先刪 PVE 規則的話，失敗時
        # 還原路徑得自己把入站規則補回來。Gateway 已清完但 PVE 規則刪不掉
        # 時照樣往外拋，服務會列成「僅開放」，可以再撤一次。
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
        if tgt_resource is not None:
            _delete_matching_rules(
                node=tgt_resource["node"],
                vmid=target_vmid,
                resource_type=tgt_resource["type"],
                source_vmid=None,
                target_vmid=target_vmid,
                ports=ports,
            )
        return

    # 決定要在哪個 VM 上刪除規則
    if target_vmid is None:
        # 刪除往網關的規則（在 source VM 的 out 規則）
        # strict：連不上時不可把「說不準在不在」當成「已經刪掉」就回成功
        try:
            src_resource = proxmox_service.find_resource(source_vmid, strict=True)
        except NotFoundError:
            return
        if ports is None:
            # 刪的是整條往網關的連線（gateway:default 與所有 gateway_connection）。
            # policy_out 一直是 ACCEPT，只刪規則不會斷網：出站預設改成 DROP，
            # 沒被明確的 VM 間規則放行的出站就真的被擋下。
            # 只刪指定 port 時 gateway:default 還在，出站預設不動。
            # 先寫 policy_out 再刪規則：若刪規則失敗或 PVE 逾時，gateway:default
            # 還在，拓撲上線還看得到、可以重試；反過來先刪規則，寫 policy_out
            # 失敗時線已消失卻還能上網，介面上也沒有線可以再刪一次。
            _set_firewall_options(
                src_resource["node"],
                source_vmid,
                src_resource["type"],
                policy_out="DROP",
            )
        _delete_matching_rules(
            node=src_resource["node"],
            vmid=source_vmid,
            resource_type=src_resource["type"],
            source_vmid=source_vmid,
            target_vmid=None,
            ports=ports,
        )
    else:
        # VM-to-VM：刪除雙方所有相關規則（IN/OUT 四條，含雙向）。
        # 一端已經不在時照樣清另一端：放行的規則寫在還活著的那台身上
        ends: dict[int, dict] = {}
        unconfirmed: ProxmoxError | None = None
        for vmid in (target_vmid, source_vmid):
            try:
                # strict：連線問題不可當成機器已刪除，否則只清一半卻回報成功
                ends[vmid] = proxmox_service.find_resource(vmid, strict=True)
            except NotFoundError:
                logger.info("機器 %s 已不存在，只清連線另一端的規則", vmid)
            except ProxmoxError as e:
                unconfirmed = e

        # 四個方向都要試：一個方向刪不掉時先記起來、繼續清其他方向，
        # 全部試完再往外拋，讓路由回錯誤而不是回「連線已刪除」。
        # （以前後三個方向都只記 warning，PVE 拒絕刪除時放行規則還留著卻回報成功。）
        first_error: Exception | None = None

        def _try_delete(
            vmid: int, rule_source: int, rule_target: int
        ) -> None:
            nonlocal first_error
            try:
                _delete_matching_rules(
                    node=ends[vmid]["node"], vmid=vmid,
                    resource_type=ends[vmid]["type"],
                    source_vmid=rule_source, target_vmid=rule_target,
                    ports=ports,
                )
            except Exception as e:
                logger.error(
                    "刪除 VM %s 上 %s→%s 的防火牆規則失敗: %s",
                    vmid, rule_source, rule_target, e,
                )
                if first_error is None:
                    first_error = e

        # src→tgt：target 的 IN + source 的 OUT
        if target_vmid in ends:
            _try_delete(target_vmid, source_vmid, target_vmid)
        if source_vmid in ends:
            _try_delete(source_vmid, source_vmid, target_vmid)

        # tgt→src（雙向反向）：source 的 IN + target 的 OUT
        if source_vmid in ends:
            _try_delete(source_vmid, target_vmid, source_vmid)
        if target_vmid in ends:
            _try_delete(target_vmid, target_vmid, source_vmid)

        if first_error is not None:
            raise first_error
        # 能清的都清了；還有一端說不準在不在，要讓使用者知道沒有全部刪掉
        if unconfirmed is not None:
            raise unconfirmed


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
    """刪除符合條件的 SkyLab 管理規則（從最高 pos 開始）

    讀取用嚴格版：讀不到規則就拋 ``ProxmoxError``，不可把「讀取失敗」當成
    「沒有規則」就回報刪除成功（寬鬆版讀不到只記 warning 回 ``[]``）。
    逐條刪除失敗時全部試完、記 ERROR 後再拋，不可只記 warning 就結束。
    """
    rules = list_vm_firewall_rules_strict(node, vmid, resource_type)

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

    # 從最大 pos 開始刪除（避免位移）；一條刪不掉先記起來、繼續刪其他的，
    # 全部試完只要有失敗就拋錯，呼叫端不可回報「已刪除」
    first_failure: tuple[int, Exception] | None = None
    for pos in sorted(set(to_delete), reverse=True):
        try:
            delete_rule_by_pos(node, vmid, resource_type, pos)
        except Exception as e:
            logger.error("VM %s: 刪除防火牆規則 pos %s 失敗: %s", vmid, pos, e)
            if first_failure is None:
                first_failure = (pos, e)
    if first_failure is not None:
        failed_pos, failure = first_failure
        raise ProxmoxError(
            t("firewall.deleteRuleFailed", pos=failed_pos)
        ) from failure


# ─── 拓撲資料聚合 ─────────────────────────────────────────────────────────────


def _add_edge_port(edge: TopologyEdge, port: int, protocol: str) -> None:
    # VM 間連線的同一個 comment 同時寫在目標的入站與來源的出站規則上，
    # 兩台都看得到時會讀到兩次，同一條 edge 上的 port 只列一次
    if any(p.port == port and p.protocol == protocol for p in edge.ports):
        return
    edge.ports.append(PortSpec(port=port, protocol=protocol))


def get_connections_from_rules(vmids: list[int]) -> list[TopologyEdge]:
    """從 VM 的防火牆規則中解析出 SkyLab 管理的連線（edges）

    規則用嚴格讀取：讀不到就拋 ``ProxmoxError``，不可當成「沒有規則」回空
    清單——``list_vm_published_services`` 會把 DB 裡的紀錄誤標成
    ``firewall_rule_present=False``，``publish_vm_service`` 的重複檢查也會
    失效。找不到機器本身（已刪除）仍略過，只記 warning。
    """
    rules_by_vmid: dict[int, list[dict]] = {}
    for vmid in vmids:
        try:
            resource = proxmox_service.find_resource(vmid)
        except NotFoundError:
            logger.warning("VMID=%s 不存在，拓撲圖將略過該節點連線", vmid)
            continue
        # 其他錯誤（例如叢集 API 逾時）不可當成「沒有規則」略過：呼叫端會把
        # 讀取失敗誤判成沒有連線，讓往外拋，呼叫端自行決定要不要降級
        rules_by_vmid[vmid] = list_vm_firewall_rules_strict(
            resource["node"], vmid, resource["type"]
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
                # 受管（環境模板）與手動的 port 拆成兩條 edge：以前合併成一條
                # 後整條就標 topology_managed，手動加的 port 也跟著鎖住刪不掉。
                # 拆開後手動那條 topology_managed=False，刪除時 _delete_matching_rules
                # 只認手動 comment，不會碰受管規則。
                managed = bool(parsed.get("topology_managed"))
                edge_key = f"{src}->{tgt}:{'managed' if managed else 'manual'}"
                if edge_key not in edges:
                    edges[edge_key] = TopologyEdge(
                        source_vmid=src,
                        target_vmid=tgt,
                        ports=[],
                        direction="one_way",
                        topology_managed=managed,
                    )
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
) -> tuple[dict[Any, dict[str, str | None]], dict[Any, str]]:
    """批次查出節點要標示的班級資訊（名稱、代碼、學期）與擁有者名稱。

    班級名稱沒有唯一限制，前端分組以 id 為準、顯示時用代碼或學期消歧，
    所以這裡一次把 id 對應的名稱、代碼與學期都查回來。
    """
    class_ids = {r.teaching_class_id for r in resources if r.teaching_class_id}
    owner_ids = {r.user_id for r in resources if r.user_id != viewer_id}
    class_info: dict[Any, dict[str, str | None]] = {}
    owner_names: dict[Any, str] = {}
    if class_ids:
        class_stmt = select(
            TeachingClass.id, TeachingClass.name, TeachingClass.code, TeachingClass.term
        ).where(col(TeachingClass.id).in_(list(class_ids)))
        class_info = {
            class_id: {"name": name, "code": code, "term": term}
            for class_id, name, code, term in session.exec(class_stmt).all()
        }
    if owner_ids:
        owner_stmt = select(User.id, User.full_name, User.email).where(
            col(User.id).in_(list(owner_ids))
        )
        owner_names = {
            uid: (full_name or email)
            for uid, full_name, email in session.exec(owner_stmt).all()
        }
    return class_info, owner_names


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


def _probe_topology_vm(resource: dict) -> tuple[bool, list[dict], bool]:
    """查一台 VM 的防火牆是否啟用與規則；失敗逐台降級不拋，但要標記出來。

    只碰 PVE、不碰 DB session，才能丟到執行緒池平行跑。即時 IP 不在這裡查：
    guest agent 沒回應的機器一台要卡 3 秒，交給 live_ip 限時處理。

    選項或規則讀不到時回傳的 ``firewall_enabled=False``／空清單不是現況，
    第三個值 ``read_failed`` 會是 True，呼叫端要把它寫進節點讓前端分辨
    「讀取失敗」與「真的關閉／沒有規則」。
    """
    vmid = int(resource["vmid"])
    node = resource["node"]
    resource_type = resource["type"]

    firewall_enabled = False
    read_failed = False
    try:
        opts = _read_firewall_options(node, vmid, resource_type)
        firewall_enabled = bool(opts.get("enable", False))
    except Exception as e:
        read_failed = True
        logger.warning("拓撲圖 VMID=%s 防火牆選項查詢失敗: %s", vmid, e)
    try:
        rules = list_vm_firewall_rules_strict(node, vmid, resource_type)
    except Exception as e:
        read_failed = True
        logger.warning("拓撲圖 VMID=%s 防火牆規則查詢失敗: %s", vmid, e)
        rules = []

    return firewall_enabled, rules, read_failed


def _probe_topology_vms(
    resources: list[dict],
) -> dict[int, tuple[bool, list[dict], bool]]:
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
    class_info, owner_names = _describe_resource_origins(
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
        firewall_enabled, rules_by_vmid[vmid], firewall_read_failed = probes[vmid]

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
        class_data = class_info.get(db_resource.teaching_class_id) or {}
        nodes.append(
            TopologyNode(
                vmid=vmid,
                name=node_name,
                node_type="vm",
                vm_type=resource.get("type", "qemu"),
                status=status,
                ip_address=ip_address,
                firewall_enabled=firewall_enabled,
                firewall_read_failed=firewall_read_failed,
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
                teaching_class_name=class_data.get("name"),
                # 查不到班級列就不要只給 id：前端分組靠 id、顯示靠名稱，
                # 半份資訊會讓群組標籤變成一串 UUID
                teaching_class_id=(
                    db_resource.teaching_class_id if class_data else None
                ),
                teaching_class_code=class_data.get("code"),
                teaching_class_term=class_data.get("term"),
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


def _ensure_gateway_reachable(session: Session) -> None:
    """撤下／發布要動 Gateway（NAT 或反向代理）前先確認 SSH 連得上。

    只開一條 SSH 連線再關掉：連不上時先擋下，不撤下舊服務。撤下中途同步
    失敗時還原也會失敗，先確認連線才能避免「舊的已撤、新的一個也建不起來」。
    """
    from app.services.network import gateway_service

    with gateway_service.gateway_client_or_502(session):
        pass


def _old_gateway_record_still_present(
    vmid: int, old_service: PublishedService, session: Session
) -> bool:
    """撤下中途失敗時，舊服務的 Gateway 紀錄是否還在 DB。

    NAT 看 vmid＋內部 port＋協定，反向代理看 vmid＋內部 port＋網域；
    僅開放防火牆沒有 DB 紀錄，回 False 走完整的重新建立。
    """
    if old_service.domain:
        from app.repositories import reverse_proxy as rp_repo

        return any(
            rule.internal_port == old_service.port and rule.domain == old_service.domain
            for rule in rp_repo.list_rules_by_vmid(session, vmid)
        )
    if old_service.external_port is not None:
        from app.repositories import nat_rule as nat_repo

        return bool(
            nat_repo.list_rules_by_vmid_and_port(
                session, vmid, old_service.port, old_service.protocol
            )
        )
    return False


def _inbound_rule_present(vmid: int, old_spec: PortSpec) -> bool:
    """PVE 上是否還留著舊服務的入站規則（comment 比對）。

    撤下時 Gateway 已清完、PVE 規則刪不掉的話，入站規則還在、Gateway
    紀錄已撤：還原要補回 Gateway 紀錄，不可再呼叫 ``create_connection``
    （會因 ``connectionAlreadyExists`` 失敗），也不必動 PVE 規則。
    讀不到規則就往外拋，不把「讀取失敗」當成「規則不在」。
    """
    try:
        resource = proxmox_service.find_resource(vmid)
    except NotFoundError:
        return False
    comment = _make_connection_comment(
        "gateway", vmid, old_spec.port, old_spec.protocol
    )
    return any(
        (rule.get("comment") or "").strip() == comment
        for rule in list_vm_firewall_rules_strict(
            resource["node"], vmid, resource["type"]
        )
    )


def _restore_inbound_rule_only(
    vmid: int, old_spec: PortSpec, session: Session
) -> None:
    """舊服務的 Gateway 紀錄還在時，只補回被刪掉的 PVE 入站規則。

    紀錄還在代表撤下中途失敗、NAT／反向代理還沒撤乾淨：不可再呼叫
    ``create_connection``，它會把自己的紀錄當成衝突並回滾。已存在的
    入站規則略過。網域服務再同步一次 nginx：清 DNS 失敗時 nginx 已無
    該網域，DB 列還在，同步會依 DB 把網域補回 Gateway。
    """
    try:
        resource = proxmox_service.find_resource(vmid)
    except NotFoundError:
        raise BadRequestError(t("firewall.targetVmNotFound", vmid=vmid))
    node = resource["node"]
    resource_type = resource["type"]
    comment = _make_connection_comment(
        "gateway", vmid, old_spec.port, old_spec.protocol
    )
    existing_comments = {
        (rule.get("comment") or "").strip()
        for rule in list_vm_firewall_rules_strict(node, vmid, resource_type)
    }
    if comment not in existing_comments:
        create_rule(
            node,
            vmid,
            resource_type,
            {
                "type": "in",
                "action": "ACCEPT",
                **_make_rule_fields(old_spec.port, old_spec.protocol),
                "enable": 1,
                "comment": comment,
            },
        )
    if old_spec.domain:
        from app.services.network import reverse_proxy_service

        reverse_proxy_service.sync_to_gateway(session)


def _restore_gateway_record_only(
    vmid: int, old_spec: PortSpec, session: Session
) -> None:
    """入站規則還在、Gateway 紀錄已撤乾淨時，只補回 Gateway 紀錄，不碰 PVE 規則。

    撤下先清 Gateway、最後才刪 PVE 入站規則：刪 PVE 規則失敗時入站規則
    還在，但網址或對外 port 的紀錄已經沒了，剩下的入站規則沒有對外入口。
    這裡依舊規格重新建立反向代理或 NAT 紀錄；僅開放防火牆沒有 Gateway
    紀錄，什麼都不用做。IP 與建立路徑（``create_connection``）一樣以
    配發紀錄為準，取不到就拋錯，不可猜一個位址寫進 Gateway。
    """
    if not old_spec.domain and old_spec.external_port is None:
        return
    vm_ip = _get_publishable_vm_ip(vmid, session)
    if vm_ip is None:
        raise BadRequestError(
            t("firewall.targetVmNoIpForExternalAccess", vmid=vmid)
        )
    if old_spec.domain:
        from app.services.network import reverse_proxy_service

        reverse_proxy_service.apply_reverse_proxy_rule_for_domain(
            session=session,
            vmid=vmid,
            vm_ip=vm_ip,
            domain=old_spec.domain,
            internal_port=old_spec.port,
            enable_https=old_spec.enable_https,
            allow_indexing=old_spec.allow_indexing,
        )
    elif old_spec.external_port is not None:
        from app.services.network import nat_service

        nat_service.apply_nat_rule(
            session=session,
            vmid=vmid,
            vm_ip=vm_ip,
            external_port=old_spec.external_port,
            internal_port=old_spec.port,
            protocol=old_spec.protocol,
            enforce_pool=False,
        )


def _ensure_external_port_not_reserved(
    external_port: int, protocol: str, session: Session
) -> None:
    """沿用自己原本的對外 port 時，撤下舊規則之前先擋保留 port。

    舊紀錄還在時 ``check_port_available`` 會把自己的紀錄算成已占用，
    配號池也不該套在舊 port 上，所以這裡只查協定、保留 port 與
    Gateway 自用 port，不查占用與配號池。撤下後重新建立時
    ``apply_nat_rule`` 仍會用 ``enforce_pool=False`` 再查一次。
    """
    from app.services.network import nat_service

    nat_service.ensure_forward_protocol(protocol)
    if external_port in nat_service.RESERVED_PORTS or (
        external_port,
        protocol,
    ) in nat_service._gateway_host_ports(session):
        raise BadRequestError(t("nat.reservedPort", port=external_port))


def replace_vm_service(
    vmid: int,
    current: PublishedServiceRef,
    replacement: PublishedServiceCreate,
    session: Session,
) -> PublishedService:
    """換掉一條服務的發布方式：先撤下舊的，再依新設定發布。

    新設定能先檢查的（對外 port 是否可用、網域是否被占用）都在撤下舊的之前
    檢查；撤下或發布新設定失敗時，嘗試把原本的服務發布回去，不讓一次失敗的編輯
    把原本好好的服務弄丟：撤下中途失敗、Gateway 紀錄還在時只補回入站規則；
    Gateway 已清完但 PVE 入站規則還在時，只補回 Gateway 紀錄、不碰入站規則；
    兩者都不成立才完整重新建立。還原也失敗時記 ERROR，仍往外拋原本的例外。
    涉及 Gateway 的撤下之前先確認連得上。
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
    # 沿用原本的對外 port 時，那筆紀錄撤下後就會釋出，不算衝突；
    # 撤下後重新建立也要略過配號池檢查，舊 port 可能是配號池加進來
    # 之前就建立的（例如 8080），只改內部 port 不該被池子擋下
    keeps_own_port = (
        replacement.mode == "port_forward"
        and replacement.external_port is not None
        and old_service.external_port == replacement.external_port
        and old_service.protocol == replacement.protocol
    )
    if replacement.mode == "port_forward" and replacement.external_port is not None:
        if keeps_own_port:
            # 沿用自己的對外 port：撤下舊規則之前先擋保留 port，撤下後
            # 才發現是保留 port 時，還原舊服務也會失敗、原本的服務會弄丟
            _ensure_external_port_not_reserved(
                replacement.external_port, replacement.protocol, session
            )
        else:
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
    # 舊的或新的只要有一方走 Gateway（網域或 port 轉發），撤下前先確認
    # 連得上：連不上就先擋下，別把舊的撤掉再發現還原也失敗。
    if (
        old_service.domain
        or old_service.external_port is not None
        or replacement.domain
        or replacement.external_port is not None
    ):
        _ensure_gateway_reachable(session)
    spec = replacement.to_port_spec()
    try:
        # 撤下也要在 try 裡：撤下中途失敗（例如 PVE 規則已刪、Gateway
        # 同步失敗）時還原舊服務；以前撤下在 try 外，失敗時還原不會執行。
        unpublish_vm_service(vmid, current, session)
        create_connection(
            source_vmid=None,
            target_vmid=vmid,
            ports=[spec],
            session=session,
            enforce_pool=not keeps_own_port,
        )
    except Exception:
        try:
            # 撤下中途失敗時舊服務的 Gateway 紀錄可能還在：只補入站規則，
            # 不可再走 create_connection（會把自己的紀錄當衝突）；紀錄已
            # 撤乾淨但入站規則還在（刪 PVE 規則時失敗）時只補回 Gateway
            # 紀錄，不碰入站規則，再呼叫 create_connection 只會因
            # connectionAlreadyExists 失敗。兩者都不成立才完整重新建立。
            # 還原舊服務一律略過配號池檢查，舊 port 可能是配號池加進來
            # 之前就建立的。
            if _old_gateway_record_still_present(vmid, old_service, session):
                _restore_inbound_rule_only(vmid, old_spec, session)
            elif _inbound_rule_present(vmid, old_spec):
                _restore_gateway_record_only(vmid, old_spec, session)
            else:
                create_connection(
                    source_vmid=None,
                    target_vmid=vmid,
                    ports=[old_spec],
                    session=session,
                    enforce_pool=False,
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


def move_vm_service(
    old_vmid: int,
    old_spec: PortSpec,
    new_vmid: int,
    replacement: PublishedServiceCreate,
    session: Session,
) -> PublishedService:
    """把一條對外網址服務換到另一台 VM：先撤下舊的，再發布到新機器。

    舊的與新的都是網域服務，兩邊都經 Gateway：撤下之前先確認連得上，
    連不上就擋下、什麼都不動。撤下或發布任一步失敗時把舊服務發布回
    原機器——撤下中途失敗、Gateway 紀錄還在時只補回入站規則，不可再
    走 ``create_connection``（會把自己的紀錄當衝突）；紀錄已撤乾淨但
    入站規則還在時只補回 Gateway 紀錄，不碰入站規則；兩者都不成立
    才完整重新建立。還原也失敗時記 ERROR，仍往外拋原本的例外。
    """
    old_service = _service_from_spec(old_spec, firewall_rule_present=True)
    _ensure_gateway_reachable(session)
    new_spec = replacement.to_port_spec()
    try:
        unpublish_vm_service(
            old_vmid,
            PublishedServiceRef(port=old_spec.port, protocol=old_spec.protocol),
            session,
        )
        create_connection(
            source_vmid=None,
            target_vmid=new_vmid,
            ports=[new_spec],
            session=session,
        )
    except Exception:
        try:
            if _old_gateway_record_still_present(old_vmid, old_service, session):
                _restore_inbound_rule_only(old_vmid, old_spec, session)
            elif _inbound_rule_present(old_vmid, old_spec):
                # Gateway 紀錄已撤乾淨、入站規則還在（刪 PVE 規則時失敗）：
                # 只補回 Gateway 紀錄，不碰入站規則；再呼叫
                # create_connection 只會因 connectionAlreadyExists 失敗
                _restore_gateway_record_only(old_vmid, old_spec, session)
            else:
                create_connection(
                    source_vmid=None,
                    target_vmid=old_vmid,
                    ports=[old_spec],
                    session=session,
                    enforce_pool=False,
                )
        except Exception:
            logger.exception(
                "VM %s 的服務 %s/%s 換到 VM %s 失敗，還原原本的發布也失敗",
                old_vmid,
                old_spec.port,
                old_spec.protocol,
                new_vmid,
            )
        raise
    return _service_from_spec(new_spec, firewall_rule_present=True)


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
    # 沒查防火牆的對端：firewall_enabled 是預設值，不可當成「關閉」；
    # 標成讀取失敗，前端沿用狀態不明的畫法。查過且成功才清掉這個標記。
    firewall_read_failed = not with_details
    if with_details:
        try:
            ip_address = _get_vm_ip(vmid, session)
        except Exception as e:  # pragma: no cover - 防禦性
            logger.debug("VMID=%s IP 查詢失敗: %s", vmid, e)
        try:
            opts = _read_firewall_options(resource["node"], vmid, resource["type"])
            firewall_enabled = bool(opts.get("enable", False))
            firewall_read_failed = False
        except Exception as e:
            # 讀不到不是「防火牆關閉」：標記出來，否則前端照樣把失敗當停用
            firewall_read_failed = True
            logger.warning("VMID=%s 防火牆狀態查詢失敗: %s", vmid, e)
    return TopologyNode(
        vmid=vmid,
        name=from_punycode_hostname(resource.get("name", f"VM-{vmid}")),
        node_type="vm",
        vm_type=resource.get("type", "qemu"),
        status=resource.get("status", "unknown"),
        ip_address=ip_address,
        firewall_enabled=firewall_enabled,
        firewall_read_failed=firewall_read_failed,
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
