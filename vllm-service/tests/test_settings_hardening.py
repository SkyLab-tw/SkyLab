"""設定檔防呆回歸測試：缺檔不默默用預設值、空金鑰／範例金鑰擋下、
不完整 snapshot 不當完整快取、API_KEY 不進命令列。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from config.settings import Settings, get_settings


@pytest.fixture(autouse=True)
def _clean_relevant_env(monkeypatch):
    """避免本機環境變數污染設定；inject_env_vars 的副作用結束後還原。"""
    for name in (
        "API_KEY",
        "API_HOST",
        "MODEL_NAME",
        "HF_CACHE_DIR",
        "SERVED_MODEL_NAME",
        "VLLM_SERVICE_ENV_FILE",
        "ENABLE_AUTO_TOOL_CHOICE",
        "TOOL_CALL_PARSER",
        "HF_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


# ---------------------------------------------------------------------------
# L-1644：env 檔不存在時不報錯，悄悄改用內建預設值
# ---------------------------------------------------------------------------


def test_get_settings_rejects_missing_env_file(tmp_path: Path) -> None:
    missing = tmp_path / ".env.interface"

    with pytest.raises(FileNotFoundError) as excinfo:
        get_settings(missing)

    assert str(missing) in str(excinfo.value)


def test_get_settings_loads_existing_env_file(tmp_path: Path) -> None:
    env_path = tmp_path / ".env.interface"
    env_path.write_text(
        "\n".join(
            [
                "API_HOST=127.0.0.1",
                "API_KEY=test-key",
                "MODEL_NAME=org/model",
                f"HF_CACHE_DIR={tmp_path / 'hf-cache'}",
            ]
        ),
        encoding="utf-8",
    )

    settings = get_settings(env_path)

    assert settings.api_key == "test-key"
    assert settings.model_name == "org/model"


# ---------------------------------------------------------------------------
# L-1645：API_KEY 留空或對外監聽仍用範例金鑰
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("blank", ["", "   ", "\t"])
def test_blank_api_key_is_rejected(blank: str) -> None:
    with pytest.raises(ValueError, match="API_KEY"):
        Settings(_env_file=None, api_key=blank)


def test_api_key_is_stripped() -> None:
    assert Settings(_env_file=None, api_key="  real-key  ").api_key == "real-key"


def test_empty_api_key_in_env_file_is_rejected(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("API_KEY=\nAPI_HOST=127.0.0.1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="API_KEY"):
        Settings(_env_file=str(env_path))


@pytest.mark.parametrize(
    "host,key",
    [
        ("0.0.0.0", "change-me"),
        ("0.0.0.0", "vllm-secret-key-change-me"),
        ("::", "change-me"),
        ("192.0.2.10", "change-me"),
        ("example.com", "vllm-secret-key-change-me"),
    ],
)
def test_placeholder_api_key_rejected_on_public_host(host: str, key: str) -> None:
    with pytest.raises(ValueError, match="API_KEY"):
        Settings(_env_file=None, api_host=host, api_key=key)


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "127.0.0.2"])
def test_placeholder_api_key_allowed_on_loopback(host: str) -> None:
    settings = Settings(_env_file=None, api_host=host, api_key="change-me")
    assert settings.api_host == host


def test_real_api_key_allowed_on_public_host() -> None:
    settings = Settings(_env_file=None, api_host="0.0.0.0", api_key="real-secret")
    assert settings.api_key == "real-secret"


# ---------------------------------------------------------------------------
# M-379：不完整的 HF snapshot 被當成完整的本機模型
# ---------------------------------------------------------------------------


def _settings_for_cache(
    cache_dir: Path, hf_hub_offline: int = 0
) -> Settings:
    return Settings(
        _env_file=None,
        model_name="org/model",
        hf_cache_dir=str(cache_dir),
        api_key="test-key",
        hf_hub_offline=hf_hub_offline,
    )


def _make_snapshot(
    cache_dir: Path,
    revision: str,
    files: dict[str, str],
    mtime: float | None = None,
) -> Path:
    root = cache_dir / "models--org--model" / "snapshots" / revision
    root.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    if mtime is not None:
        os.utime(root, (mtime, mtime))
    return root


def _index_json(*shards: str) -> str:
    # 每個分片放兩個張量：去重後的分片數少於張量數是正常情況，
    # 完整性判斷不可拿兩者相等當條件。
    weight_map: dict[str, str] = {}
    for i, shard in enumerate(shards):
        weight_map[f"layer.{i}"] = shard
        weight_map[f"layer.{i}.alt"] = shard
    return json.dumps(
        {
            "metadata": {"total_size": 1},
            "weight_map": weight_map,
        }
    )


def test_complete_snapshot_with_index_is_used(tmp_path: Path) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model-00002-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _index_json(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == str(snapshot)


def test_snapshot_missing_a_shard_falls_back_to_model_name(tmp_path: Path) -> None:
    _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _index_json(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == "org/model"


def test_incomplete_blob_makes_snapshot_unusable(tmp_path: Path) -> None:
    _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model.safetensors": "weights",
        },
    )
    blobs = tmp_path / "models--org--model" / "blobs"
    blobs.mkdir(parents=True)
    (blobs / "deadbeef.incomplete").write_text("partial", encoding="utf-8")

    assert _settings_for_cache(tmp_path).resolved_model_path == "org/model"


def test_snapshot_without_any_weight_file_falls_back(tmp_path: Path) -> None:
    _make_snapshot(tmp_path, "abc123", {"config.json": "{}"})

    assert _settings_for_cache(tmp_path).resolved_model_path == "org/model"


def test_older_complete_snapshot_wins_over_newer_incomplete(tmp_path: Path) -> None:
    older = _make_snapshot(
        tmp_path,
        "older",
        {"config.json": "{}", "model.safetensors": "weights"},
        mtime=1_000.0,
    )
    _make_snapshot(
        tmp_path,
        "newer",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _index_json(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
        mtime=2_000.0,
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == str(older)


def test_incomplete_snapshot_is_not_cached(tmp_path: Path) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _index_json(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
    )
    settings = _settings_for_cache(tmp_path)
    assert settings.resolved_model_path == "org/model"

    # 下載補齊後，同一個設定物件下次存取應改用本機 snapshot。
    (snapshot / "model-00002-of-00002.safetensors").write_text(
        "weights", encoding="utf-8"
    )
    assert settings.resolved_model_path == str(snapshot)


def _add_incomplete_blob(cache_dir: Path, name: str = "x.abcd1234.incomplete") -> None:
    blobs = cache_dir / "models--org--model" / "blobs"
    blobs.mkdir(parents=True, exist_ok=True)
    (blobs / name).write_text("partial", encoding="utf-8")


def test_shard_numbering_without_index_missing_shard_falls_back(
    tmp_path: Path,
) -> None:
    _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00005.safetensors": "weights",
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == "org/model"


def test_complete_shard_numbering_without_index_is_used(tmp_path: Path) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00003.safetensors": "weights",
            "model-00002-of-00003.safetensors": "weights",
            "model-00003-of-00003.safetensors": "weights",
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == str(snapshot)


def test_bin_index_missing_shard_falls_back(tmp_path: Path) -> None:
    _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "pytorch_model-00001-of-00002.bin": "weights",
            "pytorch_model.bin.index.json": _index_json(
                "pytorch_model-00001-of-00002.bin",
                "pytorch_model-00002-of-00002.bin",
            ),
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == "org/model"


def test_complete_bin_index_is_used(tmp_path: Path) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "pytorch_model-00001-of-00002.bin": "weights",
            "pytorch_model-00002-of-00002.bin": "weights",
            "pytorch_model.bin.index.json": _index_json(
                "pytorch_model-00001-of-00002.bin",
                "pytorch_model-00002-of-00002.bin",
            ),
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == str(snapshot)


def test_index_with_non_string_shard_falls_back(tmp_path: Path) -> None:
    _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model.safetensors": "weights",
            "model.safetensors.index.json": json.dumps(
                {
                    "metadata": {"total_size": 1},
                    "weight_map": {
                        "layer.0": "model.safetensors",
                        "layer.1": 123,
                    },
                }
            ),
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == "org/model"


def test_index_complete_with_stale_incomplete_blob_is_used(tmp_path: Path) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model-00002-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _index_json(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
    )
    _add_incomplete_blob(tmp_path)

    assert _settings_for_cache(tmp_path).resolved_model_path == str(snapshot)


def test_shard_numbering_complete_with_stale_incomplete_blob_is_used(
    tmp_path: Path,
) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model-00002-of-00002.safetensors": "weights",
        },
    )
    _add_incomplete_blob(tmp_path)

    assert _settings_for_cache(tmp_path).resolved_model_path == str(snapshot)


def test_single_weight_file_with_incomplete_blob_in_offline_is_used(
    tmp_path: Path,
) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model.safetensors": "weights",
        },
    )
    _add_incomplete_blob(tmp_path, "deadbeef.incomplete")

    assert (
        _settings_for_cache(tmp_path, hf_hub_offline=1).resolved_model_path
        == str(snapshot)
    )


@pytest.mark.parametrize("hf_hub_offline", [0, 1])
def test_safetensors_index_complete_ignores_bin_index_without_shards(
    tmp_path: Path, hf_hub_offline: int
) -> None:
    # safetensors 齊全時不看 .bin.index.json：沒有任何 .bin 分片
    # 也不能否決，連線與離線都要採用 snapshot。
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model-00002-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _index_json(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
            "pytorch_model.bin.index.json": _index_json(
                "pytorch_model-00001-of-00002.bin",
                "pytorch_model-00002-of-00002.bin",
            ),
        },
    )

    assert (
        _settings_for_cache(tmp_path, hf_hub_offline=hf_hub_offline).resolved_model_path
        == str(snapshot)
    )


@pytest.mark.parametrize("hf_hub_offline", [0, 1])
def test_single_safetensors_ignores_bin_index_without_shards(
    tmp_path: Path, hf_hub_offline: int
) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model.safetensors": "weights",
            "pytorch_model.bin.index.json": _index_json(
                "pytorch_model-00001-of-00002.bin",
                "pytorch_model-00002-of-00002.bin",
            ),
        },
    )

    assert (
        _settings_for_cache(tmp_path, hf_hub_offline=hf_hub_offline).resolved_model_path
        == str(snapshot)
    )


def test_safetensors_and_bin_indexes_both_incomplete_falls_back(
    tmp_path: Path,
) -> None:
    _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _index_json(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
            "pytorch_model-00001-of-00002.bin": "weights",
            "pytorch_model.bin.index.json": _index_json(
                "pytorch_model-00001-of-00002.bin",
                "pytorch_model-00002-of-00002.bin",
            ),
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == "org/model"


def test_safetensors_index_missing_shard_but_complete_bin_index_is_used(
    tmp_path: Path,
) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _index_json(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
            "pytorch_model-00001-of-00002.bin": "weights",
            "pytorch_model-00002-of-00002.bin": "weights",
            "pytorch_model.bin.index.json": _index_json(
                "pytorch_model-00001-of-00002.bin",
                "pytorch_model-00002-of-00002.bin",
            ),
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == str(snapshot)


def test_complete_safetensors_shards_ignore_incomplete_bin_shards(
    tmp_path: Path,
) -> None:
    snapshot = _make_snapshot(
        tmp_path,
        "abc123",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model-00002-of-00002.safetensors": "weights",
            "pytorch_model-00001-of-00002.bin": "weights",
        },
    )

    assert _settings_for_cache(tmp_path).resolved_model_path == str(snapshot)


# ---------------------------------------------------------------------------
# M-380：API_KEY 以命令列參數傳給 vLLM，並被寫進日誌
# ---------------------------------------------------------------------------


def test_build_vllm_serve_args_does_not_include_api_key() -> None:
    settings = Settings(_env_file=None, api_key="secret-xyz-123")

    args = settings.build_vllm_serve_args()

    assert "--api-key" not in args
    assert "secret-xyz-123" not in args


def test_inject_env_vars_exports_vllm_api_key(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("VLLM_API_KEY", "stale-value")
    settings = Settings(
        _env_file=None,
        api_key="secret-xyz-123",
        hf_cache_dir=str(tmp_path / "hf-cache"),
    )

    settings.inject_env_vars()

    assert os.environ["VLLM_API_KEY"] == "secret-xyz-123"


# ---------------------------------------------------------------------------
# L-884：ENABLE_PREFIX_CACHING=false 時必須明確送 --no-enable-prefix-caching
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "enabled,expected",
    [(True, "--enable-prefix-caching"), (False, "--no-enable-prefix-caching")],
)
def test_build_vllm_serve_args_prefix_caching_flag_is_explicit(
    enabled: bool, expected: str
) -> None:
    opposite = (
        "--no-enable-prefix-caching" if enabled else "--enable-prefix-caching"
    )
    settings = Settings(
        _env_file=None, api_key="test-key", enable_prefix_caching=enabled
    )

    args = settings.build_vllm_serve_args()

    assert expected in args
    assert opposite not in args


# ---------------------------------------------------------------------------
# M-381：DISABLE_LOG_REQUESTS 對應 vLLM 0.22.1 的 --enable-log-requests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "disabled,expected",
    [(True, "--no-enable-log-requests"), (False, "--enable-log-requests")],
)
def test_build_vllm_serve_args_log_requests_flag_is_explicit(
    disabled: bool, expected: str
) -> None:
    opposite = "--no-enable-log-requests" if not disabled else "--enable-log-requests"
    settings = Settings(
        _env_file=None, api_key="test-key", disable_log_requests=disabled
    )

    args = settings.build_vllm_serve_args()

    # vLLM 0.22.1 沒有 --disable-log-requests，送出會讓 api_server 直接結束。
    assert "--disable-log-requests" not in args
    assert expected in args
    assert opposite not in args


# ---------------------------------------------------------------------------
# L-1646：工具解析器衝突要到載入 Settings 時就檢查
# ---------------------------------------------------------------------------


def test_auto_tool_choice_without_parser_rejected_at_settings_load() -> None:
    with pytest.raises(ValueError, match="TOOL_CALL_PARSER"):
        Settings(_env_file=None, api_key="test-key", enable_auto_tool_choice=True)


def test_auto_tool_choice_with_blank_parser_rejected_at_settings_load() -> None:
    with pytest.raises(ValueError, match="TOOL_CALL_PARSER"):
        Settings(
            _env_file=None,
            api_key="test-key",
            enable_auto_tool_choice=True,
            tool_call_parser="   ",
        )


def test_auto_tool_choice_with_parser_is_accepted() -> None:
    settings = Settings(
        _env_file=None,
        api_key="test-key",
        enable_auto_tool_choice=True,
        tool_call_parser="hermes",
    )

    args = settings.build_vllm_serve_args()

    assert "--enable-auto-tool-choice" in args
    assert args[args.index("--tool-call-parser") + 1] == "hermes"


def test_validation_error_does_not_leak_secrets_from_env_file(
    tmp_path: Path,
) -> None:
    """工具解析器衝突的驗證錯誤不可把 API_KEY／HF_TOKEN 印進日誌。"""
    env_path = tmp_path / ".env.API"
    env_path.write_text(
        "MODEL_NAME=./AImodels/x\n"
        "API_KEY=sk-super-secret-1234\n"
        "ENABLE_AUTO_TOOL_CHOICE=true\n"
        "HF_TOKEN=hf_secretABCDEFGH",
        encoding="utf-8",
    )

    with pytest.raises(ValueError) as excinfo:
        Settings(_env_file=str(env_path))

    message = str(excinfo.value)
    assert "TOOL_CALL_PARSER" in message
    assert "sk-super" not in message
    assert "hf_secretABCDEFGH" not in message
    assert "input_value" not in message


def test_validation_error_does_not_leak_secrets_when_api_key_is_first(
    tmp_path: Path,
) -> None:
    """API_KEY 放在 env 檔第一行時，驗證錯誤仍不可洩漏金鑰。"""
    env_path = tmp_path / ".env.API"
    env_path.write_text(
        "API_KEY=sk-super-secret-1234\n"
        "MODEL_NAME=./AImodels/x\n"
        "ENABLE_AUTO_TOOL_CHOICE=true\n"
        "HF_TOKEN=hf_secretABCDEFGH",
        encoding="utf-8",
    )

    with pytest.raises(ValueError) as excinfo:
        Settings(_env_file=str(env_path))

    message = str(excinfo.value)
    assert "TOOL_CALL_PARSER" in message
    assert "sk-super" not in message
    assert "hf_secretABCDEFGH" not in message
    assert "input_value" not in message


def test_public_host_placeholder_error_does_not_leak_hf_token(
    tmp_path: Path,
) -> None:
    """對外監聽用範例金鑰的驗證錯誤不可把 HF_TOKEN 印進日誌。"""
    env_path = tmp_path / ".env.API"
    env_path.write_text(
        "API_HOST=0.0.0.0\n"
        "API_KEY=change-me\n"
        "MODEL_NAME=./AImodels/x\n"
        "HF_TOKEN=hf_secretABCDEFGH",
        encoding="utf-8",
    )

    with pytest.raises(ValueError) as excinfo:
        Settings(_env_file=str(env_path))

    message = str(excinfo.value)
    assert "API_KEY" in message
    assert "hf_secretABCDEFGH" not in message
    assert "input_value" not in message


# ---------------------------------------------------------------------------
# L-1647：改寫 HF_HOME 時保留原本登入 token 的位置
# ---------------------------------------------------------------------------


def _hf_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        api_key="test-key",
        hf_cache_dir=str(tmp_path / "hf-cache"),
    )


def _clear_hf_token_env(monkeypatch) -> None:
    for name in (
        "HF_TOKEN",
        "HF_TOKEN_PATH",
        "HUGGING_FACE_HUB_TOKEN",
        "XDG_CACHE_HOME",
    ):
        monkeypatch.delenv(name, raising=False)


def test_inject_env_vars_preserves_token_path_from_previous_hf_home(
    tmp_path: Path, monkeypatch
) -> None:
    _clear_hf_token_env(monkeypatch)
    original = tmp_path / "orig-hf"
    monkeypatch.setenv("HF_HOME", str(original))

    settings = _hf_settings(tmp_path)
    settings.inject_env_vars()

    assert os.environ["HF_TOKEN_PATH"] == str(original / "token")
    assert os.environ["HF_HOME"] != str(original)


def test_inject_env_vars_keeps_token_path_on_second_call(
    tmp_path: Path, monkeypatch
) -> None:
    _clear_hf_token_env(monkeypatch)
    original = tmp_path / "orig-hf"
    monkeypatch.setenv("HF_HOME", str(original))

    settings = _hf_settings(tmp_path)
    settings.inject_env_vars()
    first = os.environ["HF_TOKEN_PATH"]
    settings.inject_env_vars()

    assert first == str(original / "token")
    assert os.environ["HF_TOKEN_PATH"] == first


def test_inject_env_vars_defaults_token_path_under_xdg_cache(
    tmp_path: Path, monkeypatch
) -> None:
    _clear_hf_token_env(monkeypatch)
    monkeypatch.delenv("HF_HOME", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    settings = _hf_settings(tmp_path)
    settings.inject_env_vars()

    assert os.environ["HF_TOKEN_PATH"] == str(
        tmp_path / "xdg" / "huggingface" / "token"
    )


def test_inject_env_vars_defaults_token_path_under_home_cache(
    tmp_path: Path, monkeypatch
) -> None:
    _clear_hf_token_env(monkeypatch)
    monkeypatch.delenv("HF_HOME", raising=False)

    settings = _hf_settings(tmp_path)
    settings.inject_env_vars()

    assert os.environ["HF_TOKEN_PATH"].replace("\\", "/").endswith(
        ".cache/huggingface/token"
    )


def test_inject_env_vars_keeps_explicit_hf_token_path(
    tmp_path: Path, monkeypatch
) -> None:
    _clear_hf_token_env(monkeypatch)
    custom = tmp_path / "custom" / "token"
    monkeypatch.setenv("HF_TOKEN_PATH", str(custom))
    monkeypatch.setenv("HF_HOME", str(tmp_path / "orig-hf"))

    settings = _hf_settings(tmp_path)
    settings.inject_env_vars()

    assert os.environ["HF_TOKEN_PATH"] == str(custom)


def test_inject_env_vars_does_not_set_token_path_when_hf_token_set(
    tmp_path: Path, monkeypatch
) -> None:
    _clear_hf_token_env(monkeypatch)
    monkeypatch.setenv("HF_TOKEN", "hf_from_env")

    settings = _hf_settings(tmp_path)
    settings.inject_env_vars()

    assert "HF_TOKEN_PATH" not in os.environ
    assert os.environ["HF_TOKEN"] == "hf_from_env"


def test_inject_env_vars_exports_hf_token_from_env_file(
    tmp_path: Path, monkeypatch
) -> None:
    _clear_hf_token_env(monkeypatch)
    env_path = tmp_path / ".env.interface"
    env_path.write_text(
        "\n".join(
            [
                "API_KEY=test-key",
                "HF_TOKEN=hf_from_file",
                f"HF_CACHE_DIR={tmp_path / 'hf-cache'}",
            ]
        ),
        encoding="utf-8",
    )

    settings = Settings(_env_file=str(env_path))

    assert settings.hf_token == "hf_from_file"
    settings.inject_env_vars()
    assert os.environ["HF_TOKEN"] == "hf_from_file"
    assert "HF_TOKEN_PATH" not in os.environ
