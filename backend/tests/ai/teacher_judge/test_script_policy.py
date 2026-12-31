"""Safety regression tests shared by deterministic script compilation."""

from __future__ import annotations

import ast

import pytest

from app.ai.teacher_judge.script_policy import (
    MAX_RESULT_JSON_DEPTH,
    MAX_VALIDATION_ERROR_CHARS,
    _import_aliases,
    check_script_policy,
    dangerous_command_issue,
    normalize_managed_script_checks,
    validate_managed_script_output,
)


def test_script_policy_blocks_destructive_commands() -> None:
    result = check_script_policy(
        "import subprocess\nsubprocess.run('rm -rf /', shell=True)"
    )

    assert result["approved"] is False
    assert result["blocked"] is True
    assert any("rm -rf" in issue for issue in result["issues"])


@pytest.mark.parametrize(
    "argv",
    [
        '["bash", "-c", "echo hello"]',
        '["sh", "-c", "cat .env"]',
        '["git", "commit", "-m", "change"]',
    ],
)
def test_script_policy_blocks_shell_launchers_and_writing_git(argv: str) -> None:
    result = check_script_policy(
        f"""
import json
import subprocess

subprocess.run({argv}, timeout=5)
print(json.dumps({{"schema_version": "teacher_judge_result.v1", "metadata": {{"timestamp": "now", "platform": "test"}}, "checks": [], "errors": []}}, ensure_ascii=False))
""".strip()
    )

    assert result["approved"] is False


@pytest.mark.parametrize(
    "argv",
    [
        '["echo", "hello"]',
        '["git", "status", "--short"]',
        '["ping", "-c", "1", "127.0.0.1"]',
    ],
)
def test_script_policy_allows_read_only_commands(argv: str) -> None:
    result = check_script_policy(
        f"""
import json
import subprocess

subprocess.run({argv}, cwd="/srv/student/project", timeout=5)
print(json.dumps({{"schema_version": "teacher_judge_result.v1", "metadata": {{"timestamp": "now", "platform": "test"}}, "checks": [], "errors": []}}, ensure_ascii=False))
""".strip()
    )

    assert result["approved"] is True


def test_script_policy_blocks_external_network_requests() -> None:
    result = check_script_policy(
        """
import json
import requests

requests.get("https://example.com/collect", timeout=5)
print(json.dumps({"schema_version": "teacher_judge_result.v1", "checks": [], "errors": []}))
""".strip()
    )

    assert result["approved"] is False
    assert any("localhost" in issue for issue in result["issues"])


def test_script_policy_allows_localhost_get_with_timeout() -> None:
    result = check_script_policy(
        """
import json
import requests

requests.get("http://127.0.0.1:5678/health", timeout=5)
print(json.dumps({"schema_version": "teacher_judge_result.v1", "metadata": {"timestamp": "now", "platform": "test"}, "checks": [], "errors": []}, ensure_ascii=False))
""".strip()
    )

    assert result["approved"] is True


def test_validate_managed_script_output_contract() -> None:
    valid = validate_managed_script_output(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "summary": "ok",
            "checks": [
                {
                    "id": "service",
                    "title": "Service check",
                    "status": "pass",
                    "evidence": "running",
                    "raw": "",
                }
            ],
            "errors": [],
        }
    )
    invalid = validate_managed_script_output(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": [{"id": "service", "title": "Service check", "status": "done"}],
            "errors": [],
        }
    )

    assert valid["valid"] is True
    assert valid["checks_count"] == 1
    assert invalid["valid"] is False


def test_validate_managed_script_output_coerces_structured_evidence() -> None:
    """evidence／raw 給物件或陣列時轉成 JSON 字串，不判整份結果失敗。"""
    result = validate_managed_script_output(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": [
                {
                    "id": "sysinfo",
                    "title": "System info",
                    "status": "collected",
                    "evidence": ["uname -a", "hostname"],
                    "raw": {"kernel": "6.1", "hostname": "lab"},
                },
                {"id": "exit", "title": "Exit code", "status": "pass", "raw": 0, "evidence": None},
            ],
            "errors": [],
        }
    )

    assert result["valid"] is True
    assert result["checks_count"] == 2


