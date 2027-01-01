"""Coverage tests for app.ai.pve_log.chat helpers and agent-loop branches."""

import asyncio
import json
import logging
import time
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.ai.pve_log import chat as chat_mod
from app.ai.pve_log import collector
from app.ai.pve_log import history as history_mod
from app.ai.pve_log import ssh_exec as ssh_mod
from app.ai.pve_log.guest_diagnostics import (
    ERROR_CODE_CONNECTION_FAILED,
    GUEST_DIAGNOSTIC_PROBES,
    ProbeResult,
)
from app.ai.pve_log.history import PveHistoryValidationError, merge_pve_messages
from app.ai.pve_log.schemas import ChatRequest, SSHExecRequest, SSHExecResult
from app.ai.role_contracts import AdherenceReason, AdherenceResult, AdherenceVerdict
from app.infrastructure.ai import VLLMRequestProfile
from app.infrastructure.ai.vllm_client import VLLMEmptyContentError, VLLMProfileError


@pytest.fixture(autouse=True)
def _fresh_ssh_stores(monkeypatch):
    monkeypatch.setattr(ssh_mod, "_pending_store", {})
    monkeypatch.setattr(ssh_mod, "_completed_store", {})


def _settings(**overrides: Any) -> SimpleNamespace:
    values = {
        "VLLM_BASE_URL": "http://vllm/v1",
        "VLLM_MODEL_NAME": "test-model",
        "VLLM_TIMEOUT": 30,
        "VLLM_CHAT_MAX_TOKENS": 4096,
        "VLLM_TOOL_TEMPERATURE": 0.1,
        "VLLM_ENABLE_THINKING": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _patch_model(monkeypatch, responses: list[Any], *, adherence_tokens: int = 0):
    monkeypatch.setattr(chat_mod, "settings", _settings())

    async def fake_completion(_payload, *, profile, timeout, request_id=None):
        del profile, timeout, request_id
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    async def allow(*_args, **_kwargs):
        return AdherenceResult(
            AdherenceVerdict.ALLOW,
            AdherenceReason.NONE,
            completion_tokens=adherence_tokens,
        )

    monkeypatch.setattr(chat_mod.vllm_client, "create_chat_completion", fake_completion)
    monkeypatch.setattr(chat_mod, "check_adherence", allow)


def _tool_response(name: str, arguments: str = "{}", call_id: str = "call-1", **extra):
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": name, "arguments": arguments},
                        }
                    ],
                }
            }
        ],
        **extra,
    }


def _text_response(text: str = "完成", **extra):
    return {"choices": [{"message": {"role": "assistant", "content": text}}], **extra}


def _workflow_record(caplog):
    return next(
        record
        for record in caplog.records
        if getattr(record, "event", None) == "ai_workflow_finished"
    )


def _capture_usage(monkeypatch):
    recorded: list[dict[str, Any]] = []
    monkeypatch.setattr(
        chat_mod, "record_ai_template_call", lambda **kwargs: recorded.append(kwargs)
    )
    return recorded


# ── 工具執行 helpers ─────────────────────────────────────────────────────


def test_execute_tool_sync_wraps_non_dict_results_with_warning() -> None:
    # 收集錯誤應在這次 execute 內產生（collector 的真實行為），
    # 呼叫前就存在的無關錯誤不應讓本次結果帶警告。
    context = SimpleNamespace(errors=[])

    def _execute(*_a, **_k):
        context.errors.append("節點清單：boom")
        return [1, 2]

    context.execute = _execute
    result = chat_mod._execute_tool_sync(context, "get_nodes", {})
    assert result["data"] == [1, 2]
    assert result["error"]


def test_execute_tool_sync_does_not_carry_unrelated_collection_errors() -> None:
    # LXC 201 的 interfaces 失敗不應讓後續完整的 get_nodes／get_cluster
    # 帶警告；但同一個 vmid 的詳情仍要保留警告，別的 vmid 不受影響。
    context = SimpleNamespace(
        execute=lambda *_a, **_k: {"ok": True},
        errors=["lxc 201 interfaces：boom"],
    )
    assert "error" not in chat_mod._execute_tool_sync(context, "get_nodes", {})
    assert "error" not in chat_mod._execute_tool_sync(context, "get_cluster", {})
    detail = chat_mod._execute_tool_sync(context, "get_resource_detail", {"vmid": 201})
    assert detail["error"]
    other = chat_mod._execute_tool_sync(context, "get_resource_detail", {"vmid": 202})
    assert "error" not in other


def test_execute_tool_sync_storage_error_only_affects_its_node() -> None:
    context = SimpleNamespace(
        execute=lambda *_a, **_k: {"ok": True},
        errors=["節點 pve-a 儲存空間：down"],
    )
    assert "error" not in chat_mod._execute_tool_sync(
        context, "get_storage", {"node": "pve-b"}
    )
    assert chat_mod._execute_tool_sync(context, "get_storage", {"node": "pve-a"})[
        "error"
    ]
    assert chat_mod._execute_tool_sync(context, "get_storage", {})["error"]


