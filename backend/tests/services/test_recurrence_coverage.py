"""app.services.scheduling.recurrence 的預設政策與視窗邊界分支測試。"""

from __future__ import annotations

from app.services.scheduling import recurrence


def test_schedule_policy_defaults_without_config(monkeypatch) -> None:
    monkeypatch.setattr(
        recurrence.proxmox_config_repo, "get_proxmox_config", lambda _session: None
    )
    policy = recurrence.get_schedule_policy(session=None)  # type: ignore[arg-type]
    assert policy == recurrence._DEFAULT_POLICY
