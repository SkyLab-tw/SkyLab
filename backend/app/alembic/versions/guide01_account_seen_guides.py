"""Persist page guide viewing on the account, independently of guide versions.

Additive and compatible with the old application. Repeated schema preparation
must never reset existing viewing history.
"""

import sqlalchemy as sa
from alembic import op

revision = "guide01_account_seen_guides"
down_revision = "regpolicy01"
branch_labels = None
depends_on = None


def _current_timeout(name: str) -> str | None:
    value = (
        op.get_bind()
        .execute(sa.text(f"SELECT current_setting('{name}', true)"))
        .scalar_one()
    )
    return str(value) if value is not None else None


def _restore_timeout(name: str, value: str | None) -> None:
    # Restore the caller's setting, not DEFAULT: an outer transaction (for
    # example scripts/upgrade_user_guide_schema.py) may have set the same
    # timeouts before invoking this migration and still needs them.
    if not value:
        # DEFAULT is a keyword here, not a string literal.
        op.execute(f"SET LOCAL {name} = DEFAULT")
        return
    op.execute(f"SET LOCAL {name} = '{value.replace(chr(39), chr(39) * 2)}'")


def upgrade() -> None:
    context = op.get_context()
    if not context.as_sql:
        columns = sa.inspect(op.get_bind()).get_columns("user")
        existing = next((c for c in columns if c["name"] == "seen_user_guides"), None)
        if existing is not None:
            if not isinstance(existing["type"], sa.JSON) or existing["nullable"]:
                raise RuntimeError(
                    "seen_user_guides exists with an incompatible schema"
                )
            return

    # SET LOCAL lasts until the surrounding transaction commits.  Without
    # restoring it here, every migration after this one in the same
    # ``upgrade head`` run would inherit the 2s/10s limits.
    previous_timeouts: dict[str, str | None] | None = None
    if context.dialect.name == "postgresql" and not context.as_sql:
        previous_timeouts = {
            "lock_timeout": _current_timeout("lock_timeout"),
            "statement_timeout": _current_timeout("statement_timeout"),
        }
        # Fail promptly instead of queuing a DDL lock that blocks sign-ins.
        op.execute("SET LOCAL lock_timeout = '2s'")
        op.execute("SET LOCAL statement_timeout = '10s'")
    # PostgreSQL 11+ installs a constant default without rewriting every user row.
    # Existing users stay quiet; the next statement gives NEW accounts an empty list.
    op.add_column(
        "user",
        sa.Column(
            "seen_user_guides",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("""'["student-home", "my-requests"]'"""),
        ),
    )
    with op.batch_alter_table("user") as batch:
        batch.alter_column(
            "seen_user_guides",
            existing_type=sa.JSON(),
            existing_nullable=False,
            server_default=sa.text("'[]'"),
        )
    # Restore only after the DDL succeeds. If the DDL fails, the
    # surrounding transaction is aborted and rolling it back already
    # discards the SET LOCAL values, so a restore here would only mask
    # the original error with a follow-on failure.
    if previous_timeouts is not None:
        for name, value in previous_timeouts.items():
            _restore_timeout(name, value)


def downgrade() -> None:
    op.drop_column("user", "seen_user_guides")