async def test_execute_ssh_tool_normalizes_null_optional_params_and_uses_default_user(
    monkeypatch,
) -> None:
    captured: list[SSHExecRequest] = []

    async def fake_ssh_exec(req, **_kwargs):
        captured.append(req)
        return SSHExecResult(
            vmid=req.vmid,
            command=req.command,
            ssh_user=req.ssh_user,
            exit_code=0,
            stdout="ok",
        )

    monkeypatch.setattr(ssh_mod, "ssh_exec", fake_ssh_exec)
    monkeypatch.setattr(
        chat_mod, "settings", SimpleNamespace(ssh_default_user="ubuntu")
    )

    result = await chat_mod._execute_ssh_tool(
        {
            "vmid": 101,
            "command": "df -h",
            "reason": None,
            "ssh_user": None,
            "ssh_port": None,
        }
    )
    assert captured[0].ssh_user == "ubuntu"
    assert captured[0].ssh_port == 22
    assert result["reason"] not in {"None", ""}

    captured.clear()
    await chat_mod._execute_ssh_tool(
        {
            "vmid": 101,
            "command": "df -h",
            "reason": "查磁碟",
            "ssh_user": "admin",
            "ssh_port": 2222,
        }
    )
    assert captured[0].ssh_user == "admin"
    assert captured[0].ssh_port == 2222

    blocked = await chat_mod._execute_ssh_tool(
        {"vmid": 101, "command": "df -h", "ssh_user": None},
        allowed_vmids={999},
    )
    assert blocked["ssh_user"] == "ubuntu"


async def test_execute_ssh_tool_validates_args_and_scope() -> None:
    missing = await chat_mod._execute_ssh_tool({"vmid": "x"})
    assert missing["pending"] is False
    assert missing["error"]

    blocked = await chat_mod._execute_ssh_tool(
        {"vmid": 5, "command": "ls"}, allowed_vmids={6}
    )
    assert blocked["blocked"] is True


async def test_guest_diagnostics_without_context_still_probes(monkeypatch) -> None:
    async def failed_batch(vmid, probes, **_kwargs):
        del vmid
        return {
            probe.name: ProbeResult(
                name=probe.name, error_code=ERROR_CODE_CONNECTION_FAILED
            )
            for probe in probes
        }

    monkeypatch.setattr(ssh_mod, "run_guest_probe_batch", failed_batch)
    result = await chat_mod._execute_guest_diagnostics_tool({"vmid": 7}, context=None)
    assert result["resource"]["error_code"] == "contextUnavailable"
    assert len(GUEST_DIAGNOSTIC_PROBES) > 0
    assert len(result["warnings"]) >= 2


def test_deferred_ssh_result_without_valid_args() -> None:
    result = chat_mod._deferred_ssh_result({})
    assert result["deferred"] is True
    assert "vmid" not in result


