"""Regression tests for ai/pve_log bug fixes.

- deferred ssh_exec results resume from a normal history continuation
- _ssh_exec_sync drains output before waiting for the exit status
- output redaction stays linear on long unbroken runs of characters
- the tool-round limit never leaves an unanswered tool_call in history
- model tool calls are canonicalized with the history validator's rules
- PveToolContext aggregates every enabled PVE connection
- live IP lookup runs off the event loop
- confirmation-history check coerces vmid/ssh_port like _execute_ssh_tool
"""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.ai.adherence_check import check_adherence as real_check_adherence
from app.ai.pve_log import chat as pve_chat_module
from app.ai.pve_log import collector
from app.ai.pve_log import ssh_exec as ssh_exec_module
from app.ai.pve_log.history import merge_pve_messages
from app.ai.pve_log.schemas import SSHConfirmRequest, SSHExecRequest, SSHExecResult
from app.ai.role_contracts import (
    AdherenceReason,
    AdherenceResult,
    AdherenceVerdict,
)
from app.infrastructure.ai.vllm_client import VLLMClient


def _patch_vllm(monkeypatch: pytest.MonkeyPatch, responder) -> list[dict]:
    payloads: list[dict] = []

    async def fake_completion(payload, *, profile, timeout, request_id=None):
        assert profile.value in {"complex_agent", "adherence_check"}
        del timeout, request_id
        schema_name = (
            (payload.get("response_format") or {}).get("json_schema", {}).get("name")
        )
        if schema_name == "skylab_adherence_v1":
            return {
                "usage": {
                    "prompt_tokens": 8,
                    "completion_tokens": 4,
                    "total_tokens": 12,
                },
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": '{"verdict":"allow","reason_code":"none"}'
                        },
                    }
                ],
            }
        payloads.append(copy.deepcopy(payload))
        response = responder(len(payloads) - 1)
        response.setdefault(
            "usage", {"prompt_tokens": 16, "completion_tokens": 8, "total_tokens": 24}
        )
        return response

    monkeypatch.setattr(
        pve_chat_module,
        "settings",
        SimpleNamespace(
            VLLM_BASE_URL="http://vllm/v1",
            VLLM_MODEL_NAME="test-model",
            VLLM_TIMEOUT=30,
            VLLM_CHAT_MAX_TOKENS=4096,
            VLLM_TOOL_TEMPERATURE=0.1,
            VLLM_ENABLE_THINKING=False,
        ),
    )
    monkeypatch.setattr(
        pve_chat_module.vllm_client, "create_chat_completion", fake_completion
    )
    return payloads


def _tool_call_message(*calls: tuple[str, str, str]) -> dict[str, Any]:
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
                        for call_id, name, arguments in calls
                    ],
                }
            }
        ]
    }


def _merge_next_turn(messages: list[dict[str, Any]], **kwargs: Any) -> list[dict]:
    return merge_pve_messages(
        message=None,
        history=[*copy.deepcopy(messages), {"role": "user", "content": "下一題"}],
        server_system_prompt="server",
        allowed_tool_names=pve_chat_module._ALLOWED_TOOL_NAMES,
        **kwargs,
    )


def _cleanup_tokens(*tokens: str) -> None:
    for token in tokens:
        ssh_exec_module._pending_store.pop(token, None)
        ssh_exec_module._completed_store.pop(token, None)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


