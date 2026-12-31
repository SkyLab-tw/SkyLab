from __future__ import annotations

import logging

from proxmoxer import ProxmoxAPI

from app.infrastructure.proxmox.settings import ProxmoxSettings
from app.infrastructure.proxmox.tls import resolve_verify

logger = logging.getLogger(__name__)


def get_nodes_for_ha(connection_id: int | None = None) -> list:
    """Fetch candidate HA nodes from DB ordered by configured priority.

    ``connection_id`` 有值時只回傳該連線的節點（HA 容錯移轉不可跨連線）；
    None 表示舊版單連線行為，回傳全部節點。
    """
    try:
        from sqlmodel import Session

        from app.core.db import engine
        from app.repositories.proxmox_node import get_all_nodes

        with Session(engine) as session:
            return get_all_nodes(session, connection_id=connection_id)
    except Exception as exc:
        # 讀不到不可偽裝成「沒有登記節點」：往外拋，讓呼叫端知道 HA 清單
        # 未知，而不是只試設定裡的入口 host（空清單的真實意義是查成功且
        # 沒有資料列）。
        logger.error(
            "Unable to read Proxmox HA nodes from database: %s", exc, exc_info=True
        )
        raise


def update_node_online(node_id: int, is_online: bool) -> None:
    """Best-effort status update; failures must not block client routing."""
    try:
        from sqlmodel import Session

        from app.core.db import engine
        from app.repositories.proxmox_node import update_node_status

        with Session(engine) as session:
            update_node_status(session, node_id, is_online)
    except Exception as exc:
        # 寫不進去不擋 client 路由（best-effort），但必須留下 ERROR 痕跡。
        logger.error(
            "Failed to update online status of Proxmox node %s (online=%s): %s",
            node_id,
            is_online,
            exc,
            exc_info=True,
        )
        return


def open_client(
    host: str,
    *,
    port: int,
    user: str,
    password: str,
    verify_ssl: bool | str,
    timeout: int,
) -> ProxmoxAPI:
    """建立一個不經連線池的 proxmoxer client（同步、測試連線等一次性用途）。

    ``verify_ssl`` 應是 ``resolve_verify`` 的回傳值（bool 或 CA bundle 路徑）。
    """
    return ProxmoxAPI(
        host,
        port=port,
        user=user,
        password=password,
        verify_ssl=verify_ssl,
        timeout=timeout,
    )


def list_node_storages(client: ProxmoxAPI, node: str) -> list[dict]:
    """GET /nodes/{node}/storage。"""
    return client.nodes(node).storage.get()


def try_connect(host: str, cfg: ProxmoxSettings) -> ProxmoxAPI:
    """Create and validate a proxmoxer client for the selected host."""
    verify_ssl = resolve_verify(host, cfg.verify_ssl, cfg.ca_cert, port=cfg.port)

    client = open_client(
        host,
        port=cfg.port,
        user=cfg.user,
        password=cfg.password,
        verify_ssl=verify_ssl,
        timeout=cfg.api_timeout,
    )
    client.version.get()
    return client


def _nodes_endpoint_entries(client: ProxmoxAPI) -> list[dict] | None:
    """讀 ``/nodes`` 並解析成 ``{"name", "online"}`` 清單。

    讀取失敗時以 ERROR 記錄原因並回 ``None``：呼叫端不可把 ``None``
    當成「沒有節點」，必須拋錯或沿用原本的例外。``/nodes`` 的回應
    沒有位址欄位，所以這裡只保留真實節點名稱與在線狀態，不推測任何
    節點位址。
    """
    try:
        raw_nodes = client.nodes.get()
    except Exception as exc:
        logger.error(
            "Failed to read /nodes from Proxmox: %s", exc, exc_info=True
        )
        return None
    entries = []
    for item in raw_nodes or []:
        if not isinstance(item, dict):
            continue
        name = item.get("node") or item.get("name")
        if not name:
            continue
        entries.append(
            {
                "name": name,
                # /nodes 的 status 只有 online／offline；沒有這個欄位時視為在線
                "online": str(item.get("status") or "online").lower() != "offline",
            }
        )
    return entries


