"""website/scripts/generate.mjs 的回歸測試：

- 以 NAME= 開頭的說明句不是變數：註解裡以「變數=」開頭的說明句不應被
  當成變數（例如 Turnstile 段落的 ENABLE_SIGNUP 必填條件），且同名變數
  重複出現要讓產生失敗。
- 行尾註解不算範本值：行尾的「 # 註解」不應進範本值，要併入說明。
- 變更紀錄列出安全修復與撤回：changelog 要列出 security 與 revert
  前綴，並各有分類。

generate.mjs 是 ESM 產生腳本，這裡用 Node 匯入它匯出的純函式驗證行為；
匯入不應觸發產生（main 守衛），另有一個測試把腳本複製到臨時目錄直接
執行，確認主程式路徑仍然產生正確的頁面。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GENERATE = ROOT / "website" / "scripts" / "generate.mjs"


def _run_node(script: str, *, cwd: Path | None = None) -> str:
    node = shutil.which("node")
    assert node, "需要 node 執行 generate.mjs"
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        cwd=str(cwd) if cwd else None,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _parse_env(text: str) -> object:
    script = (
        f"import {{ parseEnvText }} from {json.dumps(GENERATE.as_uri())}\n"
        f"console.log(JSON.stringify(parseEnvText({json.dumps(text, ensure_ascii=False)})))"
    )
    return json.loads(_run_node(script))


def _parse_env_error(text: str) -> str | None:
    script = (
        f"import {{ parseEnvText }} from {json.dumps(GENERATE.as_uri())}\n"
        "try { parseEnvText("
        + json.dumps(text, ensure_ascii=False)
        + "); console.log(JSON.stringify({ error: null })) } "
        "catch (e) { console.log(JSON.stringify({ error: String(e.message ?? e) })) }"
    )
    return json.loads(_run_node(script))["error"]


def _changelog(locale: str, commits: list[str]) -> str:
    script = (
        f"import {{ changelogPage }} from {json.dumps(GENERATE.as_uri())}\n"
        f"console.log(changelogPage({json.dumps(locale)}, {json.dumps(commits, ensure_ascii=False)}))"
    )
    return _run_node(script)


def _vars(sections: object) -> list[dict]:
    assert isinstance(sections, list) and len(sections) == 1
    return sections[0]["vars"]  # type: ignore[index]


# ── 以 NAME= 開頭的說明句不是變數 ──────────────────────────────────────────────


def test_comment_sentence_starting_with_assignment_is_description() -> None:
    sections = _parse_env(
        "# 【12】其他選填\n"
        "# Cloudflare Turnstile 機器人驗證。\n"
        "# ENABLE_SIGNUP=true 且非 local 環境時，兩個金鑰都是必填，否則 backend 會拒絕啟動。\n"
        "# 到 Cloudflare 後台 Turnstile 新增網站取得金鑰。\n"
        "TURNSTILE_SITE_KEY=\n"
        "TURNSTILE_SECRET_KEY=\n"
    )
    vars_ = _vars(sections)
    assert [v["name"] for v in vars_] == ["TURNSTILE_SITE_KEY", "TURNSTILE_SECRET_KEY"]
    for v in vars_:
        assert "ENABLE_SIGNUP=true 且非 local 環境時" in v["description"]
        assert "兩個金鑰都是必填" in v["description"]
        assert "到 Cloudflare 後台" in v["description"]


def test_commented_single_token_value_is_still_a_variable() -> None:
    vars_ = _vars(
        _parse_env("# 【1】必改\n# 說明\n# LOGIN_RATE_LIMIT_PER_ACCOUNT=10\n")
    )
    assert vars_ == [
        {
            "name": "LOGIN_RATE_LIMIT_PER_ACCOUNT",
            "value": "10",
            "commented": True,
            "description": "說明",
        }
    ]


def test_duplicate_variable_name_fails_generation() -> None:
    error = _parse_env_error("# 【2】環境\nENABLE_SIGNUP=true\n# ENABLE_SIGNUP=false\n")
    assert (
        error is not None and "ENABLE_SIGNUP" in error and "duplicate" in error.lower()
    )


def test_real_env_example_has_no_duplicate_and_turnstile_keeps_requirement() -> None:
    script = (
        f"import {{ parseEnvExample }} from {json.dumps(GENERATE.as_uri())}\n"
        "const sections = parseEnvExample()\n"
        "const names = sections.flatMap((s) => s.vars.map((v) => v.name))\n"
        "console.log(JSON.stringify({ names, sections })) "
    )
    payload = json.loads(_run_node(script))
    names = payload["names"]
    assert len(names) == len(set(names)), "真實 .env.example 出現重複變數"
    assert names.count("ENABLE_SIGNUP") == 1
    by_name = {v["name"]: v for s in payload["sections"] for v in s["vars"]}
    assert (
        "ENABLE_SIGNUP=true 且非 local 環境時"
        in by_name["TURNSTILE_SITE_KEY"]["description"]
    )
    assert by_name["LITELLM_SERVICE_API_KEY"]["value"] == ""
    assert "同一把受限 service key" in by_name["LITELLM_SERVICE_API_KEY"]["description"]


# ── 行尾註解不算範本值 ──────────────────────────────────────────────────────────


def test_trailing_comment_is_not_part_of_template_value() -> None:
    vars_ = _vars(
        _parse_env(
            "# 【9】AI API\n"
            "# 前面的說明。\n"
            "# LITELLM_SERVICE_API_KEY=  # 同一把受限 service key；prepare script 可由 AI_API_API_KEY 取得\n"
        )
    )
    assert vars_[0]["name"] == "LITELLM_SERVICE_API_KEY"
    assert vars_[0]["value"] == ""
    assert vars_[0]["commented"] is True
    assert "同一把受限 service key" in vars_[0]["description"]
    assert "前面的說明" in vars_[0]["description"]


def test_trailing_comment_after_active_value_goes_to_description() -> None:
    vars_ = _vars(_parse_env("# 【2】環境\n# 說明。\nFOO=bar  # 行尾註解\n"))
    assert vars_[0]["value"] == "bar"
    assert vars_[0]["description"] == "說明。 行尾註解"


def test_hash_without_preceding_whitespace_stays_in_value() -> None:
    vars_ = _vars(_parse_env("# 【2】環境\nFOO=bar#baz\n"))
    assert vars_[0]["value"] == "bar#baz"


def test_commented_value_with_trailing_comment_stays_a_variable() -> None:
    vars_ = _vars(_parse_env("# 【2】環境\n# 說明。\n# FOO=bar # 行尾註解\n"))
    assert vars_[0]["value"] == "bar"
    assert vars_[0]["commented"] is True
    assert "行尾註解" in vars_[0]["description"]


# ── 變更紀錄列出安全修復與撤回 ───────────────────────────────────────────────────


COMMITS = [
    "2026-09-15\tfeat: 新增功能",
    "2026-09-15\tfix: 修正錯誤",
    "2026-09-15\tsecurity: 全專案安全審查修復（授權、認證流程）",
    "2026-09-15\tsecurity(desktop): isolate renderer",
    "2026-09-16\trevert: 撤回某功能",
    "2026-09-16\trevert(frontend): 把列表表格名稱欄的圖示加回來",
    "2026-09-16\tchore: 雜事",
    "2026-09-16\t沒有前綴的 commit",
]


def test_changelog_en_lists_security_and_revert_categories() -> None:
    page = _changelog("en", COMMITS)
    assert "### Security" in page
    assert "全專案安全審查修復" in page
    assert "**desktop:** isolate renderer" in page
    assert "### Reverts" in page
    assert "撤回某功能" in page
    assert "**frontend:** 把列表表格名稱欄的圖示加回來" in page
    # 順序：安全與撤回在效能／文件之前
    assert page.index("### Security") < page.index("### Reverts")
    assert "### Maintenance" in page and "雜事" in page
    assert "沒有前綴的 commit" not in page


def test_changelog_zh_tw_lists_security_and_revert_categories() -> None:
    page = _changelog("zh-TW", COMMITS)
    assert "### 安全修復" in page
    assert "全專案安全審查修復" in page
    assert "### 撤回" in page
    assert "撤回某功能" in page
    assert "### 維護" in page


# ── 主程式路徑 ───────────────────────────────────────────────────────────────


def test_importing_generate_does_not_write_pages(tmp_path: Path) -> None:
    script_dir = tmp_path / "website" / "scripts"
    script_dir.mkdir(parents=True)
    shutil.copy(GENERATE, script_dir / "generate.mjs")
    (tmp_path / ".env.example").write_text("# 【1】必改\nFOO=bar\n", encoding="utf-8")
    _run_node(
        f"import {{ parseEnvText }} from {json.dumps((script_dir / 'generate.mjs').as_uri())}\n"
        "console.log(JSON.stringify(parseEnvText('# 【1】必改\\nFOO=bar\\n')))",
        cwd=tmp_path,
    )
    assert not (tmp_path / "website" / "operations" / "environment.md").exists()


def test_running_generate_as_main_produces_fixed_environment_page(
    tmp_path: Path,
) -> None:
    script_dir = tmp_path / "website" / "scripts"
    script_dir.mkdir(parents=True)
    shutil.copy(GENERATE, script_dir / "generate.mjs")
    (tmp_path / ".env.example").write_text(
        "# 【12】其他選填\n"
        "# Cloudflare Turnstile 機器人驗證。\n"
        "# ENABLE_SIGNUP=true 且非 local 環境時，兩個金鑰都是必填，否則 backend 會拒絕啟動。\n"
        "TURNSTILE_SITE_KEY=\n"
        "# LITELLM_SERVICE_API_KEY=  # 同一把受限 service key\n",
        encoding="utf-8",
    )
    node = shutil.which("node")
    assert node
    result = subprocess.run(
        [node, str(script_dir / "generate.mjs")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        cwd=str(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    page = (tmp_path / "website" / "operations" / "environment.md").read_text(
        encoding="utf-8"
    )
    assert page.count("`ENABLE_SIGNUP`") == 0
    assert "`TURNSTILE_SITE_KEY`" in page
    assert "兩個金鑰都是必填" in page
    assert "| `LITELLM_SERVICE_API_KEY` |  |" in page
    assert "同一把受限 service key" in page


def test_running_generate_via_symlinked_checkout_produces_pages(tmp_path: Path) -> None:
    # checkout 透過符號連結存取時，argv[1] 與 import.meta.url 的路徑不同；
    # 主程式守衛要比對解析過符號連結的路徑，否則靜默不產生任何頁面。
    real_root = tmp_path / "real"
    script_dir = real_root / "website" / "scripts"
    script_dir.mkdir(parents=True)
    shutil.copy(GENERATE, script_dir / "generate.mjs")
    (real_root / ".env.example").write_text("# 【1】必改\nFOO=bar\n", encoding="utf-8")
    link_root = tmp_path / "link"
    node = shutil.which("node")
    assert node
    # Windows 上用 junction 建立連結不需要管理員權限（symlink_to 會被拒絕）；
    # Node 在其他平台會把 'junction' 當一般符號連結處理。
    created = subprocess.run(
        [
            node,
            "-e",
            "require('node:fs').symlinkSync("
            + json.dumps(str(real_root))
            + ", "
            + json.dumps(str(link_root))
            + ", 'junction')",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    if created.returncode != 0:
        pytest.skip(f"無法建立符號連結：{created.stderr.strip()}")
    result = subprocess.run(
        [node, str(link_root / "website" / "scripts" / "generate.mjs")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        cwd=str(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    page = (real_root / "website" / "operations" / "environment.md").read_text(
        encoding="utf-8"
    )
    assert "`FOO`" in page


# ── 真實 .env.example 的內容約束 ─────────────────────────────────────────────
#
# 範本是新部署者的第一份文件：開頭步驟少了 LiteLLM 的 .env 或 --scale
# litellm=0，照做 compose 就直接中止；FRONTEND_HOST 預設 5173 在 compose 裡
# 只有靜態前端、沒有 /api 代理，信件連結與桌面端裝置登入都會失敗；SMTP 五個
# 值範本預設指本機 MailCatcher（1025、明文），正式環境要一起換成真正的郵件
# 伺服器；留空 SMTP_HOST 時平台不寄信，compose 不會補 MailCatcher 的預設值。


def _env_example_text() -> str:
    return (ROOT / ".env.example").read_text(encoding="utf-8")


def _active_values(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        match = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line.strip())
        if match:
            values[match.group(1)] = match.group(2).strip()
    return values


def test_env_example_header_copies_litellm_env_and_scales_it_out() -> None:
    header = _env_example_text().split("# 【1】必改", 1)[0]
    assert "cp vllm-service/litellm/.env.example vllm-service/litellm/.env" in header
    assert "docker compose up -d --build --scale litellm=0" in header
    assert "prepare-ai-stack.sh --start" in header


def test_env_example_frontend_host_points_at_nginx_entrypoint() -> None:
    values = _active_values(_env_example_text())
    assert values["FRONTEND_HOST"] == "http://localhost:8082"


def _compose_defaults() -> dict[str, str]:
    """docker-compose.yml 的 x-backend-env 裡 `${VAR:-預設}` 的預設值。"""
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    defaults: dict[str, str] = {}
    # SMTP_SSL 不在 x-backend-env 裡，靠 env_file 的 .env 值傳入後端。
    for name in ("SMTP_HOST", "SMTP_PORT", "SMTP_TLS", "EMAILS_FROM_EMAIL"):
        pattern = r"^\s*" + name + r": \$\{" + name + r":-([^}]*)\}"
        match = re.search(pattern, text, re.MULTILINE)
        assert match is not None, f"docker-compose.yml 找不到 {name} 的預設值"
        defaults[name] = match.group(1)
    return defaults


def _effective_value(
    values: dict[str, str], defaults: dict[str, str], name: str
) -> str:
    """compose 的 `${VAR:-預設}`：範本值非空時用範本值，否則用 compose 預設。"""
    value = values.get(name, "")
    return value if value != "" else defaults[name]


def test_env_example_smtp_resolves_to_local_mailcatcher_through_compose() -> None:
    values = _active_values(_env_example_text())
    defaults = _compose_defaults()
    assert _effective_value(values, defaults, "SMTP_HOST") == "mailcatcher"
    assert _effective_value(values, defaults, "SMTP_PORT") == "1025"
    assert _effective_value(values, defaults, "SMTP_TLS").lower() == "false"
    assert values["SMTP_SSL"].lower() == "false"
    assert _effective_value(values, defaults, "EMAILS_FROM_EMAIL") != ""


def test_env_example_documents_ssh_known_hosts_file_for_shared_deployments() -> None:
    text = _env_example_text()
    section = text.split("# 【10】", 1)[1].split("# 【11】", 1)[0]
    assert "# SSH_KNOWN_HOSTS_FILE=" in section
    assert "SSH_KNOWN_HOSTS_FILE" not in _active_values(section)
    assert "多主機部署" in section
    assert "不共用 /app/data" in section
    assert "必須指向同一個檔案" in section
