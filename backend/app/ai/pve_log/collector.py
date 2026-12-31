from __future__ import annotations

import logging
import math
import re
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, ParamSpec, TypeVar

from proxmoxer import ProxmoxAPI
from proxmoxer.core import ResourceException

from app.ai.pve_log.config import settings
from app.ai.pve_log.schemas import (
    ClusterInfo,
    NetworkInterface,
    NodeInfo,
    ResourceConfig,
    ResourceStatus,
    ResourceSummary,
    StorageInfo,
)
from app.ai.pve_log.tool_pages import ToolArgumentError, table_page
from app.ai.utils import safe_bool, safe_float, safe_int
from app.core.i18n import t
from app.infrastructure.proxmox import (
    get_proxmox_api,
    get_proxmox_api_for_node,
    list_enabled_connection_ids,
)

logger = logging.getLogger(__name__)
_Args = ParamSpec("_Args")
_Result = TypeVar("_Result")

# get_resources 每一列的欄位。pool、流量累計與 is_template（範本本來就不列）不放：
# 一列越短，一頁放得下的機器越多；需要時 get_resource_detail 查得到。
RESOURCE_COLUMNS: tuple[str, ...] = (
    "vmid",
    "name",
    "resource_type",
    "node",
    "status",
    "cpu_usage",
    "cpu_cores",
    "mem_used_bytes",
    "mem_total_bytes",
    "mem_used_pct",
    "disk_used_bytes",
    "disk_total_bytes",
    "disk_used_pct",
    "uptime_seconds",
)
STORAGE_COLUMNS: tuple[str, ...] = tuple(StorageInfo.model_fields)
NODE_COLUMNS: tuple[str, ...] = tuple(NodeInfo.model_fields)
# 用這些欄位排序時，沒指定方向就由大到小（問的多半是「最高的是誰」）。
_RESOURCE_DESCENDING = frozenset(RESOURCE_COLUMNS) - {
    "vmid",
    "name",
    "resource_type",
    "node",
    "status",
}
_STORAGE_DESCENDING = frozenset(
    {"avail_bytes", "used_bytes", "total_bytes", "used_pct"}
)
_NODE_DESCENDING = frozenset({
    "cpu_usage", "cpu_cores", "mem_used_bytes", "mem_total_bytes",
    "mem_used_pct", "disk_used_bytes", "disk_total_bytes", "disk_used_pct",
    "uptime_seconds",
})
# get_resources 沒指定 limit 時一頁的列數：整體狀況看統計就夠，列只是附帶的。
_RESOURCE_PAGE_ROWS = 20
_NODE_PAGE_ROWS = 20
# 節點多到這個數字以上就不附各節點統計，免得統計本身擠掉列的空間。
_MAX_NODES_IN_STATISTICS = 40


def _usage_pct(used: int, total: int) -> float:
    return round(used / total, 4) if total > 0 else 0.0


