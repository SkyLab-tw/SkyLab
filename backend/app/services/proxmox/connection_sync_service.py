"""單一 PVE 連線的節點／Storage 同步。

原本寫在 `api/routes/proxmox_config.py` 的私有函式，初始化精靈也需要同一套
邏輯（建立第一組連線後立刻同步），所以搬到 service 層讓兩個 route 共用。
"""

from __future__ import annotations

import logging

from sqlmodel import Session

from app.infrastructure.proxmox import (
    fetch_cluster_nodes,
    list_node_storages,
    open_client,
    resolve_verify,
)
from app.infrastructure.ssh import forget_host_key
from app.models import ProxmoxConnection
from app.repositories import proxmox_connection as proxmox_connection_repo
from app.repositories import proxmox_node as proxmox_node_repo
from app.repositories import proxmox_storage as proxmox_storage_repo
from app.schemas.proxmox_config import ProxmoxNodePublic

logger = logging.getLogger(__name__)

DEFAULT_PVE_API_PORT = 8006


def probe_node_names(
    host: str,
    *,
    user: str,
    password: str,
    verify_ssl: bool | str,
    timeout: int,
    port: int | None = None,
) -> list[str]:
    """臨時連一次 PVE 並回傳節點名稱清單（連線失敗時直接往外丟）。

    ``port`` 為 None 時用 PVE 預設的 8006（與 proxmoxer 預設相同）。
    ``verify_ssl`` 應是 ``resolve_verify`` 的回傳值。
    """
    client = open_client(
        host,
        port=port if port is not None else DEFAULT_PVE_API_PORT,
        user=user,
        password=password,
        verify_ssl=verify_ssl,
        timeout=timeout,
    )
    return [n.get("node", "") for n in client.nodes.get()]


def to_preview_nodes(
    raw_nodes: list[dict], *, default_port: int = DEFAULT_PVE_API_PORT
) -> list[ProxmoxNodePublic]:
    """把 ``fetch_cluster_nodes`` 的結果轉成尚未入庫的節點預覽。

    在線狀態取自各節點的 ``online`` 欄位，沒有這個欄位時才預設在線。
    ``default_port`` 是節點沒帶 port 時的退路，應傳入這次連線用的 API port。
    """
    return [
        ProxmoxNodePublic(
            name=n["name"],
            host=n["host"],
            port=n.get("port", default_port),
            is_primary=n.get("is_primary", False),
            is_online=bool(n.get("online", True)),
        )
        for n in raw_nodes
    ]


def storage_row_from_pve(node_name: str, st: dict) -> dict:
    """把 PVE `/nodes/{node}/storage` 的一筆回應整理成 `proxmox_storage` 欄位。"""
    content = st.get("content", "")
    total = st.get("total", 0)
    used = st.get("used", 0)
    avail = st.get("avail", 0)
    return {
        "node_name": node_name,
        "storage": st.get("storage", ""),
        "storage_type": st.get("type"),
        "total_gb": round(total / 1024**3, 2) if total else 0.0,
        "used_gb": round(used / 1024**3, 2) if used else 0.0,
        "avail_gb": round(avail / 1024**3, 2) if avail else 0.0,
        "can_vm": "images" in content,
        "can_lxc": "rootdir" in content,
        "can_iso": "iso" in content,
        "can_backup": "backup" in content,
        "is_shared": bool(st.get("shared", 0)),
        "active": st.get("active", 1) == 1,
    }


def is_usable_storage(st: dict) -> bool:
    """PVE 端已禁用、或在此節點不可用（node-restricted）的 storage 不同步。"""
    return bool(st.get("enabled", 1)) and bool(st.get("active", 1))


def is_syncable_storage(st: dict) -> bool:
    """同步要不要把這筆 storage 交給 ``upsert_storages``。

    只排除 PVE 端已停用（``enabled=0``）的 storage：它等同設定已移除，
    既有列應被刪除。``active=0`` 但仍啟用的 storage 只是暫時不可用
    （例如 NFS 短暫斷線），仍要同步，讓 ``upsert_storages`` 把既有列的
    ``active`` 更新成 ``False`` 而不是刪掉，否則管理員的啟用／速度／
    優先序設定會遺失，恢復後又以預設值重建。
    """
    return bool(st.get("enabled", 1))


