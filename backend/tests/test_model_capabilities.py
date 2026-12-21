"""System AI 模型能力判斷：model_info → 生成檔 → probe，判斷完就固定。"""

from __future__ import annotations

import copy
import json
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.infrastructure.ai import model_capabilities as caps
from app.infrastructure.ai.model_capabilities import (
    OFF_WIRE,
    ModelCapabilities,
    ModelCapabilityError,
    ProbeSpec,
)

MODEL = "BIRC-LLM"
UPSTREAM = "hosted_vllm/mistralai/NemoChonk-Nano-95B-A7B-Preview"
SPEC = ProbeSpec(
    non_thinking={
        "temperature": 0.2,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
    },
    thinking={
        "temperature": 1.0,
        "top_p": 1.0,
        "top_k": -1,
        "min_p": 0.0,
        "presence_penalty": 0.0,
        "repetition_penalty": 1.0,
    },
)

# 2026-12-21 從外部閘道實際抓到的 BIRC-LLM 那一筆（判斷路由的欄位都是 null）
BIRC_MODEL_INFO: dict[str, Any] = {
    "model_name": MODEL,
    "litellm_params": {
        "model": UPSTREAM,
        "merge_reasoning_content_in_choices": False,
    },
    "model_info": {
        "supports_reasoning": True,
        "supports_function_calling": True,
        "supports_response_schema": True,
        "max_input_tokens": 786432,
        "max_output_tokens": 262144,
        "litellm_provider": "hosted_vllm",
        "supported_openai_params": [
            "reasoning_effort",
            "thinking",
            "temperature",
            "top_p",
            "presence_penalty",
            "tools",
            "response_format",
        ],
        "reasoning_effort_levels": None,
        "supports_none_reasoning_effort": None,
        "supports_low_reasoning_effort": None,
        "supports_minimal_reasoning_effort": None,
        "supports_max_reasoning_effort": None,
    },
}


def _ok(*, reasoning: bool, content: str = "OK") -> httpx.Response:
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if reasoning:
        message["reasoning_content"] = "The user wants OK."
    return httpx.Response(
        200,
        json={
            "choices": [{"finish_reason": "stop", "message": message}],
            "usage": {
                "completion_tokens": 20,
                "completion_tokens_details": {
                    "reasoning_tokens": 12 if reasoning else 0
                },
            },
        },
    )


def _bad(message: str) -> httpx.Response:
    return httpx.Response(400, json={"error": {"message": message}})


def _effort(payload: dict[str, Any]) -> Any:
    return payload.get(
        "reasoning_effort",
        (payload.get("chat_template_kwargs") or {}).get("reasoning_effort"),
    )


def nemochonk(payload: dict[str, Any]) -> httpx.Response:
    """關不掉推理：none 不報錯但照樣推理，收 low。"""
    return _ok(reasoning=True)


def qwen4(payload: dict[str, Any]) -> httpx.Response:
    """enable_thinking=false 有效。"""
    off = (payload.get("chat_template_kwargs") or {}).get("enable_thinking") is False
    return _ok(reasoning=not off)


def gpt_oss(payload: dict[str, Any]) -> httpx.Response:
    """只有 low／medium／high，送 none 會 400。"""
    if _effort(payload) == "none":
        return _bad("reasoning_effort 'none' is not supported")
    return _ok(reasoning=True)


def claude(payload: dict[str, Any]) -> httpx.Response:
    """temperature 與 top_p 同時送 400；關推理（disabled）也 400。"""
    if "temperature" in payload and "top_p" in payload:
        return _bad("`temperature` and `top_p` cannot both be specified for this model")
    if _effort(payload) == "none":
        return _bad("thinking.type=disabled is not supported for this model")
    return _ok(reasoning=True)


class Gateway:
    """假閘道：``/model/info`` 回指定內容，``/chat/completions`` 交給 chat 函式。"""

    def __init__(self, chat, *, info: Any = None, info_status: int = 200) -> None:
        self.chat = chat
        self.info = info
        self.info_status = info_status
        self.payloads: list[dict[str, Any]] = []
        self.info_calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model/info"):
            self.info_calls += 1
            if self.info_status != 200:
                return httpx.Response(self.info_status, text="<html>403</html>")
            if isinstance(self.info, list):
                return httpx.Response(200, json={"data": self.info})
            return httpx.Response(200, text=str(self.info))
        payload = json.loads(request.content)
        self.payloads.append(payload)
        return self.chat(payload)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