def _retry(func: Callable[_Args, _Result], *args: _Args.args, **kwargs: _Args.kwargs) -> _Result:
    attempts = max(settings.collector_retry_attempts, 1)
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            return func(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            if (
                isinstance(exc, ResourceException)
                and 400 <= exc.status_code < 500
                and exc.status_code not in {408, 429}
            ):
                raise
            if attempt >= attempts:
                break
            backoff = settings.collector_retry_backoff * (2 ** (attempt - 1))
            if backoff > 0:
                time.sleep(backoff)
    assert last_exc is not None
    raise last_exc


def _collect_cluster_info(proxmox: ProxmoxAPI) -> ClusterInfo:
    items = proxmox.cluster.status.get()

    cluster_name = None
    node_count = 0
    quorate = False
    version = None

    for item in items:
        if item.get("type") == "cluster":
            cluster_name = item.get("name")
            node_count = safe_int(item.get("nodes"), 0)
            quorate = safe_bool(item.get("quorate"))
            version = safe_int(item.get("version")) or None
        elif item.get("type") == "node":
            if node_count == 0:
                node_count += 1

    return ClusterInfo(
        cluster_name=cluster_name,
        is_cluster=cluster_name is not None,
        node_count=node_count if node_count > 0 else 1,
        quorate=quorate,
        cluster_version=version,
    )


def _collect_nodes(proxmox: ProxmoxAPI) -> list[NodeInfo]:
    items = proxmox.nodes.get()
    result = []
    for item in items:
        mem_used = safe_int(item.get("mem"))
        mem_total = safe_int(item.get("maxmem"))
        disk_used = safe_int(item.get("disk"))
        disk_total = safe_int(item.get("maxdisk"))
        result.append(
            NodeInfo(
                node=str(item.get("node") or "unknown"),
                status=str(item.get("status") or "unknown"),
                cpu_usage=safe_float(item.get("cpu")),
                cpu_cores=safe_int(item.get("maxcpu")),
                mem_used_bytes=mem_used,
                mem_total_bytes=mem_total,
                mem_used_pct=_usage_pct(mem_used, mem_total),
                disk_used_bytes=disk_used,
                disk_total_bytes=disk_total,
                disk_used_pct=_usage_pct(disk_used, disk_total),
                uptime_seconds=safe_int(item.get("uptime")) or None,
            )
        )
    return result


def _storage_is_enabled(item: Mapping[str, Any]) -> bool:
    """儲存空間是否啟用：``/nodes/{node}/storage`` 回傳 ``enabled``。

    有 ``enabled`` 就以它為準（與 operations._storage_is_enabled 一致），
    沒有才退回設定檔的 ``disable``。只看 ``disable`` 會讓停用的儲存
    （enabled=0）被誤報為啟用。
    """
    enabled = item.get("enabled")
    if enabled is None:
        return item.get("disable") not in (1, "1", True, "true")
    return enabled not in (0, "0", False, "false")


def _collect_storages_for_node(proxmox: ProxmoxAPI, node: str) -> list[StorageInfo]:
    items = proxmox.nodes(node).storage.get()

    result = []
    for item in items:
        avail = safe_int(item.get("avail"))
        used = safe_int(item.get("used"))
        total = safe_int(item.get("total"))
        result.append(
            StorageInfo(
                node=node,
                storage=str(item.get("storage") or item.get("id") or "unknown"),
                storage_type=str(item.get("type") or "unknown"),
                content=str(item.get("content") or ""),
                avail_bytes=avail,
                used_bytes=used,
                total_bytes=total,
                used_pct=_usage_pct(used, total),
                active=safe_bool(item.get("active", 1)),
                enabled=_storage_is_enabled(item),
                shared=safe_bool(item.get("shared", 0)),
            )
        )
    return result


def _collect_resource_summary(item: dict[str, Any]) -> ResourceSummary:
    mem_used = safe_int(item.get("mem"))
    mem_total = safe_int(item.get("maxmem"))
    disk_used = safe_int(item.get("disk"))
    disk_total = safe_int(item.get("maxdisk"))
    resource_type = str(item.get("type") or "unknown")
    # PVE 的 cluster/resources 對 qemu 不提供磁碟已用量，disk 固定回 0；
    # 那是「未知」，不是真的沒用磁碟，設為 None 讓分頁排序排到最後。
    disk_unknown = resource_type == "qemu" and disk_used == 0
    return ResourceSummary(
        vmid=safe_int(item.get("vmid")),
        name=str(item.get("name") or ""),
        resource_type=resource_type,
        node=str(item.get("node") or "unknown"),
        status=str(item.get("status") or "unknown"),
        pool=item.get("pool") or None,
        cpu_usage=safe_float(item.get("cpu")),
        cpu_cores=safe_int(item.get("maxcpu")),
        mem_used_bytes=mem_used,
        mem_total_bytes=mem_total,
        mem_used_pct=_usage_pct(mem_used, mem_total),
        disk_used_bytes=None if disk_unknown else disk_used,
        disk_total_bytes=disk_total,
        disk_used_pct=None if disk_unknown else _usage_pct(disk_used, disk_total),
        net_in_bytes=safe_int(item.get("netin")),
        net_out_bytes=safe_int(item.get("netout")),
        uptime_seconds=safe_int(item.get("uptime")) or None,
        is_template=safe_bool(item.get("template", 0)),
    )


def _collect_resource_status(proxmox: ProxmoxAPI, node: str, vmid: int, resource_type: str) -> ResourceStatus | None:
    if resource_type == "qemu":
        s = proxmox.nodes(node).qemu(vmid).status.current.get()
    else:
        s = proxmox.nodes(node).lxc(vmid).status.current.get()

    mem_used = safe_int(s.get("mem"))
    mem_total = safe_int(s.get("maxmem"))
    qmp_status = str(s.get("qmpstatus")).strip() if s.get("qmpstatus") else None
    lock = str(s.get("lock")).strip() if s.get("lock") else None
    return ResourceStatus(
        vmid=vmid,
        node=node,
        resource_type=resource_type,
        status=str(s.get("status") or "unknown"),
        cpu_usage=safe_float(s.get("cpu")),
        cpu_cores=safe_int(s.get("cpus") or s.get("maxcpu")),
        mem_used_bytes=mem_used,
        mem_total_bytes=mem_total,
        mem_used_pct=_usage_pct(mem_used, mem_total),
        disk_read_bytes=safe_int(s.get("diskread")),
        disk_write_bytes=safe_int(s.get("diskwrite")),
        disk_total_bytes=safe_int(s.get("maxdisk")),
        net_in_bytes=safe_int(s.get("netin")),
        net_out_bytes=safe_int(s.get("netout")),
        uptime_seconds=safe_int(s.get("uptime")) or None,
        pid=safe_int(s.get("pid")) or None,
        qmp_status=qmp_status,
        lock=lock,
    )


_QEMU_DISK_PREFIX_ORDER = ("scsi", "virtio", "sata", "ide")
_QEMU_DISK_KEY_RE = re.compile(r"^(scsi|virtio|sata|ide)(\d+)$")
_DISK_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)([KMGT]?)$")
# size= 的單位換算成 GiB：PVE 寫的 1T 是 1024 GiB，M／K 以 1024 為基底。
_DISK_SIZE_GIB_FACTORS = {"": 1.0, "K": 1 / 1024**2, "M": 1 / 1024, "G": 1.0, "T": 1024.0}


