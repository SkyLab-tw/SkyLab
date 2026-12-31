"""清單型 PVE 工具的結果不能再被 compact_tool_result 從尾端截掉。

原本 get_resources／get_storage 把整份清單一次回傳，超過 8 KB 的部分由
compact_tool_result 砍掉並標 truncated：19 台以上的叢集，模型只看得到前 18 台，
「全部資源有沒有異常」永遠答不完整。現在工具自己統計、排序、分頁。
"""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.ai.adherence_check import check_adherence as real_check_adherence
from app.ai.pve_log import chat as pve_chat_module
from app.ai.pve_log import collector
from app.ai.pve_log.history import (
    MAX_TOOL_RESULT_CHARS,
    compact_tool_result,
    merge_pve_messages,
)
from app.ai.pve_log.tool_pages import ToolArgumentError, table_page

_GB = 1024**3


def _chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _records(result: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(zip(result["columns"], row, strict=True)) for row in result["rows"]]


def _guest(index: int, *, nodes: int = 9, status: str | None = None) -> dict[str, Any]:
    running = index % 3 != 0
    return {
        "vmid": 1000 + index,
        "name": f"student-{index:03d}-web",
        "type": "qemu" if index % 2 else "lxc",
        "node": f"pve-node{index % nodes + 1}",
        "status": status or ("running" if running else "stopped"),
        # PVE 回的是很長的浮點數；index 越大 CPU 越高，方便驗證排序
        "cpu": index / 1000 + 0.000123456789 if running else 0,
        "maxcpu": 2,
        "mem": (index % 7 + 1) * _GB // 2 if running else 0,
        "maxmem": 4 * _GB,
        "disk": (index % 5) * 3 * _GB,
        "maxdisk": 32 * _GB,
        "netin": 123456789 + index,
        "netout": 987654321 + index,
        "uptime": 86400 + index if running else 0,
        "template": 0,
    }


def _resource_context(guests: list[dict[str, Any]]) -> collector.PveToolContext:
    proxmox = SimpleNamespace(
        cluster=SimpleNamespace(resources=SimpleNamespace(get=lambda **_kw: guests))
    )
    return collector.PveToolContext(proxmox=proxmox)


def _node_context(nodes: int, *, reverse: bool = False) -> collector.PveToolContext:
    items = [
        {
            "node": f"pve-node{index + 1:03d}",
            "status": "online",
            "cpu": index / 1000,
            "maxcpu": 8,
            "mem": index * _GB,
            "maxmem": 64 * _GB,
            "disk": index * 2 * _GB,
            "maxdisk": 1024 * _GB,
            "uptime": 86400 + index,
        }
        for index in range(nodes)
    ]
    if reverse:
        items.reverse()
    return collector.PveToolContext(
        proxmox=SimpleNamespace(nodes=SimpleNamespace(get=lambda: items))
    )


class _StorageNodes:
    def __init__(self, nodes: int, storages: int) -> None:
        self._names = [f"pve-node{index + 1}" for index in range(nodes)]
        self._storages = storages

    def get(self) -> list[dict[str, Any]]:
        return [{"node": name, "status": "online"} for name in self._names]

    def __call__(self, node: str) -> Any:
        position = self._names.index(node)
        items = [
            {
                "storage": f"store-{index}",
                "type": "lvmthin" if index < 2 else "nfs",
                "content": "images,rootdir" if index < 2 else "backup,iso,vztmpl",
                "avail": (100 - position - index) * _GB,
                "used": (position + index) * _GB,
                "total": 100 * _GB,
                "active": 1,
                "shared": 0 if index < 2 else 1,
            }
            for index in range(self._storages)
        ]
        return SimpleNamespace(storage=SimpleNamespace(get=lambda: items))


def _storage_context(nodes: int, storages: int) -> collector.PveToolContext:
    return collector.PveToolContext(
        proxmox=SimpleNamespace(nodes=_StorageNodes(nodes, storages))
    )


