"""Rust ``skylab_native.diagnostics`` 與 Python 參考版的差異測試。

遮蔽與三個 parser 的每個情境都把相同輸入餵給兩版，輸出必須完全一致；
遮蔽輸出絕不可洩漏測試用的假密碼、假金鑰或假 token。Rust 版的
``parse_journal_entries`` 需由呼叫端傳入 ``message_too_long``（i18n 留在
Python 側），差異測試以參考版同一支 ``t()`` 的結果傳入，兩版才可直接比對；
不傳時 Rust 以 ``None`` 標記 null 的 MESSAGE，由 Python facade 換成翻譯。
"""

import json
import random
import sys
import unicodedata

import pytest
import skylab_native.diagnostics

from app.core.i18n import t
from tests.native import reference_diagnostics

_MESSAGE_TOO_LONG = t("pveLog.guestDiagMessageTooLong")


def _rust_journal(output: str, *, limit: int = reference_diagnostics.JOURNAL_MAX_ENTRIES):
    return skylab_native.diagnostics.parse_journal_entries(
        output, limit=limit, message_too_long=_MESSAGE_TOO_LONG
    )


def _service_dict(stats) -> dict:
    return {
        "total": stats.total,
        "by_active_state": stats.by_active_state,
        "by_sub_state": stats.by_sub_state,
        "skipped_rows": stats.skipped_rows,
        "hit_row_cap": stats.hit_row_cap,
    }


def _process_dict(parsed) -> dict:
    return {
        "entries": parsed.entries,
        "skipped_rows": parsed.skipped_rows,
        "hit_row_cap": parsed.hit_row_cap,
    }


def _journal_dict(parsed) -> dict:
    return {
        "entries": parsed.entries,
        "skipped_rows": parsed.skipped_rows,
        "hit_row_cap": parsed.hit_row_cap,
    }


# ---------------------------------------------------------------------------
# redact_sensitive_text
# ---------------------------------------------------------------------------

