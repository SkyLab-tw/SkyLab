"""頭像檔案服務（services/user/avatar_service）的單元測試：不需要 DB。"""

from __future__ import annotations

import threading
import uuid
from pathlib import Path

import pytest

from app.services.user import avatar_service


@pytest.fixture
def avatar_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    target = tmp_path / "avatars"
    monkeypatch.setattr(avatar_service, "AVATAR_DIR", target)
    return target


def test_avatar_dir_points_to_repo_data_avatars() -> None:
    repo_root = Path(__file__).resolve().parents[3]
    assert avatar_service.AVATAR_DIR == repo_root / "data" / "avatars"


def test_store_creates_dir_and_replaces_other_extensions(avatar_dir: Path) -> None:
    user_id = uuid.uuid4()
    avatar_service.store_avatar(user_id, ".png", b"png")
    assert (avatar_dir / f"{user_id}.png").read_bytes() == b"png"

    avatar_service.store_avatar(user_id, ".jpg", b"jpg")
    assert sorted(p.name for p in avatar_dir.iterdir()) == [f"{user_id}.jpg"]
    assert avatar_service.find_avatar(user_id) == avatar_dir / f"{user_id}.jpg"


def test_store_keeps_old_avatar_when_write_fails(
    avatar_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """寫入失敗時舊頭像不能被先刪掉，也不能留下暫存檔。"""
    user_id = uuid.uuid4()
    avatar_service.store_avatar(user_id, ".png", b"old")

    def failing_write_bytes(self: Path, data: bytes) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", failing_write_bytes)
    with pytest.raises(OSError):
        avatar_service.store_avatar(user_id, ".jpg", b"new")

    assert (avatar_dir / f"{user_id}.png").read_bytes() == b"old"
    assert avatar_service.find_avatar(user_id) == avatar_dir / f"{user_id}.png"
    assert sorted(p.name for p in avatar_dir.iterdir()) == [f"{user_id}.png"]


def test_store_concurrent_different_extensions_keeps_one_file(
    avatar_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同一人同時以不同副檔名換頭像時，最後換上的那張要留著，且只剩一個檔。

    把換檔卡在障礙點：沒有互斥時兩邊都換上之後才開始刪，會把對方的檔
    一起刪掉、最後一個都不剩；有互斥時第一邊等不到對方、逾時後照順序
    換完再刪，剩下的正是最後換上的那張。
    """
    user_id = uuid.uuid4()
    barrier = threading.Barrier(2)
    real_replace = avatar_service.os.replace

    def gated_replace(src: object, dst: object) -> None:
        real_replace(src, dst)  # type: ignore[arg-type]
        try:
            barrier.wait(timeout=1.0)
        except threading.BrokenBarrierError:
            pass

    monkeypatch.setattr(avatar_service.os, "replace", gated_replace)

    threads = [
        threading.Thread(
            target=avatar_service.store_avatar, args=(user_id, ".png", b"png")
        ),
        threading.Thread(
            target=avatar_service.store_avatar, args=(user_id, ".jpg", b"jpg")
        ),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not any(thread.is_alive() for thread in threads)

    found = avatar_service.find_avatar(user_id)
    assert found is not None
    assert found.read_bytes() in (b"png", b"jpg")
    assert sorted(p.name for p in avatar_dir.iterdir()) == [found.name]


def test_find_avatar_missing_returns_none(avatar_dir: Path) -> None:
    assert avatar_service.find_avatar(uuid.uuid4()) is None
    avatar_dir.mkdir()
    assert avatar_service.find_avatar(uuid.uuid4()) is None


def test_delete_only_removes_that_users_files(avatar_dir: Path) -> None:
    keep, drop = uuid.uuid4(), uuid.uuid4()
    avatar_service.store_avatar(keep, ".png", b"a")
    avatar_service.store_avatar(drop, ".gif", b"b")

    avatar_service.delete_avatar_files(drop)

    assert avatar_service.find_avatar(drop) is None
    assert avatar_service.find_avatar(keep) == avatar_dir / f"{keep}.png"
    # 沒有檔案（或目錄不存在）時也不應拋錯
    avatar_service.delete_avatar_files(drop)