def _fresh_storage_context(rows: list[dict[str, Any]]) -> collector.PveToolContext:
    """Build a fresh collection whose node and storage order is the input order."""
    node_names = list(dict.fromkeys(row["node"] for row in rows))

    class Nodes:
        def get(self) -> list[dict[str, str]]:
            return [{"node": name} for name in node_names]

        def __call__(self, node: str) -> Any:
            items = [row for row in rows if row["node"] == node]
            return SimpleNamespace(
                storage=SimpleNamespace(get=lambda: items)
            )

    return collector.PveToolContext(proxmox=SimpleNamespace(nodes=Nodes()))


def _storage_row(node: str, storage: str) -> dict[str, Any]:
    return {
        "node": node,
        "storage": storage,
        "type": "nfs",
        "content": "images",
        "avail": 1,
        "used": 1,
        "total": 2,
        "active": 1,
        "shared": 1,
    }


@pytest.fixture(autouse=True)
def _fast_collector(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector.settings, "collector_retry_attempts", 1)
    monkeypatch.setattr(collector.settings, "collector_retry_backoff", 0)
    monkeypatch.setattr(collector.settings, "collector_max_workers", 4)


# ---------------------------------------------------------------------------
# get_resources
# ---------------------------------------------------------------------------


def test_large_cluster_statistics_cover_every_guest_without_truncation() -> None:
    context = _resource_context([_guest(index) for index in range(300)])

    result = pve_chat_module._execute_tool_sync(context, "get_resources", {})

    # 進得了上限，compact_tool_result 原樣放行，沒有 truncated
    assert _chars(result) <= MAX_TOOL_RESULT_CHARS
    assert compact_tool_result(result) is result
    assert "truncated" not in result
    assert "error" not in result
    # 統計涵蓋全部 300 台，不是只有這一頁
    assert result["total"] == 300
    assert result["by_status"] == {"running": 200, "stopped": 100}
    assert result["by_type"] == {"lxc": 150, "qemu": 150}
    assert len(result["by_node"]) == 9
    assert sum(sum(counts.values()) for counts in result["by_node"].values()) == 300
    # 這一頁是哪一段、後面還有沒有，都寫明
    assert result["offset"] == 0
    assert result["returned"] == len(result["rows"]) == 20
    assert result["next_offset"] == 20
    assert [item["vmid"] for item in _records(result)] == list(range(1000, 1020))


def test_resource_pages_cover_every_guest_exactly_once() -> None:
    context = _resource_context([_guest(index) for index in reversed(range(300))])

    seen: list[int] = []
    pages = 0
    offset: int | None = 0
    while offset is not None:
        page = context.execute("get_resources", {"limit": 500, "offset": offset})
        assert _chars(page) <= MAX_TOOL_RESULT_CHARS
        assert compact_tool_result(page) is page
        assert page["offset"] == offset
        assert page["returned"] == len(page["rows"]) > 0
        seen.extend(item["vmid"] for item in _records(page))
        offset = page["next_offset"]
        pages += 1

    # limit 再大也只裝得下一頁的量；翻完剛好每台一次，依 vmid 排好
    assert pages > 1
    assert seen == list(range(1000, 1300))


def test_ranking_is_sorted_by_the_tool_before_paging() -> None:
    context = _resource_context([_guest(index) for index in range(300)])

    top = context.execute("get_resources", {"sort_by": "cpu_usage", "limit": 5})
    assert (top["sort_by"], top["order"]) == ("cpu_usage", "desc")
    # 3 的倍數是關機的（CPU 0），所以 1297、1294 不在前五名
    assert [item["vmid"] for item in _records(top)] == [1299, 1298, 1296, 1295, 1293]
    assert top["total"] == 300
    assert top["next_offset"] == 5
    # 使用率照原本的四位小數，不把 PVE 的長浮點數原樣塞進每一列
    assert _records(top)[0]["cpu_usage"] == 0.2991

    lowest = context.execute(
        "get_resources",
        {"sort_by": "cpu_usage", "order": "asc", "limit": 3, "status": "running"},
    )
    assert [item["vmid"] for item in _records(lowest)] == [1001, 1002, 1004]

    by_name = context.execute("get_resources", {"sort_by": "name", "limit": 2})
    assert (by_name["sort_by"], by_name["order"]) == ("name", "asc")
    assert [item["vmid"] for item in _records(by_name)] == [1000, 1001]


