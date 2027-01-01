"""回歸測試：編譯器產生碼的 localhost 網址編碼、run_command 上限與 JSON 路徑。

涵蓋中文網址、輸出無上限、逾時只殺直接子程序、
stdin 未關閉、非 UTF-8 輸出與 json_path 陣列索引。
"""

from __future__ import annotations

import json
import os
import runpy
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.ai.teacher_judge.deterministic_compiler import (
    _policy_view_plan,
    _render_script,
    canonicalize_check_plan,
    compile_check_plan,
)
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricAnalysis,
    TeacherJudgeRubricCheckStep,
    TeacherJudgeRubricItem,
)
from app.ai.teacher_judge.script_policy import check_script_policy
from app.ai.teacher_judge.script_quality_validator import check_script_quality


def _analysis(
    collector: dict[str, object],
    assertion: dict[str, object] | None,
    *,
    judgement_mode: str = "ai",
) -> TeacherJudgeRubricAnalysis:
    return TeacherJudgeRubricAnalysis(
        items=[
            TeacherJudgeRubricItem(
                id="item-1",
                title="check item",
                detectable="auto",
                judgement_mode=judgement_mode,  # type: ignore[arg-type]
                detection_method="typed collector",
                target_node_key="web",
                check_steps=[
                    TeacherJudgeRubricCheckStep(
                        id="check-1",
                        title="check step",
                        collector=collector,
                        assertion=assertion,
                    )
                ],
            )
        ]
    )


def _execute(script: str, tmp_path: Path) -> tuple[dict[str, object], float]:
    script_path = tmp_path / "compiled_script.py"
    script_path.write_text(script, encoding="utf-8")
    start = time.monotonic()
    completed = subprocess.run(
        [sys.executable, str(script_path)],
        capture_output=True,
        timeout=60,
        check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    elapsed = time.monotonic() - start
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")
    return json.loads(completed.stdout.decode("utf-8")), elapsed


def _run_command_payload(
    tmp_path: Path,
    student_source: str,
    assertion: dict[str, object],
    *,
    timeout_seconds: int = 30,
) -> tuple[dict[str, object], float]:
    student = tmp_path / "student.py"
    student.write_text(student_source, encoding="utf-8")
    script, _, _, _ = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": [sys.executable, str(student)],
                "timeout_seconds": timeout_seconds,
            },
            assertion,
        ),
        target_node_key="web",
    )
    return _execute(script, tmp_path)


def _run_command_check(
    tmp_path: Path,
    student_source: str,
    assertion: dict[str, object],
    *,
    timeout_seconds: int = 30,
) -> tuple[dict[str, object], dict[str, object]]:
    student = tmp_path / "student.py"
    student.write_text(student_source, encoding="utf-8")
    script, _, _, _ = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": [sys.executable, str(student)],
                "timeout_seconds": timeout_seconds,
            },
            assertion,
        ),
        target_node_key="web",
    )
    payload, _ = _execute(script, tmp_path)
    check = payload["checks"][0]
    try:
        raw = json.loads(check["raw"])
    except json.JSONDecodeError:
        # raw 被 record_check 截斷時不是完整 JSON，呼叫端改看 evidence。
        raw = {}
    return check, raw


# ── 中文網址必須在編譯時百分號編碼 ──────────────────────────────


def test_render_script_percent_encodes_chinese_localhost_url() -> None:
    """繞過 schema 直接餵未編碼網址時，產生碼仍不可原樣輸出中文路徑。"""
    plan = {
        "items": [
            {
                "id": "item-1",
                "title": "check item",
                "target_node_key": "web",
                "peer_node_key": None,
                "judgement_mode": "system",
                "check_steps": [
                    {
                        "id": "check-1",
                        "title": "check step",
                        "collector": {
                            "type": "localhost_http",
                            "method": "GET",
                            "url": "http://localhost/首頁?關鍵字=中文",
                            "timeout_seconds": 5,
                            "max_chars": 2000,
                        },
                        "assertion": {"type": "text_contains", "expected": "healthy"},
                        "judgement_mode": "system",
                    }
                ],
            }
        ]
    }
    script = _render_script(plan)
    # PLAN 本體保留原始網址；送出請求的那一行必須是百分號編碼。
    request_line = next(
        line for line in script.splitlines() if "urllib.request.Request" in line
    )
    assert "%E9%A6%96%E9%A0%81" in request_line  # 首頁
    assert "首頁" not in request_line
    assert "中文" not in request_line


def test_localhost_http_chinese_url_reaches_server(tmp_path: Path) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server handler name
            if self.path == "/%E9%A6%96%E9%A0%81":
                body = b"healthy"
                self.send_response(200)
            else:
                body = b"not found"
                self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        script, policy, _, _ = compile_check_plan(
            _analysis(
                {
                    "type": "localhost_http",
                    "method": "GET",
                    "url": f"http://127.0.0.1:{port}/首頁",
                    "timeout_seconds": 5,
                    "max_chars": 2000,
                },
                {"type": "text_contains", "expected": "healthy"},
            ),
            target_node_key="web",
        )
        assert policy["approved"] is True
        payload, _ = _execute(script, tmp_path)
        assert payload["checks"][0]["status"] == "pass", payload["checks"][0]
    finally:
        server.shutdown()
        server.server_close()


