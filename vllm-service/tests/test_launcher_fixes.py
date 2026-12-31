"""稽核修正的回歸測試：launcher 信號清理、IPv6 探測、媒體路徑、legacy alias。"""

from __future__ import annotations

import json
import os
import signal
import socket
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

import core.cluster as cluster_module
import main as launcher_main
from config.multi_model import load_model_instances, probe_host
from config.settings import SERVICE_ENV_FILE_VAR, Settings
from core.engine import VLLMEngine
from utils.health_utils import SystemHealth
from utils.logging_utils import get_logger

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from generate_litellm_config import load_models

# ---------------------------------------------------------------------------
# 共用
# ---------------------------------------------------------------------------


@pytest.fixture
def restore_signal_handlers(monkeypatch):
    """main.main() 會安裝 SIGTERM／SIGINT handler，測試結束後還原。"""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    monkeypatch.setattr(launcher_main._shutdown, "requested", False)
    monkeypatch.setenv(SERVICE_ENV_FILE_VAR, "unused")
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def _deliver_sigterm() -> None:
    signal.raise_signal(signal.SIGTERM)
    # Python 在下一個 bytecode 邊界執行 handler；給它一點時間。
    for _ in range(200):
        time.sleep(0.01)
    raise AssertionError("SIGTERM 沒有中斷 launcher")


class _FakeEngine:
    instances: ClassVar[list[_FakeEngine]] = []
    start_hook: ClassVar = None
    stop_hook: ClassVar = None

    def __init__(self, settings=None, alias=None) -> None:
        self.settings = settings
        self.alias = alias
        self.base_url = "http://127.0.0.1:8000"
        self.stopped = False
        self._process = None
        self._returncode_hook = None
        _FakeEngine.instances.append(self)

    def start(self, wait_ready: bool = True, timeout: int = 1800) -> None:
        if _FakeEngine.start_hook is not None:
            _FakeEngine.start_hook(self)

    def stop(self) -> None:
        self.stopped = True
        self._process = None
        if _FakeEngine.stop_hook is not None:
            _FakeEngine.stop_hook(self)

    def returncode(self) -> int | None:
        # _supervise_single 改為輪詢 returncode()，不再阻塞在 _process.wait()
        if self._returncode_hook is not None:
            return self._returncode_hook()
        return None

    def is_running(self) -> bool:
        return self._process is not None

    def print_status(self) -> None:
        pass


@pytest.fixture
def fake_engine(monkeypatch):
    _FakeEngine.instances = []
    _FakeEngine.start_hook = None
    _FakeEngine.stop_hook = None
    monkeypatch.setattr(launcher_main, "VLLMEngine", _FakeEngine)
    monkeypatch.setattr(cluster_module, "VLLMEngine", _FakeEngine)
    return _FakeEngine


def _patch_single_settings(monkeypatch) -> None:
    monkeypatch.setattr(launcher_main, "resolve_env_file", lambda value: Path(str(value)))
    monkeypatch.setattr(launcher_main, "get_settings", lambda env_file=None: SimpleNamespace())


# ---------------------------------------------------------------------------
# SIGTERM 必須讓 launcher 停掉 vLLM 子程序
# ---------------------------------------------------------------------------


def test_sigterm_while_single_model_is_running_stops_engine(
    monkeypatch, restore_signal_handlers, fake_engine
) -> None:
    _patch_single_settings(monkeypatch)

    def start_hook(engine: _FakeEngine) -> None:
        engine._process = object()
        engine._returncode_hook = _deliver_sigterm

    fake_engine.start_hook = start_hook
    monkeypatch.setattr(sys, "argv", ["main.py", "single", "--skip-check", "--no-wait"])

    launcher_main.main()

    assert len(fake_engine.instances) == 1
    assert fake_engine.instances[0].stopped is True


def test_sigterm_during_single_model_readiness_wait_stops_engine(
    monkeypatch, restore_signal_handlers, fake_engine
) -> None:
    _patch_single_settings(monkeypatch)
    fake_engine.start_hook = lambda engine: _deliver_sigterm()
    monkeypatch.setattr(sys, "argv", ["main.py", "single", "--skip-check"])

    launcher_main.main()

    assert len(fake_engine.instances) == 1
    assert fake_engine.instances[0].stopped is True


