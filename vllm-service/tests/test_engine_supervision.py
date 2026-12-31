"""launcher 監看 vLLM 子程序：崩潰只重啟該模型、次數有限且退避，超過上限就放棄。"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import httpx
import pytest

import core.cluster as cluster_module
import main as launcher_main
from config.settings import SERVICE_ENV_FILE_VAR, Settings
from core import engine as engine_module
from core.engine import VLLMEngine
from core.supervisor import MAX_BACKOFF_SECONDS, RestartPolicy, RestartTracker

# ---------------------------------------------------------------------------
# 重啟策略
# ---------------------------------------------------------------------------


def test_backoff_doubles_until_the_attempt_limit() -> None:
    tracker = RestartTracker(RestartPolicy(max_attempts=3, backoff_seconds=10, reset_after_seconds=600))

    assert [tracker.next_delay(1.0) for _ in range(4)] == [10, 20, 40, None]


def test_backoff_is_capped() -> None:
    tracker = RestartTracker(RestartPolicy(max_attempts=10, backoff_seconds=100, reset_after_seconds=600))

    delays = [tracker.next_delay(0.0) for _ in range(4)]

    assert delays == [100, 200, MAX_BACKOFF_SECONDS, MAX_BACKOFF_SECONDS]


def test_backoff_does_not_overflow_after_many_attempts() -> None:
    tracker = RestartTracker(
        RestartPolicy(max_attempts=9999, backoff_seconds=10, reset_after_seconds=600)
    )
    tracker.attempts = 1024

    assert tracker.next_delay(0.0) == MAX_BACKOFF_SECONDS
    assert tracker.attempts == 1025
    assert tracker.next_delay(0.0) == MAX_BACKOFF_SECONDS


def test_zero_backoff_does_not_overflow_after_many_attempts() -> None:
    tracker = RestartTracker(
        RestartPolicy(max_attempts=9999, backoff_seconds=0, reset_after_seconds=600)
    )
    tracker.attempts = 1024

    assert tracker.next_delay(0.0) == 0.0
    assert tracker.attempts == 1025


def test_small_backoff_still_reaches_the_cap_after_many_attempts() -> None:
    tracker = RestartTracker(
        RestartPolicy(max_attempts=9999, backoff_seconds=1e-9, reset_after_seconds=600)
    )
    tracker.attempts = 50

    assert tracker.next_delay(0.0) == MAX_BACKOFF_SECONDS


def test_long_uptime_resets_the_attempt_count() -> None:
    tracker = RestartTracker(RestartPolicy(max_attempts=2, backoff_seconds=5, reset_after_seconds=600))
    assert tracker.next_delay(1.0) == 5
    assert tracker.next_delay(1.0) == 10

    # 穩定跑了一段時間才又崩潰：視為偶發，重新從第一次算起
    assert tracker.next_delay(601.0) == 5
    assert tracker.attempts == 1


def test_zero_attempts_disables_restart() -> None:
    assert RestartTracker(RestartPolicy(max_attempts=0)).next_delay(0.0) is None


def test_policy_reads_settings(tmp_path: Path, monkeypatch) -> None:
    for name in (
        "ENGINE_RESTART_MAX_ATTEMPTS",
        "ENGINE_RESTART_BACKOFF_SECONDS",
        "ENGINE_RESTART_RESET_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env.API"
    env.write_text(
        "ENGINE_RESTART_MAX_ATTEMPTS=5\nENGINE_RESTART_BACKOFF_SECONDS=2.5\n"
        "ENGINE_RESTART_RESET_SECONDS=60\n",
        encoding="utf-8",
    )

    assert RestartPolicy.from_settings(Settings(_env_file=str(env))) == RestartPolicy(
        max_attempts=5, backoff_seconds=2.5, reset_after_seconds=60
    )
    assert RestartPolicy.from_settings(Settings(_env_file=str(tmp_path / "missing"))) == RestartPolicy()


def test_negative_attempts_rejected(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ENGINE_RESTART_MAX_ATTEMPTS", "-1")

    with pytest.raises(ValueError):
        Settings(_env_file=str(tmp_path / "missing"))


# ---------------------------------------------------------------------------
# cluster：只重啟崩潰的模型
# ---------------------------------------------------------------------------


class _ProcessEngine:
    """記錄 start/stop 的假引擎；``code`` 為 None 代表 vLLM 仍在執行。"""

    instances: ClassVar[list[_ProcessEngine]] = []
    fail_restart: ClassVar[bool] = False

    def __init__(self, settings=None, alias=None) -> None:
        self.settings = settings
        self.alias = alias
        self.code: int | None = None
        self.starts: list[bool] = []
        self.stops = 0
        # wait_ready=False 啟動後尚未通過 /health，is_running 要等 healthy 轉 True
        self.healthy = True
        _ProcessEngine.instances.append(self)

    def start(self, wait_ready: bool = True, timeout: int = 1800) -> None:
        if self.starts and _ProcessEngine.fail_restart:
            self.starts.append(wait_ready)
            raise OSError("port in use")
        self.starts.append(wait_ready)
        self.code = None
        self.healthy = wait_ready

    def stop(self) -> None:
        self.stops += 1

    def returncode(self) -> int | None:
        return self.code

    def is_running(self) -> bool:
        return self.code is None and self.healthy


@pytest.fixture
def process_engine(monkeypatch):
    _ProcessEngine.instances = []
    _ProcessEngine.fail_restart = False
    monkeypatch.setattr(cluster_module, "VLLMEngine", _ProcessEngine)
    monkeypatch.setattr(launcher_main, "VLLMEngine", _ProcessEngine)
    return _ProcessEngine


def _instances(*aliases: str, **restart) -> list[SimpleNamespace]:
    settings = {
        "engine_restart_max_attempts": 2,
        "engine_restart_backoff_seconds": 10.0,
        "engine_restart_reset_seconds": 600.0,
        **restart,
    }
    return [
        SimpleNamespace(
            alias=alias,
            settings=SimpleNamespace(
                model_name=alias, api_host="127.0.0.1", api_port=8100 + idx, **settings
            ),
        )
        for idx, alias in enumerate(aliases, start=1)
    ]


def _started_manager(*aliases: str, **restart) -> cluster_module.MultiModelEngineManager:
    manager = cluster_module.MultiModelEngineManager(_instances(*aliases, **restart))
    manager.start_all(wait_ready=True, startup_delay=0)
    for managed in manager._engines.values():
        managed.started_at = 0.0
        managed.ready_at = 0.0
    return manager


def test_crashed_model_restarts_alone_after_backoff(process_engine) -> None:
    manager = _started_manager("first", "second")
    first, second = process_engine.instances
    first.code = -9

    manager.check_engines(now=100.0)

    # 崩潰的模型先清理殘留程序，排定 10 秒後重啟；另一個模型完全不受影響
    assert first.stops == 1 and first.starts == [True]
    assert second.stops == 0 and second.starts == [True]

    manager.check_engines(now=105.0)
    assert first.starts == [True]

    manager.check_engines(now=110.0)
    assert first.starts == [True, False]
    assert second.starts == [True]
    assert not manager.all_given_up

    # 重啟後正常運作：不會再被重啟
    manager.check_engines(now=200.0)
    assert first.starts == [True, False]


def test_model_is_given_up_after_the_retry_limit(process_engine) -> None:
    manager = _started_manager("first", "second")
    first, second = process_engine.instances
    now = 100.0
    for expected_delay in (10.0, 20.0):
        first.code = 1
        manager.check_engines(now=now)
        now += expected_delay
        manager.check_engines(now=now)
        now += 1.0

    first.code = 1
    manager.check_engines(now=now)
    manager.check_engines(now=now + 1000)

    assert first.starts == [True, False, False]
    assert manager._engines["first"].given_up is True
    assert manager._engines["second"].given_up is False
    assert second.stops == 0
    assert not manager.all_given_up

    # second 也連續崩潰到上限：cluster 已沒有模型可服務
    now += 2000
    for _ in range(3):
        second.code = 1
        manager.check_engines(now=now)
        now += 100
        manager.check_engines(now=now)
        now += 1
    assert second.starts == [True, False, False]
    assert manager.all_given_up


def test_failed_restart_counts_as_an_attempt(process_engine) -> None:
    manager = _started_manager("only", engine_restart_max_attempts=2)
    (engine,) = process_engine.instances
    process_engine.fail_restart = True
    engine.code = 1

    manager.check_engines(now=100.0)
    manager.check_engines(now=110.0)  # 第 1 次重啟失敗 → 20 秒後再試
    manager.check_engines(now=130.0)  # 第 2 次重啟失敗 → 放棄

    assert engine.starts == [True, False, False]
    assert manager.all_given_up


def test_no_wait_start_reports_started_not_ready(process_engine, capsys) -> None:
    manager = cluster_module.MultiModelEngineManager(_instances("first", "second"))
    manager.start_all(wait_ready=False, startup_delay=0)

    out = capsys.readouterr().out
    assert "✓ 模型 first 已啟動（未等待就緒）" in out
    assert "✓ 模型 first 已就緒" not in out
    assert "全部 2 個模型已啟動（未等待就緒）" in out
    assert "全部 2 個模型已就緒" not in out
    assert all(m.loading and m.ready_at is None for m in manager._engines.values())


def test_wait_start_reports_ready(process_engine, capsys) -> None:
    manager = cluster_module.MultiModelEngineManager(_instances("first", "second"))
    manager.start_all(wait_ready=True, startup_delay=0)

    out = capsys.readouterr().out
    assert "✓ 模型 first 已就緒" in out
    assert "全部 2 個模型已就緒" in out
    assert not any(m.loading for m in manager._engines.values())
    assert all(m.ready_at is not None for m in manager._engines.values())


def test_simultaneous_crashes_restart_serially(process_engine) -> None:
    manager = _started_manager("first", "second", "third")
    first, second, third = process_engine.instances
    for engine in process_engine.instances:
        engine.code = 1

    manager.check_engines(now=100.0)
    assert all(m.restart_at == 110.0 for m in manager._engines.values())

    # 三個同時到期：這一輪只重啟第一個，其餘延後，避免同時載入量測顯存
    manager.check_engines(now=110.0)
    assert first.starts == [True, False]
    assert second.starts == [True]
    assert third.starts == [True]
    assert manager._engines["first"].loading is True

    manager.check_engines(now=115.0)
    assert second.starts == [True]

    # 第一個通過 /health 後，第二個才接著重啟；第三個等第二個就緒
    first.healthy = True
    manager.check_engines(now=120.0)
    assert manager._engines["first"].ready_at == 120.0
    assert manager._engines["first"].loading is False
    assert second.starts == [True, False]
    assert third.starts == [True]


def test_crash_is_detected_while_another_model_is_loading(process_engine) -> None:
    manager = _started_manager("first", "second")
    first, second = process_engine.instances

    first.code = 1
    manager.check_engines(now=100.0)
    manager.check_engines(now=110.0)  # first 重啟中，尚未就緒
    assert first.starts == [True, False]

    second.code = 1
    manager.check_engines(now=115.0)
    # second 的崩潰照樣被偵測、清理並排定重啟，但不插隊重啟
    assert second.stops == 1
    assert second.starts == [True]
    assert manager._engines["second"].restart_at == 125.0

    first.healthy = True
    manager.check_engines(now=130.0)
    assert second.starts == [True, False]


def test_loading_time_is_not_counted_toward_uptime(process_engine) -> None:
    manager = _started_manager("only")
    (engine,) = process_engine.instances

    engine.code = 1
    manager.check_engines(now=100.0)
    manager.check_engines(now=110.0)  # 第 1 次重啟，loading 中
    assert engine.starts == [True, False]

    # 載入 720 秒（超過 reset_after_seconds=600）才崩潰：從未就緒，uptime 計 0，
    # 重啟次數不得重置，退避應是第 2 次的 20 秒而非第 1 次的 10 秒
    engine.code = 1
    manager.check_engines(now=830.0)
    assert manager._engines["only"].restart_at == 850.0
    assert manager._engines["only"].given_up is False

    manager.check_engines(now=850.0)
    engine.code = 1
    manager.check_engines(now=1570.0)
    assert engine.starts == [True, False, False]
    assert manager._engines["only"].given_up is True


def test_uptime_counts_from_ready_not_process_start(process_engine) -> None:
    manager = _started_manager("only")
    (engine,) = process_engine.instances

    engine.code = 1
    manager.check_engines(now=100.0)
    manager.check_engines(now=110.0)  # 第 1 次重啟
    engine.healthy = True
    manager.check_engines(now=120.0)  # 就緒時間 120
    assert manager._engines["only"].ready_at == 120.0

    # 就緒後運行 601 秒才崩潰：視為偶發，重啟次數重置，退避回到 10 秒
    engine.code = 1
    manager.check_engines(now=721.0)
    assert manager._engines["only"].restart_at == 731.0
    assert manager._engines["only"].given_up is False


def test_ready_after_loading_timeout_is_still_probed(process_engine) -> None:
    manager = _started_manager("only")
    (engine,) = process_engine.instances

    engine.code = 1
    manager.check_engines(now=100.0)
    manager.check_engines(now=110.0)  # 第 1 次重啟，loading 中
    assert manager._engines["only"].loading is True

    # 載入超過 1800s 逾時解除獨佔，但程序還活著且尚未就緒
    manager.check_engines(now=1911.0)
    assert manager._engines["only"].loading is False
    assert manager._engines["only"].ready_at is None

    # 逾時之後仍要繼續探測：通過 /health 時補上 ready_at
    engine.healthy = True
    manager.check_engines(now=1912.0)
    assert manager._engines["only"].ready_at == 1912.0

    # 就緒後運行 601 秒才崩潰：視為偶發，attempts 重新從 1 開始（退避 10 秒）
    engine.code = 1
    manager.check_engines(now=1912.0 + 601.0)
    assert manager._engines["only"].restart_at == 1912.0 + 601.0 + 10.0
    assert manager._engines["only"].tracker.attempts == 1


def test_stop_all_retries_engine_interrupted_before_stopping(monkeypatch) -> None:
    class _FlakyStopEngine:
        instances: ClassVar[list[_FlakyStopEngine]] = []

        def __init__(self, settings=None, alias=None) -> None:
            self.alias = alias
            self.stopped = False
            self.stop_attempts = 0
            _FlakyStopEngine.instances.append(self)

        def start(self, wait_ready: bool = True, timeout: int = 1800) -> None:
            pass

        def stop(self) -> None:
            self.stop_attempts += 1
            if self.alias == "second" and self.stop_attempts == 1:
                raise KeyboardInterrupt("SIGTERM")  # 第一次還沒停掉就被打斷
            self.stopped = True

        def returncode(self) -> int | None:
            return None

        def is_running(self) -> bool:
            return not self.stopped

    monkeypatch.setattr(cluster_module, "VLLMEngine", _FlakyStopEngine)
    manager = cluster_module.MultiModelEngineManager(_instances("first", "second", "third"))
    manager.start_all(wait_ready=False, startup_delay=0)

    with pytest.raises(KeyboardInterrupt):
        manager.stop_all()

    by_alias = {engine.alias: engine for engine in _FlakyStopEngine.instances}
    assert all(engine.stopped for engine in by_alias.values())
    assert by_alias["second"].stop_attempts == 2


def test_rollback_retries_interrupted_stop(monkeypatch) -> None:
    class _FlakyRollbackEngine:
        instances: ClassVar[list[_FlakyRollbackEngine]] = []

        def __init__(self, settings=None, alias=None) -> None:
            self.alias = alias
            self.stopped = False
            self.stop_attempts = 0
            _FlakyRollbackEngine.instances.append(self)

        def start(self, wait_ready: bool = True, timeout: int = 1800) -> None:
            if self.alias == "second":
                raise TimeoutError("模型 second 未在期限內就緒")

        def stop(self) -> None:
            self.stop_attempts += 1
            if self.alias == "second" and self.stop_attempts == 1:
                raise KeyboardInterrupt("SIGTERM")
            self.stopped = True

        def returncode(self) -> int | None:
            return None

        def is_running(self) -> bool:
            return not self.stopped

    monkeypatch.setattr(cluster_module, "VLLMEngine", _FlakyRollbackEngine)
    manager = cluster_module.MultiModelEngineManager(_instances("first", "second"))

    with pytest.raises(KeyboardInterrupt):
        manager.start_all(wait_ready=True, startup_delay=0)

    by_alias = {engine.alias: engine for engine in _FlakyRollbackEngine.instances}
    assert all(engine.stopped for engine in by_alias.values())
    assert by_alias["second"].stop_attempts == 2


def test_cluster_launcher_exits_non_zero_when_every_model_gave_up(
    monkeypatch, process_engine
) -> None:
    monkeypatch.setattr(launcher_main._shutdown, "requested", False)
    monkeypatch.setenv(SERVICE_ENV_FILE_VAR, "unused")
    instances = _instances("only", engine_restart_max_attempts=1, engine_restart_backoff_seconds=0)
    monkeypatch.setattr(launcher_main, "resolve_env_file", lambda value: Path(str(value)))
    monkeypatch.setattr(launcher_main, "load_model_instances", lambda **_: instances)
    monkeypatch.setattr(launcher_main, "validate_cluster_resources", lambda _: None)
    # time 是同一個模組物件，這裡等於讓 launcher 主迴圈不真的等待
    monkeypatch.setattr(launcher_main.time, "sleep", lambda _seconds: None)

    def crash_on_every_start(self, wait_ready=True, timeout=1800):
        self.starts.append(wait_ready)
        self.code = 1

    monkeypatch.setattr(_ProcessEngine, "start", crash_on_every_start)
    args = SimpleNamespace(
        no_wait=False, timeout=1, base_env="unused", models_json="unused", skip_check=True,
        startup_delay=0.0, quantization="", tool_call_parser="", reasoning_parser="",
        kv_cache_dtype="",
    )

    with pytest.raises(SystemExit) as exc_info:
        launcher_main._run_cluster_mode(args)

    assert exc_info.value.code == 1
    (engine,) = process_engine.instances
    assert engine.starts == [True, False]
    assert engine.stops >= 2


# ---------------------------------------------------------------------------
# 單模型：崩潰後重啟，超過上限 launcher 以非 0 結束
# ---------------------------------------------------------------------------


class _FakeClock:
    """``time.monotonic``／``time.sleep`` 的替身：sleep 推進虛擬時鐘。"""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class _SingleEngine:
    """依 ``plans`` 模擬每一代程序的就緒與退出時間。

    每筆 plan 為 ``(ready_after, exit_after, exit_code, interrupt)``：
    啟動後 ``ready_after`` 秒 ``is_running()`` 才為 True（None＝永不就緒），
    ``exit_after`` 秒 ``returncode()`` 才回傳 ``exit_code``（None＝不自行退出）；
    ``interrupt`` 為 True 時第一次 ``returncode()`` 模擬收到 SIGTERM。
    時間一律取自 fixture 注入的虛擬時鐘。
    """

    instances: ClassVar[list[_SingleEngine]] = []
    plans: ClassVar[list] = []
    clock: ClassVar[_FakeClock | None] = None

    def __init__(self, settings=None, alias=None) -> None:
        self.settings = settings
        self.base_url = "http://127.0.0.1:8000"
        self.starts: list[bool] = []
        self.stops = 0
        self._process = None
        self._plan: tuple = (None, 0, 1, False)
        self._started_at = 0.0
        _SingleEngine.instances.append(self)

    def start(self, wait_ready: bool = True, timeout: int = 1800) -> None:
        # plans 用完還要再啟動代表監看邏輯多重啟了一次：直接失敗，不要沿用
        # 上一代的 plan 繼續跑，讓測試在這裡結束而不是無限迴圈。
        if not _SingleEngine.plans:
            raise AssertionError("plans 已用完，監看邏輯又啟動了一次引擎")
        self.starts.append(wait_ready)
        self._plan = _SingleEngine.plans.pop(0)
        self._started_at = _SingleEngine.clock.now if _SingleEngine.clock else 0.0
        self._process = object()

    def stop(self) -> None:
        self.stops += 1
        self._process = None

    def returncode(self) -> int | None:
        _ready_after, exit_after, exit_code, interrupt = self._plan
        if interrupt:
            launcher_main._request_shutdown(signal.SIGTERM, None)
        if (
            exit_after is not None
            and _SingleEngine.clock is not None
            and _SingleEngine.clock.now - self._started_at >= exit_after
        ):
            return exit_code
        return None

    def is_running(self) -> bool:
        ready_after = self._plan[0]
        return (
            ready_after is not None
            and _SingleEngine.clock is not None
            and _SingleEngine.clock.now - self._started_at >= ready_after
        )

    def print_status(self) -> None:
        pass


def _single_settings() -> SimpleNamespace:
    return SimpleNamespace(
        engine_restart_max_attempts=2,
        engine_restart_backoff_seconds=10.0,
        engine_restart_reset_seconds=600.0,
    )


@pytest.fixture
def single_engine(monkeypatch):
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    monkeypatch.setattr(launcher_main._shutdown, "requested", False)
    monkeypatch.setenv(SERVICE_ENV_FILE_VAR, "unused")
    _SingleEngine.instances = []
    _SingleEngine.plans = []
    clock = _FakeClock()
    _SingleEngine.clock = clock
    monkeypatch.setattr(launcher_main, "VLLMEngine", _SingleEngine)
    monkeypatch.setattr(launcher_main, "resolve_env_file", lambda value: Path(str(value)))
    monkeypatch.setattr(
        launcher_main,
        "get_settings",
        lambda env_file=None: _single_settings(),
    )
    monkeypatch.setattr(launcher_main.time, "sleep", clock.sleep)
    monkeypatch.setattr(launcher_main.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(sys, "argv", ["main.py", "single", "--skip-check", "--no-wait"])
    yield _SingleEngine, clock.sleeps
    for sig, handler in saved.items():
        signal.signal(sig, handler)


def test_single_model_gives_up_and_exits_non_zero(single_engine) -> None:
    engine_cls, sleeps = single_engine
    engine_cls.plans = [(None, 0, 1, False)] * 3

    with pytest.raises(SystemExit) as exc_info:
        launcher_main.main()

    assert exc_info.value.code == 1
    (engine,) = engine_cls.instances
    # 首次啟動 + 2 次重啟（重啟不等待就緒），之後放棄
    assert engine.starts == [False, False, False]
    assert sleeps == [10.0, 20.0]
    assert engine.stops >= 3


def test_single_model_restart_then_sigterm_stops_cleanly(single_engine) -> None:
    engine_cls, sleeps = single_engine
    engine_cls.plans = [(None, 0, -11, False), (None, None, None, True)]

    launcher_main.main()  # 正常結束，不 sys.exit

    (engine,) = engine_cls.instances
    assert engine.starts == [False, False]
    assert sleeps == [10.0]
    assert engine.stops >= 2


def test_single_model_loading_time_does_not_reset_restart_attempts(single_engine) -> None:
    engine_cls, sleeps = single_engine
    # 每次重啟都在載入 700 秒後、未就緒就退出：uptime 計 0，attempts 不得重置
    engine_cls.plans = [(None, 700, 1, False)] * 3
    engine = engine_cls(settings=_single_settings())
    engine.start(wait_ready=False)

    assert (
        launcher_main._supervise_single(engine, launcher_main.get_logger("Test"), wait_ready=False)
        == 1
    )
    assert engine.starts == [False, False, False]
    # 退避（大於輪詢間隔 2 秒的 sleep）應依第 1、2 次遞增，而非每次都回到 10 秒
    assert [s for s in sleeps if s > 2.0] == [10.0, 20.0]


def test_single_model_ready_uptime_resets_restart_attempts(single_engine) -> None:
    engine_cls, sleeps = single_engine
    engine_cls.plans = [
        (None, 700, 1, False),  # 首次啟動 wait_ready=True：就緒後運行 700 秒才崩潰
        (10, 710, 1, False),  # 重啟後 10 秒就緒、再運行 700 秒才崩潰
        (None, None, None, True),  # 第三代收到 SIGTERM，結束監看
    ]
    engine = engine_cls(settings=_single_settings())
    engine.start(wait_ready=True)

    with pytest.raises(KeyboardInterrupt):
        launcher_main._supervise_single(engine, launcher_main.get_logger("Test"), wait_ready=True)

    assert engine.starts == [True, False, False]
    # 兩次崩潰都運行超過 reset_after_seconds，退避都應回到第 1 次的 10 秒
    assert [s for s in sleeps if s > 2.0] == [10.0, 10.0]


# ---------------------------------------------------------------------------
# VLLMEngine：重啟接續寫日誌、清掉崩潰後殘留的子程序
# ---------------------------------------------------------------------------


def _engine_settings() -> SimpleNamespace:
    return SimpleNamespace(
        inject_env_vars=lambda: None,
        build_vllm_serve_args=lambda: ["--port", "1"],
        resolved_model_path="model",
        api_host="127.0.0.1",
        api_port=1,
    )


def test_restart_appends_to_the_model_log(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(engine_module, "LOGS_DIR", tmp_path)
    launched: list[list[str]] = []

    def fake_popen(cmd, stdout=None, **_kwargs):
        launched.append(cmd)
        stdout.write(f"run {len(launched)}\n")
        return SimpleNamespace(poll=lambda: 1, returncode=1, pid=999_999_999)

    monkeypatch.setattr(engine_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(VLLMEngine, "_kill_leftover_group", staticmethod(lambda _pgid: None))
    engine = VLLMEngine(settings=_engine_settings(), alias="model/a")

    engine.start(wait_ready=False)
    engine.stop()
    engine.start(wait_ready=False)
    engine.stop()

    log = (tmp_path / "model_a.log").read_text(encoding="utf-8")
    assert log.startswith("run 1\n")
    assert "重新啟動 vLLM" in log
    assert log.rstrip().endswith("run 2")
    assert engine.returncode() is None


def test_returncode_reports_exit_of_the_vllm_process() -> None:
    engine = VLLMEngine(settings=_engine_settings())
    assert engine.returncode() is None

    engine._process = SimpleNamespace(poll=lambda: None)
    assert engine.returncode() is None

    engine._process = SimpleNamespace(poll=lambda: -9)
    assert engine.returncode() == -9


@pytest.mark.skipif(sys.platform != "linux", reason="需要 /proc 與 POSIX 程序群組")
def test_stop_after_crash_kills_leftover_workers(tmp_path: Path) -> None:
    pid_file = tmp_path / "worker.pid"
    # 模擬 vLLM 主程序崩潰、但 worker 子程序還留在同一個程序群組
    leader = subprocess.Popen(
        ["sh", "-c", f'sleep 60 & echo $! > "{pid_file}"; exit 3'],
        start_new_session=True,
    )
    assert leader.wait(timeout=10) == 3
    worker = int(pid_file.read_text().strip())
    assert Path(f"/proc/{worker}").exists()

    engine = VLLMEngine(settings=_engine_settings())
    engine._process = leader
    assert engine.returncode() == 3

    engine.stop()

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        stat = Path(f"/proc/{worker}/stat")
        if not stat.exists() or stat.read_text().split(") ", 1)[1].startswith("Z"):
            break
        time.sleep(0.05)
    else:
        os.kill(worker, signal.SIGKILL)
        raise AssertionError("崩潰後殘留的 worker 沒有被清掉")
    assert engine.returncode() is None


def test_start_passes_api_key_via_env_not_command_line(monkeypatch, capsys) -> None:
    launched: list[list[str]] = []
    captured_env: dict[str, str] = {}

    def fake_popen(cmd, stdout=None, env=None, **_kwargs):
        launched.append(cmd)
        captured_env.update(env or {})
        return SimpleNamespace(poll=lambda: 1, returncode=1, pid=999_999_999)

    monkeypatch.setattr(engine_module.subprocess, "Popen", fake_popen)
    settings = SimpleNamespace(
        inject_env_vars=lambda: None,
        build_vllm_serve_args=lambda: ["--api-key", "secret-key", "--port", "1"],
        resolved_model_path="model",
        api_host="127.0.0.1",
        api_port=1,
        api_key="secret-key",
    )
    engine = VLLMEngine(settings=settings)

    engine.start(wait_ready=False)

    assert launched and "--api-key" not in launched[0] and "secret-key" not in launched[0]
    assert captured_env["VLLM_API_KEY"] == "secret-key"
    assert "secret-key" not in capsys.readouterr().out


def test_without_api_key_arg_removes_both_forms() -> None:
    assert engine_module._without_api_key_arg(["--api-key=secret", "--port", "1"]) == [
        "--port",
        "1",
    ]
    assert engine_module._without_api_key_arg(["--port", "1", "--api-key", "secret"]) == [
        "--port",
        "1",
    ]
    assert engine_module._without_api_key_arg(["--port", "1"]) == ["--port", "1"]


class _InterruptibleProcess:
    """第一次 wait() 被中斷（還沒送 SIGKILL），第二次 wait() 才正常返回。"""

    def __init__(self) -> None:
        self.pid = 1234
        self.wait_calls = 0
        self.signals: list[int] = []
        self.killed = False

    def poll(self):
        return None

    def wait(self, timeout=None):
        self.wait_calls += 1
        if self.wait_calls == 1:
            raise KeyboardInterrupt("SIGTERM")
        return 0

    def send_signal(self, sig) -> None:
        self.signals.append(sig)

    def kill(self) -> None:
        self.killed = True


def test_stop_interrupted_during_wait_still_sends_sigkill(monkeypatch) -> None:
    killpg_signals: list[int] = []
    if os.name != "nt":
        monkeypatch.setattr(engine_module.os, "getpgid", lambda _pid: _pid)
        monkeypatch.setattr(
            engine_module.os, "killpg", lambda _pgid, sig: killpg_signals.append(sig)
        )

    proc = _InterruptibleProcess()
    engine = VLLMEngine(settings=_engine_settings())
    engine._process = proc

    with pytest.raises(KeyboardInterrupt):
        engine.stop()

    # 第一次 wait 被中斷後仍要送 SIGKILL 並等程序結束，才重新丟出中斷
    assert proc.wait_calls == 2
    assert proc.killed or signal.SIGKILL in killpg_signals
    assert engine._process is None


@pytest.mark.parametrize(
    "make_error",
    [
        lambda: httpx.ConnectError("refused"),
        lambda: httpx.ReadTimeout("timeout"),
        lambda: httpx.ReadError("connection reset"),
        lambda: httpx.ConnectTimeout("timeout"),
        lambda: httpx.RemoteProtocolError("protocol error"),
    ],
)
def test_is_running_treats_any_httpx_error_as_not_running(monkeypatch, make_error) -> None:
    engine = VLLMEngine(settings=_engine_settings())
    engine._process = SimpleNamespace(poll=lambda: None)

    class _Client:
        def get(self, *_args, **_kwargs):
            raise make_error()

    monkeypatch.setattr(engine, "_get_http_client", lambda: _Client())

    assert engine.is_running() is False


def test_is_running_reports_health_status(monkeypatch) -> None:
    engine = VLLMEngine(settings=_engine_settings())
    engine._process = SimpleNamespace(poll=lambda: None)

    class _Client:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

        def get(self, *_args, **_kwargs):
            return SimpleNamespace(status_code=self.status_code)

    monkeypatch.setattr(engine, "_get_http_client", lambda: _Client(200))
    assert engine.is_running() is True
    monkeypatch.setattr(engine, "_get_http_client", lambda: _Client(503))
    assert engine.is_running() is False
