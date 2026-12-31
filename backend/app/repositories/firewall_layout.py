"""防火牆佈局資料庫操作"""

import uuid
from contextlib import nullcontext
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm.exc import StaleDataError
from sqlmodel import Session, and_, select

from app.models import Resource
from app.models.firewall_layout import FirewallLayout


def get_layout(*, session: Session, user_id: uuid.UUID) -> list[FirewallLayout]:
    """取得使用者的所有節點佈局"""
    return list(
        session.exec(
            select(FirewallLayout).where(FirewallLayout.user_id == user_id)
        ).all()
    )


def get_node(
    *,
    session: Session,
    user_id: uuid.UUID,
    vmid: int | None,
    node_type: str,
) -> FirewallLayout | None:
    """取得特定節點的佈局"""
    stmt = select(FirewallLayout).where(
        and_(
            FirewallLayout.user_id == user_id,
            FirewallLayout.vmid == vmid,
            FirewallLayout.node_type == node_type,
        )
    )
    # 重讀時要拿到資料庫現況：savepoint 回滾後 identity map 裡可能還留著
    # 已被刪除的佈局物件，populate_existing 讓查詢真的去資料庫取列，
    # 列已不存在時回傳 None，而不是把舊物件當成還在。
    return session.exec(stmt.execution_options(populate_existing=True)).first()


def _savepoint(session: Session):
    """測試用的假 session 沒有 begin_nested 時退回無交易的 context。"""
    begin_nested = getattr(session, "begin_nested", None)
    return begin_nested() if begin_nested is not None else nullcontext()


def _apply_node(
    *,
    session: Session,
    user_id: uuid.UUID,
    vmid: int | None,
    node_type: str,
    position_x: float,
    position_y: float,
    now: datetime,
) -> None:
    """寫入一個節點並 flush，讓唯一／外鍵衝突在此時就被抓到，而不是等到整批 commit。"""
    existing = get_node(
        session=session, user_id=user_id, vmid=vmid, node_type=node_type
    )
    if existing:
        existing.position_x = position_x
        existing.position_y = position_y
        existing.updated_at = now
        session.add(existing)
    else:
        session.add(
            FirewallLayout(
                user_id=user_id,
                vmid=vmid,
                node_type=node_type,
                position_x=position_x,
                position_y=position_y,
                created_at=now,
                updated_at=now,
            )
        )
    session.flush()


def _resource_exists_in_db(*, session: Session, vmid: int) -> bool:
    """直接查資料庫確認機器還在，不用 ``session.get`` 的 identity map 快取。

    檢查與寫入之間機器被另一個交易刪除時，session 裡若還持有該 Resource
    物件，``session.get`` 會回傳快取、誤以為機器還在；這裡改查
    ``resources`` 表的現況，列已被刪除就回傳 False。
    """
    return (
        session.exec(select(Resource.vmid).where(Resource.vmid == vmid)).first()
        is not None
    )


def upsert_layout_batch(
    *,
    session: Session,
    user_id: uuid.UUID,
    nodes: list[dict],
) -> None:
    """批次更新節點位置。

    gateway 節點一律不帶 vmid；VM 節點必須對應現存資源（vmid 是 FK），
    前端送來已不存在的機器座標直接略過。

    每個節點各自包一層 savepoint 並 flush：兩個請求同時新增同一個節點時，
    後到的那個在 flush 時撞上唯一約束，只回滾自己那一層、重讀既有列後更新，
    不會把整批其他節點一起回滾；檢查之後機器被刪導致外鍵衝突時，機器已不存在
    就略過該節點。
    """
    now = datetime.now(timezone.utc)
    for node_data in nodes:
        node_type = node_data["node_type"]
        vmid = None if node_type == "gateway" else node_data.get("vmid")
        if node_type != "gateway" and (
            vmid is None or session.get(Resource, vmid) is None
        ):
            continue
        position_x = node_data["position_x"]
        position_y = node_data["position_y"]

        try:
            with _savepoint(session):
                _apply_node(
                    session=session,
                    user_id=user_id,
                    vmid=vmid,
                    node_type=node_type,
                    position_x=position_x,
                    position_y=position_y,
                    now=now,
                )
        except (IntegrityError, StaleDataError):
            # 檢查與寫入之間，另一個請求先存了同一個節點，或機器被刪了。
            # 既有佈局列隨機器刪除而 CASCADE 掉時，更新 0 列會拋
            # StaleDataError；新增時外鍵違反則拋 IntegrityError，兩種都要接住。
            if (
                node_type != "gateway"
                and vmid is not None
                and not _resource_exists_in_db(session=session, vmid=vmid)
            ):
                continue
            # 重讀後更新既有列（或重試新增）；仍衝突就往外拋，不吞掉。
            # get_node 帶 populate_existing，重讀到的是資料庫現況。
            with _savepoint(session):
                _apply_node(
                    session=session,
                    user_id=user_id,
                    vmid=vmid,
                    node_type=node_type,
                    position_x=position_x,
                    position_y=position_y,
                    now=now,
                )

    session.commit()

