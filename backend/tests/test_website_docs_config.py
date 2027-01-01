"""文件站（website/.vitepress/config.mts）的三個修正：

- 只有繁體中文的頁面，語言選單不能導到不存在的英文頁；
- 建置時產生的 changelog／environment 頁不能連到 repo 裡不存在的檔案；
- 本地搜尋要能切中文詞，zh-TW 搜尋介面要有中文翻譯。

config.mts 是 TypeScript 設定檔，這裡抽出裡面的實際函式（searchTokenize、
editLinkPattern）用 Node 執行驗證行為；其餘設定以靜態檢查守住，改掉就會失敗。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "website" / ".vitepress" / "config.mts"


def _config_text() -> str:
    return CONFIG.read_text(encoding="utf-8")


def _extract_function(source: str, name: str) -> str:
    """抽出 ``function name(...) { ... }`` 的完整原文（依大括號配對）。

    簽名裡的 TypeScript 型別註記也可能含大括號（例如物件型別），所以先跳過
    參數清單（到配對的 ``)``），再從函式本體的第一個 ``{`` 開始配對。
    """
    start = source.index(f"function {name}(")
    depth = 0
    for i in range(start, len(source)):
        if source[i] == "(":
            depth += 1
        elif source[i] == ")":
            depth -= 1
            if depth == 0:
                break
    brace = source.index("{", i)
    depth = 0
    for j in range(brace, len(source)):
        if source[j] == "{":
            depth += 1
        elif source[j] == "}":
            depth -= 1
            if depth == 0:
                return source[start : j + 1]
    raise AssertionError(f"找不到 {name} 的結尾大括號")


def _strip_types(source: str) -> str:
    """去掉抽出的函式裡的 TypeScript 型別註記，讓舊版 Node 也能以純 JS 執行。

    只處理 ``searchTokenize``／``editLinkPattern`` 這兩個函式用到的註記
    形式：參數與回傳的 ``: string``／``: string[]``／``: void``、變數的
    ``: string[]``，以及 ``editLinkPattern`` 參數的物件型別。其他形式
    不出現；若將來出現，呼叫端仍帶 ``--experimental-strip-types``
    交給 Node 處理。
    """
    # 物件型別參數：page: { filePath?: string; relativePath: string }
    source = re.sub(r":\s*\{[^}]*\}", "", source)
    # : string[] / : string / : void / : number / : boolean
    return re.sub(
        r":\s*(?:string\[\]|string|void|number|boolean)(?=[\s)=,])", "", source
    )


def _run_js(source: str) -> object:
    """在 Node 執行抽出的函式，函式回傳 JSON 字串。

    抽出的函式帶 TypeScript 型別註記，Node 預設移除型別註記要 22.18 以上，
    而 ``node -e`` 是否套用型別移除也不保證；先用 ``_strip_types`` 把
    註記去掉再執行，不依賴 runner 內建 Node 的版本。仍帶
    ``--experimental-strip-types``（22.6 以上可用）當作備援。
    """
    node = shutil.which("node")
    assert node, "需要 node 執行 config.mts 抽出的函式"
    result = subprocess.run(
        [node, "--experimental-strip-types", "-e", _strip_types(source)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _tokenize(text: str) -> list[str]:
    source = _extract_function(_config_text(), "searchTokenize")
    return _run_js(
        source
        + "\nconsole.log(JSON.stringify(searchTokenize("
        + json.dumps(text, ensure_ascii=False)
        + ")))"
    )  # type: ignore[return-value]


def test_strip_types_removes_annotations_from_extracted_functions() -> None:
    # _run_js 先去掉型別註記：抽出的兩個函式轉成純 JS 後不應殘留註記，
    # 否則舊版 Node（不預設移除型別）執行時會語法錯誤。
    tokenize = _strip_types(_extract_function(_config_text(), "searchTokenize"))
    assert "function searchTokenize(text) {" in tokenize
    assert ": string" not in tokenize
    assert ": void" not in tokenize
    assert "string[]" not in tokenize
    edit_link = _strip_types(_extract_function(_config_text(), "editLinkPattern"))
    assert "function editLinkPattern(page) {" in edit_link
    assert "filePath?: string" not in edit_link


# ── 中文斷詞 ────────────────────────────────────────────────────────


def test_tokenize_finds_word_in_middle_of_chinese_run() -> None:
    # 「延期」出現在句子中間時，索引與查詢都要切出這個二字詞
    assert "延期" in _tokenize("申請延期")
    assert "延期" in _tokenize("申請延期功能")
    assert "延期" in _tokenize("延期")


def test_tokenize_three_character_word() -> None:
    tokens = _tokenize("防火牆")
    assert "防火牆" in tokens
    assert "防火" in tokens
    assert "火牆" in tokens


def test_tokenize_single_character_stays_itself() -> None:
    assert _tokenize("延") == ["延"]


def test_tokenize_keeps_latin_words_whole_and_splits_mixed_text() -> None:
    assert _tokenize("Deployment guide") == ["Deployment", "guide"]
    assert _tokenize("VM申請") == ["VM", "申請"]
    assert "防火牆" in _tokenize("防火牆、NAT")


def test_tokenize_query_and_index_share_terms() -> None:
    # 查詢與索引用同一套切詞：句子中間的詞要能和查詢詞對上
    assert set(_tokenize("延期")) & set(_tokenize("申請延期功能"))
    assert set(_tokenize("防火牆")) & set(_tokenize("建立防火牆規則"))


def test_search_config_uses_tokenize_and_zh_tw_translations() -> None:
    text = _config_text()
    assert "miniSearch" in text
    assert "tokenize: searchTokenize" in text
    assert "'zh-TW':" in text
    for key in (
        "buttonText: '搜尋'",
        "displayDetails: '顯示詳細列表'",
        "noResultsText: '找不到符合的結果'",
        "closeText: '關閉'",
    ):
        assert key in text, key


# ── 產生頁的編輯連結 ────────────────────────────────────────────────


def _edit_link(file_path: str, relative_path: str = "") -> str:
    source = _extract_function(_config_text(), "editLinkPattern")
    payload = json.dumps({"filePath": file_path, "relativePath": relative_path})
    return _run_js(
        source + f"\nconsole.log(JSON.stringify(editLinkPattern({payload})))"
    )  # type: ignore[return-value]


def test_environment_pages_edit_link_points_at_env_example() -> None:
    expected = "https://github.com/SkyLab-tw/SkyLab/edit/main/.env.example"
    assert _edit_link("operations/environment.md") == expected
    assert _edit_link("zh-TW/operations/environment.md") == expected


def test_normal_pages_keep_their_source_edit_link() -> None:
    assert (
        _edit_link("guides/deployment.md")
        == "https://github.com/SkyLab-tw/SkyLab/edit/main/website/guides/deployment.md"
    )
    # filePath 為空時退回 relativePath
    assert (
        _edit_link("", "guides/deployment.md")
        == "https://github.com/SkyLab-tw/SkyLab/edit/main/website/guides/deployment.md"
    )


def test_changelog_hides_edit_link_and_no_string_pattern_remains() -> None:
    text = _config_text()
    assert "CHANGELOG_PAGES" in text
    assert "'changelog.md'" in text
    assert "'zh-TW/changelog.md'" in text
    assert "editLink: false" in text
    assert "editLink: { pattern: editLinkPattern" in text
    assert "website/:path" not in text


def test_config_mts_loads_and_wires_all_three_fixes(tmp_path: Path) -> None:
    """直接匯入 config.mts：語法、檔案掃描與三項設定的接線都要成立。

    config.mts 用 extensionless 的相對 import（``./theme/languagePreference``），
    Vite 能解析、Node 的 ESM 解析器不行，所以用 module customization hook
    補上副檔名再匯入。config.mts 也匯入 ``vitepress``，但這個測試只驗證
    設定物件的接線，不需要真的 VitePress，所以 hook 把 ``vitepress``
    導到只回傳原物件的 ``defineConfig`` 替身：後端 CI 只裝 Python 套件、
    沒有 ``website/node_modules`` 時，匯入也不依賴安裝結果。
    """
    node = shutil.which("node")
    assert node, "需要 node 匯入 config.mts"
    (tmp_path / "vitepress-stub.mjs").write_text(
        "export const defineConfig = (config) => config\n",
        encoding="utf-8",
    )
    (tmp_path / "hooks.mjs").write_text(
        """
import { existsSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
export async function resolve(specifier, context, next) {
  if (specifier === 'vitepress') {
    return { url: new URL('./vitepress-stub.mjs', import.meta.url).href, shortCircuit: true }
  }
  if ((specifier.startsWith('./') || specifier.startsWith('../')) && !/\\.[a-z]+$/.test(specifier)) {
    for (const ext of ['.ts', '.mts', '.js']) {
      const url = new URL(specifier + ext, context.parentURL)
      if (existsSync(fileURLToPath(url))) return { url: url.href, shortCircuit: true }
    }
  }
  return next(specifier, context)
}
""",
        encoding="utf-8",
    )
    (tmp_path / "register.mjs").write_text(
        "import { register } from 'node:module'\n"
        "register('./hooks.mjs', import.meta.url)\n",
        encoding="utf-8",
    )
    (tmp_path / "check.mjs").write_text(
        f"""
import config from {json.dumps((ROOT / "website" / ".vitepress" / "config.mts").as_uri())}
const assert = (cond, msg) => {{ if (!cond) throw new Error(msg) }}
const tokenize = config.themeConfig.search.options.miniSearch.options.tokenize
assert(typeof tokenize === 'function', 'tokenize 沒有接上')
assert(tokenize('申請延期').includes('延期'), 'tokenize 找不到句子中間的詞')
assert(
  config.themeConfig.search.options.locales['zh-TW'].translations.button.buttonText === '搜尋',
  'zh-TW 搜尋翻譯沒有接上',
)
const envUrl = 'https://github.com/SkyLab-tw/SkyLab/edit/main/.env.example'
for (const locale of ['root', 'zh-TW']) {{
  const pattern = config.locales[locale].themeConfig.editLink.pattern
  assert(typeof pattern === 'function', locale + ' 的 editLink pattern 不是函式')
  assert(pattern({{ filePath: 'operations/environment.md', relativePath: 'operations/environment.md' }}) === envUrl, locale + ' environment 編輯連結錯誤')
  assert(pattern({{ filePath: 'guides/deployment.md', relativePath: 'guides/deployment.md' }}) === 'https://github.com/SkyLab-tw/SkyLab/edit/main/website/guides/deployment.md', locale + ' 一般頁編輯連結錯誤')
}}
const guard = config.head.find(([tag, , body]) => tag === 'script' && body)?.[2] ?? ''
for (const url of ['/overview', '/guides/ai-teacher-judge-contract', '/guides/user-guide-content-audit']) {{
  assert(guard.includes(url), '語言選單守衛缺少 ' + url)
}}
new Function(guard) // 語法要能解析（只檢查，不執行）
assert(!guard.includes('/guides/deployment'), '語言選單守衛誤傷有對應頁的網址')
console.log('ok')
""",
        encoding="utf-8",
    )
    # config.mts 與 languagePreference.ts 都是 TypeScript：Node 預設移除
    # 型別註記要 22.18 以上，明確加上 --experimental-strip-types（22.6
    # 以上可用）才能在較舊的 Node 上匯入，不要依賴 runner 內建 Node 版本。
    result = subprocess.run(
        [
            node,
            "--experimental-strip-types",
            "--import",
            (tmp_path / "register.mjs").as_uri(),
            str(tmp_path / "check.mjs"),
        ],
        cwd=ROOT / "website",
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


# ── 只有繁體中文的頁面 ──────────────────────────────────────────────


def _page_path(relative_path: str) -> str:
    import re

    return "/" + re.sub(r"(^|/)index\.md$", r"\1", relative_path).removesuffix(".md")


def _source_pages() -> list[str]:
    site = ROOT / "website"
    pages: list[str] = []
    for path in sorted(site.rglob("*.md")):
        rel = path.relative_to(site).as_posix()
        if (
            rel.startswith(".")
            or "node_modules/" in rel
            or rel.startswith("node_modules/")
        ):
            continue
        if path.name in {"README.md", "README.zh-TW.md"}:
            continue
        pages.append(rel)
    return pages


def test_known_one_language_pages_have_no_counterpart() -> None:
    pages = set(_source_pages())
    for zh_only in (
        "zh-TW/overview.md",
        "zh-TW/guides/ai-teacher-judge-contract.md",
        "zh-TW/guides/user-guide-content-audit.md",
    ):
        assert zh_only in pages, zh_only
        assert zh_only.removeprefix("zh-TW/") not in pages, zh_only
    missing = {
        _page_path(page.removeprefix("zh-TW/"))
        for page in pages
        if page.startswith("zh-TW/") and page.removeprefix("zh-TW/") not in pages
    }
    assert {
        "/overview",
        "/guides/ai-teacher-judge-contract",
        "/guides/user-guide-content-audit",
    } <= missing


def test_language_menu_guard_is_installed_in_head() -> None:
    text = _config_text()
    assert "missingCounterpartScript(MISSING_COUNTERPART_URLS)" in text
    assert "window.addEventListener('click'" in text
    assert "stopImmediatePropagation" in text
    assert "skylab.docs.lang" in text
    # 缺頁清單要由實際檔案算出來，不能只寫死三頁
    assert "collectSourcePages" in text
    assert "SOURCE_PAGES.includes(other)" in text
    assert "node_modules" in text  # 掃描時跳過 node_modules