@pytest.fixture
def capability_file(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "model-capabilities.json"
    monkeypatch.setattr(caps, "CAPABILITIES_FILE", path)
    return path


async def _resolve(gateway: Gateway, *, model: str = MODEL, spec: ProbeSpec = SPEC):
    return await caps.resolve(
        model,
        base_url="http://gateway/v1",
        api_key="secret",
        spec=spec,
        transport=gateway.transport,
    )


def _info(**model_info: Any) -> list[dict[str, Any]]:
    entry = copy.deepcopy(BIRC_MODEL_INFO)
    entry["model_info"].update(model_info)
    return [entry]


# ------------------------------------------------------------- model_info


@pytest.mark.parametrize(
    ("fields", "route", "wire"),
    [
        (
            {
                "supports_none_reasoning_effort": False,
                "supports_low_reasoning_effort": True,
            },
            "thinking",
            {"reasoning_effort": "low"},
        ),
        (
            {
                "supports_none_reasoning_effort": False,
                "reasoning_effort_levels": ["high", "low", "max"],
            },
            "thinking",
            {"reasoning_effort": "low"},
        ),
        (
            {
                "supports_none_reasoning_effort": False,
                "supports_minimal_reasoning_effort": True,
            },
            "thinking",
            {"reasoning_effort": "minimal"},
        ),
        (
            {"supports_none_reasoning_effort": True},
            "non_thinking",
            {"reasoning_effort": "none"},
        ),
        ({"supports_reasoning": False}, "non_thinking", {}),
    ],
)
async def test_complete_model_info_decides_without_file_or_probe(
    capability_file, fields, route, wire
) -> None:
    capability_file.write_text("{not json", encoding="utf-8")  # 讀了就會被忽略並 probe
    gateway = Gateway(nemochonk, info=_info(**fields))
    report = await _resolve(gateway)
    assert gateway.payloads == []
    assert report.inference_requests == 0
    assert report.capabilities.route == route
    assert report.capabilities.wire == wire
    assert report.capabilities.drop_params == ()
    assert report.capabilities.upstream_model == UPSTREAM
    assert report.capabilities.source["route"] == "model_info"
    assert capability_file.read_text(encoding="utf-8") == "{not json"


async def test_birc_model_info_needs_a_two_request_probe(capability_file) -> None:
    gateway = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    report = await _resolve(gateway)
    result = report.capabilities
    assert report.inference_requests == len(gateway.payloads) == 2
    assert (result.route, result.wire, result.drop_params) == (
        "thinking",
        {"reasoning_effort": "low"},
        (),
    )
    # tools／json 支援與上游模型取自 model_info
    assert (result.supports_tools, result.supports_json_schema) == (True, True)
    assert result.upstream_model == UPSTREAM
    assert result.source == {
        "upstream_model": "model_info",
        "supports_tools": "model_info",
        "supports_json_schema": "model_info",
        "route": "probe",
        "wire": "probe",
        "drop_params": "probe",
    }
    # supported_openai_params 沒列 top_k、min_p，但現行功能有送，不能被刪
    first, second = gateway.payloads
    assert {"top_k", "min_p", "repetition_penalty"} <= set(first)
    assert {"top_k", "min_p", "repetition_penalty"} <= set(second)
    assert first["reasoning_effort"] == "none"
    assert first["chat_template_kwargs"] == {"enable_thinking": False}
    assert first["temperature"] == 0.2
    assert second["reasoning_effort"] == "low"
    assert second["temperature"] == 1.0
    assert first["max_tokens"] == second["max_tokens"] == 64
    # 寫進生成檔，下次直接讀
    stored = json.loads(capability_file.read_text(encoding="utf-8"))
    assert stored["models"][MODEL]["route"] == "thinking"
    again = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    second_report = await _resolve(again)
    assert again.payloads == []
    assert second_report.capabilities == result


async def test_probe_prompts_are_unique(capability_file) -> None:
    gateway = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    await _resolve(gateway)
    prompts = [payload["messages"][0]["content"] for payload in gateway.payloads]
    assert len(set(prompts)) == len(prompts) == 2


@pytest.mark.parametrize(
    "error", [OSError("read-only file system"), ModelCapabilityError("timed out")]
)
async def test_unwritable_file_keeps_the_decision(
    capability_file, monkeypatch, error
) -> None:
    """生成檔只是快取：寫不進去時照樣用這次判斷出的結果，下次啟動再 probe。"""

    def refuse(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(caps, "write_record", refuse)
    gateway = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    report = await _resolve(gateway)
    assert report.capabilities.route == "thinking"
    assert not capability_file.exists()


async def test_changed_upstream_model_probes_again(capability_file) -> None:
    await _resolve(Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO])))
    changed = copy.deepcopy([BIRC_MODEL_INFO])
    changed[0]["litellm_params"]["model"] = "hosted_vllm/Qwen/Qwen4-35B-A3B"
    gateway = Gateway(qwen4, info=changed)
    report = await _resolve(gateway)
    assert len(gateway.payloads) == 1
    assert report.capabilities.route == "non_thinking"
    assert report.capabilities.upstream_model == "hosted_vllm/Qwen/Qwen4-35B-A3B"


