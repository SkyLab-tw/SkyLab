"""wireguard_peer／firewall_layout／user repository 的剩餘分支覆蓋（記憶體 SQLite）。"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text
from sqlmodel import Session, SQLModel, create_engine

from app.exceptions import NotFoundError
from app.models import Resource, User
from app.models.wireguard_peer import MANUAL_CONFIG_DEVICE_ID, WireGuardPeer
from app.repositories import firewall_layout as layout_repo
from app.repositories import user as user_repo
from app.repositories import wireguard_peer as peer_repo
from app.schemas import UserUpdate


@pytest.fixture()
def session() -> Iterator[Session]:
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture()
def fk_session(tmp_path: Path) -> Iterator[Session]:
    """檔案 SQLite、外鍵開啟、commit 後不清空物件的 session。

    記憶體 SQLite 只有單一連線，另一交易刪列的競態模擬不出來；檔案版
    可以用第二個連線獨立刪除列，主 session 仍持有舊物件（commit 後
    不過期），逼出「檢查與寫入之間機器被刪」的情況。外鍵預設關閉，
    不開 PRAGMA 的話刪資源不會連帶刪佈局、外鍵衝突也不會發生。
    """
    engine = create_engine(
        f"sqlite:///{tmp_path.as_posix()}/firewall_layout_fk.db",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _record) -> None:  # type: ignore[no-untyped-def]
        cursor = dbapi_connection.cursor()
        # WAL 讓主 session 持有唯讀交易時，第二連線仍能刪除並提交。
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    SQLModel.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as s:
        yield s


def _add_resource(session: Session, vmid: int, user_id: uuid.UUID) -> Resource:
    resource = Resource(
        vmid=vmid,
        user_id=user_id,
        environment_type="lxc",
        created_at=datetime.now(UTC),
    )
    session.add(resource)
    return resource


def _delete_resource_via_second_connection(session: Session, vmid: int) -> None:
    """用獨立連線刪除資源列（連同 CASCADE 的佈局列），主 session 不受影響。"""
    with session.get_bind().begin() as conn:
        conn.execute(text("DELETE FROM resources WHERE vmid = :vmid"), {"vmid": vmid})


NOW = datetime(2099, 1, 1, tzinfo=UTC)


# ── wireguard_peer ─────────────────────────────────────────────────────────


def test_wireguard_peer_queries(session: Session) -> None:
    user_id = uuid.uuid4()
    active = peer_repo.save(
        session=session,
        peer=WireGuardPeer(
            user_id=user_id,
            device_id="laptop",
            public_key="pk-active",
            tunnel_ip="10.99.0.2",
            active=True,
            expires_at=NOW + timedelta(hours=1),
        ),
    )
    expired = peer_repo.save(
        session=session,
        peer=WireGuardPeer(
            user_id=user_id,
            device_id="phone",
            public_key="pk-expired",
            tunnel_ip="10.99.0.3",
            active=True,
            expires_at=NOW - timedelta(hours=1),
        ),
    )
    revoked = peer_repo.save(
        session=session,
        peer=WireGuardPeer(
            user_id=user_id,
            device_id="old",
            public_key="pk-revoked",
            tunnel_ip="10.99.0.4",
            active=False,
            revoked_at=NOW - timedelta(days=10),
        ),
    )

    found = peer_repo.get_by_user_device(
        session=session, user_id=user_id, device_id="laptop"
    )
    assert found is not None and found.id == active.id
    found = peer_repo.get_by_public_key(session=session, public_key="pk-expired")
    assert found is not None and found.id == expired.id
    assert peer_repo.list_tunnel_ips(session=session) == {
        "10.99.0.2",
        "10.99.0.3",
        "10.99.0.4",
    }
    assert [
        p.id for p in peer_repo.list_active_unexpired(session=session, now=NOW)
    ] == [active.id]
    assert [p.id for p in peer_repo.list_expired_active(session=session, now=NOW)] == [
        expired.id
    ]
    assert [
        p.id
        for p in peer_repo.list_revoked_before(
            session=session, cutoff=NOW - timedelta(days=1)
        )
    ] == [revoked.id]


def test_revoked_manual_config_is_never_purged(session: Session) -> None:
    """手動匯入的設定檔寫死了通道位址；紀錄被清掉、位址被回收，那份檔案就不能用了。"""
    for device_id, tunnel_ip in (
        ("desktop-app-1", "10.99.0.5"),
        (MANUAL_CONFIG_DEVICE_ID, "10.99.0.6"),
    ):
        peer_repo.save(
            session=session,
            peer=WireGuardPeer(
                user_id=uuid.uuid4(),
                device_id=device_id,
                public_key=f"pk-{device_id}",
                tunnel_ip=tunnel_ip,
                active=False,
                revoked_at=NOW - timedelta(days=400),
            ),
        )

    purgeable = peer_repo.list_revoked_before(
        session=session, cutoff=NOW - timedelta(days=30)
    )

    assert [p.device_id for p in purgeable] == ["desktop-app-1"]


def test_manual_config_of_permanently_deleted_user_is_purgeable(
    session: Session,
) -> None:
    """帳號已離開回收桶、不能再還原時，手動設定檔不再保留，通道位址可釋放。

    還在回收桶裡（trashed_at 有值）的帳號仍保留，帳號還原後檔案才能用。
    """
    users = {
        name: User(
            email=f"{name}@example.com",
            hashed_password="x",
            is_active=deleted_at is None,
            deleted_at=deleted_at,
            trashed_at=trashed_at,
        )
        for name, deleted_at, trashed_at in (
            ("active", None, None),
            ("trashed", NOW, NOW),
            ("permanent", NOW, None),
        )
    }
    session.add_all(users.values())
    session.commit()
    for name, user in users.items():
        peer_repo.save(
            session=session,
            peer=WireGuardPeer(
                user_id=user.id,
                device_id=MANUAL_CONFIG_DEVICE_ID,
                public_key=f"pk-manual-{name}",
                tunnel_ip=f"10.99.1.{len(name)}",
                active=False,
                revoked_at=NOW - timedelta(days=400),
            ),
        )

    purgeable = peer_repo.list_revoked_before(
        session=session, cutoff=NOW - timedelta(days=30)
    )

    assert [p.public_key for p in purgeable] == ["pk-manual-permanent"]


# ── firewall_layout ────────────────────────────────────────────────────────


def test_firewall_layout_upsert_and_reads(session: Session) -> None:
    user_id = uuid.uuid4()
    layout_repo.upsert_layout_batch(
        session=session,
        user_id=user_id,
        nodes=[
            # gateway 一律不帶 vmid
            {"node_type": "gateway", "vmid": 5, "position_x": 1.0, "position_y": 2.0},
            # VM 節點沒有 vmid 或機器不存在 → 略過
            {"node_type": "vm", "position_x": 3.0, "position_y": 4.0},
            {"node_type": "vm", "vmid": 999, "position_x": 3.0, "position_y": 4.0},
        ],
    )
    layout = layout_repo.get_layout(session=session, user_id=user_id)
    assert len(layout) == 1
    assert layout[0].vmid is None and layout[0].position_x == 1.0

    layout_repo.upsert_layout_batch(
        session=session,
        user_id=user_id,
        nodes=[{"node_type": "gateway", "position_x": 7.0, "position_y": 8.0}],
    )
    node = layout_repo.get_node(
        session=session, user_id=user_id, vmid=None, node_type="gateway"
    )
    assert node is not None and (node.position_x, node.position_y) == (7.0, 8.0)
    assert len(layout_repo.get_layout(session=session, user_id=user_id)) == 1


def test_firewall_layout_recovers_when_first_read_missed_existing_gateway(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """第一次讀取漏掉既有 gateway 列時，撞上唯一約束只回滾自己，重讀後更新。

    模擬兩個請求同時以「查不到」為前提新增 gateway：舊寫法會在整批 commit
    時違反部分唯一索引、整批回滾；新寫法在 savepoint 內 flush 就撞約束，
    重讀既有列後更新，同一批的 VM 節點也照樣存得進去。
    """
    from app.models import Resource

    user_id = uuid.uuid4()
    session.add(
        Resource(
            vmid=4200,
            user_id=user_id,
            environment_type="lxc",
            created_at=datetime.now(UTC),
        )
    )
    session.add(
        layout_repo.FirewallLayout(
            user_id=user_id,
            vmid=None,
            node_type="gateway",
            position_x=1.0,
            position_y=2.0,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    session.commit()

    real_get_node = layout_repo.get_node
    calls = {"count": 0}

    def stale_first_get_node(**kwargs):  # type: ignore[no-untyped-def]
        calls["count"] += 1
        if calls["count"] == 1:
            return None
        return real_get_node(**kwargs)

    monkeypatch.setattr(layout_repo, "get_node", stale_first_get_node)

    layout_repo.upsert_layout_batch(
        session=session,
        user_id=user_id,
        nodes=[
            {"node_type": "gateway", "position_x": 7.0, "position_y": 8.0},
            {"node_type": "vm", "vmid": 4200, "position_x": 3.0, "position_y": 4.0},
        ],
    )

    layout = layout_repo.get_layout(session=session, user_id=user_id)
    assert len(layout) == 2
    by_type = {node.node_type: node for node in layout}
    assert (by_type["gateway"].position_x, by_type["gateway"].position_y) == (7.0, 8.0)
    assert (by_type["vm"].position_x, by_type["vm"].position_y) == (3.0, 4.0)
    assert by_type["vm"].vmid == 4200


def test_firewall_layout_skips_machine_deleted_before_insert(
    fk_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 沒有既有佈局，檢查與新增之間機器被刪：新增撞外鍵時只略過 A。

    主 session 持有 A 的 Resource 物件（commit 後不過期），開頭的
    ``session.get`` 仍回傳快取；若例外處理也只用 ``session.get``
    判斷機器還在，會以為還在、重試新增又撞外鍵而往外拋，B 也存不進去。
    """
    user_id = uuid.uuid4()
    # 外鍵開啟時 user_id 也必須真的存在。
    fk_session.add(
        User(
            id=user_id,
            email="layout-fk-a@example.com",
            hashed_password="x",
            is_active=True,
        )
    )
    resource_a = _add_resource(fk_session, 4301, user_id)
    _add_resource(fk_session, 4302, user_id)
    fk_session.commit()
    # 測試必須持有 A 的物件：開頭的 session.get 會命中 identity map。
    assert fk_session.get(Resource, 4301) is resource_a

    # 另一個交易先刪掉 A（此時還沒有 A 的佈局列）。
    _delete_resource_via_second_connection(fk_session, 4301)
    # 重新把已載入的物件放回 identity map：刪除後若直接 session.get
    # 會重新查庫並回 None，開頭檢查就先略過、測不到寫入時的衝突。
    fk_session.add(resource_a)

    real_get_node = layout_repo.get_node
    seen_a = {"value": False}

    def get_node_without_layout_for_a(**kwargs):  # type: ignore[no-untyped-def]
        if kwargs.get("vmid") == 4301 and not seen_a["value"]:
            seen_a["value"] = True
            return None
        return real_get_node(**kwargs)

    monkeypatch.setattr(layout_repo, "get_node", get_node_without_layout_for_a)

    layout_repo.upsert_layout_batch(
        session=fk_session,
        user_id=user_id,
        nodes=[
            {"node_type": "vm", "vmid": 4301, "position_x": 11.0, "position_y": 12.0},
            {"node_type": "vm", "vmid": 4302, "position_x": 21.0, "position_y": 22.0},
        ],
    )

    layout = layout_repo.get_layout(session=fk_session, user_id=user_id)
    assert len(layout) == 1
    assert layout[0].vmid == 4302
    assert (layout[0].position_x, layout[0].position_y) == (21.0, 22.0)
    assert (
        layout_repo.get_node(
            session=fk_session, user_id=user_id, vmid=4301, node_type="vm"
        )
        is None
    )


