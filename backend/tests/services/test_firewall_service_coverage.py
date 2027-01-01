"""app/services/network/firewall_service.py 的分支覆蓋：PVE 規則讀寫、封鎖網段、連線建立／刪除、拓撲。"""

from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

import app.infrastructure.proxmox.operations as pve_ops
import app.repositories.gateway_config as gw_repo
import app.repositories.nat_rule as nat_repo
import app.repositories.resource as resource_repo
import app.repositories.reverse_proxy as rp_repo
from app.core.config import settings
from app.exceptions import (
    BadRequestError,
    GatewayTimeoutError,
    NotFoundError,
    ProxmoxError,
)
from app.schemas.firewall import (
    PortSpec,
    PublishedService,
    PublishedServiceCreate,
    PublishedServiceRef,
    TopologyEdge,
)
from app.services.network import (
    cloudflare_service,
    gateway_service,
    ip_management_service,
    nat_service,
    platform_entry_service,
    reverse_proxy_service,
)
from app.services.network import firewall_service as fw

GATEWAY_DEFAULT = "SkyLab:gateway:default"
PLATFORM_SSH = "SkyLab:platform:ssh"


@pytest.fixture(autouse=True)
def _without_the_source_ip_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """來源 IP 限制要查配發紀錄，這裡的替身沒有資料庫；它的測試在 test_ip_filter.py。"""
    monkeypatch.setattr(settings, "FIREWALL_IPFILTER_ENABLED", False)


# ─── 假 PVE 防火牆端點 ─────────────────────────────────────────────────────────


class _RuleAt:
    def __init__(self, firewall: FakeFirewall, pos: Any) -> None:
        self.firewall = firewall
        self.pos = pos

    def put(self, **kwargs: Any) -> None:
        if "put" in self.firewall.fail:
            raise RuntimeError("put boom")
        self.firewall.calls.append(("put", self.pos, kwargs))
        if self.firewall.on_put is not None:
            self.firewall.on_put(self.pos, kwargs)

    def delete(self, **kwargs: Any) -> None:
        if "delete" in self.firewall.fail:
            raise RuntimeError("delete boom")
        self.firewall.calls.append(("delete", self.pos))
        self.firewall.delete_kwargs.append(kwargs)


class _Rules:
    def __init__(self, firewall: FakeFirewall) -> None:
        self.firewall = firewall

    def __call__(self, pos: Any) -> _RuleAt:
        return _RuleAt(self.firewall, pos)

    def get(self) -> list[dict] | None:
        if "get" in self.firewall.fail:
            raise RuntimeError("get boom")
        return self.firewall.rules_data

    def post(self, **kwargs: Any) -> None:
        if "post" in self.firewall.fail or (
            self.firewall.fail_post_comment is not None
            and kwargs.get("comment") == self.firewall.fail_post_comment
        ):
            raise RuntimeError("post boom")
        self.firewall.calls.append(("post", kwargs))


class _Options:
    def __init__(self, firewall: FakeFirewall) -> None:
        self.firewall = firewall

    def get(self) -> dict:
        if "options_get" in self.firewall.fail:
            raise RuntimeError("options get boom")
        return self.firewall.options_data

    def put(self, **kwargs: Any) -> None:
        if "options_put" in self.firewall.fail:
            raise RuntimeError("options put boom")
        self.firewall.calls.append(("options_put", kwargs))


class FakeFirewall:
    def __init__(
        self,
        rules: list[dict] | None = None,
        options: dict | None = None,
        fail: tuple[str, ...] = (),
        fail_post_comment: str | None = None,
    ) -> None:
        self.rules_data = rules
        self.options_data = options if options is not None else {}
        self.fail = set(fail)
        self.fail_post_comment = fail_post_comment
        self.calls: list[tuple] = []
        self.delete_kwargs: list[dict[str, Any]] = []
        self.on_put: Any = None
        self.rules = _Rules(self)
        self.options = _Options(self)
        # 這裡的機器都沒有 ipset；來源 IP 限制在 test_ip_filter 測
        self.ipset = SimpleNamespace(get=lambda: [])


def _install_fw(
    monkeypatch: pytest.MonkeyPatch, firewall: FakeFirewall
) -> FakeFirewall:
    monkeypatch.setattr(fw, "_firewall_api", lambda node, vmid, rtype: firewall)
    return firewall


# 會核對 digest、POST 一律插最上面、寫入後規則表真的變的假 PVE：
# 主系統 SSH 與 Gateway 全埠的同步每次寫入後都要重讀，靜態的 FakeFirewall
# 抓不到用舊 digest 寫入被 PVE 拒絕的問題，這些案例用這個。
class _DigestRuleAt:
    def __init__(self, firewall: _DigestFakeFirewall, pos: Any) -> None:
        self.firewall = firewall
        self.pos = pos

    def put(self, **kwargs: Any) -> None:
        self.firewall._put(int(self.pos), kwargs)

    def delete(self, **kwargs: Any) -> None:
        self.firewall._delete(int(self.pos), kwargs)


class _DigestRules:
    def __init__(self, firewall: _DigestFakeFirewall) -> None:
        self.firewall = firewall

    def __call__(self, pos: Any) -> _DigestRuleAt:
        return _DigestRuleAt(self.firewall, pos)

    def get(self) -> list[dict]:
        return self.firewall.listed()

    def post(self, **kwargs: Any) -> None:
        self.firewall._post(kwargs)


class _DigestFakeFirewall:
    def __init__(self, rules: list[dict] | None = None) -> None:
        self._stored = [
            {k: v for k, v in r.items() if k not in ("pos", "digest")}
            for r in (rules or [])
        ]
        self.calls: list[tuple] = []
        self.delete_kwargs: list[dict[str, Any]] = []
        self.rules = _DigestRules(self)
        self.options = SimpleNamespace(get=lambda: {}, put=lambda **_kw: None)

    def _digest(self) -> str:
        return hashlib.sha1(
            json.dumps(self._stored, sort_keys=True).encode()
        ).hexdigest()

    def listed(self) -> list[dict]:
        digest = self._digest()
        return [{**r, "pos": i, "digest": digest} for i, r in enumerate(self._stored)]

    def _check_digest(self, fields: dict[str, Any]) -> None:
        digest = fields.get("digest")
        if digest is not None and digest != self._digest():
            raise RuntimeError(
                "detected modified configuration - file changed by other user?"
            )

    def _post(self, fields: dict[str, Any]) -> None:
        self.calls.append(("post", fields))
        rule = {k: v for k, v in fields.items() if k not in ("pos", "digest")}
        rule.setdefault("enable", 0)
        self._stored.insert(0, rule)

    def _put(self, pos: int, fields: dict[str, Any]) -> None:
        self.calls.append(("put", pos, fields))
        self._check_digest(fields)
        if pos >= len(self._stored):
            raise RuntimeError(f"no rule at position {pos}")
        moveto = fields.get("moveto")
        if moveto is not None and int(moveto) != pos:
            rule = self._stored[pos]
            moved: list[dict] = []
            for i, other in enumerate(self._stored):
                if i == pos:
                    continue
                if i == int(moveto):
                    moved.append(rule)
                moved.append(other)
            if int(moveto) >= len(self._stored):
                moved.append(rule)
            self._stored = moved
            return
        for key, value in fields.items():
            if key in ("pos", "digest", "moveto") or value is None:
                continue
            if value in ("", "-"):
                self._stored[pos].pop(key, None)
            else:
                self._stored[pos][key] = value

    def _delete(self, pos: int, fields: dict[str, Any]) -> None:
        self.calls.append(("delete", pos))
        self.delete_kwargs.append(fields)
        self._check_digest(fields)
        del self._stored[pos]


def _install_digest_fw(
    monkeypatch: pytest.MonkeyPatch, rules: list[dict] | None = None
) -> _DigestFakeFirewall:
    firewall = _DigestFakeFirewall(rules)
    monkeypatch.setattr(fw, "_firewall_api", lambda node, vmid, rtype: firewall)
    return firewall


@contextmanager
def _acquired_sync_lock():
    """同步本體的測試直接視為拿到全機同步鎖（鎖本身另有測試）。"""
    yield True


# ─── _firewall_api ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("rtype", ["qemu", "lxc"])
def test_firewall_api_routes_by_resource_type(
    monkeypatch: pytest.MonkeyPatch, rtype: str
) -> None:
    api = MagicMock()
    monkeypatch.setattr(fw, "get_proxmox_api_for_node", lambda node: api)

    result = fw._firewall_api("pve1", 100, rtype)  # type: ignore[arg-type]

    node_api = api.nodes.return_value
    expected = getattr(node_api, rtype).return_value.firewall
    assert result is expected
    api.nodes.assert_called_with("pve1")
    getattr(node_api, rtype).assert_called_with(100)


# ─── _upsert_marker_rule ─────────────────────────────────────────────────────


def test_upsert_marker_rule_raises_when_rules_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fw(monkeypatch, FakeFirewall(fail=("get",)))
    with pytest.raises(ProxmoxError):
        fw._upsert_marker_rule("pve1", 100, "qemu", dest="10.9.0.0/16", comment="c")


def test_upsert_marker_rule_updates_dest_and_moves_above_accept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules = [
        {"pos": 0, "type": "out", "action": "ACCEPT", "comment": GATEWAY_DEFAULT},
        {
            "pos": 1,
            "type": "out",
            "action": "DROP",
            "dest": "10.8.0.0/16",
            "comment": "c",
        },
    ]
    firewall = _install_fw(monkeypatch, FakeFirewall(rules=rules))

    result = fw._upsert_marker_rule(
        "pve1", 100, "qemu", dest="10.9.0.0/16", comment="c"
    )

    assert result == "updated"
    assert firewall.calls[0] == (
        "put",
        1,
        {
            "type": "out",
            "action": "DROP",
            "dest": "10.9.0.0/16",
            "enable": 1,
            "comment": "c",
        },
    )
    assert firewall.calls[1] == ("put", 1, {"moveto": 0})


