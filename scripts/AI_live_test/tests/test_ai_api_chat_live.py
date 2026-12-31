"""ai_api_chat_live 的離線測試：錯誤訊息、斷線處理與多輪對話歷史。"""

from __future__ import annotations

import copy
import http.client
import io
import json
from urllib.error import HTTPError, URLError

import ai_api_chat_live
import pytest
from ai_api_chat_live import APIRequestError, _error_message, chat, request_json


def _json_bytes(payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


class _FakeResponse:
    def __init__(self, body: bytes = b"", read_error: BaseException | None = None):
        self._body = body
        self._read_error = read_error

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self):
        if self._read_error is not None:
            raise self._read_error
        return self._body


def test_error_message_reads_message_from_dict_detail():
    body = _json_bytes(
        {
            "detail": {
                "error": "rate_limit_exceeded",
                "message": "已超過帳號每分鐘點數上限（20 點）。",
                "scope": "account",
                "limit": 20,
                "current": 24,
                "reset_at": "2026-12-30T00:01:00+00:00",
            }
        }
    )
    assert _error_message(body) == "已超過帳號每分鐘點數上限（20 點）。"


def test_error_message_still_reads_string_detail_and_error_dict():
    assert _error_message(_json_bytes({"detail": "找不到模型"})) == "找不到模型"
    assert (
        _error_message(_json_bytes({"error": {"message": "上游錯誤", "type": "x"}}))
        == "上游錯誤"
    )


def test_request_json_429_shows_detail_message_and_retry_after(monkeypatch):
    def fake_urlopen(_request, **_kwargs):
        body = _json_bytes(
            {
                "detail": {
                    "error": "rate_limit_exceeded",
                    "message": "已超過帳號每分鐘點數上限（20 點）。",
                    "scope": "account",
                    "limit": 20,
                    "current": 24,
                    "reset_at": "2026-12-30T00:01:00+00:00",
                }
            }
        )
        raise HTTPError(
            "https://example.test/api/v1/ai-proxy/chat/completions",
            429,
            "Too Many Requests",
            {"Retry-After": "60"},
            io.BytesIO(body),
        )

    monkeypatch.setattr(ai_api_chat_live, "urlopen", fake_urlopen)

    with pytest.raises(APIRequestError) as exc_info:
        request_json(
            "https://example.test/api/v1/ai-proxy", "POST", "chat/completions", "key"
        )
    message = str(exc_info.value)
    assert "HTTP 429" in message
    assert "已超過帳號每分鐘點數上限（20 點）。" in message
    assert "60 秒" in message
    assert "無法辨識的錯誤格式" not in message


@pytest.mark.parametrize(
    "read_error",
    [
        http.client.IncompleteRead(b"partial", expected=10),
        ConnectionResetError(104, "Connection reset by peer"),
    ],
)
def test_request_json_http_error_read_disconnect(monkeypatch, read_error):
    class _FailingErrorBody:
        def read(self):
            raise read_error

    def fake_urlopen(_request, **_kwargs):
        raise HTTPError(
            "https://example.test/api/v1/ai-proxy/chat/completions",
            502,
            "Bad Gateway",
            {"Retry-After": "30"},
            _FailingErrorBody(),
        )

    monkeypatch.setattr(ai_api_chat_live, "urlopen", fake_urlopen)

    with pytest.raises(APIRequestError) as exc_info:
        request_json(
            "https://example.test/api/v1/ai-proxy", "POST", "chat/completions", "key"
        )
    message = str(exc_info.value)
    assert "HTTP 502" in message
    assert "錯誤內容讀取中斷" in message
    assert "30 秒" in message


@pytest.mark.parametrize(
    "error",
    [
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        http.client.IncompleteRead(b"partial", expected=10),
        ConnectionResetError(104, "Connection reset by peer"),
    ],
)
def test_request_json_converts_disconnect_exceptions(monkeypatch, error):
    def fake_urlopen(_request, **_kwargs):
        raise error

    monkeypatch.setattr(ai_api_chat_live, "urlopen", fake_urlopen)

    with pytest.raises(APIRequestError) as exc_info:
        request_json("https://example.test/api/v1/ai-proxy", "GET", "models", "key")
    assert "無法連線到 API" in str(exc_info.value)


def test_request_json_converts_read_disconnect(monkeypatch):
    def fake_urlopen(_request, **_kwargs):
        return _FakeResponse(
            read_error=ConnectionResetError(104, "Connection reset by peer")
        )

    monkeypatch.setattr(ai_api_chat_live, "urlopen", fake_urlopen)

    with pytest.raises(APIRequestError) as exc_info:
        request_json("https://example.test/api/v1/ai-proxy", "GET", "models", "key")
    assert "無法連線到 API" in str(exc_info.value)


def test_request_json_converts_url_error(monkeypatch):
    def fake_urlopen(_request, **_kwargs):
        raise URLError("name resolution failed")

    monkeypatch.setattr(ai_api_chat_live, "urlopen", fake_urlopen)

    with pytest.raises(APIRequestError) as exc_info:
        request_json("https://example.test/api/v1/ai-proxy", "GET", "models", "key")
    assert "無法連線到 API" in str(exc_info.value)


def test_request_json_raises_for_error_in_200_body(monkeypatch):
    body = _json_bytes(
        {
            "error": {
                "message": "上游模型逾時，請稍後再試。",
                "type": "upstream_error",
                "param": None,
                "code": "timeout",
            }
        }
    )

    def fake_urlopen(_request, **_kwargs):
        return _FakeResponse(body)

    monkeypatch.setattr(ai_api_chat_live, "urlopen", fake_urlopen)

    with pytest.raises(APIRequestError) as exc_info:
        request_json(
            "https://example.test/api/v1/ai-proxy", "POST", "chat/completions", "key"
        )
    assert "上游模型逾時，請稍後再試。" in str(exc_info.value)


def test_request_json_returns_success_payload(monkeypatch):
    payload = {"data": [{"id": "model-a"}]}

    def fake_urlopen(_request, **_kwargs):
        return _FakeResponse(_json_bytes(payload))

    monkeypatch.setattr(ai_api_chat_live, "urlopen", fake_urlopen)

    assert (
        request_json("https://example.test/api/v1/ai-proxy", "GET", "models", "key")
        == payload
    )


def test_chat_removes_user_message_when_answer_is_empty(monkeypatch, capsys):
    sent_messages = []

    def fake_request_json(_base_url, _method, _path, _api_key, payload=None):
        sent_messages.append(copy.deepcopy(payload["messages"]))
        if len(sent_messages) == 1:
            return {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": ""},
                        "finish_reason": "length",
                    }
                ]
            }
        return {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "第二句的回答"},
                    "finish_reason": "stop",
                }
            ]
        }

    prompts = iter(["第一句", "第二句", "q"])
    monkeypatch.setattr(ai_api_chat_live, "request_json", fake_request_json)
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(prompts))

    chat("https://example.test/api/v1/ai-proxy", "model-a", "key")

    assert sent_messages[0] == [{"role": "user", "content": "第一句"}]
    # 空回覆的那則 user 訊息應已移除，不可連續送出兩則 user 訊息。
    assert sent_messages[1] == [{"role": "user", "content": "第二句"}]
    output = capsys.readouterr().out
    assert "模型沒有回傳文字內容" in output
    assert "第二句的回答" in output