async def test_changed_route_keys_probe_again(capability_file) -> None:
    await _resolve(Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO])))
    spec = ProbeSpec(
        non_thinking={**SPEC.non_thinking, "seed": 1}, thinking=SPEC.thinking
    )
    gateway = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    report = await _resolve(gateway, spec=spec)
    assert len(gateway.payloads) == 2
    assert (
        report.capabilities.route_keys_hash
        == spec.route_keys_hash
        != SPEC.route_keys_hash
    )


@pytest.mark.parametrize(
    "failure", [{"info_status": 403}, {"info": "<html>sign in</html>"}]
)
async def test_broken_model_info_falls_back_to_the_file(
    capability_file, failure
) -> None:
    first = await _resolve(Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO])))
    gateway = Gateway(nemochonk, **failure)
    report = await _resolve(gateway)
    assert gateway.payloads == []
    assert report.capabilities == first.capabilities


async def test_broken_model_info_without_a_file_probes(capability_file) -> None:
    gateway = Gateway(nemochonk, info_status=403)
    report = await _resolve(gateway)
    assert len(gateway.payloads) == 2
    assert report.capabilities.upstream_model is None
    assert report.capabilities.source["supports_tools"] == "default"


async def test_missing_model_in_file_or_deleted_file_probes_again(
    capability_file,
) -> None:
    await _resolve(Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO])))
    other = copy.deepcopy(BIRC_MODEL_INFO) | {"model_name": "other"}
    gateway = Gateway(qwen4, info=[other])
    await _resolve(gateway, model="other")
    assert len(gateway.payloads) == 1
    stored = json.loads(capability_file.read_text(encoding="utf-8"))["models"]
    assert set(stored) == {MODEL, "other"}
    capability_file.unlink()
    again = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    await _resolve(again)
    assert len(again.payloads) == 2


async def test_model_missing_from_a_working_model_info_fails_closed(
    capability_file,
) -> None:
    gateway = Gateway(nemochonk, info=[{"model_name": "someone-else"}])
    with pytest.raises(
        ModelCapabilityError, match="BIRC-LLM: model_info: .*not served"
    ):
        await _resolve(gateway)
    assert gateway.payloads == []


# ------------------------------------------------------------ probe rules


@pytest.mark.parametrize(
    ("chat", "route", "wire", "drop", "requests"),
    [
        (nemochonk, "thinking", {"reasoning_effort": "low"}, (), 2),
        (qwen4, "non_thinking", OFF_WIRE, (), 1),
        (gpt_oss, "thinking", {"reasoning_effort": "low"}, (), 2),
        (claude, "thinking", {"reasoning_effort": "low"}, ("temperature",), 5),
    ],
    ids=["nemochonk", "qwen4", "gpt-oss", "claude"],
)
async def test_probe_finds_route_wire_and_drop_params(
    capability_file, chat, route, wire, drop, requests
) -> None:
    gateway = Gateway(chat, info_status=404)
    report = await _resolve(gateway)
    result = report.capabilities
    assert (result.route, result.wire, result.drop_params) == (route, wire, drop)
    assert len(gateway.payloads) == report.inference_requests == requests


