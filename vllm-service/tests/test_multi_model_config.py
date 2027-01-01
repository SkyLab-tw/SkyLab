from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

import main as launcher_main
from config.multi_model import load_model_instances, validate_cluster_resources

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from generate_litellm_config import load_models, render_config


def _write_env(path: Path) -> None:
    path.write_text(
        "\n".join(
            [
                "API_HOST=127.0.0.1",
                "API_KEY=test-key",
                "HF_CACHE_DIR=/tmp/nonexistent-hf-cache",
                "TRUST_REMOTE_CODE=false",
                "ENABLE_PREFIX_CACHING=false",
                "ALLOWED_LOCAL_MEDIA_PATH=",
            ]
        ),
        encoding="utf-8",
    )


def test_models_json_fields_become_vllm_serve_args(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_env(env_path)
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "qwen",
                    "served_model_name": "Qwen/Qwen3-14B-FP8",
                    "model_name": "./AImodels/Qwen3-14B-FP8",
                    "api_port": 8104,
                    "max_num_seqs": 24,
                    "scheduling_policy": "priority",
                    "mamba_ssm_cache_dtype": "float32",
                    "enable_chunked_prefill": True,
                    "long_prefill_token_threshold": 4096,
                    "capabilities": {
                        "reasoning": True,
                        "priority_scheduling": True,
                    },
                }
            ]
        ),
        encoding="utf-8",
    )

    instances = load_model_instances(base_env_file=env_path, models_json_file=models_path)

    settings = instances[0].settings
    args = settings.build_vllm_serve_args()
    assert settings.scheduling_policy == "priority"
    assert args[args.index("--scheduling-policy") + 1] == "priority"
    # 呼叫端（benchmark）要送 served name，而不是主機上的模型路徑
    assert settings.api_model_name == "Qwen/Qwen3-14B-FP8"
    assert instances[0].served_model_name == "Qwen/Qwen3-14B-FP8"
    assert args[args.index("--served-model-name") + 1] == "Qwen/Qwen3-14B-FP8"
    assert "--enable-chunked-prefill" in args
    assert "--long-prefill-token-threshold" in args
    assert args[args.index("--mamba-ssm-cache-dtype") + 1] == "float32"
    assert "--max-num-partial-prefills" not in args
    assert "--max-long-partial-prefills" not in args


def test_load_model_instances_rejects_auto_tool_choice_without_parser_at_load(
    tmp_path: Path, monkeypatch
) -> None:
    """第二個模型漏了 tool_call_parser 時，載入時就失敗，不能等啟動。"""
    monkeypatch.delenv("ENABLE_AUTO_TOOL_CHOICE", raising=False)
    monkeypatch.delenv("TOOL_CALL_PARSER", raising=False)
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_env(env_path)
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "first",
                    "served_model_name": "first-model",
                    "model_name": "first-model",
                    "api_port": 8103,
                },
                {
                    "alias": "second",
                    "served_model_name": "second-model",
                    "model_name": "second-model",
                    "api_port": 8104,
                    "enable_auto_tool_choice": True,
                },
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="TOOL_CALL_PARSER"):
        load_model_instances(base_env_file=env_path, models_json_file=models_path)


def test_litellm_generator_rejects_non_object_capabilities(tmp_path: Path) -> None:
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "bad",
                    "served_model_name": "bad-model",
                    "model_name": "bad-model",
                    "api_port": 8105,
                    "capabilities": ["not", "an", "object"],
                }
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="capabilities"):
        load_models(models_path)