def test_upsert_marker_rule_moveto_uses_fresh_digest_after_put(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PUT 過之後整份規則表的 digest 就作廢，搬移要重讀並帶新 digest。"""
    firewall = _install_digest_fw(
        monkeypatch,
        [
            {"type": "out", "action": "ACCEPT", "comment": GATEWAY_DEFAULT},
            {
                "type": "out",
                "action": "DROP",
                "dest": "10.8.0.0/16",
                "enable": 1,
                "comment": "c",
            },
        ],
    )

    assert (
        fw._upsert_marker_rule("pve1", 100, "qemu", dest="10.9.0.0/16", comment="c")
        == "updated"
    )

    assert firewall.calls[0][2]["dest"] == "10.9.0.0/16"
    assert "digest" in firewall.calls[0][2]
    assert firewall.calls[1][2]["moveto"] == 0
    assert "digest" in firewall.calls[1][2]
    assert firewall.listed()[0]["comment"] == "c"
    assert firewall.listed()[0]["dest"] == "10.9.0.0/16"


def test_upsert_marker_rule_raises_when_existing_rule_has_no_pos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 既有規則沒有 pos 無法重排：要拋錯讓同步回報 errors，不可回 skipped
    rules = [
        {
            "pos": None,
            "type": "out",
            "action": "DROP",
            "dest": "10.9.0.0/16",
            "comment": "c",
        }
    ]
    firewall = _install_fw(monkeypatch, FakeFirewall(rules=rules))

    with pytest.raises(ProxmoxError):
        fw._upsert_marker_rule(
            "pve1", 100, "qemu", dest="10.9.0.0/16", comment="c"
        )

    assert firewall.calls == []


def test_upsert_marker_rule_raises_when_reorder_put_fails(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # 內容更新成功但往上搬失敗：要拋錯，不可只記 warning 還回 updated
    rules = [
        {"pos": 0, "type": "out", "action": "ACCEPT", "comment": GATEWAY_DEFAULT},
        {
            "pos": 1,
            "type": "out",
            "action": "DROP",
            "dest": "10.8.0.0/16",
            "comment": "c",
        },
    ]
    firewall = _install_fw(monkeypatch, FakeFirewall(rules=rules))

    def fail_moveto(pos: Any, kwargs: dict) -> None:
        if "moveto" in kwargs:
            raise RuntimeError("moveto boom")

    firewall.on_put = fail_moveto

    with caplog.at_level("ERROR", logger=fw.__name__):
        with pytest.raises(ProxmoxError):
            fw._upsert_marker_rule(
                "pve1", 100, "qemu", dest="10.9.0.0/16", comment="c"
            )

    assert any(
        record.levelname == "ERROR" and "moveto boom" in record.getMessage()
        for record in caplog.records
    )


def test_enforce_block_rule_order_swallows_api_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(node: str, vmid: int, rtype: str) -> Any:
        raise RuntimeError("no api")

    monkeypatch.setattr(fw, "_firewall_api", boom)
    assert fw.enforce_block_rule_order("pve1", 100, "qemu") == 0


# ─── _apply_extra_block_rules ────────────────────────────────────────────────


def test_apply_extra_block_rules_records_list_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fw(monkeypatch, FakeFirewall(fail=("get",)))

    stats = fw._apply_extra_block_rules("pve1", 100, "qemu", ["10.9.0.0/16"])

    assert stats["errors"] == [{"vmid": 100, "error": "list rules failed: get boom"}]


def test_apply_extra_block_rules_records_delete_and_upsert_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules = [
        {
            "pos": 0,
            "type": "out",
            "action": "DROP",
            "comment": "SkyLab:block-extra:deadbeef",
        },
        {
            "pos": 1,
            "type": "out",
            "action": "DROP",
            "comment": "campus-cloud:block-local-subnet",
        },
    ]
    _install_fw(monkeypatch, FakeFirewall(rules=rules, fail=("delete",)))

    def failing_upsert(*args: Any, **kwargs: Any) -> str:
        raise ProxmoxError("upsert boom")

    monkeypatch.setattr(fw, "_upsert_marker_rule", failing_upsert)

    stats = fw._apply_extra_block_rules("pve1", 100, "qemu", ["10.9.0.0/16"])

    assert stats["deleted"] == []
    errors = stats["errors"]
    assert {"vmid": 100, "dest": "10.9.0.0/16", "error": "upsert boom"} in errors
    assert sum(1 for e in errors if "delete orphan" in e["error"]) == 2


# ─── 低階 PVE 包裝 ──────────────────────────────────────────────────────────


def test_get_vm_firewall_rules_none_becomes_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fw(monkeypatch, FakeFirewall(rules=None))
    assert fw.get_vm_firewall_rules("pve1", 100, "qemu") == []


def test_rule_wrappers_failure_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fw(
        monkeypatch,
        FakeFirewall(fail=("post", "put", "delete", "options_get", "options_put")),
    )

    with pytest.raises(ProxmoxError):
        fw.create_rule("pve1", 100, "qemu", {"type": "in"})
    with pytest.raises(ProxmoxError):
        fw.update_rule("pve1", 100, "qemu", 1, {})
    with pytest.raises(ProxmoxError):
        fw.delete_rule_by_pos("pve1", 100, "qemu", 1)
    assert fw.get_firewall_options("pve1", 100, "qemu") == {}
    with pytest.raises(ProxmoxError):
        fw._set_firewall_options("pve1", 100, "qemu", enable=1)


# ─── ensure_firewall_enabled ────────────────────────────────────────────────


def test_ensure_firewall_enabled_logs_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _install_fw(monkeypatch, FakeFirewall(options={}, fail=("options_put",)))
    # 不拋出、回傳 False，並記 ERROR 附上失敗原因
    with caplog.at_level("ERROR", logger=fw.__name__):
        result = fw.ensure_firewall_enabled("pve1", 100, "qemu")

    assert result is False
    assert any(
        record.levelname == "ERROR" and "options put boom" in record.getMessage()
        for record in caplog.records
    )
    assert any(
        record.levelname == "ERROR" and "確認防火牆啟用失敗" in record.getMessage()
        for record in caplog.records
    )


def test_ensure_firewall_enabled_writes_both_when_options_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """讀不到選項時不可只補 enable：policy_in 可能是 ACCEPT，要兩項都直接寫。"""
    firewall = _install_fw(
        monkeypatch, FakeFirewall(options={}, fail=("options_get",))
    )

    assert fw.ensure_firewall_enabled("pve1", 100, "qemu") is True
    assert ("options_put", {"enable": 1, "policy_in": "DROP"}) in firewall.calls


# ─── _load_subnet_settings / sync_extra_block_rules ─────────────────────────


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (None, ([], None, None)),
        (
            SimpleNamespace(gateway_vm_ip="10.0.0.254", platform_ip="10.0.0.5"),
            (["10.9.0.0/16"], "10.0.0.254", "10.0.0.5"),
        ),
    ],
)
def test_load_subnet_settings(
    monkeypatch: pytest.MonkeyPatch, config: Any, expected: tuple
) -> None:
    monkeypatch.setattr(ip_management_service, "get_subnet_config", lambda s: config)
    monkeypatch.setattr(
        ip_management_service,
        "get_extra_blocked_subnets",
        lambda c: [] if c is None else ["10.9.0.0/16"],
    )

    assert fw._load_subnet_settings() == expected


def test_sync_extra_block_rules_records_listing_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fw, "_extra_block_sync_lock", _acquired_sync_lock)
    monkeypatch.setattr(
        fw, "_load_subnet_settings", lambda: (["10.9.0.0/16"], None, None)
    )

    def boom(**_kw: Any) -> list[dict]:
        raise RuntimeError("pve down")

    monkeypatch.setattr(pve_ops, "list_all_resources", boom)

    result = fw.sync_extra_block_rules()

    assert result["extra_blocks"]["targets"] == ["10.9.0.0/16"]
    assert result["extra_blocks"]["errors"] == [{"vmid": None, "error": "pve down"}]


def test_sync_extra_block_rules_aggregates_per_vm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fw, "_extra_block_sync_lock", _acquired_sync_lock)
    _install_fw(monkeypatch, FakeFirewall())
    monkeypatch.setattr(
        fw, "_load_subnet_settings", lambda: (["10.9.0.0/16"], None, "10.0.0.5")
    )
    monkeypatch.setattr(
        pve_ops,
        "list_all_resources",
        lambda **_kw: [
            {"vmid": 100, "node": "pve1", "type": "qemu"},
            {"vmid": "101", "node": "pve1", "type": "lxc"},
            {"vmid": 102, "node": None, "type": "qemu"},
            {"vmid": 103, "node": "pve2", "type": "qemu"},
        ],
    )
    seen: list[tuple] = []

    def fake_apply(node: str, vmid: int, rtype: str, targets: list[str]) -> dict:
        seen.append((node, vmid, rtype))
        if vmid == 103:
            raise RuntimeError("apply boom")
        return {"created": [f"{vmid}"], "deleted": ["old"]}

    monkeypatch.setattr(fw, "_apply_extra_block_rules", fake_apply)
    ssh_seen: list[tuple] = []

    def fake_platform(node: str, vmid: int, rtype: str, platform_ip: str | None) -> str:
        ssh_seen.append((vmid, platform_ip))
        if vmid == 101:
            raise RuntimeError("ssh boom")
        return "created"

    monkeypatch.setattr(fw, "_apply_platform_ssh_rule", fake_platform)

    full = fw.sync_extra_block_rules()
    result = full["extra_blocks"]

    assert seen == [("pve1", 100, "qemu"), ("pve1", 101, "lxc"), ("pve2", 103, "qemu")]
    assert result["created"] == ["100", "101"]
    assert result["deleted"] == ["old", "old"]
    # 封鎖網段失敗的那台仍要同步主系統 SSH 規則；SSH 規則的失敗併進同一份 errors
    assert ssh_seen == [(100, "10.0.0.5"), (101, "10.0.0.5"), (103, "10.0.0.5")]
    assert result["errors"] == [
        {"vmid": 101, "error": "platform-ssh: ssh boom"},
        {"vmid": 103, "error": "apply boom"},
    ]
    assert full["platform_ssh"]["platform_ip"] == "10.0.0.5"
    assert full["platform_ssh"]["created"] == [100, 103]


def test_sync_extra_block_rules_reports_busy_when_lock_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def busy_lock():
        yield False

    monkeypatch.setattr(fw, "_extra_block_sync_lock", busy_lock)
    monkeypatch.setattr(
        fw, "_load_subnet_settings", lambda: pytest.fail("拿不到鎖不該讀設定")
    )
    monkeypatch.setattr(
        pve_ops,
        "list_all_resources",
        lambda **_kw: pytest.fail("拿不到鎖不該列機器"),
    )

    result = fw.sync_extra_block_rules()

    assert result["extra_blocks"]["errors"] == [
        {"vmid": None, "error": fw.t("firewall.blockSyncInProgress")}
    ]
    assert result["extra_blocks"]["targets"] == []


def test_sync_extra_block_rules_partial_listing_failure_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # require_complete=True 時任何一條連線列不出來就拋錯；
    # 同步要把這筆錯誤回報給管理員，且不可拿部分清單繼續逐台套用
    monkeypatch.setattr(fw, "_extra_block_sync_lock", _acquired_sync_lock)
    monkeypatch.setattr(
        fw, "_load_subnet_settings", lambda: (["10.9.0.0/16"], None, None)
    )

    def boom(**_kw: Any) -> list[dict]:
        raise ProxmoxError("proxmox.unavailable")

    monkeypatch.setattr(pve_ops, "list_all_resources", boom)
    monkeypatch.setattr(
        fw,
        "_apply_extra_block_rules",
        lambda *a, **k: pytest.fail("列不出完整清單不該逐台套用"),
    )

    result = fw.sync_extra_block_rules()

    assert result["extra_blocks"]["errors"] == [
        {"vmid": None, "error": "proxmox.unavailable"}
    ]


def test_sync_extra_block_rules_applies_gateway_and_reports_gateway_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fw, "_extra_block_sync_lock", _acquired_sync_lock)
    _install_fw(monkeypatch, FakeFirewall())
    monkeypatch.setattr(
        fw, "_load_subnet_settings", lambda: ([], "10.0.0.3", None)
    )
    monkeypatch.setattr(
        pve_ops,
        "list_all_resources",
        lambda **_kw: [
            {"vmid": 100, "node": "pve1", "type": "qemu"},
            {"vmid": 101, "node": "pve1", "type": "qemu"},
        ],
    )
    empty = {"created": [], "updated": [], "skipped": [], "deleted": [], "errors": []}
    monkeypatch.setattr(fw, "_apply_extra_block_rules", lambda *a, **k: empty)
    monkeypatch.setattr(fw, "_apply_platform_ssh_rule", lambda *a, **k: "skipped")
    monkeypatch.setattr(fw.ip_filter, "sync", lambda *a, **k: None)

    def fake_gateway(node: str, vmid: int, rtype: str, gateway_ip: str | None) -> str:
        assert gateway_ip == "10.0.0.3"
        if vmid == 100:
            raise RuntimeError("gateway boom")
        return "updated"

    monkeypatch.setattr(fw, "_apply_gateway_full_access_rule", fake_gateway)

    full = fw.sync_extra_block_rules()

    assert full["gateway"] == {
        "gateway_ip": "10.0.0.3",
        "created": [],
        "updated": [101],
        "skipped": [],
        "deleted": [],
    }
    assert full["extra_blocks"]["errors"] == [
        {"vmid": 100, "error": "gateway: gateway boom"}
    ]


def test_apply_extra_block_rules_deletes_orphan_with_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rules = [
        {
            "pos": 0,
            "type": "out",
            "action": "DROP",
            "comment": "SkyLab:block-extra:deadbeef",
            "digest": "d1",
        },
        {"pos": 1, "type": "out", "action": "ACCEPT", "comment": GATEWAY_DEFAULT},
    ]
    firewall = _install_fw(monkeypatch, FakeFirewall(rules=rules))

    stats = fw._apply_extra_block_rules("pve1", 100, "qemu", [])

    assert stats["deleted"] == ["SkyLab:block-extra:deadbeef"]
    assert stats["errors"] == []
    assert firewall.delete_kwargs == [{"digest": "d1"}]


# ─── setup_default_rules ────────────────────────────────────────────────────


def test_setup_default_rules_full_path(monkeypatch: pytest.MonkeyPatch) -> None:
    firewall = _install_fw(monkeypatch, FakeFirewall())
    applied: list[tuple] = []
    monkeypatch.setattr(
        fw,
        "_load_subnet_settings",
        lambda: (["10.9.0.0/16"], "10.0.0.254", "10.0.0.5"),
    )

    def fake_apply(node: str, vmid: int, rtype: str, targets: list[str]) -> dict:
        applied.append((vmid, targets))
        return {"created": targets, "updated": [], "deleted": [], "errors": []}

    monkeypatch.setattr(fw, "_apply_extra_block_rules", fake_apply)

    fw.setup_default_rules("pve1", 100, "qemu")

    assert firewall.calls[0] == (
        "options_put",
        {"enable": 1, "policy_in": "DROP", "policy_out": "ACCEPT"},
    )
    posts = [c[1] for c in firewall.calls if c[0] == "post"]
    assert posts[0]["comment"] == GATEWAY_DEFAULT
    assert [p["proto"] for p in posts[1:3]] == ["tcp", "udp"]
    assert all(p["source"] == "10.0.0.254" for p in posts[1:3])
    assert posts[3] == {
        "type": "in",
        "action": "ACCEPT",
        "source": "10.0.0.5",
        "proto": "tcp",
        "dport": "22",
        "enable": 1,
        "comment": PLATFORM_SSH,
        "pos": 0,
    }
    assert applied == [(100, ["10.9.0.0/16"])]


def test_setup_default_rules_fails_when_a_block_rule_is_not_applied(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _install_fw(monkeypatch, FakeFirewall())
    monkeypatch.setattr(
        fw,
        "_load_subnet_settings",
        lambda: (["10.9.0.0/16", "10.8.0.0/16"], None, None),
    )
    monkeypatch.setattr(
        fw,
        "_apply_extra_block_rules",
        lambda *_a: {
            "created": ["10.8.0.0/16"],
            "updated": [],
            "deleted": [],
            "errors": [{"vmid": 100, "dest": "10.9.0.0/16", "error": "moveto boom"}],
        },
    )

    with (
        caplog.at_level("ERROR", logger=fw.__name__),
        pytest.raises(ProxmoxError),
    ):
        fw.setup_default_rules("pve1", 100, "qemu")

    # 使用者只看到通用訊息，是哪個網段、為什麼失敗要留在日誌裡
    assert any(
        "10.9.0.0/16" in record.getMessage() and "moveto boom" in record.getMessage()
        for record in caplog.records
    )


def test_setup_default_rules_fails_when_settings_are_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fw(monkeypatch, FakeFirewall())

    def boom() -> tuple:
        raise RuntimeError("db down")

    monkeypatch.setattr(fw, "_load_subnet_settings", boom)

    with pytest.raises(ProxmoxError):
        fw.setup_default_rules("pve1", 100, "lxc")


def test_setup_default_rules_fails_when_applying_blocks_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fw(monkeypatch, FakeFirewall())
    monkeypatch.setattr(
        fw, "_load_subnet_settings", lambda: (["10.9.0.0/16"], None, None)
    )

    def boom(*args: Any) -> dict:
        raise RuntimeError("apply boom")

    monkeypatch.setattr(fw, "_apply_extra_block_rules", boom)

    with pytest.raises(ProxmoxError):
        fw.setup_default_rules("pve1", 100, "qemu")


def test_setup_default_rules_gateway_full_access_failure_is_nonfatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_fw(
        monkeypatch,
        FakeFirewall(fail_post_comment="SkyLab:gateway:full-access"),
    )
    monkeypatch.setattr(
        fw, "_load_subnet_settings", lambda: ([], "10.0.0.254", None)
    )

    fw.setup_default_rules("pve1", 100, "qemu")

    posts = [c[1] for c in firewall.calls if c[0] == "post"]
    assert [p["comment"] for p in posts] == [GATEWAY_DEFAULT]


def test_ensure_blocked_subnets_applies_missing_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 建機行程寫完往網關的規則就中斷：認領時要把封鎖網段補在它前面
    firewall = _DigestFakeFirewall(
        [{"type": "out", "action": "ACCEPT", "comment": GATEWAY_DEFAULT}]
    )
    monkeypatch.setattr(fw, "_firewall_api", lambda *_a: firewall)
    monkeypatch.setattr(
        fw, "_load_subnet_settings", lambda: (["10.9.0.0/16"], None, None)
    )

    fw.ensure_blocked_subnets("pve1", 100, "qemu")

    rules = sorted(firewall.rules.get(), key=lambda r: int(r["pos"]))
    assert [(r["action"], r.get("dest")) for r in rules] == [
        ("DROP", "10.9.0.0/16"),
        ("ACCEPT", None),
    ]


def test_ensure_blocked_subnets_without_blocks_does_not_touch_pve(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fw, "_firewall_api", lambda *_a: pytest.fail("不該碰 PVE"))
    monkeypatch.setattr(fw, "_load_subnet_settings", lambda: ([], "10.0.0.2", None))

    fw.ensure_blocked_subnets("pve1", 100, "qemu")


def test_setup_default_rules_platform_ssh_failure_is_nonfatal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_fw(monkeypatch, FakeFirewall(fail_post_comment=PLATFORM_SSH))
    monkeypatch.setattr(fw, "_load_subnet_settings", lambda: ([], None, "10.0.0.5"))

    fw.setup_default_rules("pve1", 100, "lxc")

    posts = [c[1] for c in firewall.calls if c[0] == "post"]
    assert [p["comment"] for p in posts] == [GATEWAY_DEFAULT]


def test_setup_default_rules_clears_cloned_rules_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 克隆複製來的母機規則（對外服務、擁有者自訂、舊 Gateway 全埠）要先全刪，
    # 再寫預設規則，否則克隆機帶著母機的入站放行
    rules = [
        {
            "pos": 0,
            "type": "in",
            "action": "ACCEPT",
            "comment": "SkyLab:gateway->200:80/tcp",
        },
        {"pos": 1, "type": "in", "action": "ACCEPT", "comment": "owner rule"},
        {
            "pos": 2,
            "type": "in",
            "action": "ACCEPT",
            "source": "10.0.0.2",
            "proto": "tcp",
            "dport": "1:65535",
            "comment": "SkyLab:gateway:full-access",
        },
    ]
    firewall = _install_fw(monkeypatch, FakeFirewall(rules=rules))
    monkeypatch.setattr(fw, "_load_subnet_settings", lambda: ([], None, None))

    fw.setup_default_rules("pve1", 100, "qemu")

    assert firewall.calls[:3] == [("delete", 2), ("delete", 1), ("delete", 0)]
    assert firewall.calls[3][0] == "options_put"
    posts = [c[1] for c in firewall.calls if c[0] == "post"]
    assert [p["comment"] for p in posts] == [GATEWAY_DEFAULT]


def test_setup_default_rules_raises_when_clearing_existing_rules_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_fw(
        monkeypatch,
        FakeFirewall(
            rules=[{"pos": 0, "comment": "SkyLab:gateway->200:80/tcp"}],
            fail=("delete",),
        ),
    )

    with pytest.raises(ProxmoxError):
        fw.setup_default_rules("pve1", 100, "qemu")

    assert not any(c[0] == "options_put" for c in firewall.calls)


# ─── 主系統 SSH 規則 ─────────────────────────────────────────────────────────


def _ssh_rule(pos: int, source: str = "10.0.0.5", **extra: Any) -> dict:
    return {
        "pos": pos,
        "type": "in",
        "action": "ACCEPT",
        "source": source,
        "proto": "tcp",
        "dport": "22",
        "enable": 1,
        "comment": PLATFORM_SSH,
        **extra,
    }


def test_apply_platform_ssh_rule_creates_at_top(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_digest_fw(monkeypatch, [{"comment": GATEWAY_DEFAULT}])

    assert fw._apply_platform_ssh_rule("pve1", 100, "qemu", "10.0.0.5") == "created"
    assert firewall.calls == [
        ("post", {**{k: v for k, v in _ssh_rule(0).items() if k != "pos"}, "pos": 0})
    ]


def test_apply_platform_ssh_rule_updates_source_and_moves_to_top(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_digest_fw(
        monkeypatch, [{"type": "in", "action": "DROP"}, _ssh_rule(1)]
    )

    assert fw._apply_platform_ssh_rule("pve1", 100, "lxc", "10.0.0.9") == "updated"
    # PUT 帶重讀到的 digest；PUT 後重讀再帶新 digest 搬到 pos 0
    assert firewall.calls[0][0] == "put" and firewall.calls[0][1] == 1
    assert firewall.calls[0][2]["source"] == "10.0.0.9"
    assert "digest" in firewall.calls[0][2]
    assert firewall.calls[1][0] == "put" and firewall.calls[1][1] == 1
    assert firewall.calls[1][2]["moveto"] == 0
    assert "digest" in firewall.calls[1][2]
    assert len(firewall.calls) == 2
    assert firewall.listed()[0]["source"] == "10.0.0.9"


def test_apply_platform_ssh_rule_removes_when_ip_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_digest_fw(monkeypatch, [_ssh_rule(0), {}, _ssh_rule(2)])

    assert fw._apply_platform_ssh_rule("pve1", 100, "qemu", None) == "deleted"
    assert firewall.calls == [("delete", 2), ("delete", 0)]


def _gw_rule(pos: int, proto: str, source: str = "10.0.0.2", **extra: Any) -> dict:
    return {
        "pos": pos,
        "type": "in",
        "action": "ACCEPT",
        "source": source,
        "dport": "1:65535",
        "proto": proto,
        "enable": 1,
        "comment": "SkyLab:gateway:full-access",
        **extra,
    }


def test_apply_gateway_full_access_rule_updates_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_digest_fw(monkeypatch, [_gw_rule(0, "tcp"), _gw_rule(1, "udp")])

    assert fw._apply_gateway_full_access_rule("pve1", 100, "qemu", "10.0.0.3") == "updated"

    puts = [c for c in firewall.calls if c[0] == "put"]
    assert [(c[1], c[2]["proto"], c[2]["source"]) for c in puts] == [
        (0, "tcp", "10.0.0.3"),
        (1, "udp", "10.0.0.3"),
    ]


def test_apply_gateway_full_access_rule_creates_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_digest_fw(monkeypatch, [])

    assert fw._apply_gateway_full_access_rule("pve1", 100, "qemu", "10.0.0.3") == "created"

    posts = [c[1] for c in firewall.calls if c[0] == "post"]
    assert [(p["proto"], p["source"]) for p in posts] == [
        ("tcp", "10.0.0.3"),
        ("udp", "10.0.0.3"),
    ]
    assert all(p["dport"] == "1:65535" for p in posts)


def test_apply_gateway_full_access_rule_removes_when_ip_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_digest_fw(monkeypatch, [_gw_rule(0, "tcp"), _gw_rule(1, "udp")])

    assert fw._apply_gateway_full_access_rule("pve1", 100, "qemu", None) == "deleted"
    assert firewall.calls == [("delete", 1), ("delete", 0)]


def test_apply_gateway_full_access_rule_dedupes_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    firewall = _install_digest_fw(
        monkeypatch, [_gw_rule(0, "tcp"), _gw_rule(1, "tcp"), _gw_rule(2, "udp")]
    )

    assert fw._apply_gateway_full_access_rule("pve1", 100, "qemu", "10.0.0.3") == "updated"
    # 重複的 tcp 先刪；刪後 udp 遞補到 pos 1，PUT 要帶重讀到的新 pos
    assert firewall.calls[0] == ("delete", 1)
    puts = [c for c in firewall.calls if c[0] == "put"]
    assert [(c[1], c[2]["source"]) for c in puts] == [(0, "10.0.0.3"), (1, "10.0.0.3")]
    assert [(r["proto"], r["source"]) for r in firewall.listed()] == [
        ("tcp", "10.0.0.3"),
        ("udp", "10.0.0.3"),
    ]


def test_ensure_platform_ssh_rule_applies_configured_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    applied: list[tuple] = []
    monkeypatch.setattr(
        ip_management_service,
        "get_subnet_config",
        lambda s: SimpleNamespace(platform_ip="10.0.0.5"),
    )
    monkeypatch.setattr(
        fw, "_apply_platform_ssh_rule", lambda *args: applied.append(args) or "created"
    )

    fw.ensure_platform_ssh_rule(object(), "pve1", 100, "qemu")

    assert applied == [("pve1", 100, "qemu", "10.0.0.5")]


@pytest.mark.parametrize("config", [None, SimpleNamespace(platform_ip=None)])
def test_ensure_platform_ssh_rule_noop_without_platform_ip(
    monkeypatch: pytest.MonkeyPatch, config: Any
) -> None:
    monkeypatch.setattr(ip_management_service, "get_subnet_config", lambda s: config)
    monkeypatch.setattr(fw, "_firewall_api", lambda *a: pytest.fail("不該碰 PVE"))

    fw.ensure_platform_ssh_rule(object(), "pve1", 100, "qemu")


def test_ensure_platform_ssh_rule_logs_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def boom(s: Any) -> Any:
        raise RuntimeError("db down")

    monkeypatch.setattr(ip_management_service, "get_subnet_config", boom)

    fw.ensure_platform_ssh_rule(object(), "pve1", 100, "qemu")

    assert any(
        r.levelname == "ERROR" and "db down" in r.getMessage() for r in caplog.records
    )


def test_setup_default_rules_raises_when_options_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fw(monkeypatch, FakeFirewall(fail=("options_put",)))
    with pytest.raises(ProxmoxError):
        fw.setup_default_rules("pve1", 100, "qemu")


# ─── VM IP 查詢 ─────────────────────────────────────────────────────────────


def test_get_vm_ip_live_without_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        fw,
        "proxmox_service",
        SimpleNamespace(
            find_resource=lambda vmid: {"node": "pve1", "type": "qemu"},
            get_ip_address=lambda node, vmid, rtype: "10.0.0.5",
        ),
    )
    assert fw._get_vm_ip(100) == "10.0.0.5"


def test_get_vm_ip_falls_back_to_cache_with_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(vmid: int) -> dict:
        raise RuntimeError("pve down")

    monkeypatch.setattr(fw, "proxmox_service", SimpleNamespace(find_resource=boom))
    calls: list[tuple] = []

    def fake_sync(*, session: Any, vmid: int, live_ip: str | None) -> str:
        calls.append((vmid, live_ip))
        return "10.0.0.9"

    monkeypatch.setattr(fw.resource_repo, "sync_ip_cache", fake_sync)

    assert fw._get_vm_ip(100, session=object()) == "10.0.0.9"
    assert calls == [(100, None)]


def test_get_publishable_vm_ip_prefers_allocation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        fw.resource_repo,
        "get_allocated_ip_address",
        lambda *, session, vmid: "10.0.0.20",
    )
    monkeypatch.setattr(fw, "_get_vm_ip", lambda vmid, session=None: "10.0.0.99")

    assert fw._get_publishable_vm_ip(100, session=object()) == "10.0.0.20"


def test_get_publishable_vm_ip_allocation_error_falls_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*, session: Any, vmid: int) -> str:
        raise RuntimeError("db error")

    monkeypatch.setattr(fw.resource_repo, "get_allocated_ip_address", boom)
    monkeypatch.setattr(fw, "_get_vm_ip", lambda vmid, session=None: "10.0.0.99")

    assert fw._get_publishable_vm_ip(100, session=object()) == "10.0.0.99"
    assert fw._get_publishable_vm_ip(100) == "10.0.0.99"


# ─── comment 解析 ───────────────────────────────────────────────────────────


# ─── _rollback_gateway_rules ────────────────────────────────────────────────


def test_rollback_gateway_rules_logs_removal_failures(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    removed: list[Any] = []
    monkeypatch.setattr(
        nat_service, "remove_nat_rules", lambda session, rules: removed.extend(rules)
    )

    def boom(session: Any, rules: list) -> None:
        raise RuntimeError("proxy removal boom")

    monkeypatch.setattr(reverse_proxy_service, "remove_reverse_proxy_rules", boom)

    with caplog.at_level("ERROR", logger=fw.__name__):
        fw._rollback_gateway_rules(object(), 100, ["nat1"], ["proxy1"])

    assert removed == ["nat1"]
    assert any(
        record.levelname == "ERROR"
        and "網域規則撤除失敗" in record.getMessage()
        and record.exc_info is not None
        and str(record.exc_info[1]) == "proxy removal boom"
        for record in caplog.records
    )


# ─── create_connection ──────────────────────────────────────────────────────


@pytest.fixture
def conn_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(
        resources={
            100: {"node": "pve1", "type": "qemu"},
            200: {"node": "pve2", "type": "lxc"},
        },
        ips={100: "10.0.0.100", 200: "10.0.0.200"},
        rules={100: [], 200: []},
        created=[],
        deleted=[],
        enforced=[],
        asserted=[],
        options_put=[],
        fail_create_on=None,
    )

    def find_resource(vmid: int) -> dict:
        if vmid not in state.resources:
            raise NotFoundError("missing")
        return state.resources[vmid]

    monkeypatch.setattr(
        fw, "proxmox_service", SimpleNamespace(find_resource=find_resource)
    )

    def numbered_rules(vmid: int) -> list[dict]:
        # 照 PVE：pos 一律等於目前的索引，每次讀取重新編號，刪除後後面的規則往前遞補
        return [
            {**rule, "pos": index}
            for index, rule in enumerate(state.rules.get(vmid, []))
        ]

    def fake_create_rule(node: str, vmid: int, rtype: str, rule: dict) -> None:
        if state.fail_create_on is not None and state.fail_create_on(rule):
            raise ProxmoxError("create boom")
        state.created.append((vmid, rule))
        state.rules.setdefault(vmid, []).append(
            {k: v for k, v in rule.items() if k != "pos"}
        )

    monkeypatch.setattr(fw, "create_rule", fake_create_rule)
    # 往網關的 ACCEPT 走這支（排到封鎖規則後面才啟用）；排序本身在
    # test_custom_rule_blocked_subnets.py 測，這裡只看建了哪些規則
    monkeypatch.setattr(fw, "create_rule_behind_blocks", fake_create_rule)
    # VM 對 VM 的出站規則新增後要搬到目標位置；搬移本身在
    # test_block_rule_order.py 用照 PVE 行為的假 PVE 測，這裡只看建了哪些規則
    def fake_post_then_move(node: str, vmid: int, rtype: str, rule: dict, **_kw: Any) -> None:
        if state.fail_create_on is not None and state.fail_create_on(rule):
            raise ProxmoxError("create boom")
        state.created.append((vmid, rule))
        state.rules.setdefault(vmid, []).append(
            {k: v for k, v in rule.items() if k != "pos"}
        )

    monkeypatch.setattr(fw, "_post_rule_then_move", fake_post_then_move)
    monkeypatch.setattr(
        fw,
        "get_vm_firewall_rules",
        lambda node, vmid, rtype: numbered_rules(vmid),
    )
    monkeypatch.setattr(
        fw,
        "list_vm_firewall_rules_strict",
        lambda node, vmid, rtype: numbered_rules(vmid),
    )
    monkeypatch.setattr(
        fw,
        "delete_rule_by_pos",
        lambda node, vmid, rtype, pos: state.deleted.append((vmid, pos)),
    )
    monkeypatch.setattr(
        fw,
        "enforce_block_rule_order",
        lambda node, vmid, rtype: state.enforced.append(vmid) or 0,
    )
    monkeypatch.setattr(
        fw,
        "_set_firewall_options",
        lambda node, vmid, rtype, **kwargs: state.options_put.append((vmid, kwargs)),
    )
    monkeypatch.setattr(
        fw, "_get_publishable_vm_ip", lambda vmid, session=None: state.ips.get(vmid)
    )
    monkeypatch.setattr(
        fw,
        "assert_publishable_vm_ip",
        lambda session, ip, *, vmid: state.asserted.append((vmid, ip)),
    )
    return state


def test_create_connection_input_validation(conn_env: SimpleNamespace) -> None:
    port = [PortSpec(port=80, protocol="tcp")]
    with pytest.raises(BadRequestError):
        fw.create_connection(100, 200, [])
    with pytest.raises(BadRequestError):
        fw.create_connection(100, 100, port)
    with pytest.raises(BadRequestError):
        fw.create_connection(None, None, port)
    with pytest.raises(BadRequestError):
        fw.create_connection(None, 999, port)
    with pytest.raises(BadRequestError):
        fw.create_connection(999, 200, port)


def test_create_connection_inbound_requires_session_for_gateway(
    conn_env: SimpleNamespace,
) -> None:
    with pytest.raises(BadRequestError):
        fw.create_connection(
            None, 100, [PortSpec(port=80, protocol="tcp", external_port=8080)]
        )


def test_create_connection_inbound_requires_gateway_config(
    conn_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda session: None)
    with pytest.raises(BadRequestError):
        fw.create_connection(
            None,
            100,
            [PortSpec(port=80, protocol="tcp", domain="a.example.com")],
            session=object(),
        )


def test_create_connection_inbound_requires_target_ip(
    conn_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        gw_repo,
        "get_gateway_config",
        lambda session: SimpleNamespace(host="gw", encrypted_private_key="k"),
    )
    conn_env.ips[100] = None
    with pytest.raises(BadRequestError):
        fw.create_connection(
            None,
            100,
            [PortSpec(port=80, protocol="tcp", external_port=8080)],
            session=object(),
        )
    assert conn_env.created == []


def test_create_connection_inbound_rejects_existing_comment(
    conn_env: SimpleNamespace,
) -> None:
    """機器原本就有同 comment 的入站規則時先回 400，不建立也不刪原本的規則。

    以前會插第二條，後面失敗回滾時依 comment 刪就會把原本正常的服務一起刪掉。
    """
    conn_env.rules[100] = [
        {
            "pos": 0,
            "type": "in",
            "action": "ACCEPT",
            "comment": "SkyLab:gateway->100:80/tcp",
        }
    ]

    with pytest.raises(BadRequestError):
        fw.create_connection(None, 100, [PortSpec(port=80, protocol="tcp")])

    assert conn_env.created == []
    assert [r["comment"] for r in conn_env.rules[100]] == [
        "SkyLab:gateway->100:80/tcp"
    ]


def test_create_connection_inbound_allows_other_existing_port(
    conn_env: SimpleNamespace,
) -> None:
    """只有同 port／協定重複才擋，別的 port 已有規則不影響。"""
    conn_env.rules[100] = [
        {"pos": 0, "comment": "SkyLab:gateway->100:22/tcp"}
    ]

    fw.create_connection(None, 100, [PortSpec(port=80, protocol="tcp")])

    assert [(vmid, rule["comment"]) for vmid, rule in conn_env.created] == [
        (100, "SkyLab:gateway->100:80/tcp")
    ]


def test_create_connection_inbound_rollback_tolerates_delete_errors(
    conn_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn_env.fail_create_on = lambda rule: rule.get("dport") == "22"

    def failing_delete(node: str, vmid: int, rtype: str, pos: int) -> None:
        raise ProxmoxError("delete boom")

    monkeypatch.setattr(fw, "delete_rule_by_pos", failing_delete)

    with pytest.raises(ProxmoxError, match="create boom"):
        fw.create_connection(
            None,
            100,
            [PortSpec(port=80, protocol="tcp"), PortSpec(port=22, protocol="tcp")],
        )


def test_create_connection_inbound_rollback_tolerates_listing_errors(
    conn_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn_env.fail_create_on = lambda rule: rule.get("dport") == "22"

    def failing_list(node: str, vmid: int, rtype: str) -> list[dict]:
        raise ProxmoxError("list boom")

    monkeypatch.setattr(fw, "get_vm_firewall_rules", failing_list)

    with pytest.raises(ProxmoxError, match="create boom"):
        fw.create_connection(
            None,
            100,
            [PortSpec(port=80, protocol="tcp"), PortSpec(port=22, protocol="tcp")],
        )


def test_create_connection_inbound_rollback_keeps_preexisting_rule(
    conn_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第三個 port 失敗時，前兩個已建的入站規則都要撤掉，機器原本的規則不動。

    刪除要由後往前：pos 刪一條就往前遞補，由前往後刪會漏刪這次建的規則。
    """
    conn_env.rules[100] = [
        {"pos": 0, "type": "in", "action": "ACCEPT", "comment": "owner:manual-rule"}
    ]
    conn_env.fail_create_on = lambda rule: rule.get("dport") == "22"
    _deleting_delete_rule_by_pos(conn_env, monkeypatch)

    with pytest.raises(ProxmoxError, match="create boom"):
        fw.create_connection(
            None,
            100,
            [
                PortSpec(port=80, protocol="tcp"),
                PortSpec(port=443, protocol="tcp"),
                PortSpec(port=22, protocol="tcp"),
            ],
        )

    assert [r["comment"] for r in conn_env.rules[100]] == ["owner:manual-rule"]


def test_create_connection_to_gateway_restores_default_marker(
    conn_env: SimpleNamespace,
) -> None:
    fw.create_connection(
        100,
        None,
        [PortSpec(port=443, protocol="tcp"), PortSpec(port=0, protocol="icmp")],
    )

    comments = [rule["comment"] for _vmid, rule in conn_env.created]
    assert comments == [
        GATEWAY_DEFAULT,
        "SkyLab:100->gateway:443/tcp",
        "SkyLab:100->gateway:icmp",
    ]
    assert conn_env.enforced == [100]


def test_create_connection_vm_to_vm_requires_ips(conn_env: SimpleNamespace) -> None:
    port = [PortSpec(port=22, protocol="tcp")]
    conn_env.ips[100] = None
    with pytest.raises(BadRequestError):
        fw.create_connection(100, 200, port)

    conn_env.ips[100] = "10.0.0.100"
    with pytest.raises(BadRequestError):
        fw.create_connection(100, 999, port)

    conn_env.ips[200] = None
    with pytest.raises(BadRequestError):
        fw.create_connection(100, 200, port)
    assert conn_env.created == []


def test_create_connection_vm_to_vm_one_way_validates_ips(
    conn_env: SimpleNamespace,
) -> None:
    conn_env.rules[100] = [
        {"pos": 0, "type": "out", "action": "ACCEPT", "comment": GATEWAY_DEFAULT}
    ]

    fw.create_connection(
        100, 200, [PortSpec(port=22, protocol="tcp")], session=object()
    )

    assert conn_env.asserted == [(100, "10.0.0.100"), (200, "10.0.0.200")]
    assert [(vmid, rule["type"]) for vmid, rule in conn_env.created] == [
        (200, "in"),
        (100, "out"),
    ]
    out_rule = conn_env.created[1][1]
    # 新增時不可帶 pos（PVE 會忽略）；位置由新增後用 moveto 搬
    assert "pos" not in out_rule
    assert out_rule["dest"] == "10.0.0.200"


def test_create_connection_vm_to_vm_bidirectional(conn_env: SimpleNamespace) -> None:
    fw.create_connection(
        100,
        200,
        [PortSpec(port=0, protocol="icmp")],
        direction="bidirectional",
    )

    assert conn_env.asserted == []
    assert [
        (vmid, rule["type"], rule["comment"]) for vmid, rule in conn_env.created
    ] == [
        (200, "in", "SkyLab:100->200:icmp"),
        (100, "out", "SkyLab:100->200:icmp"),
        (100, "in", "SkyLab:200->100:icmp"),
        (200, "out", "SkyLab:200->100:icmp"),
    ]
    assert conn_env.created[2][1]["source"] == "10.0.0.200"
    assert conn_env.created[3][1]["dest"] == "10.0.0.100"


def _deleting_delete_rule_by_pos(
    conn_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """把 fixture 的 delete_rule_by_pos 換成真的從 state.rules 移除，方便驗證回滾。"""

    def deleting_delete(node: str, vmid: int, rtype: str, pos: int) -> None:
        # 照 PVE：刪除後後面的規則往前遞補，pos 依目前索引刪除
        del conn_env.rules[vmid][pos]

    monkeypatch.setattr(fw, "delete_rule_by_pos", deleting_delete)


def test_create_connection_vm_to_vm_rolls_back_on_mid_failure(
    conn_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第二個 port 寫入失敗時，前面 port 已建的兩條規則都要撤掉。"""
    conn_env.fail_create_on = lambda rule: rule.get("dport") == "80"
    _deleting_delete_rule_by_pos(conn_env, monkeypatch)

    with pytest.raises(ProxmoxError, match="create boom"):
        fw.create_connection(
            100,
            200,
            [PortSpec(port=22, protocol="tcp"), PortSpec(port=80, protocol="tcp")],
        )

    assert conn_env.rules[100] == []
    assert conn_env.rules[200] == []


def test_create_connection_vm_to_vm_bidirectional_rolls_back_on_mid_failure(
    conn_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """反向出站規則失敗時，前面三條規則都要撤掉。"""
    conn_env.fail_create_on = (
        lambda rule: rule.get("type") == "out" and rule.get("dest") == "10.0.0.100"
    )
    _deleting_delete_rule_by_pos(conn_env, monkeypatch)

    with pytest.raises(ProxmoxError, match="create boom"):
        fw.create_connection(
            100,
            200,
            [PortSpec(port=22, protocol="tcp")],
            direction="bidirectional",
        )

    assert conn_env.rules[100] == []
    assert conn_env.rules[200] == []


def test_create_connection_vm_to_vm_skips_existing_rules(
    conn_env: SimpleNamespace,
) -> None:
    """同 comment 的規則已存在時直接略過，不重複建立（重試時不會累積重複）。"""
    conn_env.rules[200] = [
        {
            "pos": 0,
            "type": "in",
            "action": "ACCEPT",
            "comment": "SkyLab:100->200:22/tcp",
        }
    ]
    conn_env.rules[100] = [
        {
            "pos": 0,
            "type": "out",
            "action": "ACCEPT",
            "comment": "SkyLab:100->200:22/tcp",
        }
    ]

    fw.create_connection(100, 200, [PortSpec(port=22, protocol="tcp")])

    assert conn_env.created == []


def test_create_connection_vm_to_vm_creates_only_the_missing_side(
    conn_env: SimpleNamespace,
) -> None:
    """只有一端已有規則時，只補另一端缺的那條。"""
    conn_env.rules[200] = [
        {
            "pos": 0,
            "type": "in",
            "action": "ACCEPT",
            "comment": "SkyLab:100->200:22/tcp",
        }
    ]

    fw.create_connection(100, 200, [PortSpec(port=22, protocol="tcp")])

    assert [(vmid, rule["type"]) for vmid, rule in conn_env.created] == [(100, "out")]


def test_create_connection_to_gateway_rolls_back_on_mid_failure(
    conn_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第二個 port 失敗時，gateway:default 與第一個 port 的規則都要撤掉。"""
    conn_env.fail_create_on = lambda rule: rule.get("dport") == "22"
    _deleting_delete_rule_by_pos(conn_env, monkeypatch)

    with pytest.raises(ProxmoxError, match="create boom"):
        fw.create_connection(
            100,
            None,
            [PortSpec(port=443, protocol="tcp"), PortSpec(port=22, protocol="tcp")],
        )

    assert conn_env.rules[100] == []


def test_create_connection_to_gateway_skips_existing_rules(
    conn_env: SimpleNamespace,
) -> None:
    """gateway:default 與 port 規則都已存在時直接略過，不重複建立。"""
    conn_env.rules[100] = [
        {"pos": 0, "type": "out", "action": "ACCEPT", "comment": GATEWAY_DEFAULT},
        {
            "pos": 1,
            "type": "out",
            "action": "ACCEPT",
            "comment": "SkyLab:100->gateway:443/tcp",
        },
    ]

    fw.create_connection(100, None, [PortSpec(port=443, protocol="tcp")])

    assert conn_env.created == []


def test_create_connection_to_gateway_restores_outbound_policy(
    conn_env: SimpleNamespace,
) -> None:
    """重建往網關連線時把 policy_out 設回 ACCEPT（刪除整條連線時設成 DROP）。"""
    fw.create_connection(100, None, [PortSpec(port=443, protocol="tcp")])

    assert conn_env.options_put == [(100, {"policy_out": "ACCEPT"})]


# ─── delete_connection ──────────────────────────────────────────────────────


@pytest.fixture
def del_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(
        resources={
            100: {"node": "pve1", "type": "qemu"},
            200: {"node": "pve2", "type": "lxc"},
        },
        unconfirmed=set(),
        calls=[],
        fail_calls=set(),
        gateway=[],
        options_put=[],
    )

    def find_resource(vmid: int, *, strict: bool = False) -> dict:
        if vmid in state.unconfirmed:
            # 非 strict 時，連不上的連線上的機器和已刪除的機器分不出來
            raise (
                pve_ops.ProxmoxConnectionUnavailableError("connection is down")
                if strict
                else NotFoundError("missing")
            )
        if vmid not in state.resources:
            raise NotFoundError("missing")
        return state.resources[vmid]

    monkeypatch.setattr(
        fw, "proxmox_service", SimpleNamespace(find_resource=find_resource)
    )

    def fake_delete_matching(**kwargs: Any) -> None:
        state.calls.append(kwargs)
        if len(state.calls) in state.fail_calls:
            raise RuntimeError("delete matching boom")

    monkeypatch.setattr(fw, "_delete_matching_rules", fake_delete_matching)
    monkeypatch.setattr(
        fw,
        "_set_firewall_options",
        lambda node, vmid, rtype, **kwargs: state.options_put.append((vmid, kwargs)),
    )
    monkeypatch.setattr(
        nat_service,
        "remove_nat_rules_for_vmid",
        lambda session, vmid: state.gateway.append(("nat_all", vmid)),
    )
    monkeypatch.setattr(
        reverse_proxy_service,
        "remove_reverse_proxy_rules_for_vmid",
        lambda session, vmid: state.gateway.append(("proxy_all", vmid)),
    )
    monkeypatch.setattr(
        nat_service,
        "remove_nat_rules_by_internal_port",
        lambda session, vmid, port, proto: state.gateway.append(
            ("nat", vmid, port, proto)
        ),
    )
    monkeypatch.setattr(
        reverse_proxy_service,
        "remove_reverse_proxy_rules_by_internal_port",
        lambda session, vmid, port: state.gateway.append(("proxy", vmid, port)),
    )
    return state


def test_delete_connection_inbound_noops(del_env: SimpleNamespace) -> None:
    fw.delete_connection(None, None)
    fw.delete_connection(None, 999)
    assert del_env.calls == []


def test_delete_connection_inbound_clears_all_gateway_rules(
    del_env: SimpleNamespace,
) -> None:
    fw.delete_connection(None, 100, session=object())
    assert del_env.gateway == [("nat_all", 100), ("proxy_all", 100)]


def test_delete_connection_inbound_gateway_failure_keeps_pve_rules(
    del_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gateway 清理失敗時不可先刪 PVE 入站規則：原本的服務要完全沒動才能重試。

    先刪 PVE 規則的話，DNS 刪除逾時時服務就只剩 DB 與 DNS、網站連不到，
    還原路徑還得自己把入站規則補回來。
    """

    def failing_proxy(session: Any, vmid: int, port: int) -> None:
        raise GatewayTimeoutError("dns delete timeout")

    monkeypatch.setattr(
        reverse_proxy_service,
        "remove_reverse_proxy_rules_by_internal_port",
        failing_proxy,
    )

    with pytest.raises(GatewayTimeoutError, match="dns delete timeout"):
        fw.delete_connection(
            None,
            100,
            ports=[PortSpec(port=80, protocol="tcp")],
            session=object(),
        )

    assert del_env.calls == []
    assert del_env.gateway == [("nat", 100, 80, "tcp")]


def test_delete_connection_inbound_machine_gone_still_clears_gateway_rules(
    del_env: SimpleNamespace,
) -> None:
    """機器已從 PVE 消失時，PVE 規則跟著機器一起沒了，但 NAT／反向代理還要清。

    以前遇到 NotFoundError 就直接 return，DB 紀錄、DNS 與 nginx 區塊都留著，
    卻回報成功並寫下「已刪除」稽核。
    """
    fw.delete_connection(None, 999, session=object())

    assert del_env.calls == []
    assert del_env.gateway == [("nat_all", 999), ("proxy_all", 999)]


def test_delete_connection_inbound_machine_gone_clears_specific_ports(
    del_env: SimpleNamespace,
) -> None:
    fw.delete_connection(
        None,
        999,
        ports=[PortSpec(port=80, protocol="tcp"), PortSpec(port=53, protocol="udp")],
        session=object(),
    )

    assert del_env.calls == []
    assert del_env.gateway == [
        ("nat", 999, 80, "tcp"),
        ("proxy", 999, 80),
        ("nat", 999, 53, "udp"),
    ]


def test_delete_connection_inbound_unconfirmed_reports_error(
    del_env: SimpleNamespace,
) -> None:
    """連不上時說不準機器在不在，要拋錯而不是回報成功。"""
    del_env.unconfirmed = {100}

    with pytest.raises(ProxmoxError, match="connection is down"):
        fw.delete_connection(None, 100, session=object())

    assert del_env.calls == []
    assert del_env.gateway == []


def test_delete_connection_to_gateway(del_env: SimpleNamespace) -> None:
    fw.delete_connection(999, None)
    assert del_env.calls == []

    fw.delete_connection(100, None)
    assert del_env.calls == [
        {
            "node": "pve1",
            "vmid": 100,
            "resource_type": "qemu",
            "source_vmid": 100,
            "target_vmid": None,
            "ports": None,
        }
    ]
    # 刪整條往網關連線時把出站預設改成 DROP，否則 policy_out=ACCEPT
    # 還在，機器照樣能上網
    assert del_env.options_put == [(100, {"policy_out": "DROP"})]


def test_delete_connection_to_gateway_specific_port_keeps_outbound(
    del_env: SimpleNamespace,
) -> None:
    fw.delete_connection(100, None, [PortSpec(port=443, protocol="tcp")])

    assert del_env.options_put == []


def test_delete_connection_to_gateway_policy_failure_keeps_line(
    del_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """寫 policy_out 失敗時不可先刪掉 gateway:default，否則線消失卻還能上網。"""

    def failing_set_options(node: str, vmid: int, rtype: str, **kwargs: Any) -> None:
        raise ProxmoxError("options boom")

    monkeypatch.setattr(fw, "_set_firewall_options", failing_set_options)

    with pytest.raises(ProxmoxError, match="options boom"):
        fw.delete_connection(100, None)

    assert del_env.calls == []


def test_delete_connection_to_gateway_delete_failure_after_policy_set(
    del_env: SimpleNamespace,
) -> None:
    """刪規則失敗時出站預設已先改成 DROP，例外要往外拋。"""
    del_env.fail_calls = {1}

    with pytest.raises(RuntimeError, match="delete matching boom"):
        fw.delete_connection(100, None)

    assert del_env.options_put == [(100, {"policy_out": "DROP"})]


def _cleaned(del_env: SimpleNamespace) -> list[tuple]:
    return [
        (call["vmid"], call["source_vmid"], call["target_vmid"])
        for call in del_env.calls
    ]


@pytest.mark.parametrize("gone_end", ["source", "target"])
def test_delete_connection_vm_to_vm_cleans_the_end_that_still_exists(
    del_env: SimpleNamespace, gone_end: str
) -> None:
    source, target = (999, 200) if gone_end == "source" else (200, 999)

    fw.delete_connection(source, target)

    # 兩個方向的規則都只在還活著的那台上清
    assert sorted(_cleaned(del_env)) == [(200, 200, 999), (200, 999, 200)]


def test_delete_connection_vm_to_vm_both_ends_gone(del_env: SimpleNamespace) -> None:
    fw.delete_connection(998, 999)
    assert del_env.calls == []


def test_delete_connection_vm_to_vm_reports_an_end_it_could_not_look_up(
    del_env: SimpleNamespace,
) -> None:
    del_env.unconfirmed = {100}

    with pytest.raises(ProxmoxError, match="connection is down"):
        fw.delete_connection(100, 200)

    # 找得到的那一端還是先清掉
    assert _cleaned(del_env) == [(200, 100, 200), (200, 200, 100)]


def test_delete_connection_vm_to_vm_failures_are_reported(
    del_env: SimpleNamespace,
) -> None:
    """任一方向刪不掉就拋錯，但四個方向都要先試完。"""
    del_env.fail_calls = {2, 3, 4}

    with pytest.raises(RuntimeError, match="delete matching boom"):
        fw.delete_connection(100, 200)

    assert len(del_env.calls) == 4


# ─── _delete_matching_rules ─────────────────────────────────────────────────


@pytest.fixture
def match_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(rules=[], deleted=[], attempts=[], fail_delete=False)
    monkeypatch.setattr(
        fw,
        "list_vm_firewall_rules_strict",
        lambda node, vmid, rtype: state.rules,
    )

    def fake_delete(node: str, vmid: int, rtype: str, pos: int) -> None:
        state.attempts.append(pos)
        if state.fail_delete:
            raise ProxmoxError("delete boom")
        state.deleted.append(pos)

    monkeypatch.setattr(fw, "delete_rule_by_pos", fake_delete)
    return state


def _delete(
    source: int | None, target: int | None, ports: list[PortSpec] | None
) -> None:
    fw._delete_matching_rules(
        node="pve1",
        vmid=100,
        resource_type="qemu",
        source_vmid=source,
        target_vmid=target,
        ports=ports,
    )


def test_delete_matching_internet_rules(match_env: SimpleNamespace) -> None:
    match_env.rules = [
        {"pos": 0, "comment": "SkyLab:gateway->100:80/tcp"},
        {"pos": 1, "comment": "SkyLab:gateway->100:22/tcp"},
        {"pos": 2, "comment": "SkyLab:gateway->101:80/tcp"},
        {"pos": 3, "comment": "manual rule"},
        {"pos": 4, "comment": None},
        {"pos": 5},
    ]

    _delete(None, 100, [PortSpec(port=80, protocol="tcp")])

    assert match_env.deleted == [0]


def test_delete_matching_gateway_rules_without_port_filter(
    match_env: SimpleNamespace,
) -> None:
    match_env.rules = [
        {"pos": 0, "comment": GATEWAY_DEFAULT},
        {"pos": 1, "comment": "SkyLab:100->gateway:443/tcp"},
        {"pos": 2, "comment": "SkyLab:101->gateway:443/tcp"},
        {"pos": 3, "comment": "SkyLab:gateway->100:80/tcp"},
    ]

    _delete(100, None, None)

    assert match_env.deleted == [1, 0]


def test_delete_matching_vm_to_vm_rules_and_failures(
    match_env: SimpleNamespace,
) -> None:
    match_env.rules = [
        {"pos": 0, "comment": "SkyLab:100->200:22/tcp"},
        {"pos": 1, "comment": "SkyLab:200->100:22/tcp"},
        {"pos": 2, "comment": "SkyLab:100->200:icmp"},
    ]

    _delete(100, 200, None)
    assert match_env.deleted == [2, 0]

    # 刪不掉時要拋錯，不可安靜結束；對外訊息是通用句子，底層細節只記日誌
    match_env.deleted.clear()
    match_env.attempts.clear()
    match_env.fail_delete = True
    with pytest.raises(ProxmoxError) as info:
        _delete(100, 200, [PortSpec(port=22, protocol="tcp")])
    assert "delete boom" not in info.value.message
    assert match_env.deleted == []
    assert match_env.attempts == [0]


def test_delete_matching_raises_when_rules_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """讀不到規則就拋錯，不可當成沒有規則回報刪除成功。"""

    def unreadable(node: str, vmid: int, rtype: str) -> list:
        raise ProxmoxError("rules boom")

    monkeypatch.setattr(fw, "list_vm_firewall_rules_strict", unreadable)
    monkeypatch.setattr(fw, "delete_rule_by_pos", lambda *a: pytest.fail("不該刪"))

    with pytest.raises(ProxmoxError, match="rules boom"):
        fw._delete_matching_rules(
            node="pve1",
            vmid=100,
            resource_type="qemu",
            source_vmid=100,
            target_vmid=200,
            ports=None,
        )


# ─── 連線解析與拓撲聚合 ─────────────────────────────────────────────────────


def test_get_connections_from_rules_skips_unreadable_vm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def find_resource(vmid: int) -> dict:
        if vmid == 999:
            raise NotFoundError("missing")
        return {"node": "pve1", "type": "qemu"}

    monkeypatch.setattr(
        fw, "proxmox_service", SimpleNamespace(find_resource=find_resource)
    )
    monkeypatch.setattr(
        fw,
        "list_vm_firewall_rules_strict",
        lambda node, vmid, rtype: [{"pos": 0, "comment": "SkyLab:gateway->100:80/tcp"}],
    )

    edges = fw.get_connections_from_rules([100, 999])

    assert [(e.source_vmid, e.target_vmid) for e in edges] == [(None, 100)]


def test_edges_from_rules_handles_every_rule_kind() -> None:
    rules_by_vmid = {
        100: [
            {"comment": GATEWAY_DEFAULT},
            {"comment": GATEWAY_DEFAULT},
            {"comment": "SkyLab:100->gateway:443/tcp"},
            {"comment": "SkyLab:100->gateway:443/tcp"},
            {"comment": "SkyLab:100->gateway:icmp"},
            {"comment": "SkyLab:gateway->100:80/tcp"},
            {"comment": "SkyLab:100->200:22/tcp"},
            {"comment": "SkyLab:class-net:c1:100>200:tcp/8080"},
            {"comment": "not managed"},
            {"comment": None},
        ],
        101: [{"comment": "SkyLab:101->gateway:53/udp"}],
        200: [{"comment": GATEWAY_DEFAULT}],
    }

    all_edges = fw._edges_from_rules(rules_by_vmid)
    edges = {
        (e.source_vmid, e.target_vmid, e.topology_managed): e for e in all_edges
    }

    assert {(e.source_vmid, e.target_vmid) for e in all_edges} == {
        (100, None),
        (None, 100),
        (100, 200),
        (101, None),
        (200, None),
    }
    assert [(p.port, p.protocol) for p in edges[(100, None, False)].ports] == [
        (443, "tcp"),
        (0, "icmp"),
    ]
    assert [(p.port, p.protocol) for p in edges[(101, None, False)].ports] == [
        (53, "udp")
    ]
    assert edges[(200, None, False)].ports == []
    # 100→200 的受管（class-net 8080）與手動（22）拆成兩條 edge：
    # 手動那條不標 topology_managed，介面才給刪除鈕
    assert [(p.port, p.protocol) for p in edges[(100, 200, True)].ports] == [
        (8080, "tcp")
    ]
    assert [(p.port, p.protocol) for p in edges[(100, 200, False)].ports] == [
        (22, "tcp")
    ]


def test_edges_split_managed_and_manual_ports() -> None:
    """同一對機器已有環境模板連線時，手動加的 port 不併進受管 edge。"""
    edges = fw._edges_from_rules(
        {
            100: [
                {"comment": "SkyLab:class-net:c1:100>200:tcp/3306"},
                {"comment": "SkyLab:100->200:8080/tcp"},
            ]
        }
    )

    assert len(edges) == 2
    by_managed = {e.topology_managed: e for e in edges}
    assert [(p.port, p.protocol) for p in by_managed[True].ports] == [(3306, "tcp")]
    assert [(p.port, p.protocol) for p in by_managed[False].ports] == [(8080, "tcp")]


def test_enrich_edges_from_db_noop_without_inbound_edges() -> None:
    edges = [TopologyEdge(source_vmid=100, target_vmid=None, ports=[])]
    # 沒有 Internet→VM edge 時不碰 DB（session 傳 None 也不會出錯）
    fw._enrich_edges_from_db(edges, None)  # type: ignore[arg-type]


class _FakeResult:
    def __init__(self, rows: list[tuple]) -> None:
        self.rows = rows

    def all(self) -> list[tuple]:
        return self.rows


class _FakeSession:
    def __init__(self, *results: list[tuple]) -> None:
        self.results = list(results)
        self.statements: list[Any] = []

    def exec(self, stmt: Any) -> _FakeResult:
        self.statements.append(stmt)
        return _FakeResult(self.results.pop(0))


def test_describe_resource_origins_queries_classes_and_owners() -> None:
    class_id = uuid.uuid4()
    viewer = uuid.uuid4()
    owner_a = uuid.uuid4()
    owner_b = uuid.uuid4()
    session = _FakeSession(
        [(class_id, "Networking 101", "NET101", "113-1")],
        [(owner_a, "Alice", "alice@example.com"), (owner_b, None, "bob@example.com")],
    )
    resources = [
        SimpleNamespace(teaching_class_id=class_id, user_id=owner_a),
        SimpleNamespace(teaching_class_id=None, user_id=owner_b),
        SimpleNamespace(teaching_class_id=None, user_id=viewer),
    ]

    class_info, owner_names = fw._describe_resource_origins(
        session=session,  # type: ignore[arg-type]
        resources=resources,
        viewer_id=viewer,
    )

    # 班級名稱沒有唯一限制，分組靠 id、顯示靠代碼與學期消歧，查詢要一次帶回三個欄位
    assert class_info == {
        class_id: {"name": "Networking 101", "code": "NET101", "term": "113-1"}
    }
    assert owner_names == {owner_a: "Alice", owner_b: "bob@example.com"}
    assert len(session.statements) == 2


def test_probe_topology_vm_degrades_on_options_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(node: str, vmid: int, rtype: str) -> dict:
        raise RuntimeError("options boom")

    monkeypatch.setattr(fw, "_read_firewall_options", boom)
    monkeypatch.setattr(
        fw,
        "list_vm_firewall_rules_strict",
        lambda node, vmid, rtype: [{"pos": 0}],
    )

    # 讀不到選項不能顯示成「防火牆關閉」：第三個值要標記讀取失敗，規則照常帶回
    assert fw._probe_topology_vm({"vmid": "100", "node": "pve1", "type": "qemu"}) == (
        False,
        [{"pos": 0}],
        True,
    )


def test_probe_topology_vm_marks_rules_failure_and_keeps_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(node: str, vmid: int, rtype: str) -> list:
        raise RuntimeError("rules boom")

    monkeypatch.setattr(fw, "_read_firewall_options", lambda *a: {"enable": 1})
    monkeypatch.setattr(fw, "list_vm_firewall_rules_strict", boom)

    assert fw._probe_topology_vm({"vmid": "100", "node": "pve1", "type": "qemu"}) == (
        True,
        [],
        True,
    )


def test_probe_topology_vm_success_is_not_read_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fw, "_read_firewall_options", lambda *a: {"enable": 1})
    monkeypatch.setattr(
        fw, "list_vm_firewall_rules_strict", lambda *a: [{"pos": 0}]
    )

    assert fw._probe_topology_vm({"vmid": "100", "node": "pve1", "type": "qemu"}) == (
        True,
        [{"pos": 0}],
        False,
    )


def test_probe_topology_vms_empty() -> None:
    assert fw._probe_topology_vms([]) == {}


def test_get_topology_uses_saved_layout(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_owned_classes(*, session: Any, user: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(
        fw.resource_access,
        "list_reachable_resources",
        lambda *, session, user: [
            SimpleNamespace(vmid=100, user_id="u1", teaching_class_id=None),
            SimpleNamespace(vmid=101, user_id="u1", teaching_class_id=None),
            # PVE 上找不到的機器不出現在拓撲
            SimpleNamespace(vmid=102, user_id="u1", teaching_class_id=None),
        ],
    )
    monkeypatch.setattr(
        fw.resource_access,
        "list_owned_teaching_class_ids",
        no_owned_classes,
    )
    monkeypatch.setattr(
        fw.resource_access,
        "can_manage_resource",
        lambda *, resource, user, owned_class_ids: True,
    )
    monkeypatch.setattr(
        fw.resource_kind,
        "classify_many",
        lambda session, resources: {101: "quick_practice"},
    )
    monkeypatch.setattr(
        fw.layout_repo,
        "get_layout",
        lambda *, session, user_id: [
            SimpleNamespace(vmid=100, node_type="vm", position_x=11.0, position_y=22.0),
            SimpleNamespace(
                vmid=None, node_type="gateway", position_x=33.0, position_y=44.0
            ),
        ],
    )
    pve = [
        {
            "vmid": 100,
            "node": "pve1",
            "type": "qemu",
            "name": "web",
            "status": "running",
        },
        {"vmid": 101, "node": "pve1", "type": "lxc", "name": "db", "status": "stopped"},
    ]
    monkeypatch.setattr(
        fw,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources=lambda: pve,
            get_ip_address=lambda node, vmid, rtype: None,
        ),
    )
    monkeypatch.setattr(
        fw.live_ip,
        "start_live_ip_probes",
        lambda resources, lookup: SimpleNamespace(collect=lambda: {100: "10.0.0.100"}),
    )
    monkeypatch.setattr(
        fw.resource_repo,
        "sync_ip_cache_many",
        lambda *, session, live_ips: {k: v or "cached" for k, v in live_ips.items()},
    )
    monkeypatch.setattr(
        fw, "_read_firewall_options", lambda node, vmid, rtype: {"enable": 1}
    )
    monkeypatch.setattr(
        fw, "list_vm_firewall_rules_strict", lambda node, vmid, rtype: []
    )
    monkeypatch.setattr(fw, "_enrich_edges_from_db", lambda edges, session: None)

    resp = fw.get_topology(user=SimpleNamespace(id="u1"), session=object())  # type: ignore[arg-type]

    by_vmid = {n.vmid: n for n in resp.nodes}
    assert set(by_vmid) == {100, 101, None}
    assert by_vmid[100].firewall_read_failed is False
    assert by_vmid[100].firewall_enabled is True
    assert (by_vmid[100].position_x, by_vmid[100].position_y) == (11.0, 22.0)
    assert (by_vmid[101].position_x, by_vmid[101].position_y) == (100.0, 220.0)
    assert by_vmid[100].ip_address == "10.0.0.100"
    assert by_vmid[101].ip_address == "cached"
    assert by_vmid[100].can_manage is True
    assert by_vmid[101].can_manage is False
    assert (by_vmid[None].position_x, by_vmid[None].position_y) == (33.0, 44.0)


def test_get_topology_carries_teaching_class_id_code_and_term(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同名班級靠 id 分組、靠代碼與學期消歧：節點要帶齊三個欄位。"""
    class_id = uuid.uuid4()
    monkeypatch.setattr(
        fw.resource_access,
        "list_reachable_resources",
        lambda *, session, user: [
            SimpleNamespace(
                vmid=100, user_id="u1", teaching_class_id=class_id
            )
        ],
    )
    monkeypatch.setattr(
        fw.resource_access,
        "list_owned_teaching_class_ids",
        lambda *, session, user: set(),
    )
    monkeypatch.setattr(
        fw.resource_access,
        "can_manage_resource",
        lambda *, resource, user, owned_class_ids: True,
    )
    monkeypatch.setattr(fw.resource_kind, "classify_many", lambda session, resources: {})
    monkeypatch.setattr(fw.layout_repo, "get_layout", lambda *, session, user_id: [])
    monkeypatch.setattr(
        fw,
        "proxmox_service",
        SimpleNamespace(
            list_all_resources=lambda: [
                {
                    "vmid": 100,
                    "node": "pve1",
                    "type": "qemu",
                    "name": "web",
                    "status": "running",
                }
            ],
            get_ip_address=lambda node, vmid, rtype: None,
        ),
    )
    monkeypatch.setattr(
        fw.live_ip,
        "start_live_ip_probes",
        lambda resources, lookup: SimpleNamespace(collect=lambda: {}),
    )
    monkeypatch.setattr(
        fw.resource_repo,
        "sync_ip_cache_many",
        lambda *, session, live_ips: {},
    )
    monkeypatch.setattr(fw, "_read_firewall_options", lambda *a: {"enable": 1})
    monkeypatch.setattr(fw, "list_vm_firewall_rules_strict", lambda *a: [])
    monkeypatch.setattr(fw, "_enrich_edges_from_db", lambda edges, session: None)

    session = _FakeSession([(class_id, "網路安全", "SEC101", "113-1")])
    resp = fw.get_topology(user=SimpleNamespace(id="u1"), session=session)  # type: ignore[arg-type]

    node = next(n for n in resp.nodes if n.vmid == 100)
    assert node.teaching_class_name == "網路安全"
    assert node.teaching_class_id == class_id
    assert node.teaching_class_code == "SEC101"
    assert node.teaching_class_term == "113-1"


# ─── 單台 VM 對外服務 ───────────────────────────────────────────────────────


def test_list_vm_published_services_merges_rules_and_orphans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def edges_for(vmids: list[int]) -> list[TopologyEdge]:
        return [
            TopologyEdge(source_vmid=150, target_vmid=None, ports=[]),
            TopologyEdge(source_vmid=None, target_vmid=999, ports=[]),
            TopologyEdge(
                source_vmid=None,
                target_vmid=150,
                ports=[PortSpec(port=80, protocol="tcp")],
            ),
            TopologyEdge(
                source_vmid=None,
                target_vmid=150,
                ports=[PortSpec(port=80, protocol="tcp")],
            ),
        ]

    monkeypatch.setattr(fw, "get_connections_from_rules", edges_for)
    monkeypatch.setattr(fw, "_enrich_edges_from_db", lambda edges, session: None)
    monkeypatch.setattr(
        rp_repo,
        "list_rules_by_vmid",
        lambda session, vmid: [
            SimpleNamespace(
                internal_port=80,
                domain="dup.example.com",
                enable_https=True,
                allow_indexing=False,
            ),
            SimpleNamespace(
                internal_port=443,
                domain="web.example.com",
                enable_https=True,
                allow_indexing=False,
            ),
        ],
    )
    monkeypatch.setattr(
        nat_repo,
        "list_rules_by_vmid",
        lambda session, vmid: [
            SimpleNamespace(internal_port=443, protocol="tcp", external_port=8443),
            SimpleNamespace(internal_port=22, protocol="tcp", external_port=2222),
        ],
    )

    services = fw.list_vm_published_services(150, object())  # type: ignore[arg-type]

    assert [(s.port, s.mode, s.firewall_rule_present) for s in services] == [
        (22, "port_forward", False),
        (80, "firewall_only", True),
        (443, "domain", False),
    ]
    assert services[2].url == "https://web.example.com"


def test_publish_vm_service_domain_checks_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    checked: list[str] = []
    created: list[Any] = []
    monkeypatch.setattr(fw, "list_vm_published_services", lambda vmid, session: [])
    monkeypatch.setattr(
        reverse_proxy_service,
        "assert_domain_available",
        lambda session, domain: checked.append(domain),
    )
    monkeypatch.setattr(
        fw,
        "create_connection",
        lambda **kwargs: created.append(kwargs),
    )

    result = fw.publish_vm_service(
        150,
        PublishedServiceCreate(
            port=80, mode="domain", domain="Web.Example.com", enable_https=False
        ),
        object(),  # type: ignore[arg-type]
    )

    assert checked == ["web.example.com"]
    assert created[0]["target_vmid"] == 150
    assert result.mode == "domain"
    assert result.url == "http://web.example.com"


def test_unpublish_vm_service_deletes_inbound_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(fw, "delete_connection", lambda **kwargs: calls.append(kwargs))
    session = object()

    fw.unpublish_vm_service(150, PublishedServiceRef(port=53, protocol="udp"), session)  # type: ignore[arg-type]

    assert calls[0]["source_vmid"] is None
    assert calls[0]["target_vmid"] == 150
    assert [(p.port, p.protocol) for p in calls[0]["ports"]] == [(53, "udp")]
    assert calls[0]["session"] is session


@pytest.fixture
def replace_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(
        services=[
            PublishedService(
                port=80, protocol="tcp", mode="domain", domain="old.example.com"
            ),
            PublishedService(
                port=22, protocol="tcp", mode="port_forward", external_port=2222
            ),
        ],
        rp_rules=[],
        domain_checks=[],
        port_checks=[],
        unpublished=[],
        created=[],
        create_failures=0,
    )
    monkeypatch.setattr(
        fw, "list_vm_published_services", lambda vmid, session: state.services
    )
    monkeypatch.setattr(
        rp_repo, "list_rules_by_vmid", lambda session, vmid: state.rp_rules
    )
    monkeypatch.setattr(
        reverse_proxy_service,
        "assert_domain_available",
        lambda session, domain, exclude_rule_id=None: state.domain_checks.append(
            (domain, exclude_rule_id)
        ),
    )
    monkeypatch.setattr(
        nat_service,
        "check_port_available",
        lambda port, proto, session: state.port_checks.append((port, proto)),
    )
    monkeypatch.setattr(
        fw,
        "unpublish_vm_service",
        lambda vmid, ref, session: state.unpublished.append((ref.port, ref.protocol)),
    )
    monkeypatch.setattr(fw, "_ensure_gateway_reachable", lambda session: None)
    # 還原路徑會讀 PVE 確認入站規則是否還在：沒有規則時走完整重建
    monkeypatch.setattr(
        fw,
        "proxmox_service",
        SimpleNamespace(
            find_resource=lambda vmid, **kwargs: {
                "node": "pve1", "type": "qemu", "vmid": vmid
            }
        ),
    )
    monkeypatch.setattr(fw, "list_vm_firewall_rules_strict", lambda node, vmid, rtype: [])

    def fake_create(**kwargs: Any) -> None:
        state.created.append(kwargs["ports"][0])
        if state.create_failures > 0:
            state.create_failures -= 1
            raise ProxmoxError("create boom")

    monkeypatch.setattr(fw, "create_connection", fake_create)
    return state


def _replace(current: PublishedServiceRef, replacement: PublishedServiceCreate) -> Any:
    return fw.replace_vm_service(150, current, replacement, object())  # type: ignore[arg-type]


def test_replace_vm_service_missing_and_conflicting(
    replace_env: SimpleNamespace,
) -> None:
    with pytest.raises(NotFoundError):
        _replace(PublishedServiceRef(port=443), PublishedServiceCreate(port=443))
    with pytest.raises(BadRequestError):
        _replace(PublishedServiceRef(port=80), PublishedServiceCreate(port=22))
    assert replace_env.unpublished == []


def test_replace_vm_service_domain_excludes_own_rule(
    replace_env: SimpleNamespace,
) -> None:
    rule_id = uuid.uuid4()
    replace_env.rp_rules = [
        SimpleNamespace(id=uuid.uuid4(), internal_port=8080, domain="old.example.com"),
        SimpleNamespace(id=rule_id, internal_port=80, domain="old.example.com"),
    ]

    result = _replace(
        PublishedServiceRef(port=80),
        PublishedServiceCreate(port=80, mode="domain", domain="old.example.com"),
    )

    assert replace_env.domain_checks == [("old.example.com", rule_id)]
    assert replace_env.unpublished == [(80, "tcp")]
    assert result.url == "https://old.example.com"


def test_replace_vm_service_restore_failure_is_logged(
    replace_env: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    replace_env.create_failures = 2

    with caplog.at_level("ERROR", logger=fw.__name__):
        with pytest.raises(ProxmoxError):
            _replace(PublishedServiceRef(port=80), PublishedServiceCreate(port=80))

    assert len(replace_env.created) == 2
    assert any(
        record.levelname == "ERROR"
        and "還原原本的發布也失敗" in record.getMessage()
        and record.exc_info is not None
        and str(record.exc_info[1]) == "create boom"
        for record in caplog.records
    )


def test_replace_vm_service_restores_when_unpublish_fails(
    replace_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤下中途失敗也要還原原本的服務，不可直接往外拋。"""

    def failing_unpublish(vmid: int, ref: Any, session: Any) -> None:
        raise ProxmoxError("unpublish boom")

    monkeypatch.setattr(fw, "unpublish_vm_service", failing_unpublish)

    with pytest.raises(ProxmoxError, match="unpublish boom"):
        _replace(PublishedServiceRef(port=80), PublishedServiceCreate(port=80))

    # 還原時建立的是原本的網域服務，而不是新設定
    assert [(p.port, p.domain) for p in replace_env.created] == [
        (80, "old.example.com")
    ]


def test_replace_vm_service_blocks_when_gateway_unreachable(
    replace_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤下前 Gateway 連不上就先擋下，不撤舊服務。"""

    def unreachable(session: Any) -> None:
        raise ProxmoxError("gateway unreachable")

    monkeypatch.setattr(fw, "_ensure_gateway_reachable", unreachable)

    with pytest.raises(ProxmoxError, match="gateway unreachable"):
        _replace(PublishedServiceRef(port=80), PublishedServiceCreate(port=80))

    assert replace_env.unpublished == []
    assert replace_env.created == []


def test_replace_vm_service_blocks_reserved_kept_external_port_before_unpublish(
    replace_env: SimpleNamespace,
) -> None:
    """沿用自己原本的對外 port 若是保留 port，撤下舊規則之前就要擋下。

    撤下後才在建立時發現是保留 port，還原舊服務也會被同一條檢查擋住，
    原本的服務會弄丟，所以保留檢查要在撤下之前做。
    """
    replace_env.services = [
        PublishedService(
            port=8080, protocol="tcp", mode="port_forward", external_port=22
        )
    ]

    with pytest.raises(BadRequestError):
        _replace(
            PublishedServiceRef(port=8080),
            PublishedServiceCreate(
                port=8081, mode="port_forward", external_port=22
            ),
        )

    assert replace_env.unpublished == []
    assert replace_env.created == []


def test_replace_vm_service_keeps_own_non_reserved_external_port(
    replace_env: SimpleNamespace,
) -> None:
    """沿用自己原本的非保留對外 port 只換內部 port：不走占用檢查，照常撤下重建。"""
    result = _replace(
        PublishedServiceRef(port=22),
        PublishedServiceCreate(port=8080, mode="port_forward", external_port=2222),
    )

    assert replace_env.port_checks == []
    assert replace_env.unpublished == [(22, "tcp")]
    assert [(p.port, p.external_port) for p in replace_env.created] == [(8080, 2222)]
    assert result.port == 8080
    assert result.external_port == 2222


@pytest.fixture
def move_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(
        unpublished=[],
        created=[],
        gateway_checks=0,
        restored_inbound=[],
        record_still_present=False,
        create_failures=0,
    )
    monkeypatch.setattr(
        fw,
        "unpublish_vm_service",
        lambda vmid, ref, session: state.unpublished.append(
            (vmid, ref.port, ref.protocol)
        ),
    )

    def check_gateway(session: Any) -> None:
        state.gateway_checks += 1

    monkeypatch.setattr(fw, "_ensure_gateway_reachable", check_gateway)
    # 還原路徑會讀 PVE 確認入站規則是否還在：沒有規則時走完整重建
    monkeypatch.setattr(
        fw,
        "proxmox_service",
        SimpleNamespace(
            find_resource=lambda vmid, **kwargs: {
                "node": "pve1", "type": "qemu", "vmid": vmid
            }
        ),
    )
    monkeypatch.setattr(fw, "list_vm_firewall_rules_strict", lambda node, vmid, rtype: [])
    monkeypatch.setattr(
        fw,
        "_old_gateway_record_still_present",
        lambda vmid, old_service, session: state.record_still_present,
    )
    monkeypatch.setattr(
        fw,
        "_restore_inbound_rule_only",
        lambda vmid, old_spec, session: state.restored_inbound.append(
            (vmid, old_spec)
        ),
    )

    def fake_create(**kwargs: Any) -> None:
        state.created.append((kwargs["target_vmid"], kwargs["ports"][0]))
        if state.create_failures > 0:
            state.create_failures -= 1
            raise ProxmoxError("create boom")

    monkeypatch.setattr(fw, "create_connection", fake_create)
    return state


def _old_spec() -> PortSpec:
    return PortSpec(
        port=80,
        protocol="tcp",
        domain="a.example.com",
        enable_https=True,
        allow_indexing=False,
    )


def _new_replacement() -> PublishedServiceCreate:
    return PublishedServiceCreate(
        port=8080,
        protocol="tcp",
        mode="domain",
        domain="app.example.com",
        enable_https=True,
        allow_indexing=True,
    )


def test_move_vm_service_moves_domain_service(move_env: SimpleNamespace) -> None:
    result = fw.move_vm_service(101, _old_spec(), 202, _new_replacement(), object())

    assert move_env.gateway_checks == 1
    assert move_env.unpublished == [(101, 80, "tcp")]
    assert [(vmid, spec.port, spec.domain) for vmid, spec in move_env.created] == [
        (202, 8080, "app.example.com")
    ]
    assert result.url == "https://app.example.com"
    assert result.allow_indexing is True


def test_move_vm_service_restores_old_service_when_new_publish_fails(
    move_env: SimpleNamespace,
) -> None:
    move_env.create_failures = 1

    with pytest.raises(ProxmoxError, match="create boom"):
        fw.move_vm_service(101, _old_spec(), 202, _new_replacement(), object())

    assert [(vmid, spec.port, spec.domain) for vmid, spec in move_env.created] == [
        (202, 8080, "app.example.com"),
        (101, 80, "a.example.com"),
    ]


def test_move_vm_service_restores_when_unpublish_fails(
    move_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing_unpublish(vmid: int, ref: Any, session: Any) -> None:
        raise ProxmoxError("nginx sync failed")

    monkeypatch.setattr(fw, "unpublish_vm_service", failing_unpublish)

    with pytest.raises(ProxmoxError, match="nginx sync failed"):
        fw.move_vm_service(101, _old_spec(), 202, _new_replacement(), object())

    assert [(vmid, spec.port, spec.domain) for vmid, spec in move_env.created] == [
        (101, 80, "a.example.com")
    ]
    assert move_env.restored_inbound == []


def test_move_vm_service_restores_inbound_only_when_gateway_record_still_present(
    move_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    move_env.record_still_present = True

    def failing_unpublish(vmid: int, ref: Any, session: Any) -> None:
        raise ProxmoxError("nginx sync failed")

    monkeypatch.setattr(fw, "unpublish_vm_service", failing_unpublish)

    with pytest.raises(ProxmoxError, match="nginx sync failed"):
        fw.move_vm_service(101, _old_spec(), 202, _new_replacement(), object())

    assert move_env.created == []
    assert [(vmid, spec.port, spec.domain) for vmid, spec in move_env.restored_inbound] == [
        (101, 80, "a.example.com")
    ]


def test_move_vm_service_blocks_when_gateway_unreachable(
    move_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreachable(session: Any) -> None:
        raise ProxmoxError("gateway unreachable")

    monkeypatch.setattr(fw, "_ensure_gateway_reachable", unreachable)

    with pytest.raises(ProxmoxError, match="gateway unreachable"):
        fw.move_vm_service(101, _old_spec(), 202, _new_replacement(), object())

    assert move_env.unpublished == []
    assert move_env.created == []


def test_move_vm_service_restore_failure_is_logged(
    move_env: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    move_env.create_failures = 2

    with caplog.at_level("ERROR", logger=fw.__name__):
        with pytest.raises(ProxmoxError, match="create boom"):
            fw.move_vm_service(101, _old_spec(), 202, _new_replacement(), object())

    assert len(move_env.created) == 2
    assert any(
        record.levelname == "ERROR"
        and "還原原本的發布也失敗" in record.getMessage()
        and record.exc_info is not None
        and str(record.exc_info[1]) == "create boom"
        for record in caplog.records
    )


# ─── replace_vm_service 完整鏈條（只換 PVE、Cloudflare 與 repository）──────


@pytest.fixture
def replace_chain_env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """``replace_vm_service`` 的完整鏈條，狀態以記憶體假資料保存。

    ``unpublish_vm_service``、``delete_connection``、``create_connection``、
    ``_remove_rules``、``apply_reverse_proxy_rule`` 全部走真的實作，只替換
    PVE（規則讀寫與找機器）、Cloudflare 與 repository 邊界；Gateway 的
    nginx 同步與 SSH 探測換成記錄呼叫的替身。
    """
    zone_id = "zone-1"
    state = SimpleNamespace(
        vmid=150,
        vm_ip="10.0.0.5",
        pve_rules=[
            {
                "pos": 0,
                "type": "in",
                "action": "ACCEPT",
                "proto": "tcp",
                "dport": "80",
                "enable": 1,
                "comment": "SkyLab:gateway->150:80/tcp",
            }
        ],
        rp_rules=[
            SimpleNamespace(
                id=uuid.uuid4(),
                vmid=150,
                vm_ip="10.0.0.5",
                domain="app.example.com",
                zone_id=zone_id,
                cloudflare_record_id="rec-1",
                internal_port=80,
                enable_https=False,
                allow_indexing=False,
                dns_provider="cloudflare",
            )
        ],
        dns_records={
            zone_id: [
                SimpleNamespace(
                    id="rec-1",
                    name="app.example.com",
                    type="A",
                    comment="SkyLab reverse proxy vmid=150",
                )
            ]
        },
        nat_rules=[],
        fail_dns_delete=False,
        fail_next_upsert=0,
        sync_calls=[],
        stream_sync_calls=[],
        next_record=2,
    )

    class FakeSession:
        def get(self, model: Any, key: Any) -> Any:
            return SimpleNamespace()

        def exec(self, statement: Any) -> Any:
            return SimpleNamespace(all=lambda: [], first=lambda: None)

    state.session = FakeSession()

    def find_resource(vmid: int, *, strict: bool = False) -> dict:
        if vmid != state.vmid:
            raise NotFoundError("missing")
        return {"node": "pve1", "type": "qemu", "vmid": vmid}

    def list_pve_rules(node: str, vmid: int, resource_type: Any) -> list[dict]:
        return [dict(rule) for rule in state.pve_rules]

    def create_pve_rule(
        node: str, vmid: int, resource_type: Any, rule: dict
    ) -> None:
        state.pve_rules.append({"pos": len(state.pve_rules), **rule})

    def delete_pve_rule_by_pos(
        node: str, vmid: int, resource_type: Any, pos: int
    ) -> None:
        state.pve_rules = [rule for rule in state.pve_rules if rule["pos"] != pos]
        for index, rule in enumerate(state.pve_rules):
            rule["pos"] = index

    monkeypatch.setattr(
        fw, "proxmox_service", SimpleNamespace(find_resource=find_resource)
    )
    monkeypatch.setattr(fw, "list_vm_firewall_rules_strict", list_pve_rules)
    monkeypatch.setattr(fw, "get_vm_firewall_rules", list_pve_rules)
    monkeypatch.setattr(fw, "create_rule", create_pve_rule)
    monkeypatch.setattr(fw, "delete_rule_by_pos", delete_pve_rule_by_pos)

    monkeypatch.setattr(rp_repo, "list_rules", lambda session: list(state.rp_rules))
    monkeypatch.setattr(
        rp_repo,
        "list_rules_by_vmid",
        lambda session, vmid: [r for r in state.rp_rules if r.vmid == vmid],
    )
    monkeypatch.setattr(
        rp_repo,
        "list_rules_by_vmids",
        lambda session, vmids: [r for r in state.rp_rules if r.vmid in vmids],
    )
    monkeypatch.setattr(
        rp_repo,
        "get_rule",
        lambda session, rule_id: next(
            (r for r in state.rp_rules if r.id == rule_id), None
        ),
    )
    monkeypatch.setattr(
        rp_repo,
        "is_domain_taken",
        lambda session, domain, exclude_rule_id=None: any(
            r.domain == domain and r.id != exclude_rule_id for r in state.rp_rules
        ),
    )

    def create_rp_rule(session: Any, rule: Any) -> Any:
        if getattr(rule, "id", None) is None:
            rule.id = uuid.uuid4()
        state.rp_rules.append(rule)
        return rule

    monkeypatch.setattr(rp_repo, "create_rule", create_rp_rule)
    monkeypatch.setattr(rp_repo, "update_rule", lambda session, rule: rule)

    def delete_rp_rule(session: Any, rule: Any) -> None:
        state.rp_rules = [r for r in state.rp_rules if r is not rule]

    monkeypatch.setattr(rp_repo, "delete_rule", delete_rp_rule)

    monkeypatch.setattr(nat_repo, "list_rules", lambda session: list(state.nat_rules))
    monkeypatch.setattr(
        nat_repo,
        "list_rules_by_vmid",
        lambda session, vmid: [r for r in state.nat_rules if r.vmid == vmid],
    )
    monkeypatch.setattr(
        nat_repo,
        "list_rules_by_vmids",
        lambda session, vmids: [r for r in state.nat_rules if r.vmid in vmids],
    )
    monkeypatch.setattr(
        nat_repo,
        "list_rules_by_vmid_and_port",
        lambda session, vmid, port, protocol: [
            r
            for r in state.nat_rules
            if r.vmid == vmid
            and r.internal_port == port
            and r.protocol == protocol
        ],
    )
    monkeypatch.setattr(
        nat_repo,
        "is_external_port_taken",
        lambda session, external_port, protocol: any(
            r.external_port == external_port and r.protocol == protocol
            for r in state.nat_rules
        ),
    )

    def create_nat_rule(session: Any, rule: Any) -> Any:
        if not any(r is rule for r in state.nat_rules):
            state.nat_rules.append(rule)
        return rule

    monkeypatch.setattr(nat_repo, "create_rule", create_nat_rule)

    def delete_nat_rule(session: Any, rule: Any, **kwargs: Any) -> None:
        state.nat_rules[:] = [r for r in state.nat_rules if r is not rule]

    monkeypatch.setattr(nat_repo, "delete_rule", delete_nat_rule)

    def delete_nat_rules(session: Any, rules: Any, **kwargs: Any) -> Any:
        doomed = {id(r) for r in rules}
        state.nat_rules[:] = [r for r in state.nat_rules if id(r) not in doomed]
        return rules

    monkeypatch.setattr(nat_repo, "delete_rules", delete_nat_rules)

    monkeypatch.setattr(
        gw_repo,
        "get_gateway_config",
        lambda session: SimpleNamespace(
            host="gw.example.com",
            ssh_port=22,
            ssh_user="root",
            encrypted_private_key="KEY",
        ),
    )
    monkeypatch.setattr(
        resource_repo,
        "get_allocated_ip_address",
        lambda session=None, vmid=None: state.vm_ip,
    )
    monkeypatch.setattr(
        ip_management_service,
        "get_subnet_config",
        lambda session: SimpleNamespace(
            cidr="10.0.0.0/24",
            gateway="10.0.0.1",
            gateway_vm_ip=None,
            platform_ip=None,
        ),
    )
    monkeypatch.setattr(
        platform_entry_service,
        "is_platform_domain",
        lambda session, domain: False,
    )

    monkeypatch.setattr(
        cloudflare_service,
        "get_public_config",
        lambda session: SimpleNamespace(
            is_configured=True,
            has_default_dns_target=True,
            default_dns_target_type="A",
            default_dns_target_value="1.2.3.4",
        ),
    )
    monkeypatch.setattr(
        cloudflare_service,
        "list_zones",
        lambda **kwargs: SimpleNamespace(
            items=[SimpleNamespace(id=zone_id, name="example.com")],
            page_info=SimpleNamespace(total_pages=1),
        ),
    )
    monkeypatch.setattr(
        cloudflare_service,
        "get_zone",
        lambda **kwargs: SimpleNamespace(id=zone_id, name="example.com"),
    )

    def list_dns_records(**kwargs: Any) -> Any:
        exact_name = kwargs.get("exact_name")
        records = state.dns_records.get(kwargs["zone_id"], [])
        if exact_name:
            records = [r for r in records if r.name == exact_name]
        return SimpleNamespace(items=list(records))

    monkeypatch.setattr(cloudflare_service, "list_dns_records", list_dns_records)

    def upsert_dns_record(**kwargs: Any) -> Any:
        if state.fail_next_upsert > 0:
            state.fail_next_upsert -= 1
            raise BadRequestError("upsert boom")
        records = state.dns_records.setdefault(kwargs["zone_id"], [])
        for record in records:
            if record.name == kwargs["domain"] and record.type == "A":
                record.comment = f"SkyLab reverse proxy vmid={kwargs['vmid']}"
                return record
        record = SimpleNamespace(
            id=f"rec-{state.next_record}",
            name=kwargs["domain"],
            type="A",
            comment=f"SkyLab reverse proxy vmid={kwargs['vmid']}",
        )
        state.next_record += 1
        records.append(record)
        return record

    monkeypatch.setattr(
        cloudflare_service, "upsert_reverse_proxy_dns_record", upsert_dns_record
    )

    def delete_dns_record(**kwargs: Any) -> None:
        if state.fail_dns_delete:
            raise GatewayTimeoutError("dns delete timeout")
        state.dns_records[kwargs["zone_id"]] = [
            r
            for r in state.dns_records.get(kwargs["zone_id"], [])
            if r.id != kwargs["record_id"]
        ]

    monkeypatch.setattr(
        cloudflare_service, "delete_reverse_proxy_dns_record", delete_dns_record
    )

    @contextmanager
    def gateway_client(session: Any) -> Any:
        yield SimpleNamespace()

    monkeypatch.setattr(gateway_service, "gateway_client_or_502", gateway_client)
    monkeypatch.setattr(
        reverse_proxy_service,
        "_sync_nginx",
        lambda session, *, exclude_rule_ids=None: state.sync_calls.append(
            frozenset(exclude_rule_ids) if exclude_rule_ids else None
        ),
    )
    monkeypatch.setattr(
        nat_service,
        "_sync_nginx_stream",
        lambda session, rules=None: state.stream_sync_calls.append(rules),
    )
    return state


def _switch_to_https(env: SimpleNamespace) -> Any:
    return fw.replace_vm_service(
        150,
        PublishedServiceRef(port=80),
        PublishedServiceCreate(
            port=80, mode="domain", domain="app.example.com", enable_https=True
        ),
        env.session,
    )


def test_replace_vm_service_keeps_service_when_dns_delete_times_out(
    replace_chain_env: SimpleNamespace, caplog: pytest.LogCaptureFixture
) -> None:
    """撤下舊服務時 Cloudflare 刪除逾時：往外拋，但 PVE 規則、DB 規則、DNS 都還在。

    撤下要先清 Gateway 再刪 PVE 入站規則，DNS 刪除失敗時入站規則還沒被刪，
    還原路徑只重新同步 nginx，不可把 DB 規則或 DNS 紀錄弄丟。
    """
    old_id = replace_chain_env.rp_rules[0].id
    replace_chain_env.fail_dns_delete = True

    with caplog.at_level("ERROR", logger=fw.__name__):
        with pytest.raises(GatewayTimeoutError, match="dns delete timeout"):
            _switch_to_https(replace_chain_env)

    # 第一次同步排除舊規則把網域從 nginx 拿掉，還原時再同步一次不排除
    # 任何規則，把網域依 DB 補回 Gateway；還原成功不該記「還原也失敗」。
    assert replace_chain_env.sync_calls == [frozenset({old_id}), None]
    assert not any(
        "還原原本的發布也失敗" in record.getMessage() for record in caplog.records
    )
    assert [r["comment"] for r in replace_chain_env.pve_rules] == [
        "SkyLab:gateway->150:80/tcp"
    ]
    assert len(replace_chain_env.rp_rules) == 1
    assert replace_chain_env.rp_rules[0].enable_https is False
    assert replace_chain_env.rp_rules[0].domain == "app.example.com"
    assert [r.id for r in replace_chain_env.dns_records["zone-1"]] == ["rec-1"]


def test_replace_vm_service_succeeds_after_cloudflare_recovers(
    replace_chain_env: SimpleNamespace,
) -> None:
    """Cloudflare 恢復後再編輯一次：舊的完整撤下，新設定（HTTPS）建起來。"""
    replace_chain_env.fail_dns_delete = True
    with pytest.raises(GatewayTimeoutError, match="dns delete timeout"):
        _switch_to_https(replace_chain_env)

    replace_chain_env.fail_dns_delete = False
    result = _switch_to_https(replace_chain_env)

    assert result.enable_https is True
    assert result.url == "https://app.example.com"
    assert len(replace_chain_env.rp_rules) == 1
    assert replace_chain_env.rp_rules[0].enable_https is True
    assert [r["comment"] for r in replace_chain_env.pve_rules] == [
        "SkyLab:gateway->150:80/tcp"
    ]
    assert len(replace_chain_env.dns_records["zone-1"]) == 1
    assert replace_chain_env.dns_records["zone-1"][0].name == "app.example.com"


def test_replace_vm_service_restores_old_settings_when_new_publish_fails(
    replace_chain_env: SimpleNamespace,
) -> None:
    """新設定發布失敗（舊的已完整撤下）時，用原設定完整重建。"""
    replace_chain_env.fail_next_upsert = 1

    with pytest.raises(BadRequestError, match="upsert boom"):
        _switch_to_https(replace_chain_env)

    assert len(replace_chain_env.rp_rules) == 1
    assert replace_chain_env.rp_rules[0].enable_https is False
    assert replace_chain_env.rp_rules[0].domain == "app.example.com"
    assert [r["comment"] for r in replace_chain_env.pve_rules] == [
        "SkyLab:gateway->150:80/tcp"
    ]
    assert len(replace_chain_env.dns_records["zone-1"]) == 1
    assert replace_chain_env.dns_records["zone-1"][0].name == "app.example.com"


def _fail_pve_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_delete(node: str, vmid: int, resource_type: Any, pos: int) -> None:
        raise ProxmoxError("pve delete timeout")

    monkeypatch.setattr(fw, "delete_rule_by_pos", fail_delete)


def test_move_vm_service_restores_gateway_record_when_pve_delete_fails(
    replace_chain_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """撤下舊服務時 Gateway 已清完、刪 PVE 入站規則失敗：只補回 Gateway 紀錄。

    入站規則還在但反向代理列與 DNS 已被撤下時，原本的網址就失效了；
    還原不可再呼叫 create_connection（會因規則已存在而失敗），要依舊
    規格補回反向代理列與 DNS，且不動 PVE 規則。
    """
    _fail_pve_delete(monkeypatch)

    with pytest.raises(ProxmoxError):
        fw.move_vm_service(
            150,
            PortSpec(
                port=80, protocol="tcp", domain="app.example.com", enable_https=False
            ),
            202,
            PublishedServiceCreate(
                port=80, mode="domain", domain="app.example.com"
            ),
            replace_chain_env.session,
        )

    assert len(replace_chain_env.rp_rules) == 1
    assert replace_chain_env.rp_rules[0].vmid == 150
    assert replace_chain_env.rp_rules[0].domain == "app.example.com"
    assert replace_chain_env.rp_rules[0].enable_https is False
    assert replace_chain_env.rp_rules[0].internal_port == 80
    assert [r.name for r in replace_chain_env.dns_records["zone-1"]] == [
        "app.example.com"
    ]
    assert [r["comment"] for r in replace_chain_env.pve_rules] == [
        "SkyLab:gateway->150:80/tcp"
    ]


def test_replace_vm_service_restores_gateway_record_when_pve_delete_fails(
    replace_chain_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一台機器換發布設定時，刪 PVE 入站規則失敗也要補回原本的網域紀錄。"""
    _fail_pve_delete(monkeypatch)

    with pytest.raises(ProxmoxError):
        _switch_to_https(replace_chain_env)

    assert len(replace_chain_env.rp_rules) == 1
    assert replace_chain_env.rp_rules[0].vmid == 150
    assert replace_chain_env.rp_rules[0].domain == "app.example.com"
    assert replace_chain_env.rp_rules[0].enable_https is False
    assert [r.name for r in replace_chain_env.dns_records["zone-1"]] == [
        "app.example.com"
    ]
    assert [r["comment"] for r in replace_chain_env.pve_rules] == [
        "SkyLab:gateway->150:80/tcp"
    ]


def test_replace_vm_service_does_not_recreate_when_pve_delete_fails(
    replace_chain_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Gateway 已清完、刪 PVE 入站規則失敗時，還原只補 Gateway 紀錄。

    入站規則還在時不可再呼叫 ``create_connection``：會因規則已存在而失敗
    並記下「還原原本的發布也失敗」。還原成功時 PVE 上仍只有一條入站規則。
    """

    def fail_delete(node: str, vmid: int, resource_type: Any, pos: int) -> None:
        raise ProxmoxError("pve delete boom")

    monkeypatch.setattr(fw, "delete_rule_by_pos", fail_delete)

    with caplog.at_level("ERROR", logger=fw.__name__):
        with pytest.raises(ProxmoxError):
            _switch_to_https(replace_chain_env)

    assert not any(
        "還原原本的發布也失敗" in record.getMessage() for record in caplog.records
    )
    assert [r["comment"] for r in replace_chain_env.pve_rules] == [
        "SkyLab:gateway->150:80/tcp"
    ]
    assert len(replace_chain_env.rp_rules) == 1
    assert replace_chain_env.rp_rules[0].domain == "app.example.com"
    assert replace_chain_env.rp_rules[0].enable_https is False
    assert [r.name for r in replace_chain_env.dns_records["zone-1"]] == [
        "app.example.com"
    ]


def test_replace_vm_service_restores_nat_rule_when_pve_delete_fails(
    replace_chain_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """舊服務是 port 轉發時，刪 PVE 入站規則失敗要以原本的對外 port 補回 NAT。"""
    replace_chain_env.rp_rules = []
    replace_chain_env.pve_rules = [
        {
            "pos": 0,
            "type": "in",
            "action": "ACCEPT",
            "proto": "tcp",
            "dport": "8080",
            "enable": 1,
            "comment": "SkyLab:gateway->150:8080/tcp",
        }
    ]
    replace_chain_env.nat_rules = [
        SimpleNamespace(
            id=uuid.uuid4(),
            vmid=150,
            vm_ip="10.0.0.5",
            external_port=18080,
            internal_port=8080,
            protocol="tcp",
        )
    ]
    _fail_pve_delete(monkeypatch)

    with pytest.raises(ProxmoxError):
        fw.replace_vm_service(
            150,
            PublishedServiceRef(port=8080),
            PublishedServiceCreate(
                port=8080, mode="port_forward", external_port=18081
            ),
            replace_chain_env.session,
        )

    assert len(replace_chain_env.nat_rules) == 1
    assert replace_chain_env.nat_rules[0].vmid == 150
    assert replace_chain_env.nat_rules[0].external_port == 18080
    assert replace_chain_env.nat_rules[0].internal_port == 8080
    assert replace_chain_env.nat_rules[0].protocol == "tcp"
    assert replace_chain_env.nat_rules[0].vm_ip == "10.0.0.5"
    assert [r["comment"] for r in replace_chain_env.pve_rules] == [
        "SkyLab:gateway->150:8080/tcp"
    ]


# ─── 迷你拓撲 ───────────────────────────────────────────────────────────────


def test_topology_node_for_vm_with_details_degrades_on_options_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fw, "_get_vm_ip", lambda vmid, session=None: "10.0.0.5")

    def boom(node: str, vmid: int, rtype: str) -> dict:
        raise RuntimeError("options boom")

    monkeypatch.setattr(fw, "_read_firewall_options", boom)

    node = fw._topology_node_for_vm(
        100,
        {"node": "pve1", "type": "lxc", "name": "web", "status": "running"},
        None,
        x=1.0,
        y=2.0,
        with_details=True,
    )

    assert node.ip_address == "10.0.0.5"
    assert node.firewall_enabled is False
    # 讀不到選項不能顯示成「防火牆關閉」
    assert node.firewall_read_failed is True
    assert node.vm_type == "lxc"


def test_topology_node_without_details_marks_firewall_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """沒查防火牆的對端（迷你拓撲）：不可用預設值冒充「防火牆關閉」。"""

    def should_not_query(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("without_details 不該查防火牆或 IP")

    monkeypatch.setattr(fw, "_get_vm_ip", should_not_query)
    monkeypatch.setattr(fw, "_read_firewall_options", should_not_query)

    node = fw._topology_node_for_vm(
        200,
        {"node": "pve1", "type": "qemu", "name": "peer", "status": "running"},
        None,
        x=0.0,
        y=40.0,
        with_details=False,
    )

    assert node.firewall_enabled is False
    assert node.firewall_read_failed is True
    assert node.ip_address is None


def test_get_vm_topology_marks_who_can_manage_each_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """連線要寫兩端的規則：別人的機器、快速練習機、平台外建的機器都標成不能管。"""
    owner = SimpleNamespace(id=uuid.uuid4(), role="student", is_superuser=False)
    monkeypatch.setattr(
        fw,
        "proxmox_service",
        SimpleNamespace(
            find_resource=lambda vmid: {
                "node": "pve1", "type": "qemu", "name": f"vm{vmid}", "status": "running",
            }
        ),
    )
    monkeypatch.setattr(
        fw,
        "get_connections_from_rules",
        lambda vmids: [
            TopologyEdge(source_vmid=100, target_vmid=vmid, ports=[])
            for vmid in (200, 300, 400)
        ],
    )
    monkeypatch.setattr(fw, "_enrich_edges_from_db", lambda edges, session: None)
    monkeypatch.setattr(fw, "_get_vm_ip", lambda vmid, session=None: None)
    monkeypatch.setattr(fw, "_read_firewall_options", lambda node, vmid, rtype: {})
    rows = {
        100: SimpleNamespace(vmid=100, user_id=owner.id, teaching_class_id=None, allocation_scope="personal"),
        200: SimpleNamespace(vmid=200, user_id=uuid.uuid4(), teaching_class_id=None, allocation_scope="personal"),
        300: SimpleNamespace(vmid=300, user_id=owner.id, teaching_class_id=None, allocation_scope="personal"),
        # 400 沒有 Resource 列（平台外建的機器）
    }
    monkeypatch.setattr(
        fw.resource_repo,
        "get_resources_by_vmids",
        lambda *, session, vmids: {v: rows[v] for v in vmids if v in rows},
    )
    monkeypatch.setattr(
        fw.resource_access, "list_owned_teaching_class_ids", lambda *, session, user: set()
    )
    monkeypatch.setattr(
        fw.resource_kind,
        "classify_many",
        lambda session, resources: {100: "personal", 200: "personal", 300: "quick_practice"},
    )
    monkeypatch.setattr(fw, "can_bypass_resource_ownership", lambda user: False)
    trashed: set[int] = set()
    monkeypatch.setattr(fw.resource_repo, "trashed_vmids", lambda *, session: trashed)

    resp = fw.get_vm_topology(100, object(), user=owner)  # type: ignore[arg-type]

    assert {n.vmid: n.can_manage for n in resp.nodes if n.vmid is not None} == {
        100: True,   # 自己的個人機
        200: False,  # 別人的機器
        300: False,  # 自己的快速練習機
        400: False,  # 沒有 Resource 列，只有管理員能動
    }

    monkeypatch.setattr(fw, "can_bypass_resource_ownership", lambda user: True)
    admin_view = fw.get_vm_topology(100, object(), user=owner)  # type: ignore[arg-type]
    assert {n.vmid: n.can_manage for n in admin_view.nodes if n.vmid is not None}[400] is True

    # 資源回收桶裡的機器同樣讀不到 Resource 列，但它不是平台外建的：管理員也不能動
    trashed.add(400)
    admin_view = fw.get_vm_topology(100, object(), user=owner)  # type: ignore[arg-type]
    assert {n.vmid: n.can_manage for n in admin_view.nodes if n.vmid is not None}[400] is False


def test_get_vm_topology_places_peers_and_filters_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def find_resource(vmid: int) -> dict:
        if vmid == 300:
            raise NotFoundError("missing")
        return {
            "node": "pve1",
            "type": "qemu",
            "name": f"vm{vmid}",
            "status": "running",
        }

    monkeypatch.setattr(
        fw, "proxmox_service", SimpleNamespace(find_resource=find_resource)
    )
    monkeypatch.setattr(
        fw,
        "get_connections_from_rules",
        lambda vmids: [
            TopologyEdge(source_vmid=100, target_vmid=200, ports=[]),
            TopologyEdge(source_vmid=300, target_vmid=100, ports=[]),
            TopologyEdge(source_vmid=None, target_vmid=100, ports=[]),
            TopologyEdge(source_vmid=100, target_vmid=None, ports=[]),
        ],
    )
    monkeypatch.setattr(fw, "_enrich_edges_from_db", lambda edges, session: None)
    monkeypatch.setattr(fw, "_get_vm_ip", lambda vmid, session=None: "10.0.0.100")
    monkeypatch.setattr(
        fw, "_read_firewall_options", lambda node, vmid, rtype: {"enable": 1}
    )

    resp = fw.get_vm_topology(100, object())  # type: ignore[arg-type]

    assert [n.vmid for n in resp.nodes] == [200, 100, None]
    peer, center, internet = resp.nodes
    assert (peer.position_x, peer.position_y, peer.ip_address) == (0.0, 40.0, None)
    # 對端沒有查防火牆：標成未知，不可顯示成「防火牆關閉」；中心機查過
    assert peer.firewall_read_failed is True
    assert center.firewall_read_failed is False
    assert center.position_x == 340.0
    assert center.position_y == 40.0 + 110.0 / 2
    assert center.firewall_enabled is True
    assert internet.position_x == 680.0
    assert [(e.source_vmid, e.target_vmid) for e in resp.edges] == [
        (100, 200),
        (None, 100),
        (100, None),
    ]