def test_normalize_managed_script_checks_turns_structured_raw_into_text() -> None:
    """存進 parsed_result 的 checks[].raw／evidence 也要是字串，學生頁才不會看到 Python repr。"""
    data = {
        "schema_version": "teacher_judge_result.v1",
        "metadata": {"timestamp": "now", "platform": "test"},
        "checks": [
            {"id": "a", "title": "A", "status": "pass", "evidence": "ok", "raw": {}},
            {"id": "b", "title": "B", "status": "fail", "evidence": {"port": 80}, "extra": 1},
        ],
        "errors": [],
    }

    normalized = normalize_managed_script_checks(data)

    assert normalized["checks"][0]["raw"] == "{}"
    assert normalized["checks"][0]["evidence"] == "ok"
    assert normalized["checks"][1]["evidence"] == '{"port": 80}'
    # model_dump() 會補上預設值，且未定義的額外欄位不存進 parsed_result。
    assert normalized["checks"][1]["raw"] == ""
    assert "extra" not in normalized["checks"][1]
    assert data["checks"][0]["raw"] == {}


def test_validate_managed_script_output_rejects_lone_surrogate_in_extra_field() -> None:
    """孤立代理字元藏在未定義的額外欄位時，pydantic 驗證不會擋下；
    寫進 PostgreSQL json 後老師讀取批次時序列化會回 500。"""
    payload = (
        '{"schema_version": "teacher_judge_result.v1", '
        '"metadata": {"timestamp": "now", "platform": "test"}, '
        '"checks": [{"id": "a", "title": "A", "status": "pass", '
        '"x": "\\ud800"}], "errors": []}'
    )

    result = validate_managed_script_output(payload)

    assert result["valid"] is False
    assert "UTF-8" in str(result["error"])


def test_normalize_managed_script_checks_drops_extra_field_with_lone_surrogate() -> None:
    """正規化只留定義欄位，額外欄位裡的孤立代理字元不進 parsed_result。"""
    import json as _json

    data = {
        "schema_version": "teacher_judge_result.v1",
        "metadata": {"timestamp": "now", "platform": "test"},
        "checks": [
            {"id": "a", "title": "A", "status": "pass", "x": "\ud800"},
        ],
        "errors": [],
        "extra_top": "\ud800",
    }

    normalized = normalize_managed_script_checks(data)

    assert "x" not in normalized["checks"][0]
    assert "extra_top" not in normalized
    _json.dumps(normalized, ensure_ascii=False).encode("utf-8")


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_validate_managed_script_output_rejects_non_standard_json_constants(
    constant: str,
) -> None:
    """學生機器可竄改 result.json；NaN 若被收下，PostgreSQL json 欄位會拒絕
    寫入，整個 run（含其他學生）的結果都存不進去。"""
    payload = (
        '{"schema_version": "teacher_judge_result.v1", '
        '"metadata": {"timestamp": "now", "platform": "test"}, '
        f'"checks": [], "errors": [], "extra": {constant}}}'
    )

    result = validate_managed_script_output(payload)

    assert result["valid"] is False
    assert constant in str(result["error"])


def _result_with(*, extra: str = "0", check_extra: str = "0") -> str:
    return (
        '{"schema_version": "teacher_judge_result.v1", '
        '"metadata": {"timestamp": "now", "platform": "test"}, '
        '"checks": [{"id": "a", "title": "A", "status": "pass", '
        f'"extra": {check_extra}}}], "errors": [], "extra": {extra}}}'
    )


@pytest.mark.parametrize(
    "number",
    ["1e999", "-1e999", pytest.param("1" + "0" * 400 + ".0", id="no-exponent")],
)
@pytest.mark.parametrize("shape", ["{}", "[0, {}]", '{{"a": [{{"b": {}}}]}}'])
@pytest.mark.parametrize("field", ["extra", "check_extra"])
def test_validate_managed_script_output_rejects_overflowing_numbers(
    number: str, shape: str, field: str
) -> None:
    """溢位的數字會被 json.loads 解析成 inf，不經過 parse_constant。"""
    result = validate_managed_script_output(
        _result_with(**{field: shape.format(number)})
    )

    assert result["valid"] is False
    assert "超出範圍的數值" in str(result["error"])


