"""envdraft02：舊草稿裡的 ``{student}``／``{class}`` 網址前綴要清成單純的前綴。"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.alembic.versions import envdraft02_draft_hostname_prefix as migration
from app.schemas.course_environment import EnvironmentPublicationIn


@pytest.fixture
def connection(monkeypatch: pytest.MonkeyPatch):
    engine = sa.create_engine("sqlite://")
    with engine.connect() as conn:
        conn.exec_driver_sql(
            "CREATE TABLE course_environment_versions ("
            "id CHAR(32) PRIMARY KEY, draft_data JSON)"
        )
        monkeypatch.setattr(
            migration, "op", Operations(MigrationContext.configure(conn))
        )
        yield conn
    engine.dispose()


def _insert(connection: sa.Connection, draft: Any) -> str:
    version_id = uuid.uuid4().hex
    connection.exec_driver_sql(
        "INSERT INTO course_environment_versions VALUES (?, ?)",
        (version_id, None if draft is None else json.dumps(draft)),
    )
    return version_id


def _draft(connection: sa.Connection, version_id: str) -> Any:
    raw = connection.exec_driver_sql(
        "SELECT draft_data FROM course_environment_versions WHERE id = ?",
        (version_id,),
    ).scalar_one()
    return None if raw is None else json.loads(raw)


def _with_prefix(prefix: Any) -> dict[str, Any]:
    return {
        "configuration": {
            "name": "環境",
            "publications": [
                {
                    "node_key": "web",
                    "port": 80,
                    "zone_id": "z",
                    "hostname_prefix": prefix,
                }
            ],
        },
        "editor": {
            "name": "環境",
            "publications": [{"nodeKey": "web", "hostnamePrefix": prefix}],
        },
        "draft_id": None,
    }


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("{student}-shop", "shop"),
        ("web-{class}-{student}", "web"),
        ("Shop_{Student}.demo", "shop-demo"),
        ("{student}", "app"),
        ("{student}-" + "a" * 39 + "-bc", "a" * 39),
    ],
)
def test_templates_become_publishable_prefixes(
    connection: sa.Connection, template: str, expected: str
) -> None:
    version_id = _insert(connection, _with_prefix(template))

    migration.upgrade()

    draft = _draft(connection, version_id)
    publication = draft["configuration"]["publications"][0]
    assert publication["hostname_prefix"] == expected
    assert draft["editor"]["publications"][0]["hostnamePrefix"] == expected
    # 清完要通過發布時的同一套驗證，值也不會再被改寫
    validated = EnvironmentPublicationIn.model_validate(publication)
    assert validated.hostname_prefix == expected


def test_everything_else_in_a_draft_is_left_alone(connection: sa.Connection) -> None:
    # 沒有占位符的前綴是老師自己打的，就算現在不合法也留給他改
    drafts = [
        _with_prefix("My Shop"),
        _with_prefix(""),
        _with_prefix(None),
        {"configuration": {"publications": "oops"}, "editor": []},
        {"configuration": {"publications": [None, 3, {"port": 80}]}, "editor": {}},
        None,
    ]
    ids = [_insert(connection, draft) for draft in drafts]

    migration.upgrade()

    assert [_draft(connection, version_id) for version_id in ids] == drafts


def test_upgrade_can_run_again(connection: sa.Connection) -> None:
    version_id = _insert(connection, _with_prefix("{student}-shop"))
    migration.upgrade()
    first = _draft(connection, version_id)
    migration.upgrade()
    assert _draft(connection, version_id) == first
