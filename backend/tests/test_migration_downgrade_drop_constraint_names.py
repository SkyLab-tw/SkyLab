"""降版的 ``drop_constraint`` 必須帶約束名稱，否則 SQLAlchemy 會因
``drop_constraint(None, ...)`` 拋 CompileError，降版第一步就中止。

不需要資料庫：載入 migration 模組後，一方面換上假的 ``op`` 檢查實際
傳出的約束名稱與刪／建順序，另一方面用 Alembic 的離線 PostgreSQL
模式真的發出 SQL，確認不會拋錯且 DROP CONSTRAINT 帶著正確名稱。
"""

from __future__ import annotations

import importlib.util
import sys
from io import StringIO
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations

_VERSIONS = Path(__file__).resolve().parents[1] / "app" / "alembic" / "versions"

# (檔名、模組名、降版要刪除的外鍵約束名稱與所屬表格)
_CASES = [
    (
        "1a31ce608336_add_cascade_delete_relationships.py",
        "1a31ce608336",
        [("item_owner_id_fkey", "item")],
    ),
    (
        "883012a55f1e_add_vm_requests_table.py",
        "883012a55f1e",
        [("vm_requests_user_id_fkey", "vm_requests")],
    ),
    (
        "99116213834b_add_batch_job_id_to_resource.py",
        "99116213834b",
        [("resources_batch_job_id_fkey", "resources")],
    ),
]


class _FakeOp:
    """只記錄 downgrade 會呼叫的 op，``f`` 照 alembic 語意原樣回傳名稱。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, object, str]] = []

    def f(self, name: str) -> str:
        return name

    def drop_constraint(self, name, table_name, **_kwargs) -> None:
        self.events.append(("drop", name, table_name))

    def create_foreign_key(self, name, table, *_args, **_kwargs) -> None:
        self.events.append(("create", name, table))

    def __getattr__(self, item: str):
        def _record(*_args, **_kwargs) -> None:
            return None

        return _record


def _load_migration(filename: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, _VERSIONS / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("filename,module_name,expected", _CASES)
def test_downgrade_drops_foreign_keys_by_name(
    filename: str, module_name: str, expected: list[tuple[str, str]]
) -> None:
    module = _load_migration(filename, module_name)
    fake = _FakeOp()
    module.op = fake  # type: ignore[attr-defined]

    module.downgrade()

    drops = [(name, table) for kind, name, table in fake.events if kind == "drop"]
    assert all(name for name, _table in drops), (
        "downgrade 還在用 drop_constraint(None, ...)：SQLAlchemy 沒名字可發出，"
        f"降版會拋 CompileError；實際 drops={drops}"
    )
    assert drops == expected


@pytest.mark.parametrize("filename,module_name,expected", _CASES)
def test_downgrade_drops_each_key_before_recreating_it(
    filename: str, module_name: str, expected: list[tuple[str, str]]
) -> None:
    module = _load_migration(filename, module_name)
    fake = _FakeOp()
    module.op = fake  # type: ignore[attr-defined]

    module.downgrade()

    for name, table in expected:
        if ("create", name, table) not in fake.events:
            # 99116213834b 的降版刪完約束就刪欄位，不重建約束。
            continue
        assert fake.events.index(("drop", name, table)) < fake.events.index(
            ("create", name, table)
        ), f"{name} 還沒刪掉就重建了"


@pytest.mark.parametrize("filename,module_name,expected", _CASES)
def test_downgrade_emits_named_drop_constraint_in_postgresql_offline_mode(
    filename: str, module_name: str, expected: list[tuple[str, str]]
) -> None:
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": output}
    )
    module = _load_migration(filename, module_name)
    module.op = Operations(context)  # type: ignore[attr-defined]

    # 名稱是 None 時這裡會拋 CompileError。
    module.downgrade()

    sql = output.getvalue()
    for name, _table in expected:
        assert f"DROP CONSTRAINT {name}" in sql, f"離線 SQL 沒刪 {name}：{sql}"