class SyncInventoryResult(tuple):
    """``sync_connection_inventory`` 的回傳值。

    保持 ``(saved_nodes, storage_count)`` 的二元組解包相容；讀不到 storage
    的節點放在 ``failed_nodes``（節點名稱 → 錯誤訊息），呼叫端可以據此把
    部分失敗回報給管理員，而不是只看到「同步完成」。位址變動的節點放在
    ``changed_hosts``（節點名稱 → (舊位址, 新位址)），呼叫端據此提示
    管理員同步改了節點位址。
    """

    def __new__(cls, saved_nodes, storage_count, failed_nodes=None, changed_hosts=None):
        instance = super().__new__(cls, (saved_nodes, storage_count))
        instance.saved_nodes = saved_nodes
        instance.storage_count = storage_count
        instance.failed_nodes = dict(failed_nodes or {})
        instance.changed_hosts = dict(changed_hosts or {})
        return instance


def sync_connection_inventory(
    session: Session, conn: ProxmoxConnection
) -> SyncInventoryResult:
    """同步單一連線的節點與 Storage，回傳 (nodes, storage_count)。

    節點名稱與其他連線衝突時拋 ValueError；連線失敗時拋原始例外。
    個別節點的 storage 讀取失敗不會讓整次同步失敗：該節點保留舊資料，
    並記在回傳值的 ``failed_nodes`` 裡。
    """
    password = proxmox_connection_repo.get_decrypted_password(conn)
    verify_ssl = resolve_verify(
        conn.host, conn.verify_ssl, conn.ca_cert, port=conn.port
    )

    raw_nodes = fetch_cluster_nodes(
        host=conn.host,
        user=conn.user,
        password=password,
        verify_ssl=verify_ssl,
        timeout=conn.api_timeout,
        port=conn.port,
    )

    node_dicts = [
        {
            "name": n["name"],
            "host": n["host"],
            "port": n.get("port", conn.port),
            "is_primary": n.get("is_primary", False),
            # 沒有 online 欄位時才預設在線；有欄位就帶實際值，離線節點
            # 不可在同步時被標成在線
            "online": bool(n.get("online", True)),
        }
        for n in raw_nodes
    ]
    # upsert 前記下各節點舊位址：同步是位址唯一的寫入路徑，節點位址
    # 變了就清除舊位址釘選的 SSH host key，否則之後 pct exec 會因舊 key
    # 不符一直失敗（節點重灌但位址不變時靠管理員手動重設）
    previous_hosts = {
        node.name: node.host
        for node in proxmox_node_repo.get_all_nodes(session, connection_id=conn.id)
    }
    saved_nodes = proxmox_node_repo.upsert_nodes(
        session, node_dicts, connection_id=conn.id
    )
    changed_hosts: dict[str, tuple[str, str]] = {}
    for node in saved_nodes:
        previous_host = previous_hosts.get(node.name)
        if previous_host is not None and previous_host != node.host:
            changed_hosts[node.name] = (previous_host, node.host)
            forget_host_key(previous_host)

    client = open_client(
        conn.host,
        port=conn.port,
        user=conn.user,
        password=password,
        verify_ssl=verify_ssl,
        timeout=conn.api_timeout,
    )

    storage_dicts: list[dict] = []
    # 讀不到 storage 的節點（離線、維護中）不列入比對範圍：否則 upsert 會把它
    # 既有的 storage 列連同管理員的啟用／速度／優先序設定一起刪掉
    failed_node_names: set[str] = set()
    failed_nodes: dict[str, str] = {}
    for node in saved_nodes:
        try:
            raw_storages = list_node_storages(client, node.name)
            storage_dicts.extend(
                storage_row_from_pve(node.name, st)
                for st in raw_storages
                if is_syncable_storage(st)
            )
        except Exception as e:
            failed_node_names.add(node.name)
            failed_nodes[node.name] = str(e)
            logger.error(
                "Failed to fetch storage for node %s: %s",
                node.name,
                e,
                exc_info=True,
            )

    all_node_names = {node.name for node in saved_nodes}
    saved_storages = proxmox_storage_repo.upsert_storages(
        session,
        storage_dicts,
        # 讀不到 storage 的節點不列入比對與刪除範圍，但沿用共享設定
        # 時仍要看得到它們既有的列，否則新節點的同名共享列會用預設值
        scope_node_names=all_node_names - failed_node_names,
        shared_settings_node_names=all_node_names,
    )
    return SyncInventoryResult(
        saved_nodes, len(saved_storages), failed_nodes, changed_hosts
    )