def test_sorting_by_uptime_keeps_stopped_guests_last() -> None:
    context = _resource_context([_guest(index) for index in range(9)])

    result = context.execute("get_resources", {"sort_by": "uptime_seconds"})

    records = _records(result)
    assert [item["vmid"] for item in records[:3]] == [1008, 1007, 1005]
    assert [item["uptime_seconds"] for item in records[-3:]] == [None, None, None]
    assert [item["vmid"] for item in records[-3:]] == [1000, 1003, 1006]


def test_unusual_status_past_the_old_cutoff_is_counted_and_filterable() -> None:
    # 兩台狀態不明的機器排在 PVE 回傳清單的最後面：以前在 8 KB 之外，模型看不到
    guests = [_guest(index) for index in range(300)]
    guests += [_guest(300, status="unknown"), _guest(301, status="unknown")]
    context = _resource_context(guests)

    overview = context.execute("get_resources", {})
    assert overview["total"] == 302
    assert overview["by_status"] == {"running": 200, "stopped": 100, "unknown": 2}

    unusual = context.execute("get_resources", {"status": "unknown"})
    assert unusual["total"] == 2
    assert unusual["next_offset"] is None
    assert [item["vmid"] for item in _records(unusual)] == [1300, 1301]
    assert {item["status"] for item in _records(unusual)} == {"unknown"}


def test_statistics_only_request_returns_no_rows() -> None:
    context = _resource_context([_guest(index) for index in range(40)])

    result = context.execute("get_resources", {"limit": 0})

    assert result["rows"] == []
    assert result["returned"] == 0
    assert result["total"] == 40
    assert result["next_offset"] is None
    assert sum(result["by_status"].values()) == 40


def test_zero_row_table_page_does_not_offer_a_repeated_offset() -> None:
    result = table_page(
        [{"id": 1}, {"id": 2}],
        ("id",),
        {"limit": 0, "offset": 1},
        statistics={"by_status": {"running": 2}},
    )

    assert result["rows"] == []
    assert result["next_offset"] is None


def test_qemu_zero_disk_is_unknown_but_lxc_zero_is_a_real_zero() -> None:
    # PVE 對 qemu 的 disk 固定回 0，那是未知不是真的沒用磁碟；
    # LXC 的 0 則是真的 0，不可一視同仁。
    qemu = collector._collect_resource_summary(
        {
            "vmid": 101,
            "name": "vm",
            "type": "qemu",
            "node": "pve",
            "status": "running",
            "disk": 0,
            "maxdisk": 32 * _GB,
        }
    )
    assert qemu.disk_used_bytes is None
    assert qemu.disk_used_pct is None
    assert qemu.disk_total_bytes == 32 * _GB

    lxc = collector._collect_resource_summary(
        {
            "vmid": 102,
            "name": "ct",
            "type": "lxc",
            "node": "pve",
            "status": "running",
            "disk": 0,
            "maxdisk": 32 * _GB,
        }
    )
    assert lxc.disk_used_bytes == 0
    assert lxc.disk_used_pct == 0.0

    used_qemu = collector._collect_resource_summary(
        {
            "vmid": 103,
            "name": "vm2",
            "type": "qemu",
            "node": "pve",
            "status": "running",
            "disk": 3 * _GB,
            "maxdisk": 32 * _GB,
        }
    )
    assert used_qemu.disk_used_bytes == 3 * _GB
    assert used_qemu.disk_used_pct == 0.0938


