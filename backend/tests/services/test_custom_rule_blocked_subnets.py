"""使用者自己寫的出站規則不能蓋過管理員的封鎖網段。

假的 PVE 照上游 pve-firewall 的行為：新增規則一律插在最上面（``pos`` 被忽略）、
``moveto`` 是「插到原本那個位置前面」、空字串會清掉欄位、寫入時核對 digest。
規則先匹配先贏，所以測試直接模擬一個封包打到封鎖網段會被放行還是丟棄，而且
每改動一次就看一次：中途只要放行過，趁機建立的連線之後也不會斷。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import uuid
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.api.routes import firewall as routes
from app.exceptions import (
    AppError,
    BadRequestError,
    ConflictError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.schemas.firewall import FirewallRuleCreate, FirewallRuleUpdate, PortSpec
from app.services.network import firewall_service as fw

BLOCKED = "192.168.100.0/24"
BLOCKED_HOST = "192.168.100.2"
OTHER_BLOCKED = "172.16.0.0/12"
NEWER_BLOCKED = "192.168.200.0/24"
NEWER_BLOCKED_HOST = "192.168.200.5"
RESOURCE = {"node": "pve1", "type": "qemu"}

GATEWAY = {
    "type": "out",
    "action": "ACCEPT",
    "enable": 1,
    "comment": "SkyLab:gateway:default",
}
SSH_IN = {
    "type": "in",
    "action": "ACCEPT",
    "source": "10.10.0.5",
    "enable": 1,
    "comment": "SkyLab:platform:ssh",
}
TOPOLOGY = {
    "type": "out",
    "action": "ACCEPT",
    "dest": "10.10.0.19",
    "enable": 1,
    "comment": "SkyLab:class-net:704664cd:441>487:tcp/16000",
}


def _block(dest: str) -> dict[str, Any]:
    return {
        "type": "out",
        "action": "DROP",
        "dest": dest,
        "enable": 1,
        "comment": fw._extra_block_comment(dest),
    }


def _admin_exception(dest: str) -> dict[str, Any]:
    return {
        "type": "out",
        "action": "ACCEPT",
        "dest": dest,
        "enable": 1,
        "comment": f"SkyLab:admin-allow: {dest}",
    }


# ─── 假的 PVE ─────────────────────────────────────────────────────────────────


class FakePve:
    def __init__(self, rules: list[dict[str, Any]]) -> None:
        self.rules = [dict(r) for r in rules]
        self.history: list[list[dict[str, Any]]] = []
        # 每次寫入前呼叫，可以拋錯模擬 PVE 失敗，或偷改規則表模擬別人同時在改
        self.before_write: Callable[[str, int | None, dict[str, Any]], None] = (
            lambda *_a: None
        )

    def digest(self) -> str:
        raw = json.dumps(self.rules, sort_keys=True).encode()
        return hashlib.sha1(raw).hexdigest()

    def listed(self) -> list[dict[str, Any]]:
        digest = self.digest()
        listed = [{**r, "pos": i, "digest": digest} for i, r in enumerate(self.rules)]
        for rule in listed:
            # verify_rule：位址是 IP 時，讀回來的規則會多一個推算出來的 ipversion
            address = str(rule.get("dest") or rule.get("source") or "")
            if fw.block_rule_policy._networks(address):
                rule["ipversion"] = 4
        return listed

    def write(self, method: str, pos: int | None, fields: dict[str, Any]) -> None:
        self.before_write(method, pos, fields)
        digest = fields.pop("digest", None)
        if digest is not None and digest != self.digest():
            raise RuntimeError(
                "detected modified configuration - file changed by other user?"
            )
        if pos is not None and pos >= len(self.rules):
            raise RuntimeError(f"no rule at position {pos}")
        getattr(self, f"_{method}")(pos, fields)
        self.history.append([dict(r) for r in self.rules])

    @staticmethod
    def _copy_rule_data(rule: dict[str, Any], fields: dict[str, Any]) -> None:
        for key, value in fields.items():
            if key == "pos" or value is None:
                continue
            if value in ("", "-"):
                rule.pop(key, None)
            else:
                rule[key] = value.strip() if key == "comment" else value

    def _post(self, _pos: None, fields: dict[str, Any]) -> None:
        rule: dict[str, Any] = {}
        self._copy_rule_data(rule, fields)
        rule.setdefault("enable", 0)
        self.rules.insert(0, rule)

    def _put(self, pos: int, fields: dict[str, Any]) -> None:
        moveto = fields.pop("moveto", None)
        if moveto is not None and moveto != pos:
            rule = self.rules[pos]
            moved: list[dict[str, Any]] = []
            for i, other in enumerate(self.rules):
                if i == pos:
                    continue
                if i == moveto:
                    moved.append(rule)
                moved.append(other)
            if moveto >= len(self.rules):
                moved.append(rule)
            self.rules = moved
            return
        delete = fields.pop("delete", "")
        self._copy_rule_data(self.rules[pos], fields)
        for key in filter(None, delete.split(",")):
            self.rules[pos].pop(key, None)

    def _delete(self, pos: int, _fields: dict[str, Any]) -> None:
        del self.rules[pos]

    # proxmoxer 的形狀：firewall.rules.get()/post()、firewall.rules(pos).put()/delete()
    @property
    def firewall(self) -> Any:
        pve = self

        class Rules:
            def get(self) -> list[dict[str, Any]]:
                return pve.listed()

            def post(self, **fields: Any) -> None:
                pve.write("post", None, fields)

            def __call__(self, pos: Any) -> Any:
                return SimpleNamespace(
                    put=lambda **fields: pve.write("put", int(pos), fields),
                    delete=lambda **fields: pve.write("delete", int(pos), fields),
                )

        return SimpleNamespace(
            rules=Rules(),
            options=SimpleNamespace(get=lambda: {}, put=lambda **_kw: None),
        )

    def comments(self) -> list[str | None]:
        return [r.get("comment") for r in self.rules]


def _verdict(rules: list[dict[str, Any]], dest: str, dport: str = "8006") -> str:
    """這台機器連 ``dest``（tcp）時的結果；policy_out 是 ACCEPT。"""
    address = ipaddress.ip_address(dest)
    for rule in rules:
        if rule["type"] != "out" or not int(rule.get("enable", 0)):
            continue
        if rule.get("proto") not in (None, "tcp"):
            continue
        if rule.get("dport") not in (None, dport):
            continue
        if rule.get("dest"):
            networks = fw.block_rule_policy._networks(rule["dest"])
            # 認不得的寫法（別名、簡寫）當成最壞情況：涵蓋所有位址
            if networks is not None and not any(address in n for n in networks):
                continue
        return str(rule["action"])
    return "ACCEPT"


def _never_reached_blocked(pve: FakePve) -> bool:
    return all(_verdict(rules, BLOCKED_HOST) == "DROP" for rules in pve.history)


@pytest.fixture
def pve(monkeypatch: pytest.MonkeyPatch) -> FakePve:
    fake = FakePve([SSH_IN, _block(BLOCKED), _block(OTHER_BLOCKED), GATEWAY])
    monkeypatch.setattr(fw, "_firewall_api", lambda *_a: fake.firewall)
    monkeypatch.setattr(routes, "check_firewall_access", lambda **_kw: None)
    monkeypatch.setattr(routes.audit_service, "log_action", lambda **_kw: None)
    return fake


def _student() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), role="student")


def _admin() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), role="admin")


def _create(user: Any, **fields: Any) -> None:
    routes.create_rule(
        vmid=123,
        rule=FirewallRuleCreate(**{"type": "out", "action": "ACCEPT", **fields}),
        session=object(),  # type: ignore[arg-type]
        current_user=user,
        resource_info=RESOURCE,
    )


def _update(user: Any, pos: int, **fields: Any) -> None:
    routes.update_rule(
        vmid=123,
        pos=pos,
        rule=FirewallRuleUpdate(**fields),
        session=object(),  # type: ignore[arg-type]
        current_user=user,
        resource_info=RESOURCE,
    )


# ─── 建立 ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "dest",
    [
        BLOCKED,
        BLOCKED_HOST,
        "192.168.100.1-192.168.100.9",
        f"{BLOCKED_HOST},172.16.5.9",
    ],
)
def test_student_rule_into_a_blocked_subnet_is_refused(pve: FakePve, dest: str) -> None:
    """報告的觸發情境：學生對自己的機器放行 PVE 管理網段。"""
    before = [dict(r) for r in pve.rules]
    with pytest.raises(BadRequestError):
        _create(_student(), dest=dest)
    assert pve.rules == before
    assert pve.history == []


@pytest.mark.parametrize(
    "dest",
    [
        None,
        "0.0.0.0/0",
        "192.168.0.0/16",
        "192.168.1.1-192.168.200.1",
        "8.8.8.8,192.168.100.2",
        # PVE 收得下、Python 認不得的寫法：別名、IP set、簡寫位址
        "dc/mgmt",
        "+dc/mgmt",
        "192.168/16",
    ],
)
def test_student_rule_covering_a_blocked_subnet_never_lets_traffic_in(
    pve: FakePve, dest: str | None
) -> None:
    _create(_student(), dest=dest, proto="tcp", dport="8006", comment="  my rule ")

    mine = next(r for r in pve.rules if r.get("comment") == "my rule")
    assert mine["enable"] == 1 and mine["dport"] == "8006"
    assert _verdict(pve.rules, BLOCKED_HOST) == "DROP"
    assert _never_reached_blocked(pve)
    # 封鎖網段以外照樣生效
    assert _verdict(pve.rules, "8.8.8.8") == "ACCEPT"


def test_rule_without_comment_leaves_no_placeholder(pve: FakePve) -> None:
    _create(_student(), dest="8.8.8.8")
    (mine,) = [r for r in pve.rules if r.get("dest") == "8.8.8.8"]
    assert mine == {"type": "out", "action": "ACCEPT", "dest": "8.8.8.8", "enable": 1}


def test_disabled_rule_stays_disabled(pve: FakePve) -> None:
    _create(_student(), dest="0.0.0.0/0", enable=0, comment="later")
    mine = next(r for r in pve.rules if r.get("comment") == "later")
    assert mine["enable"] == 0


def test_new_accept_still_beats_the_owners_older_drop(pve: FakePve) -> None:
    """搬的是封鎖規則，使用者自己那些規則仍是新的在前面。"""
    _create(_student(), action="DROP", proto="tcp", comment="no tcp")
    _create(_student(), dest="8.8.8.8", comment="except dns")

    assert _verdict(pve.rules, "8.8.8.8") == "ACCEPT"
    assert _verdict(pve.rules, "1.1.1.1") == "DROP"
    assert _never_reached_blocked(pve)


def test_inbound_and_drop_rules_are_written_directly(pve: FakePve) -> None:
    _create(_student(), type="in", dport="80", proto="tcp", comment="web")
    _create(_student(), action="REJECT", dest="1.1.1.1", comment="no")
    assert pve.comments()[:2] == ["no", "web"]
    assert len(pve.history) == 2


def test_failed_reorder_removes_the_rule(pve: FakePve) -> None:
    before = [dict(r) for r in pve.rules]

    def fail_put(method: str, _pos: int | None, _fields: dict[str, Any]) -> None:
        if method == "put":
            raise RuntimeError("pve down")

    pve.before_write = fail_put
    with pytest.raises(ProxmoxError):
        _create(_student(), dest="0.0.0.0/0")
    assert pve.rules == before
    assert _never_reached_blocked(pve)


def test_leftover_after_total_failure_is_disabled(pve: FakePve) -> None:
    """建立之後 PVE 整個不回應、連收拾都做不到：留下來的規則是停用的。"""

    def only_post(method: str, _pos: int | None, _fields: dict[str, Any]) -> None:
        if method != "post":
            raise RuntimeError("pve down")

    pve.before_write = only_post
    with pytest.raises(ProxmoxError):
        _create(_student(), dest="0.0.0.0/0")
    assert pve.rules[0]["enable"] == 0
    assert _verdict(pve.rules, BLOCKED_HOST) == "DROP"


def test_concurrent_edits_are_retried_against_the_new_table(pve: FakePve) -> None:
    """排到一半別人插了規則：digest 不符，重新找位置再做，不會動到別條。"""
    inserted: list[int] = []

    def intrude(method: str, _pos: int | None, _fields: dict[str, Any]) -> None:
        if method == "put" and len(inserted) < 2:
            inserted.append(1)
            pve.rules.insert(0, {**SSH_IN, "comment": f"other {len(inserted)}"})

    pve.before_write = intrude
    _create(_student(), dest="0.0.0.0/0", comment="mine")

    assert len(inserted) == 2
    assert next(r for r in pve.rules if r.get("comment") == "mine")["enable"] == 1
    assert _verdict(pve.rules, BLOCKED_HOST) == "DROP"
    assert _never_reached_blocked(pve)


def test_endless_concurrent_edits_give_up(pve: FakePve) -> None:
    def intrude(method: str, _pos: int | None, _fields: dict[str, Any]) -> None:
        if method == "put":
            pve.rules[-1] = {**GATEWAY, "log": str(uuid.uuid4())}

    pve.before_write = intrude
    with pytest.raises(ConflictError):
        _create(_student(), dest="0.0.0.0/0", comment="mine")
    assert "mine" not in pve.comments()


# ─── 修改 ─────────────────────────────────────────────────────────────────────


def test_student_cannot_point_an_existing_rule_at_a_blocked_subnet(
    pve: FakePve,
) -> None:
    pve.rules.insert(
        0,
        {
            "type": "out",
            "action": "ACCEPT",
            "dest": "8.8.8.8",
            "enable": 1,
            "comment": "dns",
        },
    )
    with pytest.raises(BadRequestError):
        _update(_student(), 0, dest=BLOCKED)
    assert pve.rules[0]["dest"] == "8.8.8.8"


@pytest.mark.parametrize(
    ("existing", "changes"),
    [
        # 換成更大的範圍
        ({"action": "ACCEPT", "dest": "8.8.8.8", "enable": 1}, {"dest": "0.0.0.0/0"}),
        # 空字串在 PVE 代表清掉 dest，等於不限目的
        ({"action": "ACCEPT", "dest": "8.8.8.8", "enable": 1}, {"dest": ""}),
        ({"action": "ACCEPT", "dest": "8.8.8.8", "enable": 1}, {"dest": "-"}),
        # 把自己的 DROP 改成 ACCEPT
        (
            {"action": "DROP", "dest": "192.168.0.0/16", "enable": 1},
            {"action": "ACCEPT"},
        ),
        # 先建停用的再打開
        ({"action": "ACCEPT", "dest": "192.168.0.0/16", "enable": 0}, {"enable": 1}),
    ],
)
def test_student_update_never_opens_a_blocked_subnet(
    pve: FakePve, existing: dict[str, Any], changes: dict[str, Any]
) -> None:
    pve.rules[:0] = [
        {"type": "out", "comment": "mine", **existing},
        {
            "type": "out",
            "action": "REJECT",
            "dest": "1.1.1.1",
            "enable": 1,
            "comment": "x",
        },
    ]
    _update(_student(), 0, **changes)

    mine = next(r for r in pve.rules if r.get("comment") == "mine")
    assert mine["action"] == "ACCEPT" and mine["enable"] == 1
    assert _verdict(pve.rules, BLOCKED_HOST) == "DROP"
    assert _never_reached_blocked(pve)


def test_turning_on_an_old_bypass_rule_is_refused(pve: FakePve) -> None:
    pve.rules.insert(
        0,
        {
            "type": "out",
            "action": "ACCEPT",
            "dest": BLOCKED,
            "enable": 0,
            "comment": "m",
        },
    )
    with pytest.raises(BadRequestError):
        _update(_student(), 0, enable=1)
    # 關掉一定可以
    pve.rules[0]["enable"] = 1
    _update(_student(), 0, enable=0)
    assert next(r for r in pve.rules if r.get("comment") == "m")["enable"] == 0


def test_update_refuses_when_the_position_now_holds_another_rule(
    pve: FakePve, monkeypatch: pytest.MonkeyPatch
) -> None:
    """檢查之後規則位移：不能把遞補上來的封鎖 DROP 改掉。"""
    pve.rules.insert(
        0,
        {
            "type": "out",
            "action": "DROP",
            "dest": "1.1.1.1",
            "enable": 1,
            "comment": "m",
        },
    )
    stale = pve.listed()
    reads = {"n": 0}

    def _strict(*_a: Any) -> list[dict[str, Any]]:
        # 每次更新：第一次讀（路由的檢查）看到舊快照，之後重讀看到即時清單。
        reads["n"] += 1
        return stale if reads["n"] == 1 else pve.listed()

    monkeypatch.setattr(fw, "list_vm_firewall_rules_strict", _strict)
    del pve.rules[0]
    del pve.rules[0]  # 位置 0 現在是封鎖規則

    def _update_stale(user: Any, **fields: Any) -> None:
        reads["n"] = 0
        _update(user, 0, **fields)

    # 不管改成什麼都回同一種衝突（409），不是 PVE 的英文原文
    with pytest.raises(ConflictError):
        _update_stale(_student(), enable=0)
    with pytest.raises(ConflictError):
        _update_stale(_student(), action="ACCEPT")
    with pytest.raises(ConflictError):
        _update_stale(_admin(), action="ACCEPT", dest=BLOCKED_HOST)
    assert pve.rules[0] == _block(BLOCKED)


def test_update_with_explicit_null_clears_field_on_pve(pve: FakePve) -> None:
    """PUT 送 source=null 要真的清掉來源限制，不能回成功但 PVE 上沒變。"""
    pve.rules.insert(
        0,
        {
            "type": "in",
            "action": "ACCEPT",
            "source": "10.0.0.5",
            "dport": "22",
            "enable": 1,
            "comment": "mine",
        },
    )
    _update(_student(), 0, source=None)
    assert "source" not in pve.rules[0]
    assert pve.rules[0]["dport"] == "22"
    assert pve.rules[0]["action"] == "ACCEPT"


def test_pve_failure_on_update_is_not_reported_as_a_conflict(pve: FakePve) -> None:
    pve.rules.insert(
        0,
        {
            "type": "out",
            "action": "DROP",
            "dest": "1.1.1.1",
            "enable": 1,
            "comment": "m",
        },
    )

    def down(*_args: Any) -> None:
        raise RuntimeError("pve down")

    pve.before_write = down
    with pytest.raises(ProxmoxError) as excinfo:
        _update(_student(), 0, enable=0)
    assert excinfo.value.status_code == 502


# ─── 管理員 ───────────────────────────────────────────────────────────────────


def test_admin_exception_works_and_survives_sync(pve: FakePve) -> None:
    _create(_admin(), dest=BLOCKED_HOST, comment="lab gateway")

    assert pve.rules[0]["comment"] == "SkyLab:admin-allow: lab gateway"
    assert _verdict(pve.rules, BLOCKED_HOST) == "ACCEPT"
    assert _verdict(pve.rules, "192.168.100.3") == "DROP"

    # 之後存 IP 管理、或擁有者加自己的規則，都不會讓例外失效
    fw._apply_extra_block_rules("pve1", 123, "qemu", [BLOCKED, OTHER_BLOCKED])
    _create(_student(), dest="0.0.0.0/0", comment="mine")
    fw.enforce_block_rule_order("pve1", 123, "qemu")
    assert _verdict(pve.rules, BLOCKED_HOST) == "ACCEPT"
    assert _verdict(pve.rules, "192.168.100.3") == "DROP"


def _add_newer_block(pve: FakePve) -> None:
    """管理員先放行 192.168.0.0/16，之後才封鎖 192.168.200.0/24：以較新的封鎖為準。"""
    _create(_admin(), dest="192.168.0.0/16", comment="lab")
    fw._apply_extra_block_rules(
        "pve1", 123, "qemu", [BLOCKED, OTHER_BLOCKED, NEWER_BLOCKED]
    )
    assert _verdict(pve.rules, NEWER_BLOCKED_HOST) == "DROP"
    assert _verdict(pve.rules, BLOCKED_HOST) == "ACCEPT"
    pve.history.clear()


@pytest.mark.parametrize("own_rule_between", [False, True])
@pytest.mark.parametrize(
    "act",
    [
        lambda: _create(_student(), dest="8.8.8.8", comment="dns"),
        lambda: _create(_student(), comment="all"),
        lambda: _create(_admin(), comment="all"),
        lambda: fw.create_connection(123, None, [PortSpec(port=443)]),
        lambda: _update(_student(), 0, action="ACCEPT"),
    ],
    ids=["create", "create-any", "admin-create-any", "gateway", "update"],
)
def test_unrelated_rules_keep_a_newer_block_above_an_older_exception(
    student_vm: FakePve, act: Callable[[], None], own_rule_between: bool
) -> None:
    pve = student_vm
    _add_newer_block(pve)
    # 使用者自己的規則：最上面一條，另外視情況夾一條在例外與較舊的封鎖規則之間
    pve.rules.insert(
        0,
        {
            "type": "out",
            "action": "REJECT",
            "dest": "9.9.9.9",
            "enable": 1,
            "comment": "m",
        },
    )
    if own_rule_between:
        above = next(i for i, r in enumerate(pve.rules) if r.get("dest") == BLOCKED)
        pve.rules.insert(
            above,
            {
                "type": "out",
                "action": "REJECT",
                "dest": "1.1.1.1",
                "enable": 1,
                "comment": "x",
            },
        )

    act()
    fw._apply_extra_block_rules(
        "pve1", 123, "qemu", [BLOCKED, OTHER_BLOCKED, NEWER_BLOCKED]
    )

    for rules in pve.history:
        assert _verdict(rules, NEWER_BLOCKED_HOST) == "DROP"
        # 例外本身也不能因此失效
        assert _verdict(rules, BLOCKED_HOST) == "ACCEPT"


def test_renaming_or_toggling_an_exception_does_not_override_a_newer_block(
    pve: FakePve,
) -> None:
    _add_newer_block(pve)

    def pos() -> int:
        return next(
            i for i, r in enumerate(pve.rules) if "admin-allow" in str(r.get("comment"))
        )

    _update(_admin(), pos(), comment="renamed")
    _update(_admin(), pos(), enable=0)
    _update(_admin(), pos(), enable=1)
    assert pve.rules[pos()]["comment"] == "SkyLab:admin-allow: renamed"
    assert _verdict(pve.rules, NEWER_BLOCKED_HOST) == "DROP"
    assert _verdict(pve.rules, BLOCKED_HOST) == "ACCEPT"

    # 重新指定目的才是新的放行
    _update(_admin(), pos(), dest=NEWER_BLOCKED_HOST)
    assert _verdict(pve.rules, NEWER_BLOCKED_HOST) == "ACCEPT"


@pytest.mark.parametrize("own_rule_between", [False, True])
def test_platform_connection_stays_above_an_overlapping_block(
    pve: FakePve, own_rule_between: bool
) -> None:
    """早期留下、和封鎖網段重疊的平台連線：新增無關的規則不能讓它斷線。"""
    own = {
        "type": "out",
        "action": "REJECT",
        "dest": "1.1.1.1",
        "enable": 1,
        "comment": "x",
    }
    pve.rules = [
        TOPOLOGY,
        *([own] if own_rule_between else []),
        _block("10.10.0.0/16"),
        GATEWAY,
    ]
    _create(_student(), dest="8.8.8.8", comment="dns")
    for rules in pve.history:
        assert _verdict(rules, "10.10.0.19") == "ACCEPT"
        assert _verdict(rules, "10.10.0.20") == "DROP"


_SYNCS = pytest.mark.parametrize(
    "sync",
    [
        lambda: fw._apply_extra_block_rules(
            "pve1", 123, "qemu", [OTHER_BLOCKED, BLOCKED]
        ),
        lambda: fw.enforce_block_rule_order("pve1", 123, "qemu"),
    ],
    ids=["sync", "enforce"],
)


def test_admin_rule_outside_blocked_subnets_is_not_marked(pve: FakePve) -> None:
    _create(_admin(), dest="8.8.8.8", comment="dns")
    assert "dns" in pve.comments()
    assert _verdict(pve.rules, "8.8.8.8") == "ACCEPT"
    assert _never_reached_blocked(pve)


@_SYNCS
def test_admins_ordinary_rule_does_not_break_an_exception(
    pve: FakePve, sync: Callable[[], Any]
) -> None:
    """管理員放行後再加一條無關的規則，下一次同步不能讓先前的放行失效。"""
    _create(_admin(), dest=BLOCKED_HOST, comment="lab")
    _create(_admin(), dest="8.8.8.8", comment="dns")
    sync()
    for rules in pve.history:
        assert _verdict(rules, BLOCKED_HOST) == "ACCEPT"
        assert _verdict(rules, "192.168.100.3") == "DROP"


@_SYNCS
def test_sync_keeps_trusted_accepts_above_the_blocks_they_preceded(
    pve: FakePve, sync: Callable[[], Any]
) -> None:
    """規則表上原本就有放行壓在例外上面（以前留下的、在 PVE 上加的、收不掉的暫存
    規則）：把封鎖規則搬回前面時，例外要跟著搬；較新的封鎖仍然蓋過較舊的例外。"""
    lab = _admin_exception("192.168.0.0/16")
    pve.rules = [
        {"type": "out", "action": "ACCEPT", "enable": 0, "comment": "skylab-pending-1"},
        _admin_exception(BLOCKED_HOST),
        {"type": "out", "action": "ACCEPT", "enable": 1, "comment": "x"},
        _block(BLOCKED),
        lab,
        _block(OTHER_BLOCKED),
        GATEWAY,
    ]
    sync()
    assert _verdict(pve.rules, BLOCKED_HOST) == "ACCEPT"
    assert _verdict(pve.rules, "192.168.100.3") == "DROP"
    assert _verdict(pve.rules, "172.16.5.9") == "DROP"
    assert pve.rules.index(_block(BLOCKED)) < pve.rules.index(lab)
    before = pve.rules
    sync()
    assert pve.rules == before


def test_admin_can_turn_an_existing_rule_into_an_exception(pve: FakePve) -> None:
    pve.rules.append(
        {
            "type": "out",
            "action": "ACCEPT",
            "dest": "8.8.8.8",
            "enable": 1,
            "comment": "n",
        }
    )
    _update(_admin(), len(pve.rules) - 1, dest=BLOCKED_HOST)
    assert pve.rules[0]["comment"] == "SkyLab:admin-allow: n"
    assert _verdict(pve.rules, BLOCKED_HOST) == "ACCEPT"

    _update(_admin(), 0, comment="renamed")
    assert pve.rules[0]["comment"] == "SkyLab:admin-allow: renamed"


@pytest.fixture
def broad_rule(pve: FakePve) -> FakePve:
    """擁有者自己的「全部放行」，已經排在封鎖規則後面，所以碰不到封鎖網段。"""
    pve.rules.append({"type": "out", "action": "ACCEPT", "enable": 1, "comment": "all"})
    return pve


def _only_the_host_was_opened(pve: FakePve) -> bool:
    return all(
        _verdict(rules, probe) == "DROP"
        for rules in pve.history
        for probe in ("192.168.100.3", "172.16.5.5")
    )


def test_narrowing_a_broad_rule_never_opens_the_other_blocked_addresses(
    broad_rule: FakePve,
) -> None:
    """管理員把「全部放行」改成只放行一台：中途不能連其他封鎖的位址也打開。"""
    _update(_admin(), len(broad_rule.rules) - 1, dest=BLOCKED_HOST)
    assert broad_rule.rules[0]["dest"] == BLOCKED_HOST
    assert _verdict(broad_rule.rules, BLOCKED_HOST) == "ACCEPT"
    assert _only_the_host_was_opened(broad_rule)


def test_rejected_admin_update_leaves_the_blocks_in_force(broad_rule: FakePve) -> None:
    before = broad_rule.rules

    def reject_dest(_m: str, _p: int | None, fields: dict[str, Any]) -> None:
        if "dest" in fields:
            raise RuntimeError("invalid address")

    broad_rule.before_write = reject_dest
    with pytest.raises(ProxmoxError):
        _update(_admin(), len(before) - 1, dest="192.168.100.0/24x")
    assert broad_rule.rules == before
    assert _never_reached_blocked(broad_rule)


def test_admin_exception_that_cannot_be_moved_opens_nothing(
    broad_rule: FakePve,
) -> None:
    def fail_move(_m: str, _p: int | None, fields: dict[str, Any]) -> None:
        if "moveto" in fields:
            raise RuntimeError("pve down")

    broad_rule.before_write = fail_move
    with pytest.raises(ProxmoxError):
        _update(_admin(), len(broad_rule.rules) - 1, dest=BLOCKED_HOST)
    assert _never_reached_blocked(broad_rule)

    # 恢復後重送同一個修改就會生效
    broad_rule.before_write = lambda *_a: None
    _update(_admin(), len(broad_rule.rules) - 1, dest=BLOCKED_HOST)
    assert _verdict(broad_rule.rules, BLOCKED_HOST) == "ACCEPT"
    assert _only_the_host_was_opened(broad_rule)


def test_admin_exception_survives_an_edit_between_the_two_writes(
    broad_rule: FakePve,
) -> None:
    """寫好內容、還沒往前搬時別人插了規則：重新找位置，搬的仍是同一條。"""
    intruded: list[int] = []

    def intrude(_m: str, _p: int | None, fields: dict[str, Any]) -> None:
        if "moveto" in fields and not intruded:
            intruded.append(1)
            broad_rule.rules.insert(0, {**SSH_IN, "comment": "other"})

    broad_rule.before_write = intrude
    _update(_admin(), len(broad_rule.rules) - 1, dest=BLOCKED_HOST)
    assert intruded and broad_rule.rules[0]["dest"] == BLOCKED_HOST
    assert _only_the_host_was_opened(broad_rule)


def test_admin_exception_deleted_between_the_two_writes_is_a_conflict(
    broad_rule: FakePve,
) -> None:
    def delete_it(_m: str, _p: int | None, fields: dict[str, Any]) -> None:
        if "moveto" in fields:
            del broad_rule.rules[-1]

    broad_rule.before_write = delete_it
    with pytest.raises(ConflictError):
        _update(_admin(), len(broad_rule.rules) - 1, dest=BLOCKED_HOST)
    assert _never_reached_blocked(broad_rule)


def test_admin_toggling_an_owners_rule_does_not_approve_the_bypass(
    pve: FakePve,
) -> None:
    pve.rules.insert(
        0,
        {
            "type": "out",
            "action": "ACCEPT",
            "dest": BLOCKED,
            "enable": 0,
            "comment": "m",
        },
    )
    _update(_admin(), 0, enable=1)
    assert "m" in pve.comments()
    assert _verdict(pve.rules, BLOCKED_HOST) == "DROP"


def test_student_cannot_touch_or_forge_an_admin_exception(pve: FakePve) -> None:
    _create(_admin(), dest=BLOCKED_HOST, comment="ok")
    with pytest.raises(PermissionDeniedError):
        _update(_student(), 0, dest="0.0.0.0/0")
    with pytest.raises(PermissionDeniedError):
        routes.delete_rule(
            vmid=123,
            pos=0,
            session=object(),  # type: ignore[arg-type]
            current_user=_student(),
            resource_info=RESOURCE,
        )
    with pytest.raises(BadRequestError):
        _create(_student(), dest="0.0.0.0/0", comment="  SkyLab:admin-allow: x")
    routes.delete_rule(
        vmid=123,
        pos=0,
        session=object(),  # type: ignore[arg-type]
        current_user=_admin(),
        resource_info=RESOURCE,
    )
    assert _verdict(pve.rules, BLOCKED_HOST) == "DROP"


# ─── 既有的繞過規則 ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "heal",
    [
        lambda: fw._apply_extra_block_rules(
            "pve1", 123, "qemu", [BLOCKED, OTHER_BLOCKED]
        ),
        lambda: fw.enforce_block_rule_order("pve1", 123, "qemu"),
    ],
    ids=["sync", "enforce"],
)
def test_existing_bypass_stops_working(pve: FakePve, heal: Callable[[], Any]) -> None:
    pve.rules[:0] = [
        TOPOLOGY,
        {
            "type": "out",
            "action": "ACCEPT",
            "dest": BLOCKED,
            "enable": 1,
            "comment": "x",
        },
        {"type": "out", "action": "ACCEPT", "dest": "+dc/mgmt", "enable": 1},
    ]
    assert _verdict(pve.rules, BLOCKED_HOST) == "ACCEPT"
    heal()
    assert _verdict(pve.rules, BLOCKED_HOST) == "DROP"
    # 平台建立的機器間連線仍排在封鎖規則前面
    assert pve.rules[0] == TOPOLOGY


@pytest.mark.parametrize("damage", [{"action": "ACCEPT"}, {"enable": 0}])
def test_sync_restores_a_tampered_block_rule(
    pve: FakePve, damage: dict[str, Any]
) -> None:
    pve.rules[1].update(damage)
    assert _verdict(pve.rules, BLOCKED_HOST) == "ACCEPT"
    fw._apply_extra_block_rules("pve1", 123, "qemu", [BLOCKED, OTHER_BLOCKED])
    assert _verdict(pve.rules, BLOCKED_HOST) == "DROP"


# ─── 「機器 → Internet」連線 ──────────────────────────────────────────────────


@pytest.fixture
def student_vm(pve: FakePve, monkeypatch: pytest.MonkeyPatch) -> FakePve:
    monkeypatch.setattr(
        fw, "proxmox_service", SimpleNamespace(find_resource=lambda _vmid: RESOURCE)
    )
    return pve


def test_gateway_connection_never_opens_a_blocked_subnet(student_vm: FakePve) -> None:
    fw.create_connection(123, None, [PortSpec(port=8006), PortSpec(port=443)])
    assert "SkyLab:123->gateway:8006/tcp" in student_vm.comments()
    assert _verdict(student_vm.rules, BLOCKED_HOST) == "DROP"
    assert _never_reached_blocked(student_vm)


def test_gateway_connection_failing_midway_leaves_no_bypass(
    student_vm: FakePve,
) -> None:
    """第二個 port 被 PVE 拒絕：第一個 port 的 ACCEPT 不能留在封鎖規則前面。"""

    def reject_bogus(_m: str, _p: int | None, fields: dict[str, Any]) -> None:
        if fields.get("proto") == "bogus":
            raise RuntimeError("unknown protocol")

    student_vm.before_write = reject_bogus
    with pytest.raises(ProxmoxError):
        fw.create_connection(
            123, None, [PortSpec(port=8006), PortSpec(port=1, protocol="bogus")]
        )
    assert _verdict(student_vm.rules, BLOCKED_HOST) == "DROP"
    assert _never_reached_blocked(student_vm)


# ─── VM 對 VM 連線 ───────────────────────────────────────────────────────────


@pytest.fixture
def vm_pair(monkeypatch: pytest.MonkeyPatch) -> dict[int, FakePve]:
    """來源機器已有封鎖 DROP 與 gateway:default、目標機器只有 gateway:default。"""
    machines = {
        100: FakePve([_block("10.9.0.0/16"), dict(GATEWAY)]),
        200: FakePve([dict(GATEWAY)]),
    }
    monkeypatch.setattr(
        fw, "_firewall_api", lambda _node, vmid, _rtype: machines[vmid].firewall
    )
    monkeypatch.setattr(
        fw,
        "proxmox_service",
        SimpleNamespace(find_resource=lambda _vmid: {"node": "pve1", "type": "qemu"}),
    )
    monkeypatch.setattr(
        fw,
        "_get_publishable_vm_ip",
        lambda vmid, session=None: {100: "10.10.0.1", 200: "10.10.0.2"}[vmid],
    )
    return machines


def test_vm_to_vm_connection_rolls_back_when_the_out_rule_cannot_be_moved(
    vm_pair: dict[int, FakePve],
) -> None:
    """出站規則新增成功、搬到封鎖 DROP 後面失敗時，兩台都要回到原狀。

    ``_post_rule_then_move`` 的 POST 已把規則插在最上面：若回滾只記「呼叫
    成功才記帳」，這條啟用中的 ACCEPT 就留在 pos 0 蓋過 DROP，重試又因
    comment 已存在而略過，位置永遠不會修正。
    """
    source, target = vm_pair[100], vm_pair[200]
    source_before = [dict(r) for r in source.rules]
    target_before = [dict(r) for r in target.rules]

    def fail_move(_m: str, _p: int | None, fields: dict[str, Any]) -> None:
        if "moveto" in fields:
            raise RuntimeError("pve down")

    source.before_write = fail_move
    with pytest.raises(ProxmoxError):
        fw.create_connection(100, 200, [PortSpec(port=22, protocol="tcp")])
    assert source.rules == source_before
    assert target.rules == target_before

    # 恢復後重試：各只有一條，來源那條排在封鎖 DROP 後面
    source.before_write = lambda *_a: None
    fw.create_connection(100, 200, [PortSpec(port=22, protocol="tcp")])
    comment = "SkyLab:100->200:22/tcp"
    assert source.comments().count(comment) == 1
    assert target.comments().count(comment) == 1
    assert source.comments().index(comment) > source.comments().index(
        fw._extra_block_comment("10.9.0.0/16")
    )


def test_bidirectional_connection_rolls_back_when_the_reverse_out_rule_cannot_be_moved(
    vm_pair: dict[int, FakePve],
) -> None:
    """雙向連線的反向出站規則搬移失敗時，正向與反向入站規則都要撤掉。

    反向出站規則的 POST 已把規則插在目標機最上面：若回滾只記「呼叫成功才
    記帳」，這條啟用中的 ACCEPT 就留在 pos 0，正向規則也被留著，重試又因
    comment 已存在而略過，位置永遠不會修正。
    """
    source, target = vm_pair[100], vm_pair[200]
    source_before = [dict(r) for r in source.rules]
    target_before = [dict(r) for r in target.rules]

    def fail_move(_m: str, _p: int | None, fields: dict[str, Any]) -> None:
        if "moveto" in fields:
            raise RuntimeError("pve down")

    target.before_write = fail_move
    with pytest.raises(ProxmoxError):
        fw.create_connection(
            100,
            200,
            [PortSpec(port=22, protocol="tcp")],
            direction="bidirectional",
        )
    assert source.rules == source_before
    assert target.rules == target_before

    # 恢復後重試：兩個方向各只有一條，目標機的反向出站規則排在 gateway:default 前面
    target.before_write = lambda *_a: None
    fw.create_connection(
        100,
        200,
        [PortSpec(port=22, protocol="tcp")],
        direction="bidirectional",
    )
    forward = "SkyLab:100->200:22/tcp"
    reverse = "SkyLab:200->100:22/tcp"
    for machine in (source, target):
        assert machine.comments().count(forward) == 1
        assert machine.comments().count(reverse) == 1
    assert target.comments().index(reverse) < target.comments().index(
        "SkyLab:gateway:default"
    )


# ─── 性質：任何規則表、任何寫法 ───────────────────────────────────────────────

_dests = st.sampled_from(
    [None, "0.0.0.0/0", BLOCKED, "192.168.0.0/16", "8.8.8.8", "dc/mgmt", "10.10.0.19"]
)
_own_rules = st.fixed_dictionaries(
    {
        "type": st.sampled_from(["in", "out"]),
        "action": st.sampled_from(["ACCEPT", "DROP", "REJECT"]),
        "enable": st.sampled_from([0, 1]),
    },
    optional={
        "dest": _dests.filter(bool),
        "comment": st.sampled_from(["a", "b"]),
        "proto": st.just("tcp"),
    },
)


_ADMIN_EXCEPTIONS = [_admin_exception(d) for d in (BLOCKED_HOST, "192.168.0.0/16")]
_ALL_BLOCKED = [BLOCKED, OTHER_BLOCKED, NEWER_BLOCKED, "10.10.0.0/16"]
_PROBES = [
    BLOCKED_HOST,
    "192.168.100.9",
    NEWER_BLOCKED_HOST,
    "172.16.5.9",
    "10.10.0.19",
]


def _platform_verdicts(rules: list[dict[str, Any]]) -> list[str]:
    """只看管理員與平台的規則（封鎖、例外、機器間連線）時，每個位址的結果。"""
    platform = [
        r
        for r in rules
        if fw.block_rule_policy.is_block_rule(r) or fw._is_trusted_accept(r)
    ]
    return [_verdict(platform, probe) for probe in _PROBES]


@settings(max_examples=300, deadline=None)
@given(data=st.data())
def test_students_can_never_open_a_blocked_subnet(data: st.DataObject) -> None:
    """不管原本的規則表長怎樣，學生建立或修改規則都不會讓封鎖網段變成連得到，
    也不會改變管理員例外、平台連線與封鎖規則之間誰先誰後的結果。"""
    own = data.draw(st.lists(_own_rules, max_size=5))
    exceptions = data.draw(st.lists(st.sampled_from(_ADMIN_EXCEPTIONS), unique_by=id))
    blocks = [_block(dest) for dest in _ALL_BLOCKED]
    table = [*blocks, *exceptions, GATEWAY, SSH_IN, TOPOLOGY]
    fake = FakePve(data.draw(st.permutations([*own, *table])))
    decided = _platform_verdicts(fake.rules)
    # 起點要是沒被繞過的狀態：先同步一次。同步本身也不能改變平台規則之間的先後
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(fw, "_firewall_api", lambda *_a: fake.firewall)
        fw._apply_extra_block_rules("pve1", 123, "qemu", _ALL_BLOCKED)
        assert _platform_verdicts(fake.rules) == decided
        fake.history.clear()
        changes = data.draw(
            st.fixed_dictionaries(
                {},
                optional={
                    "action": st.sampled_from(["ACCEPT", "DROP"]),
                    "dest": st.sampled_from(
                        ["", "-", "0.0.0.0/0", "192.168.0.0/16", BLOCKED]
                    ),
                    "enable": st.sampled_from([0, 1]),
                },
            )
        )
        editable = [r for r in fake.listed() if r.get("comment") in (None, "a", "b")]
        try:
            if editable and data.draw(st.booleans()):
                fw.update_custom_rule(
                    "pve1",
                    123,
                    "qemu",
                    data.draw(st.sampled_from(editable)),
                    changes,
                    user=_student(),
                )
            else:
                fw.create_custom_rule(
                    "pve1",
                    123,
                    "qemu",
                    {"type": "out", "action": "ACCEPT", "enable": 1, **changes},
                    user=_student(),
                )
        except AppError as exc:
            assert isinstance(exc, BadRequestError)
    for rules in fake.history:
        assert _platform_verdicts(rules) == decided
        for probe, verdict in zip(_PROBES, decided, strict=True):
            # 使用者自己的 DROP 可以擋更多，但封鎖的位址不能變成連得到
            assert verdict == "ACCEPT" or _verdict(rules, probe) != "ACCEPT"
    remaining = [r for r in fake.rules if fw.block_rule_policy.is_block_rule(r)]
    assert len(remaining) == len(blocks)


# ─── 主系統 SSH／Gateway 全埠同步（每次寫入後重讀、帶新 digest）──────────────


def _use_pve(monkeypatch: pytest.MonkeyPatch, rules: list[dict[str, Any]]) -> FakePve:
    fake = FakePve(rules)
    monkeypatch.setattr(fw, "_firewall_api", lambda *_a: fake.firewall)
    return fake


def _ssh(source: str) -> dict[str, Any]:
    return {
        "type": "in",
        "action": "ACCEPT",
        "source": source,
        "proto": "tcp",
        "dport": "22",
        "enable": 1,
        "comment": "SkyLab:platform:ssh",
    }


def _full_access(proto: str, source: str) -> dict[str, Any]:
    return {
        "type": "in",
        "action": "ACCEPT",
        "source": source,
        "dport": "1:65535",
        "proto": proto,
        "enable": 1,
        "comment": "SkyLab:gateway:full-access",
    }


def test_platform_ssh_rule_dedupes_and_updates_source_with_fresh_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """兩條舊主系統 SSH 規則、IP 換了：刪重複後 PUT 只能帶刪除後的 digest，
    否則 PVE 會因整份規則表雜湊作廢而拒絕，主系統 SSH 不會更新。"""
    fake = _use_pve(
        monkeypatch,
        [_ssh("10.0.0.5"), _ssh("10.0.0.5"), dict(GATEWAY)],
    )

    assert fw._apply_platform_ssh_rule("pve1", 100, "qemu", "10.0.0.6") == "updated"

    assert fake.listed() == [
        {**_ssh("10.0.0.6"), "pos": 0, "digest": fake.digest(), "ipversion": 4},
        {**GATEWAY, "pos": 1, "digest": fake.digest()},
    ]


def test_gateway_full_access_updates_both_protocols(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _use_pve(
        monkeypatch,
        [
            _full_access("udp", "10.0.0.2"),
            _full_access("tcp", "10.0.0.2"),
            dict(GATEWAY),
        ],
    )

    assert (
        fw._apply_gateway_full_access_rule("pve1", 100, "qemu", "10.0.0.3") == "updated"
    )

    by_proto = {
        r["proto"]: r["source"]
        for r in fake.rules
        if r.get("comment") == "SkyLab:gateway:full-access"
    }
    assert by_proto == {"tcp": "10.0.0.3", "udp": "10.0.0.3"}
    assert [r for r in fake.rules if r.get("comment") == GATEWAY["comment"]] == [
        GATEWAY
    ]


def test_gateway_full_access_dedupes_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _use_pve(
        monkeypatch,
        [
            _full_access("tcp", "10.0.0.2"),
            _full_access("tcp", "10.0.0.2"),
            _full_access("udp", "10.0.0.2"),
        ],
    )

    assert (
        fw._apply_gateway_full_access_rule("pve1", 100, "qemu", "10.0.0.3") == "updated"
    )

    assert [(r["proto"], r["source"]) for r in fake.rules] == [
        ("tcp", "10.0.0.3"),
        ("udp", "10.0.0.3"),
    ]


def test_gateway_full_access_creates_missing_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _use_pve(monkeypatch, [dict(GATEWAY), _full_access("udp", "10.0.0.2")])

    assert (
        fw._apply_gateway_full_access_rule("pve1", 100, "qemu", "10.0.0.3") == "created"
    )

    assert [
        (r["proto"], r["source"])
        for r in fake.rules
        if r.get("comment") == "SkyLab:gateway:full-access"
    ] == [
        ("tcp", "10.0.0.3"),
        ("udp", "10.0.0.3"),
    ]
    assert [r for r in fake.rules if r.get("comment") == GATEWAY["comment"]] == [
        GATEWAY
    ]


def test_gateway_full_access_removes_all_when_ip_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _use_pve(
        monkeypatch,
        [
            _full_access("tcp", "10.0.0.2"),
            _full_access("udp", "10.0.0.2"),
            dict(GATEWAY),
        ],
    )

    assert fw._apply_gateway_full_access_rule("pve1", 100, "qemu", None) == "deleted"

    assert fake.rules == [GATEWAY]
