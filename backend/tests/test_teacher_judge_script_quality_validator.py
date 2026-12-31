from __future__ import annotations

from textwrap import dedent

import pytest

from app.ai.teacher_judge.script_quality_validator import check_script_quality


def _check(script_content: str) -> dict:
    return check_script_quality(dedent(script_content).strip())


def _assert_blocked(script_content: str, *issue_keywords: str) -> None:
    result = _check(script_content)

    assert result["approved"] is False
    assert result["blocked"] is True

    if issue_keywords:
        issues_text = "\n".join(result["issues"]).lower()
        assert any(keyword.lower() in issues_text for keyword in issue_keywords), (
            f"expected one of {issue_keywords!r} in issues, got {result['issues']!r}"
        )


def test_quality_validator_blocks_generic_exception_marked_as_pass() -> None:
    result = _check(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {"stdout": "", "stderr": "timeout", "returncode": None}
            except FileNotFoundError:
                return {"stdout": "", "stderr": "not found", "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        errors: list[str] = []
        checks = []
        if command_available("python"):
            try:
                result = run_command(["python", "--version"])
            except Exception as exc:
                errors.append(f"runtime.python_version: 未預期錯誤: {str(exc)[:200]}")
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "pass",
                    "fallback",
                ))
            else:
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "unknown",
                    "collected",
                    raw=json.dumps(result, ensure_ascii=False),
                ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": errors,
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert result["blocked"] is True
    assert result["issues"] == ["例外處理不可吞錯後直接標成 pass"]


