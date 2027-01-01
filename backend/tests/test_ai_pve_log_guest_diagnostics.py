from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

import pytest

from app.ai.pve_log import chat as chat_module
from app.ai.pve_log import collector
from app.ai.pve_log import ssh_exec as ssh_exec_module
from app.ai.pve_log.guest_diagnostics import (
    ERROR_CODE_COMMAND_FAILED,
    ERROR_CODE_RESOLVE_FAILED,
    GUEST_DIAGNOSTIC_PROBES,
    JOURNAL_MAX_ENTRIES,
    JOURNAL_MINIMUM_PRIORITY,
    JOURNAL_WINDOW_MINUTES,
    TOP_PROCESSES_LIMIT,
    GuestProbe,
    ProbeResult,
    build_guest_diagnostics_result,
    build_resource_section,
    combine_collection_status,
    combine_group_status,
    empty_guest_section,
    parse_failed_services,
    parse_guest_probe_results,
    parse_journal_entries,
    parse_process_list,
    parse_service_units,
    redact_sensitive_text,
    resource_detail_says_paused,
    resource_detail_says_stopped,
)

# ---------------------------------------------------------------------------
# systemctl parsers
# ---------------------------------------------------------------------------


def test_parse_service_units_counts_active_and_sub_states() -> None:
    output = (
        "sshd.service              loaded active   running  OpenSSH server\n"
        "cron.service              loaded active   running  Regular background program\n"
        "nginx.service             loaded failed   failed   A high performance web server\n"
        "student-app.service       loaded active   exited   Student Application\n"
        "dropbear.service          loaded inactive dead     BSD_DROPBEAR daemon\n"
    )
    stats = parse_service_units(output)
    assert stats.total == 5
    assert stats.by_active_state == {
        "active": 3,
        "failed": 1,
        "inactive": 1,
    }
    assert stats.by_sub_state == {
        "running": 2,
        "failed": 1,
        "exited": 1,
        "dead": 1,
    }
    assert stats.skipped_rows == 0
    assert stats.hit_row_cap is False


def test_parse_service_units_skips_broken_rows_and_empty_output() -> None:
    stats = parse_service_units("only-one-column\n")
    assert stats.total == 0
    assert stats.skipped_rows == 1
    assert parse_service_units("").total == 0


def test_parse_service_units_ignores_non_service_rows() -> None:
    # cloud-init 對 root 的拒絕訊息、socket 等四欄以上文字都不是
    # 服務統計，不可算成一筆服務。
    stats = parse_service_units(
        'Please login as the user "student" rather than the user "root".\n'
        "cups.socket loaded active listening Printer socket\n"
        "sshd.service loaded active running OpenSSH server\n"
    )
    assert stats.total == 1
    assert stats.by_active_state == {"active": 1}
    assert stats.skipped_rows == 2


def test_parse_failed_services_keeps_service_units_only() -> None:
    output = (
        "nginx.service        loaded failed failed A high performance web server\n"
        "cups.socket          loaded failed failed  -- printer socket\n"
        "student-app.service  loaded failed failed Student Application --password=abc123\n"
    )
    failed, skipped, hit_cap = parse_failed_services(output)
    assert skipped == 0
    assert hit_cap is False
    names = [entry["name"] for entry in failed]
    assert names == ["nginx.service", "student-app.service"]
    assert failed[1]["description"].endswith("[REDACTED]")


def test_parse_failed_services_reports_hit_cap_when_more_than_cap() -> None:
    rows = [
        f"s{i}.service loaded failed failed Service {i}" for i in range(25)
    ]
    entries, skipped, hit_cap = parse_failed_services("\n".join(rows))
    assert skipped == 0
    assert len(entries) == 20
    assert hit_cap is True

    exactly_cap = "\n".join(
        f"s{i}.service loaded failed failed Service {i}" for i in range(20)
    )
    _, _, hit_cap_at_cap = parse_failed_services(exactly_cap)
    assert hit_cap_at_cap is False


def test_services_section_marks_partial_when_failed_services_hit_cap() -> None:
    warnings: list[str] = []
    sections = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=0,
                stdout="a.service loaded active running A\n",
            ),
            "failed_services": ProbeResult(
                name="failed_services",
                exit_code=0,
                stdout="\n".join(
                    f"s{i}.service loaded failed failed Service {i}"
                    for i in range(25)
                ),
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "recent_logs": ProbeResult(
                name="recent_logs", exit_code=0, stdout=""
            ),
        },
        warnings=warnings,
    )
    assert len(sections["services"]["failed_services"]) == 20
    assert sections["services"]["collection_status"] == "partial"
    assert warnings


# ---------------------------------------------------------------------------
# ps parser
# ---------------------------------------------------------------------------


def test_parse_process_list_parses_fields_and_redacts_args() -> None:
    output = (
        "  1234 www-data python3 82.5 12.3 3600 python3 main.py --password=secret123\n"
        "  1200 root kworker 0.0 0.1 7200 [kworker/0:1]\n"
        "  1199 root nginx 1.5 30.8 86400 nginx: worker process --api-key=sk-abc\n"
    )
    parsed = parse_process_list(output, limit=10)
    assert len(parsed.entries) == 3
    first = parsed.entries[0]
    assert first["pid"] == 1234
    assert first["user"] == "www-data"
    assert first["comm"] == "python3"
    assert first["cpu_pct"] == 82.5
    assert first["mem_pct"] == 12.3
    assert first["uptime_seconds"] == 3600
    assert "--password=[REDACTED]" in first["args"]
    assert "secret123" not in first["args"]
    assert parsed.skipped_rows == 0
    assert parsed.hit_row_cap is False


def test_parse_process_list_limits_and_counts_broken_rows() -> None:
    lines = [
        f"  {i} u{i} proc 1.0 1.0 100 /usr/bin/proc{i}"
        for i in range(1, 15)
    ]
    lines.insert(5, "broken-row")
    parsed = parse_process_list("\n".join(lines), limit=10)
    assert len(parsed.entries) == 10
    assert parsed.skipped_rows == 1
    assert parsed.hit_row_cap is True


def test_parse_process_list_skips_unparseable_numbers() -> None:
    output = "  abc root proc not-a-float 1.0 100 cmd\n"
    parsed = parse_process_list(output, limit=10)
    assert parsed.entries == []
    assert parsed.skipped_rows == 1


def test_parse_process_list_handles_comm_with_spaces() -> None:
    output = (
        "  10 user Isolated Web Co 5.0 30.0 100 firefox --password=hunter2\n"
        "  11 root npm run start 5 3 10 npm run start\n"
        "  12 root tmux: server 0.1 0.2 30 tmux\n"
        "  13 root init 0.0 0.1 100\n"
    )
    parsed = parse_process_list(output, limit=10)
    assert parsed.skipped_rows == 0
    assert [entry["comm"] for entry in parsed.entries] == [
        "Isolated Web Co",
        "npm run start",
        "tmux: server",
        "init",
    ]
    assert parsed.entries[0]["cpu_pct"] == 5.0
    assert parsed.entries[0]["mem_pct"] == 30.0
    assert parsed.entries[0]["uptime_seconds"] == 100
    assert "hunter2" not in parsed.entries[0]["args"]
    assert parsed.entries[3]["args"] == ""


