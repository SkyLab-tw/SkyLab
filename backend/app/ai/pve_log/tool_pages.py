"""清單型 PVE 工具結果的分頁表格。

唯讀工具的結果超過 history.MAX_TOOL_RESULT_CHARS 時，compact_tool_result 會從尾端
截掉並標 truncated：模型只看得到清單前面幾筆，也不知道後面漏了什麼。清單工具改用
這裡的 table_page 自己排序、分頁：每一頁都放得進上限，並寫明總筆數、這一頁是哪一段、
下一頁從哪裡開始。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from app.ai.pve_log.history import MAX_TOOL_RESULT_CHARS, tool_result_chars

# 工具執行後還可能補上一句收集警示（chat._execute_tool_sync 的 error），先留位置。
_RESERVED_CHARS = 256
_PAGE_CHAR_BUDGET = MAX_TOOL_RESULT_CHARS - _RESERVED_CHARS
_ORDERS = ("asc", "desc")


class ToolArgumentError(ValueError):
    """模型給的排序或分頁參數無效；訊息會回給模型，讓它改正後重新呼叫。"""


def _given(args: Mapping[str, Any], name: str) -> Any:
    """模型常把沒要用的選填參數送成空字串，與沒給同樣處理。"""
    value = args.get(name)
    return None if value == "" else value


def _count_argument(
    args: Mapping[str, Any], name: str, default: int | None
) -> int | None:
    raw = _given(args, name)
    if raw is None:
        return default
    value: int | None = None
    if isinstance(raw, bool):
        value = None
    elif isinstance(raw, int):
        value = raw
    elif isinstance(raw, float) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str):
        try:
            value = int(raw.strip())
        except ValueError:
            value = None
    if value is None or value < 0:
        raise ToolArgumentError(f"{name} 必須是 0 以上的整數，收到 {raw!r}")
    return value


def _sort_key(value: Any) -> Any:
    return value.casefold() if isinstance(value, str) else value


def _cell(value: Any) -> Any:
    # 使用率在 schema 裡本來就是四位小數；PVE 原樣回傳的 CPU 浮點數有十幾位，
    # 每一列都帶著會白佔一頁能放的列數。
    return round(value, 4) if isinstance(value, float) else value


def table_page(
    items: Sequence[Mapping[str, Any]],
    columns: Sequence[str],
    args: Mapping[str, Any],
    *,
    default_limit: int | None = None,
    default_sort: str | None = None,
    descending: frozenset[str] = frozenset(),
    statistics: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """把清單排序後取出放得進上限的一頁。

    ``items`` 的順序就是預設順序，也是排序值相同時的先後；``statistics`` 是呼叫端對
    整份清單算好的統計，原樣放在列的前面。``args`` 是模型給的工具參數，只讀
    ``sort_by``／``order``／``limit``／``offset``；無效時拋 ToolArgumentError，不改用
    預設值（排錯方向或筆數的清單會被當成答案）。
    """
    sort_by = _given(args, "sort_by")
    order = _given(args, "order")
    if sort_by is None:
        if order is not None and default_sort is None:
            raise ToolArgumentError("order 要搭配 sort_by 使用")
        sort_by = default_sort
    elif not isinstance(sort_by, str) or sort_by not in columns:
        raise ToolArgumentError(
            f"sort_by 不支援 {sort_by!r}；可用欄位：{'、'.join(columns)}"
        )
    if order is None:
        order = "desc" if sort_by in descending else "asc"
    elif order not in _ORDERS:
        raise ToolArgumentError(f"order 只能是 asc 或 desc，收到 {order!r}")
    limit = _count_argument(args, "limit", default_limit)
    offset = _count_argument(args, "offset", 0) or 0

    ordered = list(items)
    if sort_by is not None:
        # 沒有值的（例如關機機器的開機時間）不論升冪降冪都排最後。
        present = [item for item in ordered if item.get(sort_by) is not None]
        missing = [item for item in ordered if item.get(sort_by) is None]
        present.sort(key=lambda item: _sort_key(item[sort_by]), reverse=order == "desc")
        ordered = present + missing

    total = len(ordered)
    start = min(offset, total)
    stop = total if limit is None else min(start + limit, total)

    page: dict[str, Any] = {"total": total, **(statistics or {})}
    if sort_by is not None:
        page["sort_by"] = sort_by
        page["order"] = order
    # returned／next_offset 先填最寬的數字，量出還沒放列時佔了多少；與實際值差的
    # 幾個字元（null 比個位數長）由 _RESERVED_CHARS 吸收。
    page.update(
        offset=start,
        returned=total,
        next_offset=total,
        columns=list(columns),
        rows=[],
    )
    used = tool_result_chars(page)
    rows: list[list[Any]] = []
    for item in ordered[start:stop]:
        row = [_cell(item.get(column)) for column in columns]
        used += tool_result_chars(row) + 2  # 列與列之間的 ", "
        # 至少放一列：一列都放不下時回傳 0 列，模型會拿同一個 offset 一直重問。
        # 那一列真的超過上限就交給 compact_tool_result 標記截斷。
        if rows and used > _PAGE_CHAR_BUDGET:
            break
        rows.append(row)

    end = start + len(rows)
    page.update(
        returned=len(rows),
        # A statistics-only/empty page has no continuation to fetch. In
        # particular, limit=0 must not return the same offset forever.
        next_offset=end if rows and end < total else None,
        rows=rows,
    )
    return page


__all__ = ["ToolArgumentError", "table_page"]
