"""自訂出站規則與管理員封鎖網段（block-extra）誰先誰後的判斷，全部是純函式。

PVE 的規則先匹配先贏，新增的規則又一律插在最上面（``pos`` 會被忽略），所以機器
擁有者自己寫一條 out ACCEPT 就會蓋過封鎖用的 out DROP。能排在封鎖規則前面的只有：

- 平台自己建立、指定了目的的連線規則（VM 對 VM、課程互通）
- 管理員明確放行的例外：備註以 ``SkyLab:admin-allow`` 開頭。這個開頭是平台保留的，
  一般使用者寫不出來，所以可以拿來分辨是誰放行的

規則以外的事（讀寫 PVE、權限）在 ``firewall_service``。
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Iterable, Mapping
from typing import Any

BLOCK_EXTRA_PREFIX = "SkyLab:block-extra:"
ADMIN_ALLOW_COMMENT = "SkyLab:admin-allow"

# PVE 的 copy_rule_data：這兩個值代表「把欄位拿掉」
_PVE_UNSET_VALUES = frozenset({"", "-"})
# 不屬於規則內容的欄位：讀取時的狀態，以及 PVE 讀取時依內容算出來附上的
_VOLATILE_FIELDS = frozenset({"pos", "digest", "ipversion", "errors"})

_Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def is_block_rule(rule: Mapping[str, Any]) -> bool:
    return str(rule.get("comment") or "").strip().startswith(BLOCK_EXTRA_PREFIX)


def is_admin_allow_comment(comment: str | None) -> bool:
    """備註是不是「管理員放行」標記（標記本身，或後面用冒號接管理員寫的備註）。"""
    text = comment or ""
    return text == ADMIN_ALLOW_COMMENT or text.startswith(f"{ADMIN_ALLOW_COMMENT}:")


def admin_allow_comment(note: str | None) -> str:
    """把管理員寫的備註接在標記後面；已經帶標記的原樣保留。"""
    text = (note or "").strip()
    if text in _PVE_UNSET_VALUES:
        return ADMIN_ALLOW_COMMENT
    if is_admin_allow_comment(text):
        return text
    return f"{ADMIN_ALLOW_COMMENT}: {text}"


def merge_rule(
    existing: Mapping[str, Any], changes: Mapping[str, Any]
) -> dict[str, Any]:
    """PVE 套用 ``changes`` 之後規則會長怎樣（空字串與 ``-`` 代表清掉那個欄位）。"""
    merged = {k: v for k, v in existing.items() if v is not None}
    for key, value in changes.items():
        if value is None:
            continue
        if str(value) in _PVE_UNSET_VALUES:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def is_out_accept(rule: Mapping[str, Any]) -> bool:
    return (
        rule.get("type") == "out" and str(rule.get("action") or "").upper() == "ACCEPT"
    )


def is_enabled(rule: Mapping[str, Any]) -> bool:
    value = rule.get("enable")
    return True if value is None else bool(int(value))


def rule_content(rule: Mapping[str, Any]) -> dict[str, Any]:
    """規則真正寫得進去的內容：去掉 PVE 讀取時附上的欄位與值為 None 的欄位。

    這些欄位（``pos``、``digest``、PVE 依來源或目的 IP 推算的 ``ipversion``、
    讀取錯誤的 ``errors``）只在讀取時出現，新增規則的 API 不接受：原樣送回
    會被 PVE 回 400，所以要寫回 PVE 的規則一律先過這裡。
    """
    return {
        k: v for k, v in rule.items() if k not in _VOLATILE_FIELDS and v is not None
    }


def same_rule(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """是不是同一條規則：只比寫得進去的內容，不比位置、digest 與 PVE 推算的欄位。"""
    return {
        k: str(v) for k, v in rule_content(left).items()
    } == {k: str(v) for k, v in rule_content(right).items()}


def _networks(value: str | None) -> list[_Network] | None:
    """把 PVE 的位址欄位（單一 IP、CIDR、範圍、逗號清單）拆成網段。

    PVE 的別名、IP set 與簡寫位址無從得知範圍，回 None，由呼叫端當成「不確定」。
    """
    networks: list[_Network] = []
    for item in str(value or "").split(","):
        start, dash, end = item.strip().partition("-")
        try:
            if dash:
                networks.extend(
                    ipaddress.summarize_address_range(
                        ipaddress.ip_address(start), ipaddress.ip_address(end)
                    )
                )
            else:
                networks.append(ipaddress.ip_network(start, strict=False))
        except (TypeError, ValueError):
            return None
    return networks


def may_overlap_blocks(dest: str, rules: Iterable[Mapping[str, Any]]) -> bool:
    """``dest`` 有沒有可能碰到機器上的封鎖網段；判斷不出來一律當成會。"""
    targets = _networks(dest)
    for rule in rules:
        if not is_block_rule(rule):
            continue
        blocked = _networks(rule.get("dest"))
        if targets is None or blocked is None:
            return True
        if any(target.overlaps(net) for target in targets for net in blocked):
            return True
    return False


def is_inside_blocks(dest: str, rules: Iterable[Mapping[str, Any]]) -> bool:
    """``dest`` 是不是整個落在封鎖網段裡：排在封鎖規則後面的話完全不會生效。"""
    targets = _networks(dest)
    if targets is None:
        return False
    blocked = [
        net
        for rule in rules
        if is_block_rule(rule)
        for net in (_networks(rule.get("dest")) or [])
    ]
    return all(
        any(
            target.version == net.version and target.subnet_of(net)  # type: ignore[arg-type]
            for net in blocked
        )
        for target in targets
    )


def next_block_lift(
    rules: Iterable[Mapping[str, Any]],
    pos: int,
    is_trusted: Callable[[Mapping[str, Any]], bool],
) -> tuple[int, int] | None:
    """把 ``pos`` 後面的封鎖規則依原本的順序搬到 ``pos`` 前面，下一步該搬哪一條。

    回傳 PVE 的 ``(pos, moveto)``；後面已經沒有封鎖規則就回 None。

    ``is_trusted`` 認得可以排在封鎖規則前面的放行（管理員的例外、平台建立的機器間
    連線）。它們和封鎖規則誰先誰後就是「放不放行」本身，搬的時候不能改變：往前跳過
    較新的封鎖規則會把它解除，被較舊的封鎖規則跳過則會跟著失效。只有和排在它後面的
    封鎖規則重疊時才需要一起搬。
    """
    later = sorted(
        (r for r in rules if int(r["pos"]) > pos), key=lambda r: int(r["pos"])
    )
    blocks = [r for r in later if is_block_rule(r)]
    for rule in later:
        # 第一條封鎖規則前面才輪得到放行先搬；排在它後面的，等它搬完下一輪再看
        if is_block_rule(rule):
            return int(rule["pos"]), pos
        if is_trusted(rule) and may_overlap_blocks(str(rule.get("dest") or ""), blocks):
            return int(rule["pos"]), pos
    return None


def next_block_move(
    rules: Iterable[Mapping[str, Any]],
    pos: int,
    is_trusted: Callable[[Mapping[str, Any]], bool],
) -> tuple[int, int] | None:
    """讓所有封鎖規則都排到位置 ``pos`` 那條 ACCEPT 前面，下一步該搬哪一條。

    回傳 PVE 的 ``(pos, moveto)``；已經排好就回 None。``moveto`` 是「插到原本那個
    位置的規則前面」，往下搬時實際會落在 ``moveto - 1``。

    兩條之間沒有使用者自己的出站規則時，把 ACCEPT 往下搬一次就好；有的話改把封鎖
    規則往上搬（``next_block_lift``），使用者自己那些規則的先後才不會變。
    """
    rules = list(rules)
    blocks = [int(r["pos"]) for r in rules if is_block_rule(r) and int(r["pos"]) > pos]
    if not blocks:
        return None
    last = max(blocks)
    between = [r for r in rules if pos < int(r["pos"]) < last]
    if all(is_block_rule(r) or r.get("type") == "in" or is_trusted(r) for r in between):
        return pos, last + 1
    return next_block_lift(rules, pos, is_trusted)


__all__ = [
    "ADMIN_ALLOW_COMMENT",
    "BLOCK_EXTRA_PREFIX",
    "admin_allow_comment",
    "is_admin_allow_comment",
    "is_block_rule",
    "is_enabled",
    "is_inside_blocks",
    "is_out_accept",
    "may_overlap_blocks",
    "merge_rule",
    "next_block_lift",
    "next_block_move",
    "rule_content",
    "same_rule",
]
