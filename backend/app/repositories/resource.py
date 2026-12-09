import logging
import uuid
from collections.abc import Iterable
from datetime import date, datetime, timezone

from sqlmodel import Session, col, select

from app.models import IpAllocation, Resource, ResourceNetwork
from app.models.trash import get_with_trashed, with_trashed

logger = logging.getLogger(__name__)


def create_resource(
    *,
    session: Session,
    vmid: int,
    user_id: uuid.UUID,
    environment_type: str,
    os_info: str | None = None,
    expiry_date: date | None = None,
    template_id: int | None = None,
    ssh_private_key_encrypted: str | None = None,
    ssh_public_key: str | None = None,
    login_password_encrypted: str | None = None,
    login_password_pending_encrypted: str | None = None,
    login_password_hash: str | None = None,
    login_password_pending_hash: str | None = None,
    batch_job_id: uuid.UUID | None = None,
    request_id: uuid.UUID | None = None,
    teaching_class_id: uuid.UUID | None = None,
    allocation_scope: str = "personal",
    control_policy: str = "owner",
    connection_id: int | None = None,
    commit: bool = True,
) -> Resource:
    db_resource = Resource(
        vmid=vmid,
        connection_id=connection_id,
        request_id=request_id,
        user_id=user_id,
        teaching_class_id=teaching_class_id,
        allocation_scope=allocation_scope,
        control_policy=control_policy,
        environment_type=environment_type,
        os_info=os_info,
        expiry_date=expiry_date,
        template_id=template_id,
        ssh_private_key_encrypted=ssh_private_key_encrypted,
        ssh_public_key=ssh_public_key,
        login_password_encrypted=login_password_encrypted,
        login_password_pending_encrypted=login_password_pending_encrypted,
        login_password_hash=login_password_hash,
        login_password_pending_hash=login_password_pending_hash,
        batch_job_id=batch_job_id,
        created_at=datetime.now(timezone.utc),
    )
    session.add(db_resource)
    if commit:
        session.commit()
    else:
        session.flush()
    session.refresh(db_resource)
    return db_resource


def linked_resource_vmid(session: Session, vmid: int | None) -> int | None:
    """回傳可寫進 ``resource_vmid`` 外鍵的值：資源存在才連結，否則 None。

    audit_logs / spec_change_requests / deletion_requests / ip_allocation 都用
    「vmid 快照 + resource_vmid 外鍵（SET NULL）」：PVE 會回收 VMID，
    resource_vmid 標記的是「當時那台機器」，不是之後拿到同一個 VMID 的新機器。
    """
    # 資源回收桶裡的機器資料列還在，照樣連結（進出回收桶的稽核紀錄要對得到它）
    if vmid is None or get_with_trashed(session, Resource, vmid) is None:
        return None
    return vmid


def get_resource_by_vmid(*, session: Session, vmid: int) -> Resource | None:
    return session.exec(select(Resource).where(Resource.vmid == vmid)).first()


def get_all_resources(*, session: Session) -> list[Resource]:
    return list(session.exec(select(Resource)).all())


def get_resources_by_user(
    *, session: Session, user_id: uuid.UUID, include_trashed: bool = False
) -> list[Resource]:
    """這個人名下的機器。

    ``include_trashed=True`` 連資源回收桶裡的也算：那些機器還在 PVE 上、
    仍然歸他所有（配額、能不能刪帳號都要算進去）。
    """
    statement = select(Resource).where(Resource.user_id == user_id)
    if include_trashed:
        statement = with_trashed(statement)
    return list(session.exec(statement).all())


def get_resource_with_trashed(*, session: Session, vmid: int) -> Resource | None:
    """依 VMID 取資源列，在資源回收桶裡的也拿得到（回收桶與刪除流程用）。"""
    return session.exec(
        with_trashed(select(Resource).where(Resource.vmid == vmid))
    ).first()


def is_resource_trashed(*, session: Session, vmid: int) -> bool:
    """這個 VMID 的機器是不是在資源回收桶裡。"""
    return (
        session.exec(
            with_trashed(
                select(Resource.vmid).where(
                    Resource.vmid == vmid, col(Resource.trashed_at).is_not(None)
                )
            )
        ).first()
        is not None
    )


