"""Backfill legacy empty lease fences, including existing-column databases.

Revision ID: oplease03_legacy_backfill
Revises: oplease02_pending_tasks
Create Date: 2026-12-22
"""

from __future__ import annotations

import json
import logging

import sqlalchemy as sa
from alembic import op

logger = logging.getLogger("alembic.runtime.migration")

revision = "oplease03_legacy_backfill"
down_revision = "oplease02_pending_tasks"
branch_labels = None
depends_on = None

_TABLE = "resource_operation_leases"
_COLUMN = "pending_tasks"
_MARKER_TABLE = "resource_operation_lease_migration_markers"
_STATE_BACKFILLED = "backfilled"
_STATE_DOWNGRADED = "downgraded"
_LEGACY_PENDING = json.dumps(
    [
        {
            "task_id": "",
            "node": "",
            "unknown": True,
            "active_wait": False,
            "context_active": False,
            "legacy": True,
        }
    ],
    separators=(",", ":"),
    sort_keys=True,
)


def _has_column() -> bool:
    return any(
        column["name"] == _COLUMN
        for column in sa.inspect(op.get_bind()).get_columns(_TABLE)
    )


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def _ensure_marker_table() -> None:
    if not _has_table(_MARKER_TABLE):
        op.create_table(
            _MARKER_TABLE,
            sa.Column("revision", sa.String(length=64), primary_key=True),
            # The payload records the downgrade boundary.  It is nullable so
            # databases created by the previous revision can be upgraded in
            # place; a missing payload is handled conservatively below.
            sa.Column("payload", sa.Text(), nullable=True),
        )
        return
    columns = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns(_MARKER_TABLE)
    }
    if "payload" not in columns:
        op.add_column(
            _MARKER_TABLE,
            sa.Column("payload", sa.Text(), nullable=True),
        )


def _marker(bind):
    return bind.execute(
        sa.text(
            f"SELECT revision, payload FROM {_MARKER_TABLE} "
            "WHERE revision = :revision"
        ),
        {"revision": revision},
    ).first()


def _decode_payload(value: object) -> dict | None:
    if value is None:
        return None
    try:
        payload = json.loads(str(value))
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_marker(
    bind, state: str, snapshot: dict[str, dict] | None = None
) -> None:
    payload: dict[str, object] = {"state": state}
    if snapshot is not None:
        payload["rows"] = snapshot
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    exists = bind.execute(
        sa.text(
            f"SELECT 1 FROM {_MARKER_TABLE} WHERE revision = :revision"
        ),
        {"revision": revision},
    ).first()
    if exists is None:
        bind.execute(
            sa.text(
                f"INSERT INTO {_MARKER_TABLE} (revision, payload) "
                "VALUES (:revision, :payload)"
            ),
            {"revision": revision, "payload": encoded},
        )
    else:
        bind.execute(
            sa.text(
                f"UPDATE {_MARKER_TABLE} SET payload = :payload "
                "WHERE revision = :revision"
            ),
            {"revision": revision, "payload": encoded},
        )


def _backfill_empty_rows(*, vmid: int | None = None) -> None:
    predicate = f"{_COLUMN} = '[]'"
    params: dict[str, object] = {"pending": _LEGACY_PENDING}
    select_params: dict[str, object] = {}
    if vmid is not None:
        predicate += " AND vmid = :vmid"
        params["vmid"] = vmid
        select_params["vmid"] = vmid
    bind = op.get_bind()
    # Record which rows are fenced before rewriting them: a fenced row
    # blocks the VMID until reconciliation settles it, so log the VMIDs
    # (and operations) for the operator to watch while that happens.
    fenced = bind.execute(
        sa.text(f"SELECT vmid, operation FROM {_TABLE} WHERE {predicate}"),
        select_params,
    ).all()
    bind.execute(
        sa.text(f"UPDATE {_TABLE} SET {_COLUMN} = :pending WHERE {predicate}"),
        params,
    )
    if fenced:
        logger.warning(
            "Fenced %s legacy operation lease row(s) as unknown/legacy: %s. "
            "Reconciliation settles these fences once no related PVE task is "
            "running; no manual clearing is needed.",
            len(fenced),
            ", ".join(f"vmid={row[0]} operation={row[1]}" for row in fenced),
        )


def _snapshot_rows(bind) -> dict[str, dict] | None:
    if not _has_column():
        return None
    rows = bind.execute(
        sa.text(
            f"SELECT vmid, operation, owner, expires_at, {_COLUMN} "
            f"FROM {_TABLE}"
        )
    ).all()
    return {
        str(row[0]): {
            "vmid": row[0],
            "operation": row[1],
            "owner": row[2],
            "expires_at": str(row[3]),
            "pending_tasks": row[4],
        }
        for row in rows
    }


