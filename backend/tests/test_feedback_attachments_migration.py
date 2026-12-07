"""ufb02：回饋附圖的資料表要跟模型對得上，刪回饋時附圖跟著刪。"""

from io import StringIO

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.alembic.versions import ufb02_feedback_attachments as migration
from app.models import UserFeedbackAttachment


def test_migration_follows_the_current_head() -> None:
    assert migration.down_revision == "noexp01_spec_change_no_expiry"
    assert len(migration.revision) <= 32


def test_upgrade_creates_the_columns_the_model_maps(monkeypatch) -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE user_feedback (id CHAR(32) PRIMARY KEY)"
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(connection))
        )
        migration.upgrade()

        inspector = sa.inspect(connection)
        columns = {c["name"]: c for c in inspector.get_columns(migration._TABLE)}
        model_columns = UserFeedbackAttachment.__table__.columns
        assert set(columns) == {c.name for c in model_columns}
        assert all(columns[c.name]["nullable"] == c.nullable for c in model_columns)
        (unique,) = inspector.get_unique_constraints(migration._TABLE)
        assert unique["column_names"] == ["feedback_id", "position"]
        (foreign_key,) = inspector.get_foreign_keys(migration._TABLE)
        assert foreign_key["referred_table"] == "user_feedback"
        assert foreign_key["options"] == {"ondelete": "CASCADE"}

        migration.downgrade()
        assert not sa.inspect(connection).has_table(migration._TABLE)
    engine.dispose()


def test_postgresql_upgrade_stores_images_as_bytea(monkeypatch) -> None:
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    monkeypatch.setattr(migration, "op", Operations(context))
    migration.upgrade()
    sql = output.getvalue()
    assert "CREATE TABLE user_feedback_attachments" in sql
    assert "data BYTEA NOT NULL" in sql
    assert "REFERENCES user_feedback (id) ON DELETE CASCADE" in sql
    assert "uq_user_feedback_attachments_position" in sql
    # 純新增：不動既有的回饋
    assert "ALTER TABLE user_feedback " not in sql and "DROP " not in sql