def _is_usable_disk_value(value: Any) -> bool:
    """磁碟設定值是否像一顆可開機的磁碟（略過光碟機與 cloudinit）。"""
    if not value:
        return False
    text = str(value).lower()
    return "media=cdrom" not in text and "cloudinit" not in text


def _qemu_boot_disk_str(config: Mapping[str, Any]) -> str:
    """VM 開機磁碟的設定字串；找不到回空字串。

    先看 ``boot`` 的開機順序裡的第一顆磁碟，再看舊欄位 ``bootdisk``，
    最後依 scsi／virtio／sata／ide、各槽由小到大掃描。PVE 有
    ``order=`` 時舊的 ``bootdisk`` 會被忽略，兩者同時存在且不同時
    以開機順序為準。寫死 scsi0 會漏掉 virtio0／sata0／ide0 開機的機器。
    """
    boot = str(config.get("boot") or "")
    if "order=" in boot:
        order = boot.split("order=", 1)[1]
        for token in re.split(r"[;,]", order):
            key = token.strip()
            if _QEMU_DISK_KEY_RE.match(key) and _is_usable_disk_value(config.get(key)):
                return str(config[key])

    bootdisk = str(config.get("bootdisk") or "").strip()
    if bootdisk and _is_usable_disk_value(config.get(bootdisk)):
        return str(config[bootdisk])

    def _sort_key(key: str) -> tuple[int, int]:
        match = _QEMU_DISK_KEY_RE.match(key)
        assert match is not None
        return (_QEMU_DISK_PREFIX_ORDER.index(match.group(1)), int(match.group(2)))

    for key in sorted(
        (key for key in config if _QEMU_DISK_KEY_RE.match(key)), key=_sort_key
    ):
        if _is_usable_disk_value(config.get(key)):
            return str(config[key])
    return ""