# ---------------------------------------------------------------------------
# journal parser
# ---------------------------------------------------------------------------


def test_parse_journal_entries_parses_and_orders_fields() -> None:
    output = (
        '{"__REALTIME_TIMESTAMP":"1725770400000000",'
        '"_SYSTEMD_UNIT":"student-app.service","PRIORITY":"3",'
        '"MESSAGE":"Main process exited, status=1/FAILURE"}\n'
        '{"__REALTIME_TIMESTAMP":"1725770401000000","PRIORITY":"2",'
        '"SYSLOG_IDENTIFIER":"kernel","MESSAGE":"oops"}\n'
    )
    parsed = parse_journal_entries(output)
    assert parsed.entries[0] == {
        "timestamp": "2024-09-08T04:40:00Z",
        "unit": "student-app.service",
        "priority": 3,
        "message": "Main process exited, status=1/FAILURE",
    }
    assert parsed.entries[1]["unit"] == "kernel"
    assert parsed.entries[1]["timestamp"] == "2024-09-08T04:40:01Z"
    assert parsed.skipped_rows == 0
    assert parsed.hit_row_cap is False


def test_parse_journal_entries_handles_broken_lines_and_cap() -> None:
    lines = ["{broken json"]
    lines += [
        json.dumps(
            {
                "__REALTIME_TIMESTAMP": "1725770400000000",
                "PRIORITY": "4",
                "MESSAGE": f"entry {i}",
            }
        )
        for i in range(1, JOURNAL_MAX_ENTRIES + 5)
    ]
    parsed = parse_journal_entries("\n".join(lines))
    assert len(parsed.entries) == JOURNAL_MAX_ENTRIES
    assert parsed.skipped_rows == 1
    assert parsed.hit_row_cap is True


def test_parse_journal_entries_redacts_and_truncates_message() -> None:
    message_text = "password=hunter2 " + "x" * 400
    output = json.dumps(
        {
            "__REALTIME_TIMESTAMP": "1725770400000000",
            "PRIORITY": "3",
            "MESSAGE": message_text,
        }
    )
    parsed = parse_journal_entries(output)
    message = parsed.entries[0]["message"]
    assert len(message) <= 300
    assert "hunter2" not in message


def test_parse_journal_entries_tolerates_missing_fields() -> None:
    output = (
        '{"__REALTIME_TIMESTAMP":"not-a-number","PRIORITY":"x","MESSAGE":"m"}\n'
        '{"MESSAGE":"plain"}\n'
        "not json at all\n"
    )
    parsed = parse_journal_entries(output)
    assert parsed.entries[0]["timestamp"] is None
    assert parsed.entries[0]["priority"] is None
    assert parsed.entries[1]["timestamp"] is None
    assert parsed.entries[1]["priority"] is None
    assert parsed.skipped_rows == 1


def test_parse_journal_entries_prefers_unit_and_user_unit() -> None:
    # PID 1 寫的服務失敗訊息 _SYSTEMD_UNIT 是 init.scope，
    # 相關服務在 UNIT／USER_UNIT，優先順序應為 UNIT > USER_UNIT >
    # _SYSTEMD_UNIT > SYSLOG_IDENTIFIER > _COMM。
    output = "\n".join(
        [
            json.dumps(
                {
                    "_SYSTEMD_UNIT": "init.scope",
                    "UNIT": "nginx.service",
                    "SYSLOG_IDENTIFIER": "systemd",
                    "MESSAGE": "Failed to start A high performance web server.",
                }
            ),
            json.dumps(
                {
                    "_SYSTEMD_UNIT": "init.scope",
                    "USER_UNIT": "myapp.service",
                    "MESSAGE": "Main process exited, code=exited",
                }
            ),
            json.dumps(
                {
                    "UNIT": "",
                    "USER_UNIT": "",
                    "_SYSTEMD_UNIT": "cron.service",
                    "MESSAGE": "fallback to systemd unit",
                }
            ),
            json.dumps(
                {"SYSLOG_IDENTIFIER": "kernel", "MESSAGE": "kernel fallback"}
            ),
        ]
    )
    parsed = parse_journal_entries(output)
    assert [entry["unit"] for entry in parsed.entries] == [
        "nginx.service",
        "myapp.service",
        "cron.service",
        "kernel",
    ]


def test_parse_journal_entries_decodes_byte_array_message() -> None:
    # journalctl -o json 對含 ANSI 色碼的訊息輸出整數陣列，
    # 應還原成文字、去掉控制碼並照常遮蔽，而不是顯示成數字串。
    raw = b"\x1b[31mnginx: bind() failed\x1b[0m password=hunter2"
    output = json.dumps({"MESSAGE": list(raw)})
    parsed = parse_journal_entries(output)
    message = parsed.entries[0]["message"]
    assert "nginx: bind() failed" in message
    assert "\x1b" not in message
    assert "[27" not in message
    assert "hunter2" not in message
    assert "[REDACTED]" in message


def test_parse_journal_entries_decodes_non_utf8_bytes_with_replacement() -> None:
    parsed = parse_journal_entries(json.dumps({"MESSAGE": [255, 97]}))
    assert parsed.entries[0]["message"] == "\ufffda"


def test_parse_journal_entries_marks_null_message_as_too_long() -> None:
    output = "\n".join(
        [
            json.dumps({"MESSAGE": None}),
            json.dumps({"PRIORITY": "3"}),
        ]
    )
    parsed = parse_journal_entries(output)
    assert parsed.entries[0]["message"] == "訊息過長，未取得內容"
    assert parsed.entries[1]["message"] == ""


# ---------------------------------------------------------------------------
# redaction
# ---------------------------------------------------------------------------


def test_redact_sensitive_text_covers_cli_and_uri_and_env() -> None:
    text = (
        "python3 app.py --password=hunter2 --api-key=sk-123 --token abc "
        "http://admin:pw@db.internal:5432/x POSTGRES_PASSWORD=xyz"
    )
    redacted = redact_sensitive_text(text)
    assert "hunter2" not in redacted
    assert "sk-123" not in redacted
    assert "--token [REDACTED]" in redacted
    assert "admin:pw@" not in redacted
    assert "xyz" not in redacted
    assert "--password=[REDACTED]" in redacted
    assert "--api-key=[REDACTED]" in redacted
    assert "http://[REDACTED]@db.internal" in redacted


def test_redact_sensitive_text_redacts_private_key_blocks() -> None:
    text = (
        "-----BEGIN OPENSSH PRIVATE KEY-----\n"
        "b3BlbnNzaC1rZXktdjEAAAAA\n"
        "-----END OPENSSH PRIVATE KEY-----"
    )
    assert redact_sensitive_text(text) == "[REDACTED PRIVATE KEY]"


