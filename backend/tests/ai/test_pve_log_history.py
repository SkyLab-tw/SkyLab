"""Coverage tests for app.ai.pve_log.history validation and compaction."""

import json
import re

import pytest

from app.ai.pve_log import history as pve_history
from app.ai.pve_log.history import (
    PveHistoryValidationError,
    merge_pve_messages,
)

_TOOLS = {"get_nodes", "ssh_exec"}


def _call(call_id: str = "c1", name: str = "get_nodes", arguments="{}") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def _assistant(*calls: dict) -> dict:
    return {"role": "assistant", "content": None, "tool_calls": list(calls)}


def _tool(content: str, call_id: str = "c1") -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": content}


def _merge(history, *, message=None, allow_deferred=False):
    return merge_pve_messages(
        message=message,
        history=history,
        server_system_prompt="sys",
        allowed_tool_names=_TOOLS,
        allow_deferred=allow_deferred,
    )


_USER = {"role": "user", "content": "hi"}


def test_bounded_value_drops_oversized_scalars() -> None:
    assert pve_history._bounded_value(123456789, 3) is None


def test_non_json_tool_content_is_kept_verbatim() -> None:
    messages = _merge([_USER, _assistant(_call()), _tool("plain text")])
    assert messages[-1]["content"] == "plain text"


@pytest.mark.parametrize(
    ("history", "expected_message"),
    [
        (
            [_USER, _assistant(_call(arguments=5)), _tool("{}")],
            "tool_call_id=c1 的 arguments 必須是 JSON object",
        ),
        (
            [_USER, _assistant(_call(arguments="not json")), _tool("{}")],
            "tool_call_id=c1 的 arguments 不是有效 JSON",
        ),
        (
            [_USER, _assistant(_call(arguments="[1]")), _tool("{}")],
            "tool_call_id=c1 的 arguments 必須是 JSON object",
        ),
        (
            [_USER, {"role": "assistant", "content": None, "tool_calls": "x"}],
            "assistant.tool_calls 必須是陣列",
        ),
        (
            [_USER, {"role": "assistant", "content": None, "tool_calls": ["x"]}],
            "assistant.tool_calls 內的項目必須是 object",
        ),
        (
            [
                _USER,
                _assistant({"function": {"name": "get_nodes"}}),
                _tool("{}"),
            ],
            "assistant.tool_calls 缺少 tool_call_id",
        ),
        (
            [
                _USER,
                _assistant(_call("dup"), _call("dup")),
                _tool("{}", "dup"),
            ],
            "tool_call_id=dup 重複",
        ),
        (
            [_USER, _assistant({**_call(), "type": "other"}), _tool("{}")],
            "tool_call_id=c1 的 type 必須是 function",
        ),
        (
            [_USER, _assistant({"id": "c1", "type": "function"}), _tool("{}")],
            "tool_call_id=c1 缺少 function object",
        ),
        (
            [_USER, _assistant(_call(name="rm_rf")), _tool("{}")],
            "tool_call_id=c1 的工具名稱不被允許",
        ),
        (
            [_USER] * 121,
            "history 最多只能包含 120 筆訊息",
        ),
        (
            [_USER, "not-a-dict"],
            "第 2 筆訊息必須是 object",
        ),
        (
            [_USER, {"role": "hacker", "content": "x"}],
            "第 2 筆訊息 role 不被允許",
        ),
        (
            [_USER, {"role": "assistant", "content": 5}, _USER],
            "第 2 筆 assistant content 必須是字串或 null",
        ),
        (
            [{"role": "user", "content": None}],
            "第 1 筆 user content 必須是字串",
        ),
        (
            [_USER, _assistant(_call()), _USER, _tool("{}")],
            "assistant tool-call 尚未完成，不能插入新的 user turn",
        ),
        (
            [
                _USER,
                _assistant(_call()),
                _assistant(_call("c2")),
                _tool("{}", "c1"),
                _tool("{}", "c2"),
            ],
            "上一個 assistant tool-call 尚未完成",
        ),
        (
            [_USER, _assistant(_call()), {"role": "tool", "content": "{}"}],
            "第 3 筆 tool 缺少 tool_call_id",
        ),
        (
            [_USER, _assistant(_call()), _tool('{"deferred": true}')],
            "只有 ssh_exec 可以有 deferred result",
        ),
        (
            [_USER, _assistant(_call()), _tool('{"confirmation_token": "t"}')],
            "confirmation_token 只能附在 ssh_exec tool result",
        ),
        (
            [_USER, _assistant(_call())],
            "tool-call 尚未收到完整 result",
        ),
        (
            [_assistant(_call()), _tool("{}")],
            "history 必須至少包含一個 user turn",
        ),
    ],
)
def test_invalid_histories_are_rejected(history, expected_message) -> None:
    with pytest.raises(PveHistoryValidationError, match=re.escape(expected_message)):
        _merge(history, allow_deferred=True)


def test_message_must_be_string() -> None:
    with pytest.raises(PveHistoryValidationError, match="message 必須是字串"):
        _merge(None, message=123)


def test_history_must_be_list() -> None:
    with pytest.raises(PveHistoryValidationError, match="messages 必須是陣列"):
        _merge({"role": "user"})


def test_message_and_history_are_mutually_exclusive() -> None:
    with pytest.raises(PveHistoryValidationError, match="互斥"):
        _merge([_USER], message="hi")


def test_message_or_history_is_required() -> None:
    with pytest.raises(PveHistoryValidationError, match="至少需要一項"):
        _merge(None, message="  ")


def test_oversized_non_ssh_tool_content_is_compacted() -> None:
    big = json.dumps({"rows": ["y" * 100 for _ in range(200)]})
    messages = _merge([_USER, _assistant(_call()), _tool(big)])
    assert json.loads(messages[-1]["content"])["truncated"] is True
