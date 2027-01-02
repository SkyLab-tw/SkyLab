"""Rust ``skylab_native.diagnostics`` 與 Python 參考版的差異測試。

每個情境都把相同輸入餵給兩版，輸出必須完全一致；輸出絕不可洩漏測試用的
假密碼、假金鑰或假 token。
"""

import random
import sys
import unicodedata

import pytest
import skylab_native.diagnostics

from tests.native import reference_diagnostics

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


def test_redact_replaces_lone_surrogates_instead_of_failing() -> None:
    """journalctl 的 JSON 跳脫可以還原出孤立代理字元，遮蔽不可因此丟例外。"""
    redacted = skylab_native.diagnostics.redact_sensitive_text(
        "before \ud800 after password=hunter2"
    )
    assert redacted.startswith("before \ufffd")
    assert redacted.endswith(" after password=[REDACTED]")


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