def test_sigterm_while_cluster_model_is_loading_stops_every_engine(
    monkeypatch, restore_signal_handlers, fake_engine
) -> None:
    instances = [
        SimpleNamespace(
            alias=alias,
            settings=SimpleNamespace(model_name=alias, api_host="127.0.0.1", api_port=port),
        )
        for alias, port in (("first", 8101), ("second", 8102))
    ]
    monkeypatch.setattr(launcher_main, "resolve_env_file", lambda value: Path(str(value)))
    monkeypatch.setattr(launcher_main, "load_model_instances", lambda **_: instances)
    monkeypatch.setattr(launcher_main, "validate_cluster_resources", lambda _: None)

    def start_hook(engine: _FakeEngine) -> None:
        if engine.alias == "second":
            _deliver_sigterm()

    fake_engine.start_hook = start_hook
    monkeypatch.setattr(
        sys,
        "argv",
        ["main.py", "cluster", "--skip-check", "--no-gateway", "--startup-delay", "0"],
    )

    launcher_main.main()

    assert [engine.alias for engine in fake_engine.instances] == ["first", "second"]
    assert all(engine.stopped for engine in fake_engine.instances)


def _cluster_instances(*aliases: str) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            alias=alias,
            settings=SimpleNamespace(model_name=alias, api_host="127.0.0.1", api_port=8100 + idx),
        )
        for idx, alias in enumerate(aliases, start=1)
    ]


def test_sigterm_during_rollback_stop_still_stops_started_engines(
    restore_signal_handlers, fake_engine
) -> None:
    """模型載入失敗→回滾停它時收到 SIGTERM，先前已啟動的模型仍必須被停掉。"""
    signal.signal(signal.SIGTERM, launcher_main._request_shutdown)

    def start_hook(engine: _FakeEngine) -> None:
        if engine.alias == "second":
            raise TimeoutError("模型 second 未在期限內就緒")

    def stop_hook(engine: _FakeEngine) -> None:
        if engine.alias == "second":
            _deliver_sigterm()

    fake_engine.start_hook = start_hook
    fake_engine.stop_hook = stop_hook
    manager = cluster_module.MultiModelEngineManager(_cluster_instances("first", "second"))

    with pytest.raises(KeyboardInterrupt):
        manager.start_all(wait_ready=True, timeout=1, startup_delay=0)

    first, second = fake_engine.instances
    assert second.stopped is True
    assert first.stopped is True


def test_stop_all_continues_after_interrupted_engine_stop(fake_engine) -> None:
    """stop_all 中某個引擎的 stop() 被中斷，其餘引擎仍要停，最後再丟出中斷。"""
    manager = cluster_module.MultiModelEngineManager(
        _cluster_instances("first", "second", "third")
    )
    manager.start_all(wait_ready=False, startup_delay=0)

    def stop_hook(engine: _FakeEngine) -> None:
        if engine.alias == "second":
            raise KeyboardInterrupt("SIGTERM")

    fake_engine.stop_hook = stop_hook

    with pytest.raises(KeyboardInterrupt):
        manager.stop_all()

    assert [engine.alias for engine in fake_engine.instances] == ["first", "second", "third"]
    assert all(engine.stopped for engine in fake_engine.instances)
    assert not any(row["running"] for row in manager.get_status())


def test_second_signal_during_cleanup_is_ignored(monkeypatch) -> None:
    monkeypatch.setattr(launcher_main._shutdown, "requested", False)

    with pytest.raises(KeyboardInterrupt):
        launcher_main._request_shutdown(signal.SIGTERM, None)
    # 清理中再收到信號不可再丟例外，否則會打斷 engine.stop()。
    launcher_main._request_shutdown(signal.SIGTERM, None)


# ---------------------------------------------------------------------------
# 收到停止信號時寫入 stopping 標記，供啟動腳本辨識正在關閉
# ---------------------------------------------------------------------------


