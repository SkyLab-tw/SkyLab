"""Regression tests for the ec01/ee01/fdb01 integrity migrations.

These migrations run once against pre-existing databases, so the order
of data cleanup versus constraint creation decides whether an old
deployment can upgrade at all. The tests drive ``upgrade``/``downgrade``
against a recording stand-in for ``alembic.op`` (no database needed) and
assert the cleanup statements land before the constraints they unblock.
"""

from __future__ import annotations

from app.alembic.versions import ec01_normalize_resource_relationships as ec01
from app.alembic.versions import ee01_cleanup_extra_relationships as ee01
from app.alembic.versions import fdb01_resource_integrity_constraints as fdb01


class _RecordingOp:
    """Minimal stand-in for ``alembic.op`` that records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name):
        def _record(*args, **kwargs):
            self.calls.append((name, args, kwargs))

        return _record


def _executed_sql(op: _RecordingOp) -> list[str]:
    return [args[0] for name, args, _kwargs in op.calls if name == "execute"]


def _first_index(op: _RecordingOp, name: str) -> int:
    return next(i for i, call in enumerate(op.calls) if call[0] == name)


def test_ec01_dedupes_every_table_before_adding_unique_constraints(
    monkeypatch,
) -> None:
    fake = _RecordingOp()
    monkeypatch.setattr(ec01, "op", fake)
    ec01.upgrade()

    unique_at = _first_index(fake, "create_unique_constraint")
    preceding_sql = [
        args[0]
        for name, args, _kwargs in fake.calls[:unique_at]
        if name == "execute"
    ]
    joined = "\n".join(preceding_sql)
    # Every table that gains a unique constraint is deduped first, on the
    # same columns the constraint will use.
    for table, key in (
        ("proxmox_nodes", "PARTITION BY name"),
        ("proxmox_storages", "PARTITION BY node_name, storage"),
        ("nat_rule", "PARTITION BY ssh_host, external_port, protocol"),
        ("tunnel_proxies", "PARTITION BY vmid, service"),
        ("batch_provision_tasks", "PARTITION BY job_id, user_id"),
    ):
        assert f"DELETE FROM {table}" in joined, table
        assert key in joined, table
    # ``group`` is quoted and merged into the kept row before deletion.
    assert 'DELETE FROM "group"' in joined
    assert "PARTITION BY owner_id, name" in joined
    assert "INSERT INTO group_member" in joined

    constraints = [
        args for name, args, _kwargs in fake.calls if name == "create_unique_constraint"
    ]
    assert [args[0] for args in constraints] == [
        "uq_proxmox_nodes_name",
        "uq_proxmox_storages_node_storage",
        "uq_nat_rule_host_port_protocol",
        "uq_tunnel_proxies_vmid_service",
        "uq_group_owner_name",
        "uq_batch_tasks_job_user",
    ]


def test_ec01_group_merge_deletes_surplus_members_before_deleting_group(
    monkeypatch,
) -> None:
    fake = _RecordingOp()
    monkeypatch.setattr(ec01, "op", fake)
    ec01.upgrade()

    merge_sql = next(
        sql for sql in _executed_sql(fake) if 'DELETE FROM "group"' in sql
    )
    # Members are copied to the kept group and batch jobs are repointed
    # first; the surplus group's own member rows must then be removed
    # explicitly, because their foreign key is NO ACTION, before the
    # surplus group itself is deleted.
    positions = [
        merge_sql.index(statement)
        for statement in (
            "INSERT INTO group_member",
            "UPDATE batch_provision_jobs",
            "DELETE FROM group_member",
            'DELETE FROM "group"',
        )
    ]
    assert positions == sorted(positions)
    assert len(set(positions)) == len(positions)


def test_ec01_downgrade_drops_tunnel_proxies_unique_constraint(monkeypatch) -> None:
    fake = _RecordingOp()
    monkeypatch.setattr(ec01, "op", fake)
    ec01.downgrade()

    assert (
        "drop_constraint",
        ("uq_tunnel_proxies_vmid_service", "tunnel_proxies"),
        {"type_": "unique"},
    ) in fake.calls


def test_ee01_cleans_orphans_before_adding_foreign_keys(monkeypatch) -> None:
    fake = _RecordingOp()
    monkeypatch.setattr(ee01, "op", fake)
    ee01.upgrade()

    fk_at = _first_index(fake, "create_foreign_key")
    preceding_sql = [
        args[0] for name, args, _kwargs in fake.calls[:fk_at] if name == "execute"
    ]
    joined = "\n".join(preceding_sql)
    # Logs of deleted users keep their history with user_id cleared.
    assert "UPDATE script_deploy_logs" in joined
    assert "SET user_id = NULL" in joined
    assert 'FROM "user"' in joined
    # Storage rows for removed nodes are dropped; sync rebuilds them.
    assert "DELETE FROM proxmox_storages" in joined
    assert "proxmox_nodes" in joined

    foreign_keys = [
        args for name, args, _kwargs in fake.calls if name == "create_foreign_key"
    ]
    assert [args[0] for args in foreign_keys] == [
        "fk_script_deploy_logs_user_id",
        "fk_proxmox_storages_node_name",
    ]


def test_fdb01_downgrade_leaves_ec01_owned_constraint_to_ec01(monkeypatch) -> None:
    fake = _RecordingOp()
    monkeypatch.setattr(fdb01, "op", fake)
    fdb01.downgrade()

    sql = "\n".join(_executed_sql(fake))
    # ec01's downgrade drops this one without IF EXISTS, so fdb01 must
    # not drop it first.
    assert "uq_tunnel_proxies_vmid_service" not in sql
    # fdb01's own constraints are still dropped.
    assert "uq_tunnel_proxies_visitor_port" in sql
    assert "fk_tunnel_proxies_vmid_resources" in sql
    assert "uq_nat_rule_host_external_port_protocol" in sql
    assert "fk_nat_rule_vmid_resources" in sql