def _snapshot_from_payload(payload: dict | None) -> dict[str, dict] | None:
    if payload is None or not isinstance(payload.get("rows"), dict):
        return None
    required = {"vmid", "operation", "owner", "expires_at", "pending_tasks"}
    snapshot: dict[str, dict] = {}
    for key, row in payload["rows"].items():
        if not isinstance(row, dict) or not required.issubset(row):
            return None
        snapshot[str(key)] = row
    return snapshot


def _backfill_after_downgrade(
    bind, snapshot: dict[str, dict] | None
) -> None:
    """Backfill rows exposed by the oplease02 window, not safe idle rows."""
    if snapshot is None:
        # An old marker has no row provenance.  Do not let it suppress the
        # safety backfill; non-empty fences are still left untouched.
        _backfill_empty_rows()
        return

    rows = bind.execute(
        sa.text(
            f"SELECT vmid, operation, owner, expires_at, {_COLUMN} "
            f"FROM {_TABLE}"
        )
    ).all()
    for row in rows:
        if str(row[4]) != "[]":
            continue
        previous = snapshot.get(str(row[0]))
        if previous is None:
            # A row inserted while the older release was active has no safe
            # oplease03 provenance and must be fenced.
            _backfill_empty_rows(vmid=int(row[0]))
            continue
        current = {
            "operation": str(row[1]),
            "owner": str(row[2]),
            "expires_at": str(row[3]),
            "pending_tasks": str(row[4]),
        }
        if any(str(previous.get(key)) != value for key, value in current.items()):
            # This includes a previously fenced row cleared by the older
            # release, or a replaced row reusing the same VMID.
            _backfill_empty_rows(vmid=int(row[0]))


def upgrade() -> None:
    # oplease02 normally creates the column.  Keeping this guard makes the
    # forward migration safe to invoke directly as well, without relying on a
    # database that happens to have the column already.
    added_column = not _has_column()
    if added_column:
        op.add_column(
            _TABLE,
            sa.Column(
                _COLUMN,
                sa.Text(),
                nullable=False,
                server_default=sa.text("'[]'"),
            ),
        )

    _ensure_marker_table()
    bind = op.get_bind()
    marker = _marker(bind)
    payload = _decode_payload(marker[1]) if marker is not None else None
    state = payload.get("state") if payload is not None else None

    if marker is not None and not added_column and state == _STATE_BACKFILLED:
        # A repeated upgrade without an intervening downgrade must not fence
        # rows that were reconciled or created by the fixed release.
        return

    if marker is not None and not added_column and state == _STATE_DOWNGRADED:
        # The downgrade snapshot distinguishes new/changed vulnerable rows
        # from rows that were already idle when oplease02 became active.
        _backfill_after_downgrade(bind, _snapshot_from_payload(payload))
        _write_marker(bind, _STATE_BACKFILLED)
        return

    # Rows still at the vulnerable oplease02 default are indistinguishable
    # from legacy in-flight rows without a creation timestamp.  Fence them
    # all conservatively; non-empty known/unknown fences are never overwritten.
    # This also covers markers written by the previous revision, which had no
    # payload and therefore cannot prove that a downgrade did not occur.
    _backfill_empty_rows()
    _write_marker(bind, _STATE_BACKFILLED)


def downgrade() -> None:
    if not _has_table(_MARKER_TABLE):
        return
    _ensure_marker_table()
    bind = op.get_bind()
    marker = _marker(bind)
    if marker is None:
        # With no marker there is nothing to suppress the next full backfill.
        return
    payload = _decode_payload(marker[1])
    state = payload.get("state") if payload is not None else None
    if state == _STATE_DOWNGRADED:
        # Keep the original boundary if downgrade is invoked repeatedly.
        return
    if state != _STATE_BACKFILLED:
        # Old markers have no trustworthy row snapshot.  Re-upgrade will do a
        # full empty-row backfill rather than retaining a suppressing marker.
        _write_marker(bind, _STATE_DOWNGRADED)
        return

    # Record the fixed-release boundary before older code can create or clear
    # rows.  The lease rows themselves and non-empty fences are not changed.
    _write_marker(bind, _STATE_DOWNGRADED, _snapshot_rows(bind))


__all__ = ["revision", "down_revision", "upgrade", "downgrade"]