def _parse_disk_size_gb(disk_str: str) -> int | None:
    """從磁碟設定字串的 ``size=`` 解析容量（GB，整數）。

    支援 K／M／G／T（與無單位，視為 G）；小於 1 GB 的容量向上取整到 1，
    讓欄位不會因為整數截斷而報成 0。解析失敗回 None。
    """
    if "size=" not in disk_str:
        return None
    size_part = disk_str.split("size=", 1)[1].split(",")[0].strip().upper()
    match = _DISK_SIZE_RE.match(size_part)
    if match is None:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    gib = value * _DISK_SIZE_GIB_FACTORS[match.group(2).upper()]
    if gib <= 0:
        return 0
    return max(1, math.ceil(gib - 1e-9))


def _collect_resource_config(proxmox: ProxmoxAPI, node: str, vmid: int, resource_type: str) -> ResourceConfig | None:
    if resource_type == "qemu":
        c = proxmox.nodes(node).qemu(vmid).config.get()
    else:
        c = proxmox.nodes(node).lxc(vmid).config.get()

    if resource_type == "qemu":
        disk_str = _qemu_boot_disk_str(c)
    else:
        disk_str = str(c.get("rootfs") or "")
    disk_size_gb = _parse_disk_size_gb(disk_str) if disk_str else None

    name_key = "name" if resource_type == "qemu" else "hostname"
    if resource_type == "qemu":
        # QEMU 設定檔的 cores 是每個 socket 的核心數，總數要乘上 sockets
        # （缺值各視為 1）；不乘的話會與 summary／status 的總 vCPU 不一致。
        # PVE 的 cores 預設是 1：只有 sockets、沒有 cores 時總數就是
        # 1 × sockets，不能退回 cpus 而算成沒有核心數。
        cores = safe_int(c.get("cores"))
        sockets = safe_int(c.get("sockets"))
        if cores > 0:
            cpu_cores: int | None = cores * (sockets if sockets > 0 else 1)
        elif sockets > 0:
            cpu_cores = sockets
        else:
            cpu_cores = safe_int(c.get("cpus")) or None
    else:
        # LXC 設定檔的 cpus 本來就是總核心數，不用乘。
        cpu_cores = safe_int(c.get("cpus") or c.get("cores")) or None
    return ResourceConfig(
        vmid=vmid,
        node=node,
        resource_type=resource_type,
        name=c.get(name_key) or None,
        cpu_cores=cpu_cores,
        cpu_type=c.get("cpu") or None,
        memory_mb=safe_int(c.get("memory")) or None,
        disk_info=disk_str or None,
        disk_size_gb=disk_size_gb,
        os_type=c.get("ostype") or None,
        net0=c.get("net0") or None,
        description=c.get("description") or None,
        tags=c.get("tags") or None,
        onboot=safe_bool(c.get("onboot", 0)),
        protection=safe_bool(c.get("protection", 0)),
        raw=dict(c),
    )


def _collect_lxc_interfaces(proxmox: ProxmoxAPI, node: str, vmid: int) -> list[NetworkInterface]:
    items = proxmox.nodes(node).lxc(vmid).interfaces.get()
    result = []
    for iface in items or []:
        result.append(
            NetworkInterface(
                vmid=vmid,
                name=str(iface.get("name") or "unknown"),
                inet=iface.get("inet") or None,
                inet6=iface.get("inet6") or None,
                hwaddr=iface.get("hwaddr") or None,
            )
        )
    return result


def _fetch_resource_summaries(proxmox: ProxmoxAPI) -> list[ResourceSummary]:
    """只取得 cluster.resources 摘要，不延伸讀取每個 guest 的細節。"""
    raw_resources = _retry(lambda: proxmox.cluster.resources.get(type="vm")) or []
    return [
        _collect_resource_summary(item)
        for item in raw_resources
        if not safe_bool(item.get("template", 0))
    ]


def _resource_statistics(
    resources: Sequence[ResourceSummary], *, per_node: bool
) -> dict[str, Any]:
    """整份（篩選後）資源清單的統計；不受分頁影響，模型靠它判斷整體狀況。"""
    statistics: dict[str, Any] = {
        "by_status": dict(Counter(item.status for item in resources).most_common()),
        "by_type": dict(
            sorted(Counter(item.resource_type for item in resources).items())
        ),
    }
    if per_node:
        by_node: dict[str, Counter[str]] = {}
        for item in resources:
            by_node.setdefault(item.node, Counter())[item.status] += 1
        if len(by_node) <= _MAX_NODES_IN_STATISTICS:
            statistics["by_node"] = {
                node: dict(sorted(by_node[node].items())) for node in sorted(by_node)
            }
        else:
            # Not silently dropping the per-node view: the model must ask a
            # follow-up node query instead of treating the overview as complete.
            statistics["by_node_truncated"] = True
    return statistics


