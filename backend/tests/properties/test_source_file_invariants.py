"""原始碼檔案本身的不變量。"""

from pathlib import Path

import app

BACKEND_DIR = Path(app.__file__).resolve().parent.parent
REPO_DIR = BACKEND_DIR.parent

_BOM = b"\xef\xbb\xbf"
_SKIP_DIRS = {".venv", "node_modules", "__pycache__", "dist", "htmlcov", ".git"}
_TEXT_SUFFIXES = {
    ".py", ".js", ".jsx", ".mjs", ".json", ".yaml", ".yml", ".toml", ".scss",
    ".css", ".html", ".md", ".sh", ".ini", ".mako",
}  # fmt: skip


def _text_files(base: Path) -> list[Path]:
    found = []
    stack = [base]
    while stack:
        current = stack.pop()
        for entry in current.iterdir():
            if entry.is_dir():
                if entry.name not in _SKIP_DIRS:
                    stack.append(entry)
            elif entry.suffix in _TEXT_SUFFIXES:
                found.append(entry)
    return found


def test_no_source_file_starts_with_a_byte_order_mark() -> None:
    """原始碼一律是不帶 BOM 的 UTF-8。

    Python 自己讀得懂 BOM，但 ``ast.parse(path.read_text())``、``json.loads``、
    各種掃描腳本不行：帶 BOM 的檔案會被靜態檢查整個跳過或直接報錯（原本有 21 個
    這樣的檔案，掃描程式碼的測試得特地用 ``utf-8-sig`` 才讀得進來）。
    """
    bases = [BACKEND_DIR / "app", BACKEND_DIR / "tests", BACKEND_DIR / "scripts"]
    frontend = REPO_DIR / "frontend" / "src"
    if frontend.is_dir():
        bases.append(frontend)
    files = [path for base in bases if base.is_dir() for path in _text_files(base)]
    assert len(files) > 1000
    with_bom = sorted(
        path.relative_to(REPO_DIR).as_posix()
        for path in files
        if path.open("rb").read(3) == _BOM
    )
    assert with_bom == []
