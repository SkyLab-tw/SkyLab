"""找得到可用的 bash；沒有就略過測試。"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest


def find_bash() -> str:
    if os.name == "nt":
        candidate = (
            Path(os.environ.get("ProgramFiles", "C:/Program Files"))
            / "Git/bin/bash.exe"
        )
        if candidate.exists():
            return str(candidate)
        pytest.skip("Git Bash required on Windows")
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash required")
    return bash