def test_request_shutdown_writes_stopping_marker_with_own_pid(
    monkeypatch, tmp_path: Path
) -> None:
    marker = tmp_path / "multi-model-cluster.stopping"
    monkeypatch.setenv(launcher_main.STOPPING_MARKER_ENV_VAR, str(marker))
    monkeypatch.setattr(launcher_main._shutdown, "requested", False)

    with pytest.raises(KeyboardInterrupt):
        launcher_main._request_shutdown(signal.SIGTERM, None)

    assert marker.read_text(encoding="utf-8").strip() == str(os.getpid())
    # 清理期間再收到信號不可重寫標記或再丟例外。
    launcher_main._request_shutdown(signal.SIGTERM, None)
    assert marker.read_text(encoding="utf-8").strip() == str(os.getpid())


def test_request_shutdown_still_raises_when_stopping_marker_cannot_be_written(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv(
        launcher_main.STOPPING_MARKER_ENV_VAR, str(blocker / "cluster.stopping")
    )
    monkeypatch.setattr(launcher_main._shutdown, "requested", False)

    with pytest.raises(KeyboardInterrupt):
        launcher_main._request_shutdown(signal.SIGTERM, None)

    assert launcher_main._shutdown.requested is True
    assert "無法寫入停止標記" in capsys.readouterr().err


def test_request_shutdown_without_marker_env_writes_nothing(monkeypatch) -> None:
    monkeypatch.delenv(launcher_main.STOPPING_MARKER_ENV_VAR, raising=False)
    monkeypatch.setattr(launcher_main._shutdown, "requested", False)

    with pytest.raises(KeyboardInterrupt):
        launcher_main._request_shutdown(signal.SIGTERM, None)

    assert launcher_main._shutdown.requested is True


# ---------------------------------------------------------------------------
# API_HOST 為 :: 或 IPv6 位址時的探測 URL 與 port 檢查
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("0.0.0.0", "127.0.0.1"),
        ("::", "127.0.0.1"),
        ("fd00::1", "[fd00::1]"),
        ("[fd00::1]", "[fd00::1]"),
        ("127.0.0.1", "127.0.0.1"),
        ("gpu-node", "gpu-node"),
    ],
)
def test_probe_host_maps_wildcards_and_brackets_ipv6(host: str, expected: str) -> None:
    assert probe_host(host) == expected


def test_engine_health_url_is_valid_for_ipv6_hosts() -> None:
    wildcard = VLLMEngine(settings=SimpleNamespace(api_host="::", api_port=8000))
    literal = VLLMEngine(settings=SimpleNamespace(api_host="fd00::1", api_port=8000))

    assert wildcard.health_url == "http://127.0.0.1:8000/health"
    assert literal.health_url == "http://[fd00::1]:8000/health"


def test_readiness_probe_ignores_http_proxy_env(monkeypatch) -> None:
    """為下載模型設了 HTTP_PROXY 的主機，探測本機 vLLM 仍要直連，不能送去代理。"""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b'{"data": [{"id": "model"}]}' if self.path == "/v1/models" else b"{}"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        # 連不上的代理：探測若走代理就永遠等不到就緒
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        monkeypatch.delenv("NO_PROXY", raising=False)
        monkeypatch.delenv("no_proxy", raising=False)
        engine = VLLMEngine(
            settings=SimpleNamespace(
                api_host="127.0.0.1", api_port=server.server_address[1], api_key="k"
            )
        )
        engine._process = SimpleNamespace(poll=lambda: None)
        stopped: list[bool] = []
        monkeypatch.setattr(engine, "stop", lambda: stopped.append(True))

        engine._wait_for_ready(timeout=3)

        assert stopped == []
    finally:
        server.shutdown()
        server.server_close()


def test_check_port_available_accepts_ipv4_host() -> None:
    assert launcher_main.check_port_available("127.0.0.1", 0, get_logger("TestPort")) is True