def test_small_cluster_fits_one_page_with_the_useful_columns() -> None:
    context = _resource_context([_guest(index) for index in range(12)])

    result = context.execute("get_resources", {})

    assert result["total"] == result["returned"] == 12
    assert result["next_offset"] is None
    assert result["columns"] == [
        "vmid",
        "name",
        "resource_type",
        "node",
        "status",
        "cpu_usage",
        "cpu_cores",
        "mem_used_bytes",
        "mem_total_bytes",
        "mem_used_pct",
        "disk_used_bytes",
        "disk_total_bytes",
        "disk_used_pct",
        "uptime_seconds",
    ]
    first = _records(result)[1]
    assert first == {
        "vmid": 1001,
        "name": "student-001-web",
        "resource_type": "qemu",
        "node": "pve-node2",
        "status": "running",
        "cpu_usage": 0.0011,
        "cpu_cores": 2,
        "mem_used_bytes": _GB,
        "mem_total_bytes": 4 * _GB,
        "mem_used_pct": 0.25,
        "disk_used_bytes": 3 * _GB,
        "disk_total_bytes": 32 * _GB,
        "disk_used_pct": 0.0938,
        "uptime_seconds": 86401,
    }


def test_filters_and_scope_apply_to_statistics_too() -> None:
    context = _resource_context([_guest(index) for index in range(90)])

    on_node = context.execute("get_resources", {"node": "pve-node3"})
    assert on_node["total"] == 10
    assert sum(on_node["by_status"].values()) == 10
    # 已經指定節點就不再附各節點統計
    assert "by_node" not in on_node
    assert {item["node"] for item in _records(on_node)} == {"pve-node3"}

    containers = context.execute("get_resources", {"resource_type": "lxc"})
    assert containers["by_type"] == {"lxc": 45}

    scoped = context.execute("get_resources", {}, allowed_vmids={1001, 1003, 5555})
    assert scoped["total"] == 2
    assert scoped["by_status"] == {"running": 1, "stopped": 1}
    assert scoped["by_node"] == {
        "pve-node2": {"running": 1},
        "pve-node4": {"stopped": 1},
    }
    assert [item["vmid"] for item in _records(scoped)] == [1001, 1003]


def test_offset_past_the_end_returns_an_empty_last_page() -> None:
    context = _resource_context([_guest(index) for index in range(5)])

    result = context.execute("get_resources", {"offset": 99})

    assert result["total"] == 5
    assert result["offset"] == 5
    assert result["rows"] == []
    assert result["next_offset"] is None


def test_numeric_strings_and_integral_floats_are_accepted_for_paging() -> None:
    context = _resource_context([_guest(index) for index in range(30)])

    result = context.execute("get_resources", {"limit": "3", "offset": 2.0})

    assert [item["vmid"] for item in _records(result)] == [1002, 1003, 1004]
    assert result["next_offset"] == 5


@pytest.mark.parametrize(
    ("args", "mentions"),
    [
        ({"sort_by": "cpu"}, "sort_by"),
        ({"sort_by": ["cpu_usage"]}, "sort_by"),
        ({"order": "up"}, "order"),
        ({"limit": -1}, "limit"),
        ({"limit": "many"}, "limit"),
        ({"limit": True}, "limit"),
        ({"limit": 2.5}, "limit"),
        ({"offset": -5}, "offset"),
    ],
)
def test_invalid_paging_arguments_are_reported_not_guessed(
    args: dict[str, Any], mentions: str
) -> None:
    context = _resource_context([_guest(index) for index in range(30)])

    result = context.execute("get_resources", args)

    # 不可以默默改用預設值：排錯方向或筆數的清單會被當成答案
    assert mentions in result["error"]
    assert "rows" not in result


def test_per_node_statistics_are_left_out_when_there_are_too_many_nodes() -> None:
    nodes = collector._MAX_NODES_IN_STATISTICS + 1
    context = _resource_context([_guest(index, nodes=nodes) for index in range(nodes)])

    result = context.execute("get_resources", {})

    assert result["total"] == nodes
    assert "by_node" not in result
    assert result["by_node_truncated"] is True
    assert sum(result["by_status"].values()) == nodes


def test_collection_warning_still_fits_the_limit() -> None:
    context = _resource_context([_guest(index) for index in range(300)])
    context.errors.append("連線 2 cluster.resources：down")

    result = pve_chat_module._execute_tool_sync(
        context, "get_resources", {"limit": 500}
    )

    assert result["error"]
    assert result["returned"] > 20
    assert _chars(result) <= MAX_TOOL_RESULT_CHARS
    assert compact_tool_result(result) is result


