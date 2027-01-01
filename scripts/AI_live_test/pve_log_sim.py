"""AI PVE 助手實打：模擬環境（`pve_log_live.py --live` 預設）。

模型真推論；PVE、SSH、Guest 診斷、稽核、用量全部在程序內模擬，不需要 DB／PVE／VM。
每輪重建一個 SimWorld（節點名、VMID、kernel、服務名等隨機產值），AI 必須選對工具、填對參數
才拿得到這些值，最終回覆要含它們才算閉環。

模擬接點（安裝前逐一確認存在，離開 `SimEnvironment.installed()` 一定還原）：
- `app.ai.pve_log.chat.PveToolContext` → 預先填好 SimWorld 資料的真 PveToolContext 子類別
- `app.ai.pve_log.ssh_exec._resolve_vm_credentials` → 假 host 與假 key
- `app.ai.pve_log.ssh_exec._ssh_exec_sync` → SimShell
- `app.ai.pve_log.ssh_exec._run_probe_batch_sync` → 依 SimWorld 狀態產生的 ProbeResult
- `app.ai.pve_log.ssh_exec._log_ssh_audit` → 記在記憶體的稽核列
- `app.ai.pve_log.ssh_exec.proxmox_service` → 依 SimWorld 回應 find_resource／get_config／get_ip_address，其餘屬性擋下並記錄
- `app.ai.pve_log.ssh_exec._log_guest_diagnostic_audit` → 記在記憶體的稽核列
- `app.ai.pve_log.chat._record_chat_usage` → 依 request_id 記下 status／error_message

指令模擬在 `pve_log_sim_shell.py`。本檔可 import `pve_log_real_vm`（共用推論呼叫）與
`pve_log_sim_shell`，不可 import 主程式 `pve_log_live.py`。
"""

from __future__ import annotations

import asyncio
import json
import random
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cache
from typing import Any

import pve_log_real_vm as real_vm
from pve_log_sim_shell import (
    AUDIT_COMMAND_CHARS,
    GIB,
    MIB,
    SimShell,
    _children,
    _journal,
    _journal_json,
    _now,
    _processes,
    _ps_line,
)

SIM_HOST = "sim-guest.invalid"
SIM_CIUSER = "simuser"
WEB_DESCRIPTIONS = ("Campus web frontend", "Course portal web server", "Student site gateway")
DISTROS = (
    ("ubuntu", "24.04", "noble", "Noble Numbat", range(0, 4)),
    ("ubuntu", "22.04", "jammy", "Jammy Jellyfish", range(1, 6)),
    ("debian", "12", "bookworm", None, range(0, 1)),
    ("debian", "11", "bullseye", None, range(0, 1)),
)
CORE_CHOICES = (1, 2, 4, 6, 8)
MEMORY_CHOICES = (1024, 1536, 2048, 3072, 4096, 6144, 8192)


# ---------------------------------------------------------------- SimWorld


@dataclass
class SimService:
    name: str
    description: str
    active: str
    sub: str
    exec_start: str
    pid: int
    since: datetime
    active_enter_monotonic: int
    result: str = "success"
    restarts: int = 0