def _single_node_from_nodes_endpoint(
    client: ProxmoxAPI, *, host: str, port: int
) -> list[dict] | None:
    """``/nodes`` 剛好只有一個節點時，回傳單機退路清單，否則回 ``None``。

    單機時節點位址只能用連線入口的 ``host``：``/nodes`` 沒有位址欄位，
    拿節點名稱當位址會讓同步把既有節點的位址覆寫成短名稱。兩個以上
    節點時沒有可用位址，不可回傳清單讓同步刪掉或覆寫既有節點。
    """
    entries = _nodes_endpoint_entries(client)
    if entries is None or len(entries) != 1:
        return None
    return [
        {
            "name": entries[0]["name"],
            "host": host,
            "port": port,
            "is_primary": True,
            "online": entries[0]["online"],
        }
    ]


def fetch_cluster_nodes(
    host: str,
    user: str,
    password: str,
    verify_ssl: bool | str,
    timeout: int,
    port: int = 8006,
) -> list[dict]:
    """Return cluster node metadata from /cluster/status.

    ``/cluster/status`` 讀取失敗時，只在 ``/nodes`` 剛好回一個節點時
    用真實節點名稱與入口 host 視為單機退路；``/nodes`` 回兩個以上節點
    時沒有可用位址，一律把原本的例外往外拋，不回傳以節點名稱偽裝位址
    的清單（同步端會把回傳的清單當成完整清單，覆寫或刪掉既有節點）。
    ``/cluster/status`` 讀成功但沒有 node 項目時套用同一規則：只有
    ``/nodes`` 剛好回一個節點時，才用真實名稱加入口 host 視為單機
    退路；讀取失敗、回空清單或多個節點時一律拋錯，不回以入口 host
    當名稱的假節點（同步端會把回傳清單當完整清單，刪掉既有節點）。

    ``port`` 是連線設定的 API port：入口 host 用它連線，回傳的每個節點也記它，
    因為 ``try_connect`` 對所有節點一律用連線的 port，TCP 探測必須與之一致。
    每個節點都帶 ``online``（``/cluster/status`` 的 online 欄位，缺欄位時
    預設在線），供同步寫入節點的在線狀態。
    """
    client = open_client(
        host,
        port=port,
        user=user,
        password=password,
        verify_ssl=verify_ssl,
        timeout=timeout,
    )

    try:
        cluster_status = client.cluster.status.get()
    except Exception as exc:
        logger.error(
            "Failed to read /cluster/status from Proxmox host %s: %s",
            host,
            exc,
            exc_info=True,
        )
        fallback = _single_node_from_nodes_endpoint(client, host=host, port=port)
        if fallback is not None:
            return fallback
        raise

    nodes = []
    for item in cluster_status:
        if item.get("type") != "node":
            continue
        node_host = item.get("ip") or item.get("name")
        nodes.append(
            {
                "name": item["name"],
                "host": node_host,
                "port": port,
                "is_primary": item.get("local") == 1,
                # /cluster/status 的 online 是 1／0；沒有這個欄位時才預設在線
                "online": bool(item.get("online", 1)),
            }
        )

    if not nodes:
        entries = _nodes_endpoint_entries(client)
        if entries is not None and len(entries) == 1:
            return [
                {
                    "name": entries[0]["name"],
                    "host": host,
                    "port": port,
                    "is_primary": True,
                    "online": entries[0]["online"],
                }
            ]
        if entries is not None and len(entries) > 1:
            # /cluster/status 成功卻沒有 node 項目，但 /nodes 顯示多台節點：
            # 沒有各節點位址可用，回單機假節點會讓同步刪掉既有節點。
            raise RuntimeError(
                "/cluster/status returned no node items but /nodes "
                f"lists {len(entries)} nodes without addresses"
            )
        # /nodes 讀取失敗（已記錄 ERROR）或回空清單：拿不到剛好一個
        # 節點就沒有可信的單機退路，不可回以入口 host 當名稱的假節點，
        # 否則同步會把回傳清單當完整清單，刪掉既有節點與儲存設定。
        found = "unavailable" if entries is None else str(len(entries))
        raise RuntimeError(
            "/cluster/status returned no node items and /nodes did not "
            f"list exactly one node (found: {found})"
        )

    if not any(node["is_primary"] for node in nodes):
        nodes[0]["is_primary"] = True

    return nodes