def test_quality_validator_blocks_generic_exception_swallowed_by_pass() -> None:
    result = _check(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {"stdout": "", "stderr": "timeout", "returncode": None}
            except FileNotFoundError:
                return {"stdout": "", "stderr": "not found", "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        errors: list[str] = []
        checks = []
        if command_available("python"):
            try:
                result = run_command(["python", "--version"])
            except Exception:
                errors.append("runtime.python_version: 未預期錯誤")
                pass
            else:
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "unknown",
                    "collected",
                    raw=json.dumps(result, ensure_ascii=False),
                ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": errors,
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert result["blocked"] is True
    assert result["issues"] == [
        "不可使用 except Exception/bare except 後直接 swallow/pass"
    ]


def test_quality_validator_blocks_unbounded_raw_stdout_stderr_capture() -> None:
    result = _check(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {"stdout": "", "stderr": "timeout", "returncode": None}
            except FileNotFoundError:
                return {"stdout": "", "stderr": "not found", "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": raw,
            }

        checks = []
        if command_available("python"):
            result = run_command(["python", "--version"])
            checks.append(record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "collected",
                raw=json.dumps(result, ensure_ascii=False),
            ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert result["blocked"] is True
    assert result["issues"] == [
        "record_check 必須統一透過 truncate_output 控制 raw 大小"
    ]


def test_quality_validator_requires_record_check_to_truncate_raw() -> None:
    _assert_blocked(
        """
        import json
        import shutil
        import subprocess

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return text

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": raw,
            }

        checks = []
        if command_available("python"):
            completed = subprocess.run(
                ["python", "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            checks.append(record_check(
                "python-version",
                "Python version",
                "pass" if completed.returncode == 0 else "fail",
                "ok",
                raw="demo",
            ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "summary": "checked",
            "checks": checks,
            "errors": [],
        }))
        """,
        "record_check",
        "truncate",
    )


def test_quality_validator_rejects_unrelated_truncate_call_inside_record_check() -> None:
    result = _check(
        """
        import json
        import platform

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            _ = truncate_output("unrelated")
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": raw,
            }

        checks = [record_check("runtime.python_version", "收集 Python 版本", "unknown", "n/a", raw="raw")]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": platform.platform()},
            "summary": "checked",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert "record_check 必須統一透過 truncate_output 控制 raw 大小" in result["issues"]


def test_quality_validator_rejects_noncanonical_split_raw_parameters() -> None:
    result = _check(
        """
        import json

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def record_check(check_id: str, title: str, status: str, evidence: str,
                         raw_stdout: str, raw_stderr: str,
                         returncode: int | None) -> dict[str, object]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": {
                    "stdout": truncate_output(raw_stdout),
                    "stderr": truncate_output(raw_stderr),
                    "returncode": returncode,
                },
            }

        checks = [record_check("runtime.python", "收集 Python", "unknown", "n/a", "", "", None)]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert any(
        "record_check 必須使用單一 raw 參數回傳結果物件" in issue
        for issue in result["issues"]
    )
    hint = next(
        hint for hint in result["fix_hints"]
        if hint["type"] == "normalize_record_check_contract"
    )
    assert hint["target"] == "record_check_contract"
    assert "checks.append(record_check(...))" in hint["required_pattern"]


def test_quality_validator_rejects_record_check_side_effect_even_when_raw_is_bounded() -> None:
    result = _check(
        """
        import json

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def record_check(checks_list, check_id, title, status, evidence, raw_str=""):
            checks_list.append({
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(raw_str),
            })

        checks = []
        record_check(checks, "runtime.python", "收集 Python", "unknown", "n/a", {})
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert any(
        "record_check 必須使用單一 raw 參數回傳結果物件" in issue
        for issue in result["issues"]
    )
    assert any(
        hint["type"] == "normalize_record_check_contract"
        for hint in result["fix_hints"]
    )


def test_quality_validator_reports_record_check_definition_repair_target() -> None:
    result = _check(
        """
        import json
        import platform

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {"id": check_id, "title": title, "status": status, "evidence": evidence, "raw": raw}

        checks = [record_check("runtime.python_version", "收集 Python 版本", "unknown", "n/a", raw="raw")]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": platform.platform()},
            "summary": "checked",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    hint = next(
        hint for hint in result["fix_hints"]
        if hint["type"] == "add_truncate_in_record_check"
    )
    assert hint["target"] == "record_check_definition"
    assert hint["function"] == "record_check"
    assert hint["field"] == "raw"
    assert hint["lineno"] < hint["end_lineno"]
    assert "raw_text = raw if isinstance(raw, str)" in hint["required_pattern"]
    assert "呼叫端" in hint["description"]


def test_quality_validator_accepts_bounded_raw_alias_in_record_check() -> None:
    result = _check(
        """
        import json
        import platform

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            bounded_raw = truncate_output(raw)
            return {"id": check_id, "title": title, "status": status, "evidence": evidence, "raw": bounded_raw}

        checks = [record_check("runtime.python_version", "收集 Python 版本", "unknown", "n/a", raw="raw")]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": platform.platform()},
            "summary": "checked",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True


def test_quality_validator_accepts_canonical_raw_payload_dict() -> None:
    result = _check(
        """
        import json
        import platform

        def truncate_output(text: str, limit: int = 4000) -> str:
            return text[:limit]

        def record_check(check_id: str, title: str, status: str, evidence: str, raw="") -> dict[str, str]:
            raw_text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(raw_text),
            }

        checks = [record_check(
            "runtime.python_version",
            "收集 Python 版本",
            "unknown",
            "待核查",
            {"stdout": "Python 3", "stderr": "", "returncode": 0},
        )]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": platform.platform()},
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["issues"] == []


def test_quality_validator_rejects_unbounded_record_check_return_branch() -> None:
    result = _check(
        """
        import json
        import platform

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "", bounded: bool = True) -> dict[str, str]:
            if bounded:
                return {"id": check_id, "title": title, "status": status, "evidence": evidence, "raw": truncate_output(raw)}
            return {"id": check_id, "title": title, "status": status, "evidence": evidence, "raw": raw}

        checks = [record_check("runtime.python_version", "收集 Python 版本", "unknown", "n/a", raw="raw")]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": platform.platform()},
            "summary": "checked",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert "record_check 必須統一透過 truncate_output 控制 raw 大小" in result["issues"]


def test_quality_validator_blocks_external_tool_without_fallback() -> None:
    _assert_blocked(
        """
        import json
        import subprocess

        completed = subprocess.run(
            ["curl", "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "summary": "checked",
            "checks": [{
                "id": "curl-version",
                "title": "curl version",
                "status": "pass" if completed.returncode == 0 else "fail",
                "evidence": (completed.stdout or completed.stderr)[:200],
                "raw": (completed.stdout or completed.stderr)[:200],
            }],
            "errors": [],
        }))
        """,
        "shutil.which",
        "fallback",
        "tool",
    )


def test_quality_validator_blocks_run_command_without_returncode() -> None:
    _assert_blocked(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, str]:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return {"stdout": completed.stdout, "stderr": completed.stderr}

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        checks = []
        if command_available("python"):
            result = run_command(["python", "--version"])
            checks.append(record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "collected",
                raw=json.dumps(result, ensure_ascii=False),
            ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """,
        "returncode",
    )


def test_quality_validator_blocks_json_dumps_without_ensure_ascii_false() -> None:
    _assert_blocked(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        result = run_command(["python", "--version"])
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": [record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "collected",
                raw=json.dumps(result),
            )],
            "errors": [],
        }))
        """,
        "ensure_ascii",
    )


def test_quality_validator_accepts_unmasked_bounded_raw() -> None:
    result = _check(
        """
        import json
        import platform
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(raw),
            }

        result = run_command(["python", "--version"]) if command_available("python") else {"stdout": "", "stderr": "", "returncode": None}
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": [record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "collected",
                raw=json.dumps(result, ensure_ascii=False),
            )],
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["blocked"] is False
    assert result["issues"] == []