def _list_result(
    items: Sequence[Mapping[str, Any]],
    columns: Sequence[str],
    args: Mapping[str, Any],
    **options: Any,
) -> dict[str, Any]:
    try:
        return table_page(items, columns, args, **options)
    except ToolArgumentError as exc:
        return {"error": str(exc)}


def _empty_cluster_info() -> ClusterInfo:
    return ClusterInfo(
        cluster_name=None,
        is_cluster=False,
        node_count=0,
        quorate=False,
        cluster_version=None,
    )


def _merge_cluster_infos(infos: list[ClusterInfo]) -> ClusterInfo:
    """把多個 PVE 連線的叢集概覽合併成一份（單一連線時原樣回傳）。

    只有叢集連線才有 quorum 的概念：單機連線的 quorate 永遠是 False，
    若把它也算進 ``all(...)``，只要有一條單機連線，合併結果就會誤報
    叢集失去 quorum。因此只對 ``is_cluster`` 的連線計算；沒有任何
    叢集連線時維持 False（此時 is_cluster 也是 False，逐連線明細
    會說明各連線都是單機）。
    """
    if not infos:
        return _empty_cluster_info()
    if len(infos) == 1:
        return infos[0]
    names = [info.cluster_name for info in infos if info.cluster_name]
    cluster_infos = [info for info in infos if info.is_cluster]
    return ClusterInfo(
        cluster_name=", ".join(names) or None,
        is_cluster=bool(cluster_infos),
        node_count=sum(info.node_count for info in infos),
        quorate=all(info.quorate for info in cluster_infos) if cluster_infos else False,
        cluster_version=None,
    )