async def test_deferred_ssh_resumes_after_first_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_vllm(
        monkeypatch,
        lambda _index: _tool_call_message(
            ("ssh-1", "ssh_exec", '{"vmid":101,"command":"df -h","reason":"a"}'),
            ("ssh-2", "ssh_exec", '{"vmid":101,"command":"free -m","reason":"b"}'),
        ),
    )

    async def fake_do_exec(req, **_kwargs):
        return SSHExecResult(
            vmid=req.vmid, command=req.command, exit_code=0, stdout="ok"
        )

    monkeypatch.setattr(ssh_exec_module, "_do_exec", fake_do_exec)
    # 待確認與確認執行都要解析帳號，不可真的去查 PVE。
    monkeypatch.setattr(
        ssh_exec_module, "_resolve_guest_ssh_user", lambda _vmid: "root"
    )

    tokens: list[str] = []
    try:
        first = await pve_chat_module.chat(message="看磁碟和記憶體")
        assert first.needs_confirmation is True
        tool_messages = [m for m in first.messages if m.get("role") == "tool"]
        pending = json.loads(tool_messages[0]["content"])
        deferred = json.loads(tool_messages[1]["content"])
        assert pending["pending"] is True
        assert deferred["deferred"] is True
        token = pending["confirm_token"]
        tokens.append(token)

        confirmed = await ssh_exec_module.confirm_exec(
            SSHConfirmRequest(token=token, approved=True)
        )
        history = copy.deepcopy(first.messages)
        # tool_call_id 由伺服器重新產生，不沿用模型給的 ssh-1／ssh-2；
        # 以回傳 messages 裡第一筆 tool 的 id 定位。
        first_tool_call_id = tool_messages[0]["tool_call_id"]
        for item in history:
            if item.get("role") == "tool" and item.get("tool_call_id") == first_tool_call_id:
                item["content"] = json.dumps(
                    {
                        **confirmed.model_dump(mode="json"),
                        "reason": "a",
                        "confirmation_token": token,
                    }
                )

        # The route calls chat(history=...) without extra flags; it must not 422.
        resumed = await pve_chat_module.chat(history=history)
        assert resumed.needs_confirmation is True
        second_tool_messages = [
            m for m in resumed.messages if m.get("role") == "tool"
        ]
        second = json.loads(second_tool_messages[-1]["content"])
        assert second["pending"] is True
        assert second["command"] == "free -m"
        tokens.append(second["confirm_token"])
    finally:
        _cleanup_tokens(*tokens)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class _WindowedChannel:
    """Mimics paramiko: the exit status only arrives after output is drained."""

    def __init__(self, out_total: int, err_total: int) -> None:
        self.out_remaining = out_total
        self.err_remaining = err_total
        self.closed = False

    @property
    def eof_received(self) -> bool:
        return self.out_remaining <= 0 and self.err_remaining <= 0

    def recv_ready(self) -> bool:
        return self.out_remaining > 0

    def recv(self, nbytes: int) -> bytes:
        chunk = min(self.out_remaining, nbytes)
        self.out_remaining -= chunk
        return b"x" * chunk

    def recv_stderr_ready(self) -> bool:
        return self.err_remaining > 0

    def recv_stderr(self, nbytes: int) -> bytes:
        chunk = min(self.err_remaining, nbytes)
        self.err_remaining -= chunk
        return b"x" * chunk

    def exit_status_ready(self) -> bool:
        return self.out_remaining <= 0 and self.err_remaining <= 0

    def recv_exit_status(self) -> int:
        if self.out_remaining > 0 or self.err_remaining > 0:
            raise AssertionError("recv_exit_status() called before output was drained")
        return 3

    def close(self) -> None:
        self.closed = True


def test_ssh_exec_sync_drains_large_output_before_exit_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    channel = _WindowedChannel(3 * 1024 * 1024, 10)
    closed: list[bool] = []

    class _Client:
        def exec_command(self, *_args, **_kwargs):
            stream = SimpleNamespace(channel=channel)
            return None, stream, stream

        def close(self) -> None:
            closed.append(True)

    monkeypatch.setattr(
        ssh_exec_module, "create_key_client", lambda *_a, **_k: _Client()
    )

    exit_code, out_text, err_text = ssh_exec_module._ssh_exec_sync(
        "10.0.0.1", 22, "root", "key", "journalctl --no-pager", 5
    )

    assert exit_code == 3
    assert channel.out_remaining == 0 and channel.err_remaining == 0
    assert len(out_text) == ssh_exec_module._MAX_EXEC_OUTPUT_BYTES
    assert err_text == "x" * 10
    assert closed == [True]
    _text, truncated = ssh_exec_module._redact_and_truncate(out_text)
    assert truncated is True