def test_models_require_unique_served_model_names(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_env(env_path)
    models_path.write_text(
        json.dumps(
            [
                {"alias": "one", "served_model_name": "shared", "model_name": "one", "api_port": 8103},
                {"alias": "two", "served_model_name": "shared", "model_name": "two", "api_port": 8104},
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="served_model_name 重複"):
        load_model_instances(base_env_file=env_path, models_json_file=models_path)


def test_litellm_generator_matches_models_and_uses_env_references(tmp_path: Path) -> None:
    models_path = tmp_path / "models.json"
    output_path = tmp_path / "config.yaml"
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "public-model",
                    "legacy_aliases": [{"name": "old-public-model", "remove_after": "2099-01-01"}],
                    "served_model_name": "upstream-model",
                    "model_name": "./AImodels/model",
                    "api_port": 8103,
                    "litellm": {"rpm": 10},
                    "capabilities": {"chat": True},
                }
            ]
        ),
        encoding="utf-8",
    )
    generator = Path(__file__).resolve().parents[1] / "tools" / "generate_litellm_config.py"
    template = Path(__file__).resolve().parents[1] / "litellm" / "config.template.yaml"
    subprocess.run(
        [
            sys.executable,
            str(generator),
            "--models",
            str(models_path),
            "--template",
            str(template),
            "--output",
            str(output_path),
        ],
        check=True,
    )

    generated = output_path.read_text(encoding="utf-8")
    assert "model_name: public-model" in generated
    assert "model_name: old-public-model" in generated
    assert "model: hosted_vllm/upstream-model" in generated
    # 只有舊名稱帶正式名稱的標記，Campus 後端據此合併計算容量
    infos = {
        entry["model_name"]: entry["model_info"] for entry in yaml.safe_load(generated)["model_list"]
    }
    assert infos["old-public-model"]["campus_canonical_alias"] == "public-model"
    assert "campus_canonical_alias" not in infos["public-model"]
    assert "api_base: http://127.0.0.1:8103/v1" in generated
    assert "api_key: os.environ/VLLM_UPSTREAM_API_KEY" in generated
    assert "master_key: os.environ/LITELLM_MASTER_KEY" in generated
    assert "database_url:" not in generated


def test_litellm_generator_sets_parallel_limit_and_long_timeout(tmp_path: Path) -> None:
    """本機模型的同時處理數預設為 max_num_seqs；遠端預設 16；rpm 預設 20；逾時長於 relay 的 1800 秒。"""
    models_path = tmp_path / "models.json"
    output_path = tmp_path / "config.yaml"
    models_path.write_text(
        json.dumps(
            [
                {"alias": "local-default", "served_model_name": "a", "model_name": "a", "api_port": 8103, "max_num_seqs": 24},
                {
                    "alias": "local-override",
                    "served_model_name": "b",
                    "model_name": "b",
                    "api_port": 8104,
                    "max_num_seqs": 24,
                    "litellm": {"rpm": 10, "max_parallel_requests": 12},
                },
                {"alias": "local-unset", "served_model_name": "c", "model_name": "c", "api_port": 8105},
                {
                    "alias": "remote",
                    "deployment": "remote",
                    "served_model_name": "r",
                    "api_base": "http://192.0.2.20:8103/v1",
                    "api_key_env": "REMOTE_LAB_API_KEY",
                    "max_num_seqs": 99,
                },
            ]
        ),
        encoding="utf-8",
    )
    generator = Path(__file__).resolve().parents[1] / "tools" / "generate_litellm_config.py"
    template = Path(__file__).resolve().parents[1] / "litellm" / "config.template.yaml"
    subprocess.run(
        [sys.executable, str(generator), "--models", str(models_path), "--template", str(template), "--output", str(output_path)],
        check=True,
    )
    params = {
        entry["model_name"]: entry["litellm_params"]
        for entry in yaml.safe_load(output_path.read_text(encoding="utf-8"))["model_list"]
    }
    assert params["local-default"]["max_parallel_requests"] == 24
    assert params["local-override"]["max_parallel_requests"] == 12
    assert "max_parallel_requests" not in params["local-unset"]
    assert params["remote"]["max_parallel_requests"] == 16
    assert params["local-override"]["rpm"] == 10
    assert all(
        p["timeout"] == 1860 and p["rpm"] == 20
        for name, p in params.items()
        if name != "local-override"
    )