def test_redact_sensitive_text_covers_json_prefixed_and_quoted_secrets() -> None:
    cases = [
        ('{"password": "hunter2"}', "hunter2"),
        ("{'token': 'xyz789'}", "xyz789"),
        ('{"token":"abc123"}', "abc123"),
        ("SECRET_KEY=supersecretvalue", "supersecretvalue"),
        ("AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI", "wJalrXUtnFEMI"),
        ("DB_PASS=dbpass123", "dbpass123"),
        ('DB_PASSWORD="my pass word"', "my pass word"),
        ("DB_PASSWORD='my pass word'", "my pass word"),
        ('POSTGRES_PASSWORD="hunter2"', "hunter2"),
    ]
    for text, secret in cases:
        redacted = redact_sensitive_text(text)
        assert secret not in redacted, text
        assert "[REDACTED]" in redacted, text
    # 引號內的空白不能只遮第一個字
    redacted = redact_sensitive_text('DB_PASSWORD="my pass word"')
    assert "pass" not in redacted
    assert "word" not in redacted


def test_redact_sensitive_text_covers_uri_without_username_and_auth_header() -> None:
    redacted = redact_sensitive_text("redis://:pw123@10.0.0.5:6379/0")
    assert "pw123" not in redacted
    assert "redis://[REDACTED]@10.0.0.5:6379/0" in redacted

    redacted = redact_sensitive_text("Authorization: Bearer abc123token")
    assert "abc123token" not in redacted
    assert "[REDACTED]" in redacted

    redacted = redact_sensitive_text("Authorization: Basic dXNlcjpwYXNz")
    assert "dXNlcjpwYXNz" not in redacted

    redacted = redact_sensitive_text('{"authorization": "Bearer abc123"}')
    assert "abc123" not in redacted


def test_redact_sensitive_text_keeps_short_plain_word_after_basic_or_bearer() -> None:
    # systemd 目標名之類的一般英文單字不是憑證，整串短且只有字母時不遮。
    assert redact_sensitive_text("Reached target Basic System") == (
        "Reached target Basic System"
    )
    assert redact_sensitive_text("Bearer System") == "Bearer System"
    # systemd 訊息結尾的句點不影響判斷，整句應原樣保留。
    for text in [
        "systemd[1]: Reached target Basic System.",
        "Reached target basic.target - Basic System.",
        "Stopped target Basic System.",
    ]:
        assert redact_sensitive_text(text) == text

    # 關鍵字出現在標頭或設定值後面時，即使後面是短的字母也要遮蔽。
    for text in [
        "token=Bearer hunterpw",
        "X-Auth: Bearer hunterpw",
    ]:
        redacted = redact_sensitive_text(text)
        assert "hunterpw" not in redacted, text
        assert "[REDACTED]" in redacted, text

    # 含數字或符號、或整串達 16 字元以上的未加引號值仍要遮蔽。
    for text, secret in [
        ("Bearer abc123", "abc123"),
        ("Bearer abc-def", "abc-def"),
        ("Bearer abcdefghij", "abcdefghij"),  # 整串 17 字元
        ("Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ]:
        redacted = redact_sensitive_text(text)
        assert secret not in redacted, text
        assert "[REDACTED]" in redacted, text


def test_redact_sensitive_text_covers_unterminated_and_special_char_values() -> None:
    # 未閉合引號、值含 } 與引號時不可漏遮：先試完整引號字串，
    # 配不到時退回遮到行尾／遮到空白、逗號、分號為止。
    cases = [
        ('DB_PASSWORD="unterminated', "unterminated"),
        ("DB_PASSWORD='unterminated", "unterminated"),
        ("password=}abc", "}abc"),
        ("DB_PASSWORD=ab}cd", "}cd"),
        ("DB_PASSWORD=ab'cd", "'cd"),
        ('DB_PASSWORD=ab"cd', '"cd'),
        # 未閉合引號含空白時至少第一行要遮，不可跨行吃掉後面的內容
        ('POSTGRES_PASSWORD="multi\nline"', "multi"),
    ]
    for text, secret in cases:
        redacted = redact_sensitive_text(text)
        assert secret not in redacted, text
        assert "[REDACTED]" in redacted, text


def test_redact_sensitive_text_handles_escaped_quotes_in_quoted_values() -> None:
    # 引號字串裡的跳脫引號不算收尾，引號之後的內容一樣要遮。
    cases = [
        ('{"password": "a\\"bcd"}', "bcd"),
        ("{'password': 'a\\'bcd'}", "bcd"),
        ('--password="a\\"bcd"', "bcd"),
        ('--password "a\\"bcd"', "bcd"),
        ('Authorization: "a\\"bcd"', "bcd"),
        ('Bearer "a\\"bcd"', "bcd"),
    ]
    for text, secret in cases:
        redacted = redact_sensitive_text(text)
        assert secret not in redacted, text
        assert "[REDACTED]" in redacted, text


def test_redact_sensitive_text_handles_stringified_json() -> None:
    # 日誌裡字串化的 JSON：鍵名與值開頭的引號前有反斜線。
    redacted = redact_sensitive_text(r'{\"password\": \"hunter2\"}')
    assert "hunter2" not in redacted
    assert "[REDACTED]" in redacted


def test_redact_sensitive_text_covers_content_glued_after_closing_quote() -> None:
    # 引號配對成功後，緊接結尾引號的未加引號內容仍是同一個值的一部分
    # （shell 的 '\'' 跳脫、YAML 的 '' 跳脫、引號後直接接字元），
    # 不可只遮引號內的內容就停下。
    cases = [
        (r"DB_PASSWORD='abc'\''def'", "DB_PASSWORD='[REDACTED]'"),
        ("password: 'it''s'", "password: '[REDACTED]'"),
        ('DB_PASSWORD="ab"cd', 'DB_PASSWORD="[REDACTED]"'),
        ('PASSWORD="abc"$X"def"', 'PASSWORD="[REDACTED]"'),
        (r"--password='abc'\''def'", "--password='[REDACTED]'"),
        ('Authorization: "abc"def', 'Authorization: "[REDACTED]"'),
    ]
    for text, expected in cases:
        assert redact_sensitive_text(text) == expected, text
    # 結尾引號後是分隔符時不可吃掉分隔符與後面的參數
    assert redact_sensitive_text('{"password": "hunter2"}') == (
        '{"password": "[REDACTED]"}'
    )
    redacted = redact_sensitive_text('curl -H "Authorization: Bearer abc" -v')
    assert "abc" not in redacted
    assert redacted.endswith('" -v')


def test_redact_sensitive_text_redacts_whole_authorization_value() -> None:
    # Authorization／Proxy-Authorization 的值不限 scheme，
    # 整段遮到行尾或外層結尾引號。
    cases = [
        ("Authorization: Token abc123", "abc123"),
        ("Authorization: ApiKey abc123", "abc123"),
        ('Authorization: Digest username="a", response="zz"', "zz"),
        ("Proxy-Authorization: Token abc123", "abc123"),
    ]
    for text, secret in cases:
        redacted = redact_sensitive_text(text)
        assert secret not in redacted, text
        assert "[REDACTED]" in redacted, text
    redacted = redact_sensitive_text(
        'Authorization: Digest username="a", response="zz"'
    )
    assert "username" not in redacted
    # 外層引號與後面的參數保留
    redacted = redact_sensitive_text('curl -H "Authorization: Bearer abc" -v')
    assert "abc" not in redacted
    assert redacted.endswith('" -v')


def test_redaction_stays_linear_on_long_unterminated_and_authorization_input() -> None:
    import time

    payloads = [
        "Authorization: " + "a" * 100_000,
        '{"password": "' + "a" * 100_000,
        "a://" + ":" * 100_000,
    ]
    for payload in payloads:
        started = time.monotonic()
        redact_sensitive_text(payload)
        assert time.monotonic() - started < 2, payload[:20]


def test_redaction_stays_linear_on_long_glued_tail_after_closing_quote() -> None:
    import time

    payloads = [
        'DB_PASSWORD="' + "a" * 100_000 + '"' + "b" * 100_000,
        r"--password='abc'\''def'" * 5000,
    ]
    for payload in payloads:
        started = time.monotonic()
        redacted = redact_sensitive_text(payload)
        assert time.monotonic() - started < 2, payload[:20]
        assert "def" not in redacted
        assert "b" * 10 not in redacted


def test_redact_sensitive_text_redacts_unterminated_private_key_block() -> None:
    text = (
        "before -----BEGIN PRIVATE KEY-----\n"
        "b3BlbnNzaC1rZXktdjEAAAAA\n"
        "still-secret-material"
    )
    redacted = redact_sensitive_text(text)
    assert redacted == "before [REDACTED PRIVATE KEY]"
    assert "still-secret-material" not in redacted


def test_redact_private_key_blocks_stays_linear_on_repeated_begin_markers() -> None:
    import time

    payload = "-----BEGIN PRIVATE KEY-----" * 4096
    started = time.monotonic()
    redacted = redact_sensitive_text(payload)
    assert time.monotonic() - started < 2
    assert redacted == "[REDACTED PRIVATE KEY]"


def test_parse_journal_entries_stays_fast_with_uri_colon_flood() -> None:
    import time

    lines = [
        json.dumps(
            {
                "__REALTIME_TIMESTAMP": "1725770400000000",
                "PRIORITY": "3",
                "MESSAGE": "a://" + ":" * 4000,
            }
        )
        for _ in range(100)
    ]
    started = time.monotonic()
    parsed = parse_journal_entries("\n".join(lines))
    assert time.monotonic() - started < 1
    assert len(parsed.entries) == 100


# ---------------------------------------------------------------------------
# section status 組合
# ---------------------------------------------------------------------------


def test_combine_group_status_rules() -> None:
    assert combine_group_status(["ok", "ok"]) == "ok"
    assert combine_group_status(["ok", "error"]) == "partial"
    assert combine_group_status(["ok", "partial"]) == "partial"
    assert combine_group_status(["unavailable", "unavailable"]) == "unavailable"
    assert combine_group_status(["error", "error"]) == "error"


def test_combine_collection_status_rules() -> None:
    assert combine_collection_status(["ok", "ok", "ok", "ok"]) == "ok"
    assert combine_collection_status(["ok", "unavailable", "error", "ok"]) == "partial"
    assert combine_collection_status(["error", "error", "error", "error"]) == "error"


def test_probe_outcome_maps_systemd_unavailable() -> None:
    results = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=1,
                stderr="System has not been booted with systemd as init system",
            ),
            "failed_services": ProbeResult(
                name="failed_services",
                exit_code=1,
                stderr="System has not been booted with systemd as init system",
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout="  1 root systemd 0.0 0.1 100 /sbin/init\n",
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout="  1 root systemd 0.0 0.1 100 /sbin/init\n",
            ),
            "recent_logs": ProbeResult(
                name="recent_logs",
                exit_code=1,
                stderr="No journal files were found.",
            ),
        }
    )
    assert results["services"]["collection_status"] == "unavailable"
    assert results["services"]["error_code"] == "systemdUnavailable"
    assert results["processes"]["collection_status"] == "ok"
    assert results["recent_logs"]["collection_status"] == "unavailable"


