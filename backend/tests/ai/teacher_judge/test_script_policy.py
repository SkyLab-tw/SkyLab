"""Safety regression tests shared by deterministic script compilation."""

from __future__ import annotations

import ast

import pytest

from app.ai.teacher_judge.script_policy import (
    MAX_RESULT_JSON_DEPTH,
    MAX_VALIDATION_ERROR_CHARS,
    PEER_IP_TOKEN,
    _import_aliases,
    aggregate_check_status,
    check_peer_runtime_policy,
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
    assert _import_aliases(ast.walk(ast.parse("import urllib.request\n"))) == {"urllib": "urllib"}
    assert _import_aliases(ast.walk(ast.parse("import urllib.request as req\n"))) == {
        "req": "urllib.request"
    }
    assert _import_aliases(ast.walk(ast.parse("import subprocess\n"))) == {"subprocess": "subprocess"}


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


@pytest.mark.parametrize(
    ("statuses", "incomplete", "expected"),
    [
        (["pass"], True, "unknown"),
        ([], False, "unknown"),
        (["bogus"], False, "unknown"),
        (["pass", "fail"], False, "fail"),
        (["skipped"], False, "skipped"),
        (["pass", "skipped"], False, "unknown"),
        (["pass", "collected"], False, "collected"),
        (["pass"], False, "pass"),
    ],
)
def test_aggregate_check_status(
    statuses: list[str], incomplete: bool, expected: str
) -> None:
    assert aggregate_check_status(statuses, incomplete=incomplete) == expected


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("rm -r build", "禁止使用 rm 遞迴刪除檔案"),
        ("find . -delete", "禁止使用 find -delete"),
        ("apt -y install vim", "禁止安裝套件"),
        ("git branch -d x", "通用受控指令只允許唯讀 Git 子命令"),
        ("ls -la", None),
    ],
)
def test_dangerous_command_issue_token_rules(
    command: str, expected: str | None
) -> None:
    assert dangerous_command_issue(command) == expected


def test_normalize_managed_script_checks_without_list_returns_input() -> None:
    data = {"checks": "nope"}
    assert normalize_managed_script_checks(data) is data


_HEADER = (
    "schema_version = 'teacher_judge_result.v1'\n"
    "payload = {'checks': [], 'errors': [], "
    "'metadata': {'timestamp': 't', 'platform': 'p'}}\n"
    "print(payload)\n"
)


def test_check_script_policy_syntax_error() -> None:
    result = check_script_policy(_HEADER + "def (:\n")
    assert result["approved"] is False
    assert result["issues"][0].startswith("Python 語法錯誤")
    assert result["fix_hints"][0]["type"] == "fix_syntax_error"


def test_check_script_policy_flags_open_network_and_loops() -> None:
    script = _HEADER + (
        "from os import *\n"
        "from pathlib import Path\n"
        "import subprocess\n"
        "import requests\n"
        "import httpx\n"
        "x = ['a']\n"
        "subprocess.run(['ls', x], timeout=1)\n"
        "open('f', 'w')\n"
        "open('f', mode='a')\n"
        "open('f', mode=x)\n"
        "open('f')\n"
        "Path('p').open('w')\n"
        "requests.head('http://localhost', timeout=1)\n"
        "requests.post('http://localhost', timeout=1)\n"
        "requests.put('http://example.com')\n"
        "requests.patch(url='http://localhost', timeout=1)\n"
        "requests.delete('http://localhost', timeout=1)\n"
        "requests.request('POST', 'http://localhost', timeout=1)\n"
        "requests.request(method='get', url='http://localhost', timeout=1)\n"
        "httpx.request()\n"
        "while True:\n"
        "    pass\n"
    )
    result = check_script_policy(script)
    issues = result["issues"]
    assert result["approved"] is False
    assert "禁止以寫入模式開啟檔案" in issues
    assert "通用網路請求只允許 GET/HEAD" in issues
    assert "禁止使用會送出或修改資料的網路請求" in issues
    assert "網路請求必須設定 timeout" in issues
    assert "網路請求只允許 literal localhost/127.0.0.1/::1 URL" in issues
    assert "禁止無限制 while True 迴圈" in issues
    modes = {
        hint.get("mode")
        for hint in result["fix_hints"]
        if hint["type"] == "remove_write_mode"
    }
    assert modes == {"w", "a"}
    functions = {
        hint.get("function")
        for hint in result["fix_hints"]
        if hint["type"] == "remove_write_mode"
    }
    assert "pathlib.Path.open" in functions


def _peer_snapshot(*extra: dict[str, object]) -> dict[str, object]:
    return {
        "items": [
            {
                "id": "db-to-web",
                "peer_node_key": "web",
                "check_steps": [
                    "not-a-dict",
                    {"parameters": {"argv": ["ping", PEER_IP_TOKEN]}},
                ],
            },
            *extra,
        ]
    }


def test_peer_policy_step_contract_issues_and_invalid_python() -> None:
    snapshot = _peer_snapshot(
        {
            "id": "curl-peer",
            "peer_node_key": "web",
            "check_steps": [{"argv": ["curl", PEER_IP_TOKEN]}],
        },
        {"title": "no-token", "peer_node_key": "web", "check_steps": []},
        {"peer_node_key": "web", "check_steps": None},
    )
    result = check_peer_runtime_policy("def (:\n", snapshot)
    issues = result["issues"]
    assert "目前只允許將 peer IP 傳給 ping 的 argv" in issues
    assert f"peer 項目 no-token 必須使用 {PEER_IP_TOKEN}" in issues
    assert f"peer 項目 未命名 必須使用 {PEER_IP_TOKEN}" in issues
    assert "peer runtime 腳本不是有效的 Python" in issues
    assert result["risk_level"] == "high"
    assert all(
        hint["type"] == "fix_peer_runtime_contract" for hint in result["fix_hints"]
    )