def test_litellm_generator_omits_rpm_when_false(tmp_path: Path) -> None:
    """rpm 填 false 代表不限制：rpm、同時處理數都不送，model_info 加標記；沒填預設 20、不加標記。"""
    models_path = tmp_path / "models.json"
    output_path = tmp_path / "config.yaml"
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "unlimited",
                    "served_model_name": "a",
                    "model_name": "a",
                    "api_port": 8103,
                    "max_num_seqs": 24,
                    "litellm": {"rpm": False},
                },
                {"alias": "default", "served_model_name": "b", "model_name": "b", "api_port": 8104},
            ]
        ),
        encoding="utf-8",
    )
    generator = Path(__file__).resolve().parents[1] / "tools" / "generate_litellm_config.py"
    template = Path(__file__).resolve().parents[1] / "litellm" / "config.template.yaml"
    subprocess.run(
        [sys.executable, str(generator), "--models", str(models_path), "--template", str(template), "--output", str(output_path)],
        check=True,
    )
    entries = {
        entry["model_name"]: entry
        for entry in yaml.safe_load(output_path.read_text(encoding="utf-8"))["model_list"]
    }
    unlimited = entries["unlimited"]
    assert "rpm" not in unlimited["litellm_params"]
    assert "max_parallel_requests" not in unlimited["litellm_params"]
    assert unlimited["model_info"]["campus_unlimited"] is True
    assert entries["default"]["litellm_params"]["rpm"] == 20
    assert "campus_unlimited" not in entries["default"]["model_info"]


@pytest.mark.parametrize(
    "model",
    [
        {"litellm": {"rpm": False, "max_parallel_requests": 8}},
        {"model_info": {"campus_unlimited": True}},
    ],
)
def test_litellm_generator_rejects_unlimited_misuse(tmp_path: Path, model: dict) -> None:
    """不限制只能用 rpm: false 表示，且不可同時設定同時處理數。"""
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps([{"alias": "one", "served_model_name": "one", "model_name": "one", "api_port": 8103, **model}]),
        encoding="utf-8",
    )
    generator = Path(__file__).resolve().parents[1] / "tools" / "generate_litellm_config.py"
    result = subprocess.run(
        [sys.executable, str(generator), "--models", str(models_path), "--output", str(tmp_path / "out.yaml")],
        capture_output=True,
    )
    assert result.returncode != 0
    assert "rpm: false" in result.stderr.decode("utf-8") or "rpm 為 false" in result.stderr.decode("utf-8")


def test_load_models_rejects_a_hand_written_canonical_marker(tmp_path: Path) -> None:
    """正式名稱的標記只由產生器依 legacy_aliases 寫入，自己填會把兩個模型的容量混在一起。"""
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "one",
                    "served_model_name": "one",
                    "model_name": "one",
                    "api_port": 8103,
                    "model_info": {"campus_canonical_alias": "other"},
                }
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="legacy_aliases"):
        load_models(models_path)


@pytest.mark.parametrize("rpm", [True, 0, "10"])
def test_litellm_generator_rejects_bad_rpm(tmp_path: Path, rpm: object) -> None:
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps([{"alias": "one", "served_model_name": "one", "model_name": "one", "api_port": 8103, "litellm": {"rpm": rpm}}]),
        encoding="utf-8",
    )
    generator = Path(__file__).resolve().parents[1] / "tools" / "generate_litellm_config.py"
    result = subprocess.run(
        [sys.executable, str(generator), "--models", str(models_path), "--output", str(tmp_path / "out.yaml")],
        capture_output=True,
    )
    assert result.returncode != 0
    assert "litellm.rpm" in result.stderr.decode("utf-8")