def test_empty_optional_arguments_are_treated_as_not_given() -> None:
    # 模型常把沒要用的選填參數送成空字串
    context = _resource_context([_guest(index) for index in range(30)])

    result = context.execute(
        "get_resources",
        {"node": "", "sort_by": "", "order": "", "limit": "", "offset": ""},
    )

    assert "error" not in result
    assert (result["sort_by"], result["order"]) == ("vmid", "asc")
    assert (result["offset"], result["returned"], result["total"]) == (0, 20, 30)


# ---------------------------------------------------------------------------
# table_page 本身
# ---------------------------------------------------------------------------


def test_page_always_advances_even_when_one_row_exceeds_the_limit() -> None:
    items = [{"id": 1, "note": "x" * MAX_TOOL_RESULT_CHARS}, {"id": 2, "note": "ok"}]

    first = table_page(items, ("id", "note"), {})

    # 回傳 0 列的話模型會拿同一個 offset 一直重問；寧可前進一列，
    # 超過上限的部分由通用保護標記截斷
    assert (first["returned"], first["next_offset"]) == (1, 1)
    assert compact_tool_result(first)["truncated"] is True

    second = table_page(items, ("id", "note"), {"offset": first["next_offset"]})
    assert second["rows"] == [[2, "ok"]]
    assert second["next_offset"] is None
    assert "sort_by" not in second


def test_order_without_a_sort_column_is_rejected() -> None:
    with pytest.raises(ToolArgumentError, match="sort_by"):
        table_page([{"id": 1}], ("id",), {"order": "desc"})
    with pytest.raises(ToolArgumentError, match="limit"):
        table_page([{"id": 1}], ("id",), {"limit": [1]})


# ---------------------------------------------------------------------------
# get_nodes
# ---------------------------------------------------------------------------


def test_node_pages_cover_every_node_exactly_once() -> None:
    context = _node_context(75, reverse=True)
    seen: list[str] = []
    offset: int | None = 0
    pages = 0

    while offset is not None:
        page = context.execute("get_nodes", {"offset": offset})
        assert isinstance(page, dict), "get_nodes must return a paged table"
        assert page["total"] == 75
        assert page["returned"] == len(page["rows"]) > 0
        node_column = page["columns"].index("node")
        seen.extend(row[node_column] for row in page["rows"])
        offset = page["next_offset"]
        pages += 1

    assert pages > 1
    assert seen == [f"pve-node{index + 1:03d}" for index in range(75)]
    assert len(seen) == len(set(seen)) == 75


def test_node_tool_exposes_paging_and_truncation_follow_up() -> None:
    tools = {
        tool["function"]["name"]: tool["function"]
        for tool in pve_chat_module._TOOLS
    }
    nodes = tools["get_nodes"]["parameters"]["properties"]

    assert set(nodes) == {"sort_by", "order", "limit", "offset"}
    assert nodes["sort_by"]["enum"] == list(collector.NODE_COLUMNS)
    assert "next_offset" in tools["get_nodes"]["description"]
    prompt = pve_chat_module._SYSTEM_PROMPT
    assert "by_node_truncated" in prompt
    assert "get_nodes" in prompt


# ---------------------------------------------------------------------------
# get_storage
# ---------------------------------------------------------------------------


def test_storage_of_nine_nodes_fits_one_page() -> None:
    context = _storage_context(nodes=9, storages=5)

    result = context.execute("get_storage", {})

    # 同樣的 45 筆用原本一筆一個 object 的形狀會超過上限、被截尾
    assert _chars(_records(result)) > MAX_TOOL_RESULT_CHARS
    assert _chars(result) <= MAX_TOOL_RESULT_CHARS
    assert compact_tool_result(result) is result
    assert result["total"] == result["returned"] == 45
    assert result["next_offset"] is None
    assert result["columns"] == [
        "node",
        "storage",
        "storage_type",
        "content",
        "avail_bytes",
        "used_bytes",
        "total_bytes",
        "used_pct",
        "active",
        "enabled",
        "shared",
    ]
    assert _records(result)[0] == {
        "node": "pve-node1",
        "storage": "store-0",
        "storage_type": "lvmthin",
        "content": "images,rootdir",
        "avail_bytes": 100 * _GB,
        "used_bytes": 0,
        "total_bytes": 100 * _GB,
        "used_pct": 0.0,
        "active": True,
        "enabled": True,
        "shared": False,
    }


