"""Contracts for the typed Check Plan and deterministic script compiler."""

from __future__ import annotations

import argparse
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from app.ai.teacher_judge.deterministic_compiler import (
    CHECK_PLAN_SCHEMA_VERSION,
    DETERMINISTIC_COMPILER_VERSION,
    CheckPlanContractError,
    canonicalize_check_plan,
    compile_check_plan,
)
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricAnalysis,
    TeacherJudgeRubricCheckStep,
    TeacherJudgeRubricItem,
)
from app.ai.teacher_judge.script_policy import (
    check_peer_runtime_policy,
    validate_managed_script_output,
)


def _analysis(
    collector: dict[str, object],
    assertion: dict[str, object] | None,
    *,
    judgement_mode: str = "ai",
    peer_node_key: str | None = None,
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
                peer_node_key=peer_node_key,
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


def test_command_plan_compiles_deterministically_and_has_stable_contract() -> None:
    analysis = _analysis(
        {
            "type": "command",
            "argv": ["python3", "/srv/student/main.py"],
            "timeout_seconds": 30,
        },
        {"type": "returncode_equals", "expected": 0},
    )

    first = compile_check_plan(analysis, target_node_key="web")
    second = compile_check_plan(analysis, target_node_key="web")

    assert first[0] == second[0]
    assert first[3]["schema_version"] == CHECK_PLAN_SCHEMA_VERSION
    assert first[3]["compiler_version"] == DETERMINISTIC_COMPILER_VERSION
    assert first[1]["approved"] is True
    assert first[1]["quality_approved"] is True
    assert first[2]["mode"] == "deterministic_compiler"
    assert "vllm" not in first[0].lower()


@pytest.mark.parametrize(
    ("collector", "assertion", "judgement_mode", "peer_node_key"),
    [
        (
            {
                "type": "file_text",
                "path": "/var/log/app.log",
                "encoding": "utf-8",
                "read_mode": "tail",
                "lines": 20,
                "max_chars": 4000,
            },
            None,
            "teacher",
            None,
        ),
        (
            {"type": "file_stat", "path": "/tmp/ready.marker"},
            {"type": "exists", "expected": True},
            "ai",
            None,
        ),
        (
            {
                "type": "localhost_http",
                "method": "GET",
                "url": "http://127.0.0.1:8000/health",
                "timeout_seconds": 5,
                "max_chars": 2000,
            },
            {"type": "text_contains", "expected": "healthy"},
            "ai",
            None,
        ),
        (
            {"type": "peer_ping", "timeout_seconds": 5},
            {"type": "returncode_equals", "expected": 0},
            "ai",
            "db",
        ),
    ],
)
def test_each_v1_collector_compiles(
    collector: dict[str, object],
    assertion: dict[str, object] | None,
    judgement_mode: str,
    peer_node_key: str | None,
) -> None:
    script, policy, review, _ = compile_check_plan(
        _analysis(
            collector,
            assertion,
            judgement_mode=judgement_mode,
            peer_node_key=peer_node_key,
        ),
        target_node_key="web",
    )

    assert policy["approved"] is True
    assert review["approved"] is True
    if peer_node_key:
        peer_policy = check_peer_runtime_policy(
            script,
            {
                "items": [
                    {
                        "id": "item-1",
                        "target_node_key": "web",
                        "peer_node_key": peer_node_key,
                        "detectable": "auto",
                        "check_steps": [
                            {
                                "collector": {
                                    "type": "peer_ping",
                                }
                            }
                        ],
                    }
                ]
            },
        )
        assert peer_policy["approved"] is True


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8080/password-reset",
        "http://localhost:8080/reset",
        "http://localhost:8080/api/fix",
        "http://localhost:8080/api/shutdown",
        "http://[::1]:8000/reset",
        "http://localhost:8000/a(b)/reset",
        "http://localhost:8000/it's/reset",
    ],
)
def test_localhost_http_with_danger_words_in_url_path_compiles(url: str) -> None:
    """網址路徑是 GET 檢查的目標，不該被全文 deny 掃描誤擋。"""
    script, policy, review, _ = compile_check_plan(
        _analysis(
            {
                "type": "localhost_http",
                "method": "GET",
                "url": url,
                "timeout_seconds": 5,
                "max_chars": 2000,
            },
            {"type": "text_contains", "expected": "ok"},
        ),
        target_node_key="web",
    )

    assert policy["approved"] is True, policy["issues"]
    assert review["approved"] is True
    assert url in script


@pytest.mark.parametrize(
    "argv",
    [
        ["cat", "/srv/app/reset.sh"],
        ["grep", "-c", "fix", "/srv/log"],
        ["systemctl", "status", "cleanup.timer"],
    ],
)
def test_command_collector_with_danger_words_in_arguments_compiles(argv: list[str]) -> None:
    """唯讀指令的檔名與搜尋字串不該被當成危險操作擋下。"""
    _, policy, _, _ = compile_check_plan(
        _analysis(
            {"type": "command", "argv": argv, "timeout_seconds": 10},
            {"type": "returncode_equals", "expected": 0},
        ),
        target_node_key="web",
    )

    assert policy["approved"] is True


