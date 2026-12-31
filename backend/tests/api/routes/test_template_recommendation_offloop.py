"""/ai/template-recommendation 的同步 PVE／DB 呼叫不可在 event loop 上執行。

async 路由直接呼叫同步的 PVE／DB 程式碼，PVE 一慢整個 worker 的 event loop
就凍住（VNC、終端機、教室 WS 全部卡住）。這裡記錄各同步步驟執行時的 thread，
確認都不在 event loop 的 thread 上；另外確認應用範本目錄讀取失敗也會短暫快取。
"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from app.ai.adherence_check import check_adherence as real_check_adherence
from app.ai.role_contracts import AdherenceReason, AdherenceResult, AdherenceVerdict
from app.ai.template_recommendation import options_service
from app.ai.template_recommendation.schemas import ChatMessage, ChatRequest
from app.api.routes import ai_template_recommendation as route
from app.services.llm_gateway.usage_writer import get_usage_writer


class _Stop(Exception):
    pass


@pytest.fixture
def thread_log(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    log: dict[str, int] = {}

    def fake_gpu(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        log["gpu"] = threading.get_ident()
        return []

    def fake_resources(*args: Any, **kwargs: Any) -> dict[str, Any]:
        log["resources"] = threading.get_ident()
        return {}

    def fake_record(**kwargs: Any) -> None:
        log["record"] = threading.get_ident()

    def fake_live_nodes(*args: Any, **kwargs: Any) -> list[Any]:
        log["live_nodes"] = threading.get_ident()
        return []

    async def fake_plan(*args: Any, **kwargs: Any) -> Any:
        # live_nodes_task 是在呼叫 generate_ai_plan 之前建立的：先讓出
        # event loop，等它經 to_thread 執行完，才拋 _Stop，否則任務會在
        # finally 裡被取消，還沒開始就結束，這一步根本沒被驗證。
        for _ in range(100):
            if "live_nodes" in log:
                break
            await asyncio.sleep(0.01)
        raise _Stop()

    async def fake_completion(*args: Any, **kwargs: Any) -> Any:
        raise _Stop()

    monkeypatch.setattr(options_service, "resolve_recommend_gpu_options", fake_gpu)
    monkeypatch.setattr(options_service, "resolve_resource_options", fake_resources)
    monkeypatch.setattr(
        options_service, "get_live_device_nodes_cached", fake_live_nodes
    )
    monkeypatch.setattr(route, "generate_ai_plan", fake_plan)
    monkeypatch.setattr(route.client, "create_chat_completion", fake_completion)
    monkeypatch.setattr(route.ai_gateway_service, "record_template_call", fake_record)
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    return log


class _SettingsWithModel:
    """VLLM_MODEL_NAME 是唯讀 property：包一層只覆寫模型名稱，其餘照原設定。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    VLLM_MODEL_NAME = "test-model"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _request() -> ChatRequest:
    return ChatRequest(messages=[ChatMessage(role="user", content="我要架一個網站")])


_USER = SimpleNamespace(id="user-1")


async def test_recommend_runs_sync_work_off_the_event_loop(
    thread_log: dict[str, int],
) -> None:
    loop_thread = threading.get_ident()

    with pytest.raises(_Stop):
        await route.recommend(request=_request(), current_user=_USER, session=object())

    writer = get_usage_writer()
    with writer.lock:
        pending = list(writer.pending)
    if pending:
        await asyncio.gather(*(asyncio.wrap_future(future) for future in pending))
    assert set(thread_log) == {"gpu", "resources", "live_nodes", "record"}
    assert loop_thread not in thread_log.values()