def test_next_deferred_ssh_call_edge_cases() -> None:
    messages = [
        {"role": "tool", "tool_call_id": "x", "content": "not json"},
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "c1", "function": {"name": "get_nodes", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": "c1", "content": '{"deferred": true}'},
    ]
    assert chat_mod._next_deferred_ssh_call(messages) is None


def test_canonicalize_tool_calls_edge_cases() -> None:
    no_list = chat_mod._canonicalize_model_tool_calls(
        {"content": "x", "tool_calls": "bad"}, reserved_ids=set()
    )
    assert "tool_calls" not in no_list

    result = chat_mod._canonicalize_model_tool_calls(
        {
            "tool_calls": [
                "not-a-dict",
                {"id": "taken", "function": {"name": "get_nodes", "arguments": "{}"}},
                {"id": "  ", "function": {"name": "get_storage", "arguments": {}}},
            ]
        },
        reserved_ids={"taken"},
    )
    ids = [call["id"] for call in result["tool_calls"]]
    assert len(ids) == 2
    assert "taken" not in ids
    assert all(call_id.startswith("call_") for call_id in ids)


def test_reserved_tool_call_ids_collects_tool_call_ids_not_message_ids() -> None:
    # 保留集合要收的是每個 tool_call 的 id，不是 assistant 訊息本身的 id；
    # 空白、非字串與沒有 id 的項目不計入。
    messages = [
        {
            "id": "msg-1",
            "role": "assistant",
            "tool_calls": [
                {"id": " call_0 ", "function": {"name": "get_nodes"}},
                {"id": "", "function": {"name": "get_nodes"}},
                {"id": 42, "function": {"name": "get_nodes"}},
                {"function": {"name": "get_nodes"}},
            ],
        },
        {"role": "assistant", "tool_calls": [{"id": "call_1"}]},
        {"role": "tool", "tool_call_id": "call_0", "content": "{}"},
        {"role": "user", "content": "hi"},
    ]
    assert chat_mod._reserved_tool_call_ids(messages) == {"call_0", "call_1"}
    assert chat_mod._transcript_message_count(messages) == 4


def test_canonicalize_regenerates_model_supplied_ids() -> None:
    # 模型可能用 call_0 這類固定編號；即使本次沒有衝突也不沿用，
    # 否則不同對話會以同一 id 查到行程共用的 SSH 確認紀錄。
    result = chat_mod._canonicalize_model_tool_calls(
        {
            "tool_calls": [
                {"id": "call_0", "function": {"name": "get_nodes", "arguments": "{}"}},
                {
                    "id": "call_0",
                    "function": {"name": "get_storage", "arguments": "{}"},
                },
            ]
        },
        reserved_ids=set(),
    )
    ids = [call["id"] for call in result["tool_calls"]]
    assert len(ids) == 2
    assert len(set(ids)) == 2
    assert "call_0" not in ids


def test_small_parsers() -> None:
    assert chat_mod._parse_tool_arguments({"a": 1}) == {"a": 1}
    assert chat_mod._parse_tool_arguments(5) is None
    assert chat_mod._completion_tokens_used({"usage": {}}, 9) == 9
    assert (
        chat_mod._completion_tokens_used({"usage": {"completion_tokens": "x"}}, 9) == 9
    )
    assert chat_mod._latest_user_request([{"role": "assistant", "content": "x"}]) == ""
    evidence = chat_mod._pve_tool_evidence(
        [{"role": "tool", "tool_call_id": "c1", "content": "raw text"}]
    )
    assert evidence[0]["result"] == {"output": "raw text"}


# ── 確認紀錄驗證 ─────────────────────────────────────────────────────────


_RESULT = {"vmid": 1, "command": "ls", "exit_code": 0, "stdout": "ok"}


def _record(token: str = "tok", **overrides: Any) -> dict[str, Any]:
    record = {
        "token": token,
        "created_at": time.monotonic(),
        "request": SSHExecRequest(vmid=1, command="ls"),
        "tool_call_id": "c1",
        "requester_id": None,
        "scope_type": None,
        "scope_id": None,
        "allowed_vmids": None,
        "result": dict(_RESULT),
        "consumed": False,
    }
    record.update(overrides)
    ssh_mod._completed_store[token] = record
    return record


def _history(
    content: Any,
    *,
    arguments: str = '{"vmid": 1, "command": "ls"}',
    tool_call_id: Any = "c1",
    extra_calls: tuple = (),
) -> list[dict[str, Any]]:
    return [
        {
            "role": "assistant",
            "tool_calls": [
                *extra_calls,
                {
                    "id": "c1",
                    "function": {"name": "ssh_exec", "arguments": arguments},
                },
            ],
        },
        {
            "role": "tool",
            "tool_call_id": tool_call_id,
            "content": content if isinstance(content, str) else json.dumps(content),
        },
    ]


def _validate(messages, allowed_vmids=None) -> None:
    chat_mod._validate_confirmation_history(
        messages,
        requester_id=None,
        scope_type=None,
        scope_id=None,
        allowed_vmids=allowed_vmids,
    )


def test_confirmation_history_accepts_and_skips_unrelated_items() -> None:
    _record()
    messages = _history(
        {**_RESULT, "reason": "r", "confirmation_token": "tok"},
        extra_calls=("not-a-dict",),
    )
    messages += [
        {"role": "tool", "tool_call_id": "c7", "content": "not json"},
        {"role": "tool", "tool_call_id": "c8", "content": "[1]"},
        {"role": "tool", "tool_call_id": None, "content": "{}"},
    ]
    _validate(messages)
    assert ssh_mod._completed_store["tok"]["consumed"] is True
    assert "confirmation_token" not in json.loads(messages[1]["content"])


@pytest.mark.parametrize(
    ("record_overrides", "history_kwargs", "content_overrides", "allowed"),
    [
        ({}, {"tool_call_id": None}, {}, None),
        ({"requester_id": "someone"}, {}, {}, None),
        ({"allowed_vmids": {1}}, {}, {}, None),
        ({"tool_call_id": "other"}, {}, {}, None),
        ({"tool_call_id": "c9"}, {"tool_call_id": "c9"}, {}, None),
        ({}, {"arguments": '{"vmid": "x", "command": "ls"}'}, {}, None),
        ({}, {"arguments": '{"vmid": 1, "command": "pwd"}'}, {}, None),
        ({"result": "bad"}, {}, {}, None),
        ({}, {}, {"evil": True}, None),
        ({}, {}, {"stdout": "tampered"}, None),
    ],
)
def test_confirmation_history_rejects_mismatches(
    record_overrides, history_kwargs, content_overrides, allowed
) -> None:
    _record(**record_overrides)
    content = {**_RESULT, "confirmation_token": "tok", **content_overrides}
    with pytest.raises(PveHistoryValidationError):
        _validate(_history(content, **history_kwargs), allowed_vmids=allowed)


def test_confirmation_history_accepts_already_consumed_result_without_token() -> None:
    _record(consumed=True)
    messages = _history({**_RESULT, "reason": "r"})
    _validate(messages)
    assert json.loads(messages[1]["content"])["reason"] == "r"


def test_confirmation_history_rejects_non_object_server_result() -> None:
    _record()
    with pytest.raises(PveHistoryValidationError, match="JSON object"):
        _validate(_history("[1]"))


def test_confirmation_history_rejects_concurrent_consumption(monkeypatch) -> None:
    _record()
    monkeypatch.setattr(ssh_mod, "consume_completed_confirmation", lambda _t: None)
    with pytest.raises(PveHistoryValidationError, match="其他請求"):
        _validate(_history({**_RESULT, "confirmation_token": "tok"}))


def test_confirmation_history_accepts_null_optional_ssh_params(monkeypatch) -> None:
    # 與 _execute_ssh_tool 共用正規化：null 的選填參數應視為預設值，
    # 而不是轉成字串 "None" 或拋 TypeError。
    monkeypatch.setattr(chat_mod, "settings", SimpleNamespace(ssh_default_user="root"))
    _record()
    messages = _history(
        {**_RESULT, "reason": "r", "confirmation_token": "tok"},
        arguments='{"vmid": 1, "command": "ls", "ssh_user": null, "ssh_port": null}',
    )
    _validate(messages)
    assert ssh_mod._completed_store["tok"]["consumed"] is True


def test_confirmation_history_ignores_non_ssh_call_with_colliding_id() -> None:
    # 沒帶 token 的結果只有在對應 assistant tool-call 是 ssh_exec 時
    # 才查共用確認紀錄；get_nodes 的相同 id 不應誤中別人的 SSH 紀錄。
    _record()
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {"id": "c1", "function": {"name": "get_nodes", "arguments": "{}"}}
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": json.dumps({"rows": []}),
        },
    ]
    _validate(messages)
    assert ssh_mod._completed_store["tok"]["consumed"] is False

    messages[1]["content"] = "[1]"
    _validate(messages)
    assert ssh_mod._completed_store["tok"]["consumed"] is False


