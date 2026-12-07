"""補加學生的兩個新欄位與約束：model 必須和 latejoin01 migration 一致。

補加工作由 ``batch_provision_jobs.late_join_node_id`` 指向它要建的機器節點，
一般工作則是反過來由節點的 ``batch_job_id`` 指過來，所以兩張表互為外鍵；
補加工作指向的節點必須屬於同一個班級（複合外鍵）。
``teaching_class_students.late_join_error`` 是只給後台用的內部訊息。
"""

import uuid
from collections.abc import Iterator
from datetime import date

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateTable
from sqlmodel import Session, SQLModel, create_engine

from app.models import (
    BatchProvisionJob,
    TeachingClass,
    TeachingClassMachineNode,
    TeachingClassStudent,
    User,
)
from app.models.base import get_datetime_utc


@pytest.fixture()
def db() -> Iterator[Session]:
    """整套資料表、開著外鍵檢查的 SQLite（SQLite 預設不檢查外鍵）。"""
    engine = create_engine("sqlite://")

    @sa.event.listens_for(engine, "connect")
    def _enforce_foreign_keys(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def _class(db: Session, owner: User, name: str) -> TeachingClass:
    item = TeachingClass(
        owner_id=owner.id,
        name=name,
        code=f"cls-{uuid.uuid4().hex[:8]}",
        term="115-1",
        start_date=date(2026, 9, 1),
        end_date=date(2026, 12, 31),
    )
    db.add(item)
    db.flush()
    return item


def _node(db: Session, item: TeachingClass) -> TeachingClassMachineNode:
    node = TeachingClassMachineNode(
        class_id=item.id,
        node_key="web",
        source_type="custom",
        name="web",
        role="server",
        resource_type="lxc",
        cpu=1,
        memory_mb=512,
        disk_gb=8,
    )
    db.add(node)
    db.flush()
    return node


def _late_join_job(
    db: Session, item: TeachingClass, node: TeachingClassMachineNode
) -> BatchProvisionJob:
    job = BatchProvisionJob(
        teaching_class_id=item.id,
        resource_type="lxc",
        hostname_prefix="late",
        template_params={},
        created_at=get_datetime_utc(),
        late_join_node_id=node.id,
    )
    db.add(job)
    return job


def _owner(db: Session) -> User:
    owner = User(email="teacher@example.com", hashed_password="x")
    db.add(owner)
    db.flush()
    return owner


def test_new_columns_exist_on_the_models() -> None:
    assert BatchProvisionJob.__table__.c.late_join_node_id.nullable  # type: ignore[attr-defined]
    column = TeachingClassStudent.__table__.c.late_join_error  # type: ignore[attr-defined]
    assert column.nullable and column.type.length == 500
    # 預設是一般工作；名單列預設沒有錯誤訊息
    assert BatchProvisionJob().late_join_node_id is None
    assert TeachingClassStudent().late_join_error is None


def test_model_constraints_match_the_migration() -> None:
    jobs = BatchProvisionJob.__table__  # type: ignore[attr-defined]
    nodes = TeachingClassMachineNode.__table__  # type: ignore[attr-defined]
    fks = {fk.name: fk for fk in jobs.foreign_key_constraints}

    single = fks["fk_batch_provision_jobs_late_join_node"]
    assert (single.column_keys, single.ondelete) == (["late_join_node_id"], "SET NULL")
    assert [e.target_fullname for e in single.elements] == [
        "teaching_class_machine_nodes.id"
    ]

    composite = fks["fk_batch_provision_jobs_late_join_node_same_class"]
    assert composite.column_keys == ["late_join_node_id", "teaching_class_id"]
    assert [e.target_fullname for e in composite.elements] == [
        "teaching_class_machine_nodes.id",
        "teaching_class_machine_nodes.class_id",
    ]
    # 刪節點時靠單欄外鍵設回空值，複合外鍵自己不帶刪除動作
    assert composite.ondelete is None

    assert any(
        isinstance(c, sa.UniqueConstraint)
        and c.name == "uq_teaching_class_machine_nodes_id_class"
        and [col.name for col in c.columns] == ["id", "class_id"]
        for c in nodes.constraints
    )
    assert "ix_batch_provision_jobs_late_join_node_id" in {
        ix.name for ix in jobs.indexes
    }


def test_jobs_and_nodes_tables_can_be_created_together() -> None:
    # 兩張表互相有外鍵；整套 create_all 不可因此排序失敗或漏建
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(engine)
    assert {"batch_provision_jobs", "teaching_class_machine_nodes"} <= set(
        sa.inspect(engine).get_table_names()
    )


def test_postgres_creates_the_cycle_with_alter_table() -> None:
    # 互為外鍵的兩條（單欄與複合）在 PostgreSQL 不能寫在 CREATE TABLE 裡
    ddl = str(
        CreateTable(BatchProvisionJob.__table__).compile(  # type: ignore[attr-defined]
            dialect=postgresql.dialect()
        )
    )
    assert "late_join_node_id" in ddl
    # 兩條外鍵都不在（單欄外鍵的名稱是複合外鍵名稱的字首，一次檢查兩條）
    assert "fk_batch_provision_jobs_late_join_node" not in ddl
    assert "REFERENCES teaching_class_machine_nodes" not in ddl


def test_a_late_join_job_must_point_at_a_node_of_its_own_class(db: Session) -> None:
    owner = _owner(db)
    class_a = _class(db, owner, "A")
    class_b = _class(db, owner, "B")
    node_a = _node(db, class_a)
    node_b = _node(db, class_b)
    db.commit()

    _late_join_job(db, class_a, node_b)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    job = _late_join_job(db, class_a, node_a)
    db.commit()
    db.refresh(job)
    assert job.late_join_node_id == node_a.id


def test_deleting_the_node_clears_the_marker_and_keeps_the_job(db: Session) -> None:
    owner = _owner(db)
    item = _class(db, owner, "A")
    node = _node(db, item)
    job = _late_join_job(db, item, node)
    db.commit()
    job_id = job.id

    db.delete(node)
    db.commit()
    db.expire_all()

    stored = db.get(BatchProvisionJob, job_id)
    assert stored is not None
    assert stored.late_join_node_id is None
