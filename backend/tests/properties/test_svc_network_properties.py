"""NAT 端口轉發與 IP 管理（``services/network/nat_service``、``ip_management_service``）的不變量。

配號與同步會碰 DB 與 Gateway；這裡把 repository 與 nginx 同步換成記憶體裡的
替身（``mock.patch``），只驗證服務層自己的規則，不連任何主機。
"""

from __future__ import annotations

import ipaddress
import itertools
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy.exc import IntegrityError

from app.core.config import settings as app_settings
from app.exceptions import BadRequestError, ProxmoxError
from app.repositories import nat_rule as nat_repo
from app.services.network import ip_management_service as ipm
from app.services.network import nat_service as nat
from app.services.network import nginx_gateway_service as nginx

protocols = st.sampled_from(["tcp", "udp"])
# 配號池放在保留 port 與 Gateway 自用 port 附近，才測得到排除規則
_INTERESTING = sorted(
    {
        *nat.RESERVED_PORTS,
        nat.GATEWAY_NGINX_STATUS_PORT,
        app_settings.WIREGUARD_ENDPOINT_PORT,
        app_settings.GATEWAY_NODE_EXPORTER_PORT,
        app_settings.GATEWAY_NGINX_EXPORTER_PORT,
        30000,
    }
)


@st.composite
def port_pools(draw: st.DrawFn) -> tuple[int, int, set[int]]:
    center = draw(st.sampled_from(_INTERESTING))
    start = max(1, center - draw(st.integers(0, 12)))
    end = min(65535, start + draw(st.integers(0, 30)))
    taken = draw(st.sets(st.integers(start, end), max_size=10))
    return start, end, taken


def _patch_pool(stack: ExitStack, pool: tuple[int, int] | None, taken: set[int]) -> None:
    stack.enter_context(mock.patch.object(ipm, "get_subnet_config", return_value=None))
    stack.enter_context(mock.patch.object(ipm, "get_forward_port_range", return_value=pool))
    stack.enter_context(
        mock.patch.object(
            nat_repo, "taken_external_ports", side_effect=lambda *_a, **_k: set(taken)
        )
    )
    stack.enter_context(
        mock.patch.object(
            nat_repo,
            "is_external_port_taken",
            side_effect=lambda _s, port, _proto: port in taken,
        )
    )


# 沒有 ``get`` 屬性的 session：_gateway_host_ports 不去查 Gateway 設定的 SSH port
_NO_DB = object()


@given(pool=port_pools(), protocol=protocols)
def test_precheck_count_matches_what_the_allocator_can_hand_out(
    pool: tuple[int, int, set[int]], protocol: str
) -> None:
    """開環境前預檢算出的「還能配幾個」與實際一個個配到用完的數量相同，
    配出的 port 都在池內、不重複、由小到大，而且每一個都過得了建立規則時的檢查。

    Regression: 7bf2b3e0 快速練習開環境前的預檢（count_free_external_ports）要與
    allocate_external_port 排除同一批 port；預檢多算的話，開到一半才配不到號，
    對外發布失敗。
    """
    start, end, taken = pool
    with ExitStack() as stack:
        _patch_pool(stack, (start, end), taken)
        free = nat.count_free_external_ports(_NO_DB, protocol)
        handed: list[int] = []
        while True:
            try:
                port = nat.allocate_external_port(
                    _NO_DB, protocol, exclude=frozenset(handed)
                )
            except BadRequestError:
                break
            assert port not in handed
            handed.append(port)
            # 建立規則時的檢查（保留 port、Gateway 自用 port、DB 已佔用）一定放行
            nat.check_port_available(port, protocol, _NO_DB)
            assert len(handed) <= end - start + 1
    assert free == len(handed)
    assert handed == sorted(handed)
    for port in handed:
        assert start <= port <= end
        assert port not in nat.RESERVED_PORTS
        assert port not in taken
        assert (port, protocol) not in nat._gateway_host_ports(_NO_DB)


@given(protocol=protocols)
def test_no_pool_means_no_count_and_no_allocation(protocol: str) -> None:
    """管理員沒設配號池：預檢回 None，配號直接拒絕。"""
    with ExitStack() as stack:
        _patch_pool(stack, None, set())
        assert nat.count_free_external_ports(_NO_DB, protocol) is None
        with pytest.raises(BadRequestError):
            nat.allocate_external_port(_NO_DB, protocol)


@given(port=st.integers(1, 65535), protocol=protocols)
def test_reserved_and_gateway_ports_are_always_refused(port: int, protocol: str) -> None:
    """PVE 保留 port 與 Gateway 自己在聽的 port 一律不能拿來轉發，不論 DB 有沒有人用。"""
    with ExitStack() as stack:
        _patch_pool(stack, (1, 65535), set())
        blocked = port in nat.RESERVED_PORTS or (port, protocol) in nat._gateway_host_ports(
            _NO_DB
        )
        if blocked:
            with pytest.raises(BadRequestError):
                nat.check_port_available(port, protocol, _NO_DB)
        else:
            nat.check_port_available(port, protocol, _NO_DB)