def test_storage_pages_continue_with_offset_and_can_be_ranked() -> None:
    context = _storage_context(nodes=40, storages=5)

    seen: list[tuple[str, str]] = []
    offset: int | None = 0
    pages = 0
    while offset is not None:
        page = context.execute("get_storage", {"offset": offset})
        assert _chars(page) <= MAX_TOOL_RESULT_CHARS
        assert page["total"] == 200
        seen.extend((item["node"], item["storage"]) for item in _records(page))
        offset = page["next_offset"]
        pages += 1
    assert pages > 1
    assert len(seen) == len(set(seen)) == 200

    fullest = context.execute("get_storage", {"sort_by": "used_pct", "limit": 1})
    assert (fullest["sort_by"], fullest["order"]) == ("used_pct", "desc")
    assert _records(fullest)[0]["node"] == "pve-node40"
    assert _records(fullest)[0]["storage"] == "store-4"
    assert fullest["next_offset"] == 1


def test_storage_pages_are_stable_across_fresh_reordered_collections() -> None:
    rows = [
        _storage_row("node-b", "store-b"),
        _storage_row("node-b", "store-a"),
        _storage_row("node-a", "store-z"),
        _storage_row("node-a", "store-y"),
    ]
    orders = [rows, list(reversed(rows)), [rows[2], rows[0], rows[3], rows[1]]]
    seen: list[tuple[str, str]] = []
    offset: int | None = 0
    page_number = 0

    while offset is not None:
        # Every page is a new request/collection. All usage values tie, so the
        # stable (node, storage) pre-order is the only deterministic tie-breaker.
        context = _fresh_storage_context(orders[page_number % len(orders)])
        page = context.execute(
            "get_storage", {"sort_by": "used_pct", "limit": 1, "offset": offset}
        )
        seen.extend((item["node"], item["storage"]) for item in _records(page))
        offset = page["next_offset"]
        page_number += 1

    assert seen == [
        ("node-a", "store-y"),
        ("node-a", "store-z"),
        ("node-b", "store-a"),
        ("node-b", "store-b"),
    ]
    assert len(seen) == len(set(seen)) == 4


def test_storage_node_filter_and_unknown_node() -> None:
    context = _storage_context(nodes=3, storages=2)

    one = context.execute("get_storage", {"node": "pve-node2"})
    assert one["total"] == 2
    assert {item["node"] for item in _records(one)} == {"pve-node2"}

    ghost = context.execute("get_storage", {"node": "ghost"})
    assert ghost["total"] == 0
    assert ghost["rows"] == []
    assert ghost["next_offset"] is None

    assert "sort_by" in context.execute("get_storage", {"sort_by": "usage"})["error"]


# ---------------------------------------------------------------------------
# 經過 agent：模型與下一輪 history 拿到的都是完整統計
# ---------------------------------------------------------------------------


