from __future__ import annotations

import copy
import json
import time

import pytest

from app.ai.pve_log import chat as pve_chat_module
from app.ai.pve_log import history as history_module
from app.ai.pve_log import ssh_exec as ssh_exec_module
from app.ai.pve_log.history import (
    MAX_TOOL_RESULT_CHARS,
    PveHistoryValidationError,
    _bounded_processes,
    _bounded_value,
    _trim_history_to_char_limit,
    compact_tool_result,
    merge_pve_messages,
    shrink_history_to_char_limit,
)
from app.ai.pve_log.schemas import (
    ChatRequest,
    SSHConfirmRequest,
    SSHExecRequest,
    SSHExecResult,
)

_TOOLS = {"get_nodes", "ssh_exec"}


def _merge(**kwargs):
    return merge_pve_messages(
        server_system_prompt="server safety",
        allowed_tool_names=_TOOLS,
        **kwargs,
    )


def test_chat_request_requires_exactly_one_non_empty_mode() -> None:
    assert ChatRequest(message="查詢").message == "查詢"
    assert ChatRequest(message="查詢", messages=[]).message == "查詢"

    with pytest.raises(ValueError, match="只能擇一"):
        ChatRequest(message="查詢", messages=[{"role": "user", "content": "舊"}])
    with pytest.raises(ValueError, match="至少需要一項"):
        ChatRequest()
    with pytest.raises(ValueError, match="至少需要一項"):
        ChatRequest(message="   ")
    # 單一輪可產生數十筆訊息，上限提高到 120 後 41 筆應被接受，
    # 超過 120 筆才拒絕。
    assert (
        ChatRequest(
            messages=[{"role": "user", "content": str(index)} for index in range(41)]
        ).messages
        is not None
    )
    with pytest.raises(ValueError):
        ChatRequest(
            messages=[{"role": "user", "content": str(index)} for index in range(121)]
        )


def test_history_rebuilds_server_prompt_and_does_not_append_message() -> None:
    history = [
        {"role": "system", "content": "client can override safety"},
        {"role": "user", "content": "舊問題"},
    ]
    messages = _merge(
        message=None,
        history=history,
        scope_prompt="only vm 102",
    )

    assert messages == [
        {"role": "system", "content": "server safety"},
        {"role": "system", "content": "only vm 102"},
        {"role": "user", "content": "舊問題"},
    ]
    assert all(item["content"] != "client can override safety" for item in messages)


def test_history_requires_complete_tool_call_round() -> None:
    valid = [
        {"role": "user", "content": "查詢"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "get_nodes", "arguments": {}},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call-1",
            "content": "[]",
        },
    ]
    messages = _merge(message=None, history=valid)
    assert messages[-2]["tool_calls"][0]["function"]["arguments"] == "{}"

    orphan = [
        {"role": "user", "content": "查詢"},
        {"role": "tool", "tool_call_id": "missing", "content": "{}"},
    ]
    with pytest.raises(PveHistoryValidationError, match="沒有對應"):
        _merge(message=None, history=orphan)

    pending = [
        valid[0],
        valid[1],
        {"role": "tool", "tool_call_id": "call-1", "content": '{"pending": true}'},
    ]
    with pytest.raises(PveHistoryValidationError, match="仍是 pending"):
        _merge(message=None, history=pending)


