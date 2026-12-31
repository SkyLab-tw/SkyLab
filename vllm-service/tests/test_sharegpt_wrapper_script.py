"""`run_sharegpt_benchmark.sh` 的相對資料集路徑回歸測試（L-1652）。

腳本開頭先 ``cd "$SCRIPT_DIR"``，若 -d 的相對路徑不依呼叫時的工作
目錄轉成絕對路徑，就會去 SCRIPT_DIR 底下找檔案。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "run_sharegpt_benchmark.sh"


def _text() -> str:
    return SCRIPT.read_text(encoding="utf-8")


def test_wrapper_resolves_dataset_against_caller_directory() -> None:
    text = _text()
    caller_line = text.index('CALLER_DIR="$PWD"')
    cd_line = text.index('cd "$SCRIPT_DIR"')
    assert caller_line < cd_line
    assert 'DATASET="$CALLER_DIR/$2"' in text


def _copy_wrapper(tmp_path: Path) -> Path:
    service_dir = tmp_path / "vllm-service"
    service_dir.mkdir(parents=True)
    script = service_dir / "run_sharegpt_benchmark.sh"
    shutil.copyfile(SCRIPT, script)
    script.chmod(0o755)
    return script


def _fake_python3(tmp_path: Path) -> Path:
    """放一個記錄參數就退出的 python3，腳本不會真的跑 benchmark。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "python3"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'printf \'%s\\n\' "$@" > "$PYTHON3_MARKER"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return bin_dir


@pytest.mark.skipif(os.name == "nt", reason="Wrapper script runs on Linux")
def test_wrapper_finds_relative_dataset_from_caller_directory(tmp_path: Path) -> None:
    script = _copy_wrapper(tmp_path)
    caller = tmp_path / "caller"
    (caller / "data").mkdir(parents=True)
    (caller / "data" / "my.json").write_text("[]", encoding="utf-8")
    bin_dir = _fake_python3(tmp_path)
    marker = tmp_path / "python3-args.txt"

    result = subprocess.run(
        ["bash", str(script), "-d", "data/my.json", "-n", "100"],
        cwd=caller,
        env={**os.environ, "PATH": os.pathsep.join([str(bin_dir), os.environ["PATH"]]), "PYTHON3_MARKER": str(marker)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == [
        "run_sharegpt_benchmark.py",
        str(caller / "data" / "my.json"),
        "--target",
        "litellm",
        "-n",
        "100",
        "-t",
        "0.7",
        "--seed",
        "42",
    ]


@pytest.mark.skipif(os.name == "nt", reason="Wrapper script runs on Linux")
def test_wrapper_keeps_absolute_dataset_path(tmp_path: Path) -> None:
    script = _copy_wrapper(tmp_path)
    caller = tmp_path / "caller"
    caller.mkdir()
    dataset = tmp_path / "elsewhere" / "custom.json"
    dataset.parent.mkdir()
    dataset.write_text("[]", encoding="utf-8")
    bin_dir = _fake_python3(tmp_path)
    marker = tmp_path / "python3-args.txt"

    result = subprocess.run(
        ["bash", str(script), "-d", str(dataset), "-n", "5"],
        cwd=caller,
        env={**os.environ, "PATH": os.pathsep.join([str(bin_dir), os.environ["PATH"]]), "PYTHON3_MARKER": str(marker)},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert marker.read_text(encoding="utf-8").splitlines()[1] == str(dataset)