async def test_claude_diagnosis_changes_one_thing_at_a_time(capability_file) -> None:
    gateway = Gateway(claude, info_status=404)
    report = await _resolve(gateway)
    assert [
        step["step"]
        for step in report.steps
        if "status" in step and step["step"] != "model_info"
    ] == [
        "probe_1_off",
        "probe_2_low",
        "diag_template_low",
        "diag_drop_temperature",
        "diag_off_recheck",
    ]
    # 取樣衝突的 400 不會去試別的推理等級
    assert not any(step["step"].startswith("diag_level") for step in report.steps)


async def test_rejected_low_falls_back_to_another_level(capability_file) -> None:
    def only_medium(payload):
        if _effort(payload) in {"none", "low", "minimal"}:
            return _bad(f"reasoning_effort {_effort(payload)!r} is not supported")
        return _ok(reasoning=True)

    report = await _resolve(Gateway(only_medium, info_status=404))
    assert report.capabilities.wire == {"reasoning_effort": "medium"}
    # 功能要求 low 時送的是驗證過的寫法
    assert report.capabilities.wire_for("low") == {"reasoning_effort": "medium"}


async def test_sampling_caused_first_400_rechecks_the_route(capability_file) -> None:
    def no_min_p(payload):
        if "min_p" in payload:
            return _bad("Unsupported parameter: min_p")
        return qwen4(payload)

    gateway = Gateway(no_min_p, info_status=404)
    report = await _resolve(gateway)
    assert report.capabilities.route == "non_thinking"
    assert report.capabilities.drop_params == ("min_p",)
    assert report.capabilities.wire == OFF_WIRE


async def test_diagnosis_stops_after_ten_requests(capability_file) -> None:
    gateway = Gateway(lambda payload: _bad("nope"), info_status=404)
    with pytest.raises(ModelCapabilityError, match="BIRC-LLM: probe stopped after 10"):
        await _resolve(gateway)
    assert len(gateway.payloads) == 10
    assert not capability_file.exists()


async def test_undeterminable_reasoning_fails_closed(capability_file) -> None:
    def silent(payload):
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "length", "message": {"content": ""}}]},
        )

    with pytest.raises(ModelCapabilityError, match="cannot tell whether reasoning ran"):
        await _resolve(Gateway(silent, info_status=404))


