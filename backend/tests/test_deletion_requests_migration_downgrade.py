"""d4ffdd95ee6e 的 downgrade 必須帶約束名稱，否則 SQLAlchemy 會因
``drop_constraint(None, ...)`` 拋 CompileError，降版第一步就中止。

不需要資料庫：載入 migration 模組後換上假的 ``op``，直接呼叫 ``downgrade()``
並檢查它實際傳出的約束名稱。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "app"
    / "alembic"
    / "versions"
    / "d4ffdd95ee6e_add_deletion_requests_table.py"
)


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


def _load_migration():
    spec = importlib.util.spec_from_file_location("d4ffdd95ee6e", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("d4ffdd95ee6e", module)
    spec.loader.exec_module(module)
    return module


def test_downgrade_drops_foreign_keys_by_name() -> None:
    module = _load_migration()
    fake = _FakeOp()
    module.op = fake  # type: ignore[attr-defined]

    module.downgrade()

    drops = [(name, table) for kind, name, table in fake.events if kind == "drop"]
    assert all(name for name, _table in drops), (
        "downgrade 還在用 drop_constraint(None, ...)：SQLAlchemy 沒名字可發出，"
        f"降版會拋 CompileError；實際 drops={drops}"
    )
    assert drops == [
        ("group_member_group_id_fkey", "group_member"),
        ("group_member_user_id_fkey", "group_member"),
        ("group_owner_id_fkey", "group"),
        ("firewall_layout_user_id_fkey", "firewall_layout"),
    ]


def test_downgrade_drops_each_key_before_recreating_it() -> None:
    module = _load_migration()
    fake = _FakeOp()
    module.op = fake  # type: ignore[attr-defined]

    module.downgrade()

    for name, table in [
        ("group_member_group_id_fkey", "group_member"),
        ("group_member_user_id_fkey", "group_member"),
        ("group_owner_id_fkey", "group"),
        ("firewall_layout_user_id_fkey", "firewall_layout"),
    ]:
        drop_at = fake.events.index(("drop", name, table))
        create_at = fake.events.index(("create", name, table))
        assert drop_at < create_at, f"{name} 還沒刪掉就重建了"
