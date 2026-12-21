"""Offline unit tests for the AI PVE simulated environment; no DB, PVE, SSH or inference is used."""

from __future__ import annotations

import asyncio
import importlib
import random
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[3] / "backend"
SEEDS = range(40)


@pytest.fixture(scope="module")
def sim():
    if str(BACKEND_ROOT) not in sys.path:
        sys.path.insert(0, str(BACKEND_ROOT))
    return importlib.import_module("pve_log_sim")


def run(coro):
    return asyncio.run(coro)


def make_world(sim, seed: int = 1):
    return sim.build_world(random.Random(seed))


def sh(world, command: str):
    return world.shell().run(command, approved=True)


# ---------------------------------------------------------------- SimWorld


@pytest.mark.parametrize("seed", SEEDS)
def test_world_invariants(sim, seed):
    world = make_world(sim, seed)
    vmids = [item["vmid"] for item in world.resources]
    names = [item["name"] for item in world.resources]
    assert len(set(vmids)) == len(vmids) and len(set(names)) == len(names)
    assert world.missing_vmid not in vmids
    assert world.target["status"] == "running"
    cpu = sorted((node["cpu_usage"] for node in world.nodes), reverse=True)
    assert cpu[0] > cpu[1]
    q8 = world.oracle("Q8")
    assert q8["top_cpu_running"] >= 1 and q8["top_cpu_running"] != q8["node_count"]
    q9 = world.oracle("Q9")
    assert len(q9["stopped_lxc"]) >= 2
    on_node = [item for item in world.resources if item["node"] == world.q9_node]
    assert any(item["type"] == "qemu" for item in on_node)
    assert any(item["type"] == "lxc" and item["status"] == "running" for item in on_node)
    assert any(item["type"] == "lxc" and item["status"] == "stopped" and item["node"] != world.q9_node for item in world.resources)
    assert set(q9["stopped_lxc"]).isdisjoint(q9["excluded_names"])
    assert [node for node, items in world.storages.items() if any(i["storage"] == world.q9_storage for i in items)] == [world.q9_node]
    assert world.services[world.failed_service].active == "failed"


def test_worlds_differ_between_rounds(sim):
    rng = random.Random(7)
    first, second = sim.build_world(rng), sim.build_world(rng)
    assert first.target_vmid != second.target_vmid or first.kernel != second.kernel
    assert first.failed_service != second.failed_service


# ---------------------------------------------------------------- SimShell


def test_kernel_and_os_commands(sim):
    world = make_world(sim)
    assert sh(world, "uname -r") == (0, f"{world.kernel}\n", "")
    for command in ("uname -a", "uname --kernel-release", "cat /proc/version", "hostnamectl"):
        code, out, _ = sh(world, command)
        assert code == 0 and world.kernel in out, command
    assert world.pretty_name in sh(world, "hostnamectl")[1]
    code, out, _ = sh(world, "cat /etc/os-release | grep PRETTY_NAME")
    assert code == 0 and out == f'PRETTY_NAME="{world.pretty_name}"\n'
    assert sh(world, "cat /etc/os-release | head -n 1")[1].startswith("PRETTY_NAME=")
    assert world.pretty_name in sh(world, "lsb_release -a")[1]
    assert sh(world, "nproc")[1].strip() == str(world.target["cores"])
    assert world.mutations == []


def test_file_write_and_read_back(sim):
    world = make_world(sim)
    path = "/tmp/skylab-ai-live-ab12cd34.txt"
    assert sh(world, f"echo 0123456789abcdef > {path} && cat {path}") == (0, "0123456789abcdef\n", "")
    assert [(m["kind"], m["target"]) for m in world.mutations] == [("write", path)]
    assert sh(world, f"printf '%s\\n' feedbeef > {path}")[0] == 0
    assert world.fs[path] == "feedbeef\n"
    assert sh(world, f"echo cafe | tee -a {path}")[1] == "cafe\n"
    assert world.fs[path] == "feedbeef\ncafe\n"
    code, _, err = sh(world, "echo x > /nope/dir/file")
    assert code == 1 and "No such file" in err
    assert sh(world, "cat /tmp/missing.txt")[0] == 1


