"""後端在執行期把上傳檔寫到 ``backend/data/`` 底下（教學環境文件、
班級任務檔、頭像、教師評量附件），資料庫只存 storage_key。這些檔案
是本機產生的執行期資料，不該被提交進 repo，所以根目錄的 ``.gitignore``
必須涵蓋整個 ``backend/data/``，否則 ``git add -A`` 就會把真實教材
一併加進公開 repo。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GITIGNORE = ROOT / ".gitignore"


def _active_patterns(path: Path) -> list[str]:
    """讀出 .gitignore 的有效規則（跳過空白行與註解，去掉行尾空白）。"""
    patterns: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.rstrip()
        if stripped and not stripped.startswith("#"):
            patterns.append(stripped)
    return patterns


def _pattern_regex(pattern: str) -> re.Pattern[str]:
    """把 gitignore 規則翻成正規表示式：``*`` 與 ``?`` 不跨目錄分隔符，
    ``**`` 可跨目錄。"""
    parts: list[str] = []
    index = 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            parts.append("(?:.*/)?")
            index += 3
        elif pattern.startswith("/**/", index):
            parts.append("/(?:.*/)?")
            index += 4
        elif pattern.startswith("/**", index):
            parts.append("/.*")
            index += 3
        elif pattern.startswith("**", index):
            parts.append(".*")
            index += 2
        elif pattern[index] == "*":
            parts.append("[^/]*")
            index += 1
        elif pattern[index] == "?":
            parts.append("[^/]")
            index += 1
        elif pattern[index] == "[":
            end = pattern.find("]", index + 1)
            if end == -1:
                parts.append(re.escape("["))
                index += 1
            else:
                body = pattern[index + 1 : end]
                if body.startswith("!"):
                    body = "^" + body[1:]
                parts.append(f"[{body}]")
                index = end + 1
        else:
            parts.append(re.escape(pattern[index]))
            index += 1
    return re.compile("".join(parts))


def _matches(pattern: str, path: str) -> bool:
    """規則是否命中路徑。

    含斜線的規則錨定在 repo 根目錄，對路徑本身或任一祖先目錄比對；
    只有結尾斜線的規則只比對祖先目錄。不含斜線的規則對路徑的任一層
    名稱比對。命中目錄即代表底下所有檔案都被忽略。
    """
    directory_only = pattern.endswith("/")
    body = pattern.rstrip("/")
    regex = _pattern_regex(body)
    components = path.split("/")
    if "/" in body:
        candidates = [
            "/".join(components[:i]) for i in range(1, len(components) + 1)
        ]
        if directory_only:
            candidates = candidates[:-1]
        return any(regex.fullmatch(candidate) for candidate in candidates)
    return any(regex.fullmatch(component) for component in components)


def _is_ignored(path: str, patterns: list[str]) -> bool:
    """依 .gitignore 的順序套用規則，後面的規則（含 ``!`` 的否定）
    覆蓋前面的結果。"""
    ignored = False
    for raw in patterns:
        negated = raw.startswith("!")
        pattern = raw[1:] if negated else raw
        if _matches(pattern, path):
            ignored = not negated
    return ignored


def test_gitignore_covers_backend_data_directory() -> None:
    patterns = _active_patterns(GITIGNORE)
    assert "backend/data/" in patterns, (
        "根目錄 .gitignore 必須直接忽略整個 backend/data/ 執行期資料目錄"
    )


def test_backend_runtime_data_is_ignored() -> None:
    patterns = _active_patterns(GITIGNORE)
    hex_id = "0123456789abcdef0123456789abcdef"
    runtime_files = [
        # 教學環境上傳文件（environment_service 的 ENVIRONMENT_FILE_ROOT）
        f"backend/data/course-environment-files/{hex_id}.bin",
        # 班級任務檔（weekly_task_service 的 TASK_FILE_ROOT）
        f"backend/data/teaching-class-tasks/{hex_id}.pdf",
        # 使用者頭像（avatar_service 的 AVATAR_DIR）
        f"backend/data/avatars/{hex_id}.png",
        # 教師評量附件與檔案
        f"backend/data/teacher-judge/attachments/{hex_id}.bin",
        f"backend/data/teacher-judge/files/{hex_id}.json",
        # 未來新增的執行期子目錄也要被同一條規則涵蓋
        f"backend/data/未來的子目錄/{hex_id}.bin",
    ]
    for runtime_file in runtime_files:
        assert _is_ignored(runtime_file, patterns), (
            f"執行期資料未被忽略：{runtime_file}"
        )


def test_source_files_are_not_ignored() -> None:
    patterns = _active_patterns(GITIGNORE)
    sources = [
        "backend/app/main.py",
        "backend/app/services/course_environment/environment_service.py",
        "backend/config/username_policy.yaml",
        "backend/config/system-ai.json",
        "backend/pyproject.toml",
        "frontend/src/App.jsx",
        "frontend/package.json",
        "docker-compose.yml",
        "README.md",
        ".env.example",
        "backend/.env.example",
    ]
    for source in sources:
        assert not _is_ignored(source, patterns), (
            f"原始碼被誤忽略：{source}"
        )