@dataclass
class PveToolContext:
    """一次 chat request 內的 PVE 工具資料快取。

    每個工具只載入自己需要的資料；同一 request 後續 tool call 會重用已
    取得的結果。這個 context 不跨 request 保存。
    所有會觸發 PVE I/O 的操作都由 chat 呼叫端放到 worker thread 執行。

    未注入 ``proxmox`` 時會彙總所有啟用中的 PVE 連線；任一連線連不上會
    記進 ``errors``，讓工具結果帶上「部分資料缺漏」警示，而不是把其他
    連線上的節點／VM 當成不存在。節點層級的呼叫一律走該節點所屬連線。
    """

    proxmox: ProxmoxAPI | None = None
    errors: list[str] = field(default_factory=list)
    _clients: list[tuple[int | None, ProxmoxAPI]] | None = None
    _connection_failed: bool = False
    _node_clients: dict[str, ProxmoxAPI] = field(default_factory=dict)
    _cluster: ClusterInfo | None = None
    _cluster_loaded: bool = False
    _cluster_infos: list[tuple[int | None, ClusterInfo]] = field(default_factory=list)
    _nodes: list[NodeInfo] = field(default_factory=list)
    _nodes_loaded: bool = False
    _storages_by_node: dict[str, list[StorageInfo]] = field(default_factory=dict)
    _resources: list[ResourceSummary] = field(default_factory=list)
    _resources_loaded: bool = False
    _resource_load_failed: bool = False
    _resource_load_partial: bool = False
    # 明細快取以 (node, vmid) 為鍵：不同 PVE 連線可能各有一台同號
    # 機器，只用 vmid 會把兩台的狀態／設定互相蓋掉。
    _statuses: dict[tuple[str, int], ResourceStatus | None] = field(
        default_factory=dict
    )
    _configs: dict[tuple[str, int], ResourceConfig | None] = field(default_factory=dict)
    _interfaces: dict[tuple[str, int], list[NetworkInterface]] = field(
        default_factory=dict
    )

    def _connection_clients(self) -> list[tuple[int | None, ProxmoxAPI]]:
        """回傳本 request 要查詢的 (connection_id, client) 清單（request 內快取）。"""
        if self.proxmox is not None:
            return [(None, self.proxmox)]
        if self._clients is None:
            clients: list[tuple[int | None, ProxmoxAPI]] = []
            connection_ids: list[int | None] = list(list_enabled_connection_ids())
            if not connection_ids:
                # 尚未建立任何連線資料：退回單一預設連線（相容舊部署）。
                connection_ids = [None]
            for connection_id in connection_ids:
                try:
                    client = (
                        get_proxmox_api()
                        if connection_id is None
                        else get_proxmox_api(connection_id)
                    )
                except Exception as exc:
                    self._connection_failed = True
                    self._record_error(f"PVE 連線 {connection_id or '預設'}", exc)
                    continue
                clients.append((connection_id, client))
            self._clients = clients
        return self._clients

    def _client_for_node(self, node: str) -> ProxmoxAPI:
        """取得可操作指定節點的 client（優先用本 request 已知的歸屬）。"""
        if self.proxmox is not None:
            return self.proxmox
        client = self._node_clients.get(node)
        if client is None:
            client = get_proxmox_api_for_node(node)
            self._node_clients[node] = client
        return client

    def _record_error(self, label: str, exc: Exception) -> None:
        logger.error("PVE 工具資料收集失敗（%s）：%s", label, exc)
        self.errors.append(f"{label}：{exc}")

    def _load_cluster(self) -> ClusterInfo:
        if not self._cluster_loaded:
            self._cluster_loaded = True
            infos: list[ClusterInfo] = []
            for connection_id, client in self._connection_clients():
                try:
                    info = _retry(_collect_cluster_info, client)
                except Exception as exc:
                    label = (
                        "叢集資訊"
                        if connection_id is None
                        else f"連線 {connection_id} 叢集資訊"
                    )
                    self._record_error(label, exc)
                    continue
                infos.append(info)
                self._cluster_infos.append((connection_id, info))
            self._cluster = _merge_cluster_infos(infos)
        assert self._cluster is not None
        return self._cluster

    def _load_nodes(self) -> list[NodeInfo]:
        if not self._nodes_loaded:
            self._nodes_loaded = True
            nodes: list[NodeInfo] = []
            for connection_id, client in self._connection_clients():
                try:
                    connection_nodes = _retry(_collect_nodes, client)
                except Exception as exc:
                    label = (
                        "節點清單"
                        if connection_id is None
                        else f"連線 {connection_id} 節點清單"
                    )
                    self._record_error(label, exc)
                    continue
                for item in connection_nodes:
                    self._node_clients.setdefault(item.node, client)
                nodes.extend(connection_nodes)
            self._nodes = nodes
        return self._nodes

    def _load_storages(self, node: str | None) -> list[StorageInfo]:
        # 先取得節點清單，讓 node 篩選維持既有可見範圍，不直接探測任意名稱。
        node_names = [item.node for item in self._load_nodes()]
        requested_nodes = [node] if node else node_names
        if node and node not in node_names:
            return []

        missing_nodes = [
            node_name
            for node_name in requested_nodes
            if node_name not in self._storages_by_node
        ]
        if missing_nodes:
            with ThreadPoolExecutor(max_workers=settings.collector_max_workers) as pool:
                futures: dict[Future[list[StorageInfo]], str] = {
                    pool.submit(
                        _retry,
                        _collect_storages_for_node,
                        self._client_for_node(node_name),
                        node_name,
                    ): node_name
                    for node_name in missing_nodes
                }
                for storage_future in as_completed(futures):
                    node_name = futures[storage_future]
                    try:
                        self._storages_by_node[node_name] = storage_future.result()
                    except Exception as exc:
                        self._record_error(f"節點 {node_name} 儲存空間", exc)
                        self._storages_by_node[node_name] = []

        result: list[StorageInfo] = []
        for node_name in requested_nodes:
            result.extend(self._storages_by_node.get(node_name, []))
        # PVE does not guarantee collection order. Keep a stable unique
        # pre-order so offset paging and requested-sort ties do not depend on
        # a fresh collection's node/storage order.
        result.sort(key=lambda item: (item.node, item.storage))
        return result

    def _load_resources(self) -> list[ResourceSummary]:
        if not self._resources_loaded:
            self._resources_loaded = True
            clients = self._connection_clients()
            # 有連線連不上時，找不到 VMID 不能斷言「不存在」。
            self._resource_load_partial = self._connection_failed
            resources: list[ResourceSummary] = []
            loaded_any = False
            for connection_id, client in clients:
                try:
                    connection_resources = _fetch_resource_summaries(client)
                except Exception as exc:
                    self._resource_load_partial = True
                    label = (
                        "cluster.resources"
                        if connection_id is None
                        else f"連線 {connection_id} cluster.resources"
                    )
                    self._record_error(label, exc)
                    continue
                loaded_any = True
                for item in connection_resources:
                    self._node_clients.setdefault(item.node, client)
                resources.extend(connection_resources)
            if not loaded_any:
                self._resource_load_failed = True
            self._resources = resources
        return self._resources

    def _load_resource_detail_fields(self, summary: ResourceSummary) -> None:
        vmid = summary.vmid
        key = (summary.node, vmid)
        if (
            key in self._statuses
            and key in self._configs
            and key in self._interfaces
        ):
            return

        # 先標記不適用欄位，避免同一 request 內重複判斷或重抓。
        if key not in self._configs and not settings.collector_fetch_config:
            self._configs[key] = None
        if key not in self._interfaces and not (
            settings.collector_fetch_lxc_interfaces
            and summary.resource_type == "lxc"
            and summary.status == "running"
        ):
            self._interfaces[key] = []

        proxmox = self._client_for_node(summary.node)
        pending: dict[str, Future[Any]] = {}
        with ThreadPoolExecutor(max_workers=3) as pool:
            if key not in self._statuses:
                pending["status"] = pool.submit(
                    _retry,
                    _collect_resource_status,
                    proxmox,
                    summary.node,
                    vmid,
                    summary.resource_type,
                )
            if key not in self._configs:
                pending["config"] = pool.submit(
                    _retry,
                    _collect_resource_config,
                    proxmox,
                    summary.node,
                    vmid,
                    summary.resource_type,
                )
            if key not in self._interfaces:
                pending["interfaces"] = pool.submit(
                    _retry,
                    _collect_lxc_interfaces,
                    proxmox,
                    summary.node,
                    vmid,
                )
            for field_name, future in pending.items():
                try:
                    value = future.result()
                except Exception as exc:
                    self._record_error(
                        f"{summary.resource_type} {vmid} {field_name}", exc
                    )
                    value = [] if field_name == "interfaces" else None
                if field_name == "status":
                    self._statuses[key] = value
                elif field_name == "config":
                    self._configs[key] = value
                else:
                    self._interfaces[key] = value or []

    def execute(
        self,
        name: str,
        args: dict[str, Any],
        *,
        allowed_vmids: set[int] | None = None,
    ) -> Any:
        """依 tool 需求載入資料。

        get_nodes、get_storage 與 get_resources 的筆數跟著叢集大小長，回傳 tool_pages 的分頁
        表格（get_resources 另附整份清單的統計），不把整份清單一次交出去。
        """
        if name == "get_cluster":
            result = self._load_cluster().model_dump(mode="json")
            if self._cluster_infos:
                # 合併值只代表「所有叢集連線」；逐連線明細讓模型能分辨
                # 單機（沒有 quorum 概念）與真的失去 quorum 的叢集。
                # 單機連線的 quorate 以 null 表示不適用，不可讀成 False。
                result["connections"] = [
                    {
                        **info.model_dump(mode="json"),
                        "connection_id": connection_id,
                        "quorate": info.quorate if info.is_cluster else None,
                    }
                    for connection_id, info in self._cluster_infos
                ]
            return result
        if name == "get_nodes":
            # PVE does not guarantee collection order. Pre-sort by the unique
            # node name so offset pages and requested-sort ties are stable.
            nodes = sorted(self._load_nodes(), key=lambda item: item.node)
            return _list_result(
                [item.model_dump(mode="json") for item in nodes],
                NODE_COLUMNS,
                args,
                default_limit=_NODE_PAGE_ROWS,
                default_sort="node",
                descending=_NODE_DESCENDING,
            )
        if name == "get_storage":
            node = str(args["node"]) if args.get("node") else None
            return _list_result(
                [item.model_dump(mode="json") for item in self._load_storages(node)],
                STORAGE_COLUMNS,
                args,
                descending=_STORAGE_DESCENDING,
            )
        if name == "get_resources":
            result = self._load_resources()
            if args.get("node"):
                result = [item for item in result if item.node == args["node"]]
            if args.get("resource_type"):
                result = [
                    item for item in result if item.resource_type == args["resource_type"]
                ]
            if args.get("status"):
                result = [item for item in result if item.status == args["status"]]
            if allowed_vmids is not None:
                result = [item for item in result if item.vmid in allowed_vmids]
            # PVE 回傳的順序不固定；先依 vmid 排好，翻頁與同分時的先後才穩定。
            # 跨連線同號機器用 node 當第二鍵，同一 vmid 的列才有固定順序。
            result = sorted(result, key=lambda item: (item.vmid, item.node))
            return _list_result(
                [item.model_dump(mode="json") for item in result],
                RESOURCE_COLUMNS,
                args,
                default_limit=_RESOURCE_PAGE_ROWS,
                default_sort="vmid",
                descending=_RESOURCE_DESCENDING,
                statistics=_resource_statistics(result, per_node=not args.get("node")),
            )
        if name == "get_resource_detail":
            try:
                vmid = int(args["vmid"])
            except (KeyError, TypeError, ValueError) as exc:
                return {"error": f"缺少有效 vmid：{exc}"}
            if allowed_vmids is not None and vmid not in allowed_vmids:
                return {"error": t("pveLog.scopeRestricted")}
            resources = self._load_resources()
            if self._resource_load_failed:
                return {
                    "error": "PVE 資源摘要無法取得；缺少資料不代表資源不存在。"
                }
            matches = [item for item in resources if item.vmid == vmid]
            if args.get("node"):
                matches = [
                    item for item in matches if item.node == str(args["node"])
                ]
            if len(matches) > 1:
                # 同一 vmid 出現在多台機器時不能猜取第一筆：明細與 Guest
                # 診斷會把兩台的資料拼在一起。列出各節點，交由呼叫端
                # 用 node 參數指定要看哪一台。
                ordered_matches = sorted(matches, key=lambda item: item.node)
                candidates = "；".join(
                    f"node={item.node}（{item.name or '未命名'}，"
                    f"{item.resource_type}，{item.status}）"
                    for item in ordered_matches
                )
                return {
                    "error": (
                        f"VMID {vmid} 有多台機器：{candidates}。"
                        "請指定 node 區分要查詢的機器。"
                    ),
                    # 機器可讀的同號標記與候選清單，讓 Guest 診斷不必
                    # 只靠錯誤字串判斷，也能把原因與節點告訴管理員。
                    "error_code": "vmidAmbiguous",
                    "candidates": [
                        {
                            "node": item.node,
                            "name": item.name or None,
                            "resource_type": item.resource_type,
                            "status": item.status,
                        }
                        for item in ordered_matches
                    ],
                }
            if not matches and self._resource_load_partial:
                return {
                    "error": "部分 PVE 連線的資源摘要無法取得；找不到不代表資源不存在。"
                }
            if not matches:
                return {"error": t("pveLog.vmidNotFound", vmid=vmid)}
            summary = matches[0]
            self._load_resource_detail_fields(summary)
            key = (summary.node, vmid)
            status = self._statuses.get(key)
            config = self._configs.get(key)
            return {
                "summary": summary.model_dump(mode="json"),
                "status": status.model_dump(mode="json") if status else None,
                "config": (
                    config.model_dump(mode="json", exclude={"raw"})
                    if config
                    else None
                ),
                "network_interfaces": [
                    item.model_dump(mode="json")
                    for item in self._interfaces.get(key, [])
                ],
            }
        return {"error": t("pveLog.unknownTool", name=name)}