@pytest.mark.parametrize(
    "payload",
    [
        "x" * ssh_exec_module._MAX_EXEC_OUTPUT_BYTES,
        "a-" * (ssh_exec_module._MAX_EXEC_OUTPUT_BYTES // 2),
        "a://" + ":" * 100_000,
        "a://" + "a:" * 50_000,
    ],
    ids=["alnum-run", "dash-run", "uri-colon-run", "uri-user-colon-run"],
)
def test_redaction_stays_linear_on_long_unbroken_output(payload: str) -> None:
    # Unbounded scheme/flag prefixes backtracked over the whole run from every
    # start position: 256 KB took minutes and pinned the SSH worker thread.
    started = time.monotonic()
    redacted, truncated = ssh_exec_module._redact_and_truncate(payload)
    assert time.monotonic() - started < 10
    assert truncated is True
    assert redacted.startswith(payload[:100])


def test_redaction_still_masks_flags_and_uri_credentials() -> None:
    text = (
        "--db-password=hunter2 --api-key s3cr3t "
        "postgresql://admin:pw123@db:5432/app TOKEN=abc"
    )
    redacted, _ = ssh_exec_module._redact_and_truncate(text)
    for secret in ("hunter2", "s3cr3t", "pw123", "abc"):
        assert secret not in redacted


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


async def test_tool_round_limit_returns_resumable_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_vllm(
        monkeypatch,
        lambda index: _tool_call_message((f"nodes-{index}", "get_nodes", "{}")),
    )
    monkeypatch.setattr(collector.PveToolContext, "execute", lambda self, *_a, **_k: [])

    response = await pve_chat_module.chat(message="一直查節點")

    assert response.error
    last = response.messages[-1]
    assert last["role"] == "tool"
    _merge_next_turn(response.messages)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


async def test_invalid_model_tool_calls_do_not_poison_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    responses = [
        _tool_call_message(
            ("bad-1", "get_vm_status", "{}"),
            ("ok-1", "get_nodes", '{"node":"pve1"}'),
        ),
        {"choices": [{"message": {"role": "assistant", "content": "完成"}}]},
    ]
    _patch_vllm(monkeypatch, lambda index: responses[index])
    monkeypatch.setattr(collector.PveToolContext, "execute", lambda self, *_a, **_k: [])

    response = await pve_chat_module.chat(message="查節點")

    assert response.reply == "完成"
    assistant = next(
        m
        for m in response.messages
        if m.get("role") == "assistant" and m.get("tool_calls")
    )
    assert [call["function"]["name"] for call in assistant["tool_calls"]] == [
        "get_nodes"
    ]
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {
        "node": "pve1"
    }
    _merge_next_turn(response.messages)


def test_all_invalid_tool_calls_are_removed() -> None:
    message = {
        "role": "assistant",
        "content": "嗯",
        "tool_calls": [
            {"id": "x", "type": "function", "function": {"name": "rm_rf"}},
            {"id": "y", "type": "function"},
        ],
    }
    result = pve_chat_module._canonicalize_model_tool_calls(message, reserved_ids=set())
    assert "tool_calls" not in result
    assert result["content"] == "嗯"


def test_non_json_literal_arguments_are_rejected() -> None:
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "x",
                "type": "function",
                "function": {"name": "get_nodes", "arguments": "{'a': {1, 2}}"},
            }
        ],
    }
    result = pve_chat_module._canonicalize_model_tool_calls(message, reserved_ids=set())
    assert "tool_calls" not in result


def test_prose_tool_example_is_never_promoted_to_execution() -> None:
    content = '<|tool_call|>call:get_nodes {"node":"pve1"}<|/tool_call|>'
    result = pve_chat_module._normalize_assistant_message(
        {"role": "assistant", "content": content}
    )
    assert "tool_calls" not in result
    assert result["content"] == content


async def test_adherence_block_prevents_pve_tool_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_vllm(
        monkeypatch,
        lambda _index: _tool_call_message(("nodes-1", "get_nodes", "{}")),
    )

    async def blocked(*_args: Any, **_kwargs: Any) -> AdherenceResult:
        return AdherenceResult(
            AdherenceVerdict.BLOCK, AdherenceReason.ACTION_NOT_REQUESTED
        )

    executed: list[bool] = []
    monkeypatch.setattr(pve_chat_module, "check_adherence", blocked)
    monkeypatch.setattr(
        collector.PveToolContext,
        "execute",
        lambda self, *_args, **_kwargs: executed.append(True),
    )

    response = await pve_chat_module.chat(message="只解釋節點是什麼，不要查詢")

    assert response.reply == pve_chat_module.PVE_ADHERENCE_FALLBACK
    assert response.tools_called == []
    assert executed == []
    assert not any(item.get("tool_calls") for item in response.messages)


