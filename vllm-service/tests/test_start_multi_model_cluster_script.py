"""start_multi_model_cluster.sh 與 start_single_model.sh 的回歸測試。

PID 檔留在專案目錄的 .runtime/，只用 kill -0 檢查會把 PID 被重用的其他
程序誤報成「已在背景執行中」；launcher 正在關閉時 PID 仍活著，腳本會
誤報已在執行中而不啟動新的；nohup 後也不檢查子程序是否還活著，會把
預檢查失敗或參數錯誤的立即失敗誤報成「已背景啟動」。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT_ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(os.name == "nt", reason="啟動腳本只在 Linux 上執行")

# 每支腳本的識別資料：PID／stopping 檔名與啟動模式（main.py 的第一個
# 參數），另一支腳本的模式用來驗證「不是本服務的 launcher 不算已在執行」。
KINDS = {
    "cluster": {
        "script": "start_multi_model_cluster.sh",
        "pid_file": "multi-model-cluster.pid",
        "stopping_file": "multi-model-cluster.stopping",
        "mode": "cluster",
        "other_mode": "single",
    },
    "single": {
        "script": "start_single_model.sh",
        "pid_file": "single-model.pid",
        "stopping_file": "single-model.stopping",
        "mode": "single",
        "other_mode": "cluster",
    },
}

FAKE_PYTHON = r"""#!/usr/bin/env bash
if [[ -n "${FAKE_LAUNCH_MARKER:-}" ]]; then
    printf '%s\n' "$$" >> "$FAKE_LAUNCH_MARKER"
fi
if [[ -n "${FAKE_STOPPING_ENV_CAPTURE:-}" ]]; then
    printf '%s\n' "${VLLM_STOPPING_MARKER_FILE:-}" > "$FAKE_STOPPING_ENV_CAPTURE"
fi
if [[ "${FAKE_PYTHON_MODE:-run}" == "fail" ]]; then
    echo "fake pre-check failed" >&2
    exit 1
fi
exec sleep 30
"""

SLEEPING_MAIN = "import time\ntime.sleep(30)\n"

# 模擬正在關閉的 launcher：寫下 stopping 標記（自己的 PID）後睡幾秒
# 再結束，期間命令列仍含 main.py 與啟動模式。
STOPPING_MAIN = r"""import os
import time
from pathlib import Path

marker = os.environ.get("FAKE_STOPPING_FILE")
if marker:
    Path(marker).write_text(f"{os.getpid()}\n", encoding="utf-8")