def test_missing_systemctl_and_journalctl_are_systemd_unavailable() -> None:
    # Alpine／OpenRC 等沒有 systemctl／journalctl 的系統：shell 回
    # exit 127 與 not found，systemd／journal probe 應判 unavailable，
    # 而 ps probe 的 127 不得誤判為 systemd 不可用。
    results = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=127,
                stderr="sh: systemctl: not found",
            ),
            "failed_services": ProbeResult(
                name="failed_services",
                exit_code=1,
                stderr="bash: systemctl: command not found",
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=127,
                stderr="sh: ps: not found",
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=127,
                stderr="sh: ps: not found",
            ),
            "recent_logs": ProbeResult(
                name="recent_logs",
                exit_code=127,
                stderr="sh: journalctl: not found",
            ),
        }
    )
    assert results["services"]["collection_status"] == "unavailable"
    assert results["services"]["error_code"] == "systemdUnavailable"
    assert results["recent_logs"]["collection_status"] == "unavailable"
    assert results["recent_logs"]["error_code"] == "systemdUnavailable"
    assert results["processes"]["collection_status"] == "error"
    assert results["processes"]["error_code"] == "commandFailed"


def test_recent_logs_keeps_entries_when_journal_reports_bad_message() -> None:
    # journalctl 非 0 結束但已印出日誌，stdout 內容含 not found
    # 不代表 systemd 不可用，應保留已取得的日誌並標 partial。
    results = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=0,
                stdout="a.service loaded active running A\n",
            ),
            "failed_services": ProbeResult(
                name="failed_services", exit_code=0, stdout=""
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "recent_logs": ProbeResult(
                name="recent_logs",
                exit_code=1,
                stderr="Failed to iterate through journal: Bad message",
                stdout=json.dumps(
                    {
                        "__REALTIME_TIMESTAMP": "1725770400000000",
                        "PRIORITY": "3",
                        "MESSAGE": "config file not found",
                    }
                ),
            ),
        }
    )
    logs = results["recent_logs"]
    assert logs["collection_status"] == "partial"
    assert len(logs["entries"]) == 1
    assert logs["entries"][0]["message"] == "config file not found"


def test_missing_sudo_is_command_failed_not_systemd_unavailable() -> None:
    # 非 root 會加 sudo -n 前綴，機器沒裝 sudo 時找不到的是 sudo，
    # 不是 systemctl/journalctl，應維持 error／commandFailed。
    results = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=127,
                stderr="bash: sudo: command not found",
            ),
            "failed_services": ProbeResult(
                name="failed_services",
                exit_code=127,
                stderr="bash: sudo: command not found",
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "recent_logs": ProbeResult(
                name="recent_logs", exit_code=0, stdout=""
            ),
        }
    )
    assert results["services"]["collection_status"] == "error"
    assert results["services"]["error_code"] == ERROR_CODE_COMMAND_FAILED
    assert results["services"]["error_code"] != "systemdUnavailable"


def test_missing_systemctl_behind_sudo_is_systemd_unavailable() -> None:
    # sudo 存在但 systemctl 找不到（exit 1 而非 127），仍是
    # systemd 不可用。
    results = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=1,
                stderr="sudo: systemctl: command not found",
            ),
            "failed_services": ProbeResult(
                name="failed_services",
                exit_code=1,
                stderr="sudo: systemctl: command not found",
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "recent_logs": ProbeResult(
                name="recent_logs", exit_code=0, stdout=""
            ),
        }
    )
    assert results["services"]["collection_status"] == "unavailable"
    assert results["services"]["error_code"] == "systemdUnavailable"


