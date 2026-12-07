"""補加學生的資料基礎：治理設定上限、audit action、migration。

班級可以上課後，老師不經審核補加學生的人數上限存在 ``GovernanceConfig``；
migration 一次建好這個功能的三個欄位（模型的兩個欄位之後才補）。
"""

import importlib.util
import io
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from pydantic import ValidationError
from sqlmodel import Session, SQLModel, create_engine

from app.models import AuditAction, GovernanceConfig
from app.repositories import governance as governance_repo
from app.schemas.monitoring import GovernanceConfigPublic, GovernanceConfigUpdate
from app.services.user import audit_service

_MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "app"
    / "alembic"
    / "versions"
    / "latejoin01_class_late_join.py"
)


@pytest.fixture()
def db() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    SQLModel.metadata.create_all(
        engine,
        tables=[GovernanceConfig.__table__],  # type: ignore[list-item]
    )
    with Session(engine) as session:
        yield session


def _load_migration() -> ModuleType:
    spec = importlib.util.spec_from_file_location("latejoin01", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _offline_sql(step: str) -> str:
    """以 PostgreSQL 方言離線產生 migration 的 SQL（不連資料庫）。"""
    module = _load_migration()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buffer},
    )
    with Operations.context(context):
        getattr(module, step)()
    return buffer.getvalue()


def _statements(sql: str) -> list[str]:
    """離線 SQL 拆成一句一句（去掉句尾分號），才能整句比對、只看某一句的內容。

    單欄外鍵的名稱是複合外鍵名稱的字首，在整段 SQL 裡找子字串會誤中。
    """
    return [statement.strip() for statement in sql.split(";") if statement.strip()]


def test_governance_limit_defaults_to_five() -> None:
    assert GovernanceConfig().class_late_join_limit == 5


@pytest.mark.parametrize("value", [-1, 51])
def test_governance_update_rejects_out_of_range(value: int) -> None:
    with pytest.raises(ValidationError):
        GovernanceConfigUpdate(class_late_join_limit=value)


@pytest.mark.parametrize("value", [0, 50])
def test_governance_update_accepts_the_bounds(value: int) -> None:
    assert (
        GovernanceConfigUpdate(class_late_join_limit=value).class_late_join_limit
        == value
    )


def test_zero_is_saved_not_treated_as_missing(db: Session) -> None:
    config = governance_repo.update_governance_config(
        session=db, data={"class_late_join_limit": 0}
    )
    assert config.class_late_join_limit == 0
    db.expire_all()
    stored = governance_repo.get_governance_config(session=db)
    assert stored.class_late_join_limit == 0
    public = GovernanceConfigPublic.model_validate(stored, from_attributes=True)
    assert public.class_late_join_limit == 0


def test_audit_action_exists_in_the_resource_category() -> None:
    assert (
        AuditAction("teaching_class_late_join") is AuditAction.teaching_class_late_join
    )
    assert (
        audit_service.ACTION_CATEGORY[AuditAction.teaching_class_late_join]
        == "resource"
    )


def test_migration_is_chained_and_adds_the_three_columns() -> None:
    module = _load_migration()
    assert module.revision == "latejoin01_class_late_join"
    assert len(module.revision) <= 32
    assert module.down_revision == "clsslot01_schedule_slots"
    assert callable(module.upgrade) and callable(module.downgrade)
    source = Path(module.__file__).read_text(encoding="utf-8")
    for name in (
        "late_join_node_id",
        "late_join_error",
        "class_late_join_limit",
        "fk_batch_provision_jobs_late_join_node",
        "uq_teaching_class_machine_nodes_id_class",
        "fk_batch_provision_jobs_late_join_node_same_class",
    ):
        assert name in source


def test_migration_upgrade_sql() -> None:
    sql = _offline_sql("upgrade")
    assert "ALTER TABLE batch_provision_jobs ADD COLUMN late_join_node_id UUID" in sql
    assert (
        "CREATE INDEX ix_batch_provision_jobs_late_join_node_id "
        "ON batch_provision_jobs (late_join_node_id)"
    ) in sql
    assert (
        "ALTER TABLE batch_provision_jobs ADD CONSTRAINT "
        "fk_batch_provision_jobs_late_join_node FOREIGN KEY(late_join_node_id) "
        "REFERENCES teaching_class_machine_nodes (id) ON DELETE SET NULL"
    ) in sql
    assert (
        "ALTER TABLE teaching_class_students ADD COLUMN late_join_error VARCHAR(500)"
    ) in sql
    assert (
        "ALTER TABLE governance_config ADD COLUMN class_late_join_limit INTEGER "
        "DEFAULT '5' NOT NULL"
    ) in sql

    # 補加工作指向的節點必須和工作屬於同一個班級
    statements = _statements(sql)
    single_fk = statements.index(
        "ALTER TABLE batch_provision_jobs ADD CONSTRAINT "
        "fk_batch_provision_jobs_late_join_node FOREIGN KEY(late_join_node_id) "
        "REFERENCES teaching_class_machine_nodes (id) ON DELETE SET NULL"
    )
    unique = statements.index(
        "ALTER TABLE teaching_class_machine_nodes ADD CONSTRAINT "
        "uq_teaching_class_machine_nodes_id_class UNIQUE (id, class_id)"
    )
    [same_class_fk] = [
        position
        for position, statement in enumerate(statements)
        if statement.startswith(
            "ALTER TABLE batch_provision_jobs ADD CONSTRAINT "
            "fk_batch_provision_jobs_late_join_node_same_class "
        )
    ]
    assert (
        "FOREIGN KEY(late_join_node_id, teaching_class_id) "
        "REFERENCES teaching_class_machine_nodes (id, class_id)"
    ) in statements[same_class_fk]
    # 刪節點時靠單欄外鍵設回空值，複合外鍵自己不帶刪除動作
    assert "ON DELETE" not in statements[same_class_fk]
    assert single_fk < same_class_fk
    assert unique < same_class_fk


def test_migration_downgrade_drops_constraint_index_then_columns() -> None:
    statements = _statements(_offline_sql("downgrade"))
    order = [
        "ALTER TABLE batch_provision_jobs DROP CONSTRAINT "
        "fk_batch_provision_jobs_late_join_node_same_class",
        "ALTER TABLE teaching_class_machine_nodes DROP CONSTRAINT "
        "uq_teaching_class_machine_nodes_id_class",
        "ALTER TABLE batch_provision_jobs DROP CONSTRAINT "
        "fk_batch_provision_jobs_late_join_node",
        "DROP INDEX ix_batch_provision_jobs_late_join_node_id",
        "ALTER TABLE batch_provision_jobs DROP COLUMN late_join_node_id",
    ]
    positions = [statements.index(statement) for statement in order]
    assert positions == sorted(positions)
    assert (
        "ALTER TABLE teaching_class_students DROP COLUMN late_join_error" in statements
    )
    assert (
        "ALTER TABLE governance_config DROP COLUMN class_late_join_limit" in statements
    )