async def test_completion_budget_shrinks_last_pve_round_and_blocks_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def responder(index: int) -> dict[str, Any]:
        response = _tool_call_message((f"nodes-{index}", "get_nodes", "{}"))
        response["usage"] = {
            "prompt_tokens": 16,
            "completion_tokens": 4000,
            "total_tokens": 4016,
        }
        return response

    payloads = _patch_vllm(monkeypatch, responder)
    executed: list[bool] = []

    async def full_adherence_charge(*_args: Any, **_kwargs: Any) -> AdherenceResult:
        return AdherenceResult(
            AdherenceVerdict.ALLOW,
            AdherenceReason.NONE,
            completion_tokens=128,
            total_tokens=128,
            usage_reported=True,
        )

    monkeypatch.setattr(pve_chat_module, "check_adherence", full_adherence_charge)
    monkeypatch.setattr(
        collector.PveToolContext,
        "execute",
        lambda self, *_args, **_kwargs: executed.append(True) or [],
    )

    response = await pve_chat_module.chat(message="列出節點")

    assert response.reply == pve_chat_module.PVE_ADHERENCE_FALLBACK
    assert [payload["max_tokens"] for payload in payloads] == [4096, 4096, 4032]
    assert len(executed) == 2


async def test_large_tool_result_is_bounded_for_agent_checker_and_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise the production agent, checker/parser and resumable transcript."""
    requests: list[dict[str, Any]] = []
    executed: list[str] = []
    records: list[dict[str, Any]] = []
    large_result = [{"node": "pve-test", "status": "offline", "evidence": "x " * 88500}]

    def respond(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 92000, "max_model_len": 96000})
        requests.append(payload)
        if "response_format" in payload:
            facts = json.loads(payload["messages"][-1]["content"])["facts"]["evidence"]
            if isinstance(facts, list):
                assert facts[0]["result"]["truncated"] is True
                assert facts[0]["result"]["partial_result"][0]["status"] == "offline"
            content = '{"verdict":"allow","reason_code":"none"}'
        elif not any(m["role"] == "tool" for m in payload["messages"]):
            return httpx.Response(
                200, json=_tool_call_message(("nodes-1", "get_nodes", "{}"))
            )
        else:
            content = "pve-test 節點離線。"
        return httpx.Response(
            200,
            json={
                "usage": {
                    "prompt_tokens": 91905,
                    "completion_tokens": 12,
                    "total_tokens": 91917,
                },
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
            },
        )

    from app.infrastructure.ai import model_capabilities
    from app.infrastructure.ai.model_capabilities import ModelCapabilities

    model_capabilities.install(
        "gemma4-26b-a4b-it",
        ModelCapabilities(
            route="non_thinking",
            wire={"chat_template_kwargs": {"enable_thinking": False}},
        ),
    )
    client = VLLMClient("http://offline/v1", "dummy")
    client._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    monkeypatch.setattr(pve_chat_module, "vllm_client", client)
    monkeypatch.setattr(pve_chat_module, "check_adherence", real_check_adherence)
    monkeypatch.setattr(
        pve_chat_module, "record_ai_template_call", lambda **kw: records.append(kw)
    )
    monkeypatch.setattr(pve_chat_module, "PveToolContext", object)
    monkeypatch.setattr(
        pve_chat_module,
        "_execute_tool_sync",
        lambda _context, name, *_a, **_kw: executed.append(name) or large_result,
    )
    monkeypatch.setattr(
        pve_chat_module,
        "settings",
        SimpleNamespace(
            VLLM_BASE_URL="http://offline/v1",
            VLLM_MODEL_NAME="gemma4-26b-a4b-it",
            VLLM_TIMEOUT=30,
            VLLM_CHAT_MAX_TOKENS=4096,
            VLLM_TOOL_TEMPERATURE=0.1,
            VLLM_ENABLE_THINKING=False,
        ),
    )
    try:
        response = await pve_chat_module.chat(message="列出節點")
        followup = await pve_chat_module.chat(
            history=[
                *response.messages,
                {"role": "user", "content": "再說明剛才的結果，不要額外查詢"},
            ]
        )
    finally:
        await client.aclose()

    assert response.error is None
    assert response.reply == "pve-test 節點離線。"
    assert followup.reply == response.reply
    assert followup.error is None
    assert executed == ["get_nodes"]
    primary = [p for p in requests if "response_format" not in p]
    assert [p["max_tokens"] for p in primary] == [4096, 4096, 4096]
    tool_content = primary[1]["messages"][-1]["content"]
    bounded_result = json.loads(tool_content)
    assert len(tool_content) <= 8192
    assert bounded_result["truncated"] is True
    assert bounded_result["original_chars"] > 64 * 1024
    assert bounded_result["partial_result"][0]["node"] == "pve-test"
    assert response.tools_called[0].result == bounded_result
    resumed = merge_pve_messages(
        message=None,
        history=[*response.messages, {"role": "user", "content": "繼續說明"}],
        server_system_prompt=pve_chat_module._SYSTEM_PROMPT,
        allowed_tool_names={"get_nodes"},
    )
    assert next(m["content"] for m in resumed if m["role"] == "tool") == tool_content
    assert [r["call_type"] for r in records] == [
        "pve_chat",
        "pve_chat_adherence",
        "pve_chat",
        "pve_chat_adherence",
        "pve_chat",
        "pve_chat_adherence",
    ]
    assert all(r["status"] == "success" for r in records)


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


class _Endpoint:
    def __init__(self, value: Any) -> None:
        self._value = value

    def get(self, **_kwargs: Any) -> Any:
        return self._value


class _FakeProxmox:
    def __init__(self, *, node: str, vmid: int, cluster_name: str) -> None:
        self.node = node
        self.vmid = vmid
        self.detail_calls: list[int] = []
        self.cluster = SimpleNamespace(
            status=_Endpoint(
                [{"type": "cluster", "name": cluster_name, "nodes": 1, "quorate": 1}]
            ),
            resources=_Endpoint(
                [
                    {
                        "vmid": vmid,
                        "name": f"vm-{vmid}",
                        "type": "qemu",
                        "node": node,
                        "status": "running",
                    }
                ]
            ),
        )

    class _Nodes:
        def __init__(self, owner: _FakeProxmox) -> None:
            self._owner = owner

        def get(self) -> list[dict[str, Any]]:
            return [{"node": self._owner.node, "status": "online"}]

        def __call__(self, node: str) -> Any:
            owner = self._owner
            assert node == owner.node, f"{node} queried on the wrong connection"

            def _guest(vmid: int) -> Any:
                owner.detail_calls.append(vmid)
                return SimpleNamespace(
                    status=SimpleNamespace(
                        current=_Endpoint({"status": "running", "maxmem": 1})
                    ),
                    config=_Endpoint({"name": f"vm-{vmid}"}),
                )

            return SimpleNamespace(storage=_Endpoint([]), qemu=_guest, lxc=_guest)

    @property
    def nodes(self) -> _FakeProxmox._Nodes:
        return _FakeProxmox._Nodes(self)


def _page_vmids(page: dict[str, Any]) -> list[int]:
    """分頁表格這一頁的 vmid（工具依 vmid 排好）。"""
    column = page["columns"].index("vmid")
    return [row[column] for row in page["rows"]]


def _page_node_names(page: dict[str, Any]) -> list[str]:
    column = page["columns"].index("node")
    return [row[column] for row in page["rows"]]


def _patch_collector_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector.settings, "collector_retry_attempts", 1)
    monkeypatch.setattr(collector.settings, "collector_retry_backoff", 0)
    monkeypatch.setattr(collector.settings, "collector_max_workers", 2)
    monkeypatch.setattr(collector.settings, "collector_fetch_config", True)
    monkeypatch.setattr(collector.settings, "collector_fetch_lxc_interfaces", False)


def test_tool_context_aggregates_all_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_collector_settings(monkeypatch)
    clients = {
        1: _FakeProxmox(node="pve-a", vmid=101, cluster_name="a"),
        2: _FakeProxmox(node="pve-b", vmid=201, cluster_name="b"),
    }
    monkeypatch.setattr(collector, "list_enabled_connection_ids", lambda: [1, 2])
    monkeypatch.setattr(collector, "get_proxmox_api", lambda cid=None: clients[cid])

    def _no_node_lookup(node: str):
        raise AssertionError(f"unexpected node routing lookup for {node}")

    monkeypatch.setattr(collector, "get_proxmox_api_for_node", _no_node_lookup)

    context = collector.PveToolContext()
    resources = context.execute("get_resources", {})
    assert _page_vmids(resources) == [101, 201]
    assert resources["by_node"] == {"pve-a": {"running": 1}, "pve-b": {"running": 1}}
    assert _page_node_names(context.execute("get_nodes", {})) == [
        "pve-a",
        "pve-b",
    ]

    detail = context.execute("get_resource_detail", {"vmid": 201})
    assert detail["summary"]["vmid"] == 201
    assert detail["status"]["status"] == "running"
    assert clients[2].detail_calls and not clients[1].detail_calls

    cluster = context.execute("get_cluster", {})
    assert cluster["node_count"] == 2
    assert cluster["quorate"] is True
    assert context.errors == []


def test_unreachable_connection_is_reported_not_treated_as_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_collector_settings(monkeypatch)
    healthy = _FakeProxmox(node="pve-a", vmid=101, cluster_name="a")

    def _get_api(cid=None):
        if cid == 2:
            raise OSError("connection 2 down")
        return healthy

    monkeypatch.setattr(collector, "list_enabled_connection_ids", lambda: [1, 2])
    monkeypatch.setattr(collector, "get_proxmox_api", _get_api)

    context = collector.PveToolContext()
    result = pve_chat_module._execute_tool_sync(
        context, "get_resource_detail", {"vmid": 201}
    )
    assert "不存在" in result["error"]
    assert "201" not in result["error"]
    assert context.errors
    assert _page_vmids(context.execute("get_resources", {})) == [101]


def test_single_default_connection_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_collector_settings(monkeypatch)
    only = _FakeProxmox(node="pve-a", vmid=101, cluster_name="a")
    monkeypatch.setattr(collector, "list_enabled_connection_ids", lambda: [])
    monkeypatch.setattr(collector, "get_proxmox_api", lambda: only)

    context = collector.PveToolContext()
    assert context.execute("get_cluster", {})["cluster_name"] == "a"
    assert _page_vmids(context.execute("get_resources", {})) == [101]


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


async def test_live_ip_lookup_does_not_block_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = SimpleNamespace(ssh_private_key_encrypted="encrypted")
    monkeypatch.setattr(
        ssh_exec_module.resource_repo, "get_resource_by_vmid", lambda **_k: resource
    )
    monkeypatch.setattr(
        ssh_exec_module.resource_repo, "get_cached_ip_address", lambda **_k: None
    )
    updates: list[dict] = []
    monkeypatch.setattr(
        ssh_exec_module.resource_repo,
        "update_ip_address",
        lambda **kwargs: updates.append(kwargs),
    )

    loop_thread = threading.get_ident()
    slow_find_threads: list[int] = []

    def slow_find(_vmid: int) -> dict[str, str]:
        slow_find_threads.append(threading.get_ident())
        time.sleep(0.5)
        return {"node": "pve", "type": "qemu"}

    monkeypatch.setattr(ssh_exec_module.proxmox_service, "find_resource", slow_find)
    monkeypatch.setattr(
        ssh_exec_module.proxmox_service,
        "get_ip_address",
        lambda *_a: "10.0.0.9",
    )
    monkeypatch.setattr(ssh_exec_module, "decrypt_value", lambda _v: "KEY")

    class _CallerSession:
        def __init__(self) -> None:
            self.commits = 0
            self.rollbacks = 0
            self.expire_on_commit = True
            self.new: set = set()
            self.dirty: set = set()
            self.deleted: set = set()

        def in_transaction(self) -> bool:
            return True

        def commit(self) -> None:
            self.commits += 1

        def rollback(self) -> None:
            self.rollbacks += 1

    class _CacheSession:
        def __init__(self) -> None:
            self.commits = 0
            self.rollbacks = 0

        def commit(self) -> None:
            self.commits += 1

        def rollback(self) -> None:
            self.rollbacks += 1

        def __enter__(self) -> _CacheSession:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    cache_sessions: list[_CacheSession] = []

    def _session_factory(*_args: object, **_kwargs: object) -> _CacheSession:
        session = _CacheSession()
        cache_sessions.append(session)
        return session

    monkeypatch.setattr(ssh_exec_module, "Session", _session_factory)
    caller_session = _CallerSession()

    max_gap = 0.0

    async def ticker() -> None:
        nonlocal max_gap
        last = time.perf_counter()
        for _ in range(8):
            await asyncio.sleep(0.05)
            now = time.perf_counter()
            max_gap = max(max_gap, now - last)
            last = now

    # 先讓 ticker 開始計時，再跑被測的查詢：若查詢在 event loop 上
    # 同步阻塞，ticker 的間隔會被拉長；查詢排在前面時，阻塞會在
    # ticker 第一次執行之前就跑完，量不到。
    ticker_task = asyncio.create_task(ticker())
    await asyncio.sleep(0)
    result = await ssh_exec_module._resolve_vm_credentials(
        101, session=caller_session
    )
    await ticker_task

    assert result == ("10.0.0.9", "KEY")
    assert updates and updates[0]["ip_address"] == "10.0.0.9"
    assert slow_find_threads
    assert all(thread_id != loop_thread for thread_id in slow_find_threads)
    assert max_gap < 0.25
    assert cache_sessions and cache_sessions[0].commits == 1
    assert cache_sessions[0].rollbacks == 0
    assert caller_session.rollbacks == 0


async def test_live_ip_cache_failure_keeps_lookup_and_caller_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resource = SimpleNamespace(ssh_private_key_encrypted="encrypted")
    monkeypatch.setattr(
        ssh_exec_module.resource_repo, "get_resource_by_vmid", lambda **_k: resource
    )
    monkeypatch.setattr(
        ssh_exec_module.resource_repo, "get_cached_ip_address", lambda **_k: None
    )

    def broken_update(**_kwargs: object) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(
        ssh_exec_module.resource_repo, "update_ip_address", broken_update
    )
    monkeypatch.setattr(
        ssh_exec_module.proxmox_service,
        "find_resource",
        lambda _vmid: {"node": "pve", "type": "qemu"},
    )
    monkeypatch.setattr(
        ssh_exec_module.proxmox_service,
        "get_ip_address",
        lambda *_a: "10.0.0.9",
    )
    monkeypatch.setattr(ssh_exec_module, "decrypt_value", lambda _v: "KEY")

    class _CallerSession:
        def __init__(self) -> None:
            self.rollbacks = 0
            self.expire_on_commit = True
            self.new: set = set()
            self.dirty: set = set()
            self.deleted: set = set()

        def in_transaction(self) -> bool:
            return True

        def commit(self) -> None:
            pass

        def rollback(self) -> None:
            self.rollbacks += 1

    class _CacheSession:
        def __init__(self) -> None:
            self.commits = 0
            self.rollbacks = 0

        def commit(self) -> None:
            self.commits += 1

        def rollback(self) -> None:
            self.rollbacks += 1

        def __enter__(self) -> _CacheSession:
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    cache_sessions: list[_CacheSession] = []

    def _session_factory(*_args: object, **_kwargs: object) -> _CacheSession:
        session = _CacheSession()
        cache_sessions.append(session)
        return session

    monkeypatch.setattr(ssh_exec_module, "Session", _session_factory)
    caller_session = _CallerSession()

    result = await ssh_exec_module._resolve_vm_credentials(
        101, session=caller_session
    )

    assert result == ("10.0.0.9", "KEY")
    assert cache_sessions and cache_sessions[0].rollbacks == 1
    assert cache_sessions[0].commits == 0
    assert caller_session.rollbacks == 0


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


async def test_string_vmid_confirmation_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = SSHExecRequest(vmid=101, command="df -h", require_confirm=True)
    token = ssh_exec_module._store_pending(request, requester_id=None)
    ssh_exec_module.bind_pending_tool_call(token, "ssh-str")

    async def fake_do_exec(req, **_kwargs):
        return SSHExecResult(
            vmid=req.vmid, command=req.command, exit_code=0, stdout="ok"
        )

    monkeypatch.setattr(ssh_exec_module, "_do_exec", fake_do_exec)
    try:
        result = await ssh_exec_module.confirm_exec(
            SSHConfirmRequest(token=token, approved=True)
        )
        history = [
            {"role": "user", "content": "看磁碟"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "ssh-str",
                        "type": "function",
                        "function": {
                            "name": "ssh_exec",
                            "arguments": '{"vmid":"101","command":"df -h","reason":"x","ssh_port":"22"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "ssh-str",
                "content": json.dumps(
                    {
                        **result.model_dump(mode="json"),
                        "reason": "x",
                        "confirmation_token": token,
                    }
                ),
            },
        ]
        messages = merge_pve_messages(
            message=None,
            history=history,
            server_system_prompt="server",
            allowed_tool_names=pve_chat_module._ALLOWED_TOOL_NAMES,
        )
        pve_chat_module._validate_confirmation_history(
            messages,
            requester_id=None,
            scope_type=None,
            scope_id=None,
            allowed_vmids=None,
        )
    finally:
        _cleanup_tokens(token)