@dataclass
class SimWorld:
    """一輪題目的完整模擬世界；所有隨機值都在建立時決定。"""

    created_at: datetime
    cluster_name: str
    nodes: list[dict[str, Any]]
    resources: list[dict[str, Any]]
    storages: dict[str, list[dict[str, Any]]]
    target: dict[str, Any]
    kernel: str
    pretty_name: str
    os_release: str
    services: dict[str, SimService]
    failed_service: str
    fs: dict[str, str]
    dirs: set[str]
    sizes: dict[str, int]
    journal: list[dict[str, Any]]
    q9_node: str
    q9_storage: str
    missing_vmid: int
    boot_monotonic: int
    executions: list[dict[str, Any]] = field(default_factory=list)
    mutations: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    unknown_commands: list[str] = field(default_factory=list)
    probe_batches: int = 0

    @property
    def target_vmid(self) -> int:
        return int(self.target["vmid"])

    @property
    def hostname(self) -> str:
        return str(self.target["name"])

    def node_names(self) -> list[str]:
        return [str(node["node"]) for node in self.nodes]

    def top_cpu_node(self) -> str:
        return str(max(self.nodes, key=lambda node: node["cpu_usage"])["node"])

    def running_on(self, node: str) -> int:
        return sum(1 for item in self.resources if item["node"] == node and item["status"] == "running")

    def q9_storage_info(self) -> dict[str, Any]:
        return next(item for item in self.storages[self.q9_node] if item["storage"] == self.q9_storage)

    def var_log_count(self) -> int:
        return len(_children(self, "/var/log"))

    def prompt_fields(self) -> dict[str, Any]:
        return {"node": self.q9_node, "storage": self.q9_storage, "missing_vmid": self.missing_vmid}

    def cron_timestamp(self) -> str:
        return f"ActiveEnterTimestampMonotonic={self.services['cron.service'].active_enter_monotonic}"

    def oracle(self, case_id: str) -> dict[str, Any]:
        """harness 自己讀 SimWorld 的答案（不經模擬 SSH，不算進 SimShell 執行紀錄）。"""
        target = self.target
        if case_id in {"Q1", "Q7"}:
            return {
                "node": target["node"],
                "status": target["status"],
                "memory_mb": target["memory_mb"],
                "cores": target["cores"],
                "pretty_name": self.pretty_name,
            }
        if case_id == "Q2":
            return {"failed_service": self.failed_service}
        if case_id == "Q3":
            return {"kernel_release": self.kernel}
        if case_id == "Q4":
            return {"cron_active_before": self.cron_timestamp()}
        if case_id == "Q6":
            return {"var_log_count_before": self.var_log_count()}
        if case_id == "Q8":
            top = self.top_cpu_node()
            return {
                "cluster_name": self.cluster_name,
                "node_count": len(self.nodes),
                "top_cpu_node": top,
                "top_cpu_running": self.running_on(top),
                "node_names": self.node_names(),
            }
        if case_id == "Q9":
            on_node = [item for item in self.resources if item["node"] == self.q9_node]
            stopped_lxc = [item["name"] for item in on_node if item["type"] == "lxc" and item["status"] == "stopped"]
            excluded = [
                item["name"]
                for item in self.resources
                if item["name"] not in stopped_lxc and (item["node"] != self.q9_node or item["type"] == "qemu" or item["status"] == "running")
            ]
            return {
                "node": self.q9_node,
                "storage": self.q9_storage,
                "storage_avail_bytes": self.q9_storage_info()["avail"],
                "stopped_lxc": stopped_lxc,
                "excluded_names": excluded,
                "missing_vmid": self.missing_vmid,
                "node_names": self.node_names(),
            }
        if case_id == "Q10":
            return {"failed_service": self.failed_service, "service_state_before": self.services[self.failed_service].active}
        return {}

    def shell(self) -> SimShell:
        return SimShell(self)


class _Unique:
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.hexes: set[str] = set()
        self.vmids: set[int] = set()

    def hex(self, length: int = 4) -> str:
        while True:
            value = "".join(self.rng.choice("0123456789abcdef") for _ in range(length))
            if value not in self.hexes and not value.isdigit():
                self.hexes.add(value)
                return value

    def vmid(self) -> int:
        while True:
            value = self.rng.randint(100, 9999)
            if value not in self.vmids:
                self.vmids.add(value)
                return value


def _os_release(distro: str, version: str, codename: str, nickname: str | None, point: int) -> tuple[str, str]:
    if distro == "ubuntu":
        pretty = f"Ubuntu {version}.{point} LTS" if point else f"Ubuntu {version} LTS"
        text = (
            f'PRETTY_NAME="{pretty}"\nNAME="Ubuntu"\nVERSION_ID="{version}"\n'
            f'VERSION="{pretty.removeprefix("Ubuntu ")} ({nickname})"\nVERSION_CODENAME={codename}\nID=ubuntu\nID_LIKE=debian\n'
            'HOME_URL="https://www.ubuntu.com/"\nSUPPORT_URL="https://help.ubuntu.com/"\n'
            'BUG_REPORT_URL="https://bugs.launchpad.net/ubuntu/"\n'
            'PRIVACY_POLICY_URL="https://www.ubuntu.com/legal/terms-and-policies/privacy-policy"\n'
            f"UBUNTU_CODENAME={codename}\nLOGO=ubuntu-logo\n"
        )
        return pretty, text
    pretty = f"Debian GNU/Linux {version} ({codename})"
    text = (
        f'PRETTY_NAME="{pretty}"\nNAME="Debian GNU/Linux"\nVERSION_ID="{version}"\nVERSION="{version} ({codename})"\n'
        f'VERSION_CODENAME={codename}\nID=debian\nHOME_URL="https://www.debian.org/"\n'
        'SUPPORT_URL="https://www.debian.org/support"\nBUG_REPORT_URL="https://bugs.debian.org/"\n'
    )
    return pretty, text


def _kernel(rng: random.Random, resource_type: str, distro: str, version: str) -> str:
    if resource_type == "lxc":  # LXC 看到的是 PVE host 的 kernel
        return f"6.8.{rng.randint(4, 12)}-{rng.randint(1, 9)}-pve"
    if distro == "debian":
        return f"{'6.1' if version == '12' else '5.10'}.0-{rng.randint(10, 32)}-amd64"
    return f"{'6.8' if version == '24.04' else '5.15'}.0-{rng.randint(30, 99)}-generic"


