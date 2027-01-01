"""Coverage tests for app.ai.system_config file loading."""

import pytest

from app.ai import system_config
from app.infrastructure.ai.model_capabilities import ModelCapabilities
from app.infrastructure.ai.vllm_client import VLLMRequestProfile


def test_missing_config_file_returns_defaults(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(system_config, "CONFIG_FILE", tmp_path / "missing.json")
    config = system_config.load_system_ai_config()
    assert config == system_config.SystemAIConfig()


def test_non_object_config_is_rejected(monkeypatch, tmp_path) -> None:
    path = tmp_path / "system-ai.json"
    path.write_text("[1, 2]", encoding="utf-8")
    monkeypatch.setattr(system_config, "CONFIG_FILE", path)
    with pytest.raises(ValueError, match="JSON object"):
        system_config.load_system_ai_config()


# ------------------------------------------------- 思考／非思考路由與 custom


@pytest.mark.parametrize("name", ["system-ai.json", "system-ai.example.json"])
def test_shipped_configs_validate_with_both_routes(monkeypatch, name) -> None:
    monkeypatch.setattr(
        system_config, "CONFIG_FILE", system_config.BACKEND_ROOT / "config" / name
    )
    config = system_config.load_system_ai_config()
    assert config.route_mode == "auto"
    for name, section in config.routed_sections().items():
        assert section.vllm_custom == {}
        thinking = section.vllm_for("thinking")
        # teacher judge 的思考路由依使用者 2026-12-21 決定用 0.82
        temperature = 0.82 if name == "teacher_judge" else 1.0
        assert (thinking.thinking, thinking.temperature, thinking.top_p) == (
            "low",
            temperature,
            1.0,
        )
        assert thinking.chat_temperature == temperature
        assert (thinking.top_k, thinking.reasoning_reserve_tokens) == (-1, 8192)
        base = section.vllm_for("non_thinking")
        assert base == section.vllm_non_thinking
        # 思考路由只覆寫推理與取樣，逾時與預算沿用功能原本的值
        assert (thinking.timeout, thinking.max_tokens) == (
            base.timeout,
            base.max_tokens,
        )
    checker = config.adherence_check
    assert checker.for_route("non_thinking").model_dump() == {
        "thinking": "none",
        "temperature": 0.2,
        "top_p": 0.95,
        "top_k": 64,
        "min_p": None,
        "timeout": 20.0,
        "reasoning_reserve_tokens": 0,
        "max_tokens": 256,
    }
    assert checker.for_route("thinking").model_dump() == {
        "thinking": "low",
        "temperature": 1.0,
        "top_p": 1.0,
        "top_k": None,
        "min_p": 0.005,
        "timeout": 60.0,
        "reasoning_reserve_tokens": 8192,
        "max_tokens": 256,
    }


def test_shipped_system_ai_config_has_no_backend_node_gpu_map(
    monkeypatch,
) -> None:
    # 進版控的共用設定不能寫死某一台節點的 GPU 數，否則節點名稱恰好相同
    # 但沒有顯卡的部署會被誤報；各節點的實際數量應由即時來源計算。
    monkeypatch.setattr(
        system_config,
        "CONFIG_FILE",
        system_config.BACKEND_ROOT / "config" / "system-ai.json",
    )
    config = system_config.load_system_ai_config()
    assert "backend_node_gpu_map" not in config.template_recommendation.model_dump()


def test_legacy_backend_node_gpu_map_is_ignored_with_a_warning(
    monkeypatch, tmp_path, caplog
) -> None:
    # 已部署的設定檔還留著已停用的 backend_node_gpu_map 時，啟動不能失敗；
    # 欄位要被忽略、其餘設定照常生效，並記一則 WARNING。
    import logging

    payload = {
        "template_recommendation": {
            "backend_node_gpu_map": {"pve": 1},
            "vllm": {"temperature": 0.3},
        }
    }
    with caplog.at_level(logging.WARNING, logger="app.ai.system_config"):
        config = _load(payload, monkeypatch, tmp_path)
    assert config.template_recommendation.vllm_non_thinking.temperature == 0.3
    assert "backend_node_gpu_map" not in config.template_recommendation.model_dump()
    assert any(
        record.levelno == logging.WARNING
        and "backend_node_gpu_map" in record.getMessage()
        for record in caplog.records
    )
    # 直接驗證模型時也要一樣容忍舊欄位。
    with caplog.at_level(logging.WARNING, logger="app.ai.system_config"):
        direct = system_config.SystemAIConfig.model_validate(payload)
    assert direct.template_recommendation.vllm_non_thinking.temperature == 0.3


def test_assistant_section_is_untouched_by_routes() -> None:
    config = system_config.SystemAIConfig.model_validate(
        {"route_mode": "custom", "assistant": {"thinking": "low"}}
    )
    assert config.assistant == system_config.AssistantConfig(thinking="low")


def _load(payload, monkeypatch, tmp_path):
    import json

    path = tmp_path / "system-ai.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(system_config, "CONFIG_FILE", path)
    return system_config.load_system_ai_config()


def test_unresolved_route_reads_the_non_thinking_values(monkeypatch, tmp_path) -> None:
    config = _load({"pve_log": {"vllm": {"temperature": 0.1}}}, monkeypatch, tmp_path)
    monkeypatch.setattr(system_config, "current_route", lambda: None)
    assert config.pve_log.vllm == config.pve_log.vllm_non_thinking
    monkeypatch.setattr(system_config, "current_route", lambda: "thinking")
    assert config.pve_log.vllm.temperature == 1.0
    assert config.adherence_check.effective.thinking == "low"


@pytest.mark.parametrize("route", ["thinking", "non_thinking"])
def test_auto_mode_ignores_custom_overrides(monkeypatch, tmp_path, route) -> None:
    config = _load(
        {
            "teacher_judge": {"vllm_custom": {"temperature": 0.7}},
            "adherence_check": {"custom": {"timeout": 99}},
        },
        monkeypatch,
        tmp_path,
    )
    section = config.teacher_judge
    assert section.vllm_for(route) == system_config.TeacherJudgeConfig().vllm_for(route)
    assert config.adherence_check.for_route(route).timeout != 99


@pytest.mark.parametrize("route", ["thinking", "non_thinking"])
def test_custom_mode_overrides_only_the_written_fields(
    monkeypatch, tmp_path, route
) -> None:
    config = _load(
        {
            "route_mode": "custom",
            "teacher_judge": {"vllm_custom": {"temperature": 0.7, "thinking": "high"}},
            "adherence_check": {"custom": {"timeout": 99}},
        },
        monkeypatch,
        tmp_path,
    )
    auto = system_config.TeacherJudgeConfig().vllm_for(route).model_dump()
    custom = config.teacher_judge.vllm_for(route).model_dump()
    assert custom == {**auto, "temperature": 0.7, "thinking": "high"}
    # 沒寫 custom 的功能照自動路由
    assert config.pve_log.vllm_for(route) == system_config.PVELogConfig().vllm_for(
        route
    )
    checker_auto = system_config.AdherenceCheckConfig().for_route(route).model_dump()
    assert config.adherence_check.for_route(route).model_dump() == {
        **checker_auto,
        "timeout": 99.0,
    }
    # 路由還沒判斷出來時不套用 custom（轉譯層也不會送出這種請求）
    assert config.teacher_judge.vllm_for(None) == config.teacher_judge.vllm_non_thinking


def test_custom_reasoning_fields_are_accepted(monkeypatch, tmp_path) -> None:
    config = _load(
        {
            "route_mode": "custom",
            "pve_log": {
                "vllm_custom": {"thinking": "medium", "reasoning_reserve_tokens": 512}
            },
        },
        monkeypatch,
        tmp_path,
    )
    effective = config.pve_log.vllm_for("non_thinking")
    assert (effective.thinking, effective.reasoning_reserve_tokens) == ("medium", 512)


@pytest.mark.parametrize(
    "payload",
    [
        {"route_mode": "manual"},
        {"pve_log": {"vllm_custom": {"temprature": 0.5}}},
        {"pve_log": {"vllm_custom": {"thinking": "max"}}},
        {"pve_log": {"vllm_thinking": {"reasoning_reserve_tokens": 9000}}},
        {"adherence_check": {"custom": {"top_q": 1}}},
        {"adherence_check": {"thinking": {"timeout": 0}}},
    ],
)
def test_invalid_route_settings_fail_validation(monkeypatch, tmp_path, payload) -> None:
    with pytest.raises(ValueError):
        _load(payload, monkeypatch, tmp_path)


def test_route_conflicts_name_the_section_and_field() -> None:
    config = system_config.SystemAIConfig.model_validate(
        {
            "route_mode": "custom",
            "teacher_judge": {"vllm_custom": {"thinking": "none"}},
            "adherence_check": {"custom": {"thinking": "none"}},
        }
    )
    assert config.route_conflicts("thinking", can_disable_reasoning=False) == [
        "teacher_judge.vllm_custom.thinking='none': model cannot disable reasoning",
        "adherence_check.custom.thinking='none': model cannot disable reasoning",
    ]
    assert config.route_conflicts("thinking", can_disable_reasoning=True) == []
    auto = system_config.SystemAIConfig()
    # 預設的 assistant 用 low，不要求關閉推理，所以預設設定沒有衝突
    assert auto.assistant.thinking == "low"
    assert auto.route_conflicts("thinking", can_disable_reasoning=False) == []
    bad_route = system_config.SystemAIConfig.model_validate(
        {"pve_log": {"vllm_thinking": {"thinking": "none"}}}
    )
    assert bad_route.route_conflicts("thinking", can_disable_reasoning=False) == [
        "pve_log.vllm_thinking.thinking='none': model cannot disable reasoning"
    ]


def test_route_conflicts_include_assistant_thinking_none() -> None:
    # 助手每次呼叫都把 thinking 傳給轉譯層：關不掉推理的模型收到 none
    # 會在送出前就失敗，所以要在能力判斷時先報清楚，而不是每次都失敗。
    config = system_config.SystemAIConfig.model_validate(
        {"assistant": {"thinking": "none"}}
    )
    assert config.route_conflicts("thinking", can_disable_reasoning=False) == [
        "assistant.thinking='none': model cannot disable reasoning"
    ]
    assert config.route_conflicts("thinking", can_disable_reasoning=True) == []


def test_teacher_judge_request_cap_reaches_both_routes() -> None:
    config = system_config.load_system_ai_config()
    section = config.teacher_judge
    for route in ("non_thinking", "thinking"):
        assert section.vllm_for(route).max_request_tokens == 20000
    assert config.pve_log.vllm_for("thinking").max_request_tokens is None
    thinking = ModelCapabilities(route="thinking", wire={"reasoning_effort": "low"})
    found = system_config.request_route(
        system_config.system_ai_config.teacher_judge,
        VLLMRequestProfile.COMPLEX_AGENT,
        thinking,
    )
    assert (found.reasoning_reserve_tokens, found.max_request_tokens) == (8192, 20000)
    checker = system_config.request_route(
        system_config.system_ai_config.teacher_judge,
        VLLMRequestProfile.ADHERENCE_CHECK,
        thinking,
    )
    assert checker.max_request_tokens is None


# ------------------------------------------- 個別請求的取樣、上限與逾時（只寫在 vllm）

_REQUEST_KEYS = {
    "teacher_judge": {
        "extraction_temperature": 0.0,
        "extraction_max_tokens": 8192,
        "summary_temperature": 0.2,
        "summary_max_tokens": 768,
    },
    "pve_log": {"tool_temperature": 0.1},
    "template_recommendation": {"planner_timeout": 60.0},
}


@pytest.mark.parametrize("name", ["system-ai.json", "system-ai.example.json"])
def test_request_keys_are_the_same_on_both_routes(monkeypatch, name) -> None:
    monkeypatch.setattr(
        system_config, "CONFIG_FILE", system_config.BACKEND_ROOT / "config" / name
    )
    config = system_config.load_system_ai_config()
    sections = config.routed_sections()
    for route in ("non_thinking", "thinking"):
        for section_name, keys in _REQUEST_KEYS.items():
            vllm = sections[section_name].vllm_for(route)
            assert {key: getattr(vllm, key) for key in keys} == keys
        assert config.adherence_check.for_route(route).max_tokens == 256


@pytest.mark.parametrize("route", ["non_thinking", "thinking"])
def test_feature_settings_read_request_keys_on_each_route(monkeypatch, route) -> None:
    from app.ai import adherence_check
    from app.ai.pve_log.config import settings as pve_log
    from app.ai.teacher_judge.config import settings as teacher_judge
    from app.ai.template_recommendation.config import settings as template

    monkeypatch.setattr(system_config, "current_route", lambda: route)
    # 確認真的切到該路由：teacher judge 的一般 temperature 在思考路由是 0.82
    assert teacher_judge.VLLM_TEMPERATURE == (0.82 if route == "thinking" else 0.2)
    assert (
        teacher_judge.VLLM_EXTRACTION_TEMPERATURE,
        teacher_judge.VLLM_EXTRACTION_MAX_TOKENS,
        teacher_judge.VLLM_SUMMARY_TEMPERATURE,
        teacher_judge.VLLM_SUMMARY_MAX_TOKENS,
    ) == (0.0, 8192, 0.2, 768)
    assert pve_log.VLLM_TOOL_TEMPERATURE == 0.1
    assert template.VLLM_PLANNER_TIMEOUT == 60.0
    assert adherence_check.ADHERENCE_MAX_TOKENS == 256


def test_request_keys_fall_back_to_feature_values(monkeypatch) -> None:
    from app.ai.pve_log import config as pve_log
    from app.ai.teacher_judge import config as teacher_judge
    from app.ai.template_recommendation import config as template

    defaults = system_config.SystemAIConfig()
    for module in (pve_log, teacher_judge, template):
        monkeypatch.setattr(module, "system_ai_config", defaults)
    judge = teacher_judge.settings
    assert judge.VLLM_EXTRACTION_TEMPERATURE == judge.VLLM_TEMPERATURE
    assert judge.VLLM_EXTRACTION_MAX_TOKENS == judge.VLLM_MAX_TOKENS
    assert judge.VLLM_SUMMARY_TEMPERATURE == judge.VLLM_TEMPERATURE
    assert judge.VLLM_SUMMARY_MAX_TOKENS == judge.VLLM_CHAT_MAX_TOKENS
    assert pve_log.settings.VLLM_TOOL_TEMPERATURE == (
        pve_log.settings.VLLM_CHAT_TEMPERATURE
    )
    assert template.settings.VLLM_PLANNER_TIMEOUT == template.settings.VLLM_TIMEOUT
