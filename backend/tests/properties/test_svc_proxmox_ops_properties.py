"""PVE 操作層（``infrastructure/proxmox/operations``）裡純判斷的不變量。

只測吃 config／清單、回傳值的函式；列節點儲存區那一支換成替身。
"""

from __future__ import annotations

import ipaddress
import string
from typing import Any
from unittest import mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from app.exceptions import BadRequestError, ProxmoxError
from app.infrastructure.proxmox import operations as ops

# ── 主磁碟 ────────────────────────────────────────────────────────────────

DISK_KEYS = ["scsi0", "scsi1", "virtio0", "virtio1", "sata0", "sata1", "ide0", "ide2", "efidisk0"]
disk_values = st.sampled_from(
    [
        "local-lvm:vm-101-disk-0,size=32G",
        "ceph:vm-101-disk-1,size=8G",
        "local:iso/win.iso,media=cdrom",
        "local:cloudinit:vm-101-userdata,format=raw",
        "",
        None,
    ]
)
boot_orders = st.lists(
    st.sampled_from([*DISK_KEYS, "net0"]), unique=True, max_size=4
)
qemu_configs = st.dictionaries(st.sampled_from(DISK_KEYS), disk_values, max_size=6).flatmap(
    lambda disks: st.builds(
        lambda bootdisk, order: {
            **disks,
            **({"bootdisk": bootdisk} if bootdisk else {}),
            **({"boot": "order=" + ";".join(order)} if order else {}),
        },
        st.sampled_from([None, "", *DISK_KEYS]),
        boot_orders,
    )
)


def _is_bootable(value: Any) -> bool:
    return bool(value) and "media=cdrom" not in str(value).lower() and "cloudinit" not in str(value).lower()


@given(config=qemu_configs)
def test_boot_disk_comes_from_the_config_never_a_guess(config: dict[str, Any]) -> None:
    """開機磁碟一定是 config 裡真的有設定的那一顆：先依 ``boot`` 的 order=，
    再看 bootdisk，最後依 scsi0 → virtio0 → sata0 → ide0；光碟與 cloud-init
    磁碟不算，一顆都沒有就回 None，不猜 scsi0。

    Regression: a7d9fd19 規格調整把磁碟寫死成 scsi0，開機磁碟在 sata0／ide0／virtio0
    的機器（Windows 沒裝 VirtIO 驅動時常見）讀不到大小、resize 時 PVE 也找不到磁碟。
    """
    import re

    found = ops.qemu_boot_disk(config)
    expected_key: str | None = None
    boot = str(config.get("boot") or "")
    if "order=" in boot:
        order = boot.split("order=", 1)[1].split(",")[0].split(";")
        for key in order:
            if re.fullmatch(r"(scsi|virtio|sata|ide|nvme)\d{1,2}", key) and _is_bootable(
                config.get(key)
            ):
                expected_key = key
                break
    if expected_key is None:
        bootdisk = config.get("bootdisk")
        if bootdisk and _is_bootable(config.get(bootdisk)):
            expected_key = bootdisk
    if expected_key is None:
        for key in ("scsi0", "virtio0", "sata0", "ide0"):
            if _is_bootable(config.get(key)):
                expected_key = key
                break
    if expected_key is None:
        assert found is None
    else:
        assert found == (expected_key, str(config[expected_key]))
    # main_disk 對 VM 走同一套判斷
    assert ops.main_disk(config, "qemu") == found


@given(config=qemu_configs, rootfs=disk_values)
def test_lxc_main_disk_is_always_rootfs(config: dict[str, Any], rootfs: str | None) -> None:
    """LXC 的主磁碟只看 rootfs；VM 的磁碟欄位對它沒有影響。"""
    merged = {**config, "rootfs": rootfs}
    expected = ("rootfs", str(rootfs)) if rootfs else None
    assert ops.main_disk(merged, "lxc") == expected


# ── 快照名稱 ──────────────────────────────────────────────────────────────


@given(name=st.text(max_size=45) | st.from_regex(r"[A-Za-z][A-Za-z0-9_.\-/]{0,44}", fullmatch=True))
def test_accepted_snapshot_names_cannot_escape_the_url_path(name: str) -> None:
    """通過驗證的快照名稱只含英數、底線、連字號，2～40 字、字母開頭；
    任何含 ``.`` 或 ``/`` 的名稱一律擋下。

    Regression: 3c4c25ac 快照名稱會變成 URL 路徑片段，requests 會消去 dot segment，
    ``snapname=".."`` 讓 DELETE .../snapshot/.. 變成刪掉整台機器。
    """
    try:
        ops._validate_snapname(name)
    except BadRequestError:
        assert not (
            2 <= len(name) <= 40
            and name[0] in string.ascii_letters
            and set(name) <= set(string.ascii_letters + string.digits + "_-")
        )
        return
    assert 2 <= len(name) <= 40
    assert name[0] in string.ascii_letters
    assert set(name) <= set(string.ascii_letters + string.digits + "_-")
    assert "." not in name and "/" not in name


@pytest.mark.parametrize("name", ["..", ".", "a/../b", "../x", "snap\n", None, 3, "a"])
def test_path_tricks_and_non_strings_are_rejected(name: object) -> None:
    """dot segment、斜線、換行、非字串、太短的名稱都擋下。"""
    with pytest.raises(BadRequestError):
        ops._validate_snapname(name)


# ── Guest agent 回報的 IPv4 ───────────────────────────────────────────────

ipv4_ints = st.integers(0, 2**32 - 1)


