"""Proxmox 節點資料庫操作"""

from datetime import datetime, timezone

from sqlmodel import Session, col, select

from app.models.proxmox_connection import ProxmoxConnection
from app.models.proxmox_node import ProxmoxNode


def get_all_nodes(
    session: Session, connection_id: int | None = None
) -> list[ProxmoxNode]:
    """取得節點清單，主節點優先，其餘按名稱排序。

    ``connection_id`` 有值時只回傳該連線的節點。
    """
    stmt = select(ProxmoxNode)
    if connection_id is not None:
        stmt = stmt.where(ProxmoxNode.connection_id == connection_id)
    stmt = stmt.order_by(
        ProxmoxNode.is_primary.desc(),  # type: ignore[attr-defined]
        ProxmoxNode.name,
    )
    return list(session.exec(stmt).all())


def get_node_by_name(session: Session, name: str) -> ProxmoxNode | None:
    stmt = select(ProxmoxNode).where(ProxmoxNode.name == name).limit(1)
    return session.exec(stmt).first()


def get_disabled_node_names(session: Session) -> set[str]:
    """回傳被管理員停用的節點名稱集合（停用＝不參與放置）。"""
    stmt = select(ProxmoxNode.name).where(
        ProxmoxNode.enabled == False  # noqa: E712
    )
    return set(session.exec(stmt).all())


def get_node_connection_names(session: Session) -> dict[str, str]:
    """節點名稱 → 所屬連線名稱的對應（未歸屬的節點不列入）。

    節點名稱在多連線架構下全域唯一，因此可直接以名稱為 key。
    """
    stmt = select(ProxmoxNode.name, ProxmoxConnection.name).join(
        ProxmoxConnection,
        ProxmoxNode.connection_id == ProxmoxConnection.id,  # type: ignore[arg-type]
    )
    return dict(session.exec(stmt).all())


def get_node_connection_map(session: Session) -> dict[str, tuple[int | None, str | None]]:
    """節點名稱 → (連線 id, 連線名稱)，包含所有節點。

    與 :func:`get_node_connection_names` 的差別：保留連線 id，且未歸屬連線的
    節點（舊版單連線資料）也會列入、值為 ``(None, None)``，因此可直接用
    連線 id 對節點分群（例如共享 Storage 以叢集為單位去重）。
    """
    stmt = select(ProxmoxNode.name, ProxmoxConnection.id, ProxmoxConnection.name).join(
        ProxmoxConnection,
        ProxmoxNode.connection_id == ProxmoxConnection.id,  # type: ignore[arg-type]
        isouter=True,
    )
    return {
        node_name: (conn_id, conn_name)
        for node_name, conn_id, conn_name in session.exec(stmt).all()
    }