def trashed_vmids(*, session: Session) -> set[int]:
    """目前在資源回收桶裡的機器 VMID。

    這些機器還在 PVE 上，但資源列預設查不到：直接列 PVE 清單的地方要用這份
    名單把它們排除，否則會被當成「PVE 上有、平台沒登記」的機器。
    """
    rows = session.exec(
        with_trashed(
            select(Resource.vmid).where(col(Resource.trashed_at).is_not(None))
        )
    ).all()
    return {int(vmid) for vmid in rows}


def get_resources_by_teaching_class(
    *,
    session: Session,
    teaching_class_id: uuid.UUID,
    include_trashed: bool = False,
) -> list[Resource]:
    """班級底下的機器。``include_trashed=True`` 連資源回收桶裡的也拿（回收班級資源用）。"""
    statement = select(Resource).where(Resource.teaching_class_id == teaching_class_id)
    if include_trashed:
        statement = with_trashed(statement)
    return list(session.exec(statement).all())


def get_resources_by_teaching_classes(
    *, session: Session, teaching_class_ids: Iterable[uuid.UUID]
) -> list[Resource]:
    """一次撈多個班級底下的所有機器（老師視角的防火牆／網路清單用）。"""
    ids = list(teaching_class_ids)
    if not ids:
        return []
    return list(
        session.exec(
            select(Resource).where(col(Resource.teaching_class_id).in_(ids))
        ).all()
    )


def assign_to_teaching_class(
    *,
    session: Session,
    vmid: int,
    teaching_class_id: uuid.UUID,
    commit: bool = True,
) -> Resource | None:
    resource = get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        return None
    resource.teaching_class_id = teaching_class_id
    resource.allocation_scope = "teaching_class"
    resource.control_policy = "class_member"
    session.add(resource)
    if commit:
        session.commit()
        session.refresh(resource)
    else:
        session.flush()
    return resource


def update_ip_address(*, session: Session, vmid: int, ip_address: str) -> None:
    """Update the resource IP cache in resource_networks."""
    resource = get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        return

    now = datetime.now(timezone.utc)
    network = session.exec(
        select(ResourceNetwork).where(ResourceNetwork.resource_vmid == vmid)
    ).first()
    if network is None:
        network = ResourceNetwork(
            resource_vmid=vmid,
            ip_address=ip_address,
            source="proxmox",
            cached_at=now,
            created_at=now,
            updated_at=now,
        )
    else:
        network.ip_address = ip_address
        network.source = "proxmox"
        network.cached_at = now
        network.updated_at = now
    session.add(network)
    session.flush()


def get_resource_network_by_vmid(
    *, session: Session, vmid: int
) -> ResourceNetwork | None:
    if not hasattr(session, "exec"):
        return None
    return session.exec(
        select(ResourceNetwork).where(ResourceNetwork.resource_vmid == vmid)
    ).first()


def get_cached_ip_address(*, session: Session, vmid: int) -> str | None:
    network = get_resource_network_by_vmid(session=session, vmid=vmid)
    return network.ip_address if network else None


def get_allocated_ip_address(*, session: Session, vmid: int) -> str | None:
    """IP 管理分配給此 VMID 的位址，也就是佈建時寫進 ipconfig0／net0 的那個。

    ip_allocation.resource_vmid 在分配當下多半還是 None（分配先於 create_resource），
    所以和 release_ip 一樣用 vmid 欄位比對。
    """
    if not hasattr(session, "exec"):
        return None
    return session.exec(
        select(IpAllocation.ip_address).where(IpAllocation.vmid == vmid)
    ).first()


def _rollback_quietly(session: Session) -> None:
    rollback = getattr(session, "rollback", None)
    if rollback is not None:
        rollback()