def test_quality_validator_blocks_missing_metadata() -> None:
    _assert_blocked(
        """
        import json
        import re
        import shutil
        import subprocess

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        result = run_command(["python", "--version"])
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "summary": "collected",
            "checks": [record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "collected",
                raw=json.dumps(result, ensure_ascii=False),
            )],
            "errors": [],
        }, ensure_ascii=False))
        """,
        "metadata",
        "timestamp",
        "platform",
    )


def test_quality_validator_flags_generic_id_and_check_title_as_warnings() -> None:
    result = _check(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        result = run_command(["python", "--version"]) if command_available("python") else {"stdout": "", "stderr": "", "returncode": None}
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": [record_check(
                "check-1",
                "檢查 Python 版本",
                "unknown",
                "collected",
                raw=json.dumps(result, ensure_ascii=False),
            )],
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["blocked"] is False
    assert result["issues"] == []
    warnings_text = "\n".join(result["warnings"])
    assert "check-1" in warnings_text
    assert "語意化穩定" in warnings_text
    assert "檢查 Python 版本" in warnings_text
    assert "收集語意" in warnings_text


def test_quality_validator_blocks_warning_when_tool_missing() -> None:
    result = _check(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {"stdout": "", "stderr": "timeout", "returncode": None}
            except FileNotFoundError:
                return {"stdout": "", "stderr": "not found", "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        checks = []
        if not command_available("python"):
            checks.append(record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "warning",
                "python not found",
            ))
        else:
            result = run_command(["python", "--version"])
            checks.append(record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "collected",
                raw=json.dumps(result, ensure_ascii=False),
            ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert result["blocked"] is True
    assert result["issues"] == ["工具缺失時應回傳 unknown，不可使用 warning"]


def test_quality_validator_blocks_warning_for_timeout_expired() -> None:
    result = _check(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {"stdout": "", "stderr": "timeout", "returncode": None}
            except FileNotFoundError:
                return {"stdout": "", "stderr": "not found", "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        checks = []
        if not command_available("python"):
            checks.append(record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "python not found",
            ))
        else:
            try:
                result = run_command(["python", "--version"])
            except subprocess.TimeoutExpired:
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "warning",
                    "timeout",
                ))
            else:
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "unknown",
                    "collected",
                    raw=json.dumps(result, ensure_ascii=False),
                ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert result["blocked"] is True
    assert result["issues"] == [
        "subprocess.TimeoutExpired 應回傳 unknown，不可使用 warning"
    ]


@pytest.mark.parametrize(
    ("exception_name", "snippet"),
    [
        ("subprocess.TimeoutExpired", "timeout"),
        ("FileNotFoundError", "not found"),
        ("PermissionError", "permission"),
    ],
)
def test_quality_validator_blocks_terminal_failures_marked_as_pass(
    exception_name: str,
    snippet: str,
) -> None:
    _assert_blocked(
        f"""
        import json
        import subprocess

        try:
            subprocess.run(
                ["python", "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            status = "pass"
            evidence = "ok"
        except {exception_name} as exc:
            status = "pass"
            evidence = str(exc)

        print(json.dumps({{
            "schema_version": "teacher_judge_result.v1",
            "summary": "checked",
            "checks": [{{
                "id": "python-version",
                "title": "Python version",
                "status": status,
                "evidence": evidence,
                "raw": "",
            }}],
            "errors": [],
        }}))
        """,
        snippet,
        "pass",
    )


def test_quality_validator_allows_minimal_compliant_script() -> None:
    result = _check(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"(token|password|secret|api[_ -]?key|private[_ -]?key|bearer)", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                return {
                    "stdout": "",
                    "stderr": f"timeout after {exc.timeout}s",
                    "returncode": None,
                }
            except FileNotFoundError as exc:
                return {"stdout": "", "stderr": str(exc), "returncode": None}
            except PermissionError as exc:
                return {"stdout": "", "stderr": str(exc), "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        checks = []
        python_bin = shutil.which("python")

        if not command_available("python") or python_bin is None:
            checks.append(record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "python not found",
            ))
        else:
            try:
                result = run_command([python_bin, "--version"])
            except subprocess.TimeoutExpired as exc:
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "unknown",
                    f"timeout after {exc.timeout}s",
                ))
            except FileNotFoundError as exc:
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "unknown",
                    str(exc)[:200],
                ))
            except PermissionError as exc:
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "unknown",
                    str(exc)[:200],
                ))
            else:
                snippet = str(result["stdout"] or result["stderr"] or "")
                stream_status = "pass" if result["stdout"] else "fail"
                if result["stderr"]:
                    stream_status = "pass"
                else:
                    stream_status = "fail"
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    stream_status,
                    truncate_output(snippet),
                    raw=json.dumps(result, ensure_ascii=False),
                ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["blocked"] is False
    assert result["issues"] == []