async def test_agent_and_resumed_history_receive_complete_statistics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payloads: list[dict[str, Any]] = []
    evidence: list[Any] = []

    async def fake_completion(payload, *, profile, timeout, request_id=None):
        del profile, timeout, request_id
        if "response_format" in payload:
            facts = json.loads(payload["messages"][-1]["content"])["facts"]
            evidence.append(facts["evidence"])
            content = '{"verdict":"allow","reason_code":"none"}'
            return {
                "usage": {"prompt_tokens": 8, "completion_tokens": 4},
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
            }
        payloads.append(copy.deepcopy(payload))
        if len(payloads) == 1:
            message: dict[str, Any] = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "res-1",
                        "type": "function",
                        "function": {"name": "get_resources", "arguments": "{}"},
                    }
                ],
            }
        else:
            message = {
                "role": "assistant",
                "content": "302 台 VM/LXC 中有 2 台狀態不明。",
            }
        return {
            "usage": {"prompt_tokens": 16, "completion_tokens": 8},
            "choices": [{"finish_reason": "stop", "message": message}],
        }

    guests = [_guest(index) for index in range(300)]
    guests += [_guest(300, status="unknown"), _guest(301, status="unknown")]
    monkeypatch.setattr(
        pve_chat_module,
        "settings",
        SimpleNamespace(
            VLLM_BASE_URL="http://vllm/v1",
            VLLM_MODEL_NAME="test-model",
            VLLM_TIMEOUT=30,
            VLLM_CHAT_MAX_TOKENS=4096,
            VLLM_ENABLE_THINKING=False,
            VLLM_TOOL_TEMPERATURE=0.1,
        ),
    )
    monkeypatch.setattr(
        pve_chat_module.vllm_client, "create_chat_completion", fake_completion
    )
    monkeypatch.setattr(pve_chat_module, "record_ai_template_call", lambda **_kw: None)
    # conftest 預設把檢查換成直接放行的替身；這裡要看檢查器實際收到的證據
    monkeypatch.setattr(pve_chat_module, "check_adherence", real_check_adherence)
    monkeypatch.setattr(
        pve_chat_module, "PveToolContext", lambda: _resource_context(guests)
    )

    response = await pve_chat_module.chat(message="VM 和 LXC 有沒有異常？")

    assert response.error is None
    tool_content = payloads[1]["messages"][-1]["content"]
    seen_by_model = json.loads(tool_content)
    assert len(tool_content) <= MAX_TOOL_RESULT_CHARS
    assert "truncated" not in seen_by_model
    assert seen_by_model["total"] == 302
    assert seen_by_model["by_status"] == {"running": 200, "stopped": 100, "unknown": 2}
    # 檢查器看到的證據與前端拿到的工具紀錄是同一份
    assert evidence[-1][0]["result"] == seen_by_model
    assert response.tools_called[0].result == seen_by_model
    # 下一輪把 history 送回來時不會再被壓縮
    resumed = merge_pve_messages(
        message=None,
        history=[*response.messages, {"role": "user", "content": "是哪兩台？"}],
        server_system_prompt=pve_chat_module._SYSTEM_PROMPT,
        allowed_tool_names=pve_chat_module._ALLOWED_TOOL_NAMES,
    )
    assert next(m["content"] for m in resumed if m["role"] == "tool") == tool_content


def test_list_tools_expose_paging_arguments_and_the_prompt_explains_them() -> None:
    tools = {
        tool["function"]["name"]: tool["function"] for tool in pve_chat_module._TOOLS
    }

    resources = tools["get_resources"]["parameters"]["properties"]
    assert set(resources) == {
        "node",
        "resource_type",
        "status",
        "sort_by",
        "order",
        "limit",
        "offset",
    }
    # 狀態不再只限 running／stopped，才查得到統計裡出現的其他狀態
    assert "enum" not in resources["status"]
    assert resources["sort_by"]["enum"] == list(collector.RESOURCE_COLUMNS)
    assert resources["order"]["enum"] == ["asc", "desc"]

    storage = tools["get_storage"]["parameters"]["properties"]
    assert set(storage) == {"node", "sort_by", "order", "limit", "offset"}
    assert storage["sort_by"]["enum"] == list(collector.STORAGE_COLUMNS)

    for name in ("get_resources", "get_storage"):
        assert tools[name]["parameters"]["required"] == []
        assert "next_offset" in tools[name]["description"]

    prompt = pve_chat_module._SYSTEM_PROMPT
    assert "by_status、by_type、by_node 是全部符合條件資源的統計" in prompt
    assert "用 sort_by 與 limit 讓工具排序" in prompt
    # 分頁不是截斷，但也不能只看第一頁就說全部正常
    assert "next_offset 不是 null）不算截斷，但沒取回的列不能當成已確認" in prompt
    # 通用的截尾保護還在，規則照舊
    assert "truncated=true 表示只取得部分內容" in prompt
