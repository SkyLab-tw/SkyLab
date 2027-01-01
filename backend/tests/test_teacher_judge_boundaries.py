from __future__ import annotations

import pytest
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict

from app.ai.teacher_judge import deterministic_compiler as dc
from app.ai.teacher_judge.rubric_normalization import normalize_items_for_export
from app.ai.teacher_judge.schemas import TeacherJudgeRubricItem


def test_teacher_judge_normalizes_ai_returned_items() -> None:
    items = normalize_items_for_export(
        [
            {
                "name": "Port 80",
                "desc": "檢查 Web 服務",
                "is_checked": "yes",
                "detectable": "AUTO",
                "detection": "TCP Port 80 探測",
                "suggestion": "請學生確認防火牆設定",
            },
            {"title": "程式碼品質", "detectable": "unknown"},
        ]
    )

    assert items == [
        TeacherJudgeRubricItem(
            id="item-1",
            title="Port 80",
            checked=True,
            detectable="auto",
            detection_method="TCP Port 80 探測",
            fallback="請學生確認防火牆設定",
        ),
        TeacherJudgeRubricItem(
            id="item-2",
            title="程式碼品質",
            checked=False,
            detectable="manual",
            detection_method=None,
            fallback=None,
        ),
    ]


def test_teacher_judge_export_strips_control_characters() -> None:
    """終端輸出的 ANSI 色碼或 PDF 換頁符不可讓整份 Excel 匯出失敗。"""
    from io import BytesIO

    from openpyxl import load_workbook

    from app.ai.teacher_judge.export import export_to_excel

    content = export_to_excel(
        [
            TeacherJudgeRubricItem(
                id="item-1",
                title="log\x1b[31m red",
                detection_method="=cmd|' /C calc'!A0\x0c",
            )
        ],
        summary="page\x0cbreak",
    )

    sheet = load_workbook(BytesIO(content)).active
    assert sheet.cell(row=2, column=2).value == "log[31m red"
    assert sheet.cell(row=2, column=6).value == "'=cmd|' /C calc'!A0"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            "postgresql://localhost:5432,10.0.0.5/db",
            ["localhost", "10.0.0.5"],
        ),
        (
            "postgresql://localhost:5432,localhost:5433/db",
            ["localhost", "localhost"],
        ),
        ("host = 10.0.0.5", ["10.0.0.5"]),
        ("hostaddr = '10.0.0.5'", ["10.0.0.5"]),
        (r"host=/var/run/postgresql\ socket", ["/var/run/postgresql socket"]),
        ("postgresql://localhost/db?application_name=user@example.com", ["localhost"]),
        ("postgresql://%2Fvar%2Frun%2Fpostgresql/db", ["/var/run/postgresql"]),
        ("postgresql://localhost/db?user=user@example.com", ["localhost"]),
        ("postgresql://user@%2Fvar%2Frun%2Fpostgresql/db", ["/var/run/postgresql"]),
        ("postgresql://localhost/db?user=user%3Aname", ["localhost"]),
    ],
)
def test_parse_libpq_hostspec_returns_every_host(
    value: str, expected: list[str]
) -> None:
    assert dc._parse_libpq_hostspec(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "postgresql://localhost?application_name=x@10.0.0.5",
        "postgresql://localhost/db?application_name=bar#&host=10.0.0.5",
        "postgresql://localhost/db?application_name=bar#&service=remote",
        "postgresql://localhost/db?application_name=bar%23&host=10.0.0.5",
        "postgresql://10.0.0.5%2Fdb@localhost",
    ],
)
def test_parse_libpq_hostspec_rejects_ambiguous_uri(value: str) -> None:
    with pytest.raises(ValueError):
        dc._parse_libpq_hostspec(value)


@pytest.mark.parametrize(
    "argv",
    [
        ["psql", "postgresql://localhost:5432,10.0.0.5/db"],
        ["psql", "postgresql://localhost?application_name=x@10.0.0.5"],
        ["psql", "postgresql://localhost/db?application_name=bar#&host=10.0.0.5"],
        ["psql", "postgresql://localhost/db?application_name=bar#&service=remote"],
        ["psql", "-wh", "10.0.0.5"],
        ["psql", "-qh", "10.0.0.5"],
        ["psql", "-wh10.0.0.5"],
        ["psql", "-qh10.0.0.5"],
        ["psql", "-zh", "10.0.0.5"],
        ["psql", "-wd", "-h", "10.0.0.5"],
        ["redis-cli", "-u", "redis://localhost?application_name=x@10.0.0.5", "ping"],
        ["redis-cli", "-u", "redis://localhost#@10.0.0.5/db", "ping"],
        ["psql", "postgresql://%2Fvar%2Frun%2Fpostgresql%2C10.0.0.5/db"],
        ["psql", "postgresql://%2Fvar%2Frun%2Fpostgresql%4010.0.0.5/db"],
        ["psql", "host = 10.0.0.5"],
        ["psql", "hostaddr = 10.0.0.5"],
        ["psql", "host = '10.0.0.5'"],
        ["psql", "HOST = 10.0.0.5"],
        ["psql", "service=remote"],
        ["psql", "postgresql:///db?service=remote"],
        ["mysql", "--defaults-file=/tmp/my.cnf", "--version"],
        ["mysql", "--defaults-extra-file=/tmp/my.cnf", "--version"],
        # 長選項縮寫（getopt_long 前綴）等同完整寫法，不可繞過主機檢查
        ["pg_isready", "--hos=10.0.0.5", "-p", "5432"],
        ["psql", "--hos=10.0.0.5", "-l"],
        ["psql", "--hos", "10.0.0.5", "-l"],
        ["mysql", "--hos=10.0.0.5"],
        ["mysql", "--defaults-fil=/tmp/my.cnf", "--version"],
        ["psql", "--comm=select 1"],
        ["psql", "--unknown-option", "-l"],
        ["redis-cli", "--hos=10.0.0.5", "ping"],
    ],
)
def test_db_host_policy_rejects_remote_and_indirect_host_sources(
    argv: list[str],
) -> None:
    assert dc._command_argv_issue(argv) is not None