def test_quality_validator_allows_stdlib_only_script_without_command_helpers() -> None:
    result = _check(
        """
        import json
        import platform
        from datetime import datetime, timezone
        from pathlib import Path

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(raw),
            }

        checks = []
        errors = []
        entrypoint = Path("/home/student/main.py")
        try:
            exists = entrypoint.is_file()
        except Exception as exc:
            errors.append(f"homework.entrypoint_exists: 未預期錯誤: {str(exc)[:200]}")
            checks.append(record_check(
                "homework.entrypoint_exists",
                "收集 main.py 存在狀態",
                "unknown",
                "無法確認檔案狀態",
            ))
        else:
            status = "pass" if exists else "fail"
            checks.append(record_check(
                "homework.entrypoint_exists",
                "收集 main.py 存在狀態",
                status,
                f"exists={exists}",
            ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": errors,
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["blocked"] is False
    assert result["issues"] == []
    assert result["warnings"] == []


def test_quality_validator_requires_command_helpers_when_subprocess_used() -> None:
    _assert_blocked(
        """
        import json
        import subprocess
        import platform
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(raw),
            }

        completed = subprocess.run(
            ["python", "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        checks = [record_check(
            "runtime.python_version",
            "收集 Python 版本",
            "unknown",
            "collected",
        )]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """,
        "run_command",
        "command_available",
    )


def test_quality_validator_blocks_dynamic_argv_without_command_available_guard() -> None:
    # The generated pattern passes a variable argv, so a literal-only scan
    # used to leave every command check dead for it.
    _assert_blocked(
        """
        import json
        import platform
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text, limit=400):
            return text[:limit]

        def command_available(command):
            return shutil.which(command) is not None

        def run_command(argv, timeout=5):
            completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
            return {"stdout": completed.stdout, "stderr": completed.stderr, "returncode": completed.returncode}

        def record_check(check_id, title, status, evidence, raw=""):
            raw_text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
            return {"id": check_id, "title": title, "status": status, "evidence": evidence, "raw": truncate_output(raw_text)}

        argv = ["nginx", "-v"]
        result = run_command(argv, 30)
        checks = [record_check("nginx.version", "收集 nginx 版本", "unknown", "collected", raw=json.dumps(result, ensure_ascii=False))]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": datetime.now(timezone.utc).isoformat(), "platform": platform.platform()},
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """,
        "command_available",
    )


def test_quality_validator_accepts_dynamic_argv_with_command_available_guard() -> None:
    result = _check(
        """
        import json
        import platform
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text, limit=400):
            return text[:limit]

        def command_available(command):
            return shutil.which(command) is not None

        def run_command(argv, timeout=5):
            completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
            return {"stdout": completed.stdout, "stderr": completed.stderr, "returncode": completed.returncode}

        def record_check(check_id, title, status, evidence, raw=""):
            raw_text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
            return {"id": check_id, "title": title, "status": status, "evidence": evidence, "raw": truncate_output(raw_text)}

        argv = ["nginx", "-v"]
        if not command_available(argv[0]):
            checks = [record_check("nginx.version", "收集 nginx 版本", "unknown", "nginx unavailable")]
        else:
            collected = run_command(argv, 30)
            checks = [record_check("nginx.version", "收集 nginx 版本", "unknown", "collected", raw=json.dumps(collected, ensure_ascii=False))]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": datetime.now(timezone.utc).isoformat(), "platform": platform.platform()},
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["issues"] == []


