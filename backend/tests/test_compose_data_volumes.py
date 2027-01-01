"""使用者上傳的檔案必須落在具名 volume 上，否則重建容器就全部消失。

資料庫只存檔名與大小，實體檔案在 ``backend/app`` 各模組以
``Path(__file__).resolve().parents[N] / "data"`` 算出的目錄。這裡把每個根目錄換算成
映像裡的路徑，核對 compose 有沒有掛 volume、Dockerfile 有沒有先以 app 身分建好目錄。
根目錄是掃原始碼找出來的：以後有人把檔案寫到新的位置，沒掛 volume 就會失敗。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]
BACKEND_APP = ROOT / "backend" / "app"
# backend/Dockerfile：COPY ./backend/app /app/backend/app，所以 repo 根目錄對應 /app
IMAGE_ROOT = PurePosixPath("/app")
# backend 收上傳與下載、worker 刪範本附件、prestart 的 migration（tjsrc01）複製原檔
FILE_SERVICES = ("backend", "worker", "prestart")


def _compose() -> dict[str, Any]:
    compose: dict[str, Any] = yaml.safe_load(
        (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )
    return compose


def _image_path(path: Path) -> PurePosixPath:
    return IMAGE_ROOT / PurePosixPath(path.relative_to(ROOT).as_posix())


def _data_root(node: ast.AST, source: Path) -> Path | None:
    """``<...>.parents[N] / "data"`` 指到的目錄；不是這個形狀就回 None。"""
    if not (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.right, ast.Constant)
        and node.right.value == "data"
        and isinstance(node.left, ast.Subscript)
        and isinstance(node.left.value, ast.Attribute)
        and node.left.value.attr == "parents"
        and isinstance(node.left.slice, ast.Constant)
    ):
        return None
    return source.resolve().parents[int(node.left.slice.value)] / "data"


def _data_roots() -> dict[str, PurePosixPath]:
    """模組路徑 → 該模組存檔根目錄在映像裡的路徑。"""
    roots: dict[str, PurePosixPath] = {}
    for source in BACKEND_APP.rglob("*.py"):
        text = source.read_text(encoding="utf-8")
        if '"data"' not in text or "parents[" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            root = _data_root(node, source)
            if root is not None:
                roots[source.relative_to(BACKEND_APP).as_posix()] = _image_path(root)
    return roots


def _named_mounts(service: str) -> dict[PurePosixPath, str]:
    """服務以可寫方式掛載的具名 volume：容器內路徑 → volume 名稱。"""
    compose = _compose()
    mounts: dict[PurePosixPath, str] = {}
    for entry in compose["services"][service].get("volumes", []):
        assert isinstance(entry, str), f"{service} 的 volume 要用短格式：{entry!r}"
        name, target, *options = entry.split(":")
        if name in compose["volumes"] and options != ["ro"]:
            mounts[PurePosixPath(target)] = name
    return mounts


def test_compose_requires_environment_and_passes_repo_url_to_frontend() -> None:
    """ENVIRONMENT 缺漏時 compose 要直接拒絕啟動，不可默默帶空字串；
    前端建置要收到 SKYLAB_REPO_URL 覆寫，且不可再帶已無作用的 ENABLE_SIGNUP。"""
    compose = _compose()
    backend_env = compose["x-backend-env"]
    assert backend_env["ENVIRONMENT"] == "${ENVIRONMENT:?Variable not set}"

    frontend_args = compose["services"]["frontend"]["build"]["args"]
    assert frontend_args["SKYLAB_REPO_URL"] == "${SKYLAB_REPO_URL:-}"
    assert "ENABLE_SIGNUP" not in frontend_args


def test_scan_finds_every_known_upload_location() -> None:
    # 掃描法本身要抓得到現有的六個位置，否則下面的測試會變成空過
    known = {
        "ai/teacher_judge/attachment_service.py": "/app/data",
        "ai/teacher_judge/file_service.py": "/app/data",
        "services/course/weekly_task_service.py": "/app/backend/data",
        "services/course_environment/environment_service.py": "/app/backend/data",
        "services/template/template_files.py": "/app/data",
        "services/user/avatar_service.py": "/app/data",
    }
    found = {module: str(path) for module, path in _data_roots().items()}

    assert found.items() >= known.items()


def test_runtime_upload_directories_are_under_the_scanned_roots() -> None:
    """用執行時真正的常數再對一次，避免常數改了寫法而掃描沒跟上。"""
    from app.ai.teacher_judge import attachment_service, file_service
    from app.services.course import weekly_task_service
    from app.services.course_environment import environment_service
    from app.services.template import template_files
    from app.services.user import avatar_service

    mounts = _named_mounts("backend")
    for directory in (
        attachment_service.ATTACHMENT_ROOT,
        file_service.DATA_ROOT,
        weekly_task_service.TASK_FILE_ROOT,
        environment_service.ENVIRONMENT_FILE_ROOT,
        template_files.ATTACHMENT_DIR,
        avatar_service.AVATAR_DIR,
    ):
        in_image = _image_path(directory)
        assert any(in_image.is_relative_to(target) for target in mounts), (
            f"{in_image} 不在任何具名 volume 底下，重建容器就會消失"
        )


def test_file_services_mount_the_same_named_volume_for_every_data_root() -> None:
    roots = set(_data_roots().values())
    expected = {
        root: name for root, name in _named_mounts("backend").items() if root in roots
    }

    assert set(expected) == roots
    # 兩個根目錄各用各的 volume，不會互相看到對方的檔案
    assert len(set(expected.values())) == len(expected)
    for service in FILE_SERVICES:
        mounts = _named_mounts(service)
        assert {root: mounts.get(root) for root in roots} == expected, service


def test_upload_volumes_belong_to_this_project_only() -> None:
    declared = _compose()["volumes"]
    names = {
        name
        for root, name in _named_mounts("backend").items()
        if root in set(_data_roots().values())
    }

    assert names
    for name in names:
        # 沒有 external／driver 等設定：由 compose 建立，名稱帶專案前綴
        assert declared[name] is None

    # include 進來的 LiteLLM compose 不可宣告同名的 volume，否則兩邊會共用同一份
    litellm = yaml.safe_load(
        (ROOT / "vllm-service" / "litellm" / "docker-compose.yml").read_text(
            encoding="utf-8"
        )
    )
    assert names.isdisjoint(litellm.get("volumes") or {})


def test_image_creates_mount_points_as_the_runtime_user() -> None:
    """新的具名 volume 沿用映像裡掛載點的擁有者；沒先建好就是 root 的，寫不進去。"""
    dockerfile = (ROOT / "backend" / "Dockerfile").read_text(encoding="utf-8")
    instructions = re.sub(
        r"\\\n", " ", re.sub(r"(?m)^\s*#.*\n", "", dockerfile)
    ).splitlines()

    user = "root"
    created_by: dict[str, str] = {}
    for instruction in instructions:
        keyword, _, rest = instruction.strip().partition(" ")
        if keyword == "USER":
            user = rest.strip()
        elif keyword == "RUN":
            for command in rest.split("&&"):
                words = command.split()
                if words[:2] == ["mkdir", "-p"]:
                    created_by.update(dict.fromkeys(words[2:], user))

    assert user == "app"
    for root in set(_data_roots().values()):
        assert created_by.get(str(root)) == user, f"{root} 沒有以 {user} 身分建立"