time.sleep(float(os.environ.get("FAKE_STOPPING_DELAY", "2")))
"""


def _kind_info(kind: str) -> dict:
    return KINDS[kind]


def _make_project(tmp_path: Path, kind: str = "cluster") -> Path:
    """把腳本複製到暫存專案，並放一個假的 .venv/bin/python。"""
    info = _kind_info(kind)
    project = tmp_path / f"project-{kind}"
    project.mkdir()
    (project / info["script"]).write_text(
        (SCRIPT_ROOT / info["script"]).read_text(encoding="utf-8"), encoding="utf-8"
    )
    venv_bin = project / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    fake_python = venv_bin / "python"
    fake_python.write_text(FAKE_PYTHON, encoding="utf-8")
    fake_python.chmod(0o755)
    return project


def _run_script(
    project: Path,
    kind: str = "cluster",
    mode: str = "run",
    timeout: int = 20,
    extra_env: dict | None = None,
) -> subprocess.CompletedProcess:
    info = _kind_info(kind)
    marker = project / "launched.txt"
    env = {
        **os.environ,
        "FAKE_PYTHON_MODE": mode,
        "FAKE_LAUNCH_MARKER": str(marker),
        **(extra_env or {}),
    }
    return subprocess.run(
        ["bash", str(project / info["script"])],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        env=env,
    )


def _pid_file(project: Path, kind: str = "cluster") -> Path:
    return project / ".runtime" / _kind_info(kind)["pid_file"]


def _stopping_file(project: Path, kind: str = "cluster") -> Path:
    return project / ".runtime" / _kind_info(kind)["stopping_file"]


def _read_pid(project: Path, kind: str = "cluster") -> int:
    return int(_pid_file(project, kind).read_text(encoding="utf-8").strip())


def _kill_pid(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


def _stop_pid_file(project: Path, kind: str = "cluster") -> None:
    try:
        if _pid_file(project, kind).exists():
            _kill_pid(_read_pid(project, kind))
    except (OSError, ValueError):
        pass


def _start_sleeping_main(project: Path, *args: str) -> subprocess.Popen:
    main_py = project / "main.py"
    main_py.write_text(SLEEPING_MAIN, encoding="utf-8")
    return subprocess.Popen([sys.executable, str(main_py), *args])


def _start_stopping_launcher(project: Path, kind: str, delay: int = 2) -> subprocess.Popen:
    info = _kind_info(kind)
    main_py = project / "main.py"
    main_py.write_text(STOPPING_MAIN, encoding="utf-8")
    stopping = _stopping_file(project, kind)
    stopping.parent.mkdir(parents=True, exist_ok=True)
    env = {
        **os.environ,
        "FAKE_STOPPING_FILE": str(stopping),
        "FAKE_STOPPING_DELAY": str(delay),
    }
    process = subprocess.Popen([sys.executable, str(main_py), info["mode"]], env=env)
    deadline = time.monotonic() + 5
    while not stopping.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    if not stopping.exists():
        process.terminate()
        process.wait(timeout=10)
        raise AssertionError("假 launcher 沒有寫下 stopping 標記")
    return process


def _write_pid_file(project: Path, kind: str, pid: int) -> None:
    _pid_file(project, kind).parent.mkdir(parents=True, exist_ok=True)
    _pid_file(project, kind).write_text(f"{pid}\n", encoding="utf-8")


@pytest.mark.parametrize("kind", ["cluster", "single"])
def test_running_launcher_is_reported_without_starting_another(tmp_path, kind) -> None:
    project = _make_project(tmp_path, kind)
    launcher = _start_sleeping_main(project, _kind_info(kind)["mode"])
    try:
        _write_pid_file(project, kind, launcher.pid)

        result = _run_script(project, kind)

        assert result.returncode == 0, result.stderr
        assert "已在背景執行中" in result.stdout
        assert _read_pid(project, kind) == launcher.pid
        assert not (project / "launched.txt").exists()
    finally:
        launcher.terminate()
        launcher.wait(timeout=10)


@pytest.mark.parametrize("kind", ["cluster", "single"])
def test_pid_reused_by_unrelated_process_starts_a_new_launcher(tmp_path, kind) -> None:
    project = _make_project(tmp_path, kind)
    dummy = subprocess.Popen(["sleep", "30"])
    try:
        _write_pid_file(project, kind, dummy.pid)

        result = _run_script(project, kind)

        assert result.returncode == 0, result.stderr
        assert "已背景啟動" in result.stdout
        new_pid = _read_pid(project, kind)
        assert new_pid != dummy.pid
        assert (project / "launched.txt").read_text(encoding="utf-8").strip() == str(new_pid)
        # 被重用的 PID 屬於別的程序，腳本不該去結束它。
        assert dummy.poll() is None
    finally:
        _stop_pid_file(project, kind)
        dummy.terminate()
        dummy.wait(timeout=10)


@pytest.mark.parametrize("kind", ["cluster", "single"])
def test_other_mode_process_in_pid_file_is_not_treated_as_running(tmp_path, kind) -> None:
    project = _make_project(tmp_path, kind)
    other = _start_sleeping_main(project, _kind_info(kind)["other_mode"])
    try:
        _write_pid_file(project, kind, other.pid)

        result = _run_script(project, kind)

        assert result.returncode == 0, result.stderr
        assert "已背景啟動" in result.stdout
        assert _read_pid(project, kind) != other.pid
    finally:
        _stop_pid_file(project, kind)
        other.terminate()
        other.wait(timeout=10)


@pytest.mark.parametrize("kind", ["cluster", "single"])
def test_non_numeric_pid_file_is_replaced_with_a_new_launcher(tmp_path, kind) -> None:
    project = _make_project(tmp_path, kind)
    _write_pid_file(project, kind, 0)  # 先建目錄
    _pid_file(project, kind).write_text("not-a-pid\n", encoding="utf-8")

    result = _run_script(project, kind)

    assert result.returncode == 0, result.stderr
    assert "已背景啟動" in result.stdout
    assert (project / "launched.txt").exists()
    _stop_pid_file(project, kind)


@pytest.mark.parametrize("kind", ["cluster", "single"])
def test_launcher_that_exits_immediately_is_reported_as_failure(tmp_path, kind) -> None:
    project = _make_project(tmp_path, kind)
    started = time.monotonic()

    result = _run_script(project, kind, mode="fail")

    elapsed = time.monotonic() - started
    assert result.returncode != 0
    assert "啟動後立刻結束" in result.stderr
    assert "fake pre-check failed" in result.stderr
    assert not _pid_file(project, kind).exists()
    # 應該在第一個檢查週期就發現子程序已死，不必等滿存活確認的秒數。
    assert elapsed < 10


@pytest.mark.parametrize("kind", ["cluster", "single"])
def test_successful_launch_reports_only_after_child_stays_alive(tmp_path, kind) -> None:
    project = _make_project(tmp_path, kind)
    capture = project / "stopping-env.txt"
    started = time.monotonic()

    result = _run_script(
        project, kind, extra_env={"FAKE_STOPPING_ENV_CAPTURE": str(capture)}
    )

    elapsed = time.monotonic() - started
    try:
        assert result.returncode == 0, result.stderr
        assert "已背景啟動" in result.stdout
        pid = _read_pid(project, kind)
        os.kill(pid, 0)
        # 腳本要等存活確認期間（預設 5 秒）才回報成功。
        assert elapsed >= 4.5
        # 啟動腳本要把 stopping 標記路徑以環境變數傳給 main.py。
        assert capture.read_text(encoding="utf-8").strip() == str(
            _stopping_file(project, kind)
        )
    finally:
        _stop_pid_file(project, kind)


@pytest.mark.parametrize("kind", ["cluster", "single"])
def test_stopping_launcher_is_waited_for_before_starting_a_new_one(tmp_path, kind) -> None:
    project = _make_project(tmp_path, kind)
    old = _start_stopping_launcher(project, kind, delay=2)
    try:
        _write_pid_file(project, kind, old.pid)

        result = _run_script(project, kind)

        assert result.returncode == 0, result.stderr
        assert "正在關閉" in result.stderr
        assert "已背景啟動" in result.stdout
        # 舊 launcher 是正常關閉，不是 PID 被重用，不可印重用訊息。
        assert "可能已被其他程序重用" not in result.stdout
        new_pid = _read_pid(project, kind)
        assert new_pid != old.pid
        assert (project / "launched.txt").read_text(encoding="utf-8").strip() == str(new_pid)
        # 啟動新的之前舊 launcher 必須已結束，不可並存。
        assert old.poll() is not None
        assert not _stopping_file(project, kind).exists()
    finally:
        _stop_pid_file(project, kind)
        if old.poll() is None:
            old.terminate()
            old.wait(timeout=10)


@pytest.mark.parametrize("kind", ["cluster", "single"])
def test_stopping_launcher_timeout_exits_nonzero_without_starting(tmp_path, kind) -> None:
    project = _make_project(tmp_path, kind)
    old = _start_stopping_launcher(project, kind, delay=30)
    try:
        _write_pid_file(project, kind, old.pid)

        result = _run_script(
            project, kind, extra_env={"VLLM_STOPPING_WAIT_SECONDS": "2"}
        )

        assert result.returncode != 0
        assert "正在關閉" in result.stderr
        assert "仍未結束" in result.stderr
        assert not (project / "launched.txt").exists()
        assert _read_pid(project, kind) == old.pid
        assert old.poll() is None
    finally:
        if old.poll() is None:
            old.terminate()
            old.wait(timeout=10)


@pytest.mark.parametrize("kind", ["cluster", "single"])
def test_stale_stopping_marker_does_not_block_already_running_launcher(
    tmp_path, kind
) -> None:
    project = _make_project(tmp_path, kind)
    launcher = _start_sleeping_main(project, _kind_info(kind)["mode"])
    try:
        _write_pid_file(project, kind, launcher.pid)
        _stopping_file(project, kind).write_text(f"{launcher.pid + 1000}\n", encoding="utf-8")

        result = _run_script(project, kind)

        assert result.returncode == 0, result.stderr
        assert "已在背景執行中" in result.stdout
        assert _read_pid(project, kind) == launcher.pid
        assert not (project / "launched.txt").exists()
        # 標記內的 PID 與 launcher 不符是過期的，腳本要刪掉它。
        assert not _stopping_file(project, kind).exists()
    finally:
        launcher.terminate()
        launcher.wait(timeout=10)