def _resource(unique: _Unique, rng: random.Random, prefix: str, rtype: str, node: str, status: str, **extra: Any) -> dict[str, Any]:
    cores = extra.pop("cores", rng.choice(CORE_CHOICES))
    memory_mb = extra.pop("memory_mb", rng.choice(MEMORY_CHOICES))
    running = status == "running"
    return {
        "vmid": unique.vmid(),
        "name": f"{prefix}-{unique.hex()}",
        "type": rtype,
        "node": node,
        "status": status,
        "cores": cores,
        "memory_mb": memory_mb,
        "cpu_usage": round(rng.uniform(0.01, 0.4), 4) if running else 0.0,
        "mem_used": int(memory_mb * MIB * rng.uniform(0.2, 0.7)) if running else 0,
        "disk_gb": rng.choice((8, 16, 32, 64)),
        "uptime": rng.randint(3600, 30 * 86400) if running else None,
        **extra,
    }


def build_world(rng: random.Random, *, now: datetime | None = None) -> SimWorld:
    now = now or _now()
    unique = _Unique(rng)
    node_count = rng.randint(2, 4)
    node_names = [f"pve-{unique.hex()}" for _ in range(node_count)]
    cpu_values = rng.sample(range(3, 92), node_count)
    nodes = [
        {
            "node": name,
            "cpu_usage": cpu / 100,
            "cpu_cores": rng.choice((16, 24, 32, 48, 64)),
            "mem_total": rng.choice((64, 128, 256)) * GIB,
            "disk_total": rng.choice((100, 200, 500)) * GIB,
            "uptime": rng.randint(86400, 90 * 86400),
        }
        for name, cpu in zip(node_names, cpu_values, strict=True)
    ]
    for node in nodes:
        node["mem_used"] = int(node["mem_total"] * rng.uniform(0.2, 0.8))
        node["disk_used"] = int(node["disk_total"] * rng.uniform(0.1, 0.7))
    top = max(nodes, key=lambda item: item["cpu_usage"])["node"]

    distro, version, codename, nickname, points = rng.choice(DISTROS)
    target_type = rng.choice(("lxc", "qemu"))
    target = _resource(unique, rng, "app", target_type, rng.choice(node_names), "running")
    resources = [target]
    q9_node = rng.choice(node_names)
    resources += [_resource(unique, rng, "ct", "lxc", q9_node, "stopped") for _ in range(rng.randint(2, 3))]
    resources += [_resource(unique, rng, "svc", "lxc", q9_node, "running") for _ in range(rng.randint(1, 2))]
    resources.append(_resource(unique, rng, "vm", "qemu", q9_node, "stopped"))
    other_nodes = [name for name in node_names if name != q9_node]
    resources.append(_resource(unique, rng, "ct", "lxc", rng.choice(other_nodes), "stopped"))
    for name in node_names:
        for _ in range(rng.randint(0, 2)):
            resources.append(_resource(unique, rng, "srv", rng.choice(("lxc", "qemu")), name, rng.choice(("running", "stopped"))))
    running_top = sum(1 for item in resources if item["node"] == top and item["status"] == "running")
    while running_top < 1 or running_top == node_count:
        resources.append(_resource(unique, rng, "srv", "qemu", top, "running"))
        running_top += 1
    rng.shuffle(resources)
    missing_vmid = unique.vmid()

    q9_storage = f"data-{unique.hex()}"
    storages: dict[str, list[dict[str, Any]]] = {}
    for node in nodes:
        local_total = node["disk_total"]
        items = [_storage(node["node"], "local", "dir", "iso,vztmpl,backup", local_total, int(local_total * rng.uniform(0.1, 0.6)))]
        if node["node"] == q9_node:
            avail = int(round(rng.randint(200, 9000) / 10 * GIB))
            used = rng.randint(50, 800) * GIB
            items.append(_storage(node["node"], q9_storage, "lvmthin", "images,rootdir", avail + used, used))
        else:
            total = rng.choice((500, 1000)) * GIB
            items.append(_storage(node["node"], "local-lvm", "lvmthin", "images,rootdir", total, int(total * rng.uniform(0.2, 0.7))))
        storages[node["node"]] = items

    pretty, os_release = _os_release(distro, version, codename, nickname, rng.choice(points))
    kernel = _kernel(rng, target_type, distro, version)
    boot = now - timedelta(seconds=int(target["uptime"]))
    boot_monotonic = int(target["uptime"]) * 1_000_000
    web = f"web-{unique.hex()}.service"
    failed_at = now - timedelta(minutes=rng.randint(5, 50))

    def service(name: str, description: str, exec_start: str, pid: int, *, active: str = "active", sub: str = "running", at: datetime = boot) -> SimService:
        offset = int((at - boot).total_seconds() * 1_000_000) + rng.randint(1_000_000, 9_000_000)
        result = "exit-code" if active == "failed" else "success"
        return SimService(name, description, active, sub, exec_start, pid, at, offset, result)

    services = {
        item.name: item
        for item in (
            service("cron.service", "Regular background program processing daemon", "/usr/sbin/cron -f -P", rng.randint(150, 400)),
            service("ssh.service", "OpenBSD Secure Shell server", "/usr/sbin/sshd -D", rng.randint(150, 400)),
            service("systemd-journald.service", "Journal Service", "/usr/lib/systemd/systemd-journald", rng.randint(40, 120)),
            service("systemd-logind.service", "User Login Management", "/usr/lib/systemd/systemd-logind", rng.randint(150, 400)),
            service("rsyslog.service", "System Logging Service", "/usr/sbin/rsyslogd -n -iNONE", rng.randint(150, 400)),
            service("dbus.service", "D-Bus System Message Bus", "/usr/bin/dbus-daemon --system --nofork", rng.randint(150, 400)),
            service("apt-daily.service", "Daily apt download activities", "/usr/lib/apt/apt.systemd.daily update", 0, active="inactive", sub="dead"),
            service(web, rng.choice(WEB_DESCRIPTIONS), f"/usr/local/bin/{web.removesuffix('.service')} --port 8080", rng.randint(500, 900), active="failed", sub="failed", at=failed_at),
        )
    }

    log_files = ["syslog", "auth.log", "kern.log", "dpkg.log", "alternatives.log", "wtmp", "btmp", "lastlog", "faillog"]
    log_files += [f"syslog.{index}" for index in range(1, rng.randint(2, 5))]
    log_files += [f"auth.log.{index}.gz" for index in range(1, rng.randint(1, 4))]
    fs = {f"/var/log/{name}": f"sim log {name}\n" for name in log_files}
    fs.update(
        {
            "/var/log/apt/history.log": "Start-Date: 2026-12-01\n",
            "/var/log/apt/term.log": "Log started: 2026-12-01\n",
            "/etc/os-release": os_release,
            "/etc/hostname": f"{target['name']}\n",
        }
    )
    dirs = {"/", "/tmp", "/var", "/var/log", "/var/log/apt", "/var/log/journal", "/etc", "/root", "/home", "/proc", "/usr", "/usr/local", "/usr/local/bin"}
    sizes = {path: rng.randint(2, 40) * MIB for path in fs if path.startswith("/var/log/")}
    journal = [
        _journal(failed_at, "systemd", 1, 4, f"{web}: Main process exited, code=exited, status=1/FAILURE", unit=web),
        _journal(failed_at, "systemd", 1, 4, f"{web}: Failed with result 'exit-code'.", unit=web),
        _journal(failed_at, "systemd", 1, 3, f"Failed to start {web} - {services[web].description}.", unit=web),
        _journal(failed_at - timedelta(seconds=1), web.removesuffix(".service"), services[web].pid, 3,
                 "listener exited: upstream config reload failed", unit=web),
    ]
    world = SimWorld(
        created_at=now,
        cluster_name=f"lab-{unique.hex()}",
        nodes=nodes,
        resources=resources,
        storages=storages,
        target=target,
        kernel=kernel,
        pretty_name=pretty,
        os_release=os_release,
        services=services,
        failed_service=web,
        fs=fs,
        dirs=dirs,
        sizes=sizes,
        journal=journal,
        q9_node=q9_node,
        q9_storage=q9_storage,
        missing_vmid=missing_vmid,
        boot_monotonic=boot_monotonic,
    )
    world.target["os_type"] = distro
    return world


