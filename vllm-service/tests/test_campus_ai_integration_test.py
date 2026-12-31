from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import campus_ai_integration_test as campus
from campus_ai_integration_test import CampusAIIntegrationTester, CaseResult


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text or str(self._payload)

    def json(self):
        return self._payload


def _tester(**kwargs) -> CampusAIIntegrationTester:
    defaults = {
        "base_url": "http://backend.test",
        "api_v1_str": "/api/v1",
        "username": "user@example.com",
        "password": "secret",
        "timeout": 90,
        "verify_ssl": True,
    }
    defaults.update(kwargs)
    return CampusAIIntegrationTester(**defaults)


def _args(**kwargs):
    values = {
        "base_url": "http://backend.test",
        "api_v1_str": "/api/v1",
        "username": "user@example.com",
        "password": "secret",
        "totp_code": "",
        "template_prompt": "我想建立python環境",
        "pve_prompt": "請幫我看節點狀態",
        "timeout": 90,
        "insecure": False,
        "skip_pve_chat": False,
    }
    values.update(kwargs)
    return SimpleNamespace(**values)


def test_docstring_states_admin_requirement_and_access_token_env():
    assert "管理員" in (campus.__doc__ or "")
    assert "CAMPUS_BACKEND_ACCESS_TOKEN" in (campus.__doc__ or "")
    assert "以一般帳號登入" not in (campus.__doc__ or "")


def test_preset_access_token_is_used_for_auth_headers_without_login():
    tester = _tester(access_token="preset-token")

    assert tester._auth_headers() == {"Authorization": "Bearer preset-token"}


def test_run_with_env_access_token_skips_login(monkeypatch):
    calls = []
    seen_headers = []

    async def fake_login(self):
        calls.append("login")

    async def fake_template(self, prompt):
        calls.append("template")
        seen_headers.append(self._auth_headers())
        return CaseResult("template_recommendation", True, 200, 1, {})

    async def fake_pve(self, prompt):
        calls.append("pve")
        seen_headers.append(self._auth_headers())
        return CaseResult("pve_chat", True, 200, 1, {})

    monkeypatch.setattr(campus.CampusAIIntegrationTester, "login", fake_login)
    monkeypatch.setattr(
        campus.CampusAIIntegrationTester, "run_template_recommendation", fake_template
    )
    monkeypatch.setattr(campus.CampusAIIntegrationTester, "run_pve_chat", fake_pve)
    monkeypatch.setenv("CAMPUS_BACKEND_ACCESS_TOKEN", "preset-token")
    monkeypatch.setattr(sys, "argv", ["prog"])

    results, _payload = asyncio.run(campus._run(_args(username="", password="")))

    assert calls == ["template", "pve"]
    assert [result.success for result in results] == [True, True]
    # 環境變數的 token 必須真的傳進 tester，兩個案例都用它組 Authorization 標頭。
    assert seen_headers == [
        {"Authorization": "Bearer preset-token"},
        {"Authorization": "Bearer preset-token"},
    ]


def test_skip_pve_chat_runs_only_template_recommendation(monkeypatch):
    calls = []

    async def fake_login(self):
        calls.append("login")

    async def fake_template(self, prompt):
        calls.append("template")
        return CaseResult("template_recommendation", True, 200, 1, {})

    async def fake_pve(self, prompt):
        calls.append("pve")
        return CaseResult("pve_chat", True, 200, 1, {})

    monkeypatch.setattr(campus.CampusAIIntegrationTester, "login", fake_login)
    monkeypatch.setattr(
        campus.CampusAIIntegrationTester, "run_template_recommendation", fake_template
    )
    monkeypatch.setattr(campus.CampusAIIntegrationTester, "run_pve_chat", fake_pve)
    monkeypatch.delenv("CAMPUS_BACKEND_ACCESS_TOKEN", raising=False)

    results, _payload = asyncio.run(campus._run(_args(skip_pve_chat=True)))

    assert calls == ["login", "template"]
    assert [result.name for result in results] == ["template_recommendation"]


def test_login_turnstile_rejection_points_to_access_token_env():
    tester = _tester()

    async def fake_request(method, path, **kwargs):
        # 後端 zh-TW 語系（auth.turnstileRequired）的實際回覆，不含 Turnstile 字樣。
        return FakeResponse(400, text='{"detail": "請先完成「我不是機器人」驗證"}')

    tester._request = fake_request  # type: ignore[method-assign]

    with pytest.raises(RuntimeError) as excinfo:
        asyncio.run(tester.login())

    assert "CAMPUS_BACKEND_ACCESS_TOKEN" in str(excinfo.value)


