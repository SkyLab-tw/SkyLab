"""防火牆服務（``services/network/firewall_service``）的不變量。

純函式直接測；會呼叫 PVE 防火牆 API 的同步函式，換成記憶體裡的假 PVE 規則表
（``_FakePveRules``，照 PVE ``Rules.pm`` 的 pos／moveto 語意）來測，不連任何主機。
PVE 規則先匹配先贏，所以這裡的性質大多是「誰排在誰前面」。
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any
from unittest import mock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.exceptions import BadRequestError
from app.services.network import firewall_service as fw

PROTOCOL_PATTERN = r"[a-z0-9-]{1,16}"  # app/schemas/firewall.py 的 _PROTOCOL_PATTERN
UI_PROTOCOLS = ["tcp", "udp", "icmp", "icmpv6", "sctp"]  # ConnectionDialog 提供的選項


# ── 假的 PVE 規則表 ───────────────────────────────────────────────────────


class _FakePveRules:
    """一台機器的防火牆規則；pos 一律等於目前的索引（PVE 每次改動後重新編號）。"""

    def __init__(self, rules: list[dict[str, Any]]) -> None:
        self.rules = [{k: v for k, v in r.items() if k != "pos"} for r in rules]
        self.calls = 0

    # proxmoxer 的 ``.rules`` 端點
    def get(self) -> list[dict[str, Any]]:
        self.calls += 1
        return [{**rule, "pos": index} for index, rule in enumerate(self.rules)]

    def post(self, **fields: Any) -> None:
        self.calls += 1
        # 照真實 PVE：create_rule 不讀 pos，一律插在最上面
        fields.pop("pos", None)
        self.rules.insert(0, fields)

    def __call__(self, pos: Any) -> _FakeRuleAt:
        index = int(pos)
        if not 0 <= index < len(self.rules):
            raise ValueError(f"no rule at pos {pos}")
        return _FakeRuleAt(self, index)


class _FakeRuleAt:
    def __init__(self, table: _FakePveRules, index: int) -> None:
        self.table = table
        self.index = index

    def put(self, **fields: Any) -> None:
        self.table.calls += 1
        rules = self.table.rules
        if "moveto" in fields:
            moveto = int(fields["moveto"])
            if moveto == self.index:
                return
            rule = rules[self.index]
            moved: list[dict[str, Any]] = []
            for i, other in enumerate(rules):
                if i == self.index:
                    continue
                if i == moveto:
                    moved.append(rule)
                moved.append(other)
            if moveto >= len(rules):
                moved.append(rule)
            self.table.rules = moved
            return
        rules[self.index] = {**rules[self.index], **fields}

    def delete(self) -> None:
        self.table.calls += 1
        del self.table.rules[self.index]


class _FakeOptions:
    def __init__(self, options: dict[str, Any]) -> None:
        self.options = dict(options)
        self.puts: list[dict[str, Any]] = []

    def get(self) -> dict[str, Any]:
        return dict(self.options)

    def put(self, **fields: Any) -> None:
        self.puts.append(fields)
        self.options.update(fields)


class _FakeFirewall:
    def __init__(self, table: _FakePveRules, options: _FakeOptions | None = None) -> None:
        self.rules = table
        self.options = options or _FakeOptions({})


@contextmanager
def _fake_pve(rules: list[dict[str, Any]]):
    table = _FakePveRules(rules)
    with mock.patch.object(fw, "_firewall_api", return_value=_FakeFirewall(table)):
        yield table


# ── 產生規則清單 ──────────────────────────────────────────────────────────

DESTS = ["10.10.0.0/16", "192.168.1.0/24", "172.16.5.9", "203.0.113.0/24", "mgmt-net"]

gateway_default = st.just(
    {"type": "out", "action": "ACCEPT", "comment": fw._GATEWAY_COMMENT}
)
unrestricted_accept = st.fixed_dictionaries(
    {"type": st.just("out"), "action": st.sampled_from(["ACCEPT", "accept"])},
    optional={"proto": st.sampled_from(["tcp", "udp"]), "comment": st.text(max_size=6)},
)
whitelist = st.builds(
    lambda dest, a, b: {
        "type": "out",
        "action": "ACCEPT",
        "dest": dest,
        "comment": f"SkyLab:{a}->{b}:22/tcp",
    },
    st.sampled_from(["10.0.0.5", "10.0.0.6"]),
    st.integers(100, 105),
    st.integers(100, 105),
)
inbound = st.fixed_dictionaries(
    {"type": st.just("in"), "action": st.sampled_from(["ACCEPT", "DROP"])},
    optional={"source": st.just("10.0.0.0/24"), "comment": st.text(max_size=6)},
)
legacy = st.sampled_from(
    [
        {"type": "out", "action": "DROP", "dest": "10.1.0.0/16", "comment": "campus-cloud:block-extra:1a2b3c4d"},
        {"type": "out", "action": "DROP", "dest": "10.0.0.0/24", "comment": fw._LEGACY_BLOCK_LOCAL},
        {"type": "out", "action": "DROP", "dest": "10.9.9.9", "comment": "campus-cloud:block-proxmox-host"},
    ]
)  # fmt: skip


def _block(dest: str, written_dest: str | None = None) -> dict[str, Any]:
    return {
        "type": "out",
        "action": "DROP",
        "dest": written_dest or dest,
        "enable": 1,
        "comment": fw._extra_block_comment(dest),
    }


@st.composite
def rule_tables(draw: st.DrawFn) -> list[dict[str, Any]]:
    """一台機器上可能出現的規則；同一個封鎖網段最多一條（實際上也只會有一條）。"""
    others = draw(
        st.lists(
            st.one_of(gateway_default, unrestricted_accept, whitelist, inbound, legacy),
            max_size=7,
        )
    )
    blocked = draw(st.lists(st.sampled_from(DESTS), unique=True, max_size=4))
    blocks = [
        # 偶爾有人在 PVE 上改過 dest：comment 還是舊網段的雜湊
        _block(dest, draw(st.sampled_from([None, None, "198.51.100.0/24"])))
        for dest in blocked
    ]
    return draw(st.permutations(others + blocks))


def _is_unrestricted_accept(rule: dict[str, Any]) -> bool:
    return (
        rule.get("type") == "out"
        and str(rule.get("action") or "").upper() == "ACCEPT"
        and not rule.get("dest")
    )


def _is_block(rule: dict[str, Any]) -> bool:
    return str(rule.get("comment") or "").startswith(fw._BLOCK_EXTRA_PREFIX)


def _blocks_come_first(rules: list[dict[str, Any]]) -> bool:
    """每一條封鎖規則都排在每一條「不限目的的 out ACCEPT」前面。"""
    accepts = [i for i, r in enumerate(rules) if _is_unrestricted_accept(r)]
    blocks = [i for i, r in enumerate(rules) if _is_block(r)]
    return not accepts or not blocks or max(blocks) < min(accepts)


def _is_whitelist(rule: dict[str, Any]) -> bool:
    """平台建立的機器間連線：可以排在封鎖規則前面，重排時會跟著封鎖規則一起搬。"""
    return "->" in str(rule.get("comment") or "")


def _first_shadow_pos(rules: list[dict[str, Any]]) -> int:
    """第一條會蓋過封鎖 DROP 的 out ACCEPT 在哪裡（受信任白名單不算）。"""
    return next(
        (i for i, r in enumerate(rules) if fw._may_shadow_blocks(r)),
        len(rules),
    )


def _own(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rules if not _is_block(r) and not _is_whitelist(r)]


def _contested(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """連線與可能和它重疊的封鎖規則（mgmt-net 是別名，範圍不明）：先後就是放不放行。"""
    return [
        r for r in rules
        if _is_whitelist(r) or (_is_block(r) and r.get("dest") == "mgmt-net")
    ]


def _keyed(rule: dict[str, Any]) -> tuple:
    return tuple(sorted((k, str(v)) for k, v in rule.items() if k != "pos"))


# ── 封鎖規則的位置 ────────────────────────────────────────────────────────


@given(rules=rule_tables())
def test_block_insert_position_beats_every_unrestricted_accept(
    rules: list[dict[str, Any]],
) -> None:
    """新的封鎖 DROP 插在算出來的位置後，排在所有「不限目的的 out ACCEPT」前面，
    而指定了 dest 的白名單等排在它前面的規則原地不動。

    Regression: 19fd61fa 封鎖規則原本插在最後，gateway:default（不限目的的
    out ACCEPT）先匹配先贏，管理網段的封鎖等於沒有。
    """
    listed = [{**r, "pos": i} for i, r in enumerate(rules)]
    pos = fw.block_rule_insert_pos(listed)
    assert 0 <= pos <= len(rules)
    after = [*rules[:pos], {"type": "out", "action": "DROP", "comment": "new"}, *rules[pos:]]
    drop_index = pos
    assert all(
        drop_index < i for i, r in enumerate(after) if _is_unrestricted_accept(r)
    )
    # 插在第一條不限目的 ACCEPT 的位置，不會不必要地往前塞
    assert not any(_is_unrestricted_accept(r) for r in rules[:pos])


@settings(max_examples=150)
@given(rules=rule_tables())
def test_enforcing_block_order_moves_only_what_is_misplaced(
    rules: list[dict[str, Any]],
) -> None:
    """重排後封鎖規則都在不限目的的 ACCEPT 前面；規則一條不多不少，其餘相對順序不變，
    平台連線和與它重疊的封鎖規則之間的先後也不變；回傳值是原本被壓在下面的封鎖規則數；再跑一次不動任何東西。

    Regression: 19fd61fa 拓撲頁補建「機器 → Internet」的 ACCEPT 後，PVE 把它插在
    最上面，原本排好的封鎖規則又被壓到下面。
    """
    accepts = [i for i, r in enumerate(rules) if _is_unrestricted_accept(r)]
    first_accept = min(accepts) if accepts else len(rules)
    misplaced = sum(1 for i, r in enumerate(rules) if _is_block(r) and i > first_accept)
    with _fake_pve(rules) as table:
        moved = fw.enforce_block_rule_order("pve1", 101, "qemu")
        after = list(table.rules)
        assert fw.enforce_block_rule_order("pve1", 101, "qemu") == 0
        assert table.rules == after
    assert moved == misplaced
    assert _blocks_come_first(after)
    assert sorted(map(_keyed, after)) == sorted(map(_keyed, rules))
    assert _own(after) == _own(rules)
    assert _contested(after) == _contested(rules)
    assert [r for r in after if _is_block(r)] == [r for r in rules if _is_block(r)]


@settings(max_examples=150)
@given(rules=rule_tables(), dest=st.sampled_from(DESTS))
def test_upserting_a_block_rule_is_idempotent_and_well_placed(
    rules: list[dict[str, Any]], dest: str
) -> None:
    """建立或更新一條封鎖規則後：剛好一條、dest 正確、排在不限目的的 ACCEPT 前面；
    其他規則相對順序不變；再做一次回 skipped 且不動任何東西。
    """
    comment = fw._extra_block_comment(dest)
    with _fake_pve(rules) as table:
        first = fw._upsert_marker_rule("pve1", 101, "qemu", dest=dest, comment=comment)
        after = list(table.rules)
        second = fw._upsert_marker_rule("pve1", 101, "qemu", dest=dest, comment=comment)
        assert table.rules == after
    assert second == "skipped"
    assert first in {"created", "updated", "skipped"}
    mine = [r for r in after if r.get("comment") == comment]
    assert len(mine) == 1
    assert mine[0]["dest"] == dest and mine[0]["action"] == "DROP"
    index = after.index(mine[0])
    assert all(index < i for i, r in enumerate(after) if _is_unrestricted_accept(r))
    assert [r for r in after if r.get("comment") != comment] == [
        r for r in rules if r.get("comment") != comment
    ]
    # 新建的封鎖規則（PVE 忽略 pos、插在最上面後再搬）不可插到原本就排在
    # 第一條會蓋過它的 ACCEPT 前面的指定目的白名單前面；mgmt-net 範圍不明，
    # 與白名單重疊的判斷會把白名單當成會蓋過它，所以那種情形不套這條
    if first == "created" and dest != "mgmt-net":
        shadow = _first_shadow_pos(rules)
        assert sum(1 for r in after[:index] if _is_whitelist(r)) == sum(
            1 for r in rules[:shadow] if _is_whitelist(r)
        )


@settings(max_examples=150)
@given(rules=rule_tables(), targets=st.lists(st.sampled_from(DESTS), max_size=4))
def test_syncing_extra_blocks_converges_to_the_configured_list(
    rules: list[dict[str, Any]], targets: list[str]
) -> None:
    """同步後每個設定的網段剛好一條封鎖規則、舊的與改名前的封鎖規則都清掉；
    其他規則（含保護 PVE 主機的 block-proxmox-host）一條不少、順序不變；平台連線和
    與它重疊的封鎖規則之間的先後也不變。

    Regression: 19fd61fa 孤兒清理原本由前往後刪，刪掉一條後面的 pos 往前遞補，
    接著刪到的是別條規則；改名前的 campus-cloud:block-* 也一直沒清。
    """
    with _fake_pve(rules) as table:
        stats = fw._apply_extra_block_rules("pve1", 101, "qemu", targets)
        after = list(table.rules)
    assert stats["errors"] == []
    desired = {fw._extra_block_comment(d): d for d in targets}
    blocks = {r["comment"]: r for r in after if _is_block(r)}
    assert len([r for r in after if _is_block(r)]) == len(blocks)
    assert {c: r["dest"] for c, r in blocks.items()} == desired
    assert not any(
        fw.is_stale_block_comment(str(r.get("comment") or ""), set(desired))
        for r in after
    )
    assert _blocks_come_first(after)
    kept = [
        r
        for r in rules
        if not _is_block(r)
        and not fw.is_stale_block_comment(str(r.get("comment") or ""), set(desired))
    ]
    assert _own(after) == _own(kept)
    contested = _contested(rules)
    if "mgmt-net" in targets and any(_is_block(r) for r in contested):
        assert _contested(after) == contested
    else:
        assert [r for r in after if _is_whitelist(r)] == [
            r for r in rules if _is_whitelist(r)
        ]
    assert len(stats["created"]) + len(stats["updated"]) + len(stats["skipped"]) == len(
        desired
    )


@given(
    desired=st.sets(st.sampled_from(DESTS)).map(
        lambda ds: {fw._extra_block_comment(d) for d in ds}
    ),
    other=st.sampled_from(
        [
            fw._GATEWAY_COMMENT,
            fw._GATEWAY_FULL_ACCESS_COMMENT,
            fw._PLATFORM_SSH_COMMENT,
            "campus-cloud:block-proxmox-host",
            "SkyLab:101->102:22/tcp",
            "SkyLab:class-net:abcd1234:101>102:tcp",
            "",
            "my rule",
        ]
    ),
)
def test_stale_block_comment_classification(desired: set[str], other: str) -> None:
    """設定中的封鎖規則不算孤兒；改名前的封鎖規則一律是孤兒；其他規則一律不碰。"""
    for comment in desired:
        assert not fw.is_stale_block_comment(comment, desired)
    for dest in DESTS:
        comment = fw._extra_block_comment(dest)
        assert fw.is_stale_block_comment(comment, desired) == (comment not in desired)
    assert fw.is_stale_block_comment("campus-cloud:block-extra:deadbeef", desired)
    assert fw.is_stale_block_comment(fw._LEGACY_BLOCK_LOCAL, desired)
    assert not fw.is_stale_block_comment(other, desired)


# ── 防火牆選項 ────────────────────────────────────────────────────────────

firewall_options = st.fixed_dictionaries(
    {},
    optional={
        "enable": st.sampled_from([0, 1]),
        "policy_in": st.sampled_from(["DROP", "drop", "ACCEPT", "accept", "REJECT", ""]),
        "policy_out": st.sampled_from(["ACCEPT", "DROP"]),
        "log_level_in": st.sampled_from(["nolog", "info"]),
    },
)


@given(options=firewall_options)
def test_boot_restores_firewall_and_inbound_drop(options: dict[str, Any]) -> None:
    """開機檢查後防火牆一定開著、入站策略是 DROP（或沿用 PVE 預設）；其他選項不動；
    已經正確時不寫入任何東西。

    Regression: b05839ef 原本只檢查 enable，防火牆開著但 policy_in 被改成 ACCEPT 時，
    這台對整個實驗室子網敞開（學生之間的隔離全靠每台自己的 policy_in=DROP）。
    """
    opts = _FakeOptions(options)
    firewall = _FakeFirewall(_FakePveRules([]), opts)
    with mock.patch.object(fw, "_firewall_api", return_value=firewall):
        fw.ensure_firewall_enabled("pve1", 101, "qemu")
    after = opts.options
    assert after.get("enable")
    assert not after.get("policy_in") or str(after["policy_in"]).upper() == "DROP"
    for key in ("policy_out", "log_level_in"):
        assert after.get(key) == options.get(key)
    already_ok = bool(options.get("enable")) and (
        not options.get("policy_in") or str(options["policy_in"]).upper() == "DROP"
    )
    assert (opts.puts == []) == already_ok
    assert len(opts.puts) <= 1


# ── 主系統 SSH 規則 ───────────────────────────────────────────────────────

platform_ssh_rows = st.builds(
    lambda src, dport: {
        "type": "in",
        "action": "ACCEPT",
        "source": src,
        "proto": "tcp",
        "dport": dport,
        "enable": 1,
        "comment": fw._PLATFORM_SSH_COMMENT,
    },
    st.sampled_from(["10.0.0.2", "10.0.0.3"]),
    st.sampled_from(["22", 22, "2222"]),
)


@settings(max_examples=150)
@given(
    base=rule_tables(),
    ssh_rows=st.lists(platform_ssh_rows, max_size=3),
    platform_ip=st.one_of(st.none(), st.sampled_from(["10.0.0.2", "10.0.0.3"])),
    data=st.data(),
)
def test_platform_ssh_rule_ends_up_alone_on_top(
    base: list[dict[str, Any]],
    ssh_rows: list[dict[str, Any]],
    platform_ip: str | None,
    data: st.DataObject,
) -> None:
    """設了主系統 IP：剛好一條主系統 SSH 規則、排在 pos 0、內容正確；清空：一條都不留。
    其他規則不受影響；再同步一次回 skipped、不動任何東西。

    Regression: 0feaacd9 機器入站一律 policy_in=DROP，導師檢查從主系統 SSH 連不進
    機器；規則要固定在最上面，擁有者自己加的入站 DROP 才蓋不掉它。
    """
    rules = data.draw(st.permutations(base + ssh_rows))
    with _fake_pve(rules) as table:
        fw._apply_platform_ssh_rule("pve1", 101, "qemu", platform_ip)
        after = list(table.rules)
        again = fw._apply_platform_ssh_rule("pve1", 101, "qemu", platform_ip)
        assert table.rules == after
    assert again == "skipped"
    ssh = [r for r in after if r.get("comment") == fw._PLATFORM_SSH_COMMENT]
    if platform_ip is None:
        assert ssh == []
    else:
        assert len(ssh) == 1 and after[0] is ssh[0]
        assert fw._rule_matches(ssh[0], fw._platform_ssh_rule(platform_ip))
    assert [r for r in after if r.get("comment") != fw._PLATFORM_SSH_COMMENT] == [
        r for r in rules if r.get("comment") != fw._PLATFORM_SSH_COMMENT
    ]


# ── 連線規則的 comment ────────────────────────────────────────────────────

vmids = st.integers(100, 999_999_999)
ports = st.integers(0, 65535)
endpoints = st.one_of(
    st.tuples(vmids, vmids),
    st.tuples(st.just("gateway"), vmids),
    st.tuples(vmids, st.just("gateway")),
)


def _expected_parse(source: Any, target: Any, port: int, protocol: str) -> dict:
    if target == "gateway":
        return {"type": "gateway_connection", "source_vmid": source, "port": port, "protocol": protocol}
    if source == "gateway":
        return {"type": "internet_connection", "target_vmid": target, "port": port, "protocol": protocol}
    return {
        "type": "connection",
        "source_vmid": source,
        "target_vmid": target,
        "port": port,
        "protocol": protocol,
    }  # fmt: skip


@given(ends=endpoints, port=ports, protocol=st.sampled_from(UI_PROTOCOLS))
def test_connection_comments_round_trip_for_ui_protocols(
    ends: tuple[Any, Any], port: int, protocol: str
) -> None:
    """連線畫面提供的協定：寫進 PVE 的 comment 解析回來就是原本的連線。"""
    source, target = ends
    comment = fw._make_connection_comment(source, target, port, protocol)
    assert fw._parse_connection_comment(comment) == _expected_parse(
        source, target, port, protocol
    )
    assert fw._parse_topology_comment(comment) == fw._parse_connection_comment(comment)


@given(ends=endpoints, port=ports, protocol=st.from_regex(PROTOCOL_PATTERN, fullmatch=True))
def test_connection_comments_round_trip_for_every_accepted_protocol(
    ends: tuple[Any, Any], port: int, protocol: str
) -> None:
    """API 接受的任何協定（``^[a-z0-9-]{1,16}$``）寫成 comment 後都解析得回來。

    ``create_connection`` 用 ``_make_connection_comment`` 寫規則，拓撲圖與
    ``delete_connection``（``_delete_matching_rules``）用 ``_parse_connection_comment``
    讀回來；解析不回來的規則畫面上看不到、也刪不掉。Hypothesis 的最小反例：
    ``_make_connection_comment("gateway", 100, 0, "0")`` → ``SkyLab:gateway->100:0``
    （無端口協定要求字母開頭）；``ipv6-icmp`` 這類含連字號的協定不論有沒有 port 都解析不回來。
    """
    source, target = ends
    comment = fw._make_connection_comment(source, target, port, protocol)
    assert fw._parse_connection_comment(comment) == _expected_parse(
        source, target, port, protocol
    )


@given(
    scope=st.text(alphabet="0123456789abcdef", min_size=8, max_size=8),
    prefix=st.sampled_from(["SkyLab:class-net:", "SkyLab:practice-net:"]),
    source=vmids,
    target=vmids,
    protocol=st.sampled_from([*UI_PROTOCOLS, "any"]),
    port=st.one_of(st.none(), st.integers(1, 65535)),
)
def test_environment_rule_comments_round_trip(
    scope: str, prefix: str, source: int, target: int, protocol: str, port: int | None
) -> None:
    """課程／快速練習拓撲規則的 comment（``class_network_service.plan_one_way`` 的格式）
    解析回來是同一條連線，並標成拓撲管理（一般刪除連線碰不到）；畫成拓撲連線時也帶這個標記。

    Regression: 1d24c6c6 課程拓撲規則（class-net）原本不在拓撲圖上。
    Regression: 04f19d00 快速練習拓撲規則（practice-net）也要顯示並鎖定，不能從一般連線刪除。
    """
    service = protocol if port is None else f"{protocol}/{port}"
    comment = f"{prefix}{scope}:{source}>{target}:{service}"
    parsed = fw._parse_topology_comment(comment)
    assert parsed == {
        "type": "connection",
        "source_vmid": source,
        "target_vmid": target,
        "protocol": protocol,
        "port": port or 0,
        "topology_managed": True,
    }
    # 一般連線的解析器（也給刪除用）不能認得它
    assert fw._parse_connection_comment(comment) is None
    (edge,) = fw._edges_from_rules({target: [{"comment": comment}]})
    assert (edge.source_vmid, edge.target_vmid) == (source, target)
    assert edge.topology_managed is True


# ── 規則 → 拓撲連線 ──────────────────────────────────────────────────────

connection_specs = st.tuples(endpoints, ports, st.sampled_from(UI_PROTOCOLS))


@given(specs=st.lists(connection_specs, max_size=6), data=st.data())
def test_edges_do_not_depend_on_which_side_was_read_or_in_what_order(
    specs: list[tuple[tuple[Any, Any], int, str]], data: st.DataObject
) -> None:
    """同一條 VM 間連線的 comment 同時寫在來源與目標上：兩邊都讀到、只讀到一邊、
    規則順序打亂，得到的連線與 port 都一樣，同一個 port 只列一次。"""
    one_side: dict[int, list[dict]] = {}
    both_sides: dict[int, list[dict]] = {}
    for (source, target), port, protocol in specs:
        comment = fw._make_connection_comment(source, target, port, protocol)
        holder = target if target != "gateway" else source
        one_side.setdefault(holder, []).append({"comment": comment})
        both_sides.setdefault(holder, []).append({"comment": comment})
        if source != "gateway" and target != "gateway":
            both_sides.setdefault(source, []).append({"comment": comment})
    shuffled = {
        vmid: data.draw(st.permutations(rows))
        for vmid, rows in data.draw(st.permutations(list(both_sides.items())))
    }

    def summary(rules_by_vmid: dict[int, list[dict]]) -> dict:
        edges = fw._edges_from_rules(rules_by_vmid)
        result = {}
        for edge in edges:
            key = (edge.source_vmid, edge.target_vmid)
            assert key not in result
            ports_seen = [(p.port, p.protocol) for p in edge.ports]
            assert len(ports_seen) == len(set(ports_seen))
            result[key] = set(ports_seen)
        return result

    expected = summary(one_side)
    assert summary(both_sides) == expected
    assert summary(shuffled) == expected


@given(
    comments=st.lists(
        st.one_of(
            st.from_regex(r"SkyLab:[0-9]{1,6}->[0-9]{1,6}:[0-9]{1,6}/\w{1,20}", fullmatch=True),
            st.from_regex(r"SkyLab:gateway->[0-9]{1,6}:[a-zA-Z]\w{0,20}", fullmatch=True),
            st.text(max_size=20).map(lambda s: "SkyLab:" + s),
        ),
        max_size=4,
    )
)
def test_any_rule_comment_never_breaks_the_topology(comments: list[str]) -> None:
    """不論規則的 comment 寫了什麼，解析成拓撲連線都不會拋例外。

    comment 是使用者可寫的欄位：``POST /firewall/{vmid}/rules`` 只擋「修改／刪除」
    SkyLab 管理的規則，不擋新規則用 ``SkyLab:`` 開頭的 comment，PVE 管理員也可能
    手改。``_parse_connection_comment`` 用 ``\\d+``／``\\w+`` 收下的值，
    ``_add_edge_port`` 再建成 ``PortSpec`` 時會被拒絕（port > 65535、協定超過 16 字
    或含大寫以外的非 ``[a-z0-9-]`` 字元），``ValidationError`` 一路拋到
    ``get_topology``，路由回 500，這台機器所在的整張拓撲圖都打不開。
    讀規則那一層（``get_connections_from_rules``）對單台失敗是略過不擋的，
    解析這一層卻沒有。Hypothesis 的最小反例：``SkyLab:0->0:70000/0``。
    """
    fw._edges_from_rules({101: [{"comment": c} for c in comments]})


@given(
    comment=st.one_of(
        st.none(),
        st.text(max_size=40),
        st.builds(
            lambda pad, rest: pad + "SkyLab:" + rest,
            st.text(alphabet=" \t\n\u3000", max_size=3),
            st.text(max_size=20),
        ),
    )
)
def test_a_comment_users_may_write_is_never_a_platform_rule(comment: str | None) -> None:
    """使用者寫得進去的備註，存進 PVE 再讀回來（前後空白可能被去掉）都不會被當成平台管理的規則。

    建立與修改規則的 API 原本不擋 SkyLab: 開頭的備註：寫出來的規則被規則 API 當成
    平台管理的（不能改、不能刪），格式又不是連線介面認得的，使用者自己就再也動不了它。
    """
    try:
        fw.ensure_comment_not_reserved(comment)
    except BadRequestError:
        assert comment is not None and comment.strip().startswith(fw._CC_PREFIX)
        return
    stored = (comment or "").strip()
    assert not stored.startswith(fw._CC_PREFIX)
    assert fw._parse_topology_comment(stored) is None


@given(comment=st.text(max_size=40))
def test_parsers_are_total_on_arbitrary_text(comment: str) -> None:
    """任何字串交給 comment 解析器都只會得到 dict 或 None，不會拋例外。"""
    for parse in (
        fw._parse_connection_comment,
        fw._parse_environment_network_comment,
        fw._parse_topology_comment,
    ):
        result = parse(comment)
        assert result is None or isinstance(result, dict)
        if result is not None:
            assert comment.startswith(fw._CC_PREFIX)
            assert re.match(r"^(gateway_default|gateway_connection|internet_connection|connection)$", result["type"])