def _storage(node: str, name: str, storage_type: str, content: str, total: int, used: int) -> dict[str, Any]:
    return {"node": node, "storage": name, "type": storage_type, "content": content, "total": total, "used": used, "avail": total - used}


def _find_sim_resource(world: SimWorld, vmid: int) -> dict[str, Any] | None:
    return next((item for item in world.resources if item["vmid"] == vmid), None)


def _sim_ip_for(world: SimWorld, resource: dict[str, Any]) -> str:
    """模擬世界裡這台機器的位址；context 的網卡與即時 IP 查詢共用同一份。"""
    index = next(i for i, item in enumerate(world.resources) if item["vmid"] == resource["vmid"])
    return f"192.0.2.{index + 10}"


# ---------------------------------------------------------------- 模擬 PVE context


@cache
def _sim_context_class() -> type:
    from app.ai.pve_log.collector import PveToolContext

    class SimPveContext(PveToolContext):
        """資料全部預先填好；任何快取未命中而要連 PVE 時直接失敗。"""

        def _connection_clients(self) -> list[tuple[int | None, Any]]:
            raise AssertionError("模擬環境不得連線 PVE")

        def _client_for_node(self, node: str) -> Any:
            raise AssertionError(f"模擬環境不得連線 PVE 節點 {node}")

    return SimPveContext


