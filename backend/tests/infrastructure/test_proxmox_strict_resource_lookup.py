"""嚴格的機器查詢：有連線列不出清單時不能把「找不到」當成「機器已刪除」。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.exceptions import NotFoundError, ProxmoxError
from app.infrastructure.proxmox import operations
from tests.utils.pve_cluster import FakeClusterApi


def _vm(vmid: object, node: str, pool: str = "skylab") -> dict:
    return {"vmid": vmid, "node": node, "type": "qemu", "pool": pool}


def _api(vms: list[dict] | Exception | FakeClusterApi) -> FakeClusterApi:
    return vms if isinstance(vms, FakeClusterApi) else FakeClusterApi(vms)


@pytest.fixture
def pool_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        operations,
        "get_proxmox_settings",
        lambda _key: SimpleNamespace(pool_name="skylab"),
    )


_Clients = dict[int | None, list[dict] | Exception | FakeClusterApi]


def _connections(
    monkeypatch: pytest.MonkeyPatch,
    clients: _Clients,
    *,
    disabled: _Clients | None = None,
) -> None:
    everything = {**clients, **(disabled or {})}
    monkeypatch.setattr(operations, "_connection_keys", lambda: list(clients))
    monkeypatch.setattr(
        operations,
        "_registered_connection_ids",
        lambda: [key for key in everything if key is not None],
    )
    monkeypatch.setattr(
        operations, "get_proxmox_api", lambda key: _api(everything[key])
    )


# --- list_connection_vms / find_vmid_on_connections --------------------------


def test_list_connection_vms_returns_raw_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    vms = [_vm(100, "a", pool="other")]
    monkeypatch.setattr(operations, "get_proxmox_api", lambda key: _api(vms))
    assert operations.list_connection_vms(3) == vms


def test_find_vmid_on_connections_ignores_pool_and_skips_bad_vmids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients = {
        1: [_vm(None, "a"), _vm("oops", "a"), _vm(101, "a")],
        2: [_vm("200", "b", pool="elsewhere")],
    }
    monkeypatch.setattr(operations, "get_proxmox_api", lambda key: _api(clients[key]))

    hit = operations.find_vmid_on_connections(200, [1, 2])
    assert hit is not None
    assert hit[0] == 2
    assert hit[1]["node"] == "b"
    assert operations.find_vmid_on_connections(999, [1, 2]) is None


def test_find_vmid_on_connections_raises_when_any_connection_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients: dict[int, list[dict] | Exception] = {
        1: [_vm(101, "a")],
        2: RuntimeError("connection refused"),
    }
    monkeypatch.setattr(operations, "get_proxmox_api", lambda key: _api(clients[key]))

    with pytest.raises(ProxmoxError) as exc_info:
        operations.find_vmid_on_connections(999, [1, 2])
    assert "2" in exc_info.value.message


def test_find_vmid_on_connections_hides_underlying_detail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clients: dict[int, list[dict] | Exception] = {
        1: [_vm(101, "a")],
        2: RuntimeError("TCP connection failed for pve1 (192.168.10.11)"),
    }
    monkeypatch.setattr(operations, "get_proxmox_api", lambda key: _api(clients[key]))

    with pytest.raises(ProxmoxError) as exc_info:
        operations.find_vmid_on_connections(999, [1, 2])
    assert "192.168.10.11" not in exc_info.value.message
    assert "pve1" not in exc_info.value.message


def test_find_vmid_on_connections_refuses_when_the_account_cannot_see_the_vm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PVE 不列帳號看不到的機器；清單上沒有不代表不存在。"""
    api = FakeClusterApi([_vm(101, "a")], hidden_vmids=[205])
    monkeypatch.setattr(operations, "get_proxmox_api", lambda _key: api)

    # 底層訊息只寫 log，對外訊息不帶 PVE 的回覆原文
    with pytest.raises(ProxmoxError) as exc_info:
        operations.find_vmid_on_connections(205, [1])
    assert "205" in exc_info.value.message
    assert "already in use" not in exc_info.value.message
    assert operations.find_vmid_on_connections(206, [1]) is None