async def test_unreachable_gateway_fails_closed_with_model_and_step(
    capability_file,
) -> None:
    def down(request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(
        ModelCapabilityError, match=r"BIRC-LLM: probe_1_off request failed"
    ):
        await caps.resolve(
            MODEL,
            base_url="http://gateway/v1",
            api_key="",
            spec=SPEC,
            transport=httpx.MockTransport(down),
        )


async def test_server_errors_are_not_diagnosed(capability_file) -> None:
    gateway = Gateway(lambda payload: httpx.Response(503, text="busy"), info_status=404)
    with pytest.raises(ModelCapabilityError, match="probe_1_off returned HTTP 503"):
        await _resolve(gateway)
    assert len(gateway.payloads) == 1


# ------------------------------------------------------------- wire_for


def test_wire_for_maps_levels_onto_the_verified_form() -> None:
    thinking = ModelCapabilities(route="thinking", wire={"reasoning_effort": "low"})
    assert thinking.wire_for("low") == {"reasoning_effort": "low"}
    assert thinking.wire_for("high") == {"reasoning_effort": "high"}
    assert thinking.reasons_at("low") and thinking.reasons_at("high")
    with pytest.raises(ModelCapabilityError, match="cannot disable reasoning"):
        thinking.wire_for("none")
    hybrid = ModelCapabilities(route="non_thinking", wire=OFF_WIRE)
    assert hybrid.wire_for("none") == OFF_WIRE
    assert hybrid.wire_for("low") == {
        "reasoning_effort": "low",
        "chat_template_kwargs": {"enable_thinking": True},
    }
    assert not hybrid.reasons_at("none") and hybrid.reasons_at("low")
    plain = ModelCapabilities(route="non_thinking", wire={})
    assert plain.wire_for("high") == {}
    assert not plain.reasons_at("high")
    template = ModelCapabilities(
        route="thinking",
        wire={
            "chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "low"}
        },
    )
    assert template.wire_for("medium") == {
        "chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "medium"}
    }


# ---------------------------------------------------- process state / ensure


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(caps, "_hooks", caps._Hooks(spec=lambda: SPEC))
    return caps._hooks


async def _ensure(gateway: Gateway):
    return await caps.ensure(
        MODEL, base_url="http://gateway/v1", api_key="", transport=gateway.transport
    )


async def test_ensure_resolves_once_and_caches(capability_file, configured) -> None:
    gateway = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    first = await _ensure(gateway)
    second = await _ensure(gateway)
    assert first is second is caps.get(MODEL)
    assert gateway.info_calls == 1 and len(gateway.payloads) == 2


async def test_failure_is_not_retried_within_sixty_seconds(
    capability_file, configured
) -> None:
    down = Gateway(lambda payload: httpx.Response(503), info_status=404)
    with pytest.raises(ModelCapabilityError, match="HTTP 503"):
        await _ensure(down)
    failed_at, message = caps._failures[MODEL]
    caps._failures[MODEL] = (failed_at - 59, message)
    with pytest.raises(ModelCapabilityError, match="HTTP 503"):
        await _ensure(down)
    assert down.info_calls == 1
    caps._failures[MODEL] = (failed_at - 61, message)
    healthy = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    assert (await _ensure(healthy)).route == "thinking"
    assert caps.get(MODEL) is not None


async def test_config_conflict_fails_closed_with_section_and_field(
    capability_file, configured
) -> None:
    from app.ai.system_config import SystemAIConfig

    config = SystemAIConfig.model_validate(
        {"route_mode": "custom", "teacher_judge": {"vllm_custom": {"thinking": "none"}}}
    )

    def check(result):
        problems = config.route_conflicts(
            result.route, can_disable_reasoning=result.can_disable_reasoning
        )
        if problems:
            raise ModelCapabilityError("; ".join(problems))

    configured.check = check
    with pytest.raises(
        ModelCapabilityError,
        match=r"teacher_judge\.vllm_custom\.thinking='none': model cannot disable",
    ):
        await _ensure(Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO])))
    assert caps.get(MODEL) is None


async def test_unconfigured_routes_fail_closed(monkeypatch) -> None:
    monkeypatch.setattr(caps, "_hooks", caps._Hooks())
    with pytest.raises(ModelCapabilityError, match="not configured"):
        await _ensure(Gateway(nemochonk))
    assert not caps.built_before_resolution_is_valid("non_thinking")


def test_system_ai_registers_its_routes() -> None:
    from app.ai import system_config

    assert caps._hooks.spec is system_config.probe_spec
    spec = system_config.probe_spec()
    assert spec.thinking["temperature"] == 1.0 and spec.thinking["top_k"] == -1
    assert set(spec.non_thinking) == set(caps.SAMPLING_KEYS)
    assert caps.built_before_resolution_is_valid("non_thinking")
    assert not caps.built_before_resolution_is_valid("thinking")


async def test_warm_up_skips_an_empty_model_and_installs_on_success(
    capability_file, configured, monkeypatch
) -> None:
    await caps.warm_up("", base_url="http://gateway/v1", api_key="")
    gateway = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    monkeypatch.setattr(caps, "_default_transport", gateway.transport)
    await caps.warm_up(MODEL, base_url="http://gateway/v1", api_key="")
    assert caps.get(MODEL).route == "thinking"


async def test_warm_up_swallows_failures(
    capability_file, configured, monkeypatch
) -> None:
    monkeypatch.setattr(
        caps,
        "_default_transport",
        Gateway(lambda p: httpx.Response(503), info_status=404).transport,
    )
    await caps.warm_up(MODEL, base_url="http://gateway/v1", api_key="")
    assert caps.get(MODEL) is None