async def test_resource_options_return_connection_before_model_wait(monkeypatch):
    import uuid

    from sqlalchemy import text
    from sqlalchemy.pool import QueuePool
    from sqlmodel import Session, create_engine

    isolated = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=QueuePool,
        pool_size=1,
    )
    monkeypatch.setattr(route, "engine", isolated)
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    # 候選清單裡有需要 GPU 的 VM 範本，resolve_recommend_gpu_options 才會
    # 走到依時段扣預約的查詢；沒有這步，GPU 預約路徑根本不會執行。
    monkeypatch.setattr(
        options_service,
        "get_application_templates_cached",
        lambda *_: [{"requires_gpu": True, "resource_type": "vm"}],
    )
    monkeypatch.setattr(options_service, "get_live_device_nodes_cached", lambda: [])
    monkeypatch.setattr(
        options_service,
        "build_resource_options_with_gpu",
        lambda *_: {"vm_operating_systems": []},
    )
    monkeypatch.setattr(
        options_service,
        "get_base_gpu_options_cached",
        lambda: [{"mapping_id": "gpu-1", "node": "pve1"}],
    )

    # 替身真的執行一筆查詢，並記錄當時的連線數；斷言留在測試本體，
    # 不要放在替身裡（load_options 會把例外吞成降級清單）。
    reservation_checkedout: list[int] = []

    def fake_apply_change_reservations(session, options, **_kwargs):
        session.exec(text("SELECT 1"))
        reservation_checkedout.append(isolated.pool.checkedout())
        return options

    monkeypatch.setattr(
        options_service.gpu_assignment_service,
        "apply_change_reservations",
        fake_apply_change_reservations,
    )

    registered_checkedout: list[int] = []

    def registered(*, session):
        session.exec(text("SELECT 1"))
        registered_checkedout.append(isolated.pool.checkedout())
        return set()

    monkeypatch.setattr(
        options_service.vm_template_repo, "registered_pve_vmids", registered
    )

    async def model(*_args, **_kwargs):
        assert isolated.pool.checkedout() == 0
        await asyncio.sleep(0)
        assert isolated.pool.checkedout() == 0
        raise _Stop

    monkeypatch.setattr(route, "generate_ai_plan", model)
    with Session(isolated) as session:
        with pytest.raises(_Stop):
            await route.recommend(
                request=_request(),
                current_user=SimpleNamespace(id=uuid.uuid4(), role="student"),
                session=session,
            )
        assert not session.in_transaction()
    # 查詢確實發生過，而且發生時連線是被借出的（1）；等模型期間已歸還（見 model）。
    assert reservation_checkedout == [1]
    assert registered_checkedout == [1]
    isolated.dispose()


def test_application_template_failure_is_cached_briefly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    def failing_catalog(**kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise RuntimeError("PVE down")

    monkeypatch.setattr(
        options_service.template_service, "list_student_catalog", failing_catalog
    )
    monkeypatch.setattr(
        options_service, "_application_templates_cache", {"at": 0.0, "items": None}
    )

    assert options_service.get_application_templates_cached(object()) == []
    assert options_service.get_application_templates_cached(object()) == []
    assert calls == 1
    assert (
        options_service._application_templates_cache["ttl"]
        == options_service.APPLICATION_TEMPLATES_FAILURE_TTL_SECONDS
    )


@pytest.mark.parametrize(
    "guard_result",
    [
        AdherenceResult(AdherenceVerdict.BLOCK, AdherenceReason.UNSUPPORTED_CLAIM),
        AdherenceResult(
            AdherenceVerdict.INSUFFICIENT_CONTEXT, AdherenceReason.CHECK_FAILED
        ),
        AdherenceResult(
            AdherenceVerdict.INSUFFICIENT_CONTEXT,
            AdherenceReason.INSUFFICIENT_CONTEXT,
        ),
    ],
)
async def test_recommend_adherence_rejection_returns_rule_based_plan(
    monkeypatch: pytest.MonkeyPatch,
    guard_result: AdherenceResult,
) -> None:
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    monkeypatch.setattr(
        options_service, "resolve_recommend_gpu_options", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        options_service, "resolve_resource_options", lambda *_a, **_k: {}
    )

    async def live_nodes() -> list[Any]:
        return []

    async def plan(
        *_args: Any, **_kwargs: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return (
            {
                "summary": "已建立資源",
                "application_target": {"service_name": "模型亂寫的服務"},
                "form_prefill": {"resource_type": "vm", "cores": 64},
            },
            {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
                "elapsed_seconds": 0.1,
                "usage_reported": True,
            },
        )

    async def blocked(*_args: Any, **_kwargs: Any) -> AdherenceResult:
        return guard_result

    records: list[dict[str, Any]] = []

    async def record(**kwargs: Any) -> None:
        records.append(kwargs)

    monkeypatch.setattr(options_service, "get_live_device_nodes_safely", live_nodes)
    monkeypatch.setattr(route, "generate_ai_plan", plan)
    monkeypatch.setattr(route, "check_adherence", blocked)
    monkeypatch.setattr(route, "_record_template_call", record)

    result = await route.recommend(
        request=_request(), current_user=_USER, session=object()
    )

    # 不放行（含檢查器失敗）時改回不經模型的規則配置，模型挑的欄位一律不用
    assert result["fallback"] is True
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "lxc"
    assert prefill["cores"] != 64
    assert "模型亂寫的服務" not in prefill["reason"]
    assert "已建立資源" not in result["summary"]
    assert [item["call_type"] for item in records[:2]] == [
        "recommend",
        "recommend_adherence",
    ]
    # 只有檢查本身失敗才記 error；檢查器正常判定不通過是成功呼叫，
    # 阻擋原因由日誌記錄，不算進平台錯誤率。
    if guard_result.reason_code is AdherenceReason.CHECK_FAILED:
        assert records[-1]["status"] == "error"
        assert records[-1]["error_message"] == guard_result.reason_code.value
    else:
        assert records[-1]["status"] == "success"
        assert records[-1]["error_message"] is None
    assert records[-1]["metrics"]["request_id"].endswith(":adherence")
