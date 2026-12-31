"""Install the course-environment schema without changing Alembic history.

This is intentionally separate from Alembic.  It supports deployments whose
database points at a migration revision that is not present in this checkout.
All operations are additive/idempotent and the alembic_version row is untouched.

The ``course_environment_audiences`` table and the
``course_environments.audience`` column were dropped by
``dbw01_drop_audience_misc_cleanup`` and are not recreated here.  Existing
tables are brought up to the current models by adding every metadata column
that is missing, so later additions (recycle-bin markers, ``peer_policy``,
draft data, class governance timestamps, ...) are covered without keeping a
hand-written column list that drifts from the models.
"""

import enum
import importlib
import logging
from typing import Any

import sqlalchemy as sa
from sqlalchemy import inspect, text
from sqlmodel import SQLModel

from app.core.db import engine

# 副作用匯入：載入 app.models 以註冊所有 SQLModel table（不直接使用模組物件）
importlib.import_module("app.models")

NEW_TABLE_NAMES = [
    "course_environments",
    "course_environment_files",
    "course_environment_versions",
    "course_environment_nodes",
    "course_environment_publications",
    "course_environment_edges",
    "class_capacity_reservations",
    "quick_practice_sessions",
    "quick_practice_session_machines",
]
# Tables that predate the course-environment schema but gained columns from it.
EXISTING_TABLE_NAMES = [
    "vm_templates",
    "teaching_classes",
    "teaching_class_machine_nodes",
    "ip_allocation",
]
MANAGED_TABLE_NAMES = NEW_TABLE_NAMES + EXISTING_TABLE_NAMES
logger = logging.getLogger(__name__)


def _column_names(table: str) -> set[str]:
    return {row["name"] for row in inspect(engine).get_columns(table)}


def _has_table(table: str) -> bool:
    return inspect(engine).has_table(table)


def _literal_sql(value: Any) -> str:
    return str(
        sa.literal(value).compile(
            dialect=engine.dialect, compile_kwargs={"literal_binds": True}
        )
    )


def _type_sql(column: sa.Column[Any]) -> str:
    if isinstance(column.type, sa.Enum):
        # The native enum type only exists when the column was created by a
        # migration; a missing enum column is restored as a plain string
        # column wide enough for every member value.
        enum_class = getattr(column.type, "enum_class", None)
        if enum_class is not None:
            width = max(
                len(str(member.value)) if isinstance(member, enum.Enum) else len(str(member))
                for member in enum_class
            )
        else:
            width = 255
        return f"VARCHAR({max(width, 1)})"
    return str(column.type.compile(dialect=engine.dialect))


def _default_sql(column: sa.Column[Any]) -> str | None:
    if column.server_default is not None:
        arg = column.server_default.arg
        if isinstance(arg, str):
            return _literal_sql(arg)
        return str(arg.compile(dialect=engine.dialect))
    if column.default is not None:
        arg = column.default.arg
        if callable(arg):
            # default_factory=dict / get_datetime_utc: pick a server-side
            # placeholder that keeps a NOT NULL column insertable on
            # populated legacy tables.
            if isinstance(column.type, sa.JSON):
                return _literal_sql({})
            if isinstance(column.type, sa.DateTime):
                return "CURRENT_TIMESTAMP"
            return None
        if isinstance(arg, enum.Enum):
            arg = arg.value
        return _literal_sql(arg)
    return None


def _column_definition(column: sa.Column[Any]) -> str:
    parts = [f'"{column.name}"', _type_sql(column)]
    default_sql = _default_sql(column)
    if default_sql is not None:
        parts.append(f"DEFAULT {default_sql}")
    if not column.nullable:
        parts.append("NOT NULL")
    for foreign_key in column.foreign_keys:
        referenced = foreign_key.column
        part = (
            f'REFERENCES "{referenced.table.name}"("{referenced.name}")'
        )
        if foreign_key.ondelete:
            part += f" ON DELETE {foreign_key.ondelete}"
        parts.append(part)
    return " ".join(parts)


def _add_missing_column(table: str, column: sa.Column[Any]) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(f'ALTER TABLE "{table}" ADD COLUMN {_column_definition(column)}')
        )


def _sync_missing_columns(table: str) -> None:
    if not _has_table(table):
        return
    existing = _column_names(table)
    for column in SQLModel.metadata.tables[table].columns:
        if column.name not in existing:
            _add_missing_column(table, column)


def _create_missing_indexes() -> None:
    for table_name in MANAGED_TABLE_NAMES:
        if not _has_table(table_name):
            continue
        existing = {index["name"] for index in inspect(engine).get_indexes(table_name)}
        for index in SQLModel.metadata.tables[table_name].indexes:
            if index.name and index.name not in existing:
                index.create(engine, checkfirst=True)


def _drop_not_null(table: str, name: str) -> None:
    # ALTER COLUMN ... DROP NOT NULL is PostgreSQL-only syntax.
    if engine.dialect.name != "postgresql":
        return
    if not _has_table(table) or name not in _column_names(table):
        return
    with engine.begin() as connection:
        connection.execute(
            text(f'ALTER TABLE "{table}" ALTER COLUMN {name} DROP NOT NULL')
        )


def apply() -> None:
    managed_tables = [
        SQLModel.metadata.tables[name] for name in MANAGED_TABLE_NAMES
    ]
    SQLModel.metadata.create_all(engine, tables=managed_tables, checkfirst=True)
    for table_name in MANAGED_TABLE_NAMES:
        _sync_missing_columns(table_name)
    # The environment code was removed; legacy databases keep the column but
    # must not block inserts that no longer provide a value.
    _drop_not_null("course_environments", "code")
    _drop_not_null("course_environment_nodes", "source_template_id")
    _drop_not_null("teaching_class_machine_nodes", "source_template_id")
    _create_missing_indexes()

    logger.info("Course environment compatibility schema is ready.")
    logger.info("Alembic history was not changed.")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    apply()
