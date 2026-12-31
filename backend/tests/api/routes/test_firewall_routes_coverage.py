"""app/api/routes/firewall.py 路由層的單元測試（直接呼叫路由函式，service 全部替換）。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.api.routes import firewall as fw
from app.exceptions import (
    AppError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ProxmoxError,
)
from app.schemas.firewall import (
    ConnectionCreate,
    ConnectionDelete,
    FirewallRuleCreate,
    FirewallRuleUpdate,
    LayoutNodeUpdate,
    LayoutUpdate,
    PortSpec,
    PublishedServiceCreate,
    PublishedServiceIndexingUpdate,
    PublishedServiceRef,
    PublishedServiceUpdate,
)

SESSION = object()
RESOURCE = {"node": "pve1", "type": "qemu"}


def _user() -> Any:
    return SimpleNamespace(id=uuid.uuid4())


def _admin() -> Any:
    return SimpleNamespace(id=uuid.uuid4(), role="admin")


def _raiser(exc: Exception):
    def _fn(*_args: Any, **_kwargs: Any) -> Any:
        raise exc

    return _fn


@pytest.fixture()
def audits(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        fw.audit_service, "log_action", lambda **kwargs: calls.append(kwargs)
    )
    return calls


@pytest.fixture()
def access(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    checked: list[Any] = []
    monkeypatch.setattr(
        fw,
        "check_firewall_access",
        lambda **kwargs: checked.append(("fw", kwargs["vmid"])),
    )
    return checked


# ─── 拓撲 ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (NotFoundError("missing"), 404),
        (BadRequestError("bad"), 400),
        (ProxmoxError("down"), 502),
        (RuntimeError("boom"), 500),
    ],
)
def test_get_topology_errors(
    monkeypatch: pytest.MonkeyPatch, exc: Exception, status: int
) -> None:
    monkeypatch.setattr(fw.firewall_service, "get_topology", _raiser(exc))
    with pytest.raises(HTTPException) as info:
        fw.get_topology(session=SESSION, current_user=_user())
    assert info.value.status_code == status


# ─── 佈局 ─────────────────────────────────────────────────────────────────────


def test_save_layout(monkeypatch: pytest.MonkeyPatch, audits: list) -> None:
    saved: dict[str, Any] = {}
    monkeypatch.setattr(
        fw.layout_repo, "upsert_layout_batch", lambda **kwargs: saved.update(kwargs)
    )
    user = _user()
    body = LayoutUpdate(
        nodes=[
            LayoutNodeUpdate(vmid=101, node_type="vm", position_x=1.0, position_y=2.0),
            LayoutNodeUpdate(
                vmid=None, node_type="gateway", position_x=3, position_y=4
            ),
        ]
    )
    result = fw.save_layout(layout_update=body, session=SESSION, current_user=user)
    assert result.message
    assert saved["user_id"] == user.id
    assert saved["nodes"][0] == {
        "vmid": 101,
        "node_type": "vm",
        "position_x": 1.0,
        "position_y": 2.0,
    }
    assert "2 nodes" in audits[0]["details"]


# ─── 連線 ─────────────────────────────────────────────────────────────────────


def test_create_connection_success(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    created: dict[str, Any] = {}
    monkeypatch.setattr(
        fw.firewall_service, "create_connection", lambda **kw: created.update(kw)
    )
    conn = ConnectionCreate(
        source_vmid=None, target_vmid=200, ports=[PortSpec(port=22)]
    )
    result = fw.create_connection(conn=conn, session=SESSION, current_user=_user())
    assert result.message
    # None（網關）那端略過檢查
    assert access == [("fw", 200)]
    assert created["target_vmid"] == 200
    assert audits[0]["vmid"] == 200


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (BadRequestError("bad"), 400),
        (NotFoundError("missing"), 404),
        (ProxmoxError("down"), 502),
    ],
)
def test_create_connection_errors(
    monkeypatch: pytest.MonkeyPatch,
    access: list,
    exc: AppError,
    status: int,
) -> None:
    # 不再在路由裡改寫狀態碼：AppError 原樣往上拋，由全域 handler 依
    # status_code 回應（NotFoundError 是 404、ProxmoxError 是 502）。
    monkeypatch.setattr(fw.firewall_service, "create_connection", _raiser(exc))
    conn = ConnectionCreate(source_vmid=100, target_vmid=200, ports=[])
    with pytest.raises(type(exc)) as info:
        fw.create_connection(conn=conn, session=SESSION, current_user=_user())
    assert info.value.status_code == status
    assert access == [("fw", 100), ("fw", 200)]


def test_delete_connection_success(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    deleted: dict[str, Any] = {}
    monkeypatch.setattr(
        fw.firewall_service, "delete_connection", lambda **kw: deleted.update(kw)
    )
    conn = ConnectionDelete(source_vmid=100, target_vmid=None)
    result = fw.delete_connection(conn=conn, session=SESSION, current_user=_user())
    assert result.message
    # None（網關）那端略過檢查，只檢查有指定的來源端
    assert access == [("fw", 100)]
    assert deleted["source_vmid"] == 100
    assert audits[0]["vmid"] == 100


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (BadRequestError("bad"), 400),
        (NotFoundError("missing"), 404),
        (ProxmoxError("down"), 502),
    ],
)
def test_delete_connection_errors(
    monkeypatch: pytest.MonkeyPatch,
    access: list,
    exc: AppError,
    status: int,
) -> None:
    monkeypatch.setattr(fw.firewall_service, "delete_connection", _raiser(exc))
    conn = ConnectionDelete(source_vmid=100, target_vmid=200)
    with pytest.raises(type(exc)) as info:
        fw.delete_connection(conn=conn, session=SESSION, current_user=_user())
    assert info.value.status_code == status
    assert access == [("fw", 100), ("fw", 200)]


# ─── 單一 VM 規則 ─────────────────────────────────────────────────────────────


def test_create_rule_success(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    captured: list[Any] = []
    monkeypatch.setattr(
        fw.firewall_service,
        "create_rule",
        lambda node, vmid, vtype, rule: captured.append(rule),
    )
    rule = FirewallRuleCreate(type="in", action="ACCEPT", dport="22")
    result = fw.create_rule(
        vmid=100,
        rule=rule,
        session=SESSION,
        current_user=_user(),
        resource_info=RESOURCE,
    )
    assert result.message
    assert "source" not in captured[0]
    assert captured[0]["dport"] == "22"
    # 防火牆寫入一律走防火牆專用檢查（快速練習機會被擋），不只是一般管理權
    assert access == [("fw", 100)]


def test_create_rule_proxmox_error(
    monkeypatch: pytest.MonkeyPatch, access: list
) -> None:
    monkeypatch.setattr(fw.firewall_service, "create_rule", _raiser(ProxmoxError("x")))
    with pytest.raises(ProxmoxError) as info:
        fw.create_rule(
            vmid=100,
            rule=FirewallRuleCreate(type="in", action="DROP"),
            session=SESSION,
            current_user=_user(),
            resource_info=RESOURCE,
        )
    assert info.value.status_code == 502


def _rules(monkeypatch: pytest.MonkeyPatch, rules: list[dict[str, Any]]) -> None:
    # 路由改／刪與清單都用嚴格讀取，寬鬆版（讀不到回 []）不再被路由呼叫。
    monkeypatch.setattr(
        fw.firewall_service,
        "list_vm_firewall_rules_strict",
        lambda node, vmid, vtype: rules,
    )


def _fake_delete_picked(
    monkeypatch: pytest.MonkeyPatch,
    rules: list[dict[str, Any]],
    deleted: list[int],
) -> None:
    """模擬 delete_picked_rules：用路由給的 pick 從目前規則表挑一條刪。"""

    def _delete(_node: Any, _vmid: Any, _rtype: Any, pick: Any) -> int:
        target = pick(list(rules))
        if target is None:
            return 0
        deleted.append(target["pos"])
        return 1

    monkeypatch.setattr(fw.firewall_service, "delete_picked_rules", _delete)


def test_update_rule_proxmox_error(
    monkeypatch: pytest.MonkeyPatch, access: list
) -> None:
    _rules(monkeypatch, [{"pos": 1}])
    monkeypatch.setattr(fw.firewall_service, "update_rule", _raiser(ProxmoxError("x")))
    with pytest.raises(ProxmoxError) as info:
        fw.update_rule(
            vmid=100,
            pos=1,
            rule=FirewallRuleUpdate(),
            session=SESSION,
            current_user=_user(),
            resource_info=RESOURCE,
        )
    assert info.value.status_code == 502
    assert access == [("fw", 100)]


def test_update_rule_explicit_null_clears_field_instead_of_ignoring_it(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    # 明確送 source=null 是要清掉來源限制：要轉成 PVE 的清除標記送下去，
    # 不能像以前一樣濾掉所有 None 後回「已更新」但 PVE 上沒變。
    _rules(
        monkeypatch,
        [
            {
                "pos": 1,
                "type": "in",
                "action": "ACCEPT",
                "source": "10.0.0.5",
                "dport": "22",
                "enable": 1,
            }
        ],
    )
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        fw.firewall_service,
        "update_custom_rule",
        lambda _node, _vmid, _rtype, _existing, changes, user=None: captured.append(
            changes
        ),
    )
    fw.update_rule(
        vmid=100,
        pos=1,
        rule=FirewallRuleUpdate(source=None),
        session=SESSION,
        current_user=_user(),
        resource_info=RESOURCE,
    )
    assert access == [("fw", 100)]
    assert captured == [{"source": ""}]


def test_update_rule_unset_fields_are_not_cleared(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    # 沒傳的欄位要原封不動：只改 enable 時不能把 source／dport 一起清掉。
    _rules(
        monkeypatch,
        [
            {
                "pos": 1,
                "type": "in",
                "action": "ACCEPT",
                "source": "10.0.0.5",
                "dport": "22",
                "enable": 1,
            }
        ],
    )
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        fw.firewall_service,
        "update_custom_rule",
        lambda _node, _vmid, _rtype, _existing, changes, user=None: captured.append(
            changes
        ),
    )
    fw.update_rule(
        vmid=100,
        pos=1,
        rule=FirewallRuleUpdate(enable=0),
        session=SESSION,
        current_user=_user(),
        resource_info=RESOURCE,
    )
    assert access == [("fw", 100)]
    assert captured == [{"enable": 0}]


def test_update_rule_null_action_and_enable_are_ignored_not_cleared(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    # 整個物件連 null 一起送是常見寫法：action／enable 沒有「清除」的意義，
    # 為 null 時要略過，不能轉成空字串送給 PVE（會被參數格式拒絕）；
    # source 為 null 仍是要清除，送 {"source": ""}。
    _rules(
        monkeypatch,
        [
            {
                "pos": 1,
                "type": "in",
                "action": "ACCEPT",
                "source": "10.0.0.5",
                "dport": "22",
                "enable": 1,
            }
        ],
    )
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        fw.firewall_service,
        "update_custom_rule",
        lambda _node, _vmid, _rtype, _existing, changes, user=None: captured.append(
            changes
        ),
    )
    fw.update_rule(
        vmid=100,
        pos=1,
        rule=FirewallRuleUpdate(action=None, enable=None, source=None),
        session=SESSION,
        current_user=_user(),
        resource_info=RESOURCE,
    )
    assert access == [("fw", 100)]
    assert captured == [{"source": ""}]


def test_update_rule_only_null_action_and_enable_sends_no_changes(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    # 只有 action／enable 為 null 時不該送任何空字串欄位下去。
    _rules(monkeypatch, [{"pos": 1, "action": "ACCEPT", "enable": 1}])
    captured: list[dict[str, Any]] = []
    monkeypatch.setattr(
        fw.firewall_service,
        "update_custom_rule",
        lambda _node, _vmid, _rtype, _existing, changes, user=None: captured.append(
            changes
        ),
    )
    fw.update_rule(
        vmid=100,
        pos=1,
        rule=FirewallRuleUpdate(action=None, enable=None),
        session=SESSION,
        current_user=_user(),
        resource_info=RESOURCE,
    )
    assert captured == [{}]


def test_delete_rule_proxmox_error(
    monkeypatch: pytest.MonkeyPatch, access: list
) -> None:
    _rules(monkeypatch, [{"pos": 2}])
    monkeypatch.setattr(
        fw.firewall_service, "delete_picked_rules", _raiser(ProxmoxError("x"))
    )
    with pytest.raises(ProxmoxError) as info:
        fw.delete_rule(
            vmid=100,
            pos=2,
            session=SESSION,
            current_user=_user(),
            resource_info=RESOURCE,
        )
    assert info.value.status_code == 502
    assert access == [("fw", 100)]


def test_get_rule_at_and_list_rules_raise_instead_of_empty_on_pve_failure(
    monkeypatch: pytest.MonkeyPatch, access: list
) -> None:
    # PVE 讀不到時不能回空清單／404：嚴格讀取拋 ProxmoxError（502）。
    monkeypatch.setattr(
        fw.firewall_service,
        "list_vm_firewall_rules_strict",
        _raiser(ProxmoxError("node offline")),
    )
    monkeypatch.setattr(
        fw.firewall_service, "get_vm_firewall_rules", lambda *_a: [{"pos": 1}]
    )
    with pytest.raises(ProxmoxError):
        fw._get_rule_at(RESOURCE, 100, 1)
    with pytest.raises(ProxmoxError):
        fw.list_rules(vmid=100, resource_info=RESOURCE)


def test_delete_rule_conflicts_when_seen_rule_was_replaced(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    # 檢查通過後規則表被別人改過：同位置遞補上別條規則（digest 不同），
    # 刪除要回 409 而不是刪到那條。
    seen = [{"pos": 1, "comment": "mine", "digest": "before"}]
    _rules(monkeypatch, seen)

    def _delete(_node: Any, _vmid: Any, _rtype: Any, pick: Any) -> int:
        shifted = [{"pos": 1, "comment": "someone else", "digest": "after"}]
        assert pick(shifted) is None
        return 0

    monkeypatch.setattr(fw.firewall_service, "delete_picked_rules", _delete)
    with pytest.raises(ConflictError) as info:
        fw.delete_rule(
            vmid=100,
            pos=1,
            session=SESSION,
            current_user=_user(),
            resource_info=RESOURCE,
        )
    assert info.value.status_code == 409
    assert access == [("fw", 100)]
    assert audits == []


def test_delete_rule_deletes_seen_rule_by_digest(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    rules = [{"pos": 2, "comment": "mine", "digest": "d1"}]
    _rules(monkeypatch, rules)
    deleted: list[int] = []
    _fake_delete_picked(monkeypatch, rules, deleted)
    result = fw.delete_rule(
        vmid=100,
        pos=2,
        session=SESSION,
        current_user=_user(),
        resource_info=RESOURCE,
    )
    assert result.message
    assert access == [("fw", 100)]
    assert deleted == [2]


def test_delete_rule_without_digest_falls_back_to_content(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    # PVE 回應沒帶 digest 時，pick 改比內容：同位置換成別條規則就刪不到。
    _rules(monkeypatch, [{"pos": 1, "comment": "mine"}])

    def _delete(_node: Any, _vmid: Any, _rtype: Any, pick: Any) -> int:
        assert pick([{"pos": 1, "comment": "other rule"}]) is None
        assert pick([{"pos": 1, "comment": "mine"}]) is not None
        return 0

    monkeypatch.setattr(fw.firewall_service, "delete_picked_rules", _delete)
    with pytest.raises(ConflictError):
        fw.delete_rule(
            vmid=100,
            pos=1,
            session=SESSION,
            current_user=_user(),
            resource_info=RESOURCE,
        )
    assert access == [("fw", 100)]


def test_get_options_defaults_only_when_pve_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        fw.firewall_service, "_read_firewall_options", lambda *_a: {}
    )
    opts = fw.get_options(vmid=100, resource_info=RESOURCE)
    assert (opts.enable, opts.policy_in, opts.policy_out) == (False, "DROP", "ACCEPT")


def test_get_options_raises_when_pve_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_a: Any) -> dict[str, Any]:
        raise RuntimeError("node offline")

    monkeypatch.setattr(fw.firewall_service, "_read_firewall_options", _boom)
    with pytest.raises(ProxmoxError) as info:
        fw.get_options(vmid=100, resource_info=RESOURCE)
    assert info.value.status_code == 502


def test_get_options_failure_does_not_leak_underlying_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_a: Any) -> dict[str, Any]:
        raise RuntimeError("HTTPSConnectionPool(host='192.168.10.11', port=8006)")

    monkeypatch.setattr(fw.firewall_service, "_read_firewall_options", _boom)
    with pytest.raises(ProxmoxError) as info:
        fw.get_options(vmid=100, resource_info=RESOURCE)
    assert "192.168.10.11" not in info.value.message
    assert "HTTPSConnectionPool" not in info.value.message


def test_managed_rule_classification_distinguishes_malformed_reserved_comments() -> None:
    assert fw._is_managed_rule({"comment": "SkyLab:1->2:22/tcp"})
    assert fw._is_managed_rule({"comment": "SkyLab:gateway:full-access"})
    assert fw._is_managed_rule({"comment": "SkyLab:platform:ssh"})
    assert fw._is_managed_rule({"comment": "SkyLab:block-extra:1234abcd"})
    assert not fw._is_managed_rule({"comment": "SkyLab:block-extra:not-a-hash"})
    assert not fw._is_managed_rule({"comment": "SkyLab:class-net:malformed"})
    assert not fw._is_managed_rule({"comment": "SkyLab:not-a-known-shape"})
    assert not fw._is_managed_rule({"comment": "SkyLab:1->2:22/TCP"})
    # Reserved-prefix recovery is deliberately limited to position zero.
    assert not fw._is_managed_rule({"comment": "  SkyLab:not-a-known-shape"})


def test_admin_can_recover_malformed_reserved_rule_with_audit(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    _rules(monkeypatch, [{"pos": 1, "comment": "SkyLab:not-a-known-shape"}])
    updated: list[tuple[int, dict[str, Any]]] = []
    monkeypatch.setattr(
        fw.firewall_service,
        "update_rule",
        lambda _node, _vmid, _rtype, pos, rule: updated.append((pos, rule)),
    )

    result = fw.update_rule(
        vmid=100,
        pos=1,
        rule=FirewallRuleUpdate(comment="legacy note"),
        session=SESSION,
        current_user=_admin(),
        resource_info=RESOURCE,
    )

    assert result.message
    assert access == [("fw", 100)]
    assert updated == [(1, {"comment": "legacy note"})]
    assert audits[0]["action"] == fw.AuditAction.firewall_rule_update
    assert "malformed" in audits[0]["details"].lower()


@pytest.mark.parametrize(
    "comment",
    [
        "SkyLab:not-a-known-shape",
        "SkyLab:1->2:22/TCP",
        "SkyLab:block-extra:not-a-hash",
    ],
)
def test_admin_can_delete_malformed_reserved_rule_with_audit(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list, comment: str
) -> None:
    rules = [{"pos": 1, "comment": comment}]
    _rules(monkeypatch, rules)
    deleted: list[int] = []
    _fake_delete_picked(monkeypatch, rules, deleted)

    result = fw.delete_rule(
        vmid=100,
        pos=1,
        session=SESSION,
        current_user=_admin(),
        resource_info=RESOURCE,
    )

    assert result.message
    assert access == [("fw", 100)]
    assert deleted == [1]
    assert audits[0]["action"] == fw.AuditAction.firewall_rule_delete
    assert "malformed" in audits[0]["details"].lower()


def test_non_admin_cannot_recover_malformed_reserved_rule(
    monkeypatch: pytest.MonkeyPatch, access: list
) -> None:
    rules = [{"pos": 1, "comment": "SkyLab:not-a-known-shape"}]
    _rules(monkeypatch, rules)
    deleted: list[int] = []
    _fake_delete_picked(monkeypatch, rules, deleted)

    with pytest.raises(PermissionDeniedError):
        fw.delete_rule(
            vmid=100,
            pos=1,
            session=SESSION,
            current_user=_user(),
            resource_info=RESOURCE,
        )
    assert access == [("fw", 100)]
    assert deleted == []


def test_non_admin_cannot_recover_malformed_reserved_rule_on_update(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    # 跟刪除一樣：保留前綴但格式損壞的規則只有管理員能修復，
    # 一般使用者要改它時服務不能被呼叫。
    _rules(monkeypatch, [{"pos": 1, "comment": "SkyLab:not-a-known-shape"}])
    updated: list[tuple[int, dict[str, Any]]] = []
    monkeypatch.setattr(
        fw.firewall_service,
        "update_custom_rule",
        lambda _node, _vmid, _rtype, _existing, changes, user=None: updated.append(
            (1, changes)
        ),
    )

    with pytest.raises(PermissionDeniedError):
        fw.update_rule(
            vmid=100,
            pos=1,
            rule=FirewallRuleUpdate(comment="legacy note"),
            session=SESSION,
            current_user=_user(),
            resource_info=RESOURCE,
        )
    assert access == [("fw", 100)]
    assert updated == []
    assert audits == []


# ─── 迷你拓撲與對外服務 ────────────────────────────────────────────────────────


def test_get_vm_topology(monkeypatch: pytest.MonkeyPatch) -> None:
    USER = _user()
    monkeypatch.setattr(
        fw.firewall_service,
        "get_vm_topology",
        lambda vmid, session, user=None: {"vmid": vmid, "user": user},
    )
    # 目前使用者要傳進去：每台機器的 can_manage 是依這個人算的
    assert fw.get_vm_topology(
        vmid=7, session=SESSION, current_user=USER, _resource_info=RESOURCE
    ) == {"vmid": 7, "user": USER}
    monkeypatch.setattr(
        fw.firewall_service, "get_vm_topology", _raiser(ProxmoxError("x"))
    )
    with pytest.raises(ProxmoxError) as info:
        fw.get_vm_topology(
            vmid=7, session=SESSION, current_user=USER, _resource_info=RESOURCE
        )
    assert info.value.status_code == 502


def test_list_published_services(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        fw.firewall_service, "list_vm_published_services", lambda vmid, session: []
    )
    assert (
        fw.list_published_services(vmid=7, session=SESSION, _resource_info=RESOURCE)
        == []
    )
    monkeypatch.setattr(
        fw.firewall_service, "list_vm_published_services", _raiser(ProxmoxError("x"))
    )
    with pytest.raises(ProxmoxError) as info:
        fw.list_published_services(vmid=7, session=SESSION, _resource_info=RESOURCE)
    assert info.value.status_code == 502


def _publish_body() -> PublishedServiceCreate:
    return PublishedServiceCreate(port=80, mode="firewall_only")


def test_publish_service_success(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    monkeypatch.setattr(
        fw.firewall_service,
        "publish_vm_service",
        lambda vmid, body, session: {"port": body.port},
    )
    result = fw.publish_service(
        vmid=7,
        body=_publish_body(),
        session=SESSION,
        current_user=_user(),
        _resource_info=RESOURCE,
    )
    assert result == {"port": 80}
    assert access == [("fw", 7)]
    assert "80/tcp" in audits[0]["details"]


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (BadRequestError("bad"), 400),
        (NotFoundError("missing"), 404),
        (ProxmoxError("down"), 502),
    ],
)
def test_publish_service_errors(
    monkeypatch: pytest.MonkeyPatch,
    audits: list,
    access: list,
    exc: AppError,
    status: int,
) -> None:
    monkeypatch.setattr(fw.firewall_service, "publish_vm_service", _raiser(exc))
    with pytest.raises(type(exc)) as info:
        fw.publish_service(
            vmid=7,
            body=_publish_body(),
            session=SESSION,
            current_user=_user(),
            _resource_info=RESOURCE,
        )
    assert info.value.status_code == status
    assert access == [("fw", 7)]
    assert audits == []


def _replace_body() -> PublishedServiceUpdate:
    return PublishedServiceUpdate(
        current=PublishedServiceRef(port=80),
        replacement=PublishedServiceCreate(
            port=8080, mode="port_forward", external_port=30080
        ),
    )


def test_replace_published_service_success(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    monkeypatch.setattr(
        fw.firewall_service,
        "replace_vm_service",
        lambda vmid, current, replacement, session: {"port": replacement.port},
    )
    result = fw.replace_published_service(
        vmid=7,
        body=_replace_body(),
        session=SESSION,
        current_user=_user(),
        _resource_info=RESOURCE,
    )
    assert result == {"port": 8080}
    assert access == [("fw", 7)]
    assert "external_port=30080" in audits[0]["details"]


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (NotFoundError("missing"), 404),
        (BadRequestError("bad"), 400),
        (ProxmoxError("down"), 502),
    ],
)
def test_replace_published_service_errors(
    monkeypatch: pytest.MonkeyPatch,
    access: list,
    exc: Exception,
    status: int,
) -> None:
    monkeypatch.setattr(fw.firewall_service, "replace_vm_service", _raiser(exc))
    with pytest.raises(HTTPException) as info:
        fw.replace_published_service(
            vmid=7,
            body=_replace_body(),
            session=SESSION,
            current_user=_user(),
            _resource_info=RESOURCE,
        )
    assert info.value.status_code == status
    assert access == [("fw", 7)]


def test_replace_published_service_hides_proxmox_detail(
    monkeypatch: pytest.MonkeyPatch, access: list
) -> None:
    """Proxmox 錯誤的底層訊息可能含節點名稱與內部 IP，不可原樣回給使用者。"""
    monkeypatch.setattr(
        fw.firewall_service,
        "replace_vm_service",
        _raiser(ProxmoxError("TCP connection failed for pve1 (192.168.10.11)")),
    )
    with pytest.raises(HTTPException) as info:
        fw.replace_published_service(
            vmid=7,
            body=_replace_body(),
            session=SESSION,
            current_user=_user(),
            _resource_info=RESOURCE,
        )
    assert info.value.status_code == 502
    assert access == [("fw", 7)]
    assert "192.168.10.11" not in info.value.detail
    assert "pve1" not in info.value.detail


def test_set_service_indexing_hides_proxmox_detail(
    monkeypatch: pytest.MonkeyPatch, access: list
) -> None:
    monkeypatch.setattr(
        fw.reverse_proxy_service,
        "set_rule_indexing",
        _raiser(ProxmoxError("connection refused 10.0.0.9:8006")),
    )
    with pytest.raises(HTTPException) as info:
        fw.set_service_indexing(
            vmid=7,
            body=PublishedServiceIndexingUpdate(port=80, allow_indexing=True),
            session=SESSION,
            current_user=_user(),
            _resource_info=RESOURCE,
        )
    assert info.value.status_code == 502
    assert "10.0.0.9" not in info.value.detail


def test_list_rules_preserves_macro_iface_and_sport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用 macro 的規則沒有 proto／dport，macro 與 iface 丟掉畫面就只剩「全部放行」。"""
    monkeypatch.setattr(
        fw.firewall_service,
        "list_vm_firewall_rules_strict",
        lambda *_a: [
            {
                "pos": 0,
                "type": "in",
                "action": "ACCEPT",
                "macro": "SSH",
                "iface": "vmbr0",
                "sport": "1024-65535",
            }
        ],
    )
    rules = fw.list_rules(vmid=100, resource_info=RESOURCE)
    assert rules[0].macro == "SSH"
    assert rules[0].iface == "vmbr0"
    assert rules[0].sport == "1024-65535"