def test_quality_validator_blocks_literal_run_command_without_availability_check() -> None:
    result = _check(
        """
        import json
        import platform
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text, limit=400):
            return text[:limit]

        def command_available(command):
            return shutil.which(command) is not None

        def run_command(argv, timeout=5):
            completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
            return {"stdout": completed.stdout, "stderr": completed.stderr, "returncode": completed.returncode}

        def record_check(check_id, title, status, evidence, raw=""):
            raw_text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
            return {"id": check_id, "title": title, "status": status, "evidence": evidence, "raw": truncate_output(raw_text)}

        collected = run_command(["nginx", "-v"], 30)
        checks = [record_check("nginx.version", "收集 nginx 版本", "unknown", "collected", raw=json.dumps(collected, ensure_ascii=False))]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": datetime.now(timezone.utc).isoformat(), "platform": platform.platform()},
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert any("`nginx`" in issue and "shutil.which" in issue for issue in result["issues"])
    assert "腳本必須透過 command_available 檢查外部工具可用性" in result["issues"]


def test_quality_validator_accepts_literal_run_command_with_command_available_guard() -> None:
    result = _check(
        """
        import json
        import platform
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text, limit=400):
            return text[:limit]

        def command_available(command):
            return shutil.which(command) is not None

        def run_command(argv, timeout=5):
            completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
            return {"stdout": completed.stdout, "stderr": completed.stderr, "returncode": completed.returncode}

        def record_check(check_id, title, status, evidence, raw=""):
            raw_text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
            return {"id": check_id, "title": title, "status": status, "evidence": evidence, "raw": truncate_output(raw_text)}

        if not command_available("nginx"):
            checks = [record_check("nginx.version", "收集 nginx 版本", "unknown", "nginx unavailable")]
        else:
            collected = run_command(["nginx", "-v"], 30)
            checks = [record_check("nginx.version", "收集 nginx 版本", "unknown", "collected", raw=json.dumps(collected, ensure_ascii=False))]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": datetime.now(timezone.utc).isoformat(), "platform": platform.platform()},
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["issues"] == []


