"""Alembic 版本鏈的不變量：不連資料庫，直接讀每一支 migration 的 revision。

CI 另外在真的 PostgreSQL 上跑升版（`scripts/check-migrations.sh`）；這裡檢查的是
不必跑就看得出來的結構：兩個 head、指向不存在的版本、id 超過 32 字，都會讓
`alembic upgrade head` 在啟動時失敗。
"""

import ast
from functools import cache
from pathlib import Path

import app

VERSIONS_DIR = Path(app.__file__).resolve().parent / "alembic" / "versions"

# alembic_version.version_num 是 VARCHAR(32)
MAX_REVISION_LENGTH = 32


def _module_value(tree: ast.Module, name: str) -> object:
    for node in tree.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            assert node.value is not None
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found")


@cache
def _revisions() -> dict[str, tuple[str, tuple[str, ...]]]:
    """``revision -> (檔名, 上一版們)``。"""
    found: dict[str, tuple[str, tuple[str, ...]]] = {}
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        revision = _module_value(tree, "revision")
        down = _module_value(tree, "down_revision")
        assert isinstance(revision, str), path.name
        if down is None:
            parents: tuple[str, ...] = ()
        elif isinstance(down, str):
            parents = (down,)
        else:
            parents = tuple(down)
        assert revision not in found, (
            f"{path.name} 與 {found[revision][0]} 用了同一個 revision {revision!r}"
        )
        found[revision] = (path.name, parents)
    return found


def test_there_are_migrations() -> None:
    """讀得到版本檔（否則下面的檢查全部空轉）。"""
    assert len(_revisions()) > 200


def test_revision_ids_fit_the_version_column() -> None:
    """每個 revision id 不超過 32 字。"""
    too_long = sorted(
        f"{name}: {revision} ({len(revision)})"
        for revision, (name, _parents) in _revisions().items()
        if len(revision) > MAX_REVISION_LENGTH
    )
    assert too_long == []


def test_every_down_revision_exists() -> None:
    """每一支 migration 接的上一版都存在。"""
    revisions = _revisions()
    dangling = sorted(
        f"{name}: {parent}"
        for _revision, (name, parents) in revisions.items()
        for parent in parents
        if parent not in revisions
    )
    assert dangling == []


def test_there_is_exactly_one_base_and_one_head() -> None:
    """整條鏈只有一個起點、一個 head。"""
    revisions = _revisions()
    referenced = {parent for _name, parents in revisions.values() for parent in parents}
    heads = sorted(set(revisions) - referenced)
    bases = sorted(rev for rev, (_name, parents) in revisions.items() if not parents)
    assert len(heads) == 1, heads
    assert len(bases) == 1, bases


def test_every_migration_is_on_the_path_from_the_head() -> None:
    """從 head 往回走，走得到每一支 migration，而且沒有循環。"""
    revisions = _revisions()
    referenced = {parent for _name, parents in revisions.values() for parent in parents}
    (head,) = set(revisions) - referenced

    seen: set[str] = set()
    state: dict[str, int] = {}  # 1 = 走訪中，2 = 走完
    stack: list[tuple[str, int]] = [(head, 0)]
    while stack:
        revision, index = stack.pop()
        parents = revisions[revision][1]
        if index == 0:
            assert state.get(revision) != 1, f"循環：{revision}"
            if state.get(revision) == 2:
                continue
            state[revision] = 1
            seen.add(revision)
        if index < len(parents):
            stack.append((revision, index + 1))
            parent = parents[index]
            assert state.get(parent) != 1, f"循環：{revision} -> {parent}"
            if state.get(parent) != 2:
                stack.append((parent, 0))
        else:
            state[revision] = 2
    assert sorted(set(revisions) - seen) == []