# ------------------------------------------------------------ generated file


def _write_many(path: str, model: str, count: int) -> None:
    for index in range(count):
        caps.write_record(
            model,
            ModelCapabilities(
                route="thinking",
                wire={"reasoning_effort": "low"},
                resolved_at=str(index),
            ),
            Path(path),
        )


def test_concurrent_processes_never_corrupt_the_file(tmp_path) -> None:
    path = tmp_path / "model-capabilities.json"
    with ProcessPoolExecutor(2, mp_context=get_context("spawn")) as pool:
        futures = [pool.submit(_write_many, str(path), name, 25) for name in ("a", "b")]
        for future in futures:
            future.result()
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert set(stored["models"]) == {"a", "b"}
    assert {record["resolved_at"] for record in stored["models"].values()} == {"24"}
    assert not list(tmp_path.glob("*.tmp")) and not list(tmp_path.glob("*.lock"))


def test_stale_lock_is_cleared(tmp_path, monkeypatch) -> None:
    path = tmp_path / "model-capabilities.json"
    lock = path.with_name(path.name + ".lock")
    lock.write_text("", encoding="utf-8")
    monkeypatch.setattr(caps, "LOCK_STALE_SECONDS", -1.0)
    _write_many(str(path), "a", 1)
    assert (
        json.loads(path.read_text(encoding="utf-8"))["models"]["a"]["route"]
        == "thinking"
    )


def test_lock_timeout_fails_closed(tmp_path, monkeypatch) -> None:
    path = tmp_path / "model-capabilities.json"
    path.with_name(path.name + ".lock").write_text("", encoding="utf-8")
    monkeypatch.setattr(caps, "LOCK_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(ModelCapabilityError, match="timed out"):
        _write_many(str(path), "a", 1)


def test_invalid_records_are_ignored(tmp_path) -> None:
    path = tmp_path / "model-capabilities.json"
    path.write_text(
        json.dumps({"models": {MODEL: {"route": "sideways"}}}), encoding="utf-8"
    )
    assert caps.read_record(MODEL, path) is None
    path.write_text("[]", encoding="utf-8")
    assert caps.read_record(MODEL, path) is None


def test_read_records_returns_only_valid_entries(tmp_path) -> None:
    path = tmp_path / "model-capabilities.json"
    good = ModelCapabilities(route="thinking", wire={"reasoning_effort": "low"})
    caps.write_record("good", good, path)
    data = json.loads(path.read_text(encoding="utf-8"))
    data["models"]["bad"] = {"route": "sideways"}
    path.write_text(json.dumps(data), encoding="utf-8")
    assert caps.read_records(path) == {"good": good}
    assert caps.read_records(tmp_path / "missing.json") == {}


def test_cli_requires_the_probe_flag(capsys) -> None:
    assert caps._main([]) == 2


def test_cli_reports_an_empty_model(monkeypatch, capsys) -> None:
    from app.ai import system_config

    monkeypatch.setattr(system_config.system_ai_env, "vllm_model_name", "")
    assert caps._main(["--probe"]) == 1
    assert "VLLM_MODEL_NAME is empty" in capsys.readouterr().out


def test_cli_prints_every_step(capability_file, monkeypatch, capsys) -> None:
    from app.ai import system_config

    monkeypatch.setattr(system_config.system_ai_env, "vllm_model_name", MODEL)
    gateway = Gateway(nemochonk, info=copy.deepcopy([BIRC_MODEL_INFO]))
    monkeypatch.setattr(caps, "_default_transport", gateway.transport)
    assert caps._main(["--probe"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["inference_requests"] == 2
    assert [step["step"] for step in output["steps"]] == [
        "model_info",
        "generated_file",
        "probe_1_off",
        "probe_2_low",
    ]
    assert output["steps"][2]["reasoning_tokens"] == 12
    assert output["capabilities"]["wire"] == {"reasoning_effort": "low"}
    assert output["route_conflicts"] == []
    # 第二次直接讀檔
    assert caps._main(["--probe"]) == 0
    assert json.loads(capsys.readouterr().out)["inference_requests"] == 0