def test_command_plan_omits_cwd_and_executes(
    tmp_path: Path,
) -> None:
    """新腳本沒有工作目錄參數，仍可執行不依賴檔案位置的查詢。"""

    analysis = _analysis(
        {
            "type": "command",
            "argv": [sys.executable, "--version"],
            "timeout_seconds": 30,
        },
        {"type": "returncode_equals", "expected": 0},
    )

    script, policy, review, _ = compile_check_plan(analysis, target_node_key="web")

    assert "run_command(argv, 30)" in script
    assert "cwd" not in script
    assert policy["approved"] is True
    assert review["approved"] is True

    script_path = tmp_path / "compiled_script.py"
    script_path.write_text(script, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(script_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0
    payload = json.loads(completed.stdout)
    check = payload["checks"][0]
    assert check["status"] == "pass"
    assert "collection exception" not in check["evidence"]


def _execute_compiled_script(script: str, tmp_path: Path) -> dict[str, object]:
    script_path = tmp_path / "compiled_script.py"
    script_path.write_text(script, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(script_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0
    return json.loads(completed.stdout)


PEER_IP = "10.20.0.12"


def _fake_ping(outcome: str, calls: list[list[str]]):
    """取代 ``subprocess.run`` 的假 ping，行為照 iputils：只送一包時，收到回應或
    ICMP 錯誤就馬上結束；都沒有就等滿 ``-W``（預設 10 秒）才以結束碼 1 離開。"""

    def run(argv, *, timeout, capture_output, text, check, **extra):
        assert capture_output is True and text is True and check is False
        assert extra.get("stdin") is subprocess.DEVNULL
        assert extra.get("encoding") == "utf-8"
        assert extra.get("errors") == "replace"
        calls.append(argv)
        parser = argparse.ArgumentParser(exit_on_error=False)
        parser.add_argument("-c", type=int)
        parser.add_argument("-W", type=float, default=10)
        parser.add_argument("host")
        assert argv[0] == "ping"
        options = parser.parse_args(argv[1:])
        assert options.c == 1
        assert options.host == PEER_IP
        if outcome == "silent" and timeout <= options.W:
            raise subprocess.TimeoutExpired(argv, timeout)
        reachable = outcome == "reachable"
        summary = f"1 packets transmitted, {int(reachable)} received\n"
        return subprocess.CompletedProcess(argv, 0 if reachable else 1, summary, "")

    return run


def _install_fake_ping_executable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> Path:
    """POSIX 產生碼用 fork + execvp，不經過 subprocess.run；改放一支假 ping
    到 PATH 最前面，行為與 ``_fake_ping`` 一致，silent 不真的等 ``-W``。"""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)
    calls_path = tmp_path / "ping-calls.jsonl"
    ping_path = bin_dir / "ping"
    ping_path.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        f"with open({str(calls_path)!r}, 'a', encoding='utf-8') as handle:\n"
        "    handle.write(json.dumps(['ping', *sys.argv[1:]]) + '\\n')\n"
        "args = sys.argv[1:]\n"
        "host = args[-1]\n"
        f"assert host == {PEER_IP!r}, host\n"
        f"reachable = {outcome == 'reachable'!r}\n"
        "sys.stdout.write(f'1 packets transmitted, {1 if reachable else 0} received\\n')\n"
        "sys.exit(0 if reachable else 1)\n",
        encoding="utf-8",
    )
    ping_path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return calls_path


def _read_fake_ping_calls(calls_path: Path) -> list[list[str]]:
    if not calls_path.exists():
        return []
    return [
        json.loads(line)
        for line in calls_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _run_peer_ping_script(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    *,
    outcome: str = "reachable",
    timeout_seconds: int | None = None,
    assertion: dict[str, object] | None = None,
    peer: dict[str, object] | None = None,
    ping_installed: bool = True,
) -> tuple[dict[str, object], list[list[str]]]:
    """編譯 peer_ping，並真的執行編譯出來的整支腳本，只把 ping 換成假的。"""
    collector: dict[str, object] = {"type": "peer_ping"}
    if timeout_seconds is not None:
        collector["timeout_seconds"] = timeout_seconds
    script, _, _, _ = compile_check_plan(
        _analysis(
            collector,
            assertion,
            judgement_mode="ai" if assertion else "teacher",
            peer_node_key="db",
        ),
        target_node_key="web",
    )
    (tmp_path / "script.py").write_text(script, encoding="utf-8")
    # 形狀和 script_run_service 產生、執行器上傳的 runtime_context.json 一致
    (tmp_path / "runtime_context.json").write_text(
        json.dumps(
            {
                "schema_version": "teacher_judge_runtime_context.v1",
                "executor": {"node_key": "web"},
                "peers": {
                    "db": peer
                    or {
                        "ip_address": PEER_IP,
                        "resolution_status": "ready",
                        "reason_code": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    calls: list[list[str]] = []
    monkeypatch.chdir(tmp_path)
    calls_path: Path | None = None
    if os.name == "posix":
        if ping_installed:
            calls_path = _install_fake_ping_executable(monkeypatch, tmp_path, outcome)
        else:
            monkeypatch.setattr(shutil, "which", lambda name: None)
    else:
        monkeypatch.setattr(subprocess, "run", _fake_ping(outcome, calls))
        monkeypatch.setattr(
            shutil, "which", lambda name: f"/usr/bin/{name}" if ping_installed else None
        )
    capsys.readouterr()
    runpy.run_path(str(tmp_path / "script.py"), run_name="__main__")
    if calls_path is not None:
        calls = _read_fake_ping_calls(calls_path)
    return json.loads(capsys.readouterr().out), calls


# 10 是 collector 的預設值，1 與 60 是允許的上下限
@pytest.mark.parametrize("timeout_seconds", [None, 1, 60])
@pytest.mark.parametrize(
    ("outcome", "status"),
    [("reachable", "pass"), ("refused", "fail"), ("silent", "fail")],
)
def test_compiled_peer_ping_reports_real_reachability(
    monkeypatch, capsys, tmp_path, outcome, status, timeout_seconds
) -> None:
    payload, calls = _run_peer_ping_script(
        monkeypatch,
        capsys,
        tmp_path,
        outcome=outcome,
        timeout_seconds=timeout_seconds,
        assertion={"type": "returncode_equals", "expected": 0},
    )

    check = payload["checks"][0]
    raw = json.loads(check["raw"])
    assert len(calls) == 1
    assert check["status"] == status, check["evidence"]
    assert raw["returncode"] == (0 if status == "pass" else 1)
    assert raw.get("error_code") == (None if status == "pass" else "unexpected_returncode")
    # argv 記錄的是佔位字，不是 peer 的實際 IP
    assert raw["argv"][-1] == "{{peer.ip}}"
    assert PEER_IP not in raw["argv"]
    assert validate_managed_script_output(json.dumps(payload))["valid"] is True


def test_compiled_peer_ping_supports_text_assertion_and_teacher_judgement(
    monkeypatch, capsys, tmp_path
) -> None:
    system, _ = _run_peer_ping_script(
        monkeypatch, capsys, tmp_path,
        assertion={"type": "text_contains", "expected": "1 received"},
    )
    teacher, _ = _run_peer_ping_script(monkeypatch, capsys, tmp_path)

    assert system["checks"][0]["status"] == "pass"
    assert teacher["checks"][0]["status"] == "collected"
    assert "1 received" in teacher["checks"][0]["evidence"]
    assert system["errors"] == teacher["errors"] == []


@pytest.mark.parametrize(
    ("kwargs", "error_code"),
    [
        (
            {
                "peer": {
                    "ip_address": None,
                    "resolution_status": "unavailable",
                    "reason_code": "peer_not_running",
                }
            },
            "peer_unavailable",
        ),
        ({"ping_installed": False}, "command_missing"),
    ],
)
def test_compiled_peer_ping_does_not_run_without_peer_or_ping(
    monkeypatch, capsys, tmp_path, kwargs, error_code
) -> None:
    payload, calls = _run_peer_ping_script(
        monkeypatch, capsys, tmp_path,
        assertion={"type": "returncode_equals", "expected": 0},
        **kwargs,
    )

    assert calls == []
    assert payload["checks"][0]["status"] == "unknown"
    assert json.loads(payload["checks"][0]["raw"])["error_code"] == error_code


def test_ping_grace_fits_in_the_executor_step_budget() -> None:
    from app.ai.teacher_judge import deterministic_compiler as compiler
    from app.ai.teacher_judge import script_executor_service as executor

    assert 0 < compiler._PING_EXIT_GRACE_SECONDS < executor._STEP_OVERHEAD_SECONDS


def test_run_timeout_constants_match_the_executor() -> None:
    """編譯器的預算上限與執行端要一致，只改一邊時製作檢查會失準。"""

    from app.ai.teacher_judge import deterministic_compiler as compiler
    from app.ai.teacher_judge import script_executor_service as executor

    assert compiler._MAX_RUN_TIMEOUT_SECONDS == executor.MAX_RUN_TIMEOUT_SECONDS
    assert compiler._STEP_OVERHEAD_SECONDS == executor._STEP_OVERHEAD_SECONDS
    assert compiler._RUN_TIMEOUT_MARGIN_SECONDS == executor.RUN_TIMEOUT_MARGIN_SECONDS
    assert compiler._DEFAULT_STEP_TIMEOUTS == executor._DEFAULT_STEP_TIMEOUTS


def test_teacher_command_nonzero_is_reported_as_command_failure(tmp_path: Path) -> None:
    failing_script = tmp_path / "fail.py"
    failing_script.write_text(
        "import sys\nsys.stderr.write('missing file\\n')\nsys.exit(1)\n",
        encoding="utf-8",
    )
    analysis = _analysis(
        {
            "type": "command",
            "argv": [sys.executable, str(failing_script)],
            "timeout_seconds": 30,
        },
        None,
        judgement_mode="teacher",
    )

    script, _, _, _ = compile_check_plan(analysis, target_node_key="web")
    payload = _execute_compiled_script(script, tmp_path)
    check = payload["checks"][0]
    raw = json.loads(check["raw"])

    assert check["status"] == "unknown"
    assert "returncode 1" in check["evidence"]
    assert raw["error_code"] == "command_failed"
    assert raw["argv"] == [sys.executable, str(failing_script)]
    assert "cwd" not in raw
    assert raw["timeout_seconds"] == 30
    assert raw["stderr"] == "missing file\n"
    assert payload["errors"] == ["check-1: command_failed"]


def test_missing_absolute_program_has_actionable_error_and_keeps_raw_log(tmp_path: Path) -> None:
    missing_program = tmp_path / "missing-project" / "main.py"
    analysis = _analysis(
        {
            "type": "command",
            "argv": [sys.executable, str(missing_program)],
            "timeout_seconds": 30,
        },
        None,
        judgement_mode="teacher",
    )

    script, _, _, _ = compile_check_plan(analysis, target_node_key="web")
    payload = _execute_compiled_script(script, tmp_path)
    check = payload["checks"][0]
    raw = json.loads(check["raw"])

    assert check["status"] == "unknown"
    assert "指令執行失敗" in check["evidence"]
    assert raw["error_code"] == "command_failed"
    assert raw["argv"] == [sys.executable, str(missing_program)]
    assert "cwd" not in raw
    assert raw["returncode"] != 0
    assert raw["stderr"]


def test_returncode_assertion_failure_has_teacher_facing_summary(tmp_path: Path) -> None:
    failing_script = tmp_path / "fail.py"
    failing_script.write_text("raise SystemExit(1)\n", encoding="utf-8")
    analysis = _analysis(
        {
            "type": "command",
            "argv": [sys.executable, str(failing_script)],
            "timeout_seconds": 30,
        },
        {"type": "returncode_equals", "expected": 0},
    )

    script, _, _, _ = compile_check_plan(analysis, target_node_key="web")
    payload = _execute_compiled_script(script, tmp_path)
    check = payload["checks"][0]
    raw = json.loads(check["raw"])

    assert check["status"] == "fail"
    assert check["evidence"] == "指令檢查未通過：預期 returncode 0，實際為 1"
    assert raw["error_code"] == "unexpected_returncode"
    assert raw["argv"] == [sys.executable, str(failing_script)]
    assert raw["returncode"] == 1


def test_compiler_rejects_legacy_or_inconsistent_steps() -> None:
    legacy = TeacherJudgeRubricAnalysis(
        items=[
            TeacherJudgeRubricItem(
                id="legacy",
                title="legacy",
                detectable="auto",
                detection_method="legacy",
                target_node_key="web",
                check_steps=[TeacherJudgeRubricCheckStep(argv=["true"])],
            )
        ]
    )
    with pytest.raises(CheckPlanContractError, match="舊版檢查步驟"):
        canonicalize_check_plan(legacy, target_node_key="web")

    with pytest.raises(CheckPlanContractError, match="必須提供 assertion"):
        canonicalize_check_plan(
            _analysis(
                {"type": "file_stat", "path": "/tmp/ready.marker"},
                None,
            ),
            target_node_key="web",
        )

    with pytest.raises(CheckPlanContractError, match="不可帶 assertion"):
        canonicalize_check_plan(
            _analysis(
                {"type": "file_text", "path": "/var/log/app.log"},
                {"type": "text_contains", "expected": "ready"},
                judgement_mode="teacher",
            ),
            target_node_key="web",
        )

    with pytest.raises(CheckPlanContractError, match="peer_ping 必須指定"):
        canonicalize_check_plan(
            _analysis(
                {"type": "peer_ping", "timeout_seconds": 5},
                {"type": "returncode_equals", "expected": 0},
            ),
            target_node_key="web",
        )

    with pytest.raises(CheckPlanContractError, match="file_stat collector 不支援 text_contains"):
        canonicalize_check_plan(
            _analysis(
                {"type": "file_stat", "path": "/tmp/ready.marker"},
                {"type": "text_contains", "expected": "ready"},
            ),
            target_node_key="web",
        )


def test_typed_step_cannot_mix_flat_fields() -> None:
    with pytest.raises(ValueError, match="cannot include legacy"):
        TeacherJudgeRubricCheckStep(
            id="mixed",
            title="mixed step",
            collector={"type": "file_stat", "path": "/tmp/ready.marker"},
            argv=["true"],
        )


@pytest.mark.parametrize("kind", ["file_text", "file_stat"])
def test_file_collector_reads_absolute_target_not_script_directory(tmp_path, kind):
    project = tmp_path / "student project"
    project.mkdir()
    target = project / ".env"
    target.write_bytes(b"COURSE=demo\n")
    if kind == "file_text":
        (tmp_path / ".env").write_bytes(b"WRONG_PROJECT=true\n")
    analysis = _analysis(
        {
            "type": kind,
            "path": str(target),
        },
        None,
        judgement_mode="teacher",
    )
    script, _, _, _ = compile_check_plan(analysis, target_node_key="web")
    script_path = tmp_path / "check.py"
    script_path.write_text(script, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script_path)], cwd=tmp_path,
        capture_output=True, text=True, timeout=30, check=True,
    )
    payload = json.loads(result.stdout)
    assert payload["errors"] == []
    check = payload["checks"][0]
    assert check["status"] == "collected"
    raw = json.loads(check["raw"])
    assert raw == ({"text": "COURSE=demo\n"} if kind == "file_text" else {"exists": True})


@pytest.mark.parametrize("argv", [
    ["find", "/srv/student", "-delete"],
    ["rm", "-rf", "/srv/student"],
    ["python3", "-c", "print(1)"],
    ["systemctl", "restart", "nginx"],
])
def test_absolute_paths_never_bypass_command_policy(argv):
    with pytest.raises(CheckPlanContractError):
        compile_check_plan(
            _analysis(
                {"type": "command", "argv": argv},
                None, judgement_mode="teacher",
            ), target_node_key="web",
        )


def test_compiled_template_still_undergoes_static_safety_check(monkeypatch):
    from app.ai.teacher_judge import deterministic_compiler as compiler

    render = compiler._render_script
    monkeypatch.setattr(
        compiler, "_render_script",
        lambda plan: render(plan) + "\nimport shutil\nshutil.rmtree('/tmp/example')\n",
    )
    with pytest.raises(CheckPlanContractError, match="靜態安全契約"):
        compile_check_plan(
            _analysis({"type": "command", "argv": ["python3", "--version"]}, None,
                      judgement_mode="teacher"),
            target_node_key="web",
        )


def test_step_ids_are_unique_within_a_node_plan() -> None:
    analysis = _analysis(
        {"type": "file_stat", "path": "/tmp/ready.marker"},
        {"type": "exists", "expected": True},
    )
    second = analysis.items[0].model_copy(deep=True)
    second.id = "item-2"
    second.title = "second item"
    second.check_steps[0].id = "check-1"
    analysis.items.append(second)

    with pytest.raises(CheckPlanContractError, match="check step id 重複"):
        canonicalize_check_plan(analysis, target_node_key="web")


@pytest.mark.parametrize(
    "argv",
    [
        ["rm", "-rf", "/tmp/student"],
        ["python3", "-c", "__import__('os').remove('/tmp/student')"],
        ["git", "reset", "--hard"],
    ],
)
def test_command_collector_rejects_dynamic_mutation_or_eval(argv: list[str]) -> None:
    with pytest.raises(CheckPlanContractError, match="禁止|唯讀|eval"):
        canonicalize_check_plan(
            _analysis(
                {"type": "command", "argv": argv, "timeout_seconds": 10},
                {"type": "returncode_equals", "expected": 0},
            ),
            target_node_key="web",
        )


def test_git_check_injects_safe_directory_for_scoped_repository() -> None:
    """以 root 執行時，學生帳號擁有的儲存庫不應被 dubious ownership 拒絕。"""

    _, _, _, plan = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": ["git", "-C", "/home/student/project", "log", "-1"],
                "timeout_seconds": 10,
            },
            {"type": "returncode_equals", "expected": 0},
        ),
        target_node_key="web",
    )
    argv = plan["items"][0]["check_steps"][0]["collector"]["argv"]
    assert argv[:3] == ["git", "-c", "safe.directory=*"]
    assert argv[3:] == ["-C", "/home/student/project", "log", "-1"]


def test_git_check_without_scope_injects_wildcard_safe_directory() -> None:
    from app.ai.teacher_judge.deterministic_compiler import _with_git_safe_directory

    assert _with_git_safe_directory(["git", "status"]) == [
        "git", "-c", "safe.directory=*", "status",
    ]
    _, _, _, plan = compile_check_plan(
        _analysis(
            {"type": "command", "argv": ["git", "--version"], "timeout_seconds": 10},
            {"type": "returncode_equals", "expected": 0},
        ),
        target_node_key="web",
    )
    argv = plan["items"][0]["check_steps"][0]["collector"]["argv"]
    assert argv == ["git", "-c", "safe.directory=*", "--version"]


def test_injected_safe_directory_argv_still_passes_validation() -> None:
    from app.ai.teacher_judge.deterministic_compiler import _command_argv_issue

    assert _command_argv_issue(
        ["git", "-c", "safe.directory=/srv/project", "-C", "/srv/project", "log"]
    ) is None
    # 其他 -c 設定不放行，只有編譯器注入的 safe.directory 可以
    assert _command_argv_issue(
        ["git", "-c", "core.fsmonitor=/tmp/x", "-C", "/srv/project", "log"]
    ) is not None


def test_java_flags_are_whitelisted() -> None:
    from app.ai.teacher_judge.deterministic_compiler import _command_argv_issue

    rejected = [
        ["java", "-Xlog:all=info:file=/etc/passwd", "-version"],
        ["java", "-agentpath:/tmp/x.so", "-version"],
        ["java", "-XX:OnOutOfMemoryError=useradd x", "-Xmx8m", "-jar", "/srv/a.jar"],
        ["java", "@args.txt", "Main"],
        ["java", "--module-path", "/srv/mods", "Main"],
        ["java", "-jar", "/etc/passwd.jar"],
        ["java", "/usr/lib/Main.java"],
        ["java", "-cp", "/usr/share/java:/srv", "Main"],
        ["java", "-cp", "/usr/share/java/*", "Main"],
        ["java", "-cp", "/etc/*", "Main"],
        ["java", "-cp", "/usr/*", "Main"],
        ["java", "-cp", "/etc", "Main"],
        ["java", "-cp", "/usr", "Main"],
        ["java", "-cp", "C:/Windows/*", "Main"],
        ["java", "-cp", "C:/Windows", "Main"],
        ["java", "-cp", "a:/usr/share/java/*", "Main"],
        ["java", "-cp", "x:/etc", "Main"],
        ["java", "-cp", "/srv/app:b:/usr/lib/jvm", "Main"],
        ["java", "-cp", "C:/app;C:/Windows/x", "Main"],
        ["java", "-cp", "C:/app;a:/usr/share/java/*", "Main"],
        ["java", "-cp", "/srv/app;a:/etc", "Main"],
        ["java", "-cp=x;a:/usr/share/java/*", "Main"],
        ["java", "-cp", "C:/app;D:/lib", "Main"],
        ["java", "-cp", ";a:/etc", "Main"],
        ["java", "-Dname=a;b", "-version"],
        ["java", "-Xmx", "512m", "Main"],
    ]
    for argv in rejected:
        assert _command_argv_issue(argv) is not None, argv
    allowed = [
        ["java", "-version"],
        ["java", "--version"],
        ["java", "-Xmx512m", "-Xms128m", "-Dname=value", "-cp", "/srv/classes",
         "com.example.Main"],
        ["java", "-cp", "/home/student/lib/*:/home/student", "Main"],
        ["java", "-cp=/home/student/lib/*", "Main"],
        ["java", "-cp", "C:/app", "Main"],
        ["java", "-cp", "C:/app;D:/classes", "Main"],
        ["java", "-cp=C:/app;D:/classes", "Main"],
        ["java", "-jar", "/srv/app.jar"],
        ["java", "/srv/Main.java"],
    ]
    for argv in allowed:
        assert _command_argv_issue(argv) is None, argv


def test_systemctl_flag_values_are_not_subcommands() -> None:
    from app.ai.teacher_judge.deterministic_compiler import _command_argv_issue

    rejected = [
        ["systemctl", "-o", "cat", "stop", "nginx"],
        ["systemctl", "-p", "status", "mask", "nginx"],
        ["systemctl", "--output", "cat", "stop", "nginx"],
        ["systemctl", "--property=status", "mask", "nginx"],
        ["systemctl", "status", "nginx", "-H", "root@10.0.0.5"],
        ["systemctl", "status", "nginx", "--host=root@10.0.0.5"],
        ["systemctl", "status", "nginx", "-Hroot@10.0.0.5"],
        ["systemctl", "status", "nginx", "--ho", "root@10.0.0.5"],
        ["systemctl", "status", "nginx", "-M", "container"],
        ["systemctl", "status", "nginx", "--machine=container"],
        ["systemctl", "-pMainPID", "stop", "nginx"],
        ["systemctl", "--value", "stop", "nginx"],
        ["systemctl", "-aHroot@10.0.0.5", "status"],
    ]
    for argv in rejected:
        assert _command_argv_issue(argv) is not None, argv
    allowed = [
        ["systemctl", "status", "nginx"],
        ["systemctl", "-o", "cat", "status", "nginx"],
        ["systemctl", "-p", "LoadState", "is-active", "nginx"],
        ["systemctl", "show", "nginx", "-p", "ActiveState", "--value"],
        ["systemctl", "show", "nginx", "--property=ActiveState", "--value"],
        ["systemctl", "show", "-pMainPID", "nginx"],
        ["systemctl", "list-units", "--failed"],
        ["systemctl", "list-dependencies", "--after", "nginx"],
        ["systemctl", "--no-pager", "status", "nginx"],
        ["systemctl", "status", "nginx", "-o", "cat"],
        ["systemctl", "list-units", "-r"],
        ["systemctl", "list-units", "--recursive"],
        ["systemctl", "show", "nginx", "--timestamp=unix"],
        ["systemctl", "--legend=false", "list-units"],
    ]
    for argv in allowed:
        assert _command_argv_issue(argv) is None, argv


def test_systemd_state_tools_reject_host_options() -> None:
    from app.ai.teacher_judge.deterministic_compiler import _command_argv_issue

    rejected = [
        ["hostnamectl", "--host=10.0.0.5", "status"],
        ["hostnamectl", "-H", "10.0.0.5", "status"],
        ["hostnamectl", "-H10.0.0.5", "status"],
        ["hostnamectl", "--machine=container", "status"],
        ["timedatectl", "--host=10.0.0.5"],
        ["timedatectl", "--ho", "10.0.0.5", "status"],
        ["loginctl", "--host=10.0.0.5", "list-users"],
        ["loginctl", "-M", "container", "list-users"],
        ["hostnamectl", "--static", "set-hostname", "x"],
        ["timedatectl", "-p", "show", "set-timezone", "UTC"],
    ]
    for argv in rejected:
        assert _command_argv_issue(argv) is not None, argv
    allowed = [
        ["hostnamectl", "status"],
        ["hostnamectl"],
        ["hostnamectl", "--static"],
        ["hostnamectl", "--json=short"],
        ["timedatectl", "show"],
        ["timedatectl", "show", "--property=Timezone", "--value"],
        ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
        ["timedatectl", "status", "--all"],
        ["timedatectl", "--no-pager", "status"],
        ["loginctl", "list-sessions"],
        ["loginctl", "list-sessions", "--full"],
        ["loginctl", "list-sessions", "--json=short"],
        ["loginctl", "show-session", "3", "-PName"],
        ["loginctl", "show-user", "root", "--property=Linger", "--value"],
        ["loginctl", "-p", "Name", "show-session", "3"],
        ["loginctl", "-pMaxSessions", "show-session", "3"],
        ["timedatectl", "show", "-PTimezone"],
    ]
    for argv in allowed:
        assert _command_argv_issue(argv) is None, argv


def test_ip_actions_must_be_full_read_words() -> None:
    from app.ai.teacher_judge.deterministic_compiler import _command_argv_issue

    rejected = [
        ["ip", "link", "se", "eth0", "down"],
        ["ip", "addr", "f", "dev", "eth0"],
        ["ip", "route", "d", "default"],
        ["ip", "link", "s", "eth0"],
        ["ip", "addr", "add", "10.0.0.1/24", "dev", "eth0"],
        ["ip", "link", "set", "eth0", "down"],
        ["ip", "tunnel", "add", "x"],
        # 批次旗標的前綴縮寫也會把下一個參數當成批次檔讀取執行
        ["ip", "--b", "addr"],
        ["ip", "-ba", "addr"],
        ["ip", "-bat", "addr", "show"],
        ["ip", "-batc", "addr", "show"],
        ["ip", "--ba", "addr", "show"],
        ["ip", "--bat", "addr", "show"],
        ["ip", "--batch", "addr", "show"],
    ]
    for argv in rejected:
        assert _command_argv_issue(argv) is not None, argv
    allowed = [
        ["ip", "addr", "show"],
        ["ip", "-br", "addr"],
        ["ip", "--brief", "addr"],
        ["ip", "link"],
        ["ip", "route", "get", "127.0.0.1"],
        ["ip", "-o", "link", "show"],
        ["ip", "addr", "show", "dev", "eth0"],
    ]
    for argv in allowed:
        assert _command_argv_issue(argv) is None, argv


def test_nft_list_read_only_nouns_are_allowed() -> None:
    from app.ai.teacher_judge.deterministic_compiler import _command_argv_issue

    allowed = [
        ["nft", "list", "ruleset"],
        ["nft", "list", "limits"],
        ["nft", "list", "quotas"],
        ["nft", "list", "meters"],
        ["nft", "list", "tables"],
    ]
    for argv in allowed:
        assert _command_argv_issue(argv) is None, argv
    rejected = [
        ["nft", "list", "bogus"],
        ["nft", "add", "table", "ip", "filter"],
    ]
    for argv in rejected:
        assert _command_argv_issue(argv) is not None, argv


def test_interpreter_long_flags_are_whitelisted() -> None:
    from app.ai.teacher_judge.deterministic_compiler import _command_argv_issue

    allowed = [
        ["python3", "--version"],
        ["python3", "-I", "/srv/main.py"],
        ["python", "--check-hash-based-pycs", "always", "/srv/main.py"],
        ["py", "-I", "/srv/main.py"],
        ["node", "--enable-source-maps", "/srv/main.js"],
        ["node", "--experimental-strip-types", "/srv/main.js"],
        ["node", "--no-deprecation", "/srv/main.js"],
        ["nodejs", "--enable-source-maps", "/srv/main.js"],
    ]
    for argv in allowed:
        assert _command_argv_issue(argv) is None, argv
    rejected = [
        # Python 沒有 --warnings 長旗標，誤放行會讓檢查的腳本不是真正執行的那支
        ["python3", "--warnings", "default", "/srv/main.py"],
        ["python3", "--warnings=default", "/srv/main.py"],
        ["python3", "--isolated", "/srv/main.py"],
        ["python3", "--unbuffered", "/srv/main.py"],
        ["python3", "--optimize=1", "/srv/main.py"],
        ["python3", "--check-hash-based-pycs", "always", "/usr/lib/python3/x.py"],
        ["node", "--experimental-vm-modules", "/srv/main.js"],
        ["python3", "--eval", "print(1)"],
    ]
    for argv in rejected:
        assert _command_argv_issue(argv) is not None, argv


def test_peer_command_compiles_and_passes_peer_runtime_policy(
    monkeypatch, capsys, tmp_path
) -> None:
    script, _, _, plan = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": ["ping", "-c", "1", "{{peer.ip}}"],
                "timeout_seconds": 30,
            },
            {"type": "returncode_equals", "expected": 0},
            peer_node_key="db",
        ),
        target_node_key="web",
    )
    assert "argv = ['ping', '-c', '1', ip_address]" in script
    assert "if not command_available('ping'):" in script
    peer_policy = check_peer_runtime_policy(script, plan)
    assert peer_policy["approved"] is True, peer_policy["issues"]

    (tmp_path / "script.py").write_text(script, encoding="utf-8")
    (tmp_path / "runtime_context.json").write_text(
        json.dumps(
            {
                "schema_version": "teacher_judge_runtime_context.v1",
                "executor": {"node_key": "web"},
                "peers": {
                    "db": {
                        "ip_address": PEER_IP,
                        "resolution_status": "ready",
                        "reason_code": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    calls: list[list[str]] = []
    monkeypatch.chdir(tmp_path)
    calls_path: Path | None = None
    if os.name == "posix":
        calls_path = _install_fake_ping_executable(monkeypatch, tmp_path, "reachable")
    else:
        monkeypatch.setattr(subprocess, "run", _fake_ping("reachable", calls))
        monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    capsys.readouterr()
    runpy.run_path(str(tmp_path / "script.py"), run_name="__main__")
    if calls_path is not None:
        calls = _read_fake_ping_calls(calls_path)
    payload = json.loads(capsys.readouterr().out)
    assert calls == [["ping", "-c", "1", PEER_IP]]
    assert payload["checks"][0]["status"] == "pass"


def test_peer_ping_and_plain_command_on_same_node_pass_peer_runtime_policy() -> None:
    """同一節點同時有 peer_ping 與一般 command 時，政策不應把一般
    command 的 ``argv`` 誤認成帶 peer IP（兩者都用同一個變數名稱）。"""
    analysis = TeacherJudgeRubricAnalysis(
        items=[
            TeacherJudgeRubricItem(
                id="peer-item",
                title="peer ping",
                detectable="auto",
                judgement_mode="ai",
                detection_method="typed collector",
                target_node_key="web",
                peer_node_key="db",
                check_steps=[
                    TeacherJudgeRubricCheckStep(
                        id="peer-check",
                        title="ping peer",
                        collector={"type": "peer_ping", "timeout_seconds": 5},
                        assertion={"type": "returncode_equals", "expected": 0},
                    )
                ],
            ),
            TeacherJudgeRubricItem(
                id="plain-item",
                title="plain command",
                detectable="auto",
                judgement_mode="ai",
                detection_method="typed collector",
                target_node_key="web",
                check_steps=[
                    TeacherJudgeRubricCheckStep(
                        id="plain-check",
                        title="hostname",
                        collector={"type": "command", "argv": ["hostname"]},
                        assertion={"type": "returncode_equals", "expected": 0},
                    )
                ],
            ),
        ]
    )

    script, _, _, plan = compile_check_plan(analysis, target_node_key="web")

    peer_policy = check_peer_runtime_policy(script, plan)
    assert peer_policy["approved"] is True, peer_policy["issues"]


def test_localhost_http_truncation_is_incomplete_not_fail(tmp_path: Path) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server handler name
            body = ("healthy" if self.path == "/short" else "中" * 20 + "needle").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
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
        long_script, _, _, _ = compile_check_plan(
            _analysis(
                {
                    "type": "localhost_http",
                    "method": "GET",
                    "url": f"http://127.0.0.1:{port}/long",
                    "timeout_seconds": 5,
                    "max_chars": 10,
                },
                {"type": "text_contains", "expected": "needle"},
            ),
            target_node_key="web",
        )
        long_payload = _execute_compiled_script(long_script, tmp_path)
        long_check = long_payload["checks"][0]
        assert long_check["status"] == "unknown"
        assert json.loads(long_check["raw"])["error_code"] == "content_truncated"

        short_script, _, _, _ = compile_check_plan(
            _analysis(
                {
                    "type": "localhost_http",
                    "method": "GET",
                    "url": f"http://127.0.0.1:{port}/short",
                    "timeout_seconds": 5,
                    "max_chars": 100,
                },
                {"type": "text_contains", "expected": "healthy"},
            ),
            target_node_key="web",
        )
        short_payload = _execute_compiled_script(short_script, tmp_path)
        assert short_payload["checks"][0]["status"] == "pass"
    finally:
        server.shutdown()
        server.server_close()


def _run_json_path_check(
    tmp_path: Path, payload: object, path: str, expected: object
) -> dict[str, object]:
    student = tmp_path / "student.py"
    student.write_text(
        f"import json\nprint(json.dumps({payload!r}))\n", encoding="utf-8"
    )
    script, _, _, _ = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": [sys.executable, str(student)],
                "timeout_seconds": 30,
            },
            {"type": "json_path_equals", "path": path, "expected": expected},
        ),
        target_node_key="web",
    )
    return _execute_compiled_script(script, tmp_path)["checks"][0]


@pytest.mark.parametrize(
    ("payload", "path", "expected", "status"),
    [
        # 布林與數字不可互等（Python 的 True == 1、False == 0）。
        ({"flag": True}, "$.flag", 1, "fail"),
        ({"flag": 1}, "$.flag", True, "fail"),
        ({"flag": False}, "$.flag", 0, "fail"),
        ({"flag": True}, "$.flag", True, "pass"),
        ({"flag": 1}, "$.flag", 1, "pass"),
        ({"count": 1}, "$.count", 1.0, "pass"),
        ({"nested": {"ok": True}}, "$.nested", {"ok": 1}, "fail"),
        # 路徑不存在不可與預期 null 相等；實際值是 null 才通過。
        ({}, "$.error", None, "unknown"),
        ({"error": None}, "$.error", None, "pass"),
    ],
)
def test_json_path_equals_distinguishes_missing_bool_and_numbers(
    tmp_path: Path, payload: object, path: str, expected: object, status: str
) -> None:
    check = _run_json_path_check(tmp_path, payload, path, expected)
    assert check["status"] == status, check["evidence"]
    if status == "unknown":
        assert json.loads(check["raw"])["error_code"] == "json_path_not_found"


def _run_text_check(
    tmp_path: Path, output: str, assertion: dict[str, object]
) -> dict[str, object]:
    student = tmp_path / "student.py"
    student.write_text(f"import sys\nsys.stdout.write({output!r})\n", encoding="utf-8")
    script, _, _, _ = compile_check_plan(
        _analysis(
            {
                "type": "command",
                "argv": [sys.executable, str(student)],
                "timeout_seconds": 30,
            },
            assertion,
        ),
        target_node_key="web",
    )
    return _execute_compiled_script(script, tmp_path)["checks"][0]


def test_text_equals_strip_also_strips_expected_with_trailing_newline(
    tmp_path: Path,
) -> None:
    """預期值帶結尾換行時，strip 後的實際值仍應能與預期值相等。"""
    check = _run_text_check(
        tmp_path,
        "active\n",
        {"type": "text_equals", "expected": "active\n"},
    )
    assert check["status"] == "pass", check["evidence"]


def test_text_contains_strip_also_strips_expected(tmp_path: Path) -> None:
    check = _run_text_check(
        tmp_path,
        "ready\n",
        {"type": "text_contains", "expected": " ready\n", "normalize": "strip"},
    )
    assert check["status"] == "pass", check["evidence"]


def _multi_step_analysis(timeout_seconds: int, step_count: int) -> TeacherJudgeRubricAnalysis:
    return TeacherJudgeRubricAnalysis(
        items=[
            TeacherJudgeRubricItem(
                id="item-1",
                title="check item",
                detectable="auto",
                judgement_mode="ai",
                detection_method="typed collector",
                target_node_key="web",
                check_steps=[
                    TeacherJudgeRubricCheckStep(
                        id=f"check-{index + 1}",
                        title=f"check step {index + 1}",
                        collector={
                            "type": "command",
                            "argv": [sys.executable, "--version"],
                            "timeout_seconds": timeout_seconds,
                        },
                        assertion={"type": "returncode_equals", "expected": 0},
                    )
                    for index in range(step_count)
                ],
            )
        ]
    )


def test_compile_rejects_plan_whose_step_timeouts_exceed_run_cap() -> None:
    # 4 × 300 = 1200，加上餘裕後超過 900：執行端會把整支腳本殺掉，
    # 製作時就應拒絕，而不是等執行時才遺失已完成的步驟。
    with pytest.raises(CheckPlanContractError, match="900"):
        compile_check_plan(_multi_step_analysis(300, 4), target_node_key="web")
    # 2 × 300 = 600，加上餘裕後未超過上限，仍可製作。
    script, policy, _, _ = compile_check_plan(
        _multi_step_analysis(300, 2), target_node_key="web"
    )
    assert policy["approved"] is True
    assert "_SCRIPT_DEADLINE_SECONDS" in script


def test_compile_budget_counts_per_step_overhead() -> None:
    # 預算要含每步驟 5 秒預留：25 × 30 秒的時限總和只有 750 秒，
    # 但預算 750 + 25×5 + 30 = 905 超過上限，執行端會把腳本砍掉。
    with pytest.raises(CheckPlanContractError, match="900"):
        compile_check_plan(_multi_step_analysis(30, 25), target_node_key="web")
    # 24 步預算 720 + 120 + 30 = 870，未超過上限，仍可製作。
    script, policy, _, _ = compile_check_plan(
        _multi_step_analysis(30, 24), target_node_key="web"
    )
    assert policy["approved"] is True
    assert "_SCRIPT_DEADLINE_SECONDS" in script


def test_file_check_budget_counts_a_smaller_overhead() -> None:
    # 檔案類收集沒有等待時限，預留只算 1 秒：175 個純檔案步驟
    # 預算 175 + 30 = 205，未超過上限，仍可製作（按一般步驟的
    # 5 秒預留計價時會是 905 秒而被誤擋）。
    def _file_analysis(step_count: int) -> TeacherJudgeRubricAnalysis:
        return TeacherJudgeRubricAnalysis(
            items=[
                TeacherJudgeRubricItem(
                    id="item-1",
                    title="check item",
                    detectable="auto",
                    judgement_mode="ai",
                    detection_method="typed collector",
                    target_node_key="web",
                    check_steps=[
                        TeacherJudgeRubricCheckStep(
                            id=f"check-{index + 1}",
                            title=f"check step {index + 1}",
                            collector={
                                "type": "file_stat",
                                "path": "/tmp/ready.marker",
                            },
                            assertion={"type": "exists", "expected": True},
                        )
                        for index in range(step_count)
                    ],
                )
            ]
        )

    plan = canonicalize_check_plan(_file_analysis(175))
    assert len(plan["items"][0]["check_steps"]) == 175
    # 871 個檔案步驟預算 871 + 30 = 901，超過上限；訊息要提示
    # 減少檢查項目數，而不是只建議縮短沒有等待時間的步驟時限。
    with pytest.raises(CheckPlanContractError, match="減少檢查項目數"):
        canonicalize_check_plan(_file_analysis(871))


def test_canonicalize_budget_is_checked_per_node() -> None:
    # 兩個節點各 2 × 300 秒（預算 640），各自未超過上限；
    # 跨節點加總會誤擋，但每個節點是獨立的一支腳本。
    def _item(item_id: str, node_key: str) -> TeacherJudgeRubricItem:
        return TeacherJudgeRubricItem(
            id=item_id,
            title="check item",
            detectable="auto",
            judgement_mode="ai",
            detection_method="typed collector",
            target_node_key=node_key,
            check_steps=[
                TeacherJudgeRubricCheckStep(
                    id=f"{item_id}-check-{index + 1}",
                    title=f"check step {index + 1}",
                    collector={
                        "type": "command",
                        "argv": [sys.executable, "--version"],
                        "timeout_seconds": 300,
                    },
                    assertion={"type": "returncode_equals", "expected": 0},
                )
                for index in range(2)
            ],
        )

    plan = canonicalize_check_plan(
        TeacherJudgeRubricAnalysis(items=[_item("item-web", "web"), _item("item-db", "db")])
    )
    assert {item["target_node_key"] for item in plan["items"]} == {"web", "db"}


def test_deadline_expired_steps_are_unknown_but_result_still_printed(
    tmp_path: Path,
) -> None:
    """內部期限到達後，剩餘步驟記為 unknown，整份結果仍要印出來。"""
    script, _, _, _ = compile_check_plan(
        _multi_step_analysis(30, 2), target_node_key="web"
    )
    # 模擬執行時間已超過內部期限：期限設為 0 秒，兩個步驟都不該執行，
    # 但結果 JSON 仍須包含兩筆 unknown，而不是整份消失。
    script = script.replace("_SCRIPT_DEADLINE_SECONDS = 90", "_SCRIPT_DEADLINE_SECONDS = 0", 1)
    assert "_SCRIPT_DEADLINE_SECONDS = 0" in script
    payload = _execute_compiled_script(script, tmp_path)
    assert [check["status"] for check in payload["checks"]] == ["unknown", "unknown"]
    assert all(
        json.loads(check["raw"])["error_code"] == "script_deadline_exceeded"
        for check in payload["checks"]
    )

