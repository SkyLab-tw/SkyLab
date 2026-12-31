"""mining repository：未結案狀態只定義一份，未結案 vmid 單次查詢。"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from app.models import MiningIncidentStatus
from app.repositories import mining as mining_repo

NOW = datetime(2026, 7, 4, 12, 0, tzinfo=UTC)


def test_open_statuses_are_detected_and_suspended() -> None:
    assert mining_repo.OPEN_STATUSES == (
        MiningIncidentStatus.detected,
        MiningIncidentStatus.suspended,
    )


def test_list_open_incident_vmids_drops_none_and_dedupes() -> None:
    """未結案清單要對得到現在的資源列：舊事件不算，None 與重複要濾掉。"""

    def _incident(vmid: int | None) -> SimpleNamespace:
        return SimpleNamespace(
            vmid=vmid,
            user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
            detected_at=NOW,
        )

    def _resource(vmid: int) -> SimpleNamespace:
        return SimpleNamespace(
            vmid=vmid,
            user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
            created_at=NOW - timedelta(days=1),
        )

    class _Session:
        def __init__(self) -> None:
            self.statements: list[Any] = []

        def exec(self, stmt: Any) -> Any:
            self.statements.append(stmt)
            sql = str(stmt).lower()
            if "mining_incident" in sql:
                rows: Any = [
                    _incident(101),
                    _incident(None),
                    _incident(205),
                    _incident(101),
                    # 屬於前一台機器（偵測早於現有資源列建立）的舊事件
                    SimpleNamespace(
                        vmid=301,
                        user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
                        detected_at=NOW - timedelta(days=30),
                    ),
                ]
            else:
                rows = [_resource(101), _resource(205), _resource(301)]
            return SimpleNamespace(all=lambda: rows)

    session = _Session()
    assert mining_repo.list_open_incident_vmids(session=session) == {101, 205}
    assert len(session.statements) == 2
    assert " IN " in str(session.statements[0]).upper()