def _port_left_in_time_wait() -> int:
    """模擬剛停掉的服務：伺服器端先關連線，port 留下 TIME_WAIT，listener 已關閉。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        client = socket.create_connection(("127.0.0.1", port))
        conn, _ = server.accept()
        conn.close()
        time.sleep(0.1)
        client.close()
    return port


@pytest.mark.skipif(sys.platform != "linux", reason="TIME_WAIT 綁定行為以 Linux 為準")
def test_check_port_available_ignores_time_wait_left_by_a_stopped_server() -> None:
    port = _port_left_in_time_wait()

    assert launcher_main.check_port_available("127.0.0.1", port, get_logger("TestPort")) is True


def test_check_port_available_still_detects_a_live_listener() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]

        assert launcher_main.check_port_available("127.0.0.1", port, get_logger("TestPort")) is False


@pytest.mark.skipif(not socket.has_ipv6, reason="此環境不支援 IPv6")
@pytest.mark.parametrize("host", ["::1", "[::1]"])
def test_check_port_available_accepts_ipv6_host(host: str) -> None:
    # 含 ":" 的主機（包括 "::" 萬用位址）都走 AF_INET6；測試只綁 loopback，不開放到所有介面
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.bind(("::1", 0))
    except OSError:
        pytest.skip("此環境無法綁定 IPv6 位址")

    assert launcher_main.check_port_available(host, 0, get_logger("TestPort")) is True


# ---------------------------------------------------------------------------
# 預設不開放 file:// 本機媒體，且拒絕根目錄
# ---------------------------------------------------------------------------


def _write_models(path: Path, extra: dict | None = None) -> None:
    model = {"alias": "local", "served_model_name": "model", "model_name": "model", "api_port": 8103}
    model.update(extra or {})
    path.write_text(json.dumps([model]), encoding="utf-8")


def test_settings_load_from_the_shipped_env_example(monkeypatch) -> None:
    """.env.API／.env.interface 由 .env.example 複製；範本本身必須載入得了。"""
    monkeypatch.delenv("LONG_PREFILL_TOKEN_THRESHOLD", raising=False)
    example = Path(__file__).resolve().parents[1] / ".env.example"

    settings = Settings(_env_file=str(example))

    assert settings.long_prefill_token_threshold is None
    assert "--long-prefill-token-threshold" not in settings.build_vllm_serve_args()


def test_allowed_local_media_path_is_off_by_default(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLOWED_LOCAL_MEDIA_PATH", raising=False)
    env_path = tmp_path / ".env.API"
    env_path.write_text("API_KEY=test\nAPI_HOST=127.0.0.1\n", encoding="utf-8")
    models_path = tmp_path / "models.json"
    _write_models(models_path)

    assert Settings.model_fields["allowed_local_media_path"].default == ""
    instances = load_model_instances(env_path, models_path)
    assert "--allowed-local-media-path" not in instances[0].settings.build_vllm_serve_args()


def test_allowed_local_media_path_rejects_root_in_env(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("ALLOWED_LOCAL_MEDIA_PATH", raising=False)
    env_path = tmp_path / ".env.API"
    env_path.write_text(
        "API_KEY=test\nAPI_HOST=127.0.0.1\nALLOWED_LOCAL_MEDIA_PATH=/\n", encoding="utf-8"
    )
    models_path = tmp_path / "models.json"
    _write_models(models_path)

    with pytest.raises(ValueError, match="ALLOWED_LOCAL_MEDIA_PATH"):
        load_model_instances(env_path, models_path)


def test_allowed_local_media_path_rejects_root_in_models_json(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("ALLOWED_LOCAL_MEDIA_PATH", raising=False)
    env_path = tmp_path / ".env.API"
    env_path.write_text("API_KEY=test\nAPI_HOST=127.0.0.1\n", encoding="utf-8")
    models_path = tmp_path / "models.json"
    _write_models(models_path, {"allowed_local_media_path": "/"})

    with pytest.raises(ValueError, match="ALLOWED_LOCAL_MEDIA_PATH"):
        load_model_instances(env_path, models_path)


def test_allowed_local_media_path_keeps_dedicated_directory(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("ALLOWED_LOCAL_MEDIA_PATH", raising=False)
    env_path = tmp_path / ".env.API"
    env_path.write_text("API_KEY=test\nAPI_HOST=127.0.0.1\n", encoding="utf-8")
    models_path = tmp_path / "models.json"
    _write_models(models_path, {"allowed_local_media_path": "/srv/vllm-media"})

    args = load_model_instances(env_path, models_path)[0].settings.build_vllm_serve_args()
    assert args[args.index("--allowed-local-media-path") + 1] == "/srv/vllm-media"


# ---------------------------------------------------------------------------
# legacy alias 的 30 天規則不可每次都拿今天比對
# ---------------------------------------------------------------------------


def _write_legacy_alias(path: Path, remove_after: str) -> None:
    path.write_text(
        json.dumps(
            [
                {
                    "alias": "public",
                    "served_model_name": "model",
                    "model_name": "model",
                    "api_port": 8103,
                    "legacy_aliases": [{"name": "old-public", "remove_after": remove_after}],
                }
            ]
        ),
        encoding="utf-8",
    )


def test_legacy_alias_close_to_removal_still_loads_with_warning(
    tmp_path: Path, capsys
) -> None:
    path = tmp_path / "models.json"
    _write_legacy_alias(path, (date.today() + timedelta(days=10)).isoformat())

    models = load_models(path)

    assert models[0]["_legacy_alias_names"] == ["old-public"]
    assert "old-public" in capsys.readouterr().err


def test_legacy_alias_removal_day_itself_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "models.json"
    _write_legacy_alias(path, date.today().isoformat())

    assert load_models(path)[0]["_legacy_alias_names"] == ["old-public"]


def test_expired_legacy_alias_is_rejected_with_clear_message(tmp_path: Path) -> None:
    path = tmp_path / "models.json"
    expired = (date.today() - timedelta(days=1)).isoformat()
    _write_legacy_alias(path, expired)

    with pytest.raises(ValueError, match=f"已於 {expired} 到期"):
        load_models(path)


def test_legacy_alias_with_malformed_date_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "models.json"
    _write_legacy_alias(path, "2026/12/01")

    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        load_models(path)


# ---------------------------------------------------------------------------
# M-385 / L-886：預檢查的模型完整性與本機路徑／HF repo 判定
# ---------------------------------------------------------------------------


class _RecordingLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def info(self, message: str, *args, **kwargs) -> None:
        self.messages.append(message)

    def warning(self, message: str, *args, **kwargs) -> None:
        self.messages.append(message)

    def error(self, message: str, *args, **kwargs) -> None:
        self.messages.append(message)

    def success(self, message: str, *args, **kwargs) -> None:
        self.messages.append(message)

    def section(self, *args, **kwargs) -> None:
        pass


def _precheck_settings(resolved: Path | str, model_name: str, offline: int = 0):
    return SimpleNamespace(
        resolved_model_path=str(resolved),
        model_name=model_name,
        hf_hub_offline=offline,
    )


def _write_model_dir(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        target = path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return path


def _safetensors_index(*shards: str) -> str:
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


@pytest.mark.parametrize(
    "model_name",
    [
        "./AImodels/Qwen3-14B-FP",
        "/srv/models/Qwen3-14B-FP",
        "../models/Qwen3-14B-FP",
        "~/models/Qwen3-14B-FP",
        "a/b/c",
        "plain-model",
        "C:/models/Qwen3-14B-FP",
    ],
)
def test_missing_local_path_is_not_treated_as_hf_download(tmp_path: Path, model_name: str) -> None:
    logger = _RecordingLogger()
    settings = _precheck_settings(tmp_path / "missing", model_name)

    assert launcher_main.validate_model_integrity(settings, logger) is False
    assert any("模型路徑不存在" in message for message in logger.messages)
    assert not any("將從 HuggingFace 下載" in message for message in logger.messages)


def test_missing_hf_repo_allows_download_only_when_online(tmp_path: Path) -> None:
    missing = tmp_path / "missing"

    logger = _RecordingLogger()
    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(missing, "org/model", offline=0), logger
        )
        is True
    )

    logger = _RecordingLogger()
    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(missing, "org/model", offline=1), logger
        )
        is False
    )


@pytest.mark.parametrize(
    ("model_name", "expected"),
    [
        ("org/model", True),
        ("Qwen/Qwen3-14B-FP8", True),
        ("./AImodels/Qwen3-14B-FP8", False),
        ("/srv/models/Qwen3-14B-FP8", False),
        ("a/b/c", False),
        ("plain-model", False),
        ("", False),
    ],
)
def test_is_huggingface_repo_id(model_name: str, expected: bool) -> None:
    assert launcher_main._is_huggingface_repo_id(model_name) is expected


def test_validate_complete_local_model_passes(tmp_path: Path) -> None:
    model_dir = _write_model_dir(
        tmp_path / "model",
        {
            "config.json": "{}",
            "model.safetensors": "weights",
            "tokenizer.json": "{}",
            "tokenizer_config.json": "{}",
            "special_tokens_map.json": "{}",
        },
    )
    logger = _RecordingLogger()

    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(model_dir, "./AImodels/model"), logger
        )
        is True
    )


def test_validate_missing_index_shard_fails_for_local_path(tmp_path: Path) -> None:
    model_dir = _write_model_dir(
        tmp_path / "model",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _safetensors_index(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
    )
    logger = _RecordingLogger()

    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(model_dir, "./AImodels/model"), logger
        )
        is False
    )
    assert any("model-00002-of-00002.safetensors" in m for m in logger.messages)


def test_validate_partial_hf_snapshot_resumes_by_repo_id_when_online(tmp_path: Path) -> None:
    model_dir = _write_model_dir(
        tmp_path / "snapshot",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _safetensors_index(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
    )
    settings = _precheck_settings(model_dir, "org/model", offline=0)
    settings._cached_model_path = str(model_dir)
    logger = _RecordingLogger()

    assert launcher_main.validate_model_integrity(settings, logger) is True
    # 後續組 --model 時必須用 repo id，讓 huggingface_hub 續傳缺失分片。
    assert settings._cached_model_path == "org/model"


def test_validate_partial_hf_snapshot_fails_when_offline(tmp_path: Path) -> None:
    model_dir = _write_model_dir(
        tmp_path / "snapshot",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _safetensors_index(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
    )
    logger = _RecordingLogger()

    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(model_dir, "org/model", offline=1), logger
        )
        is False
    )
    assert any("model-00002-of-00002.safetensors" in m for m in logger.messages)


def test_validate_only_config_dir_resumes_for_hf_but_fails_for_local(tmp_path: Path) -> None:
    model_dir = _write_model_dir(tmp_path / "model", {"config.json": "{}"})

    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(model_dir, "org/model", offline=0), _RecordingLogger()
        )
        is True
    )
    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(model_dir, "./AImodels/model"), _RecordingLogger()
        )
        is False
    )


def test_validate_corrupt_index_fails_for_local_path(tmp_path: Path) -> None:
    model_dir = _write_model_dir(
        tmp_path / "model",
        {
            "config.json": "{}",
            "model.safetensors": "weights",
            "model.safetensors.index.json": "{not-json",
        },
    )

    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(model_dir, "./AImodels/model"), _RecordingLogger()
        )
        is False
    )


def test_validate_complete_multi_shard_model_with_shared_shards_passes(
    tmp_path: Path,
) -> None:
    # 每個分片對應多個張量，去重後分片數少於張量數仍是完整模型。
    model_dir = _write_model_dir(
        tmp_path / "model",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model-00002-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _safetensors_index(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
    )

    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(model_dir, "./AImodels/model"), _RecordingLogger()
        )
        is True
    )


def test_validate_non_string_shard_in_index_fails_for_local_path(
    tmp_path: Path,
) -> None:
    model_dir = _write_model_dir(
        tmp_path / "model",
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
    logger = _RecordingLogger()

    assert (
        launcher_main.validate_model_integrity(
            _precheck_settings(model_dir, "./AImodels/model"), logger
        )
        is False
    )
    assert any("非字串分片" in message for message in logger.messages)


def test_validate_incomplete_local_dir_without_dot_slash_does_not_resume(
    tmp_path: Path, monkeypatch
) -> None:
    # model_name 沒有 ./ 前綴，但相對路徑在本機存在時仍是本機目錄：
    # Settings.resolved_model_path 優先用本機路徑，不可走 HF 續傳分支。
    monkeypatch.chdir(tmp_path)
    model_dir = _write_model_dir(
        tmp_path / "org" / "model",
        {
            "config.json": "{}",
            "model-00001-of-00002.safetensors": "weights",
            "model.safetensors.index.json": _safetensors_index(
                "model-00001-of-00002.safetensors",
                "model-00002-of-00002.safetensors",
            ),
        },
    )
    settings = _precheck_settings(model_dir, "org/model", offline=0)
    settings._cached_model_path = str(model_dir)
    logger = _RecordingLogger()

    assert launcher_main.validate_model_integrity(settings, logger) is False
    assert settings._cached_model_path == str(model_dir)
    assert any("model-00002-of-00002.safetensors" in m for m in logger.messages)
    assert not any("將以 HuggingFace repo id" in m for m in logger.messages)


def test_validate_offline_incomplete_hf_cache_reports_missing_files_with_real_settings(
    tmp_path: Path, monkeypatch
) -> None:
    # 用真的 Settings：不完整 snapshot 時 resolved_model_path 回傳 repo id，
    # 離線預檢查要回到 HF 快取指出缺哪些檔案，而不是只說模型不存在。
    for name in (
        "API_KEY",
        "API_HOST",
        "MODEL_NAME",
        "HF_CACHE_DIR",
        "HF_HUB_OFFLINE",
        "SERVED_MODEL_NAME",
    ):
        monkeypatch.delenv(name, raising=False)
    cache_dir = tmp_path / "hf-cache"
    snapshot = cache_dir / "models--org--model" / "snapshots" / "abc123"
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    (snapshot / "model-00001-of-00002.safetensors").write_text(
        "weights", encoding="utf-8"
    )
    (snapshot / "model.safetensors.index.json").write_text(
        _safetensors_index(
            "model-00001-of-00002.safetensors",
            "model-00002-of-00002.safetensors",
        ),
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        model_name="org/model",
        hf_cache_dir=str(cache_dir),
        api_key="test-key",
        hf_hub_offline=1,
    )
    assert settings.resolved_model_path == "org/model"

    logger = _RecordingLogger()
    assert launcher_main.validate_model_integrity(settings, logger) is False
    assert any("model-00002-of-00002.safetensors" in m for m in logger.messages)
    assert any("不完整" in m for m in logger.messages)
    assert any("HF_HUB_OFFLINE=1" in m for m in logger.messages)


def test_validate_offline_safetensors_complete_with_bin_index_is_used(
    tmp_path: Path, monkeypatch
) -> None:
    # 用真的 Settings：safetensors 索引與分片齊全、但另有沒有
    # .bin 分片的 pytorch_model.bin.index.json 時，離線也要採用
    # snapshot，validate_model_integrity 通過。
    for name in (
        "API_KEY",
        "API_HOST",
        "MODEL_NAME",
        "HF_CACHE_DIR",
        "HF_HUB_OFFLINE",
        "SERVED_MODEL_NAME",
    ):
        monkeypatch.delenv(name, raising=False)
    cache_dir = tmp_path / "hf-cache"
    snapshot = cache_dir / "models--org--model" / "snapshots" / "abc123"
    snapshot.mkdir(parents=True)
    (snapshot / "config.json").write_text("{}", encoding="utf-8")
    (snapshot / "model-00001-of-00002.safetensors").write_text(
        "weights", encoding="utf-8"
    )
    (snapshot / "model-00002-of-00002.safetensors").write_text(
        "weights", encoding="utf-8"
    )
    (snapshot / "model.safetensors.index.json").write_text(
        _safetensors_index(
            "model-00001-of-00002.safetensors",
            "model-00002-of-00002.safetensors",
        ),
        encoding="utf-8",
    )
    (snapshot / "pytorch_model.bin.index.json").write_text(
        _safetensors_index(
            "pytorch_model-00001-of-00002.bin",
            "pytorch_model-00002-of-00002.bin",
        ),
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        model_name="org/model",
        hf_cache_dir=str(cache_dir),
        api_key="test-key",
        hf_hub_offline=1,
    )
    assert settings.resolved_model_path == str(snapshot)

    logger = _RecordingLogger()
    assert launcher_main.validate_model_integrity(settings, logger) is True


# ---------------------------------------------------------------------------
# L-1663：NVML 讀不到已用量時，啟動前／啟動後檢查不可把佔位 0 當成真的 0
# ---------------------------------------------------------------------------


def _gpu_health(*, used_gb: float, unknown: bool) -> SystemHealth:
    return SystemHealth(
        cpu_percent=10.0,
        memory_percent=20.0,
        memory_available_gb=64.0,
        disk_usage_percent=30.0,
        gpu_count=1,
        gpu_memory_used_gb=[used_gb],
        gpu_memory_total_gb=[80.0],
        gpu_utilization=[0.0],
        gpu_memory_used_unknown=[unknown],
        gpu_utilization_unknown=[unknown],
    )


def _patch_pre_launch_checks(monkeypatch, logger: _RecordingLogger, health: SystemHealth) -> None:
    monkeypatch.setattr(launcher_main, "get_logger", lambda name: logger)
    monkeypatch.setattr(launcher_main, "check_dependency_compatibility", lambda logger: True)
    monkeypatch.setattr(launcher_main, "check_runtime_cache_permissions", lambda logger: True)
    monkeypatch.setattr(launcher_main, "check_native_build_toolchain", lambda logger: True)
    monkeypatch.setattr(launcher_main, "validate_model_integrity", lambda settings, logger: True)
    monkeypatch.setattr(launcher_main, "check_port_available", lambda host, port, logger: True)
    monkeypatch.setattr(launcher_main, "check_system_health", lambda: health)


def _pre_launch_settings() -> SimpleNamespace:
    return SimpleNamespace(
        api_host="127.0.0.1",
        api_port=8000,
        triton_ptxas_path="does-not-exist-ptxas",
    )


def test_pre_launch_check_reports_unknown_gpu_memory_instead_of_full_availability(
    monkeypatch,
) -> None:
    logger = _RecordingLogger()
    _patch_pre_launch_checks(monkeypatch, logger, _gpu_health(used_gb=0.0, unknown=True))

    assert launcher_main.pre_launch_check(settings=_pre_launch_settings()) is True
    assert any(
        "GPU 0: 已用量未知（NVML 不可用） / 80.0 GB 總計" in message
        for message in logger.messages
    )
    assert not any("80.0 GB 可用" in message for message in logger.messages)
    assert not any("GPU 0 可用記憶體不足 10GB" in message for message in logger.messages)


def test_pre_launch_check_does_not_warn_low_availability_from_unknown_gpu_memory(
    monkeypatch,
) -> None:
    # 佔位值若被當成真實用量（79/80），可用量會算成 1GB 並誤報不足；
    # 未知時必須跳過 total - used 與低於 10GB 的判斷。
    logger = _RecordingLogger()
    _patch_pre_launch_checks(monkeypatch, logger, _gpu_health(used_gb=79.0, unknown=True))

    assert launcher_main.pre_launch_check(settings=_pre_launch_settings()) is True
    assert any("已用量未知（NVML 不可用）" in message for message in logger.messages)
    assert not any("1.0 GB 可用" in message for message in logger.messages)
    assert not any("GPU 0 可用記憶體不足 10GB" in message for message in logger.messages)


def _patch_single_health_check(monkeypatch, logger: _RecordingLogger, health: SystemHealth) -> None:
    _patch_single_settings(monkeypatch)
    monkeypatch.setattr(launcher_main, "get_logger", lambda name: logger)
    monkeypatch.setattr(launcher_main, "check_system_health", lambda: health)


def test_quick_start_single_reports_unknown_gpu_memory_without_percentage(
    monkeypatch, fake_engine
) -> None:
    logger = _RecordingLogger()
    _patch_single_health_check(monkeypatch, logger, _gpu_health(used_gb=0.0, unknown=True))

    engine = launcher_main.quick_start_single(skip_check=True, wait_ready=True)

    assert engine is not None
    assert any(
        "GPU 0 記憶體使用: 已用量未知（NVML 不可用） / 80.0 GB 總計" in message
        for message in logger.messages
    )
    assert not any("0.0%" in message for message in logger.messages)
    assert not any("0.0/80.0 GB" in message for message in logger.messages)


def test_quick_start_single_still_reports_known_gpu_memory_percentage(
    monkeypatch, fake_engine
) -> None:
    logger = _RecordingLogger()
    _patch_single_health_check(monkeypatch, logger, _gpu_health(used_gb=40.0, unknown=False))

    engine = launcher_main.quick_start_single(skip_check=True, wait_ready=True)

    assert engine is not None
    assert any("GPU 0 記憶體使用: 40.0/80.0 GB (50.0%)" in message for message in logger.messages)
