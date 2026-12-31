"""GET /resources/my/session-status：一次算完本人所有執行中機器的關機警告。

原本前端每 30 秒對每台執行中機器各打一次 /{vmid}/session-status（每次 find_resource）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.resource import resource_service as svc


def _resource(vmid: int, *, auto_stop_in_min: float | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        vmid=vmid,
        auto_stop_at=(
            datetime.now(UTC) + timedelta(minutes=auto_stop_in_min)
            if auto_stop_in_min is not None
            else None
        ),
        auto_stop_reason="practice_quota" if auto_stop_in_min is not None else None,
        request_id=None,
        expiry_date=None,
        batch_job_id=None,
    )


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    calls: dict[str, int] = {"listing": 0, "policy": 0, "released": 0}

    def install(resources: list[Any], pve: dict[int, dict[str, Any]]) -> dict[str, int]:
        monkeypatch.setattr(
            svc.resource_repo,
            "get_resources_by_user",
            lambda *, session, user_id: resources,
        )

        def listing() -> dict[int, dict[str, Any]]:
            # 排隊等叢集清單時不能還抱著 DB 連線
            assert calls["released"] == 1
            calls["listing"] += 1
            return pve

        def release(_session: Any) -> None:
            calls["released"] += 1

        def policy(*, session: Any) -> SimpleNamespace:
            calls["policy"] += 1
            return SimpleNamespace(
                practice_session_hours=3,
                practice_warning_minutes=10,
                expiry_warning_hours=24,
            )

        monkeypatch.setattr(
            svc,
            "proxmox_service",
            SimpleNamespace(list_all_resources_by_vmid=listing),
        )
        monkeypatch.setattr(svc, "get_schedule_policy", policy)
        monkeypatch.setattr(svc, "end_read_transaction", release)

        def window_request(
            *, session: Any, vmid: int, source_request_id: Any = None
        ) -> None:
            # 沒有核准使用時段：can_extend 只看兩段上限，不因時段被擋
            assert session is not None
            assert isinstance(vmid, int)
            return None

        monkeypatch.setattr(
            svc.vm_request_repo, "get_window_request_for_vmid", window_request
        )
        return calls

    return install


def test_only_running_machines_are_reported_with_one_listing(env) -> None:
    calls = env(
        [_resource(100, auto_stop_in_min=5), _resource(101), _resource(102)],
        {100: {"status": "running"}, 101: {"status": "stopped"}},
    )

    statuses = svc.list_my_session_statuses(session=object(), user_id="u1")  # type: ignore[arg-type]

    assert [s.vmid for s in statuses] == [100]
    assert statuses[0].should_warn is True
    assert statuses[0].warn_reason == "auto_stop"
    # 沒有核准時段、關機時間還沒到兩段上限：仍可延長
    assert statuses[0].can_extend is True
    assert calls == {"listing": 1, "policy": 1, "released": 1}


@pytest.mark.parametrize("auto_stop_in_min", [0.5, -0.5])
def test_auto_stop_warning_never_counts_down_to_zero_minutes(env, auto_stop_in_min: float) -> None:
    """最後一分鐘、或時間已到但排程器（每 60 秒一輪）還沒關機時，曾顯示「約 0 分鐘後自動關機」。"""
    env([_resource(100, auto_stop_in_min=auto_stop_in_min)], {100: {"status": "running"}})

    statuses = svc.list_my_session_statuses(session=object(), user_id="u1")  # type: ignore[arg-type]

    assert statuses[0].warn_reason == "auto_stop"
    assert statuses[0].minutes_until_stop == 1


def test_statuses_carry_name_and_type_from_the_pve_listing(env) -> None:
    # 警告對話框靠名稱辨識機器；清單查詢要把 PVE 條目的 name／type 原樣帶回，
    # 容器不能被寫成 VM，名稱也要還原 Punycode
    env(
        [_resource(100, auto_stop_in_min=5), _resource(101)],
        {
            100: {
                "status": "running",
                "name": "xn--fsq.com",
                "type": "lxc",
            },
            101: {"status": "running", "name": "student-pc-02", "type": "qemu"},
        },
    )

    statuses = svc.list_my_session_statuses(session=object(), user_id="u1")  # type: ignore[arg-type]

    # xn--fsq 是單一中文字元的 Punycode，顯示時要還原成 Unicode（比照資源清單）
    assert statuses[0].name is not None
    assert not statuses[0].name.startswith("xn--")
    assert statuses[0].name.endswith(".com")
    assert statuses[0].resource_type == "lxc"
    assert statuses[1].name == "student-pc-02"
    assert statuses[1].resource_type == "qemu"


def test_statuses_without_pve_name_or_type_report_none(env) -> None:
    env(
        [_resource(100, auto_stop_in_min=5)],
        {100: {"status": "running"}},
    )

    statuses = svc.list_my_session_statuses(session=object(), user_id="u1")  # type: ignore[arg-type]

    assert statuses[0].name is None
    assert statuses[0].resource_type is None


def test_user_without_machines_skips_pve(env) -> None:
    calls = env([], {})

    assert svc.list_my_session_statuses(session=object(), user_id="u1") == []  # type: ignore[arg-type]
    assert calls["listing"] == 0