_REDACT_CASES = [
    "",
    "plain text without secrets",
    "python3 app.py --password=hunter2 --api-key=sk-123 --token abc "
    "http://admin:pw@db.internal:5432/x POSTGRES_PASSWORD=xyz",
    'curl -H "Authorization: Bearer abcdefghijklmnop" https://example.test/',
    "postgres://admin:hunter2@db.internal:5432/app",
    'DB_PASSWORD="s3cret-value" API_KEY=abcdef0123456789',
    "--password=hunter2 --token abcdefghijklmnop",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIfake\n-----END RSA PRIVATE KEY-----",
    "systemd[1]: Started nginx.service. Basic System ok",
    "redis://:pw123@10.0.0.5:6379/0",
    "Authorization: Bearer abc123token",
    "Authorization: Basic dXNlcjpwYXNz",
    'Authorization: Token abc123',
    'Authorization: Digest username="a", response="zz"',
    "Proxy-Authorization: Token abc123",
    'curl -H "Authorization: Bearer abc" -v',
    '{"password": "hunter2"}',
    "{'token': 'xyz789'}",
    '{"token":"abc123"}',
    "SECRET_KEY=supersecretvalue",
    "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI",
    "DB_PASS=dbpass123",
    'DB_PASSWORD="my pass word"',
    "DB_PASSWORD='my pass word'",
    'POSTGRES_PASSWORD="hunter2"',
    "Reached target Basic System",
    "Bearer System",
    "systemd[1]: Reached target Basic System.",
    "Reached target basic.target - Basic System.",
    "Stopped target Basic System.",
    "token=Bearer hunterpw",
    "X-Auth: Bearer hunterpw",
    "Bearer abc123",
    "Bearer abc-def",
    "Bearer abcdefghij",
    "Basic dXNlcjpwYXNz",
    'DB_PASSWORD="unterminated',
    "DB_PASSWORD='unterminated",
    "password=}abc",
    "DB_PASSWORD=ab}cd",
    "DB_PASSWORD=ab'cd",
    'DB_PASSWORD=ab"cd',
    'POSTGRES_PASSWORD="multi\nline"',
    '{"password": "a\\"bcd"}',
    "{'password': 'a\\'bcd'}",
    '--password="a\\"bcd"',
    '--password "a\\"bcd"',
    'Authorization: "a\\"bcd"',
    'Bearer "a\\"bcd"',
    r'{\"password\": \"hunter2\"}',
    r"DB_PASSWORD='abc'\''def'",
    "password: 'it''s'",
    'DB_PASSWORD="ab"cd',
    'PASSWORD="abc"$X"def"',
    r"--password='abc'\''def'",
    'Authorization: "abc"def',
    'curl -H "Authorization: Bearer abc" -v',
    "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\n-----END OPENSSH PRIVATE KEY-----",
    "before -----BEGIN PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjEAAAAA\nstill-secret-material",
    "https://example.test/path?password=hunter2",
    "postgres://db.internal:5432/app",
    "postgres://admin@db.internal:5432/app",
    "user:pass@example.test",
    "--db-password: hunter2",
    "--db-password hunter2 extra",
    "api_key = 'sk-9999'",
    'private_key="-----not-a-key-----"',
    "token: abc123, next=1",
    "PASSWORD=abc;TOKEN=def",
    "Bearer",
    "Bearer ",
    "Authorization:",
    "Authorization: ",
    "--password=",
    "password=",
    "password",
    "---password=hunter2",
    "--PASSWORD=Hunter2",
    "Db_PaSsWoRd=Hunter2",
    "my_secret_key: value123",
    "access_key_id=AKIAIOSFODNN7EXAMPLE",
    "http://user:p@ss@host/",
    "postgres://user:pass:word@host/db",
    "redis://host:6379/0",
    "a://b:c@d",
    "https://host:443/",
    'DB_PASSWORD=""',
    "DB_PASSWORD=''",
    'DB_PASSWORD=" "',
    "Bearer 'quoted-token'",
    'Bearer "quoted-token"',
    "Basic System.",
    "basic system",
    "Bearer abcdefghijklmnopq",
    "Bearer abcdefghijklmno",
    "Bearer abcdefghijklmnop",
    "x Bearer hunterpw",
    "x=Bearer hunterpw",
    "x: Bearer hunterpw",
    'x"Bearer hunterpw',
    "-----BEGIN PRIVATE KEY-----",
    "-----BEGIN FOO BAR PRIVATE KEY-----body-----END FOO BAR PRIVATE KEY-----tail",
    "-----BEGIN PRIVATE KEY-----body-----END WRONG KEY-----tail",
    "prefix -----BEGIN PRIVATE KEY-----body",
    "unicode 密碼=hunter2 與 password=秘密值",
    "café --token hunter2",
    "DB_PASSWORD=ab\xa0cd",
    "--token\t hunter2",
    "password\thunter2",
    "Authorization:\tBearer hunter2",
]


@pytest.mark.parametrize("sample", _REDACT_CASES)
def test_redact_sensitive_text_matches_python_reference(sample: str) -> None:
    expected = reference_diagnostics.redact_sensitive_text(sample)
    actual = skylab_native.diagnostics.redact_sensitive_text(sample)
    assert actual == expected
    # 遮蔽後不得殘留各情境裡的假秘密：參考版遮掉的，Rust 版也要遮掉
    # （有些輸入參考版本來就不遮，例如沒有分隔符的 password<TAB>值）。
    for secret in ("hunter2", "sk-123", "xyz", "s3cret-value", "supersecretvalue"):
        if secret in sample and secret not in expected:
            assert secret not in actual


# Python 的 ``(?i)`` 把這四個字母當成 i、i、s、k：關鍵字與旗標名稱裡夾了它們，
# 後面的值仍要遮蔽。
_FOLDED_LETTERS = {"\u0130": "i", "\u0131": "i", "\u017f": "s", "\u212a": "k"}


