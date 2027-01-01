"""Regression test for ``apply_nat_rule`` compensation-on-failure.

The DB rule is committed BEFORE the nginx sync; if sync fails the rule must be
deleted again, otherwise it permanently occupies the external port ("port
already taken") while never actually forwarding traffic.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import app.repositories.nat_rule as nat_repo
from app.services.network import nat_service


def test_apply_nat_rule_turns_port_race_into_bad_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """兩個請求同時配到同一個對外 port：唯一約束擋下的那個要變成 400 並 rollback，
    課程發布（publish_forward）才會換號重試，session 也還能繼續用。"""
    from sqlalchemy.exc import IntegrityError

    from app.exceptions import BadRequestError

    class FakeSession:
        rolled_back = False

        def get(self, *_a: Any, **_k: Any) -> Any:
            return SimpleNamespace(vmid=150)

        def rollback(self) -> None:
            self.rolled_back = True

    def racing_create_rule(session: Any, rule: Any) -> Any:
        raise IntegrityError(
            "INSERT",
            {},
            Exception(
                'duplicate key value violates unique constraint '
                '"uq_nat_rule_host_external_port_protocol"'
            ),
        )

    synced: list[Any] = []
    monkeypatch.setattr(nat_repo, "create_rule", racing_create_rule)
    monkeypatch.setattr(nat_service, "_sync_nginx_stream", synced.append)
    monkeypatch.setattr(
        nat_service, "check_port_available", lambda *a, **k: None
    )
    monkeypatch.setattr(nat_service, "assert_publishable_vm_ip", lambda *a, **k: None)
    session = FakeSession()

    with pytest.raises(BadRequestError):
        nat_service.apply_nat_rule(
            session=session,
            vmid=150,
            vm_ip="10.0.0.5",
            external_port=18080,
            internal_port=80,
            protocol="tcp",
        )

    assert session.rolled_back is True
    assert synced == []