# ── stdin 關閉，讀輸入的程式立刻收到 EOF ───────────────────────


def test_command_stdin_is_closed_so_input_gets_eof_immediately(tmp_path: Path) -> None:
    student = tmp_path / "student.py"
    student.write_text(
        "try:\n"
        "    data = input()\n"
        "    print('got', data)\n"
        "except EOFError:\n"
        "    print('eof')\n",
        encoding="utf-8",
    )
    script, _, _, _ = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": [sys.executable, str(student)],
                "timeout_seconds": 3,
            },
            {"type": "returncode_equals", "expected": 0},
        ),
        target_node_key="web",
    )
    script_path = tmp_path / "compiled_script.py"
    script_path.write_text(script, encoding="utf-8")
    # 保持腳本行程的 stdin 管線開著：若 run_command 沒有把子程序的 stdin
    # 導向 /dev/null，input() 會等滿步驟時限才被判逾時。
    process = subprocess.Popen(
        [sys.executable, str(script_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    try:
        stdout = process.stdout.read() if process.stdout is not None else b""
        process.wait(timeout=10)
    finally:
        if process.stdin is not None:
            process.stdin.close()
    assert process.returncode == 0, (
        process.stderr.read() if process.stderr is not None else b""
    )
    payload = json.loads(stdout.decode("utf-8"))
    check = payload["checks"][0]
    assert check["status"] == "pass", check["evidence"]
    assert "eof" in check["evidence"]
    assert "command_timeout" not in json.dumps(payload, ensure_ascii=False)


# ── 非 UTF-8 輸出不可把成功執行變成指令無法執行 ─────────────────


def test_command_non_utf8_output_keeps_returncode(tmp_path: Path) -> None:
    check, raw = _run_command_check(
        tmp_path,
        "import sys\nsys.stdout.buffer.write(b'\\xa4\\xa4 ok\\n')\nsys.stdout.buffer.flush()\n",
        {"type": "returncode_equals", "expected": 0},
    )
    assert check["status"] == "pass", check["evidence"]
    assert raw["returncode"] == 0
    assert "�" in raw["stdout"]


# ── 輸出超過上限要截斷並標記，不可無限累積 ───────────────────────


def test_command_output_over_limit_is_truncated_and_unknown(tmp_path: Path) -> None:
    # raw 會被 record_check 截斷到 RESULT_TEXT_LIMIT，無法整包解析；
    # incomplete 時 judge 的 evidence 直接是截斷訊息。
    check, _ = _run_command_check(
        tmp_path,
        "print('x' * 200000)\nprint('needle')\n",
        {"type": "text_contains", "expected": "needle"},
    )
    assert check["status"] == "unknown"
    assert "超過收集上限" in check["evidence"]


def test_command_output_over_limit_returncode_equals_still_passes(
    tmp_path: Path,
) -> None:
    payload, _ = _run_command_payload(
        tmp_path,
        "print('x' * 200000)\n",
        {"type": "returncode_equals", "expected": 0},
    )
    check = payload["checks"][0]
    assert check["status"] == "pass", check["evidence"]
    assert payload["errors"] == []
    # raw 會被 record_check 截斷到結果上限，無法整包解析；通過時
    # content_truncated 不可留在 raw 裡被步驟包裝誤記成錯誤。
    assert '"error_code": "content_truncated"' not in check["raw"]


def test_command_output_over_limit_returncode_mismatch_is_fail(tmp_path: Path) -> None:
    payload, _ = _run_command_payload(
        tmp_path,
        "import sys\nprint('x' * 200000)\nsys.exit(3)\n",
        {"type": "returncode_equals", "expected": 0},
    )
    check = payload["checks"][0]
    assert check["status"] == "fail", check["evidence"]
    assert "實際為 3" in check["evidence"]


def test_command_output_over_limit_text_contains_stays_unknown(tmp_path: Path) -> None:
    payload, _ = _run_command_payload(
        tmp_path,
        "print('x' * 200000)\nprint('needle')\n",
        {"type": "text_contains", "expected": "needle"},
    )
    assert payload["checks"][0]["status"] == "unknown"


# ── json_path_equals 支援陣列索引，找不到回 unknown ─────────────


@pytest.mark.parametrize(
    ("path", "expected", "status"),
    [
        ("$.items[0].name", "apple", "pass"),
        ("$.items[1].name", "pear", "pass"),
        ("$['a.b']", 42, "pass"),
        ("items[0].name", "apple", "pass"),
        ("$.missing", None, "unknown"),
        ("$.items[9].name", "x", "unknown"),
        ("$.items.name", "apple", "unknown"),
    ],
)
def test_json_path_equals_array_index_and_missing(
    tmp_path: Path, path: str, expected: object, status: str
) -> None:
    check, raw = _run_command_check(
        tmp_path,
        "import json\nprint(json.dumps({'items': [{'name': 'apple'}, {'name': 'pear'}], 'a.b': 42}))\n",
        {"type": "json_path_equals", "path": path, "expected": expected},
    )
    assert check["status"] == status, (path, check["evidence"])
    if status == "unknown":
        assert raw["error_code"] == "json_path_not_found"


# ── 逾時要連同子程序一起收掉（POSIX fork 實作）──────────────────


@pytest.mark.skipif(os.name != "posix", reason="fork/killpg 實作只在 POSIX 執行端使用")
def test_command_timeout_kills_grandchild(tmp_path: Path) -> None:
    marker = tmp_path / "grandchild-alive"
    grandchild = tmp_path / "grandchild.py"
    grandchild.write_text(
        "import time\nfrom pathlib import Path\ntime.sleep(2)\n"
        f"Path({str(marker)!r}).write_text('alive')\n",
        encoding="utf-8",
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, {str(grandchild)!r}])\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    script, _, _, _ = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": [sys.executable, str(parent)],
                "timeout_seconds": 1,
            },
            {"type": "returncode_equals", "expected": 0},
        ),
        target_node_key="web",
    )
    payload, _ = _execute(script, tmp_path)
    check = payload["checks"][0]
    assert check["status"] == "unknown"
    assert json.loads(check["raw"])["error_code"] == "command_timeout"
    time.sleep(3)
    assert not marker.exists(), "逾時後孫程序仍留在機器上"