def test_quality_validator_requires_command_helpers_for_dynamic_subprocess_run() -> None:
    _assert_blocked(
        """
        import json
        import platform
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text, limit=400):
            return text[:limit]

        def record_check(check_id, title, status, evidence, raw=""):
            raw_text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
            return {"id": check_id, "title": title, "status": status, "evidence": evidence, "raw": truncate_output(raw_text)}

        argv = ["nginx", "-v"]
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
        checks = [record_check("nginx.version", "收集 nginx 版本", "unknown", "collected", raw=completed.stdout)]
        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": datetime.now(timezone.utc).isoformat(), "platform": platform.platform()},
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """,
        "run_command",
        "command_available",
    )


# ── errors 記錄品質測試 ──


def test_blocks_bare_except_without_errors_append() -> None:
    _assert_blocked(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"secret", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {"stdout": "", "stderr": "timeout", "returncode": None}
            except FileNotFoundError:
                return {"stdout": "", "stderr": "not found", "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        checks = []
        if command_available("python"):
            try:
                result = run_command(["python", "--version"])
            except:
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "fail",
                    "bare except caught",
                ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
        """,
        "bare except",
        "errors",
    )


def test_allows_bare_except_with_errors_append() -> None:
    """bare except 有 errors.append → 通過"""
    result = _check(
        """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        errors: list[str] = []

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"secret", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return {"stdout": "", "stderr": "timeout", "returncode": None}
            except FileNotFoundError:
                return {"stdout": "", "stderr": "not found", "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        checks = []
        if command_available("python"):
            try:
                result = run_command(["python", "--version"])
            except:
                errors.append(f"runtime.python_version: 發生未預期錯誤")
                checks.append(record_check(
                    "runtime.python_version",
                    "收集 Python 版本",
                    "unknown",
                    "bare except caught",
                ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": errors,
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["blocked"] is False
    assert result["issues"] == []


def test_allows_run_command_generic_exception_with_structured_error_return() -> None:
    result = _check(
        """
        import json
        import platform
        import shutil
        import subprocess
        from datetime import datetime, timezone

        errors: list[str] = []

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"secret", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except Exception as exc:
                return {"stdout": "", "stderr": str(exc), "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(raw),
            }

        checks = []
        python_bin = shutil.which("python")
        if not command_available("python") or python_bin is None:
            checks.append(record_check(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "python not found",
            ))
        else:
            result = run_command([python_bin, "--version"])
            if result["returncode"] is None:
                errors.append("runtime.python_version: 指令執行失敗")
                status = "unknown"
            else:
                status = "pass" if result["returncode"] == 0 else "fail"
            checks.append(record_check(
                "runtime.python_version",
                "收集 Python 版本",
                status,
                str(result["stdout"] or result["stderr"] or ""),
                raw=json.dumps(result, ensure_ascii=False),
            ))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": errors,
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["blocked"] is False
    assert result["issues"] == []


def test_run_command_reraise_gets_structured_error_repair_hint() -> None:
    result = _check(
        """
        import json
        import platform
        import shutil
        import subprocess
        from datetime import datetime, timezone

        errors: list[str] = []

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = subprocess.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except Exception as exc:
                raise Exception(f"未預期錯誤: {str(exc)[:200]}")
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(raw),
            }

        checks = []
        check_id = "runtime.python_version"
        try:
            result = run_command(["python", "--version"]) if command_available("python") else {"stdout": "", "stderr": "", "returncode": None}
        except Exception as exc:
            errors.append(f"{check_id}: 未預期錯誤: {str(exc)[:200]}")
            checks.append(record_check(check_id, "收集 Python 版本", "unknown", "未預期錯誤"))
        else:
            checks.append(record_check(check_id, "收集 Python 版本", "unknown", "已收集", result))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "checks": checks,
            "errors": errors,
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is False
    assert result["issues"] == ["bare except / except Exception 後未將錯誤記錄到 errors"]
    hint = next(
        hint
        for hint in result["fix_hints"]
        if hint["type"] == "normalize_run_command_error_contract"
    )
    assert hint["function"] == "run_command"
    assert hint["target"] == "run_command_exception_handler"
    assert '"returncode": None' in hint["required_pattern"]


def test_allows_import_aliases_for_quality_call_detection() -> None:
    result = _check(
        """
        import json as js
        import platform
        import re
        import subprocess as sp
        from datetime import datetime, timezone
        from helpers import record_check as rc
        from shutil import which as shwhich
        from subprocess import TimeoutExpired as CmdTimeout

        errors: list[str] = []

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"secret", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shwhich(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            try:
                completed = sp.run(
                    argv,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except CmdTimeout:
                return {"stdout": "", "stderr": "timeout", "returncode": None}
            except FileNotFoundError:
                return {"stdout": "", "stderr": "not found", "returncode": None}
            return {
                "stdout": completed.stdout,
                "stderr": completed.stderr,
                "returncode": completed.returncode,
            }

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id,
                "title": title,
                "status": status,
                "evidence": evidence,
                "raw": truncate_output(redact_sensitive_text(raw)),
            }

        checks = []
        if not command_available("python"):
            checks.append(rc(
                "runtime.python_version",
                "收集 Python 版本",
                "unknown",
                "python not found",
            ))
        else:
            result = run_command(["python", "--version"])
            if result["returncode"] is None:
                errors.append("runtime.python_version: 指令執行失敗")
                status = "unknown"
            else:
                status = "pass" if result["returncode"] == 0 else "fail"
            checks.append(rc(
                "runtime.python_version",
                "收集 Python 版本",
                status,
                str(result["stdout"] or result["stderr"] or ""),
                raw=js.dumps(result, ensure_ascii=False),
            ))

        print(js.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": errors,
        }, ensure_ascii=False))
        """
    )

    assert result["approved"] is True
    assert result["blocked"] is False
    assert result["issues"] == []


def test_blocks_except_exception_without_errors_append() -> None:
    script_content = """
        import json
        import platform
        import re
        import shutil
        import subprocess
        from datetime import datetime, timezone

        def truncate_output(text: str, limit: int = 400) -> str:
            return text[:limit]

        def redact_sensitive_text(text: str) -> str:
            return re.sub(r"secret", "[redacted]", text, flags=re.IGNORECASE)

        def command_available(command: str) -> bool:
            return shutil.which(command) is not None

        def run_command(argv: list[str], timeout: int = 5) -> dict[str, object]:
            return {"stdout": "", "stderr": "", "returncode": 0}

        def record_check(check_id: str, title: str, status: str, evidence: str, raw: str = "") -> dict[str, str]:
            return {
                "id": check_id, "title": title, "status": status,
                "evidence": evidence, "raw": truncate_output(redact_sensitive_text(raw)),
            }

        checks = []
        try:
            result = run_command(["python", "--version"])
        except Exception:
            checks.append(record_check("python", "Python", "fail", "exception"))

        print(json.dumps({
            "schema_version": "teacher_judge_result.v1",
            "metadata": {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "platform": platform.platform(),
            },
            "summary": "collected",
            "checks": checks,
            "errors": [],
        }, ensure_ascii=False))
    """
    _assert_blocked(
        script_content,
        "except Exception",
        "errors",
    )
    result = _check(script_content)
    hint = next(
        hint
        for hint in result["fix_hints"]
        if hint.get("type") == "add_errors_append_in_except"
    )
    assert hint["lineno"] > 0
    assert hint["end_lineno"] >= hint["lineno"]
    assert "except Exception" in hint["snippet"]
    assert hint["target"] == "collection_exception_handler"
    assert "errors.append" in hint["required_pattern"]
