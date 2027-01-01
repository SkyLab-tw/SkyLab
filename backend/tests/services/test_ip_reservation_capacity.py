"""reserve_ips 的容量判斷與大網段效能回歸測試。

reserve_ips 以前會先把整個 CIDR 的空位全部展開成 list；/8 會建出
一千多萬個字串。改成惰性走訪後，空位足夠時找到就停，空位不足時
走完整個網段，len(available) 才會是真實剩餘數。
"""

import time

import pytest
from sqlmodel import Session

from app.models import IpAllocation, SubnetConfig
from app.services.network import ip_management_service
from tests.utils.sqlite import sqlite_engine


@pytest.fixture
def ip_db():
    engine = sqlite_engine()
    with Session(engine) as session:
        yield session
    engine.dispose()


def _subnet(session: Session, cidr: str, gateway: str, gateway_vm_ip: str) -> None:
    session.add(
        SubnetConfig(
            id=1,
            cidr=cidr,
            gateway=gateway,
            bridge_name="vmbr0",
            gateway_vm_ip=gateway_vm_ip,
        )
    )


def _keys(count: int) -> list[str]:
    return [f"quick:capacity:node{i}" for i in range(count)]


def test_reserve_on_a_huge_subnet_does_not_enumerate_every_host(
    ip_db: Session,
) -> None:
    _subnet(ip_db, "10.0.0.0/8", "10.0.0.1", "10.0.0.2")
    ip_db.add_all(
        [
            IpAllocation(ip_address="10.0.0.1", purpose="subnet_gateway"),
            IpAllocation(ip_address="10.0.0.2", purpose="gateway_vm"),
        ]
    )
    ip_db.commit()

    started = time.perf_counter()
    result = ip_management_service.reserve_ips(
        ip_db, teaching_class_id=None, reservation_keys=_keys(5)
    )
    elapsed = time.perf_counter() - started

    assert sorted(result.values()) == [f"10.0.0.{n}" for n in range(3, 8)]
    # 展開 /8 的一千六百多萬個 host 要好幾秒；惰性走訪只看前幾個。
    assert elapsed < 1.0