def test_firewall_layout_skips_machine_deleted_with_existing_layout(
    fk_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 已有佈局列，機器被刪時佈局列連帶 CASCADE 掉：更新 0 列時只略過 A。

    ``_apply_node`` 更新舊佈局物件時，資料庫列已不存在，flush 會拋
    ``StaleDataError``（不是 IntegrityError）；若沒接住，整批回滾、回 500。
    """
    user_id = uuid.uuid4()
    # 外鍵開啟時 user_id 也必須真的存在。
    fk_session.add(
        User(
            id=user_id,
            email="layout-fk-b@example.com",
            hashed_password="x",
            is_active=True,
        )
    )
    resource_a = _add_resource(fk_session, 4311, user_id)
    _add_resource(fk_session, 4312, user_id)
    # 分段 commit，確保插入順序符合外鍵依賴（使用者 → 資源 → 佈局）。
    fk_session.commit()
    fk_session.add(
        layout_repo.FirewallLayout(
            user_id=user_id,
            vmid=4311,
            node_type="vm",
            position_x=1.0,
            position_y=2.0,
            created_at=NOW,
            updated_at=NOW,
        )
    )
    fk_session.commit()
    stale_layout_a = layout_repo.get_node(
        session=fk_session, user_id=user_id, vmid=4311, node_type="vm"
    )
    assert stale_layout_a is not None
    # 先把 A 的物件載入，避免刪除後重新放回時還要重新查庫。
    assert fk_session.get(Resource, 4311) is resource_a

    # 另一個交易先刪掉 A，佈局列隨外鍵 CASCADE 一起刪除。
    _delete_resource_via_second_connection(fk_session, 4311)
    # 重新把已載入的物件放回 identity map，模擬檢查時還拿到舊物件。
    fk_session.add(resource_a)
    fk_session.add(stale_layout_a)

    real_get_node = layout_repo.get_node
    seen_a = {"value": False}

    def stale_layout_for_a(**kwargs):  # type: ignore[no-untyped-def]
        if kwargs.get("vmid") == 4311 and not seen_a["value"]:
            seen_a["value"] = True
            # 檢查時還拿到刪除前的舊佈局物件。
            return stale_layout_a
        return real_get_node(**kwargs)

    monkeypatch.setattr(layout_repo, "get_node", stale_layout_for_a)

    layout_repo.upsert_layout_batch(
        session=fk_session,
        user_id=user_id,
        nodes=[
            {"node_type": "vm", "vmid": 4311, "position_x": 11.0, "position_y": 12.0},
            {"node_type": "vm", "vmid": 4312, "position_x": 21.0, "position_y": 22.0},
        ],
    )

    layout = layout_repo.get_layout(session=fk_session, user_id=user_id)
    assert len(layout) == 1
    assert layout[0].vmid == 4312
    assert (layout[0].position_x, layout[0].position_y) == (21.0, 22.0)
    assert (
        layout_repo.get_node(
            session=fk_session, user_id=user_id, vmid=4311, node_type="vm"
        )
        is None
    )


# ── user ───────────────────────────────────────────────────────────────────


def test_update_user_rejects_deleted_user_without_session_get() -> None:
    # 只提供寫入介面的 Session-like adapter（沒有 get）也要擋下已刪除帳號
    adapter = SimpleNamespace(add=lambda _obj: None)
    deleted_user = SimpleNamespace(deleted_at=NOW)
    with pytest.raises(NotFoundError):
        user_repo.update_user(
            session=adapter,  # type: ignore[arg-type]
            db_user=deleted_user,  # type: ignore[arg-type]
            user_in=UserUpdate(full_name="x"),
        )