@pytest.mark.parametrize("letter", _FOLDED_LETTERS, ids=lambda c: f"U+{ord(c):04X}")
def test_redact_folds_the_same_letters_as_python(letter: str) -> None:
    plain = _FOLDED_LETTERS[letter]
    samples = [
        f"DB_{letter}PASSWORD=hunter2",
        f"PASSWORD{letter}=hunter2",
        f"--{letter}-token=hunter2",
        f"--{letter}-token hunter2",
        f"{letter}a://user:hunter2@host",
        f"a{letter}://user:hunter2@host",
    ]
    for keyword in (
        "password=hunter2",
        "passwd=hunter2",
        "private_key=hunter2",
        "access-key=hunter2",
        "api_key=hunter2",
        "apikey=hunter2",
        "secret=hunter2",
        "token=hunter2",
        "pass=hunter2",
        "Authorization: hunter2",
        "Basic hunter2",
    ):
        name, rest = keyword[:-7], keyword[-7:]
        samples += [
            name[:index] + letter + name[index + 1 :] + rest
            for index, char in enumerate(name)
            if char == plain
        ]
    for sample in samples:
        actual = skylab_native.diagnostics.redact_sensitive_text(sample)
        assert actual == reference_diagnostics.redact_sensitive_text(sample)
        assert "hunter2" not in actual, ascii(sample)


def test_redact_bearer_word_boundary_matches_python() -> None:
    # 組合符號、圈圈字母等不算 Python 的 \w，緊接在後面的 Bearer 仍是新的單字。
    # 字母與數字只取樣：兩邊的 Unicode 版本不同時，新收錄的字 Rust 會多遮。
    marks = [
        char
        for char in map(chr, range(sys.maxunicode + 1))
        if unicodedata.category(char) in {"Mn", "Mc", "Me", "So", "Pc"}
    ]
    sample = "\n".join(f"{char}Bearer hunter2" for char in [*marks, *"a5_é密²Ⅷ "])
    expected = reference_diagnostics.redact_sensitive_text(sample).split("\n")
    actual = skylab_native.diagnostics.redact_sensitive_text(sample).split("\n")
    assert [ascii(a) for a, e in zip(actual, expected, strict=True) if a != e] == []


def test_redact_sensitive_text_returns_str() -> None:
    assert type(skylab_native.diagnostics.redact_sensitive_text("x")) is str


def test_redact_stays_linear_on_long_inputs() -> None:
    import time

    payloads = [
        "Authorization: " + "a" * 100_000,
        '{"password": "' + "a" * 100_000,
        "a://" + ":" * 100_000,
        'DB_PASSWORD="' + "a" * 100_000 + '"' + "b" * 100_000,
        r"--password='abc'\''def'" * 5000,
        "-----BEGIN PRIVATE KEY-----" * 4096,
        "x" * 200_000,
        "--" + "a" * 100_000 + "=hunter2",
    ]
    for payload in payloads:
        started = time.thread_time()
        actual = skylab_native.diagnostics.redact_sensitive_text(payload)
        assert time.thread_time() - started < 2, payload[:20]
        assert actual == reference_diagnostics.redact_sensitive_text(payload)
    # "--aaa...=hunter2" 前綴超過 CLI 64 字元上限、鍵名又沒有敏感
    # 核心字詞，參考版不遮蔽，Rust 版必須同樣不遮（已由上面的
    # 逐一比對覆蓋），不可為了「看起來更安全」自行加遮。


