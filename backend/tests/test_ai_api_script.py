"""手動腳本 test_ai_api.py 的串流解析與速率限制判讀回歸測試。

腳本本身在 conftest 的 collect_ignore 裡（不是 pytest 測試），這裡以
importlib 載入它，只測純函式與以假 httpx 客戶端餵入的流程。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parent / "test_ai_api.py"
_SPEC = importlib.util.spec_from_file_location("test_ai_api_manual_script", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
script = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = script
_SPEC.loader.exec_module(script)


# ─── 速率限制：發送量規劃與 scope 分類 ───────────────────────────────────────


def test_plan_caps_concurrent_at_max_in_progress_and_exceeds_remaining() -> None:
    status = {"remaining": 20, "max_in_progress": 3, "limit_per_minute": 20}
    assert script._plan_rate_limit_test(status, 19, 6) == (3, 22)


def test_plan_keeps_requested_concurrent_when_in_progress_is_unlimited() -> None:
    status = {"remaining": 20, "max_in_progress": None}
    assert script._plan_rate_limit_test(status, 19, 6) == (19, 6)


def test_rate_limit_detail_info_reads_scope() -> None:
    assert script._rate_limit_detail_info(
        {"scope": "in_progress", "current": 3, "limit": 3}
    ) == ("in_progress", "3/3")
    assert script._rate_limit_detail_info(
        {"scope": "account", "current": 20, "limit": 20}
    ) == (
        "account",
        "20/20",
    )
    assert script._rate_limit_detail_info("not a dict") == ("", "")
    assert script._rate_limit_detail_info({}) == ("", "?/?")


class _Fake429Response:
    def __init__(self, scope: str) -> None:
        self.status_code = 429
        self.text = "429"
        self._scope = scope

    def json(self):
        return {
            "detail": {"scope": self._scope, "current": 3, "limit": 3, "message": "x"}
        }


def _install_rate_limit_clients(monkeypatch: pytest.MonkeyPatch, scope: str) -> None:
    monkeypatch.setattr(
        script,
        "_fetch_rate_limit_status",
        lambda: {
            "limit_per_minute": 20,
            "remaining": 20,
            "max_in_progress": 3,
            "disabled": False,
        },
    )
    monkeypatch.setattr(script.time, "sleep", lambda *args: None)

    class _AsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, *args, **kwargs):
            return _Fake429Response(scope)

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *args, **kwargs):
            return _Fake429Response(scope)

    monkeypatch.setattr(script.httpx, "AsyncClient", _AsyncClient)
    monkeypatch.setattr(script.httpx, "Client", _Client)


def test_rate_limit_in_progress_only_does_not_claim_redis_is_working(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_rate_limit_clients(monkeypatch, "in_progress")

    script.test_rate_limit("model")

    output = capsys.readouterr().out
    assert "只出現同時進行數限制" in output
    assert "帳號額度限制正常運作" not in output
    assert "Redis 速率限制正常運作" not in output


def test_rate_limit_account_scope_claims_account_limit_is_working(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _install_rate_limit_clients(monkeypatch, "account")

    script.test_rate_limit("model")

    output = capsys.readouterr().out
    assert "Redis 帳號額度限制正常運作" in output