@given(
    port=st.one_of(st.sampled_from(_INTERESTING), st.integers(1, 65535)),
    protocol=st.from_regex(r"[a-z0-9-]{1,16}", fullmatch=True).filter(
        lambda p: p not in {"tcp", "udp"}
    ),
)
def test_other_protocols_can_never_be_forwarded(port: int, protocol: str) -> None:
    """schema 收得下的任何協定名稱，只要不是 tcp／udp 就不能轉發，不論 port 有沒有人用。

    Regression: H-013／H-017 sctp 比對不到 Gateway 自用 port（清單只有 tcp／udp），
    寫進 stream.conf 卻是 TCP 的 listen，讓全平台的 nginx reload 靜默失敗。
    """
    with ExitStack() as stack:
        _patch_pool(stack, (1, 65535), set())
        with pytest.raises(BadRequestError):
            nat.check_port_available(port, protocol, _NO_DB)
        with pytest.raises(BadRequestError):
            nat.allocate_external_port(_NO_DB, protocol)
        with pytest.raises(ProxmoxError):
            nginx.build_stream_config(
                [
                    SimpleNamespace(
                        vmid=101,
                        vm_ip="10.0.0.5",
                        external_port=port,
                        internal_port=80,
                        protocol=protocol,
                    )
                ]
            )


# ── DB 與 Gateway 的一致性 ────────────────────────────────────────────────

operations = st.lists(
    st.one_of(
        st.tuples(
            st.just("apply"),
            st.integers(40000, 40005),  # 對外 port，故意小範圍讓它撞號
            st.booleans(),  # 同步失敗
            st.booleans(),  # 與別的請求同時寫入（唯一約束擋下）
        ),
        st.tuples(
            st.just("remove"),
            st.sets(st.integers(0, 5), max_size=3),  # 要撤掉的規則（依目前清單位置）
            st.booleans(),
            st.just(False),
        ),
    ),
    max_size=12,
)


class _World:
    """DB 的轉發規則與最後一次成功同步到 Gateway 的規則。"""

    def __init__(self) -> None:
        self.db: list[SimpleNamespace] = []
        self.gateway: list[SimpleNamespace] = []
        self.fail_sync = False
        self.race = False
        self.ids = itertools.count(1)
        self.rollbacks = 0

    # 替身：nat_repo
    def list_rules(self, _session: object) -> list[SimpleNamespace]:
        return list(self.db)

    def is_taken(self, _session: object, port: int, protocol: str) -> bool:
        return any(r.external_port == port and r.protocol == protocol for r in self.db)

    def create_rule(self, _session: object, rule: object) -> SimpleNamespace:
        if self.race:
            raise IntegrityError(
                "INSERT",
                {},
                Exception(
                    'duplicate key value violates unique constraint '
                    '"uq_nat_rule_host_external_port_protocol"'
                ),
            )
        created = SimpleNamespace(
            id=next(self.ids),
            external_port=rule.external_port,  # type: ignore[attr-defined]
            protocol=rule.protocol,  # type: ignore[attr-defined]
        )
        self.db.append(created)
        return created

    def delete_rule(self, _session: object, rule: SimpleNamespace, **_kw: object) -> None:
        self.db = [r for r in self.db if r.id != rule.id]

    def delete_rules(self, _session: object, rules: list, **_kw: object) -> None:
        doomed = {r.id for r in rules}
        self.db = [r for r in self.db if r.id not in doomed]

    # 替身：nginx 同步（失敗時 Gateway 上的設定不變）
    def sync(self, _session: object, rules: list | None = None) -> None:
        if self.fail_sync:
            raise ProxmoxError("nginx -t failed")
        self.gateway = list(self.db if rules is None else rules)