def test_unpublish_service_success(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    removed: list[Any] = []
    monkeypatch.setattr(
        fw.firewall_service,
        "unpublish_vm_service",
        lambda vmid, body, session: removed.append(body.port),
    )
    result = fw.unpublish_service(
        vmid=7,
        body=PublishedServiceRef(port=443),
        session=SESSION,
        current_user=_user(),
        _resource_info=RESOURCE,
    )
    assert result.message
    assert access == [("fw", 7)]
    assert removed == [443]
    assert "443/tcp" in audits[0]["details"]


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (BadRequestError("bad"), 400),
        (NotFoundError("missing"), 404),
        (ProxmoxError("down"), 502),
    ],
)
def test_unpublish_service_errors(
    monkeypatch: pytest.MonkeyPatch,
    access: list,
    exc: AppError,
    status: int,
) -> None:
    monkeypatch.setattr(fw.firewall_service, "unpublish_vm_service", _raiser(exc))
    with pytest.raises(type(exc)) as info:
        fw.unpublish_service(
            vmid=7,
            body=PublishedServiceRef(port=443),
            session=SESSION,
            current_user=_user(),
            _resource_info=RESOURCE,
        )
    assert info.value.status_code == status
    assert access == [("fw", 7)]


def test_set_service_indexing_success(
    monkeypatch: pytest.MonkeyPatch, audits: list, access: list
) -> None:
    calls: list[tuple] = []
    monkeypatch.setattr(
        fw.reverse_proxy_service,
        "set_rule_indexing",
        lambda session, vmid, port, allow: calls.append((vmid, port, allow)),
    )
    result = fw.set_service_indexing(
        vmid=7,
        body=PublishedServiceIndexingUpdate(port=80, allow_indexing=True),
        session=SESSION,
        current_user=_user(),
        _resource_info=RESOURCE,
    )
    assert result.message
    assert calls == [(7, 80, True)]
    # 跟發布、撤下一樣要走防火牆專用檢查（課堂機對學生唯讀、快速練習機一律擋）
    assert ("fw", 7) in access
    assert audits[0]["action"] == fw.AuditAction.reverse_proxy_rule_update
    assert "allow_indexing=True" in audits[0]["details"]


