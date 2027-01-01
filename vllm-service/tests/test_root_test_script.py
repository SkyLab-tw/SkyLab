from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "test.sh"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_root_test_script_never_touches_docker_volumes():
    # The backend image has no tests/, and `docker compose down -v` on
    # the default project deletes the live PostgreSQL/Redis volumes.
    # Only executable lines count; the header comment explains the ban.
    code = "\n".join(
        line for line in _text().splitlines() if not line.lstrip().startswith("#")
    )
    assert "docker" not in code.lower()
    assert "down -v" not in code
    assert "--remove-orphans" not in code


def test_root_test_script_delegates_to_the_host_runner():
    text = _text()
    assert 'cd "$script_dir/../backend"' in text
    assert "exec bash ./scripts/test.sh" in text


@pytest.mark.skipif(os.name == "nt", reason="Root test script runs on Linux")
def test_root_test_script_executes_backend_runner_without_docker(tmp_path):
    # Behaviour, not just text: a copied tree with a stub backend runner
    # and a docker that would fail the run if it were ever invoked.
    root_script = tmp_path / "scripts" / "test.sh"
    root_script.parent.mkdir(parents=True)
    root_script.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")

    backend_runner = tmp_path / "backend" / "scripts" / "test.sh"
    backend_runner.parent.mkdir(parents=True)
    backend_runner.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' \"$@\" > \"$BACKEND_MARKER\"\n"
        "printf 'backend runner ran\\n'\n",
        encoding="utf-8",
    )
    backend_runner.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        "printf 'docker %s\\n' \"$*\" >> \"$FAKE_DOCKER_LOG\"\n"
        "exit 99\n",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)

    marker = tmp_path / "backend-ran.txt"
    docker_log = tmp_path / "docker.log"
    env = {
        **os.environ,
        "PATH": os.pathsep.join([str(bin_dir), os.environ.get("PATH", "")]),
        "BACKEND_MARKER": str(marker),
        "FAKE_DOCKER_LOG": str(docker_log),
    }
    result = subprocess.run(
        ["bash", str(root_script), "pytest-arg", "--title", "demo"],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "backend runner ran" in result.stdout
    assert marker.read_text(encoding="utf-8") == "pytest-arg\n--title\ndemo\n"
    assert not docker_log.exists()


@pytest.mark.skipif(os.name == "nt", reason="Root test script runs on Linux")
def test_root_test_script_propagates_backend_runner_failure(tmp_path):
    root_script = tmp_path / "scripts" / "test.sh"
    root_script.parent.mkdir(parents=True)
    root_script.write_text(SCRIPT.read_text(encoding="utf-8"), encoding="utf-8")

    backend_runner = tmp_path / "backend" / "scripts" / "test.sh"
    backend_runner.parent.mkdir(parents=True)
    backend_runner.write_text("#!/usr/bin/env bash\nexit 7\n", encoding="utf-8")
    backend_runner.chmod(0o755)

    result = subprocess.run(
        ["bash", str(root_script)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result.returncode == 7
