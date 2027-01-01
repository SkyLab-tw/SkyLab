"""Canonical history validation and merge rules for the PVE chat service."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any


class PveHistoryValidationError(ValueError):
    """Raised when a client supplied transcript cannot be safely resumed."""


_VALID_ROLES = frozenset({"system", "user", "assistant", "tool"})
# 單一 user turn 內伺服器最多 6 輪工具呼叫、每輪最多 6 個呼叫
# （每輪一筆 assistant 加上每個呼叫一筆 tool），一輪對話可能產生
# 數十筆訊息；前端只剩一輪時不會裁切。上限要容得下伺服器自己
# 產生的一輪，必須與 schemas.ChatRequest.messages 的 max_length 同步。
_MAX_HISTORY_MESSAGES = 120
_MAX_HISTORY_CHARS = 64 * 1024
# 單一唯讀工具結果的上限。清單型工具（tool_pages）依這個數字自己分頁，
# 正常情況下不會走到 compact_tool_result 的截尾。
MAX_TOOL_RESULT_CHARS = 8 * 1024


def _bounded_value_with_length(value: Any, budget: int) -> tuple[Any, int]:
    """``_bounded_value`` 的增量版：連同結果的序列化長度一起回傳。

    呼叫端拿回的長度直接扣預算，不用再把子結果序列化一次；容器
    的長度在加入每個子項時增量累加（第一筆不算分隔符，其餘每筆
    多兩個字元），不重算整份結果。
    """
    serialized_length = len(json.dumps(value, ensure_ascii=False))
    if serialized_length <= budget:
        return value, serialized_length
    if isinstance(value, str):
        # JSON escaping can use six characters per input character.
        bounded = value[: max(0, budget // 6 - 8)] + "…"
        return bounded, len(json.dumps(bounded, ensure_ascii=False))
    if isinstance(value, (dict, list)):
        result: Any = {} if isinstance(value, dict) else []
        remaining = budget - 2
        result_length = 2
        if isinstance(value, dict):
            # warnings／error 放在前面，先放進預算才不會被前面的大欄位
            # 擠掉；其餘欄位維持原本順序（sort 是穩定的）。
            entries = iter(
                sorted(
                    value.items(),
                    key=lambda item: 0 if item[0] in ("warnings", "error") else 1,
                )
            )
        else:
            entries = enumerate(value)
        for key, item in entries:
            if isinstance(value, dict):
                key_length = len(json.dumps(str(key), ensure_ascii=False))
                overhead = key_length + 4
            else:
                key_length = 0
                overhead = 2
            if remaining - overhead < 32:
                break
            bounded, bounded_length = _bounded_value_with_length(
                item, remaining - overhead
            )
            if isinstance(result, dict):
                is_first = not result
                result[key] = bounded
                result_length += bounded_length + key_length + (2 if is_first else 4)
            else:
                is_first = not result
                result.append(bounded)
                result_length += bounded_length + (0 if is_first else 2)
            remaining -= bounded_length + overhead
        return result, result_length
    return None, 4


def _bounded_value(value: Any, budget: int) -> Any:
    return _bounded_value_with_length(value, budget)[0]


def tool_result_chars(result: Any) -> int:
    """工具結果放進對話時的字元數（與 chat 寫進 tool message 的序列化方式相同）。"""
    return len(json.dumps(result, ensure_ascii=False, default=str))


def _is_truncated_tool_result(value: Any) -> bool:
    """前端與伺服器共用的截短形狀：只有 truncated、original_chars、preview。"""
    return (
        isinstance(value, dict)
        and set(value) == {"truncated", "original_chars", "preview"}
        and value.get("truncated") is True
        and isinstance(value.get("original_chars"), int)
        and not isinstance(value.get("original_chars"), bool)
        and isinstance(value.get("preview"), str)
    )


def _truncated_tool_result(serialized_text: str) -> dict[str, Any]:
    return {
        "truncated": True,
        "original_chars": len(serialized_text),
        "preview": serialized_text[:1024],
    }


def _tool_content_has_confirmation_token(content_text: Any) -> bool:
    if not isinstance(content_text, str):
        return False
    try:
        parsed = json.loads(content_text)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, dict) and "confirmation_token" in parsed


def _non_system_serialized_length(messages: list[dict[str, Any]]) -> int:
    return len(
        json.dumps(
            [item for item in messages if item.get("role") != "system"],
            ensure_ascii=False,
            default=str,
        )
    )


def shrink_history_to_char_limit(
    messages: list[dict[str, Any]],
    *,
    protect_confirmation_tokens: bool = False,
) -> list[dict[str, Any]]:
    """只剩最後一段仍超過上限時，從最舊的 tool 結果開始縮成截短形狀。

    確認驗證之前呼叫時要保護帶 confirmation_token 的內容（伺服器要逐字
    比對）；確認驗證之後再呼叫時，剛確認的那筆最後才縮。已是截短形狀
    或內容不長的結果不重複縮，縮不下去時交回呼叫端拒絕。
    """
    current_length = _non_system_serialized_length(messages)
    if current_length <= _MAX_HISTORY_CHARS:
        return messages
    result = list(messages)
    for index, message in enumerate(result):
        if current_length <= _MAX_HISTORY_CHARS:
            break
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        if not isinstance(content, str) or len(content) <= 1024:
            continue
        if protect_confirmation_tokens and _tool_content_has_confirmation_token(
            content
        ):
            continue
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError:
            parsed = None
        if _is_truncated_tool_result(parsed):
            continue
        shrunk_message = {
            **message,
            "content": json.dumps(
                _truncated_tool_result(content),
                ensure_ascii=False,
                separators=(",", ":"),
            ),
        }
        # 只扣被縮的那筆差額：清單筆數不變，括號與分隔符都不動。
        current_length += len(
            json.dumps(shrunk_message, ensure_ascii=False, default=str)
        ) - len(json.dumps(message, ensure_ascii=False, default=str))
        result[index] = shrunk_message
    return result


def _is_guest_diagnostic_result(value: Any) -> bool:
    """診斷結果的固定形狀：``warnings`` 與 ``recent_logs.entries`` 都在。"""
    if not isinstance(value, dict):
        return False
    recent_logs = value.get("recent_logs")
    return (
        isinstance(value.get("warnings"), list)
        and isinstance(recent_logs, dict)
        and isinstance(recent_logs.get("entries"), list)
    )


def _bounded_recent_logs(section: dict[str, Any], budget: int) -> dict[str, Any]:
    """從新到舊保留日誌：journalctl 輸出由舊到新，尾端才是最近的錯誤。

    保留的筆數會寫回 ``returned_entries``，被捨棄舊筆時標
    ``may_be_truncated=True``，不要讓 section 還寫著原始筆數。
    """
    result: dict[str, Any] = {
        key: item
        for key, item in section.items()
        if key not in {"entries", "returned_entries", "may_be_truncated"}
    }
    entries = section.get("entries") or []
    used = len(json.dumps(result, ensure_ascii=False, default=str)) + 12
    retained_reversed: list[Any] = []
    for entry in reversed(entries):
        cost = len(json.dumps(entry, ensure_ascii=False, default=str)) + 1
        if used + cost > budget:
            break
        retained_reversed.append(entry)
        used += cost
    retained = list(reversed(retained_reversed))
    result["returned_entries"] = len(retained)
    if len(retained) < len(entries):
        result["may_be_truncated"] = True
    elif "may_be_truncated" in section:
        result["may_be_truncated"] = section["may_be_truncated"]
    result["entries"] = retained
    return result


_PROCESS_DUPLICATE_FIELDS = (
    "pid",
    "user",
    "comm",
    "cpu_pct",
    "mem_pct",
    "uptime_seconds",
)
_PROCESS_ARGS_MAX_CHARS = 60


def _shorten_process_args(entry: Any) -> Any:
    if not isinstance(entry, dict):
        return entry
    result = dict(entry)
    args = result.get("args")
    if isinstance(args, str) and len(args) > _PROCESS_ARGS_MAX_CHARS:
        result["args"] = args[:_PROCESS_ARGS_MAX_CHARS]
    return result


def _duplicate_process_entry(entry: Any) -> Any:
    """重複出現的程序只留辨識與數值欄位，args 拿掉以省預算。"""
    if not isinstance(entry, dict):
        return entry
    return {
        field: entry[field] for field in _PROCESS_DUPLICATE_FIELDS if field in entry
    }


def _bounded_process_list(
    entries: list[Any],
    budget: int,
    *,
    is_memory: bool,
    cpu_pids: set[Any] | None = None,
) -> tuple[list[Any], bool]:
    """從第一名開始保留，預算放不下就停在前綴，不跳過排名。"""
    if budget < 2:
        return [], bool(entries)
    retained: list[Any] = []
    used = 2
    dropped = False
    seen: set[Any] = set()
    for entry in entries:
        prepared = entry
        if is_memory and isinstance(entry, dict) and "pid" in entry:
            if entry["pid"] in seen:
                dropped = True
                continue
            seen.add(entry["pid"])
            if cpu_pids is not None and entry["pid"] in cpu_pids:
                prepared = _duplicate_process_entry(entry)
            else:
                prepared = _shorten_process_args(entry)
        else:
            prepared = _shorten_process_args(entry)
        cost = len(json.dumps(prepared, ensure_ascii=False, default=str)) + 1
        if used + cost > budget:
            dropped = True
            break
        retained.append(prepared)
        used += cost
    return retained, dropped


def _bounded_processes(processes: dict[str, Any], budget: int) -> dict[str, Any]:
    """top_cpu 與 top_memory 平分預算，兩份清單都保留第一名。"""
    top_keys = [
        key for key in ("top_cpu", "top_memory") if isinstance(processes.get(key), list)
    ]
    if not top_keys:
        return _bounded_value(processes, budget)
    result: dict[str, Any] = {}
    remaining = budget - 2
    result_length = 2
    for key, item in processes.items():
        if key in top_keys:
            continue
        key_length = len(json.dumps(str(key), ensure_ascii=False))
        overhead = key_length + 4
        if remaining - overhead < 32:
            break
        bounded, bounded_length = _bounded_value_with_length(item, remaining - overhead)
        is_first = not result
        result[key] = bounded
        result_length += bounded_length + key_length + (2 if is_first else 4)
        remaining -= bounded_length + overhead

    cpu_pids: set[Any] = set()
    if isinstance(processes.get("top_cpu"), list):
        cpu_pids = {
            entry.get("pid")
            for entry in processes["top_cpu"]
            if isinstance(entry, dict) and "pid" in entry
        }
    list_overhead = sum(
        len(json.dumps(key, ensure_ascii=False)) + 4 for key in top_keys
    ) + len(top_keys)
    available = budget - result_length - list_overhead
    if available < 2 * len(top_keys):
        for key in top_keys:
            result[key] = []
        if any(processes[key] for key in top_keys):
            result["may_be_truncated"] = True
        elif processes.get("may_be_truncated"):
            result["may_be_truncated"] = processes["may_be_truncated"]
        return result
    each_budget = available // len(top_keys)
    dropped = False
    for key in top_keys:
        retained, list_dropped = _bounded_process_list(
            processes[key],
            each_budget,
            is_memory=key == "top_memory",
            cpu_pids=cpu_pids if key == "top_memory" else None,
        )
        result[key] = retained
        dropped = dropped or list_dropped
    current_length = len(json.dumps(result, ensure_ascii=False, default=str))
    while current_length > budget:
        candidates = [
            key for key in top_keys if isinstance(result.get(key), list) and result[key]
        ]
        if not candidates:
            return _bounded_value(processes, budget)
        # 兩份清單都從尾端捨棄，維持從第一名開始的前綴。
        retained_list = result[candidates[-1]]
        popped = retained_list.pop()
        current_length -= len(json.dumps(popped, ensure_ascii=False, default=str)) + (
            2 if len(retained_list) else 0
        )
        dropped = True
    if dropped or processes.get("may_be_truncated"):
        result["may_be_truncated"] = True
    return result


def _bounded_guest_diagnostic(value: dict[str, Any], budget: int) -> dict[str, Any]:
    """依優先順序分配預算：warnings 先放、日誌保留最新的、再放其他 section。

    通用的 ``_bounded_value`` 依欄位順序貪婪填入，會先被 resource 與
    processes 吃掉預算，recent_logs 只剩最舊的幾筆、warnings 整個消失。
    """
    result: dict[str, Any] = {}
    remaining = budget - 2

    def add_bounded(key: str, item: Any, *, budget_cap: int | None = None) -> bool:
        nonlocal remaining
        overhead = len(json.dumps(str(key), ensure_ascii=False)) + 4
        available = remaining - overhead
        if available < 32:
            return False
        if budget_cap is not None:
            available = min(available, budget_cap)
        bounded, bounded_length = _bounded_value_with_length(item, available)
        result[key] = bounded
        remaining -= bounded_length + overhead
        return True

    for key in ("vmid", "collected_at", "collection_duration_ms", "collection_status"):
        if key in value:
            add_bounded(key, value[key])
    if "warnings" in value:
        add_bounded("warnings", value["warnings"], budget_cap=1024)
    if isinstance(value.get("recent_logs"), dict):
        overhead = len(json.dumps("recent_logs", ensure_ascii=False)) + 4
        if remaining - overhead >= 32:
            bounded_logs = _bounded_recent_logs(
                value["recent_logs"], min(remaining - overhead, 4096)
            )
            result["recent_logs"] = bounded_logs
            remaining -= (
                len(json.dumps(bounded_logs, ensure_ascii=False, default=str))
                + overhead
            )
    if isinstance(value.get("processes"), dict):
        # 程序區段先於 resource／services 分配，並與其餘 section 平分
        # 剩餘預算，否則 resource 的證據會先吃完，top_memory 消失。
        overhead = len(json.dumps("processes", ensure_ascii=False)) + 4
        if remaining - overhead >= 32:
            available = remaining - overhead
            process_budget = available // 2 if available >= 256 else available
            bounded_processes = _bounded_processes(value["processes"], process_budget)
            result["processes"] = bounded_processes
            remaining -= (
                len(json.dumps(bounded_processes, ensure_ascii=False, default=str))
                + overhead
            )
    for key in ("resource", "services", "processes"):
        if key in value and key not in result:
            add_bounded(key, value[key])
    for key, item in value.items():
        if key not in result:
            add_bounded(key, item)

    # 會計若有誤差，寧可再捨棄最舊的保留日誌，也不能超過上限。
    current_length = len(json.dumps(result, ensure_ascii=False, default=str))
    while current_length > budget:
        recent_logs = result.get("recent_logs")
        if not isinstance(recent_logs, dict) or not recent_logs.get("entries"):
            return _bounded_value(value, budget)
        entries = recent_logs["entries"]
        popped = entries.pop(0)
        current_length -= len(json.dumps(popped, ensure_ascii=False, default=str)) + (
            2 if entries else 0
        )
        # returned_entries／may_be_truncated 的改寫也用差額更新長度。
        new_returned = len(entries)
        if "returned_entries" in recent_logs:
            current_length += len(str(new_returned)) - len(
                json.dumps(
                    recent_logs["returned_entries"],
                    ensure_ascii=False,
                    default=str,
                )
            )
        else:
            current_length += (
                2
                + len(json.dumps("returned_entries", ensure_ascii=False))
                + 2
                + len(str(new_returned))
            )
        recent_logs["returned_entries"] = new_returned
        if "may_be_truncated" in recent_logs:
            current_length += len("true") - len(
                json.dumps(
                    recent_logs["may_be_truncated"],
                    ensure_ascii=False,
                    default=str,
                )
            )
        else:
            current_length += (
                2
                + len(json.dumps("may_be_truncated", ensure_ascii=False))
                + 2
                + len("true")
            )
        recent_logs["may_be_truncated"] = True
    return result


def compact_tool_result(result: Any) -> Any:
    """Bound read-tool evidence for the model, checker and resumable transcript."""
    serialized = json.dumps(result, ensure_ascii=False, default=str)
    if len(serialized) <= MAX_TOOL_RESULT_CHARS:
        return result
    parsed = json.loads(serialized)
    if _is_guest_diagnostic_result(parsed):
        partial = _bounded_guest_diagnostic(parsed, MAX_TOOL_RESULT_CHARS - 256)
    else:
        partial = _bounded_value(parsed, MAX_TOOL_RESULT_CHARS - 256)
    return {
        "truncated": True,
        "original_chars": len(serialized),
        "partial_result": partial,
    }


def _invalid(detail: str) -> PveHistoryValidationError:
    return PveHistoryValidationError(f"PVE 對話 history 無效：{detail}")


def _parse_arguments(value: Any, *, call_id: str) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if not isinstance(value, str):
        raise _invalid(f"tool_call_id={call_id} 的 arguments 必須是 JSON object")
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        raise _invalid(f"tool_call_id={call_id} 的 arguments 不是有效 JSON") from exc
    if not isinstance(parsed, dict):
        raise _invalid(f"tool_call_id={call_id} 的 arguments 必須是 JSON object")
    return parsed


def _canonical_tool_calls(
    raw_calls: Any,
    *,
    seen_ids: set[str],
    allowed_tool_names: set[str],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if raw_calls is None:
        return [], {}
    if not isinstance(raw_calls, list):
        raise _invalid("assistant.tool_calls 必須是陣列")

    calls: list[dict[str, Any]] = []
    active: dict[str, str] = {}
    for raw_call in raw_calls:
        if not isinstance(raw_call, dict):
            raise _invalid("assistant.tool_calls 內的項目必須是 object")
        raw_id = raw_call.get("id")
        call_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not call_id:
            raise _invalid("assistant.tool_calls 缺少 tool_call_id")
        if call_id in seen_ids:
            raise _invalid(f"tool_call_id={call_id} 重複")

        call_type = raw_call.get("type", "function")
        if call_type != "function":
            raise _invalid(f"tool_call_id={call_id} 的 type 必須是 function")
        function = raw_call.get("function")
        if not isinstance(function, dict):
            raise _invalid(f"tool_call_id={call_id} 缺少 function object")
        name = function.get("name")
        if not isinstance(name, str) or name not in allowed_tool_names:
            raise _invalid(f"tool_call_id={call_id} 的工具名稱不被允許")
        arguments = _parse_arguments(function.get("arguments", "{}"), call_id=call_id)

        normalized_call = dict(raw_call)
        normalized_function = dict(function)
        normalized_function["name"] = name
        normalized_function["arguments"] = json.dumps(
            arguments,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        normalized_call["id"] = call_id
        normalized_call["type"] = "function"
        normalized_call["function"] = normalized_function
        calls.append(normalized_call)
        active[call_id] = name
        seen_ids.add(call_id)
    return calls, active


def _history_segments(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """切成可整段捨棄的單位：user 訊息、assistant 工具輪（含它的 tool
    結果）、或單獨的 assistant 訊息。驗證過的 transcript 裡，tool
    訊息永遠緊跟著發出它的 assistant，所以切段不會拆散工具輪。"""
    segments: list[list[dict[str, Any]]] = []
    index = 0
    while index < len(messages):
        message = messages[index]
        if message.get("role") == "assistant" and message.get("tool_calls"):
            segment = [message]
            index += 1
            while index < len(messages) and messages[index].get("role") == "tool":
                segment.append(messages[index])
                index += 1
            segments.append(segment)
        else:
            segments.append([message])
            index += 1
    return segments


def _trim_history_to_char_limit(
    normalized: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """超過字元上限時裁掉最舊的完整段落，而不是拒絕整份歷史。

    伺服器自己產生的歷史（例如連續幾次 ssh_exec 各回 16 KB）不該讓
    之後每一則訊息都 422：先整輪整輪砍最舊的 user turn；只剩一個
    user turn 時改砍最舊的 assistant 工具輪，保留使用者問題與最新
    的工具結果。最後一段永遠不砍，砍不下去就交回呼叫端拒絕。
    """

    def serialized_length(messages: list[dict[str, Any]]) -> int:
        return len(json.dumps(messages, ensure_ascii=False, default=str))

    def dropped_length(dropped: list[dict[str, Any]]) -> int:
        # 砍掉 k 筆後清單還剩至少一筆：少掉每筆的序列化長度與
        # 每筆一個 ", " 分隔符，括號不動。
        return sum(
            len(json.dumps(message, ensure_ascii=False, default=str))
            for message in dropped
        ) + 2 * len(dropped)

    current_length = serialized_length(normalized)
    if current_length <= _MAX_HISTORY_CHARS:
        return normalized
    segments = _history_segments(normalized)
    while len(segments) > 1 and current_length > _MAX_HISTORY_CHARS:
        user_indices = [
            index
            for index, segment in enumerate(segments)
            if segment[0].get("role") == "user"
        ]
        if len(user_indices) >= 2:
            dropped = segments[: user_indices[1]]
            del segments[: user_indices[1]]
            current_length -= dropped_length(
                [message for segment in dropped for message in segment]
            )
            continue
        drop_index = next(
            (
                index
                for index, segment in enumerate(segments[:-1])
                if segment[0].get("role") == "assistant"
            ),
            None,
        )
        if drop_index is None:
            break
        current_length -= dropped_length(segments[drop_index])
        del segments[drop_index]
    return [message for segment in segments for message in segment]


def _validate_history(
    history: list[dict[str, Any]],
    *,
    allowed_tool_names: set[str],
    allow_deferred: bool,
) -> list[dict[str, Any]]:
    if len(history) > _MAX_HISTORY_MESSAGES:
        raise _invalid(f"history 最多只能包含 {_MAX_HISTORY_MESSAGES} 筆訊息")
    normalized: list[dict[str, Any]] = []
    active_calls: dict[str, str] = {}
    seen_call_ids: set[str] = set()
    has_user_turn = False

    for index, raw_message in enumerate(history):
        if not isinstance(raw_message, dict):
            raise _invalid(f"第 {index + 1} 筆訊息必須是 object")
        role = raw_message.get("role")
        if role not in _VALID_ROLES:
            raise _invalid(f"第 {index + 1} 筆訊息 role 不被允許")

        # Client-owned system messages are discarded below. Validate their
        # shape first so malformed data is never silently accepted.
        content = raw_message.get("content")
        if role == "assistant":
            if content is not None and not isinstance(content, str):
                raise _invalid(f"第 {index + 1} 筆 assistant content 必須是字串或 null")
        elif not isinstance(content, str):
            raise _invalid(f"第 {index + 1} 筆 {role} content 必須是字串")

        if role == "system":
            continue

        if role == "user":
            if active_calls:
                raise _invalid("assistant tool-call 尚未完成，不能插入新的 user turn")
            has_user_turn = True

        normalized_message = dict(raw_message)
        if role == "assistant":
            if active_calls:
                raise _invalid("上一個 assistant tool-call 尚未完成")
            tool_calls, new_active = _canonical_tool_calls(
                raw_message.get("tool_calls"),
                seen_ids=seen_call_ids,
                allowed_tool_names=allowed_tool_names,
            )
            if "tool_calls" in raw_message:
                normalized_message["tool_calls"] = tool_calls
            active_calls = new_active

        elif role == "tool":
            tool_call_id = raw_message.get("tool_call_id")
            if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                raise _invalid(f"第 {index + 1} 筆 tool 缺少 tool_call_id")
            tool_call_id = tool_call_id.strip()
            tool_name = active_calls.get(tool_call_id)
            if tool_name is None:
                raise _invalid(
                    f"tool_call_id={tool_call_id} 沒有對應的 assistant tool-call"
                )

            content_text = content if isinstance(content, str) else ""
            try:
                tool_content = json.loads(content_text)
            except json.JSONDecodeError:
                tool_content = None
            if isinstance(tool_content, dict):
                if tool_content.get("pending"):
                    raise _invalid(
                        f"tool_call_id={tool_call_id} 仍是 pending，必須使用 server confirmation state"
                    )
                if tool_content.get("deferred"):
                    if not allow_deferred:
                        raise _invalid(
                            f"tool_call_id={tool_call_id} 的 deferred result 只能由 server continuation resume"
                        )
                    if tool_name != "ssh_exec":
                        raise _invalid("只有 ssh_exec 可以有 deferred result")
                if "confirmation_token" in tool_content and tool_name != "ssh_exec":
                    raise _invalid("confirmation_token 只能附在 ssh_exec tool result")
            if tool_name != "ssh_exec":
                normalized_message["content"] = (
                    json.dumps(
                        compact_tool_result(
                            tool_content if tool_content is not None else content_text
                        ),
                        ensure_ascii=False,
                        default=str,
                    )
                    if len(content_text) > MAX_TOOL_RESULT_CHARS
                    else content_text
                )
            active_calls.pop(tool_call_id)

        normalized.append(normalized_message)

    if active_calls:
        ids = ", ".join(active_calls)
        raise _invalid(f"tool-call 尚未收到完整 result：{ids}")
    # 伺服器自己產生的歷史可能超過上限（唯讀結果每筆 8 KB、ssh_exec
    # 每筆可達 32 KB）：先裁掉最舊的完整段落，只在連最後一段都放不
    # 下時才拒絕，否則之後每一則訊息都會帶著同一份歷史被 422。
    normalized = _trim_history_to_char_limit(normalized)
    # 只剩最後一段時改縮舊的 tool 結果；帶 confirmation_token 的內容
    # 這裡不動，留給確認驗證之後的最後把關縮（驗證要逐字比對）。
    normalized = shrink_history_to_char_limit(
        normalized, protect_confirmation_tokens=True
    )
    if _non_system_serialized_length(normalized) > _MAX_HISTORY_CHARS and not any(
        _tool_content_has_confirmation_token(item.get("content"))
        for item in normalized
        if item.get("role") == "tool"
    ):
        raise _invalid(f"history 最多只能包含 {_MAX_HISTORY_CHARS} 個字元")
    if not has_user_turn:
        raise _invalid("history 必須至少包含一個 user turn")

    last_message = normalized[-1] if normalized else None
    if (
        last_message is not None
        and last_message.get("role") == "assistant"
        and not last_message.get("tool_calls")
    ):
        raise _invalid(
            "history 不能以已完成的 assistant 回覆結尾，請提供新的 user turn"
        )
    return normalized


def merge_pve_messages(
    *,
    message: str | None,
    history: list[dict[str, Any]] | None,
    server_system_prompt: str,
    scope_prompt: str | None = None,
    allowed_tool_names: Iterable[str],
    allow_deferred: bool = False,
) -> list[dict[str, Any]]:
    """Build the one canonical transcript accepted by the PVE model call.

    ``message`` is a new user turn and ``history`` is an already canonical
    transcript. They are deliberately mutually exclusive; callers must append
    a new user turn before invoking this function in history mode.
    """
    if not isinstance(message, (str, type(None))):
        raise _invalid("message 必須是字串")
    normalized_message = message.strip() if isinstance(message, str) else ""
    has_message = bool(normalized_message)

    if history is not None and not isinstance(history, list):
        raise _invalid("messages 必須是陣列")
    has_history = bool(history)
    if has_message and has_history:
        raise _invalid("message 與 messages 互斥，不能同時傳入")
    if not has_message and not has_history:
        raise _invalid("message 或 messages 至少需要一項")

    if has_history:
        transcript = _validate_history(
            history or [],
            allowed_tool_names=set(allowed_tool_names),
            allow_deferred=allow_deferred,
        )
    else:
        transcript = [{"role": "user", "content": normalized_message}]

    messages = [{"role": "system", "content": server_system_prompt}]
    if scope_prompt:
        messages.append({"role": "system", "content": scope_prompt})
    messages.extend(transcript)
    return messages


__all__ = [
    "MAX_TOOL_RESULT_CHARS",
    "PveHistoryValidationError",
    "compact_tool_result",
    "merge_pve_messages",
    "shrink_history_to_char_limit",
    "tool_result_chars",
]
