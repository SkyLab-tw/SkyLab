"""回歸測試：AI 範本推薦對模型輸出與使用者輸入的防護。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from time import perf_counter
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.ai.template_recommendation import recommendation_service as svc
from app.ai.template_recommendation.schemas import (
    ChatMessage,
    ChatRequest,
    RecommendationFormContext,
    RecommendationRequest,
)
from app.core.request_context import RequestContext, set_request_context
from app.exceptions import AppError, BadRequestError, UpstreamServiceError


class _FakeClient:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls = 0

    async def create_chat_completion(
        self,
        payload: dict[str, Any],
        *,
        profile: Any,
        timeout: float | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        assert profile.value in {"structured_object", "adherence_check"}
        self.calls += 1
        return {"choices": [{"message": {"content": self.content}}], "usage": {}}


@pytest.fixture
def fake_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        svc,
        "settings",
        SimpleNamespace(
            VLLM_MODEL_NAME="test-model",
            VLLM_MAX_TOKENS=256,
            VLLM_TEMPERATURE=0.1,
            VLLM_TOP_P=1.0,
            VLLM_TOP_K=5,
            VLLM_MIN_P=0.0,
            VLLM_PRESENCE_PENALTY=0.0,
            VLLM_REPETITION_PENALTY=1.0,
            VLLM_ENABLE_THINKING=False,
            VLLM_TIMEOUT=120,
            VLLM_PLANNER_TIMEOUT=60.0,
        ),
    )


# --- 模型輸出 null／型別錯誤不可變成 500 -------------------------------


def test_normalize_tolerates_null_and_wrongly_typed_fields() -> None:
    result = svc.normalize_ai_result(
        {
            "application_target": None,
            "form_prefill": None,
            "decision_factors": "abc",
            "summary": None,
        },
        RecommendationRequest(goal="架設網站"),
        [],
    )

    target = result["final_plan"]["application_target"]
    assert target["service_name"] == "架設網站"
    assert target["environment_reason"]
    # 說明一律由伺服器產生，不採用模型的 decision_factors／summary
    assert result["rule_basis"]["reasons"] == [target["environment_reason"]]
    assert result["summary"] == result["final_plan"]["summary"]
    assert "LXC" in result["summary"]
    assert "None" not in result["summary"]


def test_normalize_tolerates_string_form_prefill() -> None:
    result = svc.normalize_ai_result(
        {"form_prefill": "not-an-object"},
        RecommendationRequest(goal="架設網站"),
        [],
    )
    assert result["final_plan"]["form_prefill"]["resource_type"] == "lxc"


def test_immediate_no_end_string_false_keeps_end_time() -> None:
    end = datetime(2026, 10, 1, 12, tzinfo=UTC) + timedelta(days=7)
    request = RecommendationRequest(
        goal="架設網站",
        form_context=RecommendationFormContext(mode="immediate", end_at=end),
    )
    result = svc.normalize_ai_result(
        {"form_prefill": {"mode": "immediate", "immediate_no_end": "false"}},
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["end_at"] == end.isoformat()
    assert prefill["immediate_no_end"] is False


def test_immediate_no_end_missing_keeps_default_no_end() -> None:
    end = datetime(2026, 10, 1, 12, tzinfo=UTC)
    request = RecommendationRequest(
        goal="架設網站",
        form_context=RecommendationFormContext(
            mode="immediate", end_at=end, immediate_no_end=True
        ),
    )
    result = svc.normalize_ai_result(
        {"form_prefill": {"mode": "immediate"}}, request, []
    )
    assert result["final_plan"]["form_prefill"]["end_at"] == ""


@pytest.mark.parametrize(
    ("text", "days"),
    [
        ("3天", 3),
        ("2周", 14),
        ("兩個禮拜", 14),
        ("1個月", 30),
        ("3個月", 90),
        ("大概 2 weeks", 14),
        ("整個學期", 90),
        ("半年", None),
        ("還不確定", None),
        (None, None),
    ],
)
def test_parse_duration_days(text: str | None, days: int | None) -> None:
    assert svc.parse_duration_days(text) == days


@pytest.mark.parametrize(
    "text",
    ["0" * 50_000, "一" + " " * 50_000, "1" + " " * 50_000 + "個"],
    ids=["zeros", "cjk-then-spaces", "digit-spaces-ge"],
)
def test_parse_duration_days_is_linear_on_repetitive_input(text: str) -> None:
    started = perf_counter()
    assert svc.parse_duration_days(text) is None
    assert perf_counter() - started < 0.5


def _schedule_request(duration_days: int | None, lengths: list[int]) -> RecommendationRequest:
    start = datetime(2026, 10, 16, tzinfo=UTC)
    return RecommendationRequest(
        goal="架設網站",
        duration_days=duration_days,
        form_context=RecommendationFormContext(
            mode="scheduled",
            schedule_options=[
                {
                    "start_at": start,
                    "end_at": start + timedelta(days=length) - timedelta(seconds=1),
                }
                for length in lengths
            ],
        ),
    )


@pytest.mark.parametrize(
    ("duration_days", "lengths", "expected"),
    [
        (14, [3, 14, 30], 14),
        (90, [3, 14, 30, 45], 45),  # 排不滿三個月就給最長的較短時段
        (3, [14, 30], 14),
    ],
)
def test_schedule_follows_intake_duration_over_model_choice(
    duration_days: int, lengths: list[int], expected: int
) -> None:
    request = _schedule_request(duration_days, lengths)
    model_pick = request.form_context.schedule_options[-1]
    result = svc.normalize_ai_result(
        {
            "form_prefill": {
                "mode": "scheduled",
                "start_at": model_pick.start_at.isoformat(),
                "end_at": model_pick.end_at.isoformat(),
            }
        },
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    span = datetime.fromisoformat(prefill["end_at"]) - datetime.fromisoformat(
        prefill["start_at"]
    )
    assert round(span.total_seconds() / 86400) == expected
    assert prefill["duration_days"] == duration_days


def _period_options(start: datetime, lengths: list[int]) -> list[dict[str, Any]]:
    return [
        {
            "start_at": start,
            "end_at": start + timedelta(days=length) - timedelta(seconds=1),
        }
        for length in lengths
    ]


def _span_days(prefill: dict[str, Any]) -> int:
    span = datetime.fromisoformat(prefill["end_at"]) - datetime.fromisoformat(
        prefill["start_at"]
    )
    return round(span.total_seconds() / 86400)


def test_duration_change_repicks_existing_form_period_keeping_start() -> None:
    # 表單已有 14 天時段，使用者改口要 30 天時要重新挑，不可沿用舊時段
    start = datetime(2026, 10, 16, tzinfo=UTC)
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=30,
        form_context=RecommendationFormContext(
            mode="scheduled",
            start_at=start,
            end_at=start + timedelta(days=14) - timedelta(seconds=1),
            schedule_options=_period_options(start, [3, 14, 30]),
        ),
    )
    result = svc.normalize_ai_result({}, request, [])
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["start_at"] == start.isoformat()
    assert _span_days(prefill) == 30


def test_duration_matching_form_period_keeps_form_period() -> None:
    start = datetime(2026, 10, 16, tzinfo=UTC)
    form_end = start + timedelta(days=14) - timedelta(seconds=1)
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=14,
        form_context=RecommendationFormContext(
            mode="scheduled",
            start_at=start,
            end_at=form_end,
            schedule_options=_period_options(datetime(2026, 10, 20, tzinfo=UTC), [30]),
        ),
    )
    result = svc.normalize_ai_result({}, request, [])
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["start_at"] == start.isoformat()
    assert prefill["end_at"] == form_end.isoformat()


def test_duration_change_without_same_start_option_repicks_by_duration() -> None:
    # 沒有同起始日的選項時不可換成別的起始日：保留使用者自選的開始日，
    # 只依 duration_days 重算結束時間
    start = datetime(2026, 10, 16, tzinfo=UTC)
    option_start = datetime(2026, 10, 20, tzinfo=UTC)
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=30,
        form_context=RecommendationFormContext(
            mode="scheduled",
            start_at=start,
            end_at=start + timedelta(days=14) - timedelta(seconds=1),
            schedule_options=_period_options(option_start, [30]),
        ),
    )
    result = svc.normalize_ai_result({}, request, [])
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["start_at"] == start.isoformat()
    assert _span_days(prefill) == 30
    assert prefill["end_at"] == (
        start + timedelta(days=30) - timedelta(seconds=1)
    ).isoformat()


def test_duration_change_with_no_schedule_options_keeps_start() -> None:
    # 沒有可用時段選項時改口一樣要生效：保留開始日，依 duration_days 補結束時間
    start = datetime(2026, 10, 16, tzinfo=UTC)
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=30,
        form_context=RecommendationFormContext(
            mode="scheduled",
            start_at=start,
            end_at=start + timedelta(days=14) - timedelta(seconds=1),
            schedule_options=[],
        ),
    )
    result = svc.normalize_ai_result({}, request, [])
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["start_at"] == start.isoformat()
    assert prefill["end_at"] == (
        start + timedelta(days=30) - timedelta(seconds=1)
    ).isoformat()


def test_start_only_form_period_keeps_user_start_and_fills_end_from_duration() -> None:
    # 只填開始時間時，不可換成第一個可用時段；依 duration 補結束時間
    start = datetime(2026, 11, 15, tzinfo=UTC)
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=14,
        form_context=RecommendationFormContext(
            mode="scheduled",
            start_at=start,
            schedule_options=_period_options(datetime(2026, 10, 16, tzinfo=UTC), [3, 14, 30]),
        ),
    )
    result = svc.normalize_ai_result({}, request, [])
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["start_at"] == start.isoformat()
    assert prefill["end_at"] == (
        start + timedelta(days=14) - timedelta(seconds=1)
    ).isoformat()


def test_start_only_form_period_without_duration_keeps_start_without_end() -> None:
    start = datetime(2026, 11, 15, tzinfo=UTC)
    request = RecommendationRequest(
        goal="架設網站",
        form_context=RecommendationFormContext(
            mode="scheduled",
            start_at=start,
            schedule_options=_period_options(datetime(2026, 10, 16, tzinfo=UTC), [3, 14, 30]),
        ),
    )
    result = svc.normalize_ai_result({}, request, [])
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["start_at"] == start.isoformat()
    assert prefill["end_at"] == ""


def test_start_only_uses_option_starting_at_user_start() -> None:
    start = datetime(2026, 11, 15, tzinfo=UTC)
    anchored_end = start + timedelta(days=30) - timedelta(hours=1)
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=30,
        form_context=RecommendationFormContext(
            mode="scheduled",
            start_at=start,
            schedule_options=[
                {
                    "start_at": datetime(2026, 10, 16, tzinfo=UTC),
                    "end_at": datetime(2026, 11, 15, tzinfo=UTC),
                },
                {"start_at": start, "end_at": anchored_end},
            ],
        ),
    )
    result = svc.normalize_ai_result({}, request, [])
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["start_at"] == start.isoformat()
    assert prefill["end_at"] == anchored_end.isoformat()


def test_immediate_model_end_at_is_kept_when_not_no_end() -> None:
    # 沒有 duration_days 時，模型給的未來結束時間要保留
    end = datetime.now(UTC) + timedelta(days=3)
    request = RecommendationRequest(
        goal="架設網站",
        form_context=RecommendationFormContext(mode="immediate"),
    )
    result = svc.normalize_ai_result(
        {
            "form_prefill": {
                "mode": "immediate",
                "immediate_no_end": False,
                "end_at": end.isoformat(),
            }
        },
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["end_at"] == end.isoformat()
    assert prefill["immediate_no_end"] is False


def test_immediate_form_end_is_recalculated_when_duration_changes() -> None:
    # 表單已有 3 天後的結束時間，使用者改口要 30 天時要從現在重算，
    # 不可沿用舊的 3 天
    end = datetime.now(UTC) + timedelta(days=3)
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=30,
        form_context=RecommendationFormContext(
            mode="immediate", end_at=end, immediate_no_end=False
        ),
    )
    result = svc.normalize_ai_result(
        {"form_prefill": {"mode": "immediate", "immediate_no_end": False}},
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["immediate_no_end"] is False
    assert prefill["end_at"] != end.isoformat()
    delta = (datetime.fromisoformat(prefill["end_at"]) - datetime.now(UTC)).total_seconds()
    assert 30 * 86400 - 3600 < delta < 30 * 86400 + 60


def test_immediate_form_end_kept_when_length_matches_duration() -> None:
    end = datetime.now(UTC) + timedelta(days=3)
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=3,
        form_context=RecommendationFormContext(
            mode="immediate", end_at=end, immediate_no_end=False
        ),
    )
    result = svc.normalize_ai_result(
        {"form_prefill": {"mode": "immediate", "immediate_no_end": False}},
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["end_at"] == end.isoformat()
    assert prefill["immediate_no_end"] is False


def test_immediate_duration_overrides_model_no_end() -> None:
    # 模型回無期限也不能蓋掉使用者選的 3 天
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=3,
        form_context=RecommendationFormContext(mode="immediate"),
    )
    result = svc.normalize_ai_result(
        {"form_prefill": {"mode": "immediate", "immediate_no_end": True}},
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["immediate_no_end"] is False
    assert prefill["end_at"]
    delta = (datetime.fromisoformat(prefill["end_at"]) - datetime.now(UTC)).total_seconds()
    assert 3 * 86400 - 3600 < delta < 3 * 86400 + 60


def test_immediate_duration_overrides_past_model_end_at() -> None:
    # 模型給的結束時間已過期時，duration_days 要從現在重算，不可採用過去的時間
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=3,
        form_context=RecommendationFormContext(mode="immediate"),
    )
    result = svc.normalize_ai_result(
        {
            "form_prefill": {
                "mode": "immediate",
                "immediate_no_end": False,
                "end_at": "2025-01-01T00:00:00",
            }
        },
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["immediate_no_end"] is False
    assert prefill["end_at"] != "2025-01-01T00:00:00"
    delta = (datetime.fromisoformat(prefill["end_at"]) - datetime.now(UTC)).total_seconds()
    assert 3 * 86400 - 3600 < delta < 3 * 86400 + 60


def test_immediate_past_model_end_at_without_duration_is_not_used() -> None:
    # 沒有 duration_days 時，模型給的已過去的結束時間不可採用
    request = RecommendationRequest(
        goal="架設網站",
        form_context=RecommendationFormContext(mode="immediate"),
    )
    result = svc.normalize_ai_result(
        {
            "form_prefill": {
                "mode": "immediate",
                "immediate_no_end": False,
                "end_at": "2025-01-01T00:00:00",
            }
        },
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["end_at"] == ""
    assert prefill["immediate_no_end"] is True


def test_immediate_naive_future_model_end_at_gets_timezone() -> None:
    # 模型給的結束時間沒有時區時，補上 UTC 後只要晚於現在就要採用
    end = datetime.now(UTC).replace(tzinfo=None) + timedelta(days=3)
    request = RecommendationRequest(
        goal="架設網站",
        form_context=RecommendationFormContext(mode="immediate"),
    )
    result = svc.normalize_ai_result(
        {
            "form_prefill": {
                "mode": "immediate",
                "immediate_no_end": False,
                "end_at": end.isoformat(),
            }
        },
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["end_at"] == end.replace(tzinfo=UTC).isoformat()
    assert prefill["immediate_no_end"] is False


def test_immediate_duration_fills_end_when_model_gives_no_end_at() -> None:
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=3,
        form_context=RecommendationFormContext(mode="immediate"),
    )
    result = svc.normalize_ai_result(
        {"form_prefill": {"mode": "immediate", "immediate_no_end": False}},
        request,
        [],
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["immediate_no_end"] is False
    assert prefill["end_at"]
    delta = (datetime.fromisoformat(prefill["end_at"]) - datetime.now(UTC)).total_seconds()
    assert 3 * 86400 - 3600 < delta < 3 * 86400 + 60


def test_immediate_rule_based_duration_fills_end_instead_of_no_end() -> None:
    # 規則備援沒有模型輸出：表單預設 immediate_no_end，但有 duration 時要補結束時間
    request = RecommendationRequest(
        goal="架設網站",
        duration_days=3,
        form_context=RecommendationFormContext(mode="immediate", immediate_no_end=True),
    )
    result = svc.normalize_ai_result({}, request, [])
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["immediate_no_end"] is False
    assert prefill["end_at"]


def test_service_name_prefers_selected_template_over_chat_goal() -> None:
    request = RecommendationRequest(
        goal="你好\n我想申請機器\n架網站\n不用\n30 天"
    )
    result = svc.normalize_ai_result(
        {"form_prefill": {"resource_type": "vm", "vm_template_id": 9200}},
        request,
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [],
            "application_templates": [
                {
                    "template_id": 9200,
                    "name": "Jupyter 資料分析",
                    "resource_type": "qemu",
                    "cores": 4,
                    "memory_mb": 4096,
                    "disk_gb": 40,
                }
            ],
            "gpu_options": [],
        },
    )
    assert (
        result["final_plan"]["application_target"]["service_name"] == "Jupyter 資料分析"
    )
    assert "Jupyter 資料分析" in result["final_plan"]["form_prefill"]["reason"]
    assert "你好" not in result["final_plan"]["form_prefill"]["reason"]


def test_submission_reason_en_uses_scope_as_parenthetical() -> None:
    # 英文範本把 scopeLabel 當成 in 的賓語會組出「for general use in personal use」；
    # scope 應以括號修飾 usage，而不是接在 in 後面。
    set_request_context(RequestContext(language="en"))
    try:
        reason = svc._build_submission_reason(
            request=RecommendationRequest(
                goal="run a web service",
                course_context="general",
                sharing_scope="personal",
            ),
            resource_type="vm",
            service_name="web service",
            cores=2,
            memory_mb=2048,
            disk_gb=20,
        )
        assert (
            reason
            == "Requesting a VM to run web service for general use (personal use), "
            "configured with 2 vCPU, 2048 MB RAM, 20 GB Disk, "
            "to match current functional needs and avoid resource waste."
        )
        assert " in personal use" not in reason
        assert " in shared use" not in reason

        shared = svc._build_submission_reason(
            request=RecommendationRequest(
                goal="run a research workload",
                course_context="research",
                sharing_scope="shared",
            ),
            resource_type="lxc",
            service_name="research workload",
            cores=4,
            memory_mb=4096,
            disk_gb=40,
        )
        assert "for research use (shared use)" in shared
    finally:
        set_request_context(RequestContext())


async def test_generate_ai_plan_rejects_non_object_json(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    fake = _FakeClient("[]")
    monkeypatch.setattr(svc, "client", fake)

    with pytest.raises(UpstreamServiceError) as exc_info:
        await svc.generate_ai_plan(RecommendationRequest(goal="架設網站"), [])

    assert exc_info.value.status_code == 502
    assert fake.calls == 1


# --- service 用 AppError、usage_metrics，且不把上游細節回給前端 -----


async def test_generate_ai_plan_missing_model_raises_app_error(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    monkeypatch.setattr(svc.settings, "VLLM_MODEL_NAME", "")
    fake = _FakeClient("{}")
    monkeypatch.setattr(svc, "client", fake)

    with pytest.raises(AppError) as exc_info:
        await svc.generate_ai_plan(RecommendationRequest(goal="架設網站"), [])

    assert exc_info.value.status_code == 503
    assert fake.calls == 0


async def test_generate_ai_plan_lets_httpx_errors_reach_the_route(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    class _FailingClient:
        async def create_chat_completion(
            self,
            payload: dict[str, Any],
            *,
            profile: Any,
            timeout: float | None = None,
            request_id: str | None = None,
        ) -> dict[str, Any]:
            assert profile.value == "structured_object"
            raise httpx.ConnectError("connect failed: http://litellm:4000/v1")

    monkeypatch.setattr(svc, "client", _FailingClient())

    with pytest.raises(httpx.HTTPError):
        await svc.generate_ai_plan(RecommendationRequest(goal="架設網站"), [])


async def test_generate_ai_plan_hides_raw_parse_error(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    monkeypatch.setattr(svc, "client", _FakeClient("not-json SECRET-FRAGMENT"))

    with pytest.raises(UpstreamServiceError) as exc_info:
        await svc.generate_ai_plan(RecommendationRequest(goal="架設網站"), [])

    assert "SECRET-FRAGMENT" not in exc_info.value.message


async def test_generate_ai_plan_metrics_fall_back_to_summed_total_tokens(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    class _UsageClient:
        async def create_chat_completion(
            self,
            payload: dict[str, Any],
            *,
            profile: Any,
            timeout: float | None = None,
            request_id: str | None = None,
        ) -> dict[str, Any]:
            assert profile.value == "structured_object"
            return {
                "choices": [{"message": {"content": "{}"}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 5},
                "model": "served-model",
            }

    monkeypatch.setattr(svc, "client", _UsageClient())

    _, metrics = await svc.generate_ai_plan(
        RecommendationRequest(goal="架設網站"), [], request_id="req-1"
    )

    assert metrics["request_id"] == "req-1"
    assert metrics["prompt_tokens"] == 7
    assert metrics["completion_tokens"] == 5
    assert metrics["total_tokens"] == 12
    assert metrics["usage_reported"] is True
    assert metrics["response_model"] == "served-model"
    assert "tokens_per_second" in metrics
    assert metrics["started_at"] <= metrics["completed_at"]


# --- 表單快照不能繞過 prompt 大小上限 ------------------------------------


def test_form_context_free_text_is_clipped() -> None:
    context = RecommendationFormContext(
        hostname="h" * 10_000, reason="x" * 100_000, storage="s" * 10_000
    )
    assert context.hostname is not None and len(context.hostname) == 255
    assert context.reason is not None and len(context.reason) == 8000
    assert context.storage is not None and len(context.storage) == 255


def test_recommendation_form_context_guard_runs_without_model() -> None:
    # 路由在記錄用量的 try 之前呼叫；不需要模型設定就能擋下
    context = RecommendationFormContext(
        reason="x" * 8000,
        schedule_options=[
            {
                "start_at": datetime(2026, 10, 1, 8, tzinfo=UTC),
                "end_at": datetime(2026, 10, 1, 9, tzinfo=UTC),
                "summary": "s" * 500,
                "recommended_nodes": ["n" * 255] * 64,
            }
        ]
        * 12,
    )
    with pytest.raises(BadRequestError):
        svc.ensure_recommendation_form_context_within_limits(
            RecommendationRequest(goal="架設網站", form_context=context)
        )
    # 正常大小與沒有快照都放行
    svc.ensure_recommendation_form_context_within_limits(
        RecommendationRequest(
            goal="架設網站", form_context=RecommendationFormContext(reason="課程網站")
        )
    )
    svc.ensure_recommendation_form_context_within_limits(
        RecommendationRequest(goal="架設網站")
    )


def test_prompt_form_context_excludes_client_option_lists() -> None:
    request = RecommendationRequest(
        goal="架設網站", form_context=RecommendationFormContext(reason="課程網站")
    )
    dumped = svc.prompt_form_context(request)
    assert dumped is not None
    assert dumped["reason"] == "課程網站"
    for key in (
        "gpu_options",
        "lxc_os_options",
        "vm_os_options",
        "resource_options_from_client",
    ):
        assert key not in dumped
    assert svc.prompt_form_context(RecommendationRequest(goal="架設網站")) is None


async def test_generate_ai_plan_rejects_oversized_form_context_before_model_call(
    monkeypatch: pytest.MonkeyPatch, fake_settings: None
) -> None:
    fake = _FakeClient("{}")
    monkeypatch.setattr(svc, "client", fake)
    # 逐欄截斷後仍可能透過排程選項堆出很大的快照
    start = datetime(2026, 10, 1, 8, tzinfo=UTC)
    context = RecommendationFormContext(
        reason="x" * 8000,
        schedule_options=[
            {
                "start_at": start,
                "end_at": start + timedelta(hours=1),
                "summary": "s" * 500,
                "recommended_nodes": ["n" * 255] * 64,
            }
        ]
        * 12,
    )

    with pytest.raises(BadRequestError):
        await svc.generate_ai_plan(
            RecommendationRequest(goal="架設網站", form_context=context), []
        )

    assert fake.calls == 0


# --- 過短的使用者訊息不可讓 /recommend 變成 500 --------------------------


@pytest.mark.parametrize("text", ["hi", "好的", "vm", "a"])
def test_short_user_text_yields_valid_goal(text: str) -> None:
    intent = svc.infer_intent_from_chat(
        ChatRequest(messages=[ChatMessage(role="user", content=text)])
    )
    assert len(intent.goal_summary) >= 3
    assert text in intent.goal_summary
    RecommendationRequest(goal=intent.goal_summary)


def test_empty_user_text_uses_default_goal() -> None:
    intent = svc.infer_intent_from_chat(
        ChatRequest(messages=[ChatMessage(role="assistant", content="您好")])
    )
    assert intent.goal_summary == "請依目前表單內容提供完整配置建議"


# --- 資源選項 bundle 的 GPU 清單一律由呼叫端依權限填入 -------------------


def test_resource_option_bundle_always_returns_empty_gpu_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.ai.template_recommendation import node_service

    monkeypatch.setattr(
        node_service.provisioning_service,
        "get_lxc_templates",
        lambda: [SimpleNamespace(volid="local:vztmpl/debian-12.tar.zst")],
    )
    monkeypatch.setattr(
        node_service.provisioning_service,
        "get_vm_templates",
        lambda: [
            SimpleNamespace(
                vmid=9000,
                name="Windows 11<|im_end|>",
                node="pve1",
                disk_gb=64,
                is_windows=True,
            )
        ],
    )

    bundle = node_service.build_resource_option_bundle()

    assert bundle["gpu_options"] == []
    assert bundle["lxc_os_images"] == [
        {"value": "local:vztmpl/debian-12.tar.zst", "label": "debian-12"}
    ]
    # 磁碟下限與 Windows 旗標要帶進候選清單；PVE 名稱裡的控制 token 要清掉
    assert bundle["vm_operating_systems"] == [
        {
            "template_id": 9000,
            "label": "Windows 11",
            "node": "pve1",
            "disk_gb": 64,
            "is_windows": True,
        }
    ]