@pytest.mark.parametrize(
    "litellm",
    [
        {"rpm": 60, "max_parallel_request": 4},
        {"tpm": 1000},
        {"timeout": 60},
    ],
)
def test_litellm_generator_rejects_unknown_litellm_fields(tmp_path: Path, litellm: dict) -> None:
    """litellm 區塊只認 rpm 與 max_parallel_requests，拼錯或多餘欄位不可被無聲丟棄。"""
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "one",
                    "served_model_name": "one",
                    "model_name": "one",
                    "api_port": 8103,
                    "litellm": litellm,
                }
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="不支援的欄位") as excinfo:
        load_models(models_path)

    for field in litellm:
        if field not in {"rpm", "max_parallel_requests"}:
            assert field in str(excinfo.value)


def test_litellm_generator_rejects_bad_parallel_limit(tmp_path: Path) -> None:
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "one",
                    "served_model_name": "one",
                    "model_name": "one",
                    "api_port": 8103,
                    "litellm": {"max_parallel_requests": 0},
                }
            ]
        ),
        encoding="utf-8",
    )
    generator = Path(__file__).resolve().parents[1] / "tools" / "generate_litellm_config.py"
    result = subprocess.run(
        [sys.executable, str(generator), "--models", str(models_path), "--output", str(tmp_path / "out.yaml")],
        capture_output=True,
    )
    assert result.returncode != 0
    assert "max_parallel_requests" in result.stderr.decode("utf-8")


def test_litellm_generator_rejects_duplicate_public_aliases(tmp_path: Path) -> None:
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps(
            [
                {"alias": "one", "served_model_name": "one", "model_name": "one", "api_port": 8103},
                {"alias": "one", "served_model_name": "two", "model_name": "two", "api_port": 8104},
            ]
        ),
        encoding="utf-8",
    )
    generator = Path(__file__).resolve().parents[1] / "tools" / "generate_litellm_config.py"
    result = subprocess.run(
        [sys.executable, str(generator), "--models", str(models_path), "--output", str(tmp_path / "out.yaml")],
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "公開 alias 重複" in result.stderr


def test_litellm_generator_merges_model_info_over_chat_default(tmp_path: Path) -> None:
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "chat-model",
                    "served_model_name": "chat-model",
                    "model_name": "chat-model",
                    "api_port": 8103,
                    "capabilities": {"chat": True},
                },
                {
                    "alias": "embed-model",
                    "deployment": "remote",
                    "served_model_name": "embed-model",
                    "api_base": "http://192.0.2.22:8105/v1",
                    "capabilities": {"priority_scheduling": True},
                    "model_info": {
                        "mode": "embedding",
                        "supported_endpoints": ["/v1/embeddings"],
                        "enforce_supported_endpoints": True,
                    },
                },
            ]
        ),
        encoding="utf-8",
    )

    config = render_config(load_models(models_path), {}, "integration")
    infos = {item["model_name"]: item["model_info"] for item in config["model_list"]}

    assert infos["chat-model"] == {"mode": "chat", "capabilities": {"chat": True}}
    assert infos["embed-model"] == {
        "mode": "embedding",
        "capabilities": {"priority_scheduling": True},
        "supported_endpoints": ["/v1/embeddings"],
        "enforce_supported_endpoints": True,
    }


@pytest.mark.parametrize(
    ("model_info", "message"),
    [
        (["embedding"], "model_info 必須為物件"),
        ({"mode": ""}, "model_info.mode"),
        ({"capabilities": {"chat": False}}, "capabilities 請寫在頂層"),
    ],
)
def test_litellm_generator_rejects_invalid_model_info(
    tmp_path: Path, model_info: object, message: str
) -> None:
    models_path = tmp_path / "models.json"
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "bad",
                    "served_model_name": "bad-model",
                    "model_name": "bad-model",
                    "api_port": 8105,
                    "model_info": model_info,
                }
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=message):
        load_models(models_path)


def test_litellm_generator_reports_json_syntax_error_position(tmp_path: Path) -> None:
    models_path = tmp_path / "models.json"
    # capabilities 後面少逗號就接 model_info
    models_path.write_text(
        '[\n  {\n    "alias": "bad",\n    "capabilities": {"chat": true}\n'
        '    "model_info": {"mode": "embedding"}\n  }\n]\n',
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=r"第 5 行第 5 欄：Expecting ',' delimiter") as excinfo:
        load_models(models_path)
    assert "embedding" not in str(excinfo.value)


