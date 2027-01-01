"""導覽 AI 推薦配置：依記憶產生合理配置、不虛構 GPU／機型、失敗時退回規則配置。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.ai.template_recommendation import options_service
from app.ai.template_recommendation import prompt as prompt_module
from app.ai.template_recommendation import recommendation_service as svc
from app.ai.template_recommendation.schemas import (
    ChatMessage,
    ChatRequest,
    IntakeFactsContext,
    RecommendationFormContext,
    RecommendationRequest,
)
from app.api.routes import ai_template_recommendation as route

_GPU = {
    "mapping_id": "gpu-a",
    "description": "NVIDIA L4",
    "model": "L4",
    "available_count": 1,
}
_RESOURCES: dict[str, Any] = {
    "lxc_os_images": [
        {"value": "local:vztmpl/debian-12.tar.zst", "label": "debian-12"}
    ],
    "vm_operating_systems": [
        {"template_id": 9001, "label": "Windows 11"},
        {"template_id": 9002, "label": "Ubuntu 24.04 Desktop"},
    ],
    "application_templates": [
        {
            "template_id": 300,
            "name": "WordPress",
            "description": "WordPress + MariaDB",
            "resource_type": "lxc",
            "cores": 2,
            "memory_mb": 2048,
            "disk_gb": 16,
        }
    ],
    "gpu_options": [_GPU],
}


def _chat(*texts: str, facts: IntakeFactsContext | None = None) -> ChatRequest:
    return ChatRequest(
        messages=[ChatMessage(role="user", content=text) for text in texts],
        intake_facts=facts,
    )


def _memory(goal: str, facts: list[str], latest: str) -> str:
    """與前端 withTaskMemory 相同的格式。"""
    return f"原始目標：{goal}\n" + "\n".join(facts) + f"\n本輪要求：{latest}"


# --- 需求判斷：配置模式的答案要真的被用上 ------------------------------------


def test_unsure_gpu_with_ai_training_purpose_requires_gpu() -> None:
    facts = IntakeFactsContext(purpose="AI 訓練", gpu="不確定，你幫我判斷")
    intent = svc.infer_intent_from_chat(_chat("我想做專題", facts=facts))
    assert intent.requires_gpu is True


def test_unsure_gpu_with_web_purpose_does_not_require_gpu() -> None:
    facts = IntakeFactsContext(purpose="架設網站", gpu="不確定，你幫我判斷")
    intent = svc.infer_intent_from_chat(_chat("我要架網站", facts=facts))
    assert intent.requires_gpu is False


def test_graphical_desktop_answer_sets_desktop_not_windows() -> None:
    facts = IntakeFactsContext(display="需要圖形桌面")
    intent = svc.infer_intent_from_chat(_chat("期末專題", facts=facts))
    assert intent.needs_desktop is True
    assert intent.needs_windows is False


def test_windows_answer_sets_windows_and_desktop() -> None:
    facts = IntakeFactsContext(display="需要 Windows")
    intent = svc.infer_intent_from_chat(_chat("上課要用", facts=facts))
    assert intent.needs_windows is True
    assert intent.needs_desktop is True


def test_later_gpu_refusal_in_memory_block_turns_gpu_off() -> None:
    # 原始目標提過 GPU，之後改口：只看第一次出現會永遠關不掉
    memory = _memory(
        "想用 GPU 跑模型", ["加速需求（使用者已提供）：不需要 GPU"], "直接產生配置"
    )
    intent = svc.infer_intent_from_chat(_chat("想用 GPU 跑模型", memory))
    assert intent.requires_gpu is False


def test_gpu_workload_hint_without_gpu_keyword() -> None:
    intent = svc.infer_intent_from_chat(_chat("我要跑 AI 訓練，顯示卡越大越好"))
    assert intent.requires_gpu is True


@pytest.mark.parametrize(
    "text",
    [
        "架網站，GPU 不需要",
        "不需要用到 GPU",
        "不要獨立顯卡",
        "GPU 不用",
        "不需要用到 GPU，改用 CPU 跑",
    ],
)
def test_gpu_negation_after_keyword_or_with_filler_turns_gpu_off(text: str) -> None:
    # 否定詞在關鍵字後面，或中間隔了「用到」「獨立」等字，都算否定
    intent = svc.infer_intent_from_chat(_chat(text))
    assert intent.requires_gpu is False


def test_database_negation_with_filler_turns_database_off() -> None:
    intent = svc.infer_intent_from_chat(_chat("架網站，不需要用到資料庫"))
    assert intent.needs_database is False


@pytest.mark.parametrize(
    "text",
    [
        "我要 GPU 不要 Windows",
        "需要 GPU 不需要桌面",
        "GPU 不用太好",
        "GPU 不需要太強",
        "我要一台 GPU node 跑推論",
        "GPU notebook",
    ],
)
def test_gpu_want_not_negated_by_following_other_requirement(text: str) -> None:
    # 否定詞後面還接別的受詞或形容（不要 Windows、不用太好）時，
    # 否定的是那個受詞，不是前面的 GPU；以 no 開頭的字也不是否定
    intent = svc.infer_intent_from_chat(_chat(text))
    assert intent.requires_gpu is True


def test_windows_want_not_negated_by_following_gpu_refusal() -> None:
    intent = svc.infer_intent_from_chat(_chat("要 Windows 不要 GPU"))
    assert intent.needs_windows is True
    assert intent.requires_gpu is False


@pytest.mark.parametrize(
    "text",
    [
        "需要資料庫 不需要外網",
        "架網站 MySQL 不要對外開放",
        "PostgreSQL notes app",
        "SQL Northwind 練習",
    ],
)
def test_database_want_not_negated_by_following_other_requirement(text: str) -> None:
    intent = svc.infer_intent_from_chat(_chat(text))
    assert intent.needs_database is True


@pytest.mark.parametrize(
    "text",
    [
        "不需要任何 GPU",
        "不要有 GPU",
        "不需要 NVIDIA GPU",
        "GPU not needed",
        "GPU no need",
        "GPU not required",
    ],
)
def test_gpu_negation_with_filler_or_english_phrase_turns_gpu_off(text: str) -> None:
    intent = svc.infer_intent_from_chat(_chat(text))
    assert intent.requires_gpu is False


@pytest.mark.parametrize(
    "text",
    [
        "不需要GPU加速卡",
        "GPU 就不用了",
        "沒有要用 GPU",
        "用不到 GPU",
        "不會用到 GPU",
        "I don't need a GPU",
        "without a GPU",
    ],
)
def test_gpu_negation_with_common_phrasings_turns_gpu_off(text: str) -> None:
    # 否定詞隔了其他關鍵字（加速卡）、連接詞（就）或英語冠詞（a）時仍算否定
    intent = svc.infer_intent_from_chat(_chat(text))
    assert intent.requires_gpu is False


def test_database_negation_with_verb_filler_turns_database_off() -> None:
    intent = svc.infer_intent_from_chat(_chat("不需要架資料庫"))
    assert intent.needs_database is False


def test_public_web_negation_with_verb_filler_turns_public_web_off() -> None:
    intent = svc.infer_intent_from_chat(_chat("不需要連外網"))
    assert intent.needs_public_web is False


def test_negation_before_both_gpu_and_windows_turns_both_off() -> None:
    # 前文的 gpu 關鍵字不能擋住 Windows 的否定判斷
    intent = svc.infer_intent_from_chat(_chat("不需要 GPU 或 Windows"))
    assert intent.requires_gpu is False
    assert intent.needs_windows is False


def test_wanting_both_gpu_and_windows_stays_on() -> None:
    intent = svc.infer_intent_from_chat(_chat("要 GPU 和 Windows"))
    assert intent.requires_gpu is True
    assert intent.needs_windows is True


@pytest.mark.parametrize(
    ("text", "flag"),
    [
        ("我不會架資料庫", "needs_database"),
        ("我不會用資料庫，需要一台幫我裝好的", "needs_database"),
        ("我不會資料庫", "needs_database"),
        ("我不會用 GPU 跑模型，想學", "requires_gpu"),
        ("不用 GPU 用 Windows", "needs_windows"),
        ("不需要 GPU 用 Windows 就好", "needs_windows"),
        ("不用 GPU Windows 就好", "needs_windows"),
        ("不要GPU 架資料庫就好", "needs_database"),
        ("不需要 GPU 連外網", "needs_public_web"),
        ("不要 Windows 有 GPU 就好", "requires_gpu"),
    ],
)
def test_separate_requirements_keep_their_own_negation(text: str, flag: str) -> None:
    # 「不會」是「不懂怎麼做」不是不需要；空白或動詞隔開的後一個需求，
    # 不可被前一個需求的否定帶走
    intent = svc.infer_intent_from_chat(_chat(text))
    assert getattr(intent, flag) is True


def test_not_using_a_gpu_still_turns_gpu_off() -> None:
    # 明確表示不需要的「不會用到／不會需要」仍算否定
    assert svc.infer_intent_from_chat(_chat("不會用到 GPU")).requires_gpu is False
    assert svc.infer_intent_from_chat(_chat("我不會需要 GPU")).requires_gpu is False


@pytest.mark.parametrize(
    ("text", "flag"),
    [
        ("不需要 GPU 加速卡", "requires_gpu"),
        ("不需要 gpu 顯示卡", "requires_gpu"),
        ("不用 MySQL 資料庫", "needs_database"),
        ("不需要 SQL database", "needs_database"),
        ("不用架 MySQL database", "needs_database"),
        ("不會有 GPU 需求", "requires_gpu"),
        ("不會使用到 GPU", "requires_gpu"),
    ],
)
def test_same_group_keywords_separated_by_space_still_negate(text: str, flag: str) -> None:
    # 同一組關鍵字之間只有空白（「GPU 加速卡」「MySQL 資料庫」）時，
    # 否定仍算在這組需求上；「不會有」「不會使用到」也是明確的不需要
    intent = svc.infer_intent_from_chat(_chat(text))
    assert getattr(intent, flag) is False


def test_prefix_negation_requires_whole_ascii_word() -> None:
    assert svc._prefix_is_negated("no") is True
    assert svc._prefix_is_negated("without") is True
    assert svc._prefix_is_negated("不要") is True
    # 結尾只是恰好是 no／without 的其他字，不算否定
    assert svc._prefix_is_negated("notebookno") is False
    assert svc._prefix_is_negated("xwithout") is False


def test_form_gpu_kept_when_goal_wants_gpu_but_not_windows() -> None:
    # goal 的 GPU 後面接「不要 Windows」不是否定 GPU：表單已選的卡
    # 不可被當成明確拒絕而清掉
    request = RecommendationRequest(
        goal="我要 GPU 不要 Windows",
        requires_gpu=False,
        form_context=RecommendationFormContext(
            resource_type="vm",
            vm_template_id=9002,
            selected_gpu_mapping_id="gpu-a",
        ),
    )
    result = svc.normalize_ai_result(
        {}, request, [], resource_options=_RESOURCES
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "vm"
    assert prefill["gpu_mapping_id"] == "gpu-a"


def test_unsure_display_keeps_windows_from_chat() -> None:
    facts = IntakeFactsContext(purpose="Excel VBA", display="不確定，你幫我判斷")
    intent = svc.infer_intent_from_chat(
        _chat("我要一台機器跑 Windows 的 Excel VBA，不用問了直接產生", facts=facts)
    )
    assert intent.needs_windows is True
    assert intent.needs_desktop is True


def test_unsure_display_uses_purpose_for_windows() -> None:
    facts = IntakeFactsContext(
        purpose="跑 Windows 的 Excel VBA", display="不確定，你幫我判斷"
    )
    intent = svc.infer_intent_from_chat(
        _chat("我要一台機器，不用問了直接產生", facts=facts)
    )
    assert intent.needs_windows is True
    assert intent.needs_desktop is True


def test_unsure_display_uses_purpose_for_desktop_without_windows() -> None:
    facts = IntakeFactsContext(purpose="需要圖形桌面", display="不確定，你幫我判斷")
    intent = svc.infer_intent_from_chat(_chat("我要一台機器", facts=facts))
    assert intent.needs_desktop is True
    assert intent.needs_windows is False


def test_unsure_display_without_signals_stays_off() -> None:
    facts = IntakeFactsContext(purpose="架網站", display="不確定，你幫我判斷")
    intent = svc.infer_intent_from_chat(_chat("我要一台機器", facts=facts))
    assert intent.needs_windows is False
    assert intent.needs_desktop is False


_FRONTEND_SUMMARY = (
    "請依這些需求規劃配置：\n"
    "用途（使用者已提供）：架網站\n"
    "加速需求（使用者已提供）：不需要 GPU\n"
    "作業環境（建議預設，可調整）：不確定，你幫我判斷"
)


def test_unsure_display_respects_prior_windows_refusal() -> None:
    # 前一則說不要 Windows，前端最後補的摘要訊息看不到那句否定，
    # display 不確定時不可把 needs_windows 保留成 True
    facts = IntakeFactsContext(
        purpose="架網站", gpu="不需要 GPU", display="不確定，你幫我判斷"
    )
    intent = svc.infer_intent_from_chat(
        _chat("架網站，不要 Windows，不用問了直接產生", _FRONTEND_SUMMARY, facts=facts)
    )
    assert intent.needs_windows is False
    assert intent.needs_desktop is False


def test_unsure_display_respects_prior_desktop_refusal() -> None:
    facts = IntakeFactsContext(
        purpose="架網站", gpu="不需要 GPU", display="不確定，你幫我判斷"
    )
    intent = svc.infer_intent_from_chat(
        _chat("架網站，不需要桌面環境，直接產生", _FRONTEND_SUMMARY, facts=facts)
    )
    assert intent.needs_desktop is False


def test_unsure_display_keeps_windows_when_user_changes_back() -> None:
    # 先說不要、後來改口要：以最後一次提到 Windows 為準
    facts = IntakeFactsContext(purpose="架網站", display="不確定，你幫我判斷")
    intent = svc.infer_intent_from_chat(
        _chat("架網站，不要 Windows", "改主意了，要 Windows", facts=facts)
    )
    assert intent.needs_windows is True


def test_unsure_display_drops_windows_when_user_changes_back() -> None:
    # 先說要、後來改口不要：以最後一次提到 Windows 為準
    facts = IntakeFactsContext(purpose="架網站", display="不確定，你幫我判斷")
    intent = svc.infer_intent_from_chat(
        _chat("我要 Windows", "不要 Windows", facts=facts)
    )
    assert intent.needs_windows is False


# --- 角色只看實際登入者，學生提到老師不算老師 -----------------------------------


def test_student_mentioning_teacher_is_not_treated_as_teacher() -> None:
    from app.models.user import UserRole

    intent = svc.infer_intent_from_chat(
        _chat("老師要我們做期末專題，要架一個網站"), actor_role=UserRole.student
    )
    assert intent.role == "student"
    assert intent.course_context == "coursework"


def test_teacher_with_teaching_words_gets_teaching_context() -> None:
    from app.models.user import UserRole

    intent = svc.infer_intent_from_chat(
        _chat("老師要我們做期末專題，要架一個網站"), actor_role=UserRole.teacher
    )
    assert intent.role == "teacher"
    assert intent.course_context == "teaching"


def test_admin_is_not_treated_as_teacher() -> None:
    from app.models.user import UserRole

    intent = svc.infer_intent_from_chat(
        _chat("教學用的網站"), actor_role=UserRole.admin
    )
    assert intent.role == "student"
    assert intent.course_context == "coursework"


def test_intake_gpu_refusal_sets_gpu_declined_without_chat_mention() -> None:
    # 對話文字完全沒提 GPU 的否定，GPU 題的結構化答案仍要記下明確拒絕
    facts = IntakeFactsContext(purpose="架設網站", gpu="不需要 GPU")
    intent = svc.infer_intent_from_chat(_chat("我要架網站", facts=facts))
    assert intent.requires_gpu is False
    assert intent.gpu_declined is True


def test_intake_unsure_gpu_is_not_a_decline() -> None:
    facts = IntakeFactsContext(purpose="架設網站", gpu="不確定，你幫我判斷")
    intent = svc.infer_intent_from_chat(_chat("我要架網站", facts=facts))
    assert intent.gpu_declined is False


# --- 服務名稱取不到時用用途摘要，不用整段對話 -----------------------------------


def test_service_name_falls_back_to_purpose_before_goal() -> None:
    request = RecommendationRequest(
        goal="你好\n我想申請機器\n架網站\n不用\n30 天",
        purpose="架設網站",
    )
    result = svc.normalize_ai_result(
        {}, request, [], resource_options=_RESOURCES, fallback=True
    )
    assert (
        result["final_plan"]["application_target"]["service_name"] == "架設網站"
    )
    assert "架設網站" in result["final_plan"]["form_prefill"]["reason"]


def test_service_name_prefers_template_name_over_purpose() -> None:
    request = RecommendationRequest(goal="我想架 WordPress", purpose="架設網站")
    result = svc.normalize_ai_result(
        {"form_prefill": {"resource_type": "lxc", "lxc_template_id": 300}},
        request,
        [],
        resource_options=_RESOURCES,
        fallback=True,
    )
    assert result["final_plan"]["application_target"]["service_name"] == "WordPress"


# --- 配置說明不可出現清單外的 GPU 或機型 ---------------------------------------


def test_summary_is_server_rendered_and_ignores_model_hardware_claims() -> None:
    result = svc.normalize_ai_result(
        {
            "summary": "建議使用 RTX 4090 與 Dell R760 伺服器",
            "application_target": {
                "service_name": "網站",
                "environment_reason": "因為 RTX 4090 最快",
            },
            "form_prefill": {"resource_type": "lxc", "cores": 2},
        },
        RecommendationRequest(goal="架設網站"),
        [],
        resource_options=_RESOURCES,
    )
    plan = result["final_plan"]
    for text in (
        result["summary"],
        plan["summary"],
        plan["application_target"]["environment_reason"],
    ):
        assert "RTX" not in text
        assert "Dell" not in text
    assert "debian-12" in result["summary"]
    assert result["fallback"] is False


def test_model_gpu_choice_is_ignored_when_gpu_not_required() -> None:
    result = svc.normalize_ai_result(
        {"form_prefill": {"resource_type": "vm", "gpu_mapping_id": "gpu-a"}},
        RecommendationRequest(goal="架設網站"),
        [],
        resource_options=_RESOURCES,
    )
    assert result["final_plan"]["form_prefill"]["gpu_mapping_id"] == ""
    assert "L4" not in result["summary"]


def test_required_gpu_with_available_card_forces_vm_and_names_real_gpu() -> None:
    result = svc.normalize_ai_result(
        {"form_prefill": {"resource_type": "lxc"}},
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        [],
        resource_options=_RESOURCES,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "vm"
    assert prefill["gpu_mapping_id"] == "gpu-a"
    assert "NVIDIA L4" in result["summary"]
    # 沒指定 VM 來源時不要盲選第一個（Windows）
    assert prefill["vm_os_choice"] == "Ubuntu 24.04 Desktop"


def test_required_gpu_without_available_card_says_so() -> None:
    resources = {**_RESOURCES, "gpu_options": [{**_GPU, "available_count": 0}]}
    result = svc.normalize_ai_result(
        {},
        RecommendationRequest(goal="訓練 YOLO 模型", requires_gpu=True),
        [],
        resource_options=resources,
    )
    assert result["final_plan"]["form_prefill"]["gpu_mapping_id"] == ""
    assert svc.t("recommendation.summary.gpuUnavailable") in result["summary"]


# --- 規則配置 ------------------------------------------------------------------


def test_rule_based_plan_picks_matching_application_template() -> None:
    request = RecommendationRequest(goal="我要架 WordPress 部落格")
    result = svc.normalize_ai_result(
        svc.rule_based_ai_result(request, resource_options=_RESOURCES),
        request,
        [],
        resource_options=_RESOURCES,
        fallback=True,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "lxc"
    assert prefill["lxc_template_id"] == 300
    assert prefill["disk_gb"] >= 16
    assert "WordPress" in result["summary"]
    assert svc.t("recommendation.summary.fallback") in result["summary"]


def test_rule_based_plan_for_windows_uses_windows_vm() -> None:
    request = RecommendationRequest(goal="上課要用 Office", needs_windows=True)
    result = svc.normalize_ai_result(
        svc.rule_based_ai_result(request, resource_options=_RESOURCES),
        request,
        [],
        resource_options=_RESOURCES,
        fallback=True,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "vm"
    assert prefill["vm_template_id"] == 9001
    assert prefill["memory_mb"] >= 4096


def test_fallback_gpu_plan_does_not_keep_form_default_spec() -> None:
    request = RecommendationRequest(
        goal="訓練 YOLO 模型",
        requires_gpu=True,
        form_context=RecommendationFormContext(cores=2, memory_mb=2048, disk_gb=20),
    )
    result = svc.normalize_ai_result(
        svc.rule_based_ai_result(request, resource_options=_RESOURCES),
        request,
        [],
        resource_options=_RESOURCES,
        fallback=True,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["cores"] >= 4
    assert prefill["memory_mb"] >= 8192
    assert prefill["disk_gb"] >= 50


def test_fallback_windows_plan_does_not_keep_form_default_spec() -> None:
    request = RecommendationRequest(
        goal="上課要用 Office",
        needs_windows=True,
        form_context=RecommendationFormContext(cores=2, memory_mb=2048, disk_gb=20),
    )
    result = svc.normalize_ai_result(
        svc.rule_based_ai_result(request, resource_options=_RESOURCES),
        request,
        [],
        resource_options=_RESOURCES,
        fallback=True,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["memory_mb"] >= 4096
    assert prefill["disk_gb"] >= 64


def test_forced_vm_from_lxc_template_does_not_keep_container_spec() -> None:
    resources: dict[str, Any] = {
        "lxc_os_images": [
            {"value": "local:vztmpl/debian-12.tar.zst", "label": "debian-12"}
        ],
        "vm_operating_systems": [
            {"template_id": 9003, "label": "Ubuntu-24.04-GPU"},
        ],
        "application_templates": [
            {
                "template_id": 300,
                "name": "Jupyter",
                "description": "JupyterLab",
                "resource_type": "lxc",
                "cores": 1,
                "memory_mb": 1024,
                "disk_gb": 8,
            }
        ],
        "gpu_options": [_GPU],
    }
    request = RecommendationRequest(goal="我想用 Jupyter 訓練模型", requires_gpu=True)
    result = svc.normalize_ai_result(
        svc.rule_based_ai_result(request, resource_options=resources),
        request,
        [],
        resource_options=resources,
        fallback=False,
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "vm"
    assert prefill["lxc_template_id"] == 0
    assert prefill["cores"] >= 4
    assert prefill["memory_mb"] >= 8192
    assert prefill["disk_gb"] >= 50


# --- 路由：模型失敗時回規則配置，不是錯誤 --------------------------------------


class _SettingsWithModel:
    def __init__(self, inner: Any) -> None:
        self._inner = inner

    VLLM_MODEL_NAME = "test-model"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("timed out"),
        svc.UpstreamServiceError("bad json"),
    ],
)
async def test_recommend_returns_rule_based_plan_when_planner_fails(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    monkeypatch.setattr(
        options_service, "resolve_recommend_gpu_options", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        options_service, "resolve_resource_options", lambda *_a, **_k: _RESOURCES
    )

    async def live_nodes() -> list[Any]:
        return []

    async def failing_plan(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    records: list[dict[str, Any]] = []

    async def record(**kwargs: Any) -> None:
        records.append(kwargs)

    monkeypatch.setattr(options_service, "get_live_device_nodes_safely", live_nodes)
    monkeypatch.setattr(route, "generate_ai_plan", failing_plan)
    monkeypatch.setattr(route, "_record_template_call", record)

    request = _chat(
        "我想架 WordPress",
        facts=IntakeFactsContext(purpose="架設網站", gpu="不需要 GPU"),
    )
    result = await route.recommend(
        request=request, current_user=SimpleNamespace(id="u1"), session=object()
    )

    assert result["fallback"] is True
    assert result["final_plan"]["form_prefill"]["lxc_template_id"] == 300
    assert [item["status"] for item in records] == ["error"]


async def test_recommend_still_raises_client_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    monkeypatch.setattr(
        options_service, "resolve_recommend_gpu_options", lambda *_a, **_k: []
    )
    monkeypatch.setattr(
        options_service, "resolve_resource_options", lambda *_a, **_k: _RESOURCES
    )

    async def bad_request(*_args: Any, **_kwargs: Any) -> Any:
        raise svc.AppError("too long", 400)

    async def record(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(route, "generate_ai_plan", bad_request)
    monkeypatch.setattr(route, "_record_template_call", record)
    with pytest.raises(svc.AppError):
        await route.recommend(
            request=_chat("我要架網站"),
            current_user=SimpleNamespace(id="u1"),
            session=object(),
        )


# --- 英數關鍵字整字比對 ----------------------------------------------------------


def test_wordpress_is_not_mistaken_for_remote_desktop() -> None:
    intent = svc.infer_intent_from_chat(_chat("我想架 WordPress 網站"))
    assert intent.needs_windows is False
    assert intent.needs_desktop is False


def test_assistant_plan_facts_for_wordpress_do_not_ask_for_a_desktop() -> None:
    """助手整理出的需求原樣交給推薦規劃：用途裡的 WordPress 不能被讀成要遠端桌面。"""
    from app.ai.assistant.machine_plan import resolve_plan

    plan = resolve_plan(
        {
            "purpose": "我要架 WordPress 網站",
            "gpu": "no",
            "display": "cli",
            "duration_days": 30,
            "assumed": ["gpu", "display"],
        },
        lang="zh-TW",
    )
    assert plan.status == "ready"
    assert plan.facts.display == "Linux 指令列就好"
    assert plan.facts.inferred == ["gpu", "display"]

    facts = IntakeFactsContext.model_validate(plan.facts.model_dump())
    intent = svc.infer_intent_from_chat(_chat("我要架 WordPress 網站", facts=facts))
    assert intent.needs_desktop is False
    assert intent.needs_windows is False
    assert intent.requires_gpu is False
    assert svc.parse_duration_days(plan.facts.duration) == 30


def test_keyword_spans_match_whole_ascii_words_only() -> None:
    from app.ai.utils import keyword_spans

    assert keyword_spans("WordPress", "rdp") == []
    assert keyword_spans("用 RDP 連線", "rdp") == [(2, 5)]
    assert keyword_spans("mongodb", "db") == []
    assert keyword_spans("跑yolo模型", "yolo") == [(1, 5)]
    assert keyword_spans("要用顯卡也要顯卡", "顯卡") == [(2, 4), (6, 8)]


async def test_recommend_still_plans_when_pve_option_lookup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    monkeypatch.setattr(
        options_service, "resolve_recommend_gpu_options", lambda *_a, **_k: []
    )

    def pve_down(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise svc.AppError("Proxmox unreachable", 502)

    async def live_nodes() -> list[Any]:
        return []

    async def failing_plan(*_args: Any, **_kwargs: Any) -> Any:
        raise httpx.ConnectError("vLLM down")

    async def record(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(options_service, "resolve_resource_options", pve_down)
    monkeypatch.setattr(options_service, "get_live_device_nodes_safely", live_nodes)
    monkeypatch.setattr(route, "generate_ai_plan", failing_plan)
    monkeypatch.setattr(route, "_record_template_call", record)

    result = await route.recommend(
        request=_chat("我要架網站"),
        current_user=SimpleNamespace(id="u1"),
        session=object(),
    )

    prefill = result["final_plan"]["form_prefill"]
    assert result["fallback"] is True
    assert prefill["resource_type"] == "lxc"
    assert prefill["cores"] >= 1
    assert svc.t("recommendation.summary.sourceMissing") in result["summary"]


@pytest.mark.parametrize(
    "text", ["我要 GUI 跑 Linux 開發", "需要遠端桌面", "用 RDP 連進去"]
)
def test_desktop_words_do_not_imply_windows(text: str) -> None:
    intent = svc.infer_intent_from_chat(_chat(text))
    assert intent.needs_desktop is True
    assert intent.needs_windows is False


def test_linux_desktop_request_gets_linux_vm_image() -> None:
    request = RecommendationRequest(goal="我要 GUI 跑 Linux 開發", needs_desktop=True)
    result = svc.normalize_ai_result(
        {}, request, [], resource_options=_RESOURCES, fallback=True
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "vm"
    assert prefill["vm_os_choice"] == "Ubuntu 24.04 Desktop"


_WIN11_RESOURCES: dict[str, Any] = {
    "lxc_os_images": [
        {"value": "local:vztmpl/debian-12.tar.zst", "label": "debian-12"}
    ],
    "vm_operating_systems": [
        {"template_id": 9101, "label": "win11-base"},
        {"template_id": 9102, "label": "ubuntu-24-desktop"},
    ],
    "application_templates": [],
    "gpu_options": [],
}


def test_win11_label_is_not_picked_for_linux_desktop() -> None:
    request = RecommendationRequest(goal="我要 GUI 跑 Linux 開發", needs_desktop=True)
    result = svc.normalize_ai_result(
        {}, request, [], resource_options=_WIN11_RESOURCES, fallback=True
    )
    assert result["final_plan"]["form_prefill"]["vm_os_choice"] == "ubuntu-24-desktop"


def test_win11_label_is_picked_for_windows() -> None:
    request = RecommendationRequest(goal="上課要用 Office", needs_windows=True)
    result = svc.normalize_ai_result(
        {}, request, [], resource_options=_WIN11_RESOURCES, fallback=True
    )
    assert result["final_plan"]["form_prefill"]["vm_os_choice"] == "win11-base"


def test_is_windows_flag_takes_precedence_over_label() -> None:
    resources: dict[str, Any] = {
        **_WIN11_RESOURCES,
        "vm_operating_systems": [
            {"template_id": 9201, "label": "base-01", "is_windows": True},
            {"template_id": 9202, "label": "ubuntu-24", "is_windows": False},
        ],
    }
    windows = svc.normalize_ai_result(
        {},
        RecommendationRequest(goal="上課要用 Office", needs_windows=True),
        [],
        resource_options=resources,
        fallback=True,
    )
    assert windows["final_plan"]["form_prefill"]["vm_os_choice"] == "base-01"
    linux = svc.normalize_ai_result(
        {},
        RecommendationRequest(goal="我要 GUI 跑 Linux 開發", needs_desktop=True),
        [],
        resource_options=resources,
        fallback=True,
    )
    assert linux["final_plan"]["form_prefill"]["vm_os_choice"] == "ubuntu-24"


def test_windows_label_still_counts_when_is_windows_flag_is_false() -> None:
    # ostype 查不到時上游回 False（不是真的不是 Windows）：名稱明確寫著
    # Windows 的來源仍要當 Windows，不能因為旗標是 False 就挑成 Linux
    resources: dict[str, Any] = {
        **_WIN11_RESOURCES,
        "vm_operating_systems": [
            {"template_id": 9401, "label": "Windows 11", "is_windows": False},
            {"template_id": 9402, "label": "Ubuntu 24.04", "is_windows": False},
        ],
    }
    windows = svc.normalize_ai_result(
        {},
        RecommendationRequest(goal="上課要用 Office", needs_windows=True),
        [],
        resource_options=resources,
        fallback=True,
    )
    assert windows["final_plan"]["form_prefill"]["vm_os_choice"] == "Windows 11"
    desktop = svc.normalize_ai_result(
        {},
        RecommendationRequest(goal="我要 GUI 跑 Linux 開發", needs_desktop=True),
        [],
        resource_options=resources,
        fallback=True,
    )
    assert desktop["final_plan"]["form_prefill"]["vm_os_choice"] == "Ubuntu 24.04"


_EXCEL_APP_RESOURCES: dict[str, Any] = {
    "lxc_os_images": [
        {"value": "local:vztmpl/debian-12.tar.zst", "label": "debian-12"}
    ],
    "vm_operating_systems": [],
    "application_templates": [
        {
            "template_id": 9302,
            "name": "Excel VBA 教室",
            "description": "Windows Excel VBA 課程環境",
            "resource_type": "vm",
            "node": "pve1",
            "cores": 2,
            "memory_mb": 4096,
            "disk_gb": 64,
            "is_windows": True,
            "requires_gpu": False,
        },
        {
            "template_id": 9303,
            "name": "Ubuntu 桌面",
            "description": "Linux 圖形桌面",
            "resource_type": "vm",
            "node": "pve1",
            "cores": 2,
            "memory_mb": 4096,
            "disk_gb": 32,
            "is_windows": False,
            "requires_gpu": False,
        },
    ],
    "gpu_options": [],
}


def test_windows_application_template_not_picked_for_desktop_only() -> None:
    # 名稱不含 windows 的應用範本靠 is_windows 分辨：只要圖形桌面、
    # 不需要 Windows 時不可挑到它
    request = RecommendationRequest(goal="需要圖形桌面跑程式", needs_desktop=True)
    result = svc.normalize_ai_result(
        {}, request, [], resource_options=_EXCEL_APP_RESOURCES, fallback=True
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["vm_template_id"] == 9303
    assert prefill["vm_os_choice"] == "Ubuntu 桌面"


def test_windows_application_template_picked_when_windows_needed() -> None:
    request = RecommendationRequest(goal="上課要用 Excel VBA", needs_windows=True)
    result = svc.normalize_ai_result(
        {}, request, [], resource_options=_EXCEL_APP_RESOURCES, fallback=True
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["vm_template_id"] == 9302
    assert prefill["vm_os_choice"] == "Excel VBA 教室"


def test_chat_endpoint_is_removed() -> None:
    paths = {getattr(r, "path", "") for r in route.router.routes}
    assert "/ai/template-recommendation/chat" not in paths
    assert "/ai/template-recommendation/recommend" in paths
    assert not hasattr(route, "chat")


def test_removed_chat_helpers_are_not_exported() -> None:
    # 舊聊天端點已移除，只供它使用的提示函式、回應型別與 GPU 清單入口
    # 不應再留在模組裡誤導維護者以為還有對話路徑。
    from app.ai.template_recommendation import schemas as schemas_module

    for name in (
        "chat_inventory",
        "build_chat_runtime_context",
        "build_intake_focus_block",
        "build_chat_system_prompt",
    ):
        assert not hasattr(prompt_module, name), name
    assert not hasattr(schemas_module, "ChatResponse")
    assert not hasattr(options_service, "resolve_chat_gpu_options")
    assert hasattr(prompt_module, "build_fast_ai_plan_prompt")


def test_upstream_error_converts_truncated_or_empty_model_responses() -> None:
    from fastapi import HTTPException

    from app.infrastructure.ai import VLLMRequestProfile
    from app.infrastructure.ai.vllm_client import (
        VLLMEmptyContentError,
        VLLMProfileError,
    )

    for exc in (
        VLLMProfileError("finish_reason=length"),
        VLLMEmptyContentError(VLLMRequestProfile.CONFIGURED_TEXT, {}),
    ):
        with pytest.raises(HTTPException) as exc_info:
            route._raise_if_upstream_error(exc)
        assert exc_info.value.status_code == 502
        assert exc_info.value.detail == route.t("aiTemplateRecommendation.upstreamError")


def test_upstream_error_leaves_other_value_errors_alone() -> None:
    # 非上游例外不轉換：函式回傳後由呼叫端原樣 raise（測試的是不轉成 502）
    assert route._raise_if_upstream_error(ValueError("program bug")) is None


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (svc.AppError("Proxmox unreachable", 502), True),
        (httpx.ConnectError("vLLM down"), True),
        (svc.AppError("bad request", 400), False),
        (KeyError("template_id"), False),
        (AttributeError("no such attribute"), False),
    ],
)
def test_resource_options_lookup_failure_only_covers_infrastructure_errors(
    exc: Exception, expected: bool
) -> None:
    assert route._is_resource_options_lookup_failure(exc) is expected


async def test_recommend_marks_degraded_resource_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    monkeypatch.setattr(
        options_service, "resolve_recommend_gpu_options", lambda *_a, **_k: []
    )

    def pve_down(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise svc.AppError("Proxmox unreachable", 502)

    async def live_nodes() -> list[Any]:
        return []

    async def failing_plan(*_args: Any, **_kwargs: Any) -> Any:
        raise httpx.ConnectError("vLLM down")

    async def record(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(options_service, "resolve_resource_options", pve_down)
    monkeypatch.setattr(options_service, "get_live_device_nodes_safely", live_nodes)
    monkeypatch.setattr(route, "generate_ai_plan", failing_plan)
    monkeypatch.setattr(route, "_record_template_call", record)

    result = await route.recommend(
        request=_chat("我要架網站"),
        current_user=SimpleNamespace(id="u1"),
        session=object(),
    )

    assert result["resource_options"]["resource_options_unavailable"] is True
    assert result["resource_options"]["lxc_os_images"] == []


async def test_recommend_propagates_programming_errors_from_option_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    monkeypatch.setattr(
        options_service, "resolve_recommend_gpu_options", lambda *_a, **_k: []
    )

    def broken(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise KeyError("template_id")

    monkeypatch.setattr(options_service, "resolve_resource_options", broken)

    with pytest.raises(KeyError):
        await route.recommend(
            request=_chat("我要架網站"),
            current_user=SimpleNamespace(id="u1"),
            session=object(),
        )


# --- GPU 清單查詢失敗：維持 VM／GPU 版來源，說明改成暫時查不到 ------------


def test_gpu_lookup_failed_keeps_vm_and_reports_unknown_not_unavailable() -> None:
    # GPU 清單查不到（gpu_lookup_failed）不等於沒有 GPU：模型說 LXC
    # 也要維持 VM，摘要與 gpu_reason 要說暫時查不到，不能說沒有可用 GPU
    result = svc.normalize_ai_result(
        {"form_prefill": {"resource_type": "lxc", "cores": 2, "memory_mb": 2048}},
        RecommendationRequest(goal="需要 GPU 訓練模型", requires_gpu=True),
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [{"template_id": 9001, "label": "Ubuntu 24.04"}],
            "application_templates": [],
            "gpu_options": [],
            "gpu_lookup_failed": True,
        },
    )
    prefill = result["final_plan"]["form_prefill"]
    assert prefill["resource_type"] == "vm"
    assert svc.t("recommendation.summary.gpuLookupFailed") in result["summary"]
    assert svc.t("recommendation.summary.gpuUnavailable") not in result["summary"]
    assert (
        result["final_plan"]["gpu_recommendation"]["reason"]
        == svc.t("recommendation.gpuReasonLookupFailed")
    )


def test_gpu_lookup_failed_still_prefers_gpu_capable_source() -> None:
    # 查詢失敗時來源也要維持 GPU 版，否則表單上選不到 GPU 欄位
    result = svc.normalize_ai_result(
        {},
        RecommendationRequest(goal="需要 GPU 訓練模型", requires_gpu=True),
        [],
        resource_options={
            "lxc_os_images": [],
            "vm_operating_systems": [
                {"template_id": 9001, "label": "Ubuntu 24.04"},
                {"template_id": 9002, "label": "Ubuntu 24.04-GPU"},
            ],
            "application_templates": [],
            "gpu_options": [],
            "gpu_lookup_failed": True,
        },
        fallback=True,
    )
    assert result["final_plan"]["form_prefill"]["vm_template_id"] == 9002


def test_fast_plan_prompt_forbids_disk_below_base_image_disk_gb() -> None:
    text = prompt_module.build_fast_ai_plan_prompt(
        user_context={},
        resource_options={
            "vm_operating_systems": [
                {"template_id": 9001, "label": "Windows 11", "disk_gb": 64}
            ]
        },
        plan_schema={},
        conversation_history=[],
    )
    assert "vm_operating_systems" in text
    assert "never propose a disk smaller than the selected entry's `disk_gb`" in text


def test_fast_plan_prompt_excludes_node_connections() -> None:
    # node_connections 只給 normalize 做連線比對，不該進提示詞
    text = prompt_module.build_fast_ai_plan_prompt(
        user_context={},
        resource_options={
            "vm_operating_systems": [
                {"template_id": 9001, "label": "Windows 11", "node": "pve-a1"}
            ],
            "node_connections": {"pve-a1": 1, "pve-a2": 1},
        },
        plan_schema={},
        conversation_history=[],
    )
    assert "node_connections" not in text


async def test_recommend_marks_gpu_lookup_failed_when_gpu_query_returns_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # GPU 查詢回 None（查不到）且資源清單也失敗時，降級清單也要帶旗標，
    # 讓 normalize 維持 VM 並說暫時查不到
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    monkeypatch.setattr(
        options_service, "resolve_recommend_gpu_options", lambda *_a, **_k: None
    )

    def pve_down(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise svc.AppError("Proxmox unreachable", 502)

    async def live_nodes() -> list[Any]:
        return []

    async def failing_plan(*_args: Any, **_kwargs: Any) -> Any:
        raise httpx.ConnectError("vLLM down")

    async def record(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(options_service, "resolve_resource_options", pve_down)
    monkeypatch.setattr(options_service, "get_live_device_nodes_safely", live_nodes)
    monkeypatch.setattr(route, "generate_ai_plan", failing_plan)
    monkeypatch.setattr(route, "_record_template_call", record)

    result = await route.recommend(
        request=_chat("需要 GPU 訓練模型"),
        current_user=SimpleNamespace(id="u1"),
        session=object(),
    )

    assert result["resource_options"]["gpu_lookup_failed"] is True
    assert result["final_plan"]["form_prefill"]["resource_type"] == "vm"
    assert svc.t("recommendation.summary.gpuLookupFailed") in result["summary"]


async def test_recommend_degraded_gpu_options_do_not_crash_adherence_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # GPU 查詢回 None 且資源清單也失敗時，降級清單的 gpu_options 要是
    # 空清單而不是 None：模型成功、檢查放行後組 available_gpus 不能
    # 對 None 切片，整個請求不該 500
    from app.ai.role_contracts import (
        AdherenceReason,
        AdherenceResult,
        AdherenceVerdict,
    )

    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    monkeypatch.setattr(
        options_service, "resolve_recommend_gpu_options", lambda *_a, **_k: None
    )

    def pve_down(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise svc.AppError("Proxmox unreachable", 502)

    async def live_nodes() -> list[Any]:
        return []

    async def successful_plan(
        *_args: Any, **_kwargs: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        return ({"form_prefill": {"resource_type": "vm"}}, {})

    async def allow_adherence(*_args: Any, **_kwargs: Any) -> AdherenceResult:
        return AdherenceResult(AdherenceVerdict.ALLOW, AdherenceReason.NONE)

    async def record(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(options_service, "resolve_resource_options", pve_down)
    monkeypatch.setattr(options_service, "get_live_device_nodes_safely", live_nodes)
    monkeypatch.setattr(route, "generate_ai_plan", successful_plan)
    monkeypatch.setattr(route, "check_adherence", allow_adherence)
    monkeypatch.setattr(route, "_record_template_call", record)

    result = await route.recommend(
        request=_chat("我要架網站"),
        current_user=SimpleNamespace(id="u1"),
        session=object(),
    )

    assert result["resource_options"]["gpu_options"] == []
    assert result["resource_options"]["gpu_lookup_failed"] is True
    assert result["final_plan"]["form_prefill"]["resource_type"] == "vm"


def test_gpu_lookup_failed_does_not_warn_for_non_gpu_lxc() -> None:
    # 這份配置不需要 GPU 時，GPU 清單查不到不該出現在摘要裡：
    # gpu_lookup_failed 只有在真的缺 GPU（gpu_missing）時才提示
    result = svc.normalize_ai_result(
        {"form_prefill": {"resource_type": "lxc"}},
        RecommendationRequest(goal="架設 WordPress 網站", requires_gpu=False),
        [],
        resource_options={
            "lxc_os_images": [
                {"value": "local:vztmpl/debian-12.tar.zst", "label": "debian-12"}
            ],
            "vm_operating_systems": [
                {"template_id": 9001, "label": "Ubuntu 24.04"}
            ],
            "application_templates": [],
            "gpu_options": [],
            "gpu_lookup_failed": True,
        },
    )
    assert result["final_plan"]["form_prefill"]["resource_type"] == "lxc"
    assert svc.t("recommendation.summary.gpuLookupFailed") not in result["summary"]
    assert svc.t("recommendation.summary.gpuUnavailable") not in result["summary"]


async def test_recommend_uses_connection_for_gpu_and_strips_node_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 來源在 pve-a1、卡在 pve-a2 同連線時，路由要配到那張卡；回給前端的
    # resource_options 不該包含只給 normalize 用的 node_connections
    from app.ai.role_contracts import (
        AdherenceReason,
        AdherenceResult,
        AdherenceVerdict,
    )

    resources: dict[str, Any] = {
        "lxc_os_images": [],
        "vm_operating_systems": [
            {"template_id": 9002, "label": "Ubuntu-24.04-GPU", "node": "pve-a1"}
        ],
        "application_templates": [],
        "gpu_options": [
            {"mapping_id": "gpu-a", "node": "pve-a2", "available_count": 1}
        ],
        "node_connections": {"pve-a1": 1, "pve-a2": 1},
    }
    monkeypatch.setattr(route, "settings", _SettingsWithModel(route.settings))
    monkeypatch.setattr(
        options_service,
        "resolve_recommend_gpu_options",
        lambda *_a, **_k: list(resources["gpu_options"]),
    )
    monkeypatch.setattr(
        options_service, "resolve_resource_options", lambda *_a, **_k: resources
    )

    async def live_nodes() -> list[Any]:
        return []

    async def successful_plan(*_args: Any, **_kwargs: Any) -> Any:
        return ({"form_prefill": {"resource_type": "vm", "vm_template_id": 9002}}, {})

    async def allow_adherence(*_args: Any, **_kwargs: Any) -> AdherenceResult:
        return AdherenceResult(AdherenceVerdict.ALLOW, AdherenceReason.NONE)

    async def record(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(options_service, "get_live_device_nodes_safely", live_nodes)
    monkeypatch.setattr(route, "generate_ai_plan", successful_plan)
    monkeypatch.setattr(route, "check_adherence", allow_adherence)
    monkeypatch.setattr(route, "_record_template_call", record)

    result = await route.recommend(
        request=_chat("需要 GPU 訓練模型"),
        current_user=SimpleNamespace(id="u1"),
        session=object(),
    )
    assert "node_connections" not in result["resource_options"]
    assert result["final_plan"]["form_prefill"]["gpu_mapping_id"] == "gpu-a"
