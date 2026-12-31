"""網域可用性：本系統紀錄、Cloudflare 既有紀錄（非本系統建立）都算衝突；查不到 Cloudflare 只警告。"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from app.exceptions import BadRequestError
from app.services.network import reverse_proxy_service as rps


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    state = SimpleNamespace(
        taken=False, records=[], own_rule=None, fail_cloudflare=False, calls=[]
    )

    import app.repositories.reverse_proxy as rp_repo
    import app.services.network.cloudflare_service as cf

    monkeypatch.setattr(
        rp_repo,
        "is_domain_taken",
        lambda session, domain, exclude_rule_id=None: state.taken,
    )
    monkeypatch.setattr(rp_repo, "get_rule", lambda session, rule_id: state.own_rule)
    monkeypatch.setattr(
        rps, "find_zone_for_domain", lambda session, domain: ("zone-1", "app")
    )

    def list_dns_records(**kwargs):
        state.calls.append(kwargs)
        if state.fail_cloudflare:
            raise RuntimeError("cloudflare down")
        return SimpleNamespace(items=state.records)

    monkeypatch.setattr(cf, "list_dns_records", list_dns_records)
    return state


def _record(rid: str, name: str, rtype: str = "A") -> SimpleNamespace:
    return SimpleNamespace(id=rid, name=name, type=rtype)


def test_system_rule_conflict(env: SimpleNamespace) -> None:
    env.taken = True
    result = rps.check_domain_availability(None, "app.example.com")
    assert result.available is False
    assert result.reason == "system"


def test_external_record_conflict(env: SimpleNamespace) -> None:
    env.records = [_record("r1", "app.example.com", "CNAME")]
    result = rps.check_domain_availability(None, "APP.example.com.")
    assert result.domain == "app.example.com"
    assert result.available is False
    assert result.reason == "external"
    with pytest.raises(BadRequestError):
        rps.assert_domain_available(None, "app.example.com")


def test_txt_record_does_not_conflict(env: SimpleNamespace) -> None:
    env.records = [_record("r1", "app.example.com", "TXT")]
    result = rps.check_domain_availability(None, "app.example.com")
    assert result.available is True
    assert result.reason is None


def test_own_record_excluded_on_update(env: SimpleNamespace) -> None:
    own_id = uuid.uuid4()
    env.own_rule = SimpleNamespace(id=own_id, cloudflare_record_id="r1")
    env.records = [_record("r1", "app.example.com", "A")]
    result = rps.check_domain_availability(
        None, "app.example.com", exclude_rule_id=own_id
    )
    assert result.available is True


def test_cloudflare_unreachable_is_unverified(env: SimpleNamespace) -> None:
    env.fail_cloudflare = True
    result = rps.check_domain_availability(None, "app.example.com")
    assert result.available is True
    assert result.reason == "unverified"


def test_multi_level_prefix_is_invalid(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """網址開頭兩段以上：即時檢查就說明原因，建立前也擋下（不會先撤掉舊規則）。"""
    monkeypatch.setattr(
        rps,
        "find_zone_for_domain",
        lambda session, domain: ("zone-1", "a.b.c.d.e.g"),
    )
    result = rps.check_domain_availability(None, "a.b.c.d.e.g.skylab-tw.com")
    assert result.available is False
    assert result.reason == "invalid"
    assert result.message is not None and "網址開頭只能有一段" in result.message
    with pytest.raises(BadRequestError, match="網址開頭只能有一段"):
        rps.assert_domain_available(None, "a.b.c.d.e.g.skylab-tw.com")


def test_zone_lookup_bad_request_is_unverified(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bad_request(session, domain):
        raise BadRequestError("429: rate limited")

    monkeypatch.setattr(rps, "find_zone_for_domain", bad_request)
    result = rps.check_domain_availability(None, "app.example.com")
    assert result.available is True
    assert result.reason == "unverified"


def test_conflict_check_uses_exact_name(env: SimpleNamespace) -> None:
    rps.check_domain_availability(None, "app.example.com")
    assert env.calls[-1]["exact_name"] == "app.example.com"
    assert "search" not in env.calls[-1]


def test_invalid_hostname(env: SimpleNamespace) -> None:
    result = rps.check_domain_availability(None, "bad host!.example.com")
    assert result.available is False
    assert result.reason == "invalid"