@pytest.mark.parametrize(
    "argv",
    [
        ["psql", "postgresql://localhost:5432,localhost:5433/db"],
        ["psql", "host = localhost"],
        ["psql", "hostaddr = localhost"],
        ["psql", "host = 'localhost'"],
        ["psql", "host=localhost password=O'Reilly"],
        ["psql", "postgresql://localhost/db?application_name=user@example.com"],
        ["psql", "postgresql://%2Fvar%2Frun%2Fpostgresql/db"],
        ["psql", "postgresql://localhost/db?user=user@example.com"],
        ["psql", "postgresql://user@%2Fvar%2Frun%2Fpostgresql/db"],
        ["psql", "postgresql://localhost/db?user=user%3Aname"],
        ["redis-cli", "-u", "redis://localhost:6379", "ping"],
        ["redis-cli", "-u", "redis://localhost/db", "ping"],
        ["pg_isready", "-qt", "1"],
        ["psql", "-wh", "localhost"],
        ["psql", "-qhlocalhost"],
    ],
)
def test_db_host_policy_allows_explicit_local_hosts(argv: list[str]) -> None:
    assert dc._command_argv_issue(argv) is None


_REFERENCE_INDIRECT_HOST_KEYS = {
    "service",
    "servicefile",
    "defaults-file",
    "defaults-extra-file",
    "defaults-group-suffix",
    "login-path",
}


def _reference_libpq_allows(value: str) -> bool:
    """Evaluate a URI with libpq's parser, without making a connection."""

    try:
        params = conninfo_to_dict(value)
    except ProgrammingError:
        return False
    if any(key in _REFERENCE_INDIRECT_HOST_KEYS for key in params):
        return False
    hosts = [
        host
        for key in ("host", "hostaddr")
        for host in params.get(key, "").split(",")
        if host
    ]
    return all(
        host.startswith("/")
        or host.strip("[]").lower() in {"localhost", "127.0.0.1", "::1"}
        for host in hosts
    )


@pytest.mark.parametrize("delimiter", ["", "@", "%40", "#", "%23"])
@pytest.mark.parametrize(
    "parameter",
    ["host=10.0.0.5", "service=remote", "application_name=user@example.com"],
)
def test_libpq_uri_delimiter_matrix_matches_libpq(
    delimiter: str, parameter: str
) -> None:
    value = f"postgresql://localhost/db?application_name=bar{delimiter}&{parameter}"
    expected = _reference_libpq_allows(value)
    assert (dc._command_argv_issue(["psql", value]) is None) == expected


@pytest.mark.parametrize("prefix", ["-w", "-q", "-wq"])
@pytest.mark.parametrize("host", ["10.0.0.5", "localhost"])
def test_db_short_cluster_matrix(prefix: str, host: str) -> None:
    issue = dc._command_argv_issue(["psql", f"{prefix}h", host])
    assert (issue is None) == (host == "localhost")


@pytest.mark.parametrize("prefix", ["-w", "-q", "-wq"])
@pytest.mark.parametrize("host", ["10.0.0.5", "localhost"])
def test_db_short_cluster_attached_matrix(prefix: str, host: str) -> None:
    issue = dc._command_argv_issue(["psql", f"{prefix}h{host}"])
    assert (issue is None) == (host == "localhost")


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("redis://localhost:6379", True),
        ("redis://127.0.0.1:6379", True),
        ("redis://localhost/db", True),
        ("redis://localhost/db?host=localhost", True),
        ("redis://localhost/db?application_name=user%40example.com", True),
        ("redis://10.0.0.5:6379", False),
        ("redis://localhost?application_name=x@10.0.0.5", False),
        ("redis://localhost#@10.0.0.5/db", False),
        ("redis://localhost/db?application_name=user@example.com", False),
        ("redis://localhost/db?host=10.0.0.5", False),
    ],
)
def test_redis_uri_host_matrix(uri: str, expected: bool) -> None:
    issue = dc._command_argv_issue(["redis-cli", "-u", uri, "ping"])
    assert (issue is None) == expected