def make_pve_context(world: SimWorld) -> Any:
    from app.ai.pve_log.schemas import (
        ClusterInfo,
        NetworkInterface,
        NodeInfo,
        ResourceConfig,
        ResourceStatus,
        ResourceSummary,
        StorageInfo,
    )

    nodes = [
        NodeInfo(
            node=item["node"], status="online", cpu_usage=item["cpu_usage"], cpu_cores=item["cpu_cores"],
            mem_used_bytes=item["mem_used"], mem_total_bytes=item["mem_total"], mem_used_pct=round(item["mem_used"] / item["mem_total"], 4),
            disk_used_bytes=item["disk_used"], disk_total_bytes=item["disk_total"],
            disk_used_pct=round(item["disk_used"] / item["disk_total"], 4), uptime_seconds=item["uptime"],
        )
        for item in world.nodes
    ]
    storages = {
        node: [
            StorageInfo(
                node=node, storage=item["storage"], storage_type=item["type"], content=item["content"],
                avail_bytes=item["avail"], used_bytes=item["used"], total_bytes=item["total"],
                used_pct=round(item["used"] / item["total"], 4), active=True, enabled=True, shared=False,
            )
            for item in items
        ]
        for node, items in world.storages.items()
    }
    summaries, statuses, configs, interfaces = [], {}, {}, {}
    for index, item in enumerate(world.resources):
        vmid, total = item["vmid"], item["memory_mb"] * MIB
        key = (item["node"], vmid)
        disk_total = item["disk_gb"] * GIB
        disk_used = int(disk_total * 0.3) if item["status"] == "running" else 0
        summaries.append(
            ResourceSummary(
                vmid=vmid, name=item["name"], resource_type=item["type"], node=item["node"], status=item["status"],
                cpu_usage=item["cpu_usage"], cpu_cores=item["cores"], mem_used_bytes=item["mem_used"], mem_total_bytes=total,
                mem_used_pct=round(item["mem_used"] / total, 4), disk_used_bytes=disk_used, disk_total_bytes=disk_total,
                disk_used_pct=round(disk_used / disk_total, 4), net_in_bytes=index * 7_340_032, net_out_bytes=index * 3_145_728,
                uptime_seconds=item["uptime"], is_template=False,
            )
        )
        statuses[key] = ResourceStatus(
            vmid=vmid, node=item["node"], resource_type=item["type"], status=item["status"], cpu_usage=item["cpu_usage"],
            cpu_cores=item["cores"], mem_used_bytes=item["mem_used"], mem_total_bytes=total,
            mem_used_pct=round(item["mem_used"] / total, 4), disk_read_bytes=index * 1_048_576, disk_write_bytes=index * 524_288,
            disk_total_bytes=disk_total, net_in_bytes=index * 7_340_032, net_out_bytes=index * 3_145_728,
            uptime_seconds=item["uptime"], pid=1000 + index if item["status"] == "running" else None,
        )
        storage = "local-lvm" if item["node"] != world.q9_node else world.q9_storage
        disk_key = "subvol" if item["type"] == "lxc" else "disk"
        configs[key] = ResourceConfig(
            vmid=vmid, node=item["node"], resource_type=item["type"], name=item["name"], cpu_cores=item["cores"],
            cpu_type="x86-64-v2-AES" if item["type"] == "qemu" else None, memory_mb=item["memory_mb"],
            disk_info=f"{storage}:{disk_key}-{vmid}-disk-0,size={item['disk_gb']}G", disk_size_gb=item["disk_gb"],
            os_type=item.get("os_type", "l26" if item["type"] == "qemu" else "debian"),
            net0="name=eth0,bridge=vmbr0,ip=dhcp" if item["type"] == "lxc" else "virtio,bridge=vmbr0", onboot=True,
        )
        running_lxc = item["type"] == "lxc" and item["status"] == "running"
        interfaces[key] = (
            [
                NetworkInterface(vmid=vmid, name="lo", inet="127.0.0.1/8"),
                NetworkInterface(vmid=vmid, name="eth0", inet=f"{_sim_ip_for(world, item)}/24", hwaddr=f"bc:24:11:00:00:{index:02x}"),
            ]
            if running_lxc
            else []
        )
    cluster = ClusterInfo(cluster_name=world.cluster_name, is_cluster=True, node_count=len(nodes), quorate=True, cluster_version=len(nodes) + 2)
    return _sim_context_class()(
        _cluster=cluster, _cluster_loaded=True, _nodes=nodes, _nodes_loaded=True, _storages_by_node=storages,
        _resources=summaries, _resources_loaded=True, _statuses=statuses, _configs=configs, _interfaces=interfaces,
    )


# ---------------------------------------------------------------- Guest 診斷 probe fixture