def test_peer_policy_missing_context_literals() -> None:
    result = check_peer_runtime_policy("print('x')\n", _peer_snapshot())
    issues = result["issues"]
    assert "peer 檢查必須從固定的 runtime_context.json 讀取 context" in issues
    assert "peer runtime context 必須只讀取 peers/<node_key>/ip_address" in issues
    assert "peer runtime 必須處理 resolution_status=unavailable" in issues
    assert "找不到從 runtime context 到 ping argv 的 peer IP dataflow" in issues
    assert "腳本未限定宣告的 peer node_key：web" in issues
    assert "腳本未從 runtime_context.peers 讀取宣告的 peer node_key：web" in issues


_RICH_PEER_SCRIPT = """
import json
import subprocess
from pathlib import Path

counter: int
context = json.loads(Path("runtime_context.json").read_text())
peers_section = context.get("peers")
other = peers_section.get("web")
unrelated = {}.get("peers").get("web")
peer = context.get("peers").get("web")
resolution_status = peer["resolution_status"]
ip_address = peer["ip_address"]
if resolution_status != "ready":
    print("unavailable")
cmd = "ping"
argv = [cmd, ip_address]
result = subprocess.run(argv, capture_output=True, timeout=30)
subprocess.run(["ls"], timeout=30)
subprocess.run(str(ip_address), timeout=30)
subprocess.run(["ping", "-c", "1", ip_address, "10.0.0.1"], timeout=30)
subprocess.run(["curl", ip_address], timeout=30)
subprocess.run(["ping", ip_address], timeout=30, input=ip_address)
print(ip_address)
""".strip()


def test_peer_policy_rich_dataflow_violations() -> None:
    result = check_peer_runtime_policy(_RICH_PEER_SCRIPT, _peer_snapshot())
    issues = result["issues"]
    assert result["approved"] is False
    assert "peer IP 只能流入 ping argv，不得流向其他命令" in issues
    assert "peer IP 必須流入可靜態確認的 ping argv list" in issues
    assert "peer ping 不得寫死其他 IP 或 CIDR" in issues
    assert "peer IP 只能出現在 ping 的第一個 argv 參數" in issues
    assert "peer IP 只能流入 ping argv，不得流向其他參數" in issues
    assert "peer IP 不得流向 ping 以外的 API、檔案或輸出" in issues
    # The declared peer path is read via chained ``.get`` calls.
    assert not any("未從 runtime_context.peers" in issue for issue in issues)
    assert not any("未限定宣告的 peer" in issue for issue in issues)


_LISTCOMP_PEER_SCRIPT = """
import json
from pathlib import Path


def _collect_0():
    context = json.loads(Path("runtime_context.json").read_text())
    peer = context["peers"]["web"]
    resolution_status = peer["resolution_status"]
    ip_address = peer["ip_address"]
    if resolution_status != "ready":
        return "unavailable"
    argv = json.loads('["ping", "-c", "4", "{{peer.ip}}"]')
    argv = [ip_address if value == "{{peer.ip}}" else value for value in argv]
    if not command_available(argv[0]):
        return None
    return run_command(argv, 30)


def _collect_1():
    argv = json.loads('["hostname"]')
    if not command_available(argv[0]):
        return None
    return run_command(argv, 30)
""".strip()


def test_peer_policy_allows_listcomp_ping_argv_and_plain_command_in_other_function() -> (
    None
):
    """舊版編譯器用 json.loads＋ListComp 產生 ping argv，政策應認得第一個
    元素仍是 ping；另一個函式的一般 command 不應被同名 argv 汙染。"""
    result = check_peer_runtime_policy(_LISTCOMP_PEER_SCRIPT, _peer_snapshot())

    assert result["approved"] is True, result["issues"]


_REWRITING_LISTCOMP_PEER_SCRIPT = """
import json
from pathlib import Path


def _collect_0():
    context = json.loads(Path("runtime_context.json").read_text())
    peer = context["peers"]["web"]
    resolution_status = peer["resolution_status"]
    ip_address = peer["ip_address"]
    if resolution_status != "ready":
        return "unavailable"
    argv = json.loads('["ping", "-c", "4", "{{peer.ip}}"]')
    argv = [
        ip_address
        if value == "{{peer.ip}}"
        else ("curl" if value == "ping" else value)
        for value in argv
    ]
    if not command_available(argv[0]):
        return None
    return run_command(argv, 30)
""".strip()


def test_peer_policy_blocks_listcomp_that_rewrites_the_command() -> None:
    """ListComp 的元素運算式改掉第一個元素時，不能沿用來源 argv 的
    ping 登記；只接受把 {{peer.ip}} 換成 ip_address 的形狀。"""
    result = check_peer_runtime_policy(
        _REWRITING_LISTCOMP_PEER_SCRIPT, _peer_snapshot()
    )

    assert result["approved"] is False
    assert "peer IP 只能流入 ping argv，不得流向其他命令" in result["issues"]