def upsert_nodes(
    session: Session,
    nodes: list[dict],
    connection_id: int | None = None,
) -> list[ProxmoxNode]:
    """
    同步節點清單到資料庫（限定在 ``connection_id`` 的範圍內）。
    以 name 為 key：存在則更新 host/port/is_primary/is_online/last_checked，保留既有 priority；
    不存在則新建（priority 預設 5）。
    刪除**本連線**中本次同步不再出現的舊節點。

    節點名稱為全域唯一鍵（operations/placement/storage 都以名稱定位節點），
    因此若名稱已被其他連線使用則拋 ValueError。

    舊版單連線留下的未歸屬節點（``connection_id IS NULL``）不算本連線的節點：
    只有在本次同步真的回報同名節點時才「認領」過來改歸屬，沒被認領的不會
    因為這次同步而被刪掉（以前把它們混進本連線的範圍，第一個同步的連線
    會順手把其他機房的舊節點刪光）。
    """
    if connection_id is None:
        # 沒有連線可歸屬時（舊版單連線相容路徑）只處理未歸屬的節點，
        # 不去動其他連線的節點
        owned_stmt = select(ProxmoxNode).where(
            col(ProxmoxNode.connection_id).is_(None)
        )
    else:
        owned_stmt = select(ProxmoxNode).where(
            ProxmoxNode.connection_id == connection_id
        )
    existing_map: dict[str, ProxmoxNode] = {
        n.name: n for n in session.exec(owned_stmt).all()
    }

    orphan_map: dict[str, ProxmoxNode] = {}
    if connection_id is not None:
        orphan_stmt = select(ProxmoxNode).where(
            col(ProxmoxNode.connection_id).is_(None)
        )
        orphan_map = {n.name: n for n in session.exec(orphan_stmt).all()}

    incoming_names: set[str] = set()
    result: list[ProxmoxNode] = []

    # 先把所有傳入名稱的歸屬與衝突檢查完，全部沒有問題才開始修改物件。
    # 若在迴圈中邊寫邊檢查，遇到衝突拋 ValueError 時，前面的節點已經
    # session.add 進去；呼叫端捕到例外後寫稽核（預設 commit）或處理下一
    # 條連線時，會把這次失敗同步的前半段變更寫進資料庫。
    # resolved[name] 為 None 表示新建；重複出現的名稱沿用第一次的結果。
    resolved: dict[str, ProxmoxNode | None] = {}
    for node_data in nodes:
        name = node_data["name"]
        if name in resolved:
            continue
        node = existing_map.get(name)
        if node is None:
            conflict = get_node_by_name(session, name)
            orphan = orphan_map.get(name)
            if orphan is not None:
                # 認領未歸屬節點前再確認名稱沒有被別的連線佔走
                if (
                    conflict is not None
                    and conflict.id != orphan.id
                    and conflict.connection_id != connection_id
                ):
                    raise ValueError(
                        f"節點名稱「{name}」已被其他連線使用，無法認領未歸屬節點；"
                        "多連線架構要求節點名稱全域唯一，請先調整 PVE 節點名稱"
                    )
                node = orphan
            elif conflict is not None:
                if conflict.connection_id != connection_id:
                    raise ValueError(
                        f"節點名稱「{name}」已被其他連線使用；"
                        "多連線架構要求節點名稱全域唯一，請先調整 PVE 節點名稱"
                    )
                node = conflict
        resolved[name] = node

    applied: dict[str, ProxmoxNode] = {}
    for node_data in nodes:
        name = node_data["name"]
        incoming_names.add(name)

        node = applied.get(name)
        if node is None:
            node = resolved[name]
            if node is None:
                node = ProxmoxNode(
                    connection_id=connection_id,
                    name=name,
                    host=node_data["host"],
                    port=node_data.get("port", 8006),
                    is_primary=node_data.get("is_primary", False),
                    is_online=bool(node_data.get("online", True)),
                    last_checked=datetime.now(timezone.utc),
                    priority=5,
                )
            else:
                node.connection_id = connection_id
                # 保留既有 priority，不覆寫
            applied[name] = node
        # 重複出現的名稱套用最後一筆（與原本逐筆覆寫的行為相同）
        node.host = node_data["host"]
        node.port = node_data.get("port", 8006)
        node.is_primary = node_data.get("is_primary", False)
        # 沒有 online 欄位時才預設在線；帶了就寫實際值，離線節點不可被
        # 同步標成在線
        node.is_online = bool(node_data.get("online", True))
        node.last_checked = datetime.now(timezone.utc)
        session.add(node)
        result.append(node)

    # 只刪本連線範圍內消失的節點；未歸屬節點留著等人認領
    for name, node in existing_map.items():
        if name not in incoming_names:
            session.delete(node)

    session.flush()
    session.commit()
    for node in result:
        session.refresh(node)
    return result


def update_node(
    session: Session,
    node_id: int,
    host: str,
    port: int,
    priority: int,
    enabled: bool | None = None,
) -> ProxmoxNode | None:
    """更新單一節點的連線設定、優先級與啟用狀態。"""
    node = session.get(ProxmoxNode, node_id)
    if node is None:
        return None
    node.host = host
    node.port = port
    node.priority = priority
    if enabled is not None:
        node.enabled = enabled
    session.add(node)
    session.commit()
    session.refresh(node)
    return node


def update_node_status(session: Session, node_id: int, is_online: bool) -> None:
    """更新節點的連線狀態。"""
    node = session.get(ProxmoxNode, node_id)
    if node:
        node.is_online = is_online
        node.last_checked = datetime.now(timezone.utc)
        session.add(node)
        session.commit()


__all__ = [
    "get_all_nodes",
    "get_disabled_node_names",
    "get_node_by_name",
    "get_node_connection_map",
    "get_node_connection_names",
    "upsert_nodes",
    "update_node",
    "update_node_status",
]