@pytest.mark.parametrize(
    "refusal",
    [
        "guest ID 205 was used before\n",
        "guest ID 205 is below the lower boundary 1000 of the next-id range\n",
        "guest ID 205 is not below the upper boundary 200 of the next-id range\n",
    ],
)
def test_find_vmid_on_connections_accepts_a_free_vmid_the_datacenter_reserves(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    """next-id 設定不准再用的號碼現在沒有機器，機器確實已經刪掉了。"""
    api = FakeClusterApi([], refuse_free_vmid=refusal)
    monkeypatch.setattr(operations, "get_proxmox_api", lambda _key: api)
    assert operations.find_vmid_on_connections(205, [1]) is None


# --- find_resource(strict=True) ----------------------------------------------


def test_find_resource_strict_finds_vm_in_own_pool(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    _connections(
        monkeypatch,
        {1: [_vm(480, "a")], 2: [_vm(481, "b", pool="other")]},
    )
    assert operations.find_resource(480, strict=True)["node"] == "a"
    # 每個連線都確認沒有這個 VMID，才是真的不在了
    with pytest.raises(NotFoundError):
        operations.find_resource(999, strict=True)


def test_find_resource_strict_does_not_call_a_vm_outside_its_pool_gone(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    """改了 pool_name、或機器被移出 pool：機器還在，只有一條連線時也一樣。"""
    _connections(monkeypatch, {1: [_vm(481, "b", pool="other")]})
    with pytest.raises(operations.ProxmoxConnectionUnavailableError):
        operations.find_resource(481, strict=True)
    # 非嚴格模式維持原本行為
    with pytest.raises(NotFoundError):
        operations.find_resource(481)


def test_find_resource_strict_asks_disabled_connections(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    _connections(monkeypatch, {1: [_vm(480, "a")]}, disabled={2: [_vm(481, "b")]})
    with pytest.raises(operations.ProxmoxConnectionUnavailableError, match="disabled"):
        operations.find_resource(481, strict=True)
    # 停用的連線也確認沒有，才能說機器不在了
    with pytest.raises(NotFoundError):
        operations.find_resource(999, strict=True)
    assert operations.find_resource(480, strict=True)["node"] == "a"


def test_find_resource_strict_refuses_notfound_when_a_disabled_connection_is_down(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    _connections(
        monkeypatch, {1: [_vm(480, "a")]}, disabled={2: RuntimeError("powered off")}
    )
    with pytest.raises(operations.ProxmoxConnectionUnavailableError):
        operations.find_resource(999, strict=True)
    assert operations.find_resource(480, strict=True)["node"] == "a"


def test_find_resource_strict_refuses_notfound_when_the_account_lost_its_rights(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    _connections(
        monkeypatch, {1: FakeClusterApi([_vm(480, "a")], hidden_vmids=[480])}
    )
    with pytest.raises(operations.ProxmoxConnectionUnavailableError):
        operations.find_resource(480, strict=True)


def test_find_resource_strict_refuses_notfound_when_connections_are_unreadable(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    """讀不到有哪些連線時不能當成沒有別的連線。"""
    _connections(monkeypatch, {1: [_vm(480, "a")]})

    def _database_down() -> list[int]:
        raise RuntimeError("database is down")

    monkeypatch.setattr(operations, "_registered_connection_ids", _database_down)
    with pytest.raises(operations.ProxmoxConnectionUnavailableError):
        operations.find_resource(999, strict=True)


def test_find_resource_strict_without_any_registered_connection(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    """還沒有連線資料時只問預設連線（``_connection_keys`` 回 ``[None]``）。"""
    _connections(monkeypatch, {None: [_vm(480, "a")]})
    with pytest.raises(NotFoundError):
        operations.find_resource(999, strict=True)


def test_find_resource_strict_refuses_notfound_when_a_connection_is_down(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    _connections(
        monkeypatch,
        {1: [_vm(480, "a")], 2: RuntimeError("timeout")},
    )
    # 找得到就照常回傳
    assert operations.find_resource(480, strict=True)["node"] == "a"
    # 找不到但連線 2 列不出來：不能判定為已刪除
    with pytest.raises(operations.ProxmoxConnectionUnavailableError) as exc_info:
        operations.find_resource(999, strict=True)
    assert "[2]" in exc_info.value.message
    # 非嚴格模式維持原本行為
    with pytest.raises(NotFoundError):
        operations.find_resource(999)


def test_find_resource_strict_all_connections_down(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    _connections(monkeypatch, {1: RuntimeError("down"), 2: RuntimeError("down")})
    with pytest.raises(operations.ProxmoxConnectionUnavailableError):
        operations.find_resource(480, strict=True)


def test_find_resource_strict_refuses_duplicate_vmid(
    monkeypatch: pytest.MonkeyPatch, pool_settings: None
) -> None:
    _connections(monkeypatch, {1: [_vm(480, "a")], 2: [_vm(480, "b")]})
    with pytest.raises(ProxmoxError) as exc_info:
        operations.find_resource(480, strict=True)
    # VMID 重複不是連線問題：排程器不能把它當成「略過這一輪」
    assert not isinstance(
        exc_info.value, operations.ProxmoxConnectionUnavailableError
    )


def test_connection_unavailable_error_is_a_proxmox_error() -> None:
    assert issubclass(operations.ProxmoxConnectionUnavailableError, ProxmoxError)