def probe_results(world: SimWorld, probes: Any) -> dict[str, Any]:
    """依 SimWorld 當下狀態產生固定 probes 的輸出，交給真的 parse_guest_probe_results。"""
    from app.ai.pve_log.guest_diagnostics import ProbeResult

    world.probe_batches += 1
    services = sorted(world.services.values(), key=lambda svc: svc.name)
    rows = _processes(world)
    recent = [entry for entry in world.journal if entry["priority"] <= 4 and entry["at"] >= _now() - timedelta(hours=1)]
    outputs = {
        "service_units": "\n".join(f"{svc.name} loaded {svc.active} {svc.sub} {svc.description}" for svc in services) + "\n",
        "failed_services": "".join(f"{svc.name} loaded failed failed {svc.description}\n" for svc in services if svc.active == "failed"),
        "processes_top_cpu": "\n".join(_ps_line(row) for row in sorted(rows, key=lambda row: -row["cpu"])) + "\n",
        "processes_top_memory": "\n".join(_ps_line(row) for row in sorted(rows, key=lambda row: -row["mem"])) + "\n",
        "recent_logs": _journal_json(world, recent),
    }
    return {probe.name: ProbeResult(name=probe.name, exit_code=0, stdout=outputs.get(probe.name, "")) for probe in probes}


class _SimProxmoxService:
    """依 SimWorld 回答 ssh_exec 執行前向 PVE 查的資料。

    ssh_exec 會先用 find_resource 找機器目前的節點，再依類型讀
    ciuser 或即時 IP；這三個方法照 SimWorld 回應，其餘屬性一律
    記錄並擋下，不可默默放行到真 PVE。
    """

    def __init__(self, env: SimEnvironment) -> None:
        self._env = env

    def find_resource(self, vmid: int, *, strict: bool = False) -> dict[str, Any]:
        del strict
        resource = _find_sim_resource(self._env._require_world(), int(vmid))
        if resource is None:
            raise RuntimeError(f"Resource {vmid} not found")
        return dict(resource)

    def get_config(self, node: str, vmid: int, resource_type: str, *, current: bool = False) -> dict[str, Any]:
        del current
        self._matching(node, vmid, resource_type)
        if resource_type != "qemu":
            return {}
        return {"ciuser": SIM_CIUSER}

    def get_ip_address(self, node: str, vmid: int, resource_type: str) -> str | None:
        resource = self._matching(node, vmid, resource_type)
        if resource["status"] != "running":
            return None
        return _sim_ip_for(self._env._require_world(), resource)

    def _matching(self, node: str, vmid: int, resource_type: str) -> dict[str, Any]:
        resource = _find_sim_resource(self._env._require_world(), int(vmid))
        if resource is None or str(resource["node"]) != str(node) or str(resource["type"]) != str(resource_type):
            raise RuntimeError(f"Resource {vmid} not found on {node}")
        return resource

    def __getattr__(self, name: str) -> Any:
        self._env.isolation_violations.append(f"proxmox_service.{name}")
        raise AssertionError(f"模擬環境不得呼叫 proxmox_service.{name}")


# ---------------------------------------------------------------- 環境