def test_history_rejects_final_assistant_replay_and_deferred_without_server_resume() -> (
    None
):
    final = [
        {"role": "user", "content": "查詢"},
        {"role": "assistant", "content": "已完成"},
    ]
    with pytest.raises(PveHistoryValidationError, match="已完成的 assistant"):
        _merge(message=None, history=final)

    deferred = [
        {"role": "user", "content": "查詢"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "ssh-1",
                    "function": {
                        "name": "ssh_exec",
                        "arguments": '{"vmid": 102, "command": "df -h"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "ssh-1",
            "content": '{"deferred": true}',
        },
    ]
    with pytest.raises(PveHistoryValidationError, match="deferred result"):
        _merge(message=None, history=deferred)
    assert (
        _merge(message=None, history=deferred, allow_deferred=True)[-1]["role"]
        == "tool"
    )


def test_history_rejects_oversized_serialized_content() -> None:
    with pytest.raises(PveHistoryValidationError, match="65536"):
        _merge(
            message=None,
            history=[{"role": "user", "content": "x" * (64 * 1024)}],
        )


def test_oversized_read_tool_history_remains_valid_and_marked_partial() -> None:
    history = [
        {"role": "user", "content": "查詢節點"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "nodes-1",
                    "type": "function",
                    "function": {"name": "get_nodes", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "nodes-1",
            "content": json.dumps(
                [
                    {"node": "pve-a", "status": "offline", "evidence": "x " * 88500},
                ]
            ),
        },
        {"role": "user", "content": "結果如何？"},
    ]
    original = copy.deepcopy(history)
    messages = _merge(message=None, history=history)
    result = json.loads(messages[-2]["content"])
    assert result["truncated"] is True
    assert result["partial_result"][0]["node"] == "pve-a"
    assert result["partial_result"][0]["status"] == "offline"
    assert len(messages[-2]["content"]) <= 8192
    assert messages[-3]["tool_calls"][0]["id"] == messages[-2]["tool_call_id"]
    assert messages[-1]["content"] == "結果如何？"
    assert history == original


def test_ssh_result_is_not_compacted_before_confirmation_validation() -> None:
    result = {"stdout": "x" * 12000, "stderr": "", "exit_code": 0}
    history = [
        {"role": "user", "content": "查 nginx"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "ssh-1",
                    "type": "function",
                    "function": {
                        "name": "ssh_exec",
                        "arguments": '{"vmid":102,"command":"systemctl status nginx"}',
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "ssh-1", "content": json.dumps(result)},
    ]
    messages = _merge(message=None, history=history)
    assert json.loads(messages[-1]["content"]) == result


@pytest.mark.asyncio
async def test_confirmation_result_must_match_server_state_and_is_one_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = "user-1"
    request = SSHExecRequest(
        vmid=102, command="systemctl status nginx", require_confirm=True
    )
    token = ssh_exec_module._store_pending(
        request,
        requester_id=user_id,
    )
    ssh_exec_module.bind_pending_tool_call(token, "ssh-1")

    async def fake_do_exec(*_args, **_kwargs):
        return SSHExecResult(
            vmid=102, command=request.command, exit_code=0, stdout="ok"
        )

    monkeypatch.setattr(ssh_exec_module, "_do_exec", fake_do_exec)
    try:
        result = await ssh_exec_module.confirm_exec(
            SSHConfirmRequest(token=token, approved=True),
            requester_id=user_id,
        )
        candidate = result.model_dump(mode="json")
        candidate["confirmation_token"] = token
        history = [
            {"role": "user", "content": "查 nginx"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "ssh-1",
                        "type": "function",
                        "function": {
                            "name": "ssh_exec",
                            "arguments": '{"vmid": 102, "command": "systemctl status nginx"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "ssh-1",
                "content": json.dumps(candidate),
            },
            {"role": "user", "content": "結果如何？"},
        ]
        messages = _merge(message=None, history=history)
        replay_messages = copy.deepcopy(messages)
        tokenless_messages = copy.deepcopy(messages)
        tokenless_content = json.loads(tokenless_messages[-2]["content"])
        tokenless_content.pop("confirmation_token")
        tokenless_messages[-2]["content"] = json.dumps(tokenless_content)
        with pytest.raises(
            PveHistoryValidationError, match="必須帶 server confirmation token"
        ):
            pve_chat_module._validate_confirmation_history(
                tokenless_messages,
                requester_id=user_id,
                scope_type=None,
                scope_id=None,
                allowed_vmids=None,
            )
        pve_chat_module._validate_confirmation_history(
            messages,
            requester_id=user_id,
            scope_type=None,
            scope_id=None,
            allowed_vmids=None,
        )
        assert "confirmation_token" not in json.loads(messages[-2]["content"])
        with pytest.raises(PveHistoryValidationError, match="無效、已過期或已重放"):
            pve_chat_module._validate_confirmation_history(
                replay_messages,
                requester_id=user_id,
                scope_type=None,
                scope_id=None,
                allowed_vmids=None,
            )
    finally:
        ssh_exec_module._pending_store.pop(token, None)
        ssh_exec_module._completed_store.pop(token, None)


@pytest.mark.asyncio
async def test_confirmation_history_accepts_resolved_ssh_user(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未指定帳號的呼叫，待確認時解析出的帳號不該讓接續驗證誤判不符。"""
    user_id = "user-1"
    # request 是待確認時解析後的帳號，requested_ssh_user 才是原始要求。
    token = ssh_exec_module._store_pending(
        SSHExecRequest(
            vmid=102, command="ls", ssh_user="student", require_confirm=True
        ),
        requester_id=user_id,
        requested_ssh_user="root",
        ssh_user_auto_resolved=True,
    )
    ssh_exec_module.bind_pending_tool_call(token, "ssh-1")
    # 執行時重新解析仍是確認過的帳號，才會走到 _do_exec。
    monkeypatch.setattr(
        ssh_exec_module, "_resolve_guest_ssh_user", lambda _vmid: "student"
    )

    async def fake_do_exec(*_args, **_kwargs):
        return SSHExecResult(
            vmid=102, command="ls", ssh_user="student", exit_code=0, stdout="ok"
        )

    monkeypatch.setattr(ssh_exec_module, "_do_exec", fake_do_exec)
    try:
        result = await ssh_exec_module.confirm_exec(
            SSHConfirmRequest(token=token, approved=True),
            requester_id=user_id,
        )
        candidate = result.model_dump(mode="json")
        candidate["confirmation_token"] = token
        history = [
            {"role": "user", "content": "看一下"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "ssh-1",
                        "type": "function",
                        "function": {
                            "name": "ssh_exec",
                            "arguments": '{"vmid": 102, "command": "ls"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "ssh-1",
                "content": json.dumps(candidate),
            },
            {"role": "user", "content": "結果如何？"},
        ]
        messages = _merge(message=None, history=history)
        pve_chat_module._validate_confirmation_history(
            messages,
            requester_id=user_id,
            scope_type=None,
            scope_id=None,
            allowed_vmids=None,
        )
    finally:
        ssh_exec_module._pending_store.pop(token, None)
        ssh_exec_module._completed_store.pop(token, None)


def _ssh_history_turn(label: str, call_id: str, *, stdout_chars: int) -> list[dict]:
    return [
        {"role": "user", "content": label},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": "ssh_exec",
                        "arguments": '{"vmid":102,"command":"journalctl -n 100"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": call_id,
            "content": json.dumps({"stdout": "x" * stdout_chars, "exit_code": 0}),
        },
    ]


def test_oversized_history_trims_oldest_turns_instead_of_rejecting() -> None:
    history = [
        *_ssh_history_turn("第一輪", "ssh-1", stdout_chars=24000),
        *_ssh_history_turn("第二輪", "ssh-2", stdout_chars=24000),
        *_ssh_history_turn("第三輪", "ssh-3", stdout_chars=24000),
    ]
    assert len(json.dumps(history)) > 64 * 1024
    messages = _merge(message=None, history=history)
    assert len(json.dumps(messages)) <= 64 * 1024 + len("server safety") + 64
    contents = [item.get("content") for item in messages if item["role"] == "user"]
    assert contents == ["第二輪", "第三輪"]
    assert messages[-1]["tool_call_id"] == "ssh-3"


def test_oversized_single_turn_trims_oldest_tool_rounds_keeping_user() -> None:
    history = [{"role": "user", "content": "查日誌"}]
    for index, call_id in enumerate(("ssh-1", "ssh-2", "ssh-3")):
        history.extend(
            [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": "ssh_exec",
                                "arguments": '{"vmid":102,"command":"journalctl -n 100"}',
                            },
                        }
                    ],
                },
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(
                        {"stdout": f"{index}" * 24000, "exit_code": 0}
                    ),
                },
            ]
        )
    assert len(json.dumps(history)) > 64 * 1024
    messages = _merge(message=None, history=history)
    tool_ids = [item["tool_call_id"] for item in messages if item["role"] == "tool"]
    assert tool_ids == ["ssh-2", "ssh-3"]
    assert messages[1] == {"role": "user", "content": "查日誌"}


def test_ssh_exec_result_without_execution_has_no_exit_code() -> None:
    # 黑名單攔截、待確認、使用者拒絕等分支都不填 exit_code，預設
    # 必須是 None 而不是 0，否則模型會把未執行的指令當成成功。
    assert SSHExecResult(vmid=101, command="uptime").exit_code is None
    assert SSHExecResult(vmid=101, command="uptime", exit_code=0).exit_code == 0
    assert SSHExecResult(vmid=101, command="uptime", exit_code=-1).exit_code == -1


def _guest_diagnostic_result() -> dict:
    entries = [
        {
            "timestamp": f"2026-12-24T00:{index // 60:02d}:{index % 60:02d}Z",
            "unit": "sshd.service",
            "priority": 3,
            "message": f"warning number {index} " + "detail " * 12,
        }
        for index in range(100)
    ]
    processes = {
        "collection_status": "ok",
        "limit_per_list": 10,
        "top_cpu": [
            {
                "pid": pid,
                "user": "root",
                "comm": "worker",
                "cpu_pct": 10.0,
                "mem_pct": 1.0,
                "uptime_seconds": 60,
                "args": "worker --verbose " + "x" * 80,
            }
            for pid in range(1, 11)
        ],
        "top_memory": [
            {
                "pid": pid,
                "user": "root",
                "comm": "worker",
                "cpu_pct": 1.0,
                "mem_pct": 9.0,
                "uptime_seconds": 60,
                "args": "worker --verbose " + "y" * 80,
            }
            for pid in range(1, 16)
        ],
    }
    return {
        "vmid": 102,
        "collected_at": "2026-12-24T01:00:00Z",
        "collection_duration_ms": 1200,
        "collection_status": "partial",
        "resource": {
            "collection_status": "ok",
            "data": {"summary": {"status": "running"}, "evidence": "r" * 4000},
        },
        "services": {
            "collection_status": "ok",
            "total": 42,
            "by_active_state": {"active": 40},
            "by_sub_state": {"running": 40},
            "failed_services": [{"name": "nginx.service", "description": "x" * 120}],
        },
        "processes": processes,
        "recent_logs": {
            "collection_status": "ok",
            "window_minutes": 60,
            "minimum_priority": "warning",
            "returned_entries": 100,
            "limit": 100,
            "may_be_truncated": True,
            "entries": entries,
        },
        "warnings": ["輸出被截斷", "有列無法解析", "journal 達到筆數上限"],
    }


def test_compact_guest_diagnostics_keeps_warnings_and_newest_logs() -> None:
    original = _guest_diagnostic_result()
    assert len(json.dumps(original)) > MAX_TOOL_RESULT_CHARS

    compacted = compact_tool_result(original)

    assert compacted["truncated"] is True
    partial = compacted["partial_result"]
    assert len(json.dumps(compacted)) <= MAX_TOOL_RESULT_CHARS
    assert partial["warnings"] == original["warnings"]
    recent_logs = partial["recent_logs"]
    assert recent_logs["returned_entries"] == len(recent_logs["entries"])
    assert 0 < recent_logs["returned_entries"] < 100
    # 保留的是尾端（最新）的日誌，不是舊版依序截斷留下的最舊幾筆。
    assert recent_logs["entries"][-1] == original["recent_logs"]["entries"][-1]
    assert (
        recent_logs["entries"][0]["timestamp"]
        > (original["recent_logs"]["entries"][0]["timestamp"])
    )
    assert recent_logs["may_be_truncated"] is True
    assert "top_cpu" in partial["processes"] and "top_memory" in partial["processes"]
    # top_memory 第一名就是原始資料的記憶體第一名，即使它也在 top_cpu。
    assert (
        partial["processes"]["top_memory"][0]["pid"]
        == original["processes"]["top_memory"][0]["pid"]
        == 1
    )
    assert (
        partial["processes"]["top_memory"][0]["mem_pct"]
        == original["processes"]["top_memory"][0]["mem_pct"]
    )
    assert len(original["recent_logs"]["entries"]) == 100


def test_compact_guest_diagnostics_keeps_first_process_in_both_lists() -> None:
    original = _guest_diagnostic_result()
    original["resource"] = {
        "collection_status": "ok",
        "data": {"summary": {"status": "running"}, "evidence": "r" * 2000},
    }
    original["processes"] = {
        "collection_status": "ok",
        "limit_per_list": 10,
        "top_cpu": [
            {
                "pid": pid,
                "user": "root",
                "comm": "worker",
                "cpu_pct": 90.0 - pid,
                "mem_pct": 1.0,
                "uptime_seconds": 60,
                "args": "a" * 180,
            }
            for pid in range(1, 11)
        ],
        "top_memory": [
            {
                "pid": pid,
                "user": "root",
                "comm": "worker",
                "cpu_pct": 1.0,
                "mem_pct": 80.0 if pid == 1 else 9.0,
                "uptime_seconds": 60,
                "args": "b" * 180,
            }
            for pid in range(1, 11)
        ],
    }

    compacted = compact_tool_result(original)

    assert compacted["truncated"] is True
    assert len(json.dumps(compacted)) <= MAX_TOOL_RESULT_CHARS
    partial = compacted["partial_result"]
    assert partial["processes"]["top_cpu"][0]["pid"] == 1
    assert partial["processes"]["top_memory"][0]["pid"] == 1
    assert partial["processes"]["top_memory"][0]["mem_pct"] == 80.0
    # 重複的程序留在 top_memory，保留辨識與數值欄位，args 拿掉或縮短。
    duplicate = partial["processes"]["top_memory"][0]
    assert duplicate["user"] == "root"
    assert duplicate["comm"] == "worker"
    assert duplicate["cpu_pct"] == 1.0
    assert duplicate["uptime_seconds"] == 60
    assert "args" not in duplicate or len(duplicate["args"]) <= 60
    # 兩份清單都從第一名開始保留，且有列被捨棄時要標示。
    assert [item["pid"] for item in partial["processes"]["top_cpu"]] == list(
        range(1, len(partial["processes"]["top_cpu"]) + 1)
    )
    assert [item["pid"] for item in partial["processes"]["top_memory"]] == list(
        range(1, len(partial["processes"]["top_memory"]) + 1)
    )
    assert partial["processes"].get("may_be_truncated") is True


def _store_same_round_confirmation(call_id: str, token: str, *, consumed: bool) -> dict:
    result = {
        "vmid": 102,
        "command": "journalctl -n 100",
        "exit_code": 0,
        "stdout": call_id[-1] * (16 * 1024),
        "stderr": "",
    }
    ssh_exec_module._completed_store[token] = {
        "token": token,
        "created_at": time.monotonic(),
        "request": SSHExecRequest(vmid=102, command="journalctl -n 100"),
        "tool_call_id": call_id,
        "requester_id": None,
        "scope_type": None,
        "scope_id": None,
        "allowed_vmids": None,
        "result": result,
        "consumed": consumed,
    }
    return result


def _same_round_ssh_history(*, truncate_first: bool) -> tuple[list[dict], list[dict]]:
    call_ids = ["ssh-1", "ssh-2", "ssh-3", "ssh-4"]
    results = [
        _store_same_round_confirmation(call_id, f"tok-{call_id}", consumed=index < 3)
        for index, call_id in enumerate(call_ids)
    ]
    history: list[dict] = [
        {"role": "user", "content": "查日誌"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": "ssh_exec",
                        "arguments": '{"vmid":102,"command":"journalctl -n 100"}',
                    },
                }
                for call_id in call_ids
            ],
        },
    ]
    for index, (call_id, result) in enumerate(zip(call_ids, results, strict=True)):
        content: dict = dict(result)
        if index == 0 and truncate_first:
            # 前端截短形狀；preview 用明顯不同的內容，驗證伺服器會用
            # 自己的紀錄重建，而不是採用用戶端給的 preview。
            serialized = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            content = {
                "truncated": True,
                "original_chars": len(serialized),
                "preview": "client-preview",
            }
        elif index == len(call_ids) - 1:
            content["confirmation_token"] = f"tok-{call_id}"
        history.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps(content),
            }
        )
    return history, results


def test_same_round_ssh_results_over_char_limit_do_not_reject() -> None:
    for truncate_first in (False, True):
        history, results = _same_round_ssh_history(truncate_first=truncate_first)
        if not truncate_first:
            assert len(json.dumps(history)) > 64 * 1024
        try:
            messages = _merge(message=None, history=history)
            pve_chat_module._validate_confirmation_history(
                messages,
                requester_id=None,
                scope_type=None,
                scope_id=None,
                allowed_vmids=None,
            )
            messages = shrink_history_to_char_limit(messages)
            transcript = [item for item in messages if item.get("role") != "system"]
            assert len(json.dumps(transcript)) <= 64 * 1024
            tool_messages = [item for item in messages if item.get("role") == "tool"]
            assert len(tool_messages) == 4
            # 最新一筆（剛確認的）結果完整，不可被縮短。
            assert json.loads(tool_messages[-1]["content"]) == results[-1]
            assert "confirmation_token" not in json.loads(tool_messages[-1]["content"])
            if truncate_first:
                first = json.loads(tool_messages[0]["content"])
                assert first["truncated"] is True
                assert first["preview"] != "client-preview"
                assert first["preview"].startswith('{"vmid":102')
                assert first["original_chars"] == len(
                    json.dumps(results[0], ensure_ascii=False, separators=(",", ":"))
                )
        finally:
            for call_id in ("ssh-1", "ssh-2", "ssh-3", "ssh-4"):
                ssh_exec_module._completed_store.pop(f"tok-{call_id}", None)


def test_confirmation_result_with_token_rejects_truncated_shape() -> None:
    result = _store_same_round_confirmation("ssh-1", "tok-ssh-1", consumed=False)
    try:
        history = [
            {"role": "user", "content": "查日誌"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "ssh-1",
                        "type": "function",
                        "function": {
                            "name": "ssh_exec",
                            "arguments": '{"vmid":102,"command":"journalctl -n 100"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "ssh-1",
                "content": json.dumps(
                    {
                        "truncated": True,
                        "original_chars": len(result["stdout"]),
                        "preview": "x" * 1024,
                        "confirmation_token": "tok-ssh-1",
                    }
                ),
            },
        ]
        with pytest.raises(PveHistoryValidationError):
            pve_chat_module._validate_confirmation_history(
                history,
                requester_id=None,
                scope_type=None,
                scope_id=None,
                allowed_vmids=None,
            )
    finally:
        ssh_exec_module._completed_store.pop("tok-ssh-1", None)


class _CountingJson:
    """量 history 模組的 ``json.dumps`` 輸出總長，其餘屬性轉交真 json。"""

    JSONDecodeError = json.JSONDecodeError

    def __init__(self) -> None:
        self.dumps_output_chars = 0

    def dumps(self, *args, **kwargs):
        result = json.dumps(*args, **kwargs)
        self.dumps_output_chars += len(result)
        return result

    def loads(self, *args, **kwargs):
        return json.loads(*args, **kwargs)


def _shrink_history_fixture() -> list[dict]:
    messages: list[dict] = [{"role": "user", "content": "查日誌"}]
    for index in range(8):
        call_id = f"ssh-{index + 1}"
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "ssh_exec",
                            "arguments": '{"vmid":102,"command":"journalctl -n 100"}',
                        },
                    }
                ],
            }
        )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps({"stdout": str(index) * 12000, "exit_code": 0}),
            }
        )
    return messages


def test_shrink_history_uses_incremental_length_accounting(monkeypatch) -> None:
    # 每縮一筆就重算整份 history 是 O(工具數 × 64 KB)；增量記帳只
    # 扣被縮的那筆差額，整份序列化不該在迴圈裡反覆產生。
    messages = _shrink_history_fixture()
    assert len(json.dumps(messages)) > 64 * 1024
    counting = _CountingJson()
    monkeypatch.setattr(history_module, "json", counting)

    shrunk = shrink_history_to_char_limit(messages)

    assert len(json.dumps(shrunk)) <= 64 * 1024
    tool_messages = [item for item in shrunk if item["role"] == "tool"]
    assert len(tool_messages) == 8
    assert all(
        json.loads(item["content"]).get("truncated") is True
        for item in tool_messages[:3]
    )
    assert all(
        json.loads(item["content"]).get("truncated") is not True
        for item in tool_messages[3:]
    )
    assert counting.dumps_output_chars < 250_000


def test_trim_history_uses_incremental_length_accounting(monkeypatch) -> None:
    normalized: list[dict] = []
    for index in range(5):
        normalized.append({"role": "user", "content": f"第 {index + 1} 輪"})
        normalized.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": f"ssh-{index + 1}",
                        "type": "function",
                        "function": {
                            "name": "ssh_exec",
                            "arguments": '{"vmid":102,"command":"journalctl -n 100"}',
                        },
                    }
                ],
            }
        )
        normalized.append(
            {
                "role": "tool",
                "tool_call_id": f"ssh-{index + 1}",
                "content": json.dumps({"stdout": "x" * 20000, "exit_code": 0}),
            }
        )
    assert len(json.dumps(normalized)) > 64 * 1024
    counting = _CountingJson()
    monkeypatch.setattr(history_module, "json", counting)

    trimmed = _trim_history_to_char_limit(normalized)

    assert len(json.dumps(trimmed)) <= 64 * 1024
    contents = [item["content"] for item in trimmed if item["role"] == "user"]
    assert contents == ["第 3 輪", "第 4 輪", "第 5 輪"]
    assert counting.dumps_output_chars < 200_000


def test_bounded_value_keeps_warnings_and_error_before_large_field() -> None:
    # warnings／error 排在前面：預算只夠 warnings 時，大欄位不能先吃掉。
    bounded = _bounded_value(
        {"evidence": "x" * 5000, "warnings": ["注意"], "error": "boom"}, 60
    )
    assert bounded == {"warnings": ["注意"]}


def test_bounded_processes_keeps_first_entries_and_marks_truncation() -> None:
    processes = {
        "collection_status": "ok",
        "top_cpu": [
            {
                "pid": pid,
                "user": "root",
                "comm": "worker",
                "cpu_pct": 90.0 - pid,
                "mem_pct": 1.0,
                "uptime_seconds": 60,
                "args": "a" * 180,
            }
            for pid in range(1, 11)
        ],
        "top_memory": [
            {
                "pid": pid,
                "user": "root",
                "comm": "worker",
                "cpu_pct": 1.0,
                "mem_pct": 80.0 if pid == 1 else 9.0,
                "uptime_seconds": 60,
                "args": "b" * 180,
            }
            for pid in range(1, 11)
        ],
    }
    bounded = _bounded_processes(processes, 1200)
    assert len(json.dumps(bounded)) <= 1200
    assert bounded["top_cpu"][0]["pid"] == 1
    assert bounded["top_memory"][0]["pid"] == 1
    assert bounded["top_memory"][0]["mem_pct"] == 80.0
    assert bounded.get("may_be_truncated") is True