# ── chat() agent loop ────────────────────────────────────────────────────


async def test_chat_requires_vllm_configuration(monkeypatch) -> None:
    monkeypatch.setattr(chat_mod, "settings", _settings(VLLM_BASE_URL=""))
    result = await chat_mod.chat(message="hi")
    assert result.error


async def test_deferred_resume_records_tool_failure(monkeypatch) -> None:
    _patch_model(monkeypatch, [_text_response("結束")])

    async def broken_ssh(*_args, **_kwargs):
        raise RuntimeError("ssh broke")

    monkeypatch.setattr(chat_mod, "_execute_ssh_tool", broken_ssh)
    history = [
        {"role": "user", "content": "看兩台"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "s1",
                    "type": "function",
                    "function": {
                        "name": "ssh_exec",
                        "arguments": '{"vmid":1,"command":"ls","reason":"a"}',
                    },
                },
                {
                    "id": "s2",
                    "type": "function",
                    "function": {
                        "name": "ssh_exec",
                        "arguments": '{"vmid":1,"command":"pwd","reason":"b"}',
                    },
                },
            ],
        },
        {"role": "tool", "tool_call_id": "s1", "content": '{"exit_code":0}'},
        {
            "role": "tool",
            "tool_call_id": "s2",
            "content": '{"deferred":true,"pending":false}',
        },
    ]
    result = await chat_mod.chat(history=history)
    assert result.reply == "結束"
    assert result.tools_called[0].result == {"error": "ssh broke"}


async def test_chat_token_budget_exhausted_before_next_round(monkeypatch) -> None:
    _patch_model(
        monkeypatch,
        [_tool_response("get_nodes", usage={"completion_tokens": 10})],
        adherence_tokens=20_000,
    )
    monkeypatch.setattr(collector.PveToolContext, "execute", lambda self, *_a, **_k: [])
    result = await chat_mod.chat(message="節點")
    assert result.reply == chat_mod.PVE_ADHERENCE_FALLBACK


async def test_chat_upstream_http_error(monkeypatch) -> None:
    request = httpx.Request("POST", "http://vllm/v1/chat/completions")
    error = httpx.HTTPStatusError(
        "bad",
        request=request,
        response=httpx.Response(503, text="down", request=request),
    )
    _patch_model(monkeypatch, [error])
    result = await chat_mod.chat(message="hi")
    assert "503" in result.error


@pytest.mark.parametrize(
    "error", [httpx.ReadTimeout("slow"), RuntimeError("connection reset")]
)
async def test_chat_connection_failure(monkeypatch, error) -> None:
    _patch_model(monkeypatch, [error])
    result = await chat_mod.chat(message="hi")
    assert result.error
    assert result.reply == ""


async def test_chat_empty_content_keeps_usage_and_reports_empty(
    monkeypatch, caplog
) -> None:
    # 正式 client 會把空內容變成 VLLMEmptyContentError；用量要記下來，
    # 訊息要說空回應，不能誤報成連線失敗。
    _patch_model(
        monkeypatch,
        [
            VLLMEmptyContentError(
                VLLMRequestProfile.COMPLEX_AGENT,
                {
                    "usage": {
                        "prompt_tokens": 12,
                        "completion_tokens": 3,
                        "total_tokens": 15,
                    }
                },
            )
        ],
    )
    recorded = _capture_usage(monkeypatch)
    with caplog.at_level("INFO", logger="app.ai.monitoring"):
        result = await chat_mod.chat(message="hi")
    assert result.reply == ""
    assert result.error and "空回應" in result.error
    assert "無法連線" not in result.error
    assert recorded[-1]["status"] == "error"
    assert recorded[-1]["error_message"] == "empty_content"
    assert recorded[-1]["metrics"]["prompt_tokens"] == 12
    assert recorded[-1]["metrics"]["completion_tokens"] == 3
    record = _workflow_record(caplog)
    assert (record.outcome, record.terminal_reason) == ("error", "empty_content")