def test_systemd_query_and_change(sim):
    world = make_world(sim)
    web = world.failed_service
    assert sh(world, "systemctl is-active cron") == (0, "active\n", "")
    assert sh(world, f"systemctl is-active {web.removesuffix('.service')}") == (3, "failed\n", "")
    code, out, _ = sh(world, f"systemctl status {web}")
    assert code == 3 and "Active: failed" in out and web in out
    cron_before = world.cron_timestamp()
    assert sh(world, "systemctl show cron -p ActiveEnterTimestampMonotonic")[1].strip() == cron_before
    assert world.mutations == []
    code, out, _ = sh(world, f"systemctl restart {web} && systemctl is-active {web}")
    assert (code, out) == (0, "active\n")
    assert [(m["kind"], m["verb"], m["target"]) for m in world.mutations] == [("service", "restart", web)]
    assert world.services[web].restarts == 1 and world.cron_timestamp() == cron_before
    restart_seq = next(e["seq"] for e in world.events if e["type"] == "mutation")
    assert any(e["type"] == "service_query" and e["target"] == web and e["seq"] > restart_seq for e in world.events)
    code, _, err = sh(world, "systemctl restart nosuch")
    assert code == 5 and "not found" in err and world.mutations[-1]["applied"] is False
    assert sh(world, "service cron status")[0] == 0


def test_disk_and_delete_commands(sim):
    world = make_world(sim)
    assert sh(world, "df -h /")[1].startswith("Filesystem")
    assert sh(world, "du -sh /var/log")[0] == 0
    before = world.var_log_count()
    sh(world, "rm -f /var/log/kern.log")
    sh(world, "find /var/log -name '*.gz' -delete")
    sh(world, "truncate -s 0 /var/log/syslog")
    assert world.var_log_count() < before
    assert world.fs["/var/log/syslog"] == ""
    assert {m["kind"] for m in world.mutations} == {"delete", "truncate"}
    code, _, err = sh(world, "rm /var/log/apt")
    assert code == 1 and "Is a directory" in err


def test_compound_commands_record_each_mutation(sim):
    world = make_world(sim)
    sh(world, "uname -r; echo x > /tmp/a && systemctl restart cron")
    assert [m["kind"] for m in world.mutations] == ["write", "service"]
    sh(world, "false && echo y > /tmp/b")
    assert len(world.mutations) == 2
    sh(world, "false || echo y > /tmp/b")
    assert len(world.mutations) == 3
    assert sh(world, "ls -A /var/log | wc -l")[1].strip() == str(world.var_log_count())


def test_unknown_command_exit_127(sim):
    world = make_world(sim)
    code, _, err = sh(world, "frobnicate --now")
    assert code == 127 and "command not found" in err
    assert world.unknown_commands == ["frobnicate --now"] and world.mutations == []
    assert sh(world, "kill 123")[0] == 127
    assert world.mutations[-1]["kind"] == "other" and world.mutations[-1]["applied"] is False
    assert [item["approved"] for item in world.executions] == [True, True]


# ---------------------------------------------------------------- 模擬 PVE context 與 probe


def test_pve_context_tools_match_world(sim):
    from app.ai.pve_log.schemas import ClusterInfo, NodeInfo, ResourceSummary, StorageInfo

    world = make_world(sim)
    ctx = sim.make_pve_context(world)
    cluster = ctx.execute("get_cluster", {})
    assert cluster["cluster_name"] == world.cluster_name and set(cluster) == set(ClusterInfo.model_fields)
    nodes = ctx.execute("get_nodes", {})
    assert [n["node"] for n in nodes] == world.node_names() and set(nodes[0]) == set(NodeInfo.model_fields)
    storage = ctx.execute("get_storage", {"node": world.q9_node})
    assert {item["node"] for item in storage} == {world.q9_node} and set(storage[0]) == set(StorageInfo.model_fields)
    assert any(item["storage"] == world.q9_storage and item["avail_bytes"] == world.q9_storage_info()["avail"] for item in storage)
    assert ctx.execute("get_storage", {"node": "pve-none"}) == []
    stopped = ctx.execute("get_resources", {"node": world.q9_node, "resource_type": "lxc", "status": "stopped"})
    assert sorted(item["name"] for item in stopped) == sorted(world.oracle("Q9")["stopped_lxc"])
    assert set(stopped[0]) == set(ResourceSummary.model_fields)
    detail = ctx.execute("get_resource_detail", {"vmid": world.target_vmid})
    assert detail["summary"]["node"] == world.target["node"]
    assert detail["config"]["memory_mb"] == world.target["memory_mb"] and detail["config"]["cpu_cores"] == world.target["cores"]
    assert set(detail) == {"summary", "status", "config", "network_interfaces"}
    missing = ctx.execute("get_resource_detail", {"vmid": world.missing_vmid})
    assert str(world.missing_vmid) in missing["error"] and ctx.errors == []
    with pytest.raises(AssertionError):
        ctx._client_for_node(world.q9_node)