@pytest.mark.skipif(os.name != "posix", reason="fork/killpg 實作只在 POSIX 執行端使用")
def test_command_detached_child_holding_stdout_does_not_block(tmp_path: Path) -> None:
    payload, elapsed = _run_command_payload(
        tmp_path,
        "import subprocess, sys\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(25)'], start_new_session=True)\n"
        "print('done')\n",
        {"type": "returncode_equals", "expected": 0},
        timeout_seconds=3,
    )
    assert payload["checks"][0]["status"] == "pass", payload["checks"][0]
    assert elapsed < 10


@pytest.mark.skipif(os.name != "posix", reason="fork/killpg 實作只在 POSIX 執行端使用")
def test_run_command_exec_failure_reports_command_exception(tmp_path: Path) -> None:
    script, _, _, _ = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": ["python3", "/srv/student/main.py"],
                "timeout_seconds": 5,
            },
            {"type": "returncode_equals", "expected": 0},
        ),
        target_node_key="web",
    )
    script_path = tmp_path / "compiled_script.py"
    script_path.write_text(script, encoding="utf-8")
    namespace = runpy.run_path(str(script_path), run_name="not_main")
    result = namespace["run_command"](["definitely-not-a-real-command-xyz"], 5)
    assert result["error_code"] == "command_exception"
    assert result["returncode"] is None
    assert "指令無法執行" in result["error_message"]


def test_compiled_script_does_not_use_waitstatus_to_exitcode() -> None:
    """學生機器的 Python 可能早於 3.9，產生碼不可用只有 3.9 才有的
    ``os.waitstatus_to_exitcode``，否則每個 POSIX 指令步驟都會變成 unknown。"""
    script, _, _, _ = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": ["python3", "/srv/student/main.py"],
                "timeout_seconds": 5,
            },
            {"type": "returncode_equals", "expected": 0},
        ),
        target_node_key="web",
    )
    assert "waitstatus_to_exitcode" not in script


@pytest.mark.skipif(os.name != "posix", reason="fork/killpg 實作只在 POSIX 執行端使用")
def test_run_command_returncode_without_waitstatus_to_exitcode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """移除 ``os.waitstatus_to_exitcode`` 模擬舊版 Python 後，run_command 仍要
    正確換算正常結束、非零結束與被訊號結束的 returncode。"""
    script, _, _, _ = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": ["python3", "/srv/student/main.py"],
                "timeout_seconds": 5,
            },
            {"type": "returncode_equals", "expected": 0},
        ),
        target_node_key="web",
    )
    script_path = tmp_path / "compiled_script.py"
    script_path.write_text(script, encoding="utf-8")
    namespace = runpy.run_path(str(script_path), run_name="not_main")
    run_command = namespace["run_command"]
    monkeypatch.delattr(os, "waitstatus_to_exitcode", raising=False)
    assert run_command([sys.executable, "-c", "pass"], 5)["returncode"] == 0
    assert (
        run_command([sys.executable, "-c", "import sys; sys.exit(3)"], 5)["returncode"]
        == 3
    )
    assert (
        run_command(
            [
                sys.executable,
                "-c",
                "import os, signal; os.kill(os.getpid(), signal.SIGTERM)",
            ],
            5,
        )["returncode"]
        == -15
    )


# ── 產生碼的 run_command 形狀仍要通過靜態契約 ──────────────────────────


def test_generated_run_command_passes_policy_and_quality() -> None:
    analysis = _analysis(
        {
            "type": "command",
            "argv": ["python3", "/srv/student/main.py"],
            "timeout_seconds": 30,
        },
        {"type": "returncode_equals", "expected": 0},
    )
    plan = canonicalize_check_plan(analysis, target_node_key="web")
    policy_view = _render_script(_policy_view_plan(plan))
    assert check_script_policy(policy_view)["approved"] is True
    assert check_script_quality(policy_view)["approved"] is True