def test_redact_random_combinations_match_reference() -> None:
    rng = random.Random(20270101)
    keys = [
        "password",
        "PASSWORD",
        "db_password",
        "API_KEY",
        "api-key",
        "token",
        "secret",
        "pwd",
        "pass",
        "private_key",
        "access_key",
        "my_token_value",
        "FOO",
        "username",
    ]
    values = [
        "hunter2",
        "abc123",
        '"quoted value"',
        "'single quoted'",
        '"unterminated',
        "abc-def_123",
        "a\\" + '"bcd"',
        "System",
        "x" * 20,
        "abc,",
    ]
    separators = ["=", ":", " ", " = ", ": ", "\t"]
    for _ in range(200):
        parts = []
        for _ in range(rng.randrange(1, 5)):
            kind = rng.randrange(5)
            if kind == 0:
                parts.append(
                    f"--{rng.choice(keys)}{rng.choice(['=', ':', ' '])}{rng.choice(values)}"
                )
            elif kind == 1:
                parts.append(f"{rng.choice(keys)}{rng.choice(separators)}{rng.choice(values)}")
            elif kind == 2:
                parts.append(
                    f"{rng.choice(['http', 'postgres', 'redis'])}://user:{rng.choice(values).strip(chr(39)+chr(34))}@host:5432/db"
                )
            elif kind == 3:
                parts.append(f"Bearer {rng.choice(values)}")
            else:
                parts.append(rng.choice(["Authorization: Bearer abc123", "plain word", "Basic System"]))
        sample = " ".join(parts)
        assert (
            skylab_native.diagnostics.redact_sensitive_text(sample)
            == reference_diagnostics.redact_sensitive_text(sample)
        ), sample


# ---------------------------------------------------------------------------
# parse_service_units
# ---------------------------------------------------------------------------


def test_parse_service_units_matches_reference() -> None:
    output = (
        "sshd.service              loaded active   running  OpenSSH server\n"
        "cron.service              loaded active   running  Regular background program\n"
        "nginx.service             loaded failed   failed   A high performance web server\n"
        "student-app.service       loaded active   exited   Student Application\n"
        "dropbear.service          loaded inactive dead     BSD_DROPBEAR daemon\n"
    )
    assert skylab_native.diagnostics.parse_service_units(output) == _service_dict(
        reference_diagnostics.parse_service_units(output)
    )


def test_parse_service_units_ignores_non_service_and_broken_rows() -> None:
    output = (
        'Please login as the user "student" rather than the user "root".\n'
        "cups.socket loaded active listening Printer socket\n"
        "broken\n"
        "sshd.service loaded active running OpenSSH server\n"
        "\n"
        "   \n"
    )
    assert skylab_native.diagnostics.parse_service_units(output) == _service_dict(
        reference_diagnostics.parse_service_units(output)
    )


def test_parse_service_units_cap_with_explicit_max_rows() -> None:
    output = "\n".join(
        [
            "",
            "a.service loaded active running A",
            "broken",
            "b.service loaded active running B",
            "c.service loaded failed failed C",
        ]
    )
    # 參考版以模組全域 MAX_PROBE_ROWS 決定上限；Rust 版以 max_rows 參數決定。
    original = reference_diagnostics.MAX_PROBE_ROWS
    try:
        reference_diagnostics.MAX_PROBE_ROWS = 2
        expected = _service_dict(reference_diagnostics.parse_service_units(output))
    finally:
        reference_diagnostics.MAX_PROBE_ROWS = original
    actual = skylab_native.diagnostics.parse_service_units(output, max_rows=2)
    assert actual == expected
    assert actual["hit_row_cap"] is True
    assert actual["total"] == 2


def test_parse_service_units_default_cap() -> None:
    output = "\n".join(
        f"s{i}.service loaded active running Service {i}" for i in range(2005)
    )
    actual = skylab_native.diagnostics.parse_service_units(output)
    assert actual == _service_dict(reference_diagnostics.parse_service_units(output))
    assert actual["hit_row_cap"] is True


# ---------------------------------------------------------------------------
# parse_process_list
# ---------------------------------------------------------------------------


def test_parse_process_list_matches_reference() -> None:
    output = (
        "  1234 www-data python3 82.5 12.3 3600 python3 main.py --password=secret123\n"
        "  1200 root kworker 0.0 0.1 7200 [kworker/0:1]\n"
        "  1199 root nginx 1.5 30.8 86400 nginx: worker process --api-key=sk-abc\n"
    )
    assert skylab_native.diagnostics.parse_process_list(output, limit=10) == _process_dict(
        reference_diagnostics.parse_process_list(output, limit=10)
    )