async def test_chat_truncated_model_output(monkeypatch, caplog) -> None:
    # 正式 client 的截斷例外會帶回已消耗的用量；chat 記帳時不能丟掉。
    _patch_model(
        monkeypatch,
        [
            VLLMProfileError(
                "Profile complex_agent response was truncated",
                usage={
                    "prompt_tokens": 12,
                    "completion_tokens": 3,
                    "total_tokens": 15,
                },
            )
        ],
    )
    recorded = _capture_usage(monkeypatch)
    with caplog.at_level("INFO", logger="app.ai.monitoring"):
        result = await chat_mod.chat(message="hi")
    assert result.reply == ""
    assert result.error and "截斷" in result.error
    assert "無法連線" not in result.error
    assert recorded[-1]["error_message"] == "truncated"
    assert recorded[-1]["metrics"]["prompt_tokens"] == 12
    assert recorded[-1]["metrics"]["completion_tokens"] == 3
    record = _workflow_record(caplog)
    assert (record.outcome, record.terminal_reason) == ("blocked", "truncated")


@pytest.mark.parametrize(
    "result",
    [
        AdherenceResult(AdherenceVerdict.BLOCK, AdherenceReason.ROLE_DRIFT),
        AdherenceResult(
            AdherenceVerdict.INSUFFICIENT_CONTEXT, AdherenceReason.INSUFFICIENT_CONTEXT
        ),
        AdherenceResult(
            AdherenceVerdict.INSUFFICIENT_CONTEXT, AdherenceReason.CHECK_FAILED
        ),
    ],
)
async def test_check_pve_candidate_only_check_failure_is_an_error(
    monkeypatch, result
) -> None:
    # 檢查器正常判定不通過是成功呼叫，不算進平台錯誤率；
    # 只有檢查本身失敗（CHECK_FAILED）才記 error。
    from contextlib import nullcontext

    monkeypatch.setattr(chat_mod, "settings", _settings())

    async def fake_check(*_args, **_kwargs):
        return result

    monkeypatch.setattr(chat_mod, "check_adherence", fake_check)
    recorded = _capture_usage(monkeypatch)

    class _Observation:
        def phase(self, *_args, **_kwargs):
            return nullcontext()

    outcome = await chat_mod._check_pve_candidate(
        contract=chat_mod.PVE_FREE_TEXT_CONTRACT,
        messages=[{"role": "user", "content": "hi"}],
        candidate="reply",
        allowed_vmids=None,
        scope_type=None,
        scope_id=None,
        phase="respond",
        facts={},
        session=None,
        requester_id=None,
        observation=_Observation(),
    )
    assert outcome is result
    assert len(recorded) == 1
    assert recorded[0]["call_type"] == "pve_chat_adherence"
    if result.reason_code is AdherenceReason.CHECK_FAILED:
        assert recorded[0]["status"] == "error"
        assert recorded[0]["error_message"] == result.reason_code.value
    else:
        assert recorded[0]["status"] == "success"
        assert recorded[0]["error_message"] is None


async def test_chat_invalid_profile_response(monkeypatch, caplog) -> None:
    _patch_model(
        monkeypatch,
        [
            VLLMProfileError(
                "Profile complex_agent requires exactly one response choice"
            )
        ],
    )
    with caplog.at_level("INFO", logger="app.ai.monitoring"):
        result = await chat_mod.chat(message="hi")
    assert result.reply == ""
    assert result.error and "格式無效" in result.error
    assert "無法連線" not in result.error
    record = _workflow_record(caplog)
    assert (record.outcome, record.terminal_reason) == ("error", "invalid_response")


@pytest.mark.parametrize(
    ("error", "error_message"),
    [
        pytest.param(
            VLLMEmptyContentError(VLLMRequestProfile.COMPLEX_AGENT, {}),
            "empty_content",
            id="empty_content_without_usage",
        ),
        pytest.param(
            VLLMProfileError("Profile complex_agent response was truncated"),
            "truncated",
            id="truncated_without_usage",
        ),
        pytest.param(
            VLLMProfileError(
                "Profile complex_agent requires exactly one response choice"
            ),
            "invalid_response",
            id="invalid_response_without_usage",
        ),
    ],
)
async def test_chat_exception_without_usage_reports_not_reported(
    monkeypatch, error, error_message
) -> None:
    # 例外沒帶用量時（exc.usage 為空 dict），用量紀錄不得把
    # usage_reported 記成 True，否則監控會顯示 0 tok/s 而不是未回報。
    _patch_model(monkeypatch, [error])
    recorded = _capture_usage(monkeypatch)
    result = await chat_mod.chat(message="hi")
    assert result.reply == ""
    assert result.error
    assert recorded[-1]["error_message"] == error_message
    assert recorded[-1]["metrics"]["prompt_tokens"] == 0
    assert recorded[-1]["metrics"]["completion_tokens"] == 0
    assert recorded[-1]["metrics"]["usage_reported"] is False