def test_exit_127_with_empty_stderr_is_systemd_unavailable() -> None:
    # exit 127 而 stderr 為空時仍視為 systemd／journal 不可用。
    results = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units", exit_code=0,
                stdout="a.service loaded active running A\n",
            ),
            "failed_services": ProbeResult(
                name="failed_services", exit_code=0, stdout=""
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "recent_logs": ProbeResult(
                name="recent_logs", exit_code=127, stderr="", stdout=""
            ),
        }
    )
    assert results["recent_logs"]["collection_status"] == "unavailable"
    assert results["recent_logs"]["error_code"] == "systemdUnavailable"


def _process_rows(count: int) -> str:
    return "\n".join(
        f"  {pid} root proc{pid} 1.0 1.0 100 /usr/bin/proc{pid}"
        for pid in range(1, count + 1)
    )


def test_processes_section_stays_ok_above_top_limit() -> None:
    # 程序超過前 10 名上限是設計（limit_per_list 說明），輸出未被
    # 截斷時不得標 partial、也不得附筆數上限警告。
    warnings: list[str] = []
    sections = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=0,
                stdout="a.service loaded active running A\n",
            ),
            "failed_services": ProbeResult(
                name="failed_services", exit_code=0, stdout=""
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout=_process_rows(20),
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout=_process_rows(20),
            ),
            "recent_logs": ProbeResult(
                name="recent_logs", exit_code=0, stdout=""
            ),
        },
        warnings=warnings,
    )
    assert len(sections["processes"]["top_cpu"]) == TOP_PROCESSES_LIMIT
    assert len(sections["processes"]["top_memory"]) == TOP_PROCESSES_LIMIT
    assert sections["processes"]["collection_status"] == "ok"
    assert warnings == []


def test_processes_section_is_partial_only_when_output_truncated() -> None:
    warnings: list[str] = []
    sections = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=0,
                stdout="a.service loaded active running A\n",
            ),
            "failed_services": ProbeResult(
                name="failed_services", exit_code=0, stdout=""
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout=_process_rows(20),
                truncated=True,
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout=_process_rows(20),
            ),
            "recent_logs": ProbeResult(
                name="recent_logs", exit_code=0, stdout=""
            ),
        },
        warnings=warnings,
    )
    assert sections["processes"]["collection_status"] == "partial"
    assert any("超過大小上限" in warning for warning in warnings)
    assert not any("筆數上限" in warning for warning in warnings)


# ---------------------------------------------------------------------------
# 固定 JSON 契約
# ---------------------------------------------------------------------------


def test_empty_guest_section_keeps_fixed_shape() -> None:
    for section, status in (
        ("services", "error"),
        ("processes", "unavailable"),
        ("recent_logs", "error"),
    ):
        empty = empty_guest_section(section, status)
        assert empty["collection_status"] == status
    assert empty_guest_section("services", "error")["total"] == 0
    assert empty_guest_section("services", "error")["failed_services"] == []
    assert empty_guest_section("processes", "error")["limit_per_list"] == TOP_PROCESSES_LIMIT
    logs = empty_guest_section("recent_logs", "error")
    assert logs["window_minutes"] == JOURNAL_WINDOW_MINUTES
    assert logs["minimum_priority"] == JOURNAL_MINIMUM_PRIORITY
    assert logs["limit"] == JOURNAL_MAX_ENTRIES
    assert logs["may_be_truncated"] is False
    assert logs["entries"] == []


def test_build_guest_diagnostics_result_fixed_top_level_fields() -> None:
    result = build_guest_diagnostics_result(
        vmid=105,
        collected_at=datetime(2026, 9, 8, 14, 0, 0),
        collection_duration_ms=1380,
        resource=build_resource_section(
            {"summary": {"status": "running"}}, status="ok"
        ),
        sections={
            "services": empty_guest_section("services", "ok") | {"total": 83},
            "processes": empty_guest_section("processes", "ok"),
            "recent_logs": empty_guest_section("recent_logs", "partial"),
        },
        warnings=[
            "a",
            "a",
            "b",
            "",
        ],
    )
    assert list(result) == [
        "vmid",
        "collected_at",
        "collection_duration_ms",
        "collection_status",
        "resource",
        "services",
        "processes",
        "recent_logs",
        "warnings",
    ]
    assert result["collected_at"] == "2026-09-08T14:00:00Z"
    assert result["collection_status"] == "partial"
    assert result["warnings"] == ["a", "b"]
    assert result["services"]["total"] == 83


def test_resource_detail_says_stopped() -> None:
    assert resource_detail_says_stopped({"summary": {"status": "stopped"}})
    assert not resource_detail_says_stopped({"summary": {"status": "running"}})
    assert not resource_detail_says_stopped(None)
    assert not resource_detail_says_stopped({"summary": None})


def test_resource_detail_says_paused() -> None:
    # 暫停時 summary.status 仍是 running，判斷要看 status.qmp_status。
    assert resource_detail_says_paused(
        {"summary": {"status": "running"}, "status": {"qmp_status": "paused"}}
    )
    assert not resource_detail_says_paused(
        {"summary": {"status": "running"}, "status": {"qmp_status": "running"}}
    )
    assert not resource_detail_says_paused({"summary": {"status": "running"}})
    assert not resource_detail_says_paused(None)
    assert not resource_detail_says_paused({"status": None})


# ---------------------------------------------------------------------------
# 單一 probe 失敗不得清空其他成功 sections
# ---------------------------------------------------------------------------


def test_probe_failure_preserves_other_sections() -> None:
    sections = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=0,
                stdout=(
                    "a.service loaded active running A\n"
                    "b.service loaded failed failed B\n"
                ),
            ),
            "failed_services": ProbeResult(
                name="failed_services", error_code=ERROR_CODE_COMMAND_FAILED
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "recent_logs": ProbeResult(
                name="recent_logs",
                exit_code=1,
                stderr="No journal files were found.",
            ),
        }
    )
    assert sections["services"]["collection_status"] == "partial"
    assert sections["services"]["total"] == 2
    assert sections["services"]["by_active_state"]["failed"] == 1
    assert sections["services"]["failed_services"] == []
    assert sections["processes"]["collection_status"] == "ok"
    assert len(sections["processes"]["top_cpu"]) == 1
    assert sections["recent_logs"]["collection_status"] == "unavailable"


def test_probe_failure_produces_data_gap_warnings() -> None:
    warnings: list[str] = []
    parse_guest_probe_results(
        {
            probe.name: ProbeResult(name=probe.name, error_code=ERROR_CODE_RESOLVE_FAILED)
            for probe in GUEST_DIAGNOSTIC_PROBES
        },
        warnings=warnings,
    )
    assert warnings
    assert any("收集失敗" in warning for warning in warnings)