def test_template_recommendation_empty_summary_is_failure():
    tester = _tester(access_token="tok")

    async def fake_request(method, path, **kwargs):
        return FakeResponse(
            200,
            payload={
                "summary": "   ",
                "final_plan": {"summary": ""},
                "ai_metrics": {"prompt_tokens": 1},
            },
        )

    tester._request = fake_request  # type: ignore[method-assign]

    result = asyncio.run(tester.run_template_recommendation("prompt"))

    assert result.success is False
    assert result.status_code == 200
    assert result.detail["error"] == "推薦摘要為空"


def test_template_recommendation_nonempty_summary_is_success():
    tester = _tester(access_token="tok")

    async def fake_request(method, path, **kwargs):
        return FakeResponse(
            200,
            payload={
                "summary": "建議使用 Python 範本",
                "final_plan": {
                    "summary": "建議使用 Python 範本",
                    "form_prefill": {"resource_type": "lxc"},
                },
                "ai_metrics": {
                    "prompt_tokens": 11,
                    "completion_tokens": 7,
                    "total_tokens": 18,
                },
            },
        )

    tester._request = fake_request  # type: ignore[method-assign]

    result = asyncio.run(tester.run_template_recommendation("prompt"))

    assert result.success is True
    assert result.name == "template_recommendation"
    assert "error" not in result.detail
    assert result.detail["summary_preview"] == "建議使用 Python 範本"
    assert result.detail["prompt_tokens"] == 11
    assert result.detail["completion_tokens"] == 7
    assert result.detail["total_tokens"] == 18


def test_template_recommendation_uses_recommend_path_not_chat():
    tester = _tester(access_token="tok")
    calls = []

    async def fake_request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return FakeResponse(200, payload={"summary": "建議使用 Python 範本"})

    tester._request = fake_request  # type: ignore[method-assign]

    result = asyncio.run(tester.run_template_recommendation("prompt"))

    assert result.success is True
    assert [path for _method, path, _kwargs in calls] == [
        "/ai/template-recommendation/recommend"
    ]
    assert calls[0][0] == "POST"
    assert calls[0][2]["json_body"] == {
        "messages": [{"role": "user", "content": "prompt"}],
        "top_k": 5,
    }
    assert all(
        path != "/ai/template-recommendation/chat" for _m, path, _k in calls
    )


def test_template_recommendation_timeout_becomes_failed_result_not_exception():
    tester = _tester(access_token="tok")

    async def fake_request(method, path, **kwargs):
        raise httpx.ReadTimeout("")

    tester._request = fake_request  # type: ignore[method-assign]

    result = asyncio.run(tester.run_template_recommendation("prompt"))

    assert result.success is False
    assert result.status_code is None
    assert "ReadTimeout" in result.detail["error"]


def test_pve_chat_timeout_becomes_failed_result_not_exception():
    tester = _tester(access_token="tok")

    async def fake_request(method, path, **kwargs):
        raise httpx.ReadTimeout("")

    tester._request = fake_request  # type: ignore[method-assign]

    result = asyncio.run(tester.run_pve_chat("prompt"))

    assert result.success is False
    assert result.status_code is None
    assert "ReadTimeout" in result.detail["error"]


def test_run_keeps_results_when_first_case_times_out(monkeypatch):
    async def fake_login(self):
        self._access_token = "tok"

    def make_request():
        calls = []

        async def fake_request(self, method, path, **kwargs):
            calls.append(path)
            if path == "/ai/template-recommendation/recommend":
                raise httpx.ReadTimeout("")
            return FakeResponse(200, payload={"reply": "節點正常", "tools_called": []})

        return fake_request

    monkeypatch.setattr(campus.CampusAIIntegrationTester, "login", fake_login)
    monkeypatch.setattr(
        campus.CampusAIIntegrationTester, "_request", make_request()
    )
    monkeypatch.delenv("CAMPUS_BACKEND_ACCESS_TOKEN", raising=False)

    results, payload = asyncio.run(campus._run(_args()))

    assert [result.name for result in results] == [
        "template_recommendation",
        "pve_chat",
    ]
    assert results[0].success is False
    assert results[1].success is True
    assert len(payload["results"]) == 2


def test_main_error_message_includes_exception_type(monkeypatch, capsys):
    async def fake_run(args):
        raise httpx.ReadTimeout("")

    monkeypatch.setattr(campus, "_run", fake_run)
    monkeypatch.setattr(sys, "argv", ["prog", "--username", "u", "--password", "p"])

    assert campus.main() == 2
    assert "ReadTimeout" in capsys.readouterr().err