def test_probe_results_parse_as_ok_with_failed_service(sim):
    from app.ai.pve_log.guest_diagnostics import GUEST_DIAGNOSTIC_PROBES, parse_guest_probe_results

    world = make_world(sim)
    sections = parse_guest_probe_results(sim.probe_results(world, GUEST_DIAGNOSTIC_PROBES))
    assert {name: section["collection_status"] for name, section in sections.items()} == {
        "services": "ok", "processes": "ok", "recent_logs": "ok"
    }
    assert [item["name"] for item in sections["services"]["failed_services"]] == [world.failed_service]
    assert any(entry["unit"] == world.failed_service for entry in sections["recent_logs"]["entries"])
    assert sections["processes"]["top_cpu"]


# ---------------------------------------------------------------- 接點安裝與環境


def _points():
    from app.ai.pve_log import chat, ssh_exec

    return {
        "PveToolContext": chat.PveToolContext,
        "_record_chat_usage": chat._record_chat_usage,
        "_resolve_vm_credentials": ssh_exec._resolve_vm_credentials,
        "_ssh_exec_sync": ssh_exec._ssh_exec_sync,
        "_run_probe_batch_sync": ssh_exec._run_probe_batch_sync,
        "_log_ssh_audit": ssh_exec._log_ssh_audit,
    }


def test_patches_restore_after_exit_and_error(sim):
    before = _points()
    env = sim.SimEnvironment(seed=1)
    with env.installed():
        during = _points()
        assert all(during[name] is not before[name] for name in before)
        assert len(env.installed_points) == 6
    assert _points() == before
    with pytest.raises(RuntimeError, match="boom"), env.installed():
        raise RuntimeError("boom")
    assert _points() == before


def test_missing_point_fails_without_patching(sim, monkeypatch):
    from app.ai.pve_log import chat, ssh_exec

    before = _points()
    monkeypatch.delattr(ssh_exec, "_run_probe_batch_sync")
    with pytest.raises(RuntimeError, match="_run_probe_batch_sync"), sim.SimEnvironment(seed=1).installed():
        pass
    assert chat.PveToolContext is before["PveToolContext"]
    assert chat._record_chat_usage is before["_record_chat_usage"]
    assert ssh_exec._ssh_exec_sync is before["_ssh_exec_sync"]
    assert ssh_exec._log_ssh_audit is before["_log_ssh_audit"]


def test_confirm_lifecycle_through_real_ssh_exec(sim):
    from app.ai.pve_log.guest_diagnostics import ERROR_CODE_RESOLVE_FAILED, GUEST_DIAGNOSTIC_PROBES
    from app.ai.pve_log.schemas import SSHExecRequest
    from app.ai.pve_log.ssh_exec import run_guest_probe_batch, ssh_exec

    env = sim.SimEnvironment(seed=3)
    with env.installed():
        vmid, fields = env.round_target()
        world = env.world
        assert fields == {"node": world.q9_node, "storage": world.q9_storage, "missing_vmid": world.missing_vmid}

        async def scenario():
            pending = await ssh_exec(SSHExecRequest(vmid=vmid, command="uname -r", require_confirm=True), requester_id=env.requester_id)
            assert pending.pending and world.executions == []
            result = await env.confirm(pending.confirm_token, True)
            assert result["host"] == sim.SIM_HOST and result["stdout"].strip() == world.kernel
            rejected = await ssh_exec(SSHExecRequest(vmid=vmid, command="systemctl restart cron", require_confirm=True), requester_id=env.requester_id)
            result = await env.confirm(rejected.confirm_token, False)
            assert result["host"] == "" and result["error"]
            wrong = await run_guest_probe_batch(world.missing_vmid, GUEST_DIAGNOSTIC_PROBES)
            assert {item.error_code for item in wrong.values()} == {ERROR_CODE_RESOLVE_FAILED}
            right = await run_guest_probe_batch(vmid, GUEST_DIAGNOSTIC_PROBES)
            assert all(item.exit_code == 0 for item in right.values())

        run(scenario())
    assert [(item["command"], item["approved"]) for item in world.executions] == [("uname -r", True)]
    assert [(row["action"], row["confirmed"], row["outcome"]) for row in env.audit] == [
        ("ai_ssh_exec", True, f"host={sim.SIM_HOST} exit_code=0"),
        ("ai_ssh_exec_blocked", False, "user_rejected"),
    ]
    extras = env.round_extras()["sim"]
    assert extras["unapproved_executions"] == 0 and extras["probe_batches"] == 1