def test_journal_limit_sets_may_be_truncated() -> None:
    lines = [
        json.dumps(
            {
                "__REALTIME_TIMESTAMP": "1725770400000000",
                "PRIORITY": "3",
                "MESSAGE": f"e{i}",
            }
        )
        for i in range(JOURNAL_MAX_ENTRIES)
    ]
    sections = parse_guest_probe_results(
        {
            "service_units": ProbeResult(
                name="service_units",
                exit_code=0,
                stdout="a.service loaded active running A\n",
            ),
            "failed_services": ProbeResult(
                name="failed_services", exit_code=0, stdout=""
            ),
            "processes_top_cpu": ProbeResult(
                name="processes_top_cpu",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "processes_top_memory": ProbeResult(
                name="processes_top_memory",
                exit_code=0,
                stdout="  1 root init 0.0 0.1 100 /sbin/init\n",
            ),
            "recent_logs": ProbeResult(
                name="recent_logs", exit_code=0, stdout="\n".join(lines)
            ),
        }
    )
    logs = sections["recent_logs"]
    assert logs["returned_entries"] == JOURNAL_MAX_ENTRIES
    assert logs["may_be_truncated"] is True


# ---------------------------------------------------------------------------
# Tool 註冊與 dispatch
# ---------------------------------------------------------------------------


def test_guest_diagnostic_tool_is_registered_with_vmid_only() -> None:
    tools = {
        tool["function"]["name"]: tool["function"] for tool in chat_module._TOOLS
    }
    assert "get_guest_diagnostic_summary" in tools
    function = tools["get_guest_diagnostic_summary"]
    assert function["parameters"]["required"] == ["vmid"]
    assert set(function["parameters"]["properties"]) == {"vmid"}
    assert "get_guest_diagnostic_summary" in chat_module._ALLOWED_TOOL_NAMES


def test_guest_probe_commands_are_server_owned_and_bounded() -> None:
    for probe in GUEST_DIAGNOSTIC_PROBES:
        assert probe.max_output_bytes > 0
        assert probe.exec_timeout > 0
    journal_probe = next(
        probe for probe in GUEST_DIAGNOSTIC_PROBES if probe.name == "recent_logs"
    )
    assert "--since" in journal_probe.command
    assert f"-n {JOURNAL_MAX_ENTRIES}" in journal_probe.command
    assert "-p warning" in journal_probe.command
    ps_probe = next(
        probe for probe in GUEST_DIAGNOSTIC_PROBES if probe.name == "processes_top_cpu"
    )
    assert "etimes=" in ps_probe.command


class _FakeContext:
    def __init__(self, detail: dict[str, Any] | Exception) -> None:
        self._detail = detail
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def execute(
        self,
        name: str,
        args: dict[str, Any],
        *,
        allowed_vmids: set[int] | None = None,
    ) -> dict[str, Any]:
        self.calls.append((name, dict(args)))
        if isinstance(self._detail, Exception):
            raise self._detail
        return self._detail


def _assert_fixed_sections(result: dict[str, Any]) -> None:
    assert set(result) == {
        "vmid",
        "collected_at",
        "collection_duration_ms",
        "collection_status",
        "resource",
        "services",
        "processes",
        "recent_logs",
        "warnings",
    }


@pytest.mark.asyncio
async def test_guest_tool_rejects_invalid_vmid_before_any_io(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _FakeContext({"summary": {"status": "running"}})
    monkeypatch.setattr(
        ssh_exec_module,
        "run_guest_probe_batch",
        lambda *args, **kwargs: pytest.fail("must not run SSH for invalid vmid"),
    )
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": "not-a-number"},
        context=context,
        allowed_vmids=None,
    )
    _assert_fixed_sections(result)
    assert result["collection_status"] == "error"
    assert result["vmid"] is None
    assert context.calls == []


@pytest.mark.asyncio
async def test_guest_tool_rejects_out_of_scope_vmid_before_pve_and_ssh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _FakeContext({"summary": {"status": "running"}})
    monkeypatch.setattr(
        ssh_exec_module,
        "run_guest_probe_batch",
        lambda *args, **kwargs: pytest.fail("must not run SSH out of scope"),
    )
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 999},
        context=context,
        allowed_vmids={105},
    )
    _assert_fixed_sections(result)
    assert result["collection_status"] == "error"
    assert result["resource"]["error_code"] == "scopeRestricted"
    assert context.calls == []


@pytest.mark.asyncio
async def test_guest_tool_skips_ssh_for_stopped_vm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _FakeContext(
        {
            "summary": {"status": "stopped"},
            "status": {"status": "stopped"},
            "config": None,
            "network_interfaces": [],
        }
    )
    monkeypatch.setattr(
        ssh_exec_module,
        "run_guest_probe_batch",
        lambda *args, **kwargs: pytest.fail("must not SSH into a stopped VM"),
    )
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=context,
        allowed_vmids={105},
    )
    _assert_fixed_sections(result)
    assert result["resource"]["collection_status"] == "ok"
    assert result["services"]["collection_status"] == "unavailable"
    assert result["processes"]["collection_status"] == "unavailable"
    assert result["recent_logs"]["collection_status"] == "unavailable"
    assert result["collection_status"] == "partial"
    assert context.calls == [("get_resource_detail", {"vmid": 105})]


@pytest.mark.asyncio
async def test_guest_tool_skips_ssh_for_paused_vm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 暫停中的 VM summary 仍是 running，但 Guest 不會回應 SSH；
    # 不可去連逾時再把結論寫成網路或 SSH 有問題。
    context = _FakeContext(
        {
            "summary": {"status": "running", "vmid": 105},
            "status": {"status": "running", "qmp_status": "paused"},
            "config": None,
            "network_interfaces": [],
        }
    )
    monkeypatch.setattr(
        ssh_exec_module,
        "run_guest_probe_batch",
        lambda *args, **kwargs: pytest.fail("must not SSH into a paused VM"),
    )
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=context,
        allowed_vmids={105},
    )
    _assert_fixed_sections(result)
    assert result["resource"]["collection_status"] == "ok"
    assert result["services"]["collection_status"] == "unavailable"
    assert result["processes"]["collection_status"] == "unavailable"
    assert result["recent_logs"]["collection_status"] == "unavailable"
    assert any("paused" in warning for warning in result["warnings"])
    assert context.calls == [("get_resource_detail", {"vmid": 105})]


@pytest.mark.asyncio
async def test_guest_tool_keeps_running_vm_sections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _FakeContext({"summary": {"status": "running"}})

    async def _fake_batch(
        vmid: int,
        probes: tuple[GuestProbe, ...],
        *,
        session: Any = None,
        allowed_vmids: set[int] | None = None,
        requester_id: Any = None,
    ) -> dict[str, ProbeResult]:
        assert vmid == 105
        assert allowed_vmids == {105}
        assert requester_id is None
        return {
            probe.name: ProbeResult(
                name=probe.name,
                exit_code=0,
                stdout="a.service loaded active running A\n"
                if probe.name == "service_units"
                else "  1 root init 0.0 0.1 100 /sbin/init\n"
                if probe.name.startswith("processes")
                else "",
            )
            for probe in probes
        }

    monkeypatch.setattr(ssh_exec_module, "run_guest_probe_batch", _fake_batch)
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=context,
        allowed_vmids={105},
    )
    _assert_fixed_sections(result)
    assert result["collection_status"] == "ok"
    assert result["resource"]["collection_status"] == "ok"
    assert result["services"]["total"] == 1
    assert result["processes"]["top_cpu"][0]["comm"] == "init"
    assert result["recent_logs"]["collection_status"] == "ok"
    assert result["recent_logs"]["entries"] == []