def sync_ip_cache(*, session: Session, vmid: int, live_ip: str | None) -> str | None:
    """有即時 IP 就順手寫回快取並回傳它；沒有就回退 DB 快取，再沒有就回退 IP 分配紀錄。

    關機的機器 Proxmox 查不到 IP；若它從未在開機狀態下被觀測過，快取也是空的，
    但佈建時分配的固定 IP 就在 ip_allocation 裡，拿來顯示不會錯。

    快取讀寫是唯讀流程裡的順手動作，失敗一律不往外拋。但 flush／查詢一旦出錯
    （連線中斷、約束衝突），session 會停在無效交易，之後同一個 session 的任何查詢
    都會 PendingRollbackError，所以這裡必須 rollback 讓呼叫端能繼續用同一個 session。
    """
    if live_ip:
        try:
            update_ip_address(session=session, vmid=vmid, ip_address=live_ip)
        except Exception:
            _rollback_quietly(session)
            logger.warning(
                "VMID=%s IP 快取寫入失敗，已 rollback（ip=%s）",
                vmid,
                live_ip,
                exc_info=True,
            )
        return live_ip

    try:
        cached_ip = get_cached_ip_address(session=session, vmid=vmid)
    except Exception:
        _rollback_quietly(session)
        logger.warning("VMID=%s IP 快取讀取失敗，已 rollback", vmid, exc_info=True)
        return None
    if cached_ip:
        return cached_ip

    try:
        return get_allocated_ip_address(session=session, vmid=vmid)
    except Exception:
        _rollback_quietly(session)
        logger.warning("VMID=%s IP 分配紀錄讀取失敗，已 rollback", vmid, exc_info=True)
        return None


def get_resources_by_vmids(
    *, session: Session, vmids: Iterable[int]
) -> dict[int, Resource]:
    wanted = {vmid for vmid in vmids if vmid is not None}
    if not wanted:
        return {}
    rows = session.exec(select(Resource).where(col(Resource.vmid).in_(wanted))).all()
    return {row.vmid: row for row in rows}


def sync_ip_cache_many(
    *, session: Session, live_ips: dict[int, str | None]
) -> dict[int, str | None]:
    """sync_ip_cache 的批次版（清單頁、拓撲用）：一次查快取與分配紀錄，
    有即時 IP 且與快取不同的才寫回。

    寫回走獨立的短交易並立即 commit：API 請求的 session 不會 commit，
    寫在裡面不但會被丟掉，UPDATE 的列鎖還會一路持有到請求結束，
    兩個分頁同時輪詢清單就會互相卡住。
    """
    vmids = [vmid for vmid in live_ips if vmid is not None]
    if not vmids:
        return {}
    cached: dict[int, str] = {}
    allocated: dict[int, str] = {}
    try:
        for vmid, ip in session.exec(
            select(ResourceNetwork.resource_vmid, ResourceNetwork.ip_address).where(
                col(ResourceNetwork.resource_vmid).in_(vmids)
            )
        ).all():
            if ip:
                cached[vmid] = ip
        for vmid, ip in session.exec(
            select(IpAllocation.vmid, IpAllocation.ip_address).where(
                col(IpAllocation.vmid).in_(vmids)
            )
        ).all():
            if vmid is not None and ip:
                allocated.setdefault(vmid, ip)
    except Exception:
        _rollback_quietly(session)
        logger.warning("IP 快取批次讀取失敗，已 rollback", exc_info=True)

    changes = {
        vmid: ip for vmid, ip in live_ips.items() if ip and cached.get(vmid) != ip
    }
    if changes:
        _persist_ip_cache(session, changes)
    return {
        vmid: live_ips.get(vmid) or cached.get(vmid) or allocated.get(vmid)
        for vmid in vmids
    }


