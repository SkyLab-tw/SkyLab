from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2] / "scripts" / "init-litellm-db.sh"
)

FAKE_DOCKER = r'''#!/usr/bin/env python3
"""Fake `docker` for init-litellm-db.sh tests.

Answers the read-only queries the script makes from canned FAKE_* state,
records any ALTER ROLE write in FAKE_DOCKER_LOG, and otherwise succeeds.
"""
import os
import sys


def log(message):
    path = os.environ.get("FAKE_DOCKER_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(message + "\n")


def env_args(argv):
    values = {}
    for index, token in enumerate(argv[:-1]):
        if token == "-e" and "=" in argv[index + 1]:
            key, value = argv[index + 1].split("=", 1)
            values[key] = value
    return values


def main():
    script = sys.argv[-1] if len(sys.argv) > 1 else ""
    values = env_args(sys.argv)
    if "$POSTGRES_USER" in script and "$POSTGRES_DB" in script and "psql" not in script:
        print(os.environ.get("FAKE_CAMPUS_USER", "postgres"))
        print(os.environ.get("FAKE_CAMPUS_DB", "app"))
    elif "rolsuper" in script:
        print(
            "|".join(
                [
                    os.environ.get("FAKE_ROLE_EXISTS", "false"),
                    os.environ.get("FAKE_ROLE_SUPERUSER", "false"),
                    os.environ.get("FAKE_ROLE_OWNS_OTHER", "false"),
                ]
            )
        )
    elif "pg_get_userbyid(datdba)" in script:
        # Target database does not exist yet.
        return 0
    elif "ALTER ROLE" in script:
        log("ALTER ROLE")
    elif "current_database()" in script:
        print(
            f"{values.get('LITELLM_TARGET_DB', '')}:{values.get('LITELLM_TARGET_ROLE', '')}"
        )
    elif "has_schema_privilege" in script:
        print("false")
    else:
        log("UNKNOWN " + script[:60])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def _run(tmp_path, **overrides):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER, encoding="utf-8")
    fake.chmod(0o755)
    env_file = tmp_path / ".env"
    env_file.write_text("POSTGRES_USER=postgres\nPOSTGRES_DB=app\n", encoding="utf-8")
    log_file = tmp_path / "docker.log"
    settings = {
        "role": "litellm",
        "database": "litellm",
        "campus_user": "postgres",
        "campus_db": "app",
        "role_exists": "false",
        "role_superuser": "false",
        "role_owns_other": "false",
        "verify_only": False,
        "omit_role": False,
        "omit_database": False,
    }
    settings.update(overrides)
    env = {
        **os.environ,
        "PATH": os.pathsep.join([str(bin_dir), os.environ.get("PATH", "")]),
        "LITELLM_DB_PASSWORD": "litellm-secret",
        "FAKE_CAMPUS_USER": settings["campus_user"],
        "FAKE_CAMPUS_DB": settings["campus_db"],
        "FAKE_ROLE_EXISTS": settings["role_exists"],
        "FAKE_ROLE_SUPERUSER": settings["role_superuser"],
        "FAKE_ROLE_OWNS_OTHER": settings["role_owns_other"],
        "FAKE_DOCKER_LOG": str(log_file),
    }
    if settings["omit_role"]:
        env["LITELLM_DB_USER"] = settings["role"]
    if settings["omit_database"]:
        env["LITELLM_DB_NAME"] = settings["database"]
    command = ["bash", str(SCRIPT), "--env-file", str(env_file)]
    if not settings["omit_role"]:
        command += ["--role", settings["role"]]
    if not settings["omit_database"]:
        command += ["--database", settings["database"]]
    if settings["verify_only"]:
        command.append("--verify-only")
    result = subprocess.run(
        command, env=env, capture_output=True, text=True, timeout=15, check=False
    )
    log_text = log_file.read_text(encoding="utf-8") if log_file.exists() else ""
    return result, log_text


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_refuses_campus_admin_role_before_changing_its_password(tmp_path):
    result, log_text = _run(tmp_path, role="postgres")

    assert result.returncode != 0
    assert "Campus PostgreSQL administrator" in result.stderr
    assert "ALTER ROLE" not in log_text


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_refuses_campus_database_before_any_write(tmp_path):
    result, log_text = _run(tmp_path, database="app")

    assert result.returncode != 0
    assert "Campus database" in result.stderr
    assert "ALTER ROLE" not in log_text


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_refuses_existing_superuser_role(tmp_path):
    result, log_text = _run(
        tmp_path, role_exists="true", role_superuser="true"
    )

    assert result.returncode != 0
    assert "superuser" in result.stderr
    assert "ALTER ROLE" not in log_text


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_refuses_existing_role_that_owns_another_database(tmp_path):
    result, log_text = _run(tmp_path, role_exists="true", role_owns_other="true")

    assert result.returncode != 0
    assert "owns another database" in result.stderr
    assert "ALTER ROLE" not in log_text


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_new_isolated_role_is_created(tmp_path):
    result, log_text = _run(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "ALTER ROLE" in log_text
    assert "LiteLLM database isolation verified" in result.stdout


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_existing_isolated_role_is_realigned(tmp_path):
    result, log_text = _run(tmp_path, role_exists="true")

    assert result.returncode == 0, result.stderr
    assert "ALTER ROLE" in log_text


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_verify_only_also_refuses_campus_admin_role(tmp_path):
    result, log_text = _run(tmp_path, role="postgres", verify_only=True)

    assert result.returncode != 0
    assert "ALTER ROLE" not in log_text


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_refuses_campus_admin_role_from_env_default(tmp_path):
    # No --role: LITELLM_DB_USER is the default, so the same guard must
    # apply when the operator only set the environment variable.
    result, log_text = _run(tmp_path, role="postgres", omit_role=True)

    assert result.returncode != 0
    assert "Campus PostgreSQL administrator" in result.stderr
    assert "ALTER ROLE" not in log_text


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_refuses_campus_database_from_env_default(tmp_path):
    result, log_text = _run(tmp_path, database="app", omit_database=True)

    assert result.returncode != 0
    assert "Campus database" in result.stderr
    assert "ALTER ROLE" not in log_text


def test_role_state_query_text_format_matches_bash_comparisons():
    # Runs on every platform: PostgreSQL renders boolean::text as
    # 'true'/'false', so the SQL and the bash comparisons must agree on
    # those words.  The old 't'/'f' comparison never matched the ::text
    # output, so a superuser role slipped past the guard.
    script_text = SCRIPT.read_text(encoding="utf-8")
    query_start = script_text.index('role_state="')
    query_end = script_text.index("IFS='|' read", query_start)
    query = script_text[query_start:query_end]
    assert query.count("::text") >= 3
    coalesce_line = next(
        line for line in query.splitlines() if "COALESCE" in line and "rolsuper" in line
    )
    assert "false" in coalesce_line
    assert '"$role_exists" == "true"' in script_text
    assert '"$role_is_superuser" == "true"' in script_text
    assert '"$role_owns_other_database" == "true"' in script_text
    assert '== "t"' not in script_text
    assert "Unexpected role state" in script_text
    assert '!= "true"' in script_text and '!= "false"' in script_text


@pytest.mark.skipif(os.name == "nt", reason="Deployment script runs on Linux")
def test_refuses_unexpected_role_state_format_without_alter(tmp_path):
    # A value that is neither 'true' nor 'false' (for example the old
    # 't'/'f' psql rendering) must be refused before any write, not
    # silently treated as "not a superuser".
    result, log_text = _run(tmp_path, role_exists="yes")

    assert result.returncode != 0
    assert "Unexpected role state" in result.stderr
    assert "ALTER ROLE" not in log_text
