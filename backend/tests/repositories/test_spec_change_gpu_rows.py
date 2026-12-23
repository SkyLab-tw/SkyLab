"""規格調整申請的顯卡子表（spec_change_request_gpus）與顯卡申請的查詢（記憶體 SQLite）。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine, func, select

from app.models import (
    SpecChangeGpuSide,
    SpecChangeRequest,
    SpecChangeRequestGpu,
    SpecChangeRequestStatus,
    SpecChangeType,
)
from app.repositories import spec_change_request as repo

REASON = "Need a GPU for the deep learning course"
CURRENT = SpecChangeGpuSide.current
REQUESTED = SpecChangeGpuSide.requested


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def _create(session: Session, **fields: Any) -> SpecChangeRequest:
    values: dict[str, Any] = {
        "user_id": uuid.uuid4(),
        "vmid": 150,
        "change_type": SpecChangeType.gpu,
        "reason": REASON,
    }
    values.update(fields)
    return repo.create_spec_change_request(session=session, **values)


def _gpu_request(
    session: Session, *, vmid: int = 150, linked: bool = True, **fields: Any
) -> SpecChangeRequest:
    """直接寫一筆顯卡申請；``linked=False``＝機器已刪（resource_vmid 被 SET NULL）。"""
    values: dict[str, Any] = {
        "vmid": vmid,
        "resource_vmid": vmid if linked else None,
        "user_id": uuid.uuid4(),
        "change_type": SpecChangeType.gpu,
        "reason": REASON,
        "status": SpecChangeRequestStatus.approved,
        "created_at": datetime.now(timezone.utc),
    }
    values.update(fields)
    request = SpecChangeRequest(**values)
    session.add(request)
    session.commit()
    session.refresh(request)
    return request


def _update(session: Session, request: SpecChangeRequest, **fields: Any) -> None:
    for name, value in fields.items():
        setattr(request, name, value)
    session.add(request)
    session.commit()


def _reload(session: Session, request_id: uuid.UUID) -> SpecChangeRequest:
    session.expire_all()
    row = session.get(SpecChangeRequest, request_id)
    assert row is not None
    return row


def _gpu_row_count(session: Session) -> int:
    return session.exec(select(func.count()).select_from(SpecChangeRequestGpu)).one()


def test_create_stores_gpu_rows_in_order(session: Session) -> None:
    request = _create(session, requested_gpus=[("gpu0", "nvidia-1"), ("gpu1", None)])

    reloaded = _reload(session, request.id)
    assert repo.gpu_rows(reloaded, REQUESTED) == [("gpu0", "nvidia-1"), ("gpu1", None)]
    assert repo.gpu_rows(reloaded, CURRENT) == []


def test_gpu_rows_follow_position_not_insert_order(session: Session) -> None:
    request = _create(session)
    # 依 2、0、1 的順序寫進資料庫（每列各自 flush），另一側夾在中間
    for side, position, mapping_id in (
        (REQUESTED, 2, "gpu2"),
        (CURRENT, 0, "old0"),
        (REQUESTED, 0, "gpu0"),
        (REQUESTED, 1, "gpu1"),
    ):
        session.add(
            SpecChangeRequestGpu(
                request_id=request.id,
                side=side.value,
                position=position,
                mapping_id=mapping_id,
            )
        )
        session.flush()
    session.commit()

    reloaded = _reload(session, request.id)
    assert repo.gpu_rows(reloaded, REQUESTED) == [
        ("gpu0", None),
        ("gpu1", None),
        ("gpu2", None),
    ]
    assert repo.gpu_rows(reloaded, CURRENT) == [("old0", None)]


def test_create_direct_approved_request_and_set_target_node(session: Session) -> None:
    reviewer_id = uuid.uuid4()
    direct = _create(
        session,
        target_node="pve-b",
        direct=True,
        status=SpecChangeRequestStatus.approved,
        reviewer_id=reviewer_id,
        current_gpus=[("gpu0", None)],
        requested_gpus=[],
    )
    plain = _create(session, vmid=151, requested_gpus=[("gpu1", None)])

    direct = _reload(session, direct.id)
    assert direct.direct is True
    assert direct.target_node == "pve-b"
    assert direct.status == SpecChangeRequestStatus.approved
    assert direct.reviewer_id == reviewer_id
    assert direct.reviewed_at is not None
    assert repo.gpu_rows(direct, CURRENT) == [("gpu0", None)]
    assert repo.gpu_rows(direct, REQUESTED) == []

    plain = _reload(session, plain.id)
    assert plain.direct is False
    assert plain.target_node is None
    assert plain.status == SpecChangeRequestStatus.pending
    assert plain.reviewed_at is None

    repo.set_spec_change_target_node(
        session=session, request_id=direct.id, target_node=None
    )
    assert _reload(session, direct.id).target_node is None


def test_replace_gpus_only_touches_one_side(session: Session) -> None:
    request = _create(
        session,
        current_gpus=[("gpu0", None)],
        requested_gpus=[("gpu1", "nvidia-2"), ("gpu2", None)],
    )

    # 位置 0 原本就有一列：要先刪掉舊的才能寫新的，否則撞 (request_id, side, position)
    repo.replace_spec_change_gpus(
        session=session, request_id=request.id, side=CURRENT, gpus=[("gpu9", None)]
    )

    reloaded = _reload(session, request.id)
    assert repo.gpu_rows(reloaded, CURRENT) == [("gpu9", None)]
    assert repo.gpu_rows(reloaded, REQUESTED) == [("gpu1", "nvidia-2"), ("gpu2", None)]
    assert _gpu_row_count(session) == 3


def test_deleting_request_cascades_gpu_rows(session: Session) -> None:
    request = _create(
        session, current_gpus=[("gpu0", None)], requested_gpus=[("gpu1", None)]
    )
    assert _gpu_row_count(session) == 2

    session.delete(request)
    session.commit()

    assert _gpu_row_count(session) == 0
    # 資料庫層也要跟著刪（不經 ORM 刪申請單時）
    (foreign_key,) = SpecChangeRequestGpu.__table__.c.request_id.foreign_keys
    assert foreign_key.ondelete == "CASCADE"


def test_applying_request_respects_lock_minutes(session: Session) -> None:
    started = datetime.now(timezone.utc) - timedelta(minutes=20)
    request = _gpu_request(session, vmid=150, apply_started_at=started)

    def applying(lock_minutes: int) -> SpecChangeRequest | None:
        return repo.get_applying_gpu_request_by_vmid(
            session=session, vmid=150, lock_minutes=lambda _target: lock_minutes
        )

    found = applying(130)
    assert found is not None and found.id == request.id
    assert applying(10) is None

    _update(session, request, apply_error="x")
    assert applying(130) is None

    _update(session, request, apply_error=None, applied_at=datetime.now(timezone.utc))
    assert applying(130) is None

    _update(session, request, applied_at=None, change_type=SpecChangeType.cpu)
    assert applying(130) is None


def test_applying_request_lock_minutes_follow_each_request(session: Session) -> None:
    """鎖定期依每張申請自己的 target_node 算：不搬移的短、要搬移的長。"""
    started = datetime.now(timezone.utc) - timedelta(minutes=31)
    staying = _gpu_request(session, vmid=150, apply_started_at=started)
    seen: list[str | None] = []

    def lock_minutes(target_node: str | None) -> int:
        seen.append(target_node)
        return 130 if target_node else 30

    def applying() -> SpecChangeRequest | None:
        return repo.get_applying_gpu_request_by_vmid(
            session=session, vmid=150, lock_minutes=lock_minutes
        )

    assert applying() is None
    assert seen == [None]

    _update(session, staying, target_node="pve-b")
    found = applying()
    assert found is not None and found.id == staying.id


def test_applying_request_ignores_requests_of_deleted_machine(session: Session) -> None:
    """VMID 被新機器拿去：舊機器的申請（resource_vmid 已是 NULL）不算新機器的。"""
    started = datetime.now(timezone.utc) - timedelta(minutes=5)
    old = _gpu_request(session, vmid=150, linked=False, apply_started_at=started)

    assert (
        repo.get_applying_gpu_request_by_vmid(
            session=session, vmid=150, lock_minutes=lambda _target: 130
        )
        is None
    )

    _update(session, old, resource_vmid=150)
    found = repo.get_applying_gpu_request_by_vmid(
        session=session, vmid=150, lock_minutes=lambda _target: 130
    )
    assert found is not None and found.id == old.id


def test_latest_applied_ignores_requests_of_deleted_machine(session: Session) -> None:
    now = datetime.now(timezone.utc)
    older = _gpu_request(session, vmid=150, applied_at=now - timedelta(hours=2))
    newer = _gpu_request(session, vmid=150, applied_at=now - timedelta(hours=1))

    def latest() -> SpecChangeRequest | None:
        return repo.get_latest_applied_gpu_request(session=session, vmid=150)

    found = latest()
    assert found is not None and found.id == newer.id

    _update(session, newer, resource_vmid=None)
    found = latest()
    assert found is not None and found.id == older.id

    _update(session, older, resource_vmid=None)
    assert latest() is None


def test_approved_unapplied_excludes_pending_applied_and_given_id(
    session: Session,
) -> None:
    wanted = _gpu_request(session, vmid=150)
    excluded = _gpu_request(session, vmid=151)
    _gpu_request(session, vmid=152, status=SpecChangeRequestStatus.pending)
    _gpu_request(session, vmid=153, applied_at=datetime.now(timezone.utc))
    _gpu_request(session, vmid=154, linked=False)  # 機器已刪
    _gpu_request(
        session,
        vmid=155,
        change_type=SpecChangeType.cpu,
        current_cpu=2,
        requested_cpu=4,
    )

    rows = repo.get_approved_unapplied_gpu_requests(
        session=session, exclude_request_id=excluded.id
    )
    assert [row.id for row in rows] == [wanted.id]

    rows = repo.get_approved_unapplied_gpu_requests(session=session)
    assert {row.id for row in rows} == {wanted.id, excluded.id}