def test_cluster_mode_returns_the_engine_manager(monkeypatch) -> None:
    class FakeManager:
        def __init__(self, instances):
            self.instances = instances
            self.stopped = False

        def start_all(self, **kwargs):
            return None

        def print_status(self):
            return None

        def stop_all(self):
            self.stopped = True

    monkeypatch.setattr(launcher_main, "load_model_instances", lambda **kwargs: [object()])
    monkeypatch.setattr(launcher_main, "validate_cluster_resources", lambda instances: None)
    monkeypatch.setattr(launcher_main, "MultiModelEngineManager", FakeManager)

    manager = launcher_main.quick_start_cluster(
        base_env=".env.API",
        models_json="models.json",
        skip_check=True,
    )

    assert isinstance(manager, FakeManager)
    assert manager.stopped is False


def test_launcher_rejects_removed_gateway_mode(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "argv", ["main.py", "gateway"])

    with pytest.raises(SystemExit) as excinfo:
        launcher_main.main()

    assert excinfo.value.code == 2
    assert "LiteLLM" in capsys.readouterr().err


def test_launcher_still_accepts_legacy_gateway_flags(monkeypatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr(launcher_main, "_install_shutdown_handlers", lambda: None)
    monkeypatch.setattr(launcher_main, "_run_cluster_mode", calls.append)
    monkeypatch.setattr(
        sys,
        "argv",
        ["main.py", "cluster", "--no-gateway", "--gateway-ready-timeout", "30", "--base-env", ".env.API"],
    )

    launcher_main.main()

    assert len(calls) == 1
    assert calls[0].base_env == ".env.API"


def _write_local_env_with_fallbacks(path: Path) -> None:
    # 若漏填欄位被放行，MODEL_NAME／API_PORT 會讓載入看似成功。
    path.write_text(
        "API_HOST=127.0.0.1\nAPI_KEY=test-key\n"
        "HF_CACHE_DIR=/tmp/nonexistent-hf-cache\n"
        "MODEL_NAME=fallback-model\nAPI_PORT=8000",
        encoding="utf-8",
    )


@pytest.mark.parametrize("model_name", ["__MISSING__", "", "   ", 123, None])
def test_local_model_requires_model_name_even_when_base_env_has_fallback(
    tmp_path: Path, model_name: object
) -> None:
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_local_env_with_fallbacks(env_path)
    model: dict = {
        "alias": "gemma-x",
        "served_model_name": "gemma-x",
        "api_port": 8103,
    }
    if model_name != "__MISSING__":
        model["model_name"] = model_name
    models_path.write_text(json.dumps([model]), encoding="utf-8")

    with pytest.raises(ValueError, match="model_name"):
        load_model_instances(base_env_file=env_path, models_json_file=models_path)


@pytest.mark.parametrize(
    "api_port", ["__MISSING__", "8103", 8103.0, 0, 65536, True, None]
)
def test_local_model_requires_valid_api_port_even_when_base_env_has_fallback(
    tmp_path: Path, api_port: object
) -> None:
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_local_env_with_fallbacks(env_path)
    model: dict = {
        "alias": "gemma-x",
        "served_model_name": "gemma-x",
        "model_name": "gemma-x",
    }
    if api_port != "__MISSING__":
        model["api_port"] = api_port
    models_path.write_text(json.dumps([model]), encoding="utf-8")

    with pytest.raises(ValueError, match="api_port"):
        load_model_instances(base_env_file=env_path, models_json_file=models_path)


def test_null_fields_are_omitted_instead_of_becoming_none_string(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_env(env_path)
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "qwen",
                    "served_model_name": "qwen",
                    "model_name": "qwen-model",
                    "api_port": 8104,
                    "quantization": None,
                    "speculative_config": None,
                    "long_prefill_token_threshold": None,
                }
            ]
        ),
        encoding="utf-8",
    )

    settings = load_model_instances(
        base_env_file=env_path, models_json_file=models_path
    )[0].settings
    args = settings.build_vllm_serve_args()

    assert settings.quantization == ""
    assert settings.speculative_config == ""
    assert settings.long_prefill_token_threshold is None
    assert "--quantization" not in args
    assert "--long-prefill-token-threshold" not in args


