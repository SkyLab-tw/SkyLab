"""NAT 規則刪除順序：nginx 同步成功才刪 DB。

反過來做的話，同步失敗就會留下「DB 查不到、Gateway 還在轉發」的孤兒 port，
既撤不掉，那個對外 port 還會被重新配給別人。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import app.repositories.nat_rule as nat_repo
from app.exceptions import ProxmoxError
from app.services.network import nat_service


def _rule(rule_id: str, vmid: int = 150, internal_port: int = 80) -> SimpleNamespace:
    return SimpleNamespace(
        id=rule_id,
        vmid=vmid,
        vm_ip="10.0.0.5",
        external_port=18080,
        internal_port=internal_port,
        protocol="tcp",
    )


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(
        rules=[_rule("a"), _rule("b", internal_port=443)],
        synced=[],
        deleted=[],
        # 同步與刪除共用一個依序記錄的清單，測試才能斷言「先同步、後刪除」，
        # 而不是各自看 synced／deleted 兩個互不相關的清單
        events=[],
        sync_fails=False,
    )

    def fake_sync(session: Any, rules: list | None = None) -> None:
        if state.sync_fails:
            raise ProxmoxError("Gateway VM unreachable")
        state.synced.append(list(rules or []))
        state.events.append(("sync", list(rules or [])))

    def fake_delete(session: Any, rules: list, **_kwargs: Any) -> None:
        state.deleted.extend(rules)
        state.events.append(("delete", list(rules)))
        # 刪除真的要把規則從 DB 清單拿掉，否則後續讀到的清單還是舊的
        doomed_ids = {rule.id for rule in rules}
        state.rules[:] = [rule for rule in state.rules if rule.id not in doomed_ids]

    monkeypatch.setattr(nat_service, "_sync_nginx_stream", fake_sync)
    monkeypatch.setattr(nat_repo, "list_rules", lambda session: state.rules)
    monkeypatch.setattr(nat_repo, "delete_rules", fake_delete)
    return state


def test_remove_rules_for_vmid_syncs_remaining_before_delete(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    doomed = [env.rules[0]]
    kept = env.rules[1]
    monkeypatch.setattr(nat_repo, "list_rules_by_vmid", lambda session, vmid: doomed)

    nat_service.remove_nat_rules_for_vmid(object(), 150)

    # 順序是重點：先把「剩下的規則」同步到 Gateway，同步成功才刪 DB；
    # 只看 synced／deleted 兩個清單的話，把兩步對調也會通過
    assert env.events == [("sync", [kept]), ("delete", doomed)]
    assert env.synced == [[kept]]
    assert env.deleted == doomed
    assert env.rules == [kept]


def test_sync_to_gateway_rebuilds_all_rules_from_db(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Gateway 重灌後 stream.conf 是空的：手動同步要讓 _sync_nginx_stream 自己讀 DB 全部規則，
    # 不能傳入篩過的清單
    calls: list[Any] = []
    monkeypatch.setattr(
        nat_service,
        "_sync_nginx_stream",
        lambda session, rules=None: calls.append(rules),
    )

    nat_service.sync_to_gateway(object())

    assert calls == [None]
    assert env.deleted == []


def test_remove_rules_for_vmid_without_rules_does_nothing(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(nat_repo, "list_rules_by_vmid", lambda session, vmid: [])

    nat_service.remove_nat_rules_for_vmid(object(), 999)

    assert env.synced == []
    assert env.deleted == []
    assert env.events == []


def test_remove_rules_by_internal_port_syncs_remaining_before_delete(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = env.rules[0]
    doomed = [env.rules[1]]
    monkeypatch.setattr(
        nat_repo,
        "list_rules_by_vmid_and_port",
        lambda session, vmid, internal_port, protocol: doomed,
    )

    nat_service.remove_nat_rules_by_internal_port(object(), 150, 443, "tcp")

    assert env.events == [("sync", [kept]), ("delete", doomed)]
    assert env.synced == [[kept]]
    assert env.deleted == doomed
    assert env.rules == [kept]


def test_remove_rules_for_vmid_keeps_rules_when_sync_fails(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    doomed = [env.rules[0]]
    original = list(env.rules)
    monkeypatch.setattr(nat_repo, "list_rules_by_vmid", lambda session, vmid: doomed)
    env.sync_fails = True

    with pytest.raises(ProxmoxError):
        nat_service.remove_nat_rules_for_vmid(object(), 150)

    # 同步失敗就不能刪 DB，否則會留下 Gateway 還在轉發、DB 已查不到的孤兒 port
    assert env.deleted == []
    assert env.events == []
    assert env.rules == original


def test_remove_rules_by_internal_port_keeps_rules_when_sync_fails(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    doomed = [env.rules[1]]
    original = list(env.rules)
    monkeypatch.setattr(
        nat_repo,
        "list_rules_by_vmid_and_port",
        lambda session, vmid, internal_port, protocol: doomed,
    )
    env.sync_fails = True

    with pytest.raises(ProxmoxError):
        nat_service.remove_nat_rules_by_internal_port(object(), 150, 443, "tcp")

    assert env.deleted == []
    assert env.events == []
    assert env.rules == original
