"""env.py must run each migration in its own transaction.

Some migrations use ``autocommit_block``, which commits the surrounding
transaction as soon as it is entered.  Without
``transaction_per_migration``, a failure in a later migration rolls the
version stamp back while leaving the earlier migration's DDL behind, so
re-running the upgrade fails with "already exists".  With it, each
migration's version stamp is committed before the next migration runs,
including migrations whose DDL precedes an ``autocommit_block``.
"""

from __future__ import annotations

import ast
from pathlib import Path

_ENV_PY = Path(__file__).resolve().parents[1] / "app" / "alembic" / "env.py"


def _configure_calls() -> list[ast.Call]:
    tree = ast.parse(_ENV_PY.read_text(encoding="utf-8"))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "configure"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "context"
    ]


def test_env_configures_every_run_with_transaction_per_migration() -> None:
    calls = _configure_calls()
    # offline, caller-supplied connection, and the normal online path
    assert len(calls) == 3
    for call in calls:
        keywords = {keyword.arg: keyword.value for keyword in call.keywords}
        assert "transaction_per_migration" in keywords
        assert isinstance(keywords["transaction_per_migration"], ast.Constant)
        assert keywords["transaction_per_migration"].value is True