def test_object_and_array_fields_are_serialized_as_json(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_env(env_path)
    limit_mm = {"image": 5, "video": 1}
    speculative = {"method": "ngram", "num_speculative_tokens": 2}
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "qwen",
                    "served_model_name": "qwen",
                    "model_name": "qwen-model",
                    "api_port": 8104,
                    "limit_mm_per_prompt": limit_mm,
                    "speculative_config": speculative,
                    "generation_config": ["vllm"],
                }
            ]
        ),
        encoding="utf-8",
    )

    settings = load_model_instances(
        base_env_file=env_path, models_json_file=models_path
    )[0].settings
    args = settings.build_vllm_serve_args()

    assert settings.limit_mm_per_prompt == json.dumps(limit_mm)
    assert settings.speculative_config == json.dumps(speculative)
    assert settings.generation_config == json.dumps(["vllm"])
    assert json.loads(args[args.index("--limit-mm-per-prompt") + 1]) == limit_mm
    assert json.loads(args[args.index("--speculative-config") + 1]) == speculative


@pytest.mark.parametrize("gpu_memory_utilization", ["__MISSING__", 0.95])
def test_cluster_check_allows_single_model_at_default_gpu_utilization(
    tmp_path: Path, monkeypatch, gpu_memory_utilization: object
) -> None:
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_env(env_path)
    model: dict = {
        "alias": "qwen",
        "served_model_name": "qwen",
        "model_name": "qwen-model",
        "api_port": 8104,
    }
    if gpu_memory_utilization != "__MISSING__":
        model["gpu_memory_utilization"] = gpu_memory_utilization
    models_path.write_text(json.dumps([model]), encoding="utf-8")
    monkeypatch.setenv("CLUSTER_GPU_UTIL_HARD_LIMIT", "0.95")

    instances = load_model_instances(base_env_file=env_path, models_json_file=models_path)

    assert instances[0].settings.gpu_memory_utilization == 0.95
    validate_cluster_resources(instances)


def test_cluster_check_allows_total_exactly_at_hard_limit(tmp_path: Path, monkeypatch) -> None:
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_env(env_path)
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "one",
                    "served_model_name": "one",
                    "model_name": "one",
                    "api_port": 8103,
                    "gpu_memory_utilization": 0.475,
                },
                {
                    "alias": "two",
                    "served_model_name": "two",
                    "model_name": "two",
                    "api_port": 8104,
                    "gpu_memory_utilization": 0.475,
                },
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLUSTER_GPU_UTIL_HARD_LIMIT", "0.95")

    instances = load_model_instances(base_env_file=env_path, models_json_file=models_path)

    validate_cluster_resources(instances)


def test_cluster_check_rejects_total_above_hard_limit(tmp_path: Path, monkeypatch) -> None:
    env_path = tmp_path / ".env"
    models_path = tmp_path / "models.json"
    _write_env(env_path)
    models_path.write_text(
        json.dumps(
            [
                {
                    "alias": "one",
                    "served_model_name": "one",
                    "model_name": "one",
                    "api_port": 8103,
                    "gpu_memory_utilization": 0.5,
                },
                {
                    "alias": "two",
                    "served_model_name": "two",
                    "model_name": "two",
                    "api_port": 8104,
                    "gpu_memory_utilization": 0.5,
                },
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLUSTER_GPU_UTIL_HARD_LIMIT", "0.95")

    instances = load_model_instances(base_env_file=env_path, models_json_file=models_path)

    with pytest.raises(ValueError, match="CLUSTER_GPU_UTIL_HARD_LIMIT"):
        validate_cluster_resources(instances)