@pytest.mark.asyncio
async def test_guest_tool_forwards_requester_id_to_probe_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 診斷會登入別人的機器，執行層要拿到發起人才能寫稽核。
    import uuid

    context = _FakeContext({"summary": {"status": "running"}})
    seen: dict[str, Any] = {}

    async def _fake_batch(
        vmid: int,
        probes: tuple[GuestProbe, ...],
        *,
        session: Any = None,
        allowed_vmids: set[int] | None = None,
        requester_id: Any = None,
    ) -> dict[str, ProbeResult]:
        seen["requester_id"] = requester_id
        return {
            probe.name: ProbeResult(name=probe.name, exit_code=0)
            for probe in probes
        }

    monkeypatch.setattr(ssh_exec_module, "run_guest_probe_batch", _fake_batch)
    requester_id = uuid.uuid4()
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=context,
        allowed_vmids={105},
        requester_id=requester_id,
    )
    assert result["vmid"] == 105
    assert seen["requester_id"] == requester_id


@pytest.mark.asyncio
async def test_guest_tool_collects_guest_when_pve_detail_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _FakeContext(RuntimeError("proxmox unreachable"))

    async def _fake_batch(
        vmid: int,
        probes: tuple[GuestProbe, ...],
        *,
        session: Any = None,
        allowed_vmids: set[int] | None = None,
        requester_id: Any = None,
    ) -> dict[str, ProbeResult]:
        del requester_id
        return {
            probe.name: ProbeResult(
                name=probe.name,
                exit_code=0,
                stdout="a.service loaded active running A\n"
                if probe.name == "service_units"
                else "  1 root init 0.0 0.1 100 /sbin/init\n"
                if probe.name.startswith("processes")
                else "",
            )
            for probe in probes
        }

    monkeypatch.setattr(ssh_exec_module, "run_guest_probe_batch", _fake_batch)
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=context,
        allowed_vmids={105},
    )
    assert result["resource"]["collection_status"] == "error"
    assert result["services"]["collection_status"] == "ok"
    assert result["processes"]["collection_status"] == "ok"
    assert result["collection_status"] == "partial"
    assert any("PVE" in warning for warning in result["warnings"])


async def _ok_probe_batch(
    vmid: int,
    probes: tuple[GuestProbe, ...],
    *,
    session: Any = None,
    allowed_vmids: set[int] | None = None,
    requester_id: Any = None,
) -> dict[str, ProbeResult]:
    del vmid, session, allowed_vmids, requester_id
    return {
        probe.name: ProbeResult(
            name=probe.name,
            exit_code=0,
            stdout="a.service loaded active running A\n"
            if probe.name == "service_units"
            else "  1 root init 0.0 0.1 100 /sbin/init\n"
            if probe.name.startswith("processes")
            else "",
        )
        for probe in probes
    }


@pytest.mark.asyncio
async def test_guest_tool_marks_resource_partial_when_detail_field_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 摘要讀得到、但 status 欄位這次載入失敗：欄位是 None，
    # resource 不得標 ok，否則收集失敗會被當成成功。
    class _PartialFieldContext:
        def __init__(self) -> None:
            self.errors: list[str] = []

        def execute(
            self,
            name: str,
            args: dict[str, Any],
            *,
            allowed_vmids: set[int] | None = None,
        ) -> dict[str, Any]:
            del name, args, allowed_vmids
            self.errors.append("qemu 105 status：timeout")
            return {
                "summary": {"status": "running", "vmid": 105},
                "status": None,
                "config": None,
                "network_interfaces": [],
            }

    monkeypatch.setattr(
        ssh_exec_module, "run_guest_probe_batch", _ok_probe_batch
    )
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=_PartialFieldContext(),
        allowed_vmids={105},
    )
    assert result["resource"]["collection_status"] == "partial"
    assert result["resource"]["error_code"] == "pveDetailPartial"
    assert result["collection_status"] == "partial"
    assert any("PVE" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_guest_tool_marks_cached_detail_error_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 先前呼叫已把同一 vmid 的 status 讀取失敗快取為 None，
    # 這次 execute 不新增錯誤也不能標 ok：既存的相關錯誤要算進來。
    class _CachedDetailErrorContext:
        def __init__(self) -> None:
            self.errors: list[str] = ["qemu 105 status：timeout"]

        def execute(
            self,
            name: str,
            args: dict[str, Any],
            *,
            allowed_vmids: set[int] | None = None,
        ) -> dict[str, Any]:
            del name, args, allowed_vmids
            return {
                "summary": {"status": "running", "vmid": 105},
                "status": None,
                "config": None,
                "network_interfaces": [],
            }

    monkeypatch.setattr(
        ssh_exec_module, "run_guest_probe_batch", _ok_probe_batch
    )
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=_CachedDetailErrorContext(),
        allowed_vmids={105},
    )
    assert result["resource"]["collection_status"] == "partial"
    assert result["resource"]["error_code"] == "pveDetailPartial"
    assert result["resource"]["data"]["status"] is None
    assert result["resource"]["data"]["config"] is None
    assert any("PVE" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_guest_tool_ignores_preexisting_unrelated_error_for_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 呼叫前就存在的錯誤不應讓這次完整的詳情變 partial；
    # 只看這次 execute 是否新增錯誤。
    class _PreexistingErrorContext:
        def __init__(self) -> None:
            self.errors: list[str] = ["lxc 201 interfaces：boom"]

        def execute(
            self,
            name: str,
            args: dict[str, Any],
            *,
            allowed_vmids: set[int] | None = None,
        ) -> dict[str, Any]:
            del name, args, allowed_vmids
            return {"summary": {"status": "running", "vmid": 105}}

    monkeypatch.setattr(
        ssh_exec_module, "run_guest_probe_batch", _ok_probe_batch
    )
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=_PreexistingErrorContext(),
        allowed_vmids={105},
    )
    assert result["resource"]["collection_status"] == "ok"


@pytest.mark.asyncio
async def test_guest_tool_marks_connection_failure_not_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _FakeContext({"summary": {"status": "running"}})

    async def _fake_batch(
        vmid: int,
        probes: tuple[GuestProbe, ...],
        *,
        session: Any = None,
        allowed_vmids: set[int] | None = None,
        requester_id: Any = None,
    ) -> dict[str, ProbeResult]:
        del requester_id
        return {
            probe.name: ProbeResult(
                name=probe.name, error_code=ERROR_CODE_RESOLVE_FAILED
            )
            for probe in probes
        }

    monkeypatch.setattr(ssh_exec_module, "run_guest_probe_batch", _fake_batch)
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=context,
        allowed_vmids={105},
    )
    assert result["collection_status"] == "partial"
    assert result["services"]["collection_status"] == "error"
    assert result["services"]["error_code"] == "resolveFailed"
    assert result["resource"]["collection_status"] == "ok"