def test_parse_process_list_comm_with_spaces_and_no_args() -> None:
    output = (
        "  10 user Isolated Web Co 5.0 30.0 100 firefox --password=hunter2\n"
        "  11 root npm run start 5 3 10 npm run start\n"
        "  12 root tmux: server 0.1 0.2 30 tmux\n"
        "  13 root init 0.0 0.1 100\n"
    )
    assert skylab_native.diagnostics.parse_process_list(output, limit=10) == _process_dict(
        reference_diagnostics.parse_process_list(output, limit=10)
    )


def test_parse_process_list_limits_and_counts_broken_rows() -> None:
    lines = [f"  {i} u{i} proc 1.0 1.0 100 /usr/bin/proc{i}" for i in range(1, 15)]
    lines.insert(5, "broken-row")
    output = "\n".join(lines)
    assert skylab_native.diagnostics.parse_process_list(output, limit=10) == _process_dict(
        reference_diagnostics.parse_process_list(output, limit=10)
    )


def test_parse_process_list_numeric_forms() -> None:
    output = "\n".join(
        [
            "1 root a .5 .25 10 cmd",
            "2 root b 5. 3. 20 cmd",
            "3 root c 5 3 30",
            "4 root d 0.0 0.0 0",
            "5 root e 1e3 1 10 cmd",
            "6 root f 1.2.3 1 10 cmd",
            "7 root g 10 20 30 extra args here",
            "bad line",
        ]
    )
    assert skylab_native.diagnostics.parse_process_list(output, limit=10) == _process_dict(
        reference_diagnostics.parse_process_list(output, limit=10)
    )


def test_parse_process_list_zero_limit() -> None:
    output = "1 root init 0.1 0.2 30 /sbin/init\n"
    assert skylab_native.diagnostics.parse_process_list(output, limit=0) == _process_dict(
        reference_diagnostics.parse_process_list(output, limit=0)
    )


def test_parse_process_list_truncates_long_args() -> None:
    output = "1 root init 0.1 0.2 30 " + "x" * 500 + " --password=hunter2\n"
    actual = skylab_native.diagnostics.parse_process_list(output, limit=10)
    assert actual == _process_dict(reference_diagnostics.parse_process_list(output, limit=10))
    assert len(actual["entries"][0]["args"]) <= 200
    assert "hunter2" not in actual["entries"][0]["args"]


# ---------------------------------------------------------------------------
# parse_journal_entries
# ---------------------------------------------------------------------------


def test_parse_journal_entries_matches_reference() -> None:
    output = (
        '{"__REALTIME_TIMESTAMP":"1725770400000000",'
        '"_SYSTEMD_UNIT":"student-app.service","PRIORITY":"3",'
        '"MESSAGE":"Main process exited, status=1/FAILURE"}\n'
        '{"__REALTIME_TIMESTAMP":"1725770401000000","PRIORITY":"2",'
        '"SYSLOG_IDENTIFIER":"kernel","MESSAGE":"oops"}\n'
    )
    assert _rust_journal(output) == _journal_dict(reference_diagnostics.parse_journal_entries(output))


def test_parse_journal_entries_broken_lines_and_cap() -> None:
    lines = ["{broken json"]
    lines += [
        json.dumps(
            {
                "__REALTIME_TIMESTAMP": "1725770400000000",
                "PRIORITY": "4",
                "MESSAGE": f"entry {i}",
            }
        )
        for i in range(1, reference_diagnostics.JOURNAL_MAX_ENTRIES + 5)
    ]
    output = "\n".join(lines)
    assert _rust_journal(output) == _journal_dict(
        reference_diagnostics.parse_journal_entries(output)
    )


def test_parse_journal_entries_redacts_and_truncates() -> None:
    output = json.dumps(
        {
            "__REALTIME_TIMESTAMP": "1725770400000000",
            "PRIORITY": "3",
            "MESSAGE": "password=hunter2 " + "x" * 400,
        }
    )
    actual = _rust_journal(output)
    assert actual == _journal_dict(reference_diagnostics.parse_journal_entries(output))
    assert "hunter2" not in actual["entries"][0]["message"]
    assert len(actual["entries"][0]["message"]) <= 300