@settings(max_examples=150)
@given(ops=operations)
def test_gateway_always_matches_the_database(ops: list[tuple]) -> None:
    """不論建立、撤除、同步失敗或撞號，每一步之後 Gateway 上轉發的規則都與 DB 相同。

    Regression: dd436ce3 撤除原本先刪 DB 再同步，同步失敗就留下「DB 查不到、
    Gateway 仍在轉發」的孤兒 port，既撤不掉、又會被重新配給別人。
    Regression: 3324ccdc 建立時同步失敗，規則留在 DB（實際沒生效），永久佔住那個
    對外 port，使用者重試只會收到「Port 已被佔用」。
    Regression: fbe2e92f 兩個請求同時配到同一個對外 port 時，唯一約束的
    IntegrityError 直接變成 500；現在轉成 BadRequestError（呼叫端換號重試）並先 rollback。
    """
    world = _World()
    session = SimpleNamespace(
        rollback=lambda: setattr(world, "rollbacks", world.rollbacks + 1),
        get=lambda *_a, **_k: SimpleNamespace(vmid=101),
    )
    with ExitStack() as stack:
        patch = stack.enter_context
        patch(mock.patch.object(nat_repo, "list_rules", side_effect=world.list_rules))
        patch(mock.patch.object(nat_repo, "is_external_port_taken", side_effect=world.is_taken))
        patch(mock.patch.object(nat_repo, "create_rule", side_effect=world.create_rule))
        patch(mock.patch.object(nat_repo, "delete_rule", side_effect=world.delete_rule))
        patch(mock.patch.object(nat_repo, "delete_rules", side_effect=world.delete_rules))
        patch(mock.patch.object(nginx, "lock_config_writes", return_value=None))
        patch(mock.patch.object(nat, "_sync_nginx_stream", side_effect=world.sync))
        patch(mock.patch.object(nat, "assert_publishable_vm_ip", return_value=None))
        expected_rollbacks = 0
        for kind, arg, fail, race in ops:
            world.fail_sync, world.race = fail, race
            before = list(world.db)
            rollbacks_before = world.rollbacks
            if kind == "apply":
                taken = world.is_taken(None, arg, "tcp")
                try:
                    created = nat.apply_nat_rule(session, 101, "10.0.0.5", arg, 22, "tcp")
                except BadRequestError:
                    # 已佔用（檢查或唯一約束擋下）：DB 不變。已佔用時在
                    # check_port_available 就擋下，不會 rollback；只有沒被
                    # 擋下、寫入撞到唯一約束的才要先 rollback 再轉 400。
                    assert taken or race
                    assert world.db == before
                    if race and not taken:
                        expected_rollbacks += 1
                        assert world.rollbacks == rollbacks_before + 1
                    else:
                        assert world.rollbacks == rollbacks_before
                except ProxmoxError:
                    assert fail
                    assert world.db == before
                    assert world.rollbacks == rollbacks_before
                else:
                    assert not (taken or race or fail)
                    assert created in world.db
                    assert world.rollbacks == rollbacks_before
            else:
                doomed = [world.db[i] for i in sorted(arg) if i < len(world.db)]
                try:
                    nat.remove_nat_rules(session, doomed)
                except ProxmoxError:
                    assert fail and doomed
                    assert world.db == before
                else:
                    assert not any(r in world.db for r in doomed)
                assert world.rollbacks == rollbacks_before
            assert [r.id for r in world.gateway] == [r.id for r in world.db]
        # rollback 的次數剛好等於「沒被 is_taken 擋下、寫入撞到唯一約束」
        # 的建立次數；只用 <= 的話拿掉 rollback 呼叫測試也不會變紅。
        assert world.rollbacks == expected_rollbacks


# ── 額外封鎖網段與實驗室子網 ──────────────────────────────────────────────

networks = st.builds(
    lambda addr, prefix: ipaddress.IPv4Network((addr, prefix), strict=False),
    st.integers(0, 2**32 - 1),
    st.integers(8, 30),
)
blocked_items = st.one_of(
    networks.map(str),
    networks.map(lambda n: f"  {n} "),
    st.builds(lambda a: str(ipaddress.IPv4Address(a)), st.integers(0, 2**32 - 1)),
    st.sampled_from(["mgmt-net", "+ipset_admin", "", "10.0.0.0/33", "fe80::/64"]),
)


@given(lab=networks, blocked=st.lists(blocked_items, max_size=6))
def test_first_overlapping_blocked_subnet_is_reported(
    lab: ipaddress.IPv4Network, blocked: list[str]
) -> None:
    """回報的是清單中第一個與實驗室子網重疊的 IPv4 網段（去掉前後空白）；
    在它之前的都不重疊；PVE alias／ipset 名稱、IPv6 等比不了的項目一律放行。

    Regression: 19fd61fa 額外封鎖網段會變成每台機器排在網關 ACCEPT 前面的 out-DROP，
    跟實驗室子網重疊時機器連閘道、DNS、其他機器都被自己擋掉，所以存設定時要擋下。
    """

    def overlaps(item: str) -> bool:
        try:
            return ipaddress.IPv4Network(item.strip(), strict=False).overlaps(lab)
        except ValueError:
            return False

    found = ipm.blocked_subnet_overlapping(lab, blocked)
    first = next((item.strip() for item in blocked if overlaps(item)), None)
    assert found == first
    if found is not None:
        assert found in [item.strip() for item in blocked]


@given(lab=networks, blocked=st.lists(blocked_items, max_size=6), data=st.data())
def test_whether_anything_overlaps_does_not_depend_on_order(
    lab: ipaddress.IPv4Network, blocked: list[str], data: st.DataObject
) -> None:
    """有沒有重疊與清單順序無關；實驗室子網本身、它的子網段與超網段一定算重疊。"""
    shuffled = data.draw(st.permutations(blocked))
    assert (ipm.blocked_subnet_overlapping(lab, blocked) is None) == (
        ipm.blocked_subnet_overlapping(lab, shuffled) is None
    )
    assert ipm.blocked_subnet_overlapping(lab, [*blocked, str(lab)]) is not None
    assert ipm.blocked_subnet_overlapping(lab, [str(lab.supernet())]) is not None
    sub = next(lab.subnets(prefixlen_diff=1))
    assert ipm.blocked_subnet_overlapping(lab, [str(sub)]) == str(sub)