async def test_chat_timeout_with_empty_str_reports_model_timeout(
    monkeypatch, caplog
) -> None:
    # httpx 逾時例外的 str() 可能是空字串；用量紀錄與畫面都不能空白。
    _patch_model(monkeypatch, [httpx.ReadTimeout("")])
    recorded = _capture_usage(monkeypatch)
    with caplog.at_level("INFO", logger="app.ai.monitoring"):
        result = await chat_mod.chat(message="hi")
    assert result.reply == ""
    assert result.error and "逾時" in result.error
    assert not result.error.rstrip().endswith(("：", ":"))
    assert recorded[-1]["error_message"] == "model_timeout"
    record = _workflow_record(caplog)
    assert (record.outcome, record.terminal_reason) == ("error", "model_timeout")


async def test_chat_generic_error_with_empty_str_uses_type_name(monkeypatch) -> None:
    _patch_model(monkeypatch, [RuntimeError()])
    recorded = _capture_usage(monkeypatch)
    result = await chat_mod.chat(message="hi")
    assert result.error and "RuntimeError" in result.error
    assert recorded[-1]["error_message"] == "RuntimeError"


async def test_chat_regenerates_repeated_model_tool_call_ids(monkeypatch) -> None:
    # 上游兩輪都用 call_0，canonicalize 後回傳的 id 必須不同，
    # 否則下一輪送回時 history 驗證會以重複 id 拒絕。
    _patch_model(
        monkeypatch,
        [
            _tool_response(
                "get_nodes", call_id="call_0", usage={"completion_tokens": 1}
            ),
            _tool_response(
                "get_storage", call_id="call_0", usage={"completion_tokens": 1}
            ),
            _text_response(usage={"completion_tokens": 1}),
        ],
    )
    monkeypatch.setattr(collector.PveToolContext, "execute", lambda self, *_a, **_k: [])
    result = await chat_mod.chat(message="節點與儲存")
    assert result.reply == "完成"
    ids = [
        call["id"]
        for message in result.messages
        if message.get("role") == "assistant"
        for call in message.get("tool_calls") or []
    ]
    assert len(ids) == 2
    assert len(set(ids)) == 2
    assert "call_0" not in ids
    transcript = [m for m in result.messages if m.get("role") != "system"]
    merged = merge_pve_messages(
        message="再問一次",
        history=None,
        server_system_prompt="system",
        allowed_tool_names=chat_mod._ALLOWED_TOOL_NAMES,
    )
    assert merged[-1]["content"] == "再問一次"
    # 回傳的 transcript 本身也必須能再送回驗證（最後一筆是最終回覆，
    # history 驗證要求最後一筆不能是已完成的 assistant 回覆，所以只驗
    # 工具輪部分：拿掉最後一筆最終回覆後應能通過）。
    tool_round_transcript = transcript[:-1]
    merge_pve_messages(
        message=None,
        history=tool_round_transcript,
        server_system_prompt="system",
        allowed_tool_names=chat_mod._ALLOWED_TOOL_NAMES,
    )


async def test_chat_caps_tool_calls_per_round(monkeypatch) -> None:
    calls = [
        {
            "id": f"raw-{index}",
            "type": "function",
            "function": {"name": "get_nodes", "arguments": "{}"},
        }
        for index in range(8)
    ]
    _patch_model(
        monkeypatch,
        [
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": calls,
                        }
                    }
                ]
            },
            _text_response(),
        ],
    )
    monkeypatch.setattr(collector.PveToolContext, "execute", lambda self, *_a, **_k: [])
    result = await chat_mod.chat(message="節點")
    assert result.reply == "完成"
    assert len(result.tools_called) == chat_mod._MAX_TOOL_CALLS_PER_ROUND
    tool_messages = [m for m in result.messages if m.get("role") == "tool"]
    assert len(tool_messages) == chat_mod._MAX_TOOL_CALLS_PER_ROUND


async def test_chat_stops_tool_round_when_history_is_full(monkeypatch) -> None:
    # 歷史已達回傳上限時，不再執行工具，也不要把未完成的 tool-call
    # 放進回傳的 history，否則下一則訊息必然 422。
    history: list[dict[str, Any]] = [{"role": "user", "content": "節點"}]
    for index in range((chat_mod._MAX_RETURNED_TRANSCRIPT_MESSAGES - 1) // 2):
        history.append(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": f"c{index}",
                        "type": "function",
                        "function": {"name": "get_nodes", "arguments": "{}"},
                    }
                ],
            }
        )
        history.append({"role": "tool", "tool_call_id": f"c{index}", "content": "[]"})
    assert len(history) == chat_mod._MAX_RETURNED_TRANSCRIPT_MESSAGES
    _patch_model(monkeypatch, [_tool_response("get_nodes")])
    monkeypatch.setattr(collector.PveToolContext, "execute", lambda self, *_a, **_k: [])
    result = await chat_mod.chat(history=history)
    assert result.reply == ""
    assert result.error and "太長" in result.error
    assert result.tools_called == []
    transcript = [m for m in result.messages if m.get("role") != "system"]
    assert len(transcript) == len(history)


def test_chat_history_limit_matches_history_and_schema() -> None:
    assert chat_mod._MAX_HISTORY_MESSAGES == history_mod._MAX_HISTORY_MESSAGES
    assert (
        chat_mod._MAX_RETURNED_TRANSCRIPT_MESSAGES
        == history_mod._MAX_HISTORY_MESSAGES - 1
    )
    ChatRequest(messages=[{"role": "user", "content": "hi"}] * 120)
    with pytest.raises(ValidationError):
        ChatRequest(messages=[{"role": "user", "content": "hi"}] * 121)