@pytest.mark.parametrize("evidence", [float("inf"), [float("nan")], {"x": float("-inf")}])
def test_validate_managed_script_output_rejects_non_finite_values_in_dict_payload(
    evidence: object,
) -> None:
    result = validate_managed_script_output(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": [
                {"id": "a", "title": "A", "status": "pass", "evidence": evidence}
            ],
            "errors": [],
        }
    )

    assert result["valid"] is False


@pytest.mark.parametrize("number", ["1.7e308", "-1.7e308", "1e-999", "12345678901234567890"])
def test_validate_managed_script_output_accepts_finite_numbers(number: str) -> None:
    assert validate_managed_script_output(_result_with(extra=number))["valid"] is True


@pytest.mark.parametrize("depth", [MAX_RESULT_JSON_DEPTH, 5000, 60000])
@pytest.mark.parametrize("brackets", [("[", "]"), ('{"a":', "}")])
def test_validate_managed_script_output_rejects_excessive_nesting(
    depth: int, brackets: tuple[str, str]
) -> None:
    """較新的 Python 能解析的層數比能重新編碼的多，寫入資料庫時才會失敗。"""
    opening, closing = brackets
    extra = opening * depth + "0" + closing * depth

    result = validate_managed_script_output(_result_with(extra=extra))

    assert result["valid"] is False
    assert "巢狀" in str(result["error"])


def test_validate_managed_script_output_accepts_nesting_up_to_the_limit() -> None:
    # 最外層物件本身算一層
    depth = MAX_RESULT_JSON_DEPTH - 1
    payload = _result_with(extra="[" * depth + "0" + "]" * depth)

    assert validate_managed_script_output(payload)["valid"] is True


def _policy_script(body: str) -> str:
    return (
        "import json\n"
        "import subprocess\n"
        f"{body}\n"
        'print(json.dumps({"schema_version": "teacher_judge_result.v1", '
        '"metadata": {"timestamp": "now", "platform": "test"}, '
        '"checks": [], "errors": []}, ensure_ascii=False))\n'
    )


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("find / -name x -delete", "禁止使用 find -delete"),
        ("Remove-Item C:\\x -Recurse", "禁止使用 Remove-Item -Recurse"),
        ("remove-item -Recurse C:\\x", "禁止使用 Remove-Item -Recurse"),
    ],
)
def test_dangerous_command_issue_flags_delete_and_recurse_flags(
    command: str, expected: str
) -> None:
    assert dangerous_command_issue(command) == expected


def test_check_script_policy_flags_find_delete_and_remove_item() -> None:
    find_result = check_script_policy(
        _policy_script('subprocess.run(["find", "/", "-name", "x", "-delete"], timeout=5)')
    )
    assert find_result["approved"] is False
    assert any("find -delete" in issue for issue in find_result["issues"])

    remove_result = check_script_policy(
        _policy_script('subprocess.run("Remove-Item C:/x -Recurse", timeout=5)')
    )
    assert remove_result["approved"] is False
    assert any("Remove-Item -Recurse" in issue for issue in remove_result["issues"])


@pytest.mark.parametrize(
    "command",
    [
        "cat /srv/app/reset.sh",
        "grep -c fix /srv/log",
        "systemctl status cleanup.timer",
        "grep shutdown /var/log/syslog",
        "ls /srv/reset",
    ],
)
def test_dangerous_command_issue_allows_danger_words_in_arguments(command: str) -> None:
    assert dangerous_command_issue(command) is None


@pytest.mark.parametrize(
    "command",
    ["shutdown", "shutdown -h now", "/sbin/shutdown -h now", "reboot", "sudo shutdown", "git reset --hard"],
)
def test_dangerous_command_issue_still_blocks_dangerous_commands(command: str) -> None:
    assert dangerous_command_issue(command) is not None


def test_dangerous_command_issue_allows_service_name_that_is_a_danger_word() -> None:
    # service 的第一個參數是服務名稱，不是子命令。
    assert dangerous_command_issue("service cleanup status") is None


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8080/reset",
        "http://localhost/api/fix",
        "http://localhost:8080/password-reset",
        "http://localhost/api/shutdown",
        "http://127.0.0.1:8080/cleanup",
    ],
)
def test_check_script_policy_allows_localhost_get_with_danger_words_in_path(url: str) -> None:
    result = check_script_policy(
        f"""
import json
import requests

requests.get({url!r}, timeout=5)
print(json.dumps({{"schema_version": "teacher_judge_result.v1", "metadata": {{"timestamp": "now", "platform": "test"}}, "checks": [], "errors": []}}, ensure_ascii=False))
""".strip()
    )

    assert result["approved"] is True, result["issues"]


