"""ShareGPT benchmark：預設打 LiteLLM、單模型目標沿用自己的設定與金鑰。"""

from __future__ import annotations

import asyncio
import http.client
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmark import _common, sharegpt_bench, sharegpt_dataset
from config.settings import Settings


@pytest.fixture
def no_litellm_env(monkeypatch, tmp_path: Path):
    for name in ("LITELLM_API_KEY", "AI_API_API_KEY", "LITELLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    # 讓「repo 根目錄 .env」指向空的暫存目錄，測試不受本機 .env 影響
    fake_root = tmp_path / "service"
    fake_root.mkdir()
    monkeypatch.setattr(sharegpt_bench, "PROJECT_ROOT", fake_root)
    # Benchmark target resolution must not read a developer or self-hosted
    # runner's real .env.API.  A clean, missing fixture path keeps these tests
    # deterministic while each case supplies only the settings it needs.
    monkeypatch.setattr(sharegpt_bench, "DEFAULT_BASE_ENV", fake_root / ".env.API")
    return tmp_path


def test_litellm_target_is_the_default_and_uses_litellm_key(monkeypatch, no_litellm_env, tmp_path: Path) -> None:
    # 不帶 --target 走 main()：預設值只存在 main() 的 argparse／`args.target or "litellm"`，
    # 直接呼叫 _resolve_noninteractive_target("litellm", ...) 驗不到預設值。
    # 若預設改成 "single"，這裡送出的 base_url／api_key／model 會跟著變，測試就會失敗。
    dataset_path = tmp_path / "data.json"
    dataset_path.write_text("[]", encoding="utf-8")
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")
    monkeypatch.setattr(sharegpt_bench, "_fetch_models", lambda base_url, api_key: ["gemma-4-31b", "qwen3-14b"])
    captured: dict = {}

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(successful_tests=1, failed_tests=0)

    monkeypatch.setattr(sharegpt_bench, "run_sharegpt_benchmark", fake_run)
    monkeypatch.setattr(sys, "argv", ["sharegpt_bench.py", str(dataset_path)])

    sharegpt_bench.main()

    assert captured["dataset_path"] == dataset_path
    assert captured["base_url"] == "http://127.0.0.1:4000/v1"
    assert captured["api_key"] == "sk-litellm"
    assert captured["model"] == "gemma-4-31b"


def test_legacy_gateway_target_means_litellm(monkeypatch, no_litellm_env) -> None:
    monkeypatch.setenv("AI_API_API_KEY", "sk-service")
    monkeypatch.setenv("LITELLM_BASE_URL", "http://gateway.example:4000")

    target, model = sharegpt_bench._resolve_noninteractive_target("gateway", "qwen3-14b", None)

    assert target.base_url == "http://gateway.example:4000/v1"
    assert target.api_key == "sk-service"
    assert model == "qwen3-14b"


def test_litellm_key_falls_back_to_repo_root_env(no_litellm_env) -> None:
    (no_litellm_env / ".env").write_text("AI_API_API_KEY=sk-from-root-env\n", encoding="utf-8")

    target = sharegpt_bench._resolve_target("litellm")

    assert target.api_key == "sk-from-root-env"


def test_litellm_target_without_key_fails_clearly(no_litellm_env) -> None:
    with pytest.raises(ValueError, match="LITELLM_API_KEY"):
        sharegpt_bench._resolve_target("litellm")


def test_load_bench_settings_ignores_tool_choice_conflict(monkeypatch, tmp_path: Path) -> None:
    """壓測只取併發／逾時等欄位，不因工具呼叫設定被擋；啟動用 Settings 仍要擋。"""
    monkeypatch.delenv("TOOL_CALL_PARSER", raising=False)
    # 連環境變數也寫 true：init 覆寫必須優先於 env 檔與環境變數。
    monkeypatch.setenv("ENABLE_AUTO_TOOL_CHOICE", "true")
    env_path = tmp_path / ".env.API"
    env_path.write_text(
        "ENABLE_AUTO_TOOL_CHOICE=true\n"
        "TOOL_CALL_PARSER=\n"
        "BENCH_CONCURRENCY=7\n"
        "BENCH_MAX_TOKENS=256\n"
        "REQUEST_TIMEOUT=123\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="TOOL_CALL_PARSER"):
        Settings(_env_file=str(env_path))

    settings = sharegpt_bench._load_bench_settings(env_path)

    assert settings.enable_auto_tool_choice is False
    assert settings.tool_call_parser == ""
    assert settings.bench_concurrency == 7
    assert settings.bench_max_tokens == 256
    assert settings.request_timeout == 123


def test_litellm_target_loads_bench_fields_despite_base_env_tool_choice_conflict(
    monkeypatch, no_litellm_env
) -> None:
    """共用 .env.API 開了自動工具選擇但解析器寫在 models.json 時，壓測仍能執行。"""
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")
    monkeypatch.delenv("TOOL_CALL_PARSER", raising=False)
    env_path = Path(sharegpt_bench.DEFAULT_BASE_ENV)
    env_path.write_text(
        "ENABLE_AUTO_TOOL_CHOICE=true\n"
        "TOOL_CALL_PARSER=\n"
        "BENCH_CONCURRENCY=7\n"
        "REQUEST_TIMEOUT=123\n",
        encoding="utf-8",
    )

    target = sharegpt_bench._resolve_target("litellm")

    assert target.api_key == "sk-litellm"
    assert target.base_url == "http://127.0.0.1:4000/v1"
    assert target.settings.enable_auto_tool_choice is False
    assert target.settings.bench_concurrency == 7
    assert target.settings.request_timeout == 123


def test_litellm_models_fall_back_to_models_json_aliases(monkeypatch, no_litellm_env) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")

    def unreachable(base_url, api_key):
        raise sharegpt_bench.URLError("connection refused")

    # fixture 把 PROJECT_ROOT 指到 no_litellm_env/service，預設 models.json 就在那裡
    (no_litellm_env / "service" / "models.json").write_text(
        '[{"alias": "remote-model", "deployment": "remote"}, {"alias": "local-model"}]',
        encoding="utf-8",
    )
    monkeypatch.setattr(sharegpt_bench, "_fetch_models", unreachable)

    target = sharegpt_bench._resolve_target("litellm")

    assert sharegpt_bench._list_litellm_models(target) == ["local-model", "remote-model"]


def test_litellm_fallback_without_chat_models_in_models_json_reports_actual_cause(
    monkeypatch, no_litellm_env
) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")

    def unreachable(base_url, api_key):
        raise sharegpt_bench.URLError("connection refused")

    (no_litellm_env / "service" / "models.json").write_text(
        json.dumps(
            [
                {
                    "alias": "BIRC-Embedding",
                    "model_info": {
                        "mode": "embedding",
                        "supported_endpoints": ["/v1/embeddings"],
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sharegpt_bench, "_fetch_models", unreachable)

    target = sharegpt_bench._resolve_target("litellm")

    with pytest.raises(ValueError, match="models.json 沒有可用的聊天模型") as excinfo:
        sharegpt_bench._list_litellm_models(target)
    assert "這把金鑰沒有可用的聊天模型" not in str(excinfo.value)


def test_models_json_aliases_include_remote_models(tmp_path: Path) -> None:
    models_json = tmp_path / "models.json"
    models_json.write_text(
        '[{"alias": "zeta", "deployment": "remote"}, {"alias": " alpha "}, {"served_model_name": "x"}]',
        encoding="utf-8",
    )

    assert sharegpt_bench._load_model_aliases_from_models_json(models_json) == ["alpha", "zeta"]


def test_single_target_sends_served_model_name(monkeypatch) -> None:
    settings = Settings(
        _env_file=None,
        api_host="0.0.0.0",
        api_port=8123,
        api_key="single-key",
        model_name="./AImodels/Qwen3-14B-FP8",
        served_model_name="qwen3-14b",
    )
    monkeypatch.setattr(sharegpt_bench, "_load_bench_settings", lambda env_file: settings)

    target, model = sharegpt_bench._resolve_noninteractive_target("single", None, None)

    assert target.base_url == "http://127.0.0.1:8123/v1"
    assert target.api_key == "single-key"
    assert model == "qwen3-14b"


def test_interactive_single_target_uses_its_own_key(monkeypatch) -> None:
    """選主服務時要用 .env.interface 的設定與金鑰，不能落回 .env.API。"""
    single = Settings(_env_file=None, api_key="single-key", served_model_name="qwen3-14b")
    api = Settings(_env_file=None, api_key="api-key")
    monkeypatch.setattr(
        sharegpt_bench,
        "_load_bench_settings",
        lambda env_file: single if env_file == sharegpt_bench.SINGLE_ENV_FILE else api,
    )
    answers = iter(["2", "", "10", "4"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    captured: dict = {}

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(successful_tests=1, failed_tests=0)

    monkeypatch.setattr(sharegpt_bench, "run_sharegpt_benchmark", fake_run)
    monkeypatch.setattr(sys, "argv", ["sharegpt_bench.py", "--interactive"])
    monkeypatch.setattr(sharegpt_bench.Path, "exists", lambda self: True)

    sharegpt_bench.main()

    assert captured["settings"] is single
    assert captured["api_key"] == "single-key"
    assert captured["model"] == "qwen3-14b"
    assert captured["num_samples"] == 10
    assert captured["concurrency"] == 4


def test_latency_stats_and_percentile() -> None:
    stats = _common.latency_stats([4.0, 1.0, 3.0, 2.0])

    assert stats["avg"] == 2.5
    assert stats["min"] == 1.0
    assert stats["max"] == 4.0
    assert stats["p50"] == 2.5
    assert _common.latency_stats([])["p99"] == 0.0


def test_stream_chat_collects_text_usage_and_ttft() -> None:
    def chunk(content=None, usage=None):
        choices = [SimpleNamespace(delta=SimpleNamespace(content=content))] if content is not None else []
        return SimpleNamespace(choices=choices, usage=usage)

    async def stream():
        for item in (
            chunk("Hel"),
            chunk("lo"),
            chunk(usage=SimpleNamespace(prompt_tokens=7, completion_tokens=2)),
        ):
            yield item

    recorded: dict = {}

    async def create(**kwargs):
        recorded.update(kwargs)
        return stream()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    outcome = asyncio.run(
        _common.stream_chat(client, "qwen3-14b", [{"role": "user", "content": "hi"}], 16, 0.0)
    )

    assert outcome.text == "Hello"
    assert (outcome.prompt_tokens, outcome.completion_tokens) == (7, 2)
    assert outcome.first_token_latency is not None
    assert recorded["temperature"] == 0.0
    assert recorded["stream_options"] == {"include_usage": True}


def _delta_chunk(delta_kwargs=None, usage=None):
    values = {
        "content": None,
        "reasoning": None,
        "reasoning_content": None,
        "tool_calls": None,
    }
    values.update(delta_kwargs or {})
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=SimpleNamespace(**values))], usage=usage
    )


def _run_stream_chat(chunks):
    async def stream():
        for item in chunks:
            yield item

    async def create(**kwargs):
        return stream()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    return asyncio.run(
        _common.stream_chat(client, "qwen3-14b", [{"role": "user", "content": "hi"}], 16, 0.0)
    )


def test_stream_chat_ttft_starts_at_first_reasoning_token() -> None:
    """推理模型先串流 reasoning 時，TTFT 要從第一個推理 token 算起，text 仍只收 content。"""
    outcome = _run_stream_chat(
        [
            _delta_chunk({"reasoning_content": "想一下"}),
            _delta_chunk({"reasoning_content": "再想一下"}),
            _delta_chunk({"content": "答"}),
            _delta_chunk(usage=SimpleNamespace(prompt_tokens=7, completion_tokens=12)),
        ]
    )

    assert outcome.text == "答"
    assert outcome.completion_tokens == 12
    assert outcome.first_token_latency is not None
    assert outcome.first_content_latency is not None
    assert outcome.first_content_latency >= outcome.first_token_latency


def test_stream_chat_reasoning_field_also_counts_as_first_token() -> None:
    outcome = _run_stream_chat([_delta_chunk({"reasoning": "thinking"})])

    assert outcome.text == ""
    assert outcome.first_token_latency is not None
    assert outcome.first_content_latency is None


def test_stream_chat_reasoning_only_stream_has_first_token_latency() -> None:
    """max_tokens 全用在推理、沒有回答 token 時，這筆仍要有 first_token_latency，
    否則下游 TTFT／TPOT 統計會把它排除。"""
    outcome = _run_stream_chat(
        [
            _delta_chunk({"reasoning_content": "推"}),
            _delta_chunk({"reasoning_content": "理"}),
            _delta_chunk(usage=SimpleNamespace(prompt_tokens=7, completion_tokens=900)),
        ]
    )

    assert outcome.text == ""
    assert outcome.completion_tokens == 900
    assert outcome.first_token_latency is not None
    assert outcome.first_content_latency is None


def test_stream_chat_tool_calls_count_as_first_token() -> None:
    outcome = _run_stream_chat(
        [
            _delta_chunk({"tool_calls": [SimpleNamespace(id="call-1", function=None)]}),
            _delta_chunk({"content": "完成"}),
        ]
    )

    assert outcome.text == "完成"
    assert outcome.first_token_latency is not None
    assert outcome.first_content_latency is not None
    assert outcome.first_content_latency >= outcome.first_token_latency


def test_from_json_skips_non_object_items(capsys, tmp_path: Path) -> None:
    dataset_path = tmp_path / "sharegpt.json"
    dataset_path.write_text(
        '[null, "oops", 42, '
        '{"id": "good-1", "conversations": [{"from": "human", "value": "hi"}, {"from": "gpt", "value": "hello"}]}, '
        '{"conversations": [{"from": "human", "value": "second"}]}]',
        encoding="utf-8",
    )

    dataset = sharegpt_dataset.ShareGPTDataset.from_json(dataset_path)

    assert [conv.id for conv in dataset.conversations] == ["good-1", "conv_4"]
    assert dataset.conversations[0].prompt == "hi"
    assert capsys.readouterr().out.count("[Warning]") == 3


def test_download_creates_parent_directory_and_leaves_no_partial_file(monkeypatch, tmp_path: Path) -> None:
    target = tmp_path / "test_datasets" / "sharegpt.json"

    def fake_retrieve(url, filename):
        Path(filename).write_text("[]", encoding="utf-8")

    monkeypatch.setattr("urllib.request.urlretrieve", fake_retrieve)

    assert sharegpt_dataset.download_sharegpt_dataset(target) == target
    assert target.read_text(encoding="utf-8") == "[]"
    assert list(target.parent.iterdir()) == [target]


def test_interrupted_download_does_not_leave_a_dataset_behind(monkeypatch, tmp_path: Path) -> None:
    target = tmp_path / "test_datasets" / "sharegpt.json"

    def broken_retrieve(url, filename):
        Path(filename).write_text("[{", encoding="utf-8")
        raise OSError("connection reset")

    monkeypatch.setattr("urllib.request.urlretrieve", broken_retrieve)

    with pytest.raises(OSError):
        sharegpt_dataset.download_sharegpt_dataset(target)
    assert not target.exists()
    assert list(target.parent.iterdir()) == []


# --- L-1638：連線在 getresponse()/read() 階段被切斷，也要退回 models.json ---


@pytest.mark.parametrize(
    "exc",
    [
        http.client.RemoteDisconnected("Remote end closed connection without response"),
        ConnectionResetError(104, "Connection reset by peer"),
        http.client.IncompleteRead(b'{"data": [', expected=32),
    ],
)
def test_litellm_models_fall_back_when_connection_drops_mid_response(
    monkeypatch, no_litellm_env, exc
) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")

    def dropped(base_url, api_key):
        raise exc

    (no_litellm_env / "service" / "models.json").write_text(
        '[{"alias": "chat-model", "capabilities": {"chat": true}}]',
        encoding="utf-8",
    )
    monkeypatch.setattr(sharegpt_bench, "_fetch_models", dropped)

    target = sharegpt_bench._resolve_target("litellm")

    assert sharegpt_bench._list_litellm_models(target) == ["chat-model"]


# --- L-877：不要選到 embedding / 非聊天模型 ---


def test_models_json_aliases_exclude_embedding_and_non_chat(tmp_path: Path) -> None:
    models_json = tmp_path / "models.json"
    models_json.write_text(
        json.dumps(
            [
                {
                    "alias": "BIRC-Embedding",
                    "capabilities": {"encoding_format": "float"},
                    "model_info": {"mode": "embedding", "supported_endpoints": ["/v1/embeddings"]},
                },
                {"alias": "no-chat", "capabilities": {"chat": False}},
                {"alias": "chat-model", "capabilities": {"chat": True}},
                {"alias": "plain-model"},
            ]
        ),
        encoding="utf-8",
    )

    assert sharegpt_bench._load_model_aliases_from_models_json(models_json) == [
        "chat-model",
        "plain-model",
    ]


def test_fetch_models_excludes_embedding_models(monkeypatch) -> None:
    class FakeResponse:
        def __init__(self, payload):
            self._body = json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._body

    def fake_urlopen(request, timeout=None):
        return FakeResponse(
            {
                "data": [
                    {
                        "id": "BIRC-Embedding",
                        "object": "model",
                        "created": 0,
                        "owned_by": "BIRC",
                        "mode": "embedding",
                        "supported_endpoints": ["/v1/embeddings"],
                    },
                    {
                        "id": "gemma-4-31b",
                        "object": "model",
                        "created": 0,
                        "owned_by": "BIRC",
                        "mode": "chat",
                        "supported_endpoints": ["/v1/chat/completions"],
                    },
                    {"id": "plain-model", "object": "model", "created": 0, "owned_by": "BIRC"},
                ]
            }
        )

    monkeypatch.setattr(sharegpt_bench, "urlopen", fake_urlopen)

    assert sharegpt_bench._fetch_models("http://gateway.example/v1", "key") == [
        "gemma-4-31b",
        "plain-model",
    ]


def test_resolve_noninteractive_target_excludes_embedding_via_models_json_when_models_has_no_mode(
    monkeypatch, no_litellm_env
) -> None:
    """舊版 LiteLLM /models 只有 id/object/created/owned_by，沒帶 --model
    時要靠 models.json 排除 BIRC-Embedding，選到聊天模型。"""
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")
    monkeypatch.setenv("LITELLM_BASE_URL", "http://gateway.example:4000")

    class FakeResponse:
        def __init__(self, payload):
            self._body = json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._body

    def fake_urlopen(request, timeout=None):
        return FakeResponse(
            {
                "data": [
                    {
                        "id": "BIRC-Embedding",
                        "object": "model",
                        "created": 0,
                        "owned_by": "BIRC",
                    },
                    {
                        "id": "gemma-4-31b",
                        "object": "model",
                        "created": 0,
                        "owned_by": "BIRC",
                    },
                ]
            }
        )

    (no_litellm_env / "service" / "models.json").write_text(
        json.dumps(
            [
                {
                    "alias": "BIRC-Embedding",
                    "capabilities": {"encoding_format": "float"},
                    "model_info": {
                        "mode": "embedding",
                        "supported_endpoints": ["/v1/embeddings"],
                    },
                },
                {"alias": "gemma-4-31b", "capabilities": {"chat": True}},
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sharegpt_bench, "urlopen", fake_urlopen)

    target, model = sharegpt_bench._resolve_noninteractive_target("litellm", None, None)

    assert target.base_url == "http://gateway.example:4000/v1"
    assert model == "gemma-4-31b"


def test_list_litellm_models_skips_models_json_check_when_file_missing(
    monkeypatch, no_litellm_env, capsys
) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")
    monkeypatch.setattr(
        sharegpt_bench, "_fetch_models", lambda base_url, api_key: ["BIRC-Embedding", "chat-model"]
    )

    target = sharegpt_bench._resolve_target("litellm")

    assert sharegpt_bench._list_litellm_models(target) == ["BIRC-Embedding", "chat-model"]
    assert "找不到 models.json" in capsys.readouterr().out


def test_list_litellm_models_propagates_models_json_format_error(
    monkeypatch, no_litellm_env
) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")
    monkeypatch.setattr(
        sharegpt_bench, "_fetch_models", lambda base_url, api_key: ["BIRC-Embedding", "chat-model"]
    )
    (no_litellm_env / "service" / "models.json").write_text('{"alias": "chat-model"}', encoding="utf-8")

    target = sharegpt_bench._resolve_target("litellm")

    with pytest.raises(ValueError, match="models.json"):
        sharegpt_bench._list_litellm_models(target)


# --- L-1639：空清單不能落回 .env 的本機模型路徑 ---


def test_litellm_empty_models_list_raises(monkeypatch, no_litellm_env) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")
    monkeypatch.setattr(sharegpt_bench, "_fetch_models", lambda base_url, api_key: [])
    (no_litellm_env / "service" / "models.json").write_text("[]", encoding="utf-8")

    target = sharegpt_bench._resolve_target("litellm")

    with pytest.raises(ValueError, match=r"--model"):
        sharegpt_bench._list_litellm_models(target)
    with pytest.raises(ValueError, match=r"--model"):
        sharegpt_bench._resolve_noninteractive_target("litellm", None, None)


def test_litellm_empty_models_list_raises_even_when_models_json_has_chat_models(
    monkeypatch, no_litellm_env
) -> None:
    """/models 成功但回空清單時不可改用 models.json 補模型。"""
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")
    monkeypatch.setattr(sharegpt_bench, "_fetch_models", lambda base_url, api_key: [])
    (no_litellm_env / "service" / "models.json").write_text(
        '[{"alias": "chat-model", "capabilities": {"chat": true}}]',
        encoding="utf-8",
    )

    target = sharegpt_bench._resolve_target("litellm")

    with pytest.raises(ValueError, match="可用的聊天模型"):
        sharegpt_bench._list_litellm_models(target)
    with pytest.raises(ValueError, match="可用的聊天模型"):
        sharegpt_bench._resolve_noninteractive_target("litellm", None, None)


def test_resolve_noninteractive_target_propagates_list_error(monkeypatch, no_litellm_env) -> None:
    monkeypatch.setenv("LITELLM_API_KEY", "sk-litellm")

    def raise_no_chat_models(target):
        raise ValueError("這把金鑰沒有可用的聊天模型，請檢查金鑰權限或 LiteLLM 設定，或用 --model 指定")

    monkeypatch.setattr(sharegpt_bench, "_list_litellm_models", raise_no_chat_models)

    with pytest.raises(ValueError, match=r"--model"):
        sharegpt_bench._resolve_noninteractive_target("litellm", None, None)


# --- L-1640 / L-878：_send_sharegpt_request 的延遲與錯誤分類 ---


def _conversation() -> sharegpt_dataset.ShareGPTConversation:
    return sharegpt_dataset.ShareGPTConversation(
        id="conv-1",
        conversations=[{"from": "human", "value": "hi"}, {"from": "gpt", "value": "hello"}],
    )


def _outcome() -> _common.StreamOutcome:
    return _common.StreamOutcome(
        latency=0.1,
        first_token_latency=0.01,
        prompt_tokens=3,
        completion_tokens=2,
        text="hello",
    )


def _run_send(monkeypatch, stream_chat, max_retries=2):
    """跑一次 _send_sharegpt_request，並記錄 asyncio.sleep 的呼叫。"""
    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(sharegpt_bench, "stream_chat", stream_chat)
    monkeypatch.setattr(sharegpt_bench.asyncio, "sleep", fake_sleep)
    result = asyncio.run(
        sharegpt_bench._send_sharegpt_request(
            SimpleNamespace(),
            "chat-model",
            _conversation(),
            16,
            0.0,
            asyncio.Semaphore(1),
            max_retries=max_retries,
        )
    )
    return result, sleeps


def test_send_request_has_no_artificial_sleep_on_success(monkeypatch) -> None:
    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        return _outcome()

    result, sleeps = _run_send(monkeypatch, fake_stream_chat)

    assert result.success
    assert sleeps == []


def test_send_request_does_not_retry_authentication_error(monkeypatch) -> None:
    calls = 0

    class AuthenticationError(Exception):
        status_code = 401

        def __str__(self):
            return "Error code: 401 - {'error': 'invalid api key'}"

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        nonlocal calls
        calls += 1
        raise AuthenticationError()

    result, sleeps = _run_send(monkeypatch, fake_stream_chat)

    assert calls == 1
    assert sleeps == []
    assert not result.success
    assert result.error_kind == "Authentication Error"


def test_send_request_does_not_retry_client_error(monkeypatch) -> None:
    calls = 0

    class BadRequestError(Exception):
        status_code = 400

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        nonlocal calls
        calls += 1
        raise BadRequestError("Error code: 400 - prompt too long")

    result, _sleeps = _run_send(monkeypatch, fake_stream_chat)

    assert calls == 1
    assert not result.success
    assert result.error_kind == "Client Error"


def test_send_request_classifies_api_timeout_as_timeout_and_retries(monkeypatch) -> None:
    class APITimeoutError(Exception):
        def __str__(self):
            return "Request timed out."

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        raise APITimeoutError()

    result, sleeps = _run_send(monkeypatch, fake_stream_chat, max_retries=1)

    assert not result.success
    assert result.error_kind == "Timeout"
    assert sleeps == [1.0]


def test_send_request_does_not_retry_enginecore_error_with_status_500(monkeypatch) -> None:
    calls = 0

    class ServerError(Exception):
        status_code = 500

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        nonlocal calls
        calls += 1
        raise ServerError("Error code: 500 - EngineCore failure")

    result, sleeps = _run_send(monkeypatch, fake_stream_chat)

    assert calls == 1
    assert sleeps == []
    assert not result.success
    assert result.error_kind == "EngineCore Error"


def test_send_request_retries_general_server_error(monkeypatch) -> None:
    class ServerError(Exception):
        status_code = 500

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        raise ServerError("Error code: 500 - internal error")

    result, sleeps = _run_send(monkeypatch, fake_stream_chat, max_retries=1)

    assert not result.success
    assert result.error_kind == "Server Error"
    assert sleeps == [1.0]


def test_send_request_classifies_httpx_read_timeout_as_timeout_and_retries(monkeypatch) -> None:
    import httpx

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        raise httpx.ReadTimeout("timed out")

    result, sleeps = _run_send(monkeypatch, fake_stream_chat, max_retries=1)

    assert not result.success
    assert result.error_kind == "Timeout"
    assert sleeps == [1.0]


def test_send_request_classifies_httpx_transport_error_as_connection_error_and_retries(
    monkeypatch,
) -> None:
    import httpx

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        raise httpx.RemoteProtocolError("server closed connection")

    result, sleeps = _run_send(monkeypatch, fake_stream_chat, max_retries=1)

    assert not result.success
    assert result.error_kind == "Connection Error"
    assert sleeps == [1.0]


def test_send_request_retries_rate_limit_then_succeeds(monkeypatch) -> None:
    calls = 0

    class RateLimitError(Exception):
        status_code = 429

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RateLimitError("rate limited")
        return _outcome()

    result, sleeps = _run_send(monkeypatch, fake_stream_chat)

    assert result.success
    assert calls == 2
    assert sleeps == [1.0]


def test_count_error_types_uses_error_kind_not_message_text() -> None:
    results = [
        sharegpt_bench.ShareGPTTestResult(
            conversation_id="1",
            prompt="hi",
            success=False,
            latency=0.1,
            first_token_latency=None,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            response_text="",
            error="Request timed out.",
            error_kind="Timeout",
        ),
        sharegpt_bench.ShareGPTTestResult(
            conversation_id="2",
            prompt="hi",
            success=False,
            latency=0.1,
            first_token_latency=None,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            response_text="",
            error="something timeout-ish but unclassified",
        ),
    ]

    assert sharegpt_bench._count_error_types(results) == {"Timeout": 1, "Other Error": 1}


# --- M-378 / L-1641：SDK 重試關閉、loopback 不走代理、嘗試與 429 統計 ---


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:4000/v1",
        "http://127.5.6.7:8000/v1",
        "http://localhost:4000/v1",
        "http://[::1]:4000/v1",
    ],
)
def test_is_loopback_url_accepts_loopback_hosts(url) -> None:
    assert sharegpt_bench._is_loopback_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:8000/v1",
        "http://192.168.1.10:8000/v1",
        "http://gateway.example:4000/v1",
        "",
        "not-a-url",
    ],
)
def test_is_loopback_url_rejects_non_loopback_hosts(url) -> None:
    assert not sharegpt_bench._is_loopback_url(url)


def test_create_openai_client_disables_sdk_retries_and_bypasses_proxy_on_loopback(
    monkeypatch,
) -> None:
    recorded: dict = {}

    class FakeDefaultAsyncHttpxClient:
        def __init__(self, **kwargs):
            recorded["http_client_kwargs"] = kwargs
            recorded["http_client"] = self

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            recorded["client_kwargs"] = kwargs

    monkeypatch.setitem(
        sys.modules,
        "openai",
        SimpleNamespace(
            AsyncOpenAI=FakeAsyncOpenAI,
            DefaultAsyncHttpxClient=FakeDefaultAsyncHttpxClient,
        ),
    )

    client = sharegpt_bench._create_openai_client("http://127.0.0.1:4000/v1", "key", 30)

    assert isinstance(client, FakeAsyncOpenAI)
    assert recorded["client_kwargs"]["max_retries"] == 0
    assert recorded["client_kwargs"]["base_url"] == "http://127.0.0.1:4000/v1"
    assert recorded["client_kwargs"]["api_key"] == "key"
    assert recorded["client_kwargs"]["timeout"] == 30
    # loopback 要用 SDK 的 DefaultAsyncHttpxClient（保留 1000／keepalive 100
    # 與 follow_redirects），只關代理、不傳 limits 縮小連線池。
    assert isinstance(recorded["client_kwargs"]["http_client"], FakeDefaultAsyncHttpxClient)
    assert recorded["client_kwargs"]["http_client"] is recorded["http_client"]
    assert recorded["http_client_kwargs"] == {"trust_env": False, "timeout": 30}
    assert "limits" not in recorded["http_client_kwargs"]


def test_create_openai_client_disables_sdk_retries_without_custom_http_client(
    monkeypatch,
) -> None:
    recorded: dict = {}

    class FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            recorded.update(kwargs)

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(AsyncOpenAI=FakeAsyncOpenAI))

    sharegpt_bench._create_openai_client("http://gateway.example:4000/v1", "key", 30)

    assert recorded["max_retries"] == 0
    assert "http_client" not in recorded


def test_fetch_models_uses_no_proxy_opener_on_loopback(monkeypatch) -> None:
    class FakeResponse:
        def __init__(self, payload):
            self._body = json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._body

    class FakeOpener:
        def open(self, request, timeout=None):
            return FakeResponse({"data": [{"id": "chat-model"}]})

    handlers: list = []

    def fake_build_opener(*handler_args):
        handlers.extend(handler_args)
        return FakeOpener()

    monkeypatch.setattr(sharegpt_bench, "build_opener", fake_build_opener)
    monkeypatch.setattr(
        sharegpt_bench,
        "urlopen",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("loopback 請求不該走 urlopen")
        ),
    )

    assert sharegpt_bench._fetch_models("http://127.0.0.1:4000/v1", "key") == ["chat-model"]
    assert len(handlers) == 1
    assert isinstance(handlers[0], sharegpt_bench.ProxyHandler)
    assert handlers[0].proxies == {}


def test_fetch_models_uses_urlopen_for_non_loopback(monkeypatch) -> None:
    class FakeResponse:
        def __init__(self, payload):
            self._body = json.dumps(payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self._body

    monkeypatch.setattr(
        sharegpt_bench,
        "build_opener",
        lambda *args: (_ for _ in ()).throw(AssertionError("非 loopback 不該建 opener")),
    )
    monkeypatch.setattr(
        sharegpt_bench,
        "urlopen",
        lambda request, timeout=None: FakeResponse({"data": [{"id": "chat-model"}]}),
    )

    assert sharegpt_bench._fetch_models("http://gateway.example/v1", "key") == ["chat-model"]


def test_send_request_records_single_attempt_on_first_success(monkeypatch) -> None:
    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        return _outcome()

    result, _sleeps = _run_send(monkeypatch, fake_stream_chat)

    assert result.success
    assert result.attempts == 1
    assert result.rate_limited_attempts == 0


def test_send_request_records_attempts_and_429_after_retry_success(monkeypatch) -> None:
    calls = 0

    class RateLimitError(Exception):
        status_code = 429

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RateLimitError("rate limited")
        return _outcome()

    result, _sleeps = _run_send(monkeypatch, fake_stream_chat)

    assert result.success
    assert result.attempts == 2
    assert result.rate_limited_attempts == 1


def test_send_request_records_attempts_and_429_on_final_failure(monkeypatch) -> None:
    class RateLimitError(Exception):
        status_code = 429

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        raise RateLimitError("rate limited")

    result, _sleeps = _run_send(monkeypatch, fake_stream_chat, max_retries=1)

    assert not result.success
    assert result.error_kind == "Rate Limit"
    assert result.attempts == 2
    assert result.rate_limited_attempts == 2


# --- L-1642：要求樣本數大於資料集時，報告寫實際採用的筆數 ---


def test_run_sharegpt_benchmark_reports_actual_sample_size_when_request_exceeds_dataset(
    monkeypatch,
) -> None:
    dataset = sharegpt_dataset.ShareGPTDataset(
        conversations=[
            _conversation(),
            sharegpt_dataset.ShareGPTConversation(
                id="conv-2",
                conversations=[{"from": "human", "value": "second"}, {"from": "gpt", "value": "ok"}],
            ),
        ],
        name="tiny",
    )

    class FakeClient:
        async def close(self):
            pass

    async def fake_stream_chat(client, model, messages, max_tokens, temperature):
        return _outcome()

    monkeypatch.setattr(sharegpt_bench, "load_sharegpt_dataset", lambda path: dataset)
    monkeypatch.setattr(
        sharegpt_bench, "_create_openai_client", lambda base_url, api_key, timeout: FakeClient()
    )
    monkeypatch.setattr(sharegpt_bench, "stream_chat", fake_stream_chat)

    report = asyncio.run(
        sharegpt_bench.run_sharegpt_benchmark(
            dataset_path="tiny.json",
            settings=Settings(_env_file=None, bench_concurrency=1, bench_max_tokens=16),
            model="chat-model",
            base_url="http://127.0.0.1:4000/v1",
            api_key="key",
            num_samples=5000,
            concurrency=1,
            max_tokens=16,
            save_report=False,
            seed=42,
        )
    )

    assert report.sample_size == 2
    assert report.total_tests == 2
    assert report.successful_tests == 2
    assert report.total_attempts == 2
    assert report.total_rate_limited_attempts == 0
    assert all(result.attempts == 1 for result in report.results)


def test_save_json_includes_attempt_and_rate_limit_counts(tmp_path: Path) -> None:
    report = sharegpt_bench.ShareGPTBenchmarkReport(
        model_name="chat-model",
        timestamp="2026-12-24T00:00:00",
        dataset_name="tiny",
        total_tests=1,
        sample_size=1,
        concurrency=1,
        successful_tests=1,
        total_attempts=2,
        total_rate_limited_attempts=1,
        results=[
            sharegpt_bench.ShareGPTTestResult(
                conversation_id="conv-1",
                prompt="hi",
                success=True,
                latency=0.1,
                first_token_latency=0.01,
                prompt_tokens=3,
                completion_tokens=2,
                total_tokens=5,
                response_text="hello",
                attempts=2,
                rate_limited_attempts=1,
            )
        ],
    )

    data = json.loads(Path(report.save_json(str(tmp_path))).read_text(encoding="utf-8"))

    assert data["summary"]["total_attempts"] == 2
    assert data["summary"]["total_rate_limited_attempts"] == 1
    assert data["details"][0]["attempts"] == 2
    assert data["details"][0]["rate_limited_attempts"] == 1


# --- L-1643 / L-879：main() 的參數判斷與全部失敗的退出碼 ---


def _stub_main_run(monkeypatch, captured, successful_tests=1, failed_tests=0):
    settings = Settings(_env_file=None, api_key="key", served_model_name="chat-model")
    target = SimpleNamespace(
        settings=settings, base_url="http://127.0.0.1:4000/v1", api_key="key"
    )

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(successful_tests=successful_tests, failed_tests=failed_tests)

    monkeypatch.setattr(
        sharegpt_bench, "_resolve_noninteractive_target", lambda **kwargs: (target, "chat-model")
    )
    monkeypatch.setattr(sharegpt_bench, "run_sharegpt_benchmark", fake_run)
    monkeypatch.setattr(sharegpt_bench.Path, "exists", lambda self: True)


def test_main_flags_without_dataset_use_default_dataset(monkeypatch) -> None:
    captured: dict = {}
    _stub_main_run(monkeypatch, captured)
    monkeypatch.setattr(
        sharegpt_bench,
        "collect_interactive_config",
        lambda: (_ for _ in ()).throw(AssertionError("有旗標時不該進互動模式")),
    )
    monkeypatch.setattr(
        sys, "argv", ["sharegpt_bench.py", "--target", "single", "-n", "100", "--no-save"]
    )

    sharegpt_bench.main()

    assert captured["dataset_path"] == Path(sharegpt_bench.DEFAULT_DATASET)
    assert captured["num_samples"] == 100
    assert captured["save_report"] is False
    assert captured["temperature"] == 0.7
    assert captured["seed"] == 42


def test_main_interactive_with_other_flags_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(sys, "argv", ["sharegpt_bench.py", "--interactive", "-n", "100"])

    with pytest.raises(SystemExit) as excinfo:
        sharegpt_bench.main()

    assert excinfo.value.code == 2


def test_main_no_arguments_enters_interactive_mode(monkeypatch) -> None:
    captured: dict = {}

    async def fake_run(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(successful_tests=1, failed_tests=0)

    monkeypatch.setattr(
        sharegpt_bench,
        "collect_interactive_config",
        lambda: SimpleNamespace(
            dataset_path="interactive.json",
            settings=Settings(_env_file=None, api_key="key"),
            model="chat-model",
            base_url="http://127.0.0.1:4000/v1",
            api_key="key",
            num_samples=10,
            concurrency=2,
            max_tokens=16,
            temperature=0.7,
            seed=42,
            save_report=True,
        ),
    )
    monkeypatch.setattr(sharegpt_bench, "run_sharegpt_benchmark", fake_run)
    monkeypatch.setattr(sharegpt_bench.Path, "exists", lambda self: True)
    monkeypatch.setattr(sys, "argv", ["sharegpt_bench.py"])

    sharegpt_bench.main()

    assert captured["dataset_path"] == Path("interactive.json")
    assert captured["num_samples"] == 10


def test_main_exits_nonzero_when_all_tests_fail(monkeypatch) -> None:
    captured: dict = {}
    _stub_main_run(monkeypatch, captured, successful_tests=0, failed_tests=2)
    monkeypatch.setattr(sys, "argv", ["sharegpt_bench.py", "dataset.json"])

    with pytest.raises(SystemExit) as excinfo:
        sharegpt_bench.main()

    assert excinfo.value.code == 1
    assert captured  # 報告流程仍執行完畢才結束


def test_main_returns_normally_when_some_tests_succeed(monkeypatch) -> None:
    captured: dict = {}
    _stub_main_run(monkeypatch, captured, successful_tests=1, failed_tests=1)
    monkeypatch.setattr(sys, "argv", ["sharegpt_bench.py", "dataset.json"])

    sharegpt_bench.main()

    assert captured["dataset_path"] == Path("dataset.json")
