"""app.api.websocket.jobs 的輪詢、提醒快取、等待間隔與錯誤關閉分支。"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi import WebSocket

from app.api.websocket import jobs as jobs_ws

USER_ID = uuid.uuid4()


class FakeSession:
    def __init__(self, user: Any) -> None:
        self.user = user
        self.closed = False

    def expire_all(self) -> None:
        pass

    def get(self, model: Any, key: Any) -> Any:
        return self.user

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class FakeWs:
    """receive 依序：腳本為 None 時等到被 wait_for 逾時取消，否則回傳該訊息。"""

    def __init__(
        self,
        script: list[dict[str, Any] | None] | None = None,
        *,
        send_error: Exception | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self.script = list(script or [])
        self.send_error = send_error
        self.close_error = close_error
        self.sent: list[str] = []
        self.closed_with: list[int] = []
        self.accepted = False
        self.receive_calls = 0

    async def accept(self) -> None:
        self.accepted = True

    async def send_text(self, text: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(text)

    async def receive(self) -> dict[str, Any]:
        self.receive_calls += 1
        item = self.script.pop(0) if self.script else None
        if item is None:
            await asyncio.sleep(3600)
            return {}
        return item

    async def close(self, code: int = 1000) -> None:
        self.closed_with.append(code)
        if self.close_error is not None:
            raise self.close_error


class Snap:
    def __init__(self, n: int, reminders: list[str] | None) -> None:
        self.n = n
        self.reminders = reminders

    def model_dump_json(self) -> str:
        return f"{self.n}:{self.reminders}"


def _user() -> SimpleNamespace:
    return SimpleNamespace(
        id=USER_ID,
        email="jobs@example.com",
        is_active=True,
        token_version=1,
        totp_required=False,
        totp_enabled=False,
    )


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> FakeSession:
    s = FakeSession(_user())

    async def fake_get_ws_current_user(websocket: Any, token: str) -> Any:
        return _user(), s

    monkeypatch.setattr(jobs_ws, "get_ws_current_user", fake_get_ws_current_user)
    monkeypatch.setattr(jobs_ws, "_SNAPSHOT_INTERVAL_SECONDS", 0.01)
    return s


def test_poll_returns_snapshot_for_valid_user(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, int, bool]] = []
    sentinel = object()

    def fake_fetch(
        session: Any, user: Any, limit: int, *, include_reminders: bool
    ) -> Any:
        calls.append((user.id, limit, include_reminders))
        return sentinel

    monkeypatch.setattr(jobs_ws, "_fetch_snapshot", fake_fetch)

    result = jobs_ws._poll(
        cast(Any, FakeSession(_user())), USER_ID, 1, include_reminders=True
    )

    assert result is sentinel
    assert calls == [(USER_ID, 20, True)]


async def test_wait_for_client_returns_immediately_when_interval_elapsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_ws, "_SNAPSHOT_INTERVAL_SECONDS", 0.0)
    # 腳本第一筆是斷線：若 _wait_for_client 讀了 client 就會拋
    # WebSocketDisconnect，腳本也被取走，兩者都不該發生。
    script = [{"type": "websocket.disconnect", "code": 1000}]
    ws = FakeWs(script)
    # 間隔已到就直接返回、不進入等待：直接監看 wait_for 是否被呼叫，
    # 因為 timeout<=0 時 wait_for 會在 receive() 本體執行前就取消，
    # 只看 receive 呼叫次數抓不到「沒檢查間隔就進等待」的退化。
    wait_for_calls: list[float | None] = []
    real_wait_for = asyncio.wait_for

    async def spy_wait_for(
        awaitable: Any, timeout: float | None = None
    ) -> Any:
        wait_for_calls.append(timeout)
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(asyncio, "wait_for", spy_wait_for)

    await jobs_ws._wait_for_client(cast(WebSocket, ws))

    assert wait_for_calls == []
    assert ws.receive_calls == 0
    assert ws.script == script


async def test_reminders_are_cached_between_refresh_rounds(
    monkeypatch: pytest.MonkeyPatch, session: FakeSession
) -> None:
    monkeypatch.setattr(jobs_ws, "_REMINDER_REFRESH_ROUNDS", 2)
    rounds: list[bool] = []

    def fake_poll_once(
        user_id: uuid.UUID, token_version: int, *, include_reminders: bool
    ) -> Snap:
        rounds.append(include_reminders)
        n = len(rounds)
        return Snap(n, ["due-soon"] if include_reminders else None)

    monkeypatch.setattr(jobs_ws, "_poll_once", fake_poll_once)
    ws = FakeWs([None, {"type": "websocket.disconnect", "code": 1000}])

    await asyncio.wait_for(
        jobs_ws.jobs_ws_proxy(cast(WebSocket, ws), token="t"), timeout=2
    )

    assert rounds == [True, False]
    # 非刷新輪沿用上一輪的提醒
    assert ws.sent == ["1:['due-soon']", "2:['due-soon']"]
    assert session.closed


async def test_close_failure_after_error_is_ignored(
    monkeypatch: pytest.MonkeyPatch, session: FakeSession
) -> None:
    monkeypatch.setattr(jobs_ws, "_poll_once", lambda *a, **k: Snap(1, None))
    ws = FakeWs(
        send_error=RuntimeError("send failed"),
        close_error=RuntimeError("already closed"),
    )

    await asyncio.wait_for(
        jobs_ws.jobs_ws_proxy(cast(WebSocket, ws), token="t"), timeout=2
    )

    assert ws.closed_with == [1011]


async def test_lang_query_param_overrides_browser_language(
    monkeypatch: pytest.MonkeyPatch, session: FakeSession
) -> None:
    """網址帶 lang=ja 時，經 threadpool 輪詢看到的語言要是 ja，而不是瀏覽器語言。"""
    from app.core.i18n import get_current_language
    from app.core.request_context import RequestContext, set_request_context

    seen: list[str] = []

    def fake_poll_once(
        user_id: uuid.UUID, token_version: int, *, include_reminders: bool
    ) -> Snap:
        seen.append(get_current_language())
        return Snap(1, None)

    monkeypatch.setattr(jobs_ws, "_poll_once", fake_poll_once)
    ws = FakeWs([None, {"type": "websocket.disconnect", "code": 1000}])
    ws.query_params = {"lang": "ja"}  # type: ignore[attr-defined]
    try:
        await asyncio.wait_for(
            jobs_ws.jobs_ws_proxy(cast(WebSocket, ws), token="t"), timeout=2
        )
    finally:
        set_request_context(RequestContext())

    assert seen and all(language == "ja" for language in seen)


async def test_without_lang_param_language_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, session: FakeSession
) -> None:
    from app.core.i18n import get_current_language
    from app.core.request_context import RequestContext, set_request_context

    set_request_context(RequestContext(language="en"))
    seen: list[str] = []

    def fake_poll_once(
        user_id: uuid.UUID, token_version: int, *, include_reminders: bool
    ) -> Snap:
        seen.append(get_current_language())
        return Snap(1, None)

    monkeypatch.setattr(jobs_ws, "_poll_once", fake_poll_once)
    ws = FakeWs([None, {"type": "websocket.disconnect", "code": 1000}])

    await asyncio.wait_for(
        jobs_ws.jobs_ws_proxy(cast(WebSocket, ws), token="t"), timeout=2
    )

    assert seen and all(language == "en" for language in seen)