@pytest.mark.parametrize(
    ("exc", "status"),
    [
        (NotFoundError("missing"), 404),
        (BadRequestError("bad"), 400),
        (ProxmoxError("down"), 502),
    ],
)
def test_set_service_indexing_errors(
    monkeypatch: pytest.MonkeyPatch,
    audits: list,
    access: list,
    exc: Exception,
    status: int,
) -> None:
    monkeypatch.setattr(fw.reverse_proxy_service, "set_rule_indexing", _raiser(exc))
    with pytest.raises(HTTPException) as info:
        fw.set_service_indexing(
            vmid=7,
            body=PublishedServiceIndexingUpdate(port=80, allow_indexing=True),
            session=SESSION,
            current_user=_user(),
            _resource_info=RESOURCE,
        )
    assert info.value.status_code == status
    assert audits == []


# ─── 授權檢查被拒時服務不能被呼叫 ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "case",
    [
        "delete_connection",
        "update_rule",
        "delete_rule",
        "publish_service",
        "replace_published_service",
        "unpublish_service",
    ],
)
def test_write_endpoints_stop_when_firewall_access_denied(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # 授權檢查一被拿掉，這六個寫入端點就會直接改別人的防火牆：
    # 檢查拋 PermissionDeniedError 時，後面的服務呼叫一個都不該發生。
    attempts: list[int] = []

    def _deny(**kwargs: Any) -> None:
        attempts.append(kwargs["vmid"])
        raise PermissionDeniedError("denied")

    monkeypatch.setattr(fw, "check_firewall_access", _deny)
    service_calls: list[Any] = []

    def _record(*args: Any, **kwargs: Any) -> Any:
        service_calls.append((args, kwargs))
        return None

    if case == "delete_connection":
        monkeypatch.setattr(fw.firewall_service, "delete_connection", _record)
        call = lambda: fw.delete_connection(  # noqa: E731
            conn=ConnectionDelete(source_vmid=100, target_vmid=200),
            session=SESSION,
            current_user=_user(),
        )
    elif case == "update_rule":
        monkeypatch.setattr(fw.firewall_service, "update_custom_rule", _record)
        call = lambda: fw.update_rule(  # noqa: E731
            vmid=100,
            pos=1,
            rule=FirewallRuleUpdate(),
            session=SESSION,
            current_user=_user(),
            resource_info=RESOURCE,
        )
    elif case == "delete_rule":
        monkeypatch.setattr(fw.firewall_service, "delete_picked_rules", _record)
        call = lambda: fw.delete_rule(  # noqa: E731
            vmid=100,
            pos=1,
            session=SESSION,
            current_user=_user(),
            resource_info=RESOURCE,
        )
    elif case == "publish_service":
        monkeypatch.setattr(fw.firewall_service, "publish_vm_service", _record)
        call = lambda: fw.publish_service(  # noqa: E731
            vmid=7,
            body=_publish_body(),
            session=SESSION,
            current_user=_user(),
            _resource_info=RESOURCE,
        )
    elif case == "replace_published_service":
        monkeypatch.setattr(fw.firewall_service, "replace_vm_service", _record)
        call = lambda: fw.replace_published_service(  # noqa: E731
            vmid=7,
            body=_replace_body(),
            session=SESSION,
            current_user=_user(),
            _resource_info=RESOURCE,
        )
    else:
        monkeypatch.setattr(fw.firewall_service, "unpublish_vm_service", _record)
        call = lambda: fw.unpublish_service(  # noqa: E731
            vmid=7,
            body=PublishedServiceRef(port=443),
            session=SESSION,
            current_user=_user(),
            _resource_info=RESOURCE,
        )

    with pytest.raises(PermissionDeniedError):
        call()
    assert attempts
    assert service_calls == []
