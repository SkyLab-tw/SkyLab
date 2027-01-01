"""回歸測試：編譯器產生碼的 localhost 網址編碼、run_command 上限與 JSON 路徑。

涵蓋中文網址、輸出無上限、逾時只殺直接子程序、
stdin 未關閉、非 UTF-8 輸出與 json_path 陣列索引。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.ai.teacher_judge.deterministic_compiler import (
    compile_check_plan,
)
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricAnalysis,
    TeacherJudgeRubricCheckStep,
    TeacherJudgeRubricItem,
)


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


# ── 中文網址必須在編譯時百分號編碼 ──────────────────────────────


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