@given(value=ipv4_ints, pad=st.sampled_from(["", " ", "\t", "  "]))
def test_usable_ipv4_rejects_special_purpose_ranges(value: int, pad: str) -> None:
    """loopback、link-local、0.0.0.0、multicast、240/4 保留段一律不可用；前後空白不影響。

    Regression: dd436ce3 原本用字串前綴比對（127.、169.254.、0.0.0.0），擋不掉
    multicast 與保留段。
    """
    addr = ipaddress.IPv4Address(value)
    usable = ops._is_usable_ipv4(f"{pad}{addr}{pad}")
    if (
        addr in ipaddress.IPv4Network("127.0.0.0/8")
        or addr in ipaddress.IPv4Network("169.254.0.0/16")
        or addr in ipaddress.IPv4Network("224.0.0.0/4")
        or addr in ipaddress.IPv4Network("240.0.0.0/4")
        or value == 0
    ):
        assert not usable
    if addr in ipaddress.IPv4Network("10.0.0.0/8") or addr in ipaddress.IPv4Network(
        "192.168.0.0/16"
    ):
        assert usable


@given(text=st.text(max_size=20))
def test_usable_ipv4_only_accepts_plain_dotted_quads(text: str) -> None:
    """可用的一定是單純的 IPv4 位址字串（不含遮罩、不是 IPv6），解析不了就不可用。"""
    if ops._is_usable_ipv4(text):
        ipaddress.IPv4Address(text.strip())
        assert "/" not in text and ":" not in text


@given(value=st.integers(1, 2**24 - 1))
def test_this_network_block_is_never_usable(value: int) -> None:
    """0.0.0.0/8（RFC 1122「this network」）的位址都不能拿來連線。

    函式說明寫「改用 ipaddress 實際解析：字串前綴比對擋不掉 ``0.0.0.1``……」，
    但 ``ipaddress`` 的 ``is_unspecified`` 只涵蓋 0.0.0.0、``is_reserved`` 只涵蓋
    240/4，0.0.0.1 等位址仍回 True，會被當成機器 IP 寫進防火牆、發布與連線資訊。
    最小反例：``_is_usable_ipv4("0.0.0.1") is True``。
    """
    assert not ops._is_usable_ipv4(str(ipaddress.IPv4Address(value)))


# ── 多連線同一 VMID ───────────────────────────────────────────────────────


@given(
    matches=st.lists(
        st.fixed_dictionaries({"vmid": st.just(101), "node": st.sampled_from(["a", "b", "c"])}),
        max_size=4,
    )
)
def test_single_match_never_guesses(matches: list[dict]) -> None:
    """同一個 VMID 出現在多個 PVE 連線時拒絕猜（拋 ProxmoxError），一筆回那一筆，沒有回 None。"""
    if len(matches) > 1:
        with pytest.raises(ProxmoxError):
            ops._single_match(matches, 101)
    else:
        assert ops._single_match(matches, 101) == (matches[0] if matches else None)


# ── 儲存區挑選 ────────────────────────────────────────────────────────────

flag_values = st.sampled_from([None, 0, 1, "0", "1", True, False, "true", "false"])
storages = st.lists(
    st.fixed_dictionaries(
        {"storage": st.sampled_from(["local", "local-lvm", "ceph", "nfs", "zfs"])},
        optional={
            "enabled": flag_values,
            "disable": flag_values,
            "active": flag_values,
            "status": st.sampled_from(["available", "disabled"]),
            "content": st.sampled_from(
                ["", "images", "rootdir", "images,rootdir", " images , iso ", "iso,backup"]
            ),
        },
    ),
    max_size=6,
)


def _usable(storage: dict, content: str) -> bool:
    return (
        ops._storage_is_enabled(storage)
        and ops._storage_is_active(storage)
        and ops._storage_supports_content(storage, content)
    )


@given(
    node_storages=storages,
    requested=st.sampled_from([None, "", "local", "local-lvm", "ceph", "missing"]),
    content=st.sampled_from(["images", "rootdir"]),
)
def test_resolved_storage_is_always_usable(
    node_storages: list[dict], requested: str | None, content: str
) -> None:
    """挑出來的儲存區一定啟用、在線、能放這種內容；要求的那個可用就用它；都不行才拋錯。"""
    # 沒有受管紀錄時退回 PVE 清單第一個相容的；受管篩選另有單元測試
    # 每個範例都換一份假清單：清掉 resolve_target_storage 的即時清單
    # 快取，免得前一個範例的清單被當成命中。
    ops._node_storage_cache.clear()
    with (
        mock.patch.object(ops, "list_node_storages", return_value=node_storages),
        mock.patch.object(
            ops, "_managed_enabled_storage_names", return_value=None
        ),
    ):
        try:
            chosen = ops.resolve_target_storage("pve1", requested, required_content=content)  # type: ignore[arg-type]
        except BadRequestError:
            assert not any(_usable(s, content) for s in node_storages)
            return
    usable_names = [s["storage"] for s in node_storages if _usable(s, content)]
    assert chosen in usable_names
    if requested and requested in usable_names:
        assert chosen == requested
    else:
        assert chosen == usable_names[0]


@given(
    content=st.sampled_from(["", "images", "rootdir", "images,rootdir", " images , iso "]),
    required=st.sampled_from(["images", "rootdir", "iso", "backup"]),
)
def test_content_list_parsing_ignores_spaces(content: str, required: str) -> None:
    """content 清單以逗號分隔、忽略空白；沒寫 content 視為什麼都能放。"""
    parts = {p.strip() for p in content.split(",") if p.strip()}
    assert ops._storage_supports_content({"content": content}, required) == (
        not parts or required in parts
    )
