"""對外網址是否讓搜尋引擎收錄：預設不收錄，擁有者可逐條打開。

旗標存在 reverse_proxy_rule.allow_indexing，一路經 PortSpec／PublishedService 帶到 Gateway：
不允許時 nginx 回應帶 X-Robots-Tag: noindex。切換只改旗標並重建 nginx，網址與 DNS 不動。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.exceptions import NotFoundError
from app.repositories import nat_rule as nat_repo
from app.repositories import reverse_proxy as rp_repo
from app.schemas.firewall import (
    PortSpec,
    PublishedServiceCreate,
    TopologyEdge,
)
from app.services.network import firewall_service as fw
from app.services.network import reverse_proxy_service

# ─── schema ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "extra",
    [{"mode": "port_forward", "external_port": 30080}, {"mode": "firewall_only"}],
)
def test_indexing_only_applies_to_domain_services(extra: dict[str, Any]) -> None:
    """沒有網址就沒有網頁可收錄：其他模式一律清成 False。"""
    create = PublishedServiceCreate(port=80, allow_indexing=True, **extra)
    assert create.allow_indexing is False
    assert create.to_port_spec().allow_indexing is False


# ─── 從 DB 帶回拓撲與服務清單 ────────────────────────────────────────────────


def test_enrich_edges_reads_indexing_from_the_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        rp_repo,
        "list_rules_by_vmids",
        lambda _s, _vmids: [
            SimpleNamespace(
                vmid=150,
                internal_port=80,
                domain="web.example.com",
                enable_https=True,
                allow_indexing=True,
            )
        ],
    )
    monkeypatch.setattr(nat_repo, "list_rules_by_vmids", lambda _s, _vmids: [])
    edge = TopologyEdge(
        source_vmid=None,
        target_vmid=150,
        ports=[PortSpec(port=80)],
        direction="one_way",
    )

    fw._enrich_edges_from_db([edge], session=object())  # type: ignore[arg-type]

    assert edge.ports[0].allow_indexing is True


# ─── 切換收錄 ────────────────────────────────────────────────────────────────


class _RuleStore:
    """reverse_proxy repository 的替身：記下每次寫入時的旗標。"""

    def __init__(self, rules: list[Any]) -> None:
        self.rules = rules
        self.writes: list[bool] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rp_repo, "list_rules_by_vmid", lambda _s, _vmid: self.rules)
        monkeypatch.setattr(
            rp_repo,
            "update_rule",
            lambda _s, rule: self.writes.append(rule.allow_indexing) or rule,
        )


def _proxy_rule(**overrides: Any) -> SimpleNamespace:
    fields = {
        "vmid": 150,
        "internal_port": 80,
        "domain": "web.example.com",
        "allow_indexing": False,
    }
    return SimpleNamespace(**{**fields, **overrides})


def test_set_rule_indexing_without_change_skips_the_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _RuleStore([_proxy_rule(allow_indexing=True)])
    store.install(monkeypatch)
    monkeypatch.setattr(
        reverse_proxy_service,
        "_sync_nginx",
        lambda _s: pytest.fail("nothing changed, nginx should not be rebuilt"),
    )

    reverse_proxy_service.set_rule_indexing(object(), 150, 80, True)

    assert store.writes == []


def test_set_rule_indexing_unknown_port_is_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _RuleStore([_proxy_rule(internal_port=22)]).install(monkeypatch)

    with pytest.raises(NotFoundError):
        reverse_proxy_service.set_rule_indexing(object(), 150, 80, True)


def test_set_rule_indexing_updates_all_rules_on_the_same_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """同一個 port 掛了兩個網域時，兩條都要改，不能只改第一筆。"""
    already = _proxy_rule(domain="a.example.edu", allow_indexing=True)
    pending = _proxy_rule(domain="b.example.edu", allow_indexing=False)
    store = _RuleStore([already, pending])
    store.install(monkeypatch)
    synced: list[bool] = []
    monkeypatch.setattr(
        reverse_proxy_service,
        "_sync_nginx",
        lambda _s: synced.append(pending.allow_indexing),
    )

    result = reverse_proxy_service.set_rule_indexing(object(), 150, 80, True)

    assert result is already
    assert (already.allow_indexing, pending.allow_indexing) == (True, True)
    # 已是目標值的那筆不重寫，只有 pending 被寫入
    assert store.writes == [True]
    assert synced == [True]