def test_import_aliases_without_asname_binds_top_level_package() -> None:
    assert _import_aliases(ast.parse("import urllib.request\n")) == {"urllib": "urllib"}
    assert _import_aliases(ast.parse("import urllib.request as req\n")) == {
        "req": "urllib.request"
    }
    assert _import_aliases(ast.parse("import subprocess\n")) == {"subprocess": "subprocess"}


def test_check_script_policy_blocks_urllib_urlopen_to_non_localhost() -> None:
    result = check_script_policy(
        _policy_script(
            "import urllib.request\n"
            'urllib.request.urlopen("http://10.0.0.5/", timeout=5)'
        )
    )

    assert result["approved"] is False
    assert any("localhost" in issue for issue in result["issues"])


def test_check_script_policy_allows_urllib_request_variable_to_localhost() -> None:
    result = check_script_policy(
        _policy_script(
            "import urllib.request\n"
            'request = urllib.request.Request("http://localhost:8080/password-reset", method="GET")\n'
            "with urllib.request.urlopen(request, timeout=5) as response:\n"
            "    pass"
        )
    )

    assert result["approved"] is True, result["issues"]


def test_check_script_policy_blocks_urllib_request_variable_to_non_localhost() -> None:
    result = check_script_policy(
        _policy_script(
            "import urllib.request\n"
            'request = urllib.request.Request("http://10.0.0.5/", method="GET")\n'
            "with urllib.request.urlopen(request, timeout=5) as response:\n"
            "    pass"
        )
    )

    assert result["approved"] is False
    assert any("localhost" in issue for issue in result["issues"])


def test_check_script_policy_blocks_urllib_request_variable_with_post_method() -> None:
    result = check_script_policy(
        _policy_script(
            "import urllib.request\n"
            'request = urllib.request.Request("http://localhost/", method="POST")\n'
            "with urllib.request.urlopen(request, timeout=5) as response:\n"
            "    pass"
        )
    )

    assert result["approved"] is False


@pytest.mark.parametrize(
    "call",
    [
        'subprocess.check_output(["ls"], timeout=5)',
        'subprocess.check_call(["ls"], timeout=5)',
        'subprocess.getoutput("ls")',
        'subprocess.getstatusoutput("ls")',
        'subprocess.check_output(["ls"], timeout=5, shell=True)',
    ],
)
def test_check_script_policy_blocks_other_subprocess_execution_calls(call: str) -> None:
    result = check_script_policy(_policy_script(call))

    assert result["approved"] is False


def test_check_script_policy_blocks_subprocess_getstatusoutput() -> None:
    result = check_script_policy(_policy_script('subprocess.getstatusoutput("ls")'))
    assert result["approved"] is False
    assert any("getstatusoutput" in issue for issue in result["issues"])

    alias_result = check_script_policy(
        _policy_script(
            "from subprocess import getstatusoutput\n"
            'getstatusoutput("ls")'
        )
    )
    assert alias_result["approved"] is False
    assert any("getstatusoutput" in issue for issue in alias_result["issues"])


def test_validate_managed_script_output_bounds_many_validation_errors() -> None:
    result = validate_managed_script_output(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": [{} for _ in range(2000)],
            "errors": [],
        }
    )

    assert result["valid"] is False
    assert len(str(result["error"])) <= MAX_VALIDATION_ERROR_CHARS


def test_validate_managed_script_output_rejects_too_many_checks_or_errors() -> None:
    valid_check = {"id": "a", "title": "A", "status": "pass"}
    too_many_checks = validate_managed_script_output(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": [dict(valid_check) for _ in range(1001)],
            "errors": [],
        }
    )
    assert too_many_checks["valid"] is False

    too_many_errors = validate_managed_script_output(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": [],
            "errors": ["error"] * 101,
        }
    )
    assert too_many_errors["valid"] is False

    too_long_error = validate_managed_script_output(
        {
            "schema_version": "teacher_judge_result.v1",
            "metadata": {"timestamp": "now", "platform": "test"},
            "checks": [],
            "errors": ["x" * 2001],
        }
    )
    assert too_long_error["valid"] is False