def test_guest_probe_batch_rejects_out_of_scope_vmid() -> None:
    with pytest.raises(ValueError):
        # Scope guard 在任何 PVE/SSH I/O 之前即拒絕。
        asyncio.run(
            ssh_exec_module.run_guest_probe_batch(
                999,
                GUEST_DIAGNOSTIC_PROBES,
                allowed_vmids={105},
            )
        )


@pytest.mark.asyncio
async def test_guest_tool_parses_probe_results_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 解析（含遮蔽）不可在 event loop 上跑：替身記錄執行緒，
    # 與測試所在執行緒比較。
    import threading

    from app.ai.pve_log import guest_diagnostics as guest_diagnostics_module

    context = _FakeContext({"summary": {"status": "running"}})
    monkeypatch.setattr(ssh_exec_module, "run_guest_probe_batch", _ok_probe_batch)
    original_parse = guest_diagnostics_module.parse_guest_probe_results
    seen_idents: list[int] = []

    def _recording_parse(*args: Any, **kwargs: Any) -> Any:
        seen_idents.append(threading.get_ident())
        return original_parse(*args, **kwargs)

    monkeypatch.setattr(
        guest_diagnostics_module, "parse_guest_probe_results", _recording_parse
    )
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 105},
        context=context,
        allowed_vmids={105},
    )
    assert result["services"]["total"] == 1
    assert seen_idents
    assert all(ident != threading.get_ident() for ident in seen_idents)


@pytest.mark.asyncio
async def test_do_exec_redacts_output_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # SSH 輸出遮蔽不可在 event loop 上跑：替身記錄執行緒，
    # 與測試所在執行緒比較。
    import threading

    from app.ai.pve_log.schemas import SSHExecRequest

    seen_idents: list[int] = []

    def _recording_redact(value: str) -> tuple[str, bool]:
        seen_idents.append(threading.get_ident())
        return value, False

    async def _fake_credentials(
        vmid: int, *, session: Any = None
    ) -> tuple[str, str]:
        del vmid, session
        return "10.0.0.1", "key"

    async def _noop_audit(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        ssh_exec_module, "_resolve_vm_credentials", _fake_credentials
    )
    monkeypatch.setattr(ssh_exec_module, "_log_ssh_audit_async", _noop_audit)
    monkeypatch.setattr(
        ssh_exec_module,
        "_ssh_exec_sync",
        lambda *args: (0, "stdout password=hunter2", "stderr token=xyz"),
    )
    monkeypatch.setattr(ssh_exec_module, "_redact_and_truncate", _recording_redact)

    result = await ssh_exec_module._do_exec(
        SSHExecRequest(vmid=105, command="cat /etc/hostname", ssh_user="alice"),
        allowed_vmids={105},
    )
    assert result.stdout == "stdout password=hunter2"
    assert result.stderr == "stderr token=xyz"
    assert len(seen_idents) == 2
    assert all(ident != threading.get_ident() for ident in seen_idents)


# ---------------------------------------------------------------------------
# 跨連線同號 VMID：get_resource_detail 可指定節點，Guest 診斷不可拼資料
# ---------------------------------------------------------------------------


class _ChatApi:
    """Minimal proxmoxer stand-in for the two-connection detail tests."""

    def __init__(self, handlers: dict[str, Any], path: tuple[str, ...] = ()) -> None:
        self._handlers = handlers
        self._path = path

    def __getattr__(self, name: str) -> _ChatApi:
        if name.startswith("_"):
            raise AttributeError(name)
        return _ChatApi(self._handlers, self._path + (name,))

    def __call__(self, *args: Any) -> _ChatApi:
        return _ChatApi(self._handlers, self._path + tuple(str(a) for a in args))

    def get(self, **kwargs: Any) -> Any:
        handler = self._handlers["/".join(self._path)]
        return handler(**kwargs) if callable(handler) else handler


def _duplicate_connection_api(node: str, status: str, cores: int) -> _ChatApi:
    return _ChatApi(
        {
            "cluster/resources": [
                {
                    "vmid": 100,
                    "name": f"vm-{node}",
                    "type": "qemu",
                    "node": node,
                    "status": status,
                }
            ],
            f"nodes/{node}/qemu/100/status/current": {"status": status, "cpus": 2},
            f"nodes/{node}/qemu/100/config": {
                "name": f"vm-{node}",
                "cores": cores,
                "sockets": 1,
            },
        }
    )


def _duplicate_vmid_context(monkeypatch: pytest.MonkeyPatch) -> collector.PveToolContext:
    clients = {
        1: _duplicate_connection_api("pve-a", "stopped", 2),
        2: _duplicate_connection_api("pve-b", "running", 4),
    }
    monkeypatch.setattr(collector, "list_enabled_connection_ids", lambda: [1, 2])
    monkeypatch.setattr(collector, "get_proxmox_api", lambda cid: clients[cid])
    return collector.PveToolContext()


def test_get_resource_detail_schema_has_optional_node() -> None:
    tool = next(
        item
        for item in chat_module._TOOLS
        if item["function"]["name"] == "get_resource_detail"
    )
    parameters = tool["function"]["parameters"]
    assert parameters["required"] == ["vmid"]
    assert parameters["properties"]["node"]["type"] == "string"
    assert parameters["additionalProperties"] is False
    guide = chat_module._SYSTEM_PROMPT.partition(
        '<tool name="get_resource_detail">'
    )[2].partition('<tool name="ssh_exec">')[0]
    assert '<param name="node">' in guide


def test_execute_tool_sync_with_node_selects_matching_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _duplicate_vmid_context(monkeypatch)
    result = chat_module._execute_tool_sync(
        context, "get_resource_detail", {"vmid": 100, "node": "pve-b"}
    )
    assert "error" not in result
    assert result["summary"]["node"] == "pve-b"
    assert result["status"]["status"] == "running"
    assert result["config"]["name"] == "vm-pve-b"
    assert result["config"]["cpu_cores"] == 4


@pytest.mark.asyncio
async def test_guest_tool_reports_ambiguous_vmid_without_mixing_machines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = _duplicate_vmid_context(monkeypatch)
    monkeypatch.setattr(
        ssh_exec_module,
        "run_guest_probe_batch",
        lambda *args, **kwargs: pytest.fail(
            "must not SSH when the vmid matches machines on multiple nodes"
        ),
    )
    result = await chat_module._execute_guest_diagnostics_tool(
        {"vmid": 100}, context=context
    )
    _assert_fixed_sections(result)
    assert result["resource"]["collection_status"] == "error"
    assert result["resource"]["error_code"] == "vmidAmbiguous"
    assert result["resource"]["data"] is None
    assert [item["node"] for item in result["resource"]["candidates"]] == [
        "pve-a",
        "pve-b",
    ]
    assert any(
        "100" in warning and "pve-a" in warning and "pve-b" in warning
        for warning in result["warnings"]
    )
    # 不可把其中一台的 stopped 報成診斷結論，也不可混用兩台的 Guest 資料。
    assert not any("stopped" in warning for warning in result["warnings"])
    for section in ("services", "processes", "recent_logs"):
        assert result[section]["collection_status"] == "unavailable"
        assert result[section]["error_code"] == "vmidAmbiguous"