async def test_chat_37_message_history_still_runs_multiple_tools(
    monkeypatch,
) -> None:
    # 9 輪各 4 筆（user、assistant 帶一個工具呼叫、tool、assistant 回覆）
    # 再加一則 user，總共 37 筆：上限放寬後第一輪仍可執行多個工具。
    history: list[dict[str, Any]] = []
    for index in range(9):
        history.append({"role": "user", "content": f"第 {index + 1} 輪"})
        history.append(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": f"h{index}",
                        "type": "function",
                        "function": {"name": "get_nodes", "arguments": "{}"},
                    }
                ],
            }
        )
        history.append({"role": "tool", "tool_call_id": f"h{index}", "content": "[]"})
        history.append({"role": "assistant", "content": "上一輪回覆"})
    history.append({"role": "user", "content": "再查一次"})
    assert len(history) == 37

    def _multi_tool_response(names: list[str]) -> dict[str, Any]:
        return {
            "usage": {"completion_tokens": 1},
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": f"new-{index}",
                                "type": "function",
                                "function": {"name": name, "arguments": "{}"},
                            }
                            for index, name in enumerate(names)
                        ],
                    }
                }
            ],
        }

    _patch_model(
        monkeypatch,
        [
            _multi_tool_response(["get_nodes", "get_storage"]),
            _tool_response(
                "get_storage", call_id="new-again", usage={"completion_tokens": 1}
            ),
            _text_response("完成", usage={"completion_tokens": 1}),
        ],
    )
    monkeypatch.setattr(collector.PveToolContext, "execute", lambda self, *_a, **_k: [])
    result = await chat_mod.chat(history=history)
    assert result.reply == "完成"
    assert [call.name for call in result.tools_called] == [
        "get_nodes",
        "get_storage",
        "get_storage",
    ]


async def test_chat_adherence_timeout_records_usage(monkeypatch, caplog) -> None:
    _patch_model(monkeypatch, [_text_response("完成")])

    async def slow_check(*_args, **_kwargs):
        await asyncio.sleep(1)
        return AdherenceResult(AdherenceVerdict.ALLOW, AdherenceReason.NONE)

    monkeypatch.setattr(chat_mod, "check_adherence", slow_check)
    monkeypatch.setattr(chat_mod, "_CHAT_DEADLINE_SECONDS", 0.05)
    recorded = _capture_usage(monkeypatch)
    with caplog.at_level(logging.ERROR, logger="app.ai.pve_log.chat"):
        result = await chat_mod.chat(message="hi")
    assert result.error
    assert result.reply == ""
    assert recorded[-1]["call_type"] == "pve_chat_adherence"
    assert recorded[-1]["status"] == "error"
    assert recorded[-1]["error_message"] == "request_timeout"
    assert any(
        record.levelno == logging.ERROR and "遵循檢查" in record.getMessage()
        for record in caplog.records
    )


async def test_chat_act_adherence_timeout_records_usage(monkeypatch) -> None:
    _patch_model(monkeypatch, [_tool_response("get_nodes")])

    async def slow_check(*_args, **_kwargs):
        await asyncio.sleep(1)
        return AdherenceResult(AdherenceVerdict.ALLOW, AdherenceReason.NONE)

    monkeypatch.setattr(chat_mod, "check_adherence", slow_check)
    monkeypatch.setattr(chat_mod, "_CHAT_DEADLINE_SECONDS", 0.05)
    recorded = _capture_usage(monkeypatch)
    result = await chat_mod.chat(message="節點")
    assert result.error
    assert result.reply == ""
    assert result.tools_called == []
    assert recorded[-1]["call_type"] == "pve_chat_adherence"
    assert recorded[-1]["status"] == "error"
    assert recorded[-1]["error_message"] == "request_timeout"


async def test_chat_two_ssh_exec_in_one_round_is_not_tool_error(
    monkeypatch, caplog
) -> None:
    # 同一輪兩個 ssh_exec：第一個 pending、第二個 deferred 是正常流程，
    # 觀測不應記成 outcome=error。
    _patch_model(
        monkeypatch,
        [
            {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "ssh-1",
                                    "type": "function",
                                    "function": {
                                        "name": "ssh_exec",
                                        "arguments": '{"vmid":1,"command":"df -h","reason":"a"}',
                                    },
                                },
                                {
                                    "id": "ssh-2",
                                    "type": "function",
                                    "function": {
                                        "name": "ssh_exec",
                                        "arguments": '{"vmid":1,"command":"free -m","reason":"b"}',
                                    },
                                },
                            ],
                        }
                    }
                ]
            }
        ],
    )

    async def pending_ssh(args, **_kwargs):
        return {
            "vmid": args["vmid"],
            "command": args["command"],
            "pending": True,
            "confirm_token": "tok-1",
        }

    monkeypatch.setattr(chat_mod, "_execute_ssh_tool", pending_ssh)
    with caplog.at_level("INFO", logger="app.ai.monitoring"):
        result = await chat_mod.chat(message="查磁碟與記憶體")
    assert result.needs_confirmation is True
    assert len(result.tools_called) == 2
    assert result.tools_called[1].result.get("deferred") is True
    record = _workflow_record(caplog)
    assert (record.outcome, record.terminal_reason) == ("success", "needs_confirmation")