def _persist_ip_cache(session: Session, changes: dict[int, str]) -> None:
    try:
        bind = session.get_bind()
    except Exception:
        return  # 測試用的假 session
    try:
        with Session(bind) as write_session:
            existing = set(
                write_session.exec(
                    select(Resource.vmid).where(col(Resource.vmid).in_(changes))
                ).all()
            )
            rows = {
                row.resource_vmid: row
                for row in write_session.exec(
                    select(ResourceNetwork).where(
                        col(ResourceNetwork.resource_vmid).in_(changes)
                    )
                ).all()
            }
            now = datetime.now(timezone.utc)
            for vmid, ip in changes.items():
                if vmid not in existing:
                    continue
                network = rows.get(vmid)
                if network is None:
                    network = ResourceNetwork(
                        resource_vmid=vmid, created_at=now, ip_address=ip
                    )
                network.ip_address = ip
                network.source = "proxmox"
                network.cached_at = now
                network.updated_at = now
                write_session.add(network)
            write_session.commit()
    except Exception:
        # 例如兩台機器互換 IP 撞到 unique：下次清單刷新再寫，顯示照樣用即時 IP
        logger.warning("IP 快取寫回失敗（%s 筆）", len(changes), exc_info=True)


def delete_resource(*, session: Session, vmid: int, commit: bool = True) -> None:
    resource = get_resource_by_vmid(session=session, vmid=vmid)
    if resource:
        session.delete(resource)
        if commit:
            session.commit()
        else:
            session.flush()


def set_auto_stop(
    *,
    session: Session,
    vmid: int,
    auto_stop_at: datetime | None,
    auto_stop_reason: str | None,
    commit: bool = True,
) -> Resource | None:
    """Update or clear the auto-stop schedule for a resource."""
    resource = get_resource_by_vmid(session=session, vmid=vmid)
    if resource is None:
        return None
    resource.auto_stop_at = auto_stop_at
    resource.auto_stop_reason = auto_stop_reason
    session.add(resource)
    if commit:
        session.commit()
        session.refresh(resource)
    else:
        session.flush()
    return resource


def list_due_auto_stops(*, session: Session, now: datetime) -> list[Resource]:
    stmt = select(Resource).where(
        Resource.auto_stop_at.isnot(None),  # type: ignore[union-attr]
        Resource.auto_stop_at <= now,
    )
    return list(session.exec(stmt).all())


def list_resources_with_expiry(*, session: Session) -> list[Resource]:
    """Personal resources with expiry dates for generic TTL governance.

    Teaching-class resources use the class end time and reclaim workflow as
    their single lifecycle authority.
    """
    stmt = select(Resource).where(
        Resource.expiry_date.isnot(None),  # type: ignore[union-attr]
        Resource.allocation_scope == "personal",
    )
    return list(session.exec(stmt).all())


def list_idle_scan_candidates(
    *,
    session: Session,
    vmids: list[int],
    checked_before: datetime,
    limit: int,
) -> list[Resource]:
    """個人資源閒置掃描候選：running 集合中最久未檢查的前 N 台。

    ``idle_checked_at`` 為 NULL（從未檢查）優先，其次為早於
    ``checked_before`` 者，避免每個 tick 重複打同一批 RRD。
    """
    if not vmids:
        return []
    stmt = (
        select(Resource)
        .where(
            Resource.vmid.in_(vmids),  # type: ignore[attr-defined]
            Resource.allocation_scope == "personal",
            (
                Resource.idle_checked_at.is_(None)  # type: ignore[union-attr]
                | (Resource.idle_checked_at < checked_before)  # type: ignore[operator]
            ),
        )
        .order_by(
            Resource.idle_checked_at.asc().nulls_first()  # type: ignore[union-attr]
        )
        .limit(limit)
    )
    return list(session.exec(stmt).all())


def list_mining_scan_candidates(
    *,
    session: Session,
    vmids: list[int],
    checked_before: datetime,
    limit: int,
) -> list[Resource]:
    """挖礦掃描候選：running 集合中最久未檢查的前 N 台（同閒置掃描模式）。"""
    if not vmids:
        return []
    stmt = (
        select(Resource)
        .where(
            Resource.vmid.in_(vmids),  # type: ignore[attr-defined]
            (
                Resource.mining_checked_at.is_(None)  # type: ignore[union-attr]
                | (Resource.mining_checked_at < checked_before)  # type: ignore[operator]
            ),
        )
        .order_by(
            Resource.mining_checked_at.asc().nulls_first()  # type: ignore[union-attr]
        )
        .limit(limit)
    )
    return list(session.exec(stmt).all())