def test_parse_journal_entries_missing_and_invalid_fields() -> None:
    output = (
        '{"__REALTIME_TIMESTAMP":"not-a-number","PRIORITY":"x","MESSAGE":"m"}\n'
        '{"MESSAGE":"plain"}\n'
        "not json at all\n"
        '[1, 2]\n'
        '"just a string"\n'
    )
    assert _rust_journal(output) == _journal_dict(
        reference_diagnostics.parse_journal_entries(output)
    )


def test_parse_journal_entries_unit_priority_order() -> None:
    output = "\n".join(
        [
            json.dumps(
                {
                    "_SYSTEMD_UNIT": "init.scope",
                    "UNIT": "nginx.service",
                    "SYSLOG_IDENTIFIER": "systemd",
                    "MESSAGE": "Failed to start",
                }
            ),
            json.dumps(
                {"_SYSTEMD_UNIT": "init.scope", "USER_UNIT": "myapp.service", "MESSAGE": "m"}
            ),
            json.dumps(
                {
                    "UNIT": "",
                    "USER_UNIT": "",
                    "_SYSTEMD_UNIT": "cron.service",
                    "MESSAGE": "fallback",
                }
            ),
            json.dumps({"SYSLOG_IDENTIFIER": "kernel", "MESSAGE": "kernel fallback"}),
            json.dumps({"_COMM": "sshd", "MESSAGE": "comm fallback"}),
        ]
    )
    assert _rust_journal(output) == _journal_dict(
        reference_diagnostics.parse_journal_entries(output)
    )


def test_parse_journal_entries_byte_array_and_null_message() -> None:
    assert _rust_journal(json.dumps({"MESSAGE": [255, 97]})) == _journal_dict(
        reference_diagnostics.parse_journal_entries(json.dumps({"MESSAGE": [255, 97]}))
    )
    assert _rust_journal(json.dumps({"MESSAGE": [256, 97]})) == _journal_dict(
        reference_diagnostics.parse_journal_entries(json.dumps({"MESSAGE": [256, 97]}))
    )
    assert _rust_journal(json.dumps({"MESSAGE": [1.5, 97]})) == _journal_dict(
        reference_diagnostics.parse_journal_entries(json.dumps({"MESSAGE": [1.5, 97]}))
    )
    output = "\n".join([json.dumps({"MESSAGE": None}), json.dumps({"PRIORITY": "3"})])
    assert _rust_journal(output) == _journal_dict(
        reference_diagnostics.parse_journal_entries(output)
    )


def test_parse_journal_entries_without_message_too_long_returns_none_sentinel() -> None:
    actual = skylab_native.diagnostics.parse_journal_entries(json.dumps({"MESSAGE": None}))
    assert actual["entries"][0]["message"] is None
    assert actual["entries"][0]["timestamp"] is None


def test_parse_journal_entries_strips_ansi_and_controls() -> None:
    output = json.dumps(
        {
            "MESSAGE": "\x1b[31mred\x1b[0m\x07 bell\x1b]8;;http://x\x07link\x1b\\done\x00\x1f\x7f",
            "PRIORITY": "4",
        }
    )
    assert _rust_journal(output) == _journal_dict(
        reference_diagnostics.parse_journal_entries(output)
    )


def test_parse_journal_entries_non_string_message_and_numeric_fields() -> None:
    output = "\n".join(
        [
            json.dumps({"MESSAGE": 123, "PRIORITY": 3, "__REALTIME_TIMESTAMP": 1725770400000000}),
            json.dumps({"MESSAGE": True, "PRIORITY": " 5 "}),
            json.dumps({"MESSAGE": "ok", "PRIORITY": 3.0}),
        ]
    )
    assert _rust_journal(output) == _journal_dict(
        reference_diagnostics.parse_journal_entries(output)
    )


def test_parse_journal_entries_explicit_limit() -> None:
    output = "\n".join(json.dumps({"MESSAGE": f"e{i}"}) for i in range(5))
    assert _rust_journal(output, limit=2) == _journal_dict(
        reference_diagnostics.parse_journal_entries(output, limit=2)
    )