async def test_chat_final_reply_without_adherence_budget(monkeypatch) -> None:
    _patch_model(
        monkeypatch,
        [_text_response("x", usage={"completion_tokens": 12_200})],
    )
    result = await chat_mod.chat(message="hi")
    assert result.reply == chat_mod.PVE_ADHERENCE_FALLBACK


async def test_chat_survives_non_numeric_usage(monkeypatch) -> None:
    _patch_model(
        monkeypatch,
        [
            _text_response(
                "完成",
                usage={
                    "prompt_tokens": "x",
                    "completion_tokens": "x",
                    "total_tokens": "x",
                },
            )
        ],
    )
    recorded: list[dict[str, Any]] = []

    def fake_record(**kwargs: Any) -> None:
        recorded.append(kwargs)

    monkeypatch.setattr(chat_mod, "record_ai_template_call", fake_record)

    result = await chat_mod.chat(message="hi")

    assert result.reply == "完成"
    assert result.error is None
    assert recorded
    metrics = recorded[-1]["metrics"]
    assert metrics["prompt_tokens"] == 0
    assert metrics["completion_tokens"] == 0
    assert metrics["total_tokens"] == 0
    assert metrics["usage_reported"] is False


async def test_chat_runs_guest_diagnostics_tool(monkeypatch) -> None:
    _patch_model(
        monkeypatch,
        [
            _tool_response("get_guest_diagnostic_summary", '{"vmid":7}'),
            _text_response(),
        ],
    )
    requester_id = uuid.uuid4()
    seen: dict = {}

    async def fake_guest(args, **kwargs):
        seen.update(kwargs)
        return {"vmid": args["vmid"], "collection_status": "ok"}

    monkeypatch.setattr(chat_mod, "_execute_guest_diagnostics_tool", fake_guest)
    result = await chat_mod.chat(message="診斷 7", requester_id=requester_id)
    assert result.reply == "完成"
    assert result.tools_called[0].result["vmid"] == 7
    assert seen["requester_id"] == requester_id


async def test_chat_tool_failure_is_reported_to_model(monkeypatch) -> None:
    _patch_model(monkeypatch, [_tool_response("get_nodes"), _text_response()])
    monkeypatch.setattr(chat_mod, "PveToolContext", lambda: None)
    result = await chat_mod.chat(message="節點")
    assert result.reply == "完成"
    assert "context" in result.tools_called[0].result["error"]


async def test_chat_without_any_rounds_is_unreachable(monkeypatch) -> None:
    _patch_model(monkeypatch, [])
    monkeypatch.setattr(chat_mod, "_MAX_TOOL_ROUNDS", -1)
    with pytest.raises(AssertionError, match="unreachable"):
        await chat_mod.chat(message="hi")


async def test_chat_deadline_expires_before_model_call(monkeypatch) -> None:
    _patch_model(monkeypatch, [_text_response()])
    monkeypatch.setattr(chat_mod, "_CHAT_DEADLINE_SECONDS", 0)
    result = await chat_mod.chat(message="hi")
    assert result.error
    assert result.reply == ""
    assert not any(m.get("role") == "assistant" for m in result.messages)


async def test_chat_deadline_cancels_slow_model_call(monkeypatch, caplog) -> None:
    monkeypatch.setattr(chat_mod, "settings", _settings())

    async def slow_completion(_payload, *, profile, timeout, request_id=None):
        del profile, timeout, request_id
        await asyncio.sleep(1)
        return _text_response()

    monkeypatch.setattr(chat_mod.vllm_client, "create_chat_completion", slow_completion)
    monkeypatch.setattr(chat_mod, "_CHAT_DEADLINE_SECONDS", 0.05)
    recorded = _capture_usage(monkeypatch)
    with caplog.at_level(logging.ERROR, logger="app.ai.pve_log.chat"):
        result = await chat_mod.chat(message="hi")
    assert result.error
    assert result.reply == ""
    assert not any(m.get("role") == "assistant" for m in result.messages)
    assert len(recorded) == 1
    assert recorded[0]["call_type"] == "pve_chat"
    assert recorded[0]["status"] == "error"
    assert recorded[0]["error_message"] == "request_timeout"
    assert any(
        record.levelno == logging.ERROR and "整體期限" in record.getMessage()
        for record in caplog.records
    )


async def test_chat_deadline_truncates_incomplete_tool_round(monkeypatch) -> None:
    _patch_model(monkeypatch, [_tool_response("get_nodes"), _text_response()])

    def slow_execute(self, *_a, **_k):
        del self
        time.sleep(1)
        return []

    monkeypatch.setattr(collector.PveToolContext, "execute", slow_execute)
    monkeypatch.setattr(chat_mod, "_CHAT_DEADLINE_SECONDS", 0.2)
    result = await chat_mod.chat(message="節點")
    assert result.error
    assert result.tools_called == []
    assert result.messages[-1]["role"] == "user"
    assert not any(
        m.get("role") == "assistant" and m.get("tool_calls") for m in result.messages
    )
