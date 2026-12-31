from __future__ import annotations

import pytest

from app.ai.pve_log import ssh_exec as ssh_exec_module
from app.ai.pve_log.schemas import (
    ChatRequest,
    ChatResponse,
    SSHConfirmRequest,
    SSHExecResult,
)
from app.api.routes import ai_pve_log as route


@pytest.mark.asyncio
async def test_chat_forwards_session_to_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def _fake_chat(
        *,
        message: str | None = None,
        history: list[dict] | None = None,
        session=None,
        requester_id=None,
    ) -> ChatResponse:
        captured["message"] = message
        captured["history"] = history
        captured["session"] = session
        captured["requester_id"] = requester_id
        return ChatResponse(reply="ok")

    monkeypatch.setattr(route, "pve_chat", _fake_chat)
    fake_session = object()
    fake_user = type("UserStub", (), {"id": "user-1"})()
    result = await route.chat(
        ChatRequest(message="ping"),
        fake_user,
        fake_session,
    )
    assert result.reply == "ok"
    assert captured["message"] == "ping"
    assert captured["history"] is None
    assert captured["session"] is fake_session
    assert captured["requester_id"] == "user-1"


@pytest.mark.asyncio
async def test_chat_forwards_messages_as_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """帶 messages 的請求要整段轉成 history，漏傳就失去對話前文。"""
    captured: dict[str, object] = {}

    async def _fake_chat(
        *,
        message: str | None = None,
        history: list[dict] | None = None,
        session=None,
        requester_id=None,
    ) -> ChatResponse:
        captured["message"] = message
        captured["history"] = history
        captured["session"] = session
        captured["requester_id"] = requester_id
        return ChatResponse(reply="ok")

    monkeypatch.setattr(route, "pve_chat", _fake_chat)
    messages = [
        {"role": "user", "content": "列出節點"},
        {"role": "assistant", "content": "節點正常。"},
    ]
    result = await route.chat(
        ChatRequest(messages=messages),
        type("UserStub", (), {"id": "user-1"})(),
        object(),
    )
    assert result.reply == "ok"
    assert captured["message"] is None
    assert captured["history"] == messages


@pytest.mark.asyncio
async def test_post_ssh_confirm_forwards_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def _fake_confirm_exec(
        req: SSHConfirmRequest,
        *,
        session=None,
        requester_id=None,
    ) -> SSHExecResult:
        captured["session"] = session
        captured["requester_id"] = requester_id
        return SSHExecResult(
            vmid=157,
            command=req.command or "python3 --version",
        )

    monkeypatch.setattr(ssh_exec_module, "confirm_exec", _fake_confirm_exec)

    fake_session = object()
    req = SSHConfirmRequest(
        token="abc",
        approved=True,
        command="python3 --version",
    )
    fake_user = type("UserStub", (), {"id": "user-1"})()
    result = await route.post_ssh_confirm(req, fake_user, fake_session)
    assert result.vmid == 157
    assert captured["session"] is fake_session
    assert captured["requester_id"] == "user-1"