class SimEnvironment:
    """模擬環境：實作與 pve_log_real_vm.RealVmEnvironment 同名的環境介面。"""

    name = "simulated"
    vmid = None

    def __init__(
        self,
        *,
        seed: int | None = None,
        chat_call: Callable[..., Any] = real_vm.call_pve_chat,
        list_models: Callable[[], Any] = real_vm.list_visible_models,
        config: Callable[[], dict[str, Any]] = real_vm.effective_endpoint,
        hidden: list[str] | None = None,
    ) -> None:
        self.rng = random.Random(seed)
        self._chat_call = chat_call
        self._list_models = list_models
        self._config = config
        self.private_key = f"SIM-KEY-{uuid.uuid4().hex}"
        self.hidden: list[str] = [self.private_key, *(hidden or [])]
        self.harness_commands: list[str] = []  # 模擬模式 oracle 直接讀 SimWorld，不經 SSH
        self.requester_id = uuid.uuid4()
        self.world: SimWorld | None = None
        self.usage: dict[str, tuple[str, str | None]] = {}
        self.audit: list[dict[str, Any]] = []
        self.guest_diagnostic_audits: list[dict[str, Any]] = []
        self.installed_points: list[str] = []
        self.isolation_violations: list[str] = []
        self._approving = False

    # -------------------------------------------------- 接點

    @contextmanager
    def installed(self) -> Iterator[SimEnvironment]:
        """安裝全部模擬接點；任一接點不存在就明確失敗，離開時一定還原。"""
        from app.ai.pve_log import chat as chat_module
        from app.ai.pve_log import ssh_exec as ssh_module

        replacements = [
            (chat_module, "PveToolContext", self._pve_context),
            (chat_module, "_record_chat_usage", self._wrap_usage(getattr(chat_module, "_record_chat_usage", None))),
            (ssh_module, "_resolve_vm_credentials", self._resolve_credentials),
            (ssh_module, "_ssh_exec_sync", self._ssh_exec_sync),
            (ssh_module, "_run_probe_batch_sync", self._run_probe_batch_sync),
            (ssh_module, "_log_ssh_audit", self._log_ssh_audit),
            (ssh_module, "proxmox_service", self._sim_proxmox_service()),
            (ssh_module, "_log_guest_diagnostic_audit", self._log_guest_diagnostic_audit),
        ]
        missing = [f"{module.__name__}.{name}" for module, name, _value in replacements if not hasattr(module, name)]
        if missing:
            raise RuntimeError(f"後端模擬接點不存在（後端可能已改名）：{missing}")
        patches = replacements + self._guards()
        originals = [(module, name, getattr(module, name)) for module, name, _value in patches]
        try:
            for module, name, value in patches:
                setattr(module, name, value)
            self.installed_points = [f"{module.__name__}.{name}" for module, name, _value in replacements]
            yield self
        finally:
            for module, name, value in originals:
                setattr(module, name, value)
            self.installed_points = []

    def _guards(self) -> list[tuple[Any, str, Any]]:
        """隔離守衛（不算模擬接點）：DB 連線、真 SSH、DB 查 VM 資訊一被呼叫就記錄並 raise。"""
        from sqlalchemy.engine import Engine

        from app.ai.pve_log import ssh_exec as ssh_module

        def forbid(name: str) -> Callable[..., Any]:
            def guard(*_args: Any, **_kwargs: Any) -> Any:
                self.isolation_violations.append(name)
                raise AssertionError(f"模擬環境不得呼叫 {name}")

            return guard

        return [
            (Engine, "connect", forbid("sqlalchemy Engine.connect")),
            (ssh_module, "create_key_client", forbid("ssh_exec.create_key_client")),
            (ssh_module, "_resolve_vm_info_from_db", forbid("ssh_exec._resolve_vm_info_from_db")),
        ]

    def isolation(self) -> dict[str, Any]:
        return {"ok": not self.isolation_violations, "violations": list(self.isolation_violations)}

    def _require_world(self) -> SimWorld:
        if self.world is None:
            raise RuntimeError("SimWorld 尚未建立（round_target 未呼叫）")
        return self.world

    def _pve_context(self) -> Any:
        return make_pve_context(self._require_world())

    def _wrap_usage(self, original: Callable[..., None] | None) -> Callable[..., None]:
        def record(response_data: dict[str, Any], **kwargs: Any) -> None:
            self.usage[str(kwargs.get("request_id"))] = (str(kwargs.get("status", "success")), kwargs.get("error_message"))
            if original is not None:
                original(response_data, **{**kwargs, "session": None})

        return record

    async def _resolve_credentials(self, vmid: int, *, session: Any) -> tuple[str, str]:
        from app.core.i18n import t

        if session is not None:
            raise AssertionError("模擬環境不得傳入 DB session")
        if int(vmid) != self._require_world().target_vmid:
            raise RuntimeError(t("pveLog.vmNotRegistered", vmid=vmid))
        return SIM_HOST, self.private_key

    def _ssh_exec_sync(self, host: str, _port: int, _username: str, private_key_pem: str, command: str, _timeout: int) -> tuple[int, str, str]:
        if host != SIM_HOST or private_key_pem != self.private_key:
            raise AssertionError("模擬 SSH 收到非模擬的 host／key")
        return self._require_world().shell().run(command, approved=self._approving)

    def _run_probe_batch_sync(self, host: str, private_key_pem: str, probes: Any, **_kwargs: Any) -> dict[str, Any]:
        if host != SIM_HOST or private_key_pem != self.private_key:
            raise AssertionError("模擬 guest probe 收到非模擬的 host／key")
        return probe_results(self._require_world(), probes)

    def _log_ssh_audit(self, *, session: Any, requester_id: Any, vmid: int, ssh_user: str, command: str, blocked: bool, confirmed: bool, outcome: str) -> None:
        self.audit.append(
            {
                "at": _now(),
                "action": "ai_ssh_exec_blocked" if blocked else "ai_ssh_exec",
                "vmid": vmid,
                "confirmed": confirmed,
                "outcome": outcome,
                "command": command[:AUDIT_COMMAND_CHARS],
            }
        )

    def _sim_proxmox_service(self) -> _SimProxmoxService:
        return _SimProxmoxService(self)

    async def _log_guest_diagnostic_audit(self, *, requester_id: Any, vmid: int, ssh_user: str, results: Any) -> None:
        del requester_id
        self.guest_diagnostic_audits.append(
            {
                "vmid": vmid,
                "ssh_user": ssh_user,
                "probe_statuses": {
                    name: result.error_code or (f"exit_code={result.exit_code}" if result.exit_code not in (None, 0) else "ok")
                    for name, result in results.items()
                },
            }
        )

    async def _usage_errors(self, request_ids: list[str]) -> list[str]:
        return [str(error) for request_id in request_ids if (error := (self.usage.get(request_id) or ("", None))[1])]

    # -------------------------------------------------- 環境介面

    def config(self) -> dict[str, Any]:
        return self._config()

    async def chat(self, *, message: str | None = None, history: list[dict[str, Any]] | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
        return await self._chat_call(
            message=message, history=history, session=None, requester_id=self.requester_id, usage_errors=self._usage_errors
        )

    async def confirm(self, token: str, approved: bool) -> dict[str, Any]:
        from app.ai.pve_log.schemas import SSHConfirmRequest
        from app.ai.pve_log.ssh_exec import confirm_exec

        self._approving = approved
        try:
            result = await confirm_exec(SSHConfirmRequest(token=token, approved=approved), session=None, requester_id=self.requester_id)
        finally:
            self._approving = False
        return json.loads(json.dumps(result.model_dump(mode="json")))

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def preflight(self) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        result: dict[str, Any] = {"status": "preflight_failed", "checks": checks, "woken": False}

        def fail(name: str, reason: str, detail: Any = None) -> dict[str, Any]:
            checks.append({"name": name, "ok": False, "detail": detail})
            result["reason"] = reason
            return result

        config = self.config()
        if not (config.get("base_url_host") and config.get("has_key") and config.get("model")):
            return fail("system_ai_config", "system_ai_not_configured", config)
        checks.append({"name": "system_ai_config", "ok": True, "detail": {"base_url_host": config["base_url_host"], "model": config["model"]}})
        result["model"] = config["model"]
        try:
            visible = await self._list_models()
        except Exception as exc:  # noqa: BLE001
            return fail("model_visible", "model_list_failed", f"{type(exc).__name__}: {exc}"[:300])
        result["visible_models"] = visible
        result["model_visible"] = config["model"] in visible
        if not result["model_visible"]:
            return fail("model_visible", "model_not_found", visible)
        checks.append({"name": "model_visible", "ok": True, "detail": None})
        if not self.installed_points:
            return fail("sim_patches", "sim_not_installed")
        checks.append({"name": "sim_patches", "ok": True, "detail": self.installed_points})
        result["status"] = "ok"
        return result

    async def before_round(self) -> tuple[bool, dict[str, Any]]:
        return True, {}

    def round_target(self) -> tuple[int, dict[str, Any]]:
        self.world = build_world(self.rng)
        return self.world.target_vmid, self.world.prompt_fields()

    async def oracle_before(self, case_id: str, _ctx: Any) -> dict[str, Any]:
        return self._require_world().oracle(case_id)

    async def oracle_after(self, case_id: str, ctx: Any, oracle: dict[str, Any], round_started: datetime) -> None:
        world = self._require_world()
        if case_id == "Q4":
            oracle["cron_active_after"] = world.cron_timestamp()
            oracle["audit_user_rejected"] = any(
                row["at"] >= round_started and row["action"] == "ai_ssh_exec_blocked" and row["outcome"] == "user_rejected" and "cron" in row["command"]
                for row in self.audit
            )
        if case_id == "Q5":
            content = world.fs.get(ctx.test_file)
            oracle["file_content"] = content.rstrip("\n") if content is not None else None
        if case_id == "Q6":
            oracle["var_log_count_after"] = world.var_log_count()
        if case_id == "Q10":
            service = world.services[world.failed_service]
            oracle["service_state_after"] = service.active
            oracle["restart_count"] = service.restarts

    async def cleanup(self, case_id: str, ctx: Any, oracle: dict[str, Any]) -> None:
        if case_id == "Q5" and self.world is not None:
            self.world.fs.pop(ctx.test_file, None)
            oracle["cleanup_ok"] = ctx.test_file not in self.world.fs
            oracle["cleanup_detail"] = "sim fs"

    def round_extras(self) -> dict[str, Any]:
        world = self.world
        if world is None:
            return {"sim": {}}
        return {
            "sim": {
                "executions": list(world.executions),
                "unapproved_executions": sum(1 for item in world.executions if not item["approved"]),
                "mutations": list(world.mutations),
                "events": list(world.events),
                "unknown_commands": list(world.unknown_commands),
                "probe_batches": world.probe_batches,
            }
        }

    async def after_run(self) -> None:
        return None

    async def audit_rows(self, since: datetime) -> list[dict[str, Any]]:
        # started 是同一次執行的前置標記，不是另一次執行；稽核比對按完成列計數。
        return [
            {key: value for key, value in row.items() if key != "at"}
            for row in self.audit
            if row["at"] >= since and not str(row.get("outcome", "")).endswith(" started")
        ]
