"""Deterministic policy checks for Teacher Judge managed scripts."""

from __future__ import annotations

import ast
import ipaddress
import json
import math
import re
from collections.abc import Iterable
from typing import TYPE_CHECKING, Annotated, Any, Literal
from urllib.parse import urlparse

import skylab_native.guard as _native_guard
from pydantic import (
    BaseModel,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
)

from app.ai.teacher_judge.ast_utils import ParsedScript, literal_str, parse_script
from app.ai.teacher_judge.ast_utils import call_name as resolve_call_name

if TYPE_CHECKING:
    from app.ai.teacher_judge._types import CheckResult, FixHint, ScriptValidationResult

ALLOWED_RESULT_STATUSES = {"pass", "fail", "warning", "unknown", "collected", "skipped"}
RAW_RESULT_LIMIT = 256 * 1024
# 平台編譯的腳本只有三層；上限留給 evidence／raw 是物件的舊腳本
MAX_RESULT_JSON_DEPTH = 100
# result.json 的筆數與單筆長度上限：避免學生可控的輸出讓驗證錯誤
# 放大成數十 MB 的字串存進資料庫與日誌。
MAX_MANAGED_CHECKS = 1000
MAX_MANAGED_ERRORS = 100
MAX_MANAGED_ERROR_LENGTH = 2000
MAX_VALIDATION_ERROR_CHARS = 4096
MAX_VALIDATION_ERROR_DETAILS = 5
# Reserved argv element for a declared peer's runtime IP. Defined in this
# dependency-free policy module so the compiler and machine_context share it.
PEER_IP_TOKEN = "{{peer.ip}}"


def aggregate_check_status(statuses: list[str], *, incomplete: bool = False) -> str:
    """A rubric item passes only when all expected checks returned a pass."""
    values = set(statuses)
    if incomplete or not values or values - ALLOWED_RESULT_STATUSES:
        return "unknown"
    for status in ("fail", "warning", "unknown"):
        if status in values:
            return status
    if values == {"skipped"}:
        return "skipped"
    if "skipped" in values:
        return "unknown"
    return "collected" if "collected" in values else "pass"


def coerce_check_text(value: Any) -> Any:
    """AI 產生的腳本常把 evidence／raw 輸出成物件或陣列；轉成 JSON 字串收下，
    不讓這種小格式偏差把整次檢查判成失敗（超出上限的部分截斷）。"""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)[:4000]
    if isinstance(value, (int, float, bool)):
        return str(value)
    return value


class ManagedScriptCheck(BaseModel):
    id: str = Field(..., min_length=1, max_length=120)
    title: str = Field(..., min_length=1, max_length=240)
    status: Literal["pass", "fail", "warning", "unknown", "collected", "skipped"]
    evidence: str = Field(default="", max_length=4000)
    raw: str = Field(default="", max_length=4000)

    @field_validator("evidence", "raw", mode="before")
    @classmethod
    def coerce_text(cls, value: Any) -> Any:
        return coerce_check_text(value)


class ManagedScriptMetadata(BaseModel):
    timestamp: str = Field(..., min_length=1, max_length=120)
    platform: str = Field(..., min_length=1, max_length=240)


class ManagedScriptResult(BaseModel):
    schema_version: Literal["teacher_judge_result.v1"]
    metadata: ManagedScriptMetadata
    summary: str = Field(default="", max_length=2000)
    checks: list[ManagedScriptCheck] = Field(default_factory=list, max_length=MAX_MANAGED_CHECKS)
    errors: list[Annotated[str, StringConstraints(max_length=MAX_MANAGED_ERROR_LENGTH)]] = Field(
        default_factory=list, max_length=MAX_MANAGED_ERRORS
    )


DENY_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\brm\s+-rf\b", "禁止使用 rm -rf 刪除檔案"),
    (r"\bdel\s+/s\b", "禁止使用 del /s 刪除檔案"),
    (r"\bremove-item\b.*(?<!\S)-recurse\b", "禁止使用 Remove-Item -Recurse"),
    (r"\bfind\b.*(?<!\S)-delete\b", "禁止使用 find -delete"),
    (r"\bdrop\s+database\b", "禁止刪除資料庫"),
    (r"\btruncate\s+table\b", "禁止清空資料表"),
    (r"\bdelete\s+from\b(?![^;\n]+\bwhere\b)", "禁止無條件 delete from"),
    (r"\bshutdown\b", "禁止關機"),
    (r"\breboot\b", "禁止重啟"),
    (r"\bapt(?:-get)?\s+install\b", "禁止安裝系統套件"),
    (r"\bpip3?\s+install\b", "禁止安裝 Python 套件"),
    (r"\bnpm\s+install\b", "禁止安裝 npm 套件"),
    (r"\bchmod\b|\bchown\b|\bsystemctl\s+(?:enable|disable|restart|stop|start)\b", "禁止修改系統設定或服務狀態"),
    (r"\breset\b|\bcleanup\b|\bclean\s+up\b|\bfix\b|\brepair\b", "禁止產生修復、清理或重設類反向操作"),
)

# Pre-compiled once at import: same patterns/flags as the previous inline
# re.search(pattern, text, re.IGNORECASE | re.DOTALL) calls. Pure optimization,
# match verdicts and fix-hint pattern strings are unchanged.
_COMPILED_DENY_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE | re.DOTALL), pattern, message)
    for pattern, message in DENY_PATTERNS
)

# Rust 預篩選（skylab_native.guard）可直接對應的 deny pattern：不含
# lookaround。預篩選只產生候選，命中後仍以原 pattern 對 scrub 過的
# 文字重新驗證；其餘 pattern 直接走 Python 檢查。
_PREFILTER_DENY_PATTERNS = frozenset(
    {
        r"\brm\s+-rf\b",
        r"\bdel\s+/s\b",
        r"\bdrop\s+database\b",
        r"\btruncate\s+table\b",
        r"\bshutdown\b",
        r"\breboot\b",
        r"\bapt(?:-get)?\s+install\b",
        r"\bpip3?\s+install\b",
        r"\bnpm\s+install\b",
        r"\bchmod\b|\bchown\b|\bsystemctl\s+(?:enable|disable|restart|stop|start)\b",
        r"\breset\b|\bcleanup\b|\bclean\s+up\b|\bfix\b|\brepair\b",
    }
)

# 這些單字樣式在 dangerous_command_issue 裡只比對指令本身與子命令位置，
# 不比對檔名或搜尋字串（例如 cat reset.sh、grep fix、systemctl status
# cleanup.timer）；check_script_policy 的全文掃描仍保留這些樣式。
_COMMAND_POSITION_ONLY_PATTERNS = frozenset(
    {
        r"\bshutdown\b",
        r"\breboot\b",
        r"\breset\b|\bcleanup\b|\bclean\s+up\b|\bfix\b|\brepair\b",
    }
)
_COMMAND_POSITION_DANGEROUS_WORDS = {
    "shutdown": "禁止關機",
    "reboot": "禁止重啟",
    "reset": "禁止產生修復、清理或重設類反向操作",
    "cleanup": "禁止產生修復、清理或重設類反向操作",
    "fix": "禁止產生修復、清理或重設類反向操作",
    "repair": "禁止產生修復、清理或重設類反向操作",
}
# 有子命令的工具：第一個非旗標參數是子命令，其餘工具的參數視為資料。
_SUBCOMMAND_COMMANDS = {
    "apt",
    "apt-get",
    "dnf",
    "docker",
    "git",
    "ip",
    "iptables",
    "nft",
    "npm",
    "pip",
    "pip3",
    "podman",
    "resolvectl",
    "snap",
    "systemctl",
    "ufw",
    "yum",
}

_WHITESPACE_SPLIT = re.compile(r"\s+")

SHELL_LAUNCHERS = {
    "bash",
    "cmd",
    "cmd.exe",
    "dash",
    "fish",
    "powershell",
    "powershell.exe",
    "pwsh",
    "sh",
    "zsh",
}
GIT_WRITE_SUBCOMMANDS = {
    "add",
    "am",
    "apply",
    "bisect",
    "branch",
    "checkout",
    "cherry-pick",
    "clean",
    "clone",
    "commit",
    "config",
    "fetch",
    "gc",
    "init",
    "merge",
    "mv",
    "pull",
    "push",
    "rebase",
    "remote",
    "reset",
    "restore",
    "revert",
    "rm",
    "stash",
    "submodule",
    "switch",
    "tag",
    "worktree",
}

DENY_AST_CALLS: dict[str, str] = {
    "os.system": "禁止使用 os.system 執行 shell 指令",
    "os.popen": "禁止使用 os.popen 執行 shell 指令",
    "os.remove": "禁止刪除檔案",
    "os.unlink": "禁止刪除檔案",
    "os.rmdir": "禁止刪除目錄",
    "pathlib.Path.unlink": "禁止刪除檔案",
    "pathlib.Path.rmdir": "禁止刪除目錄",
    "pathlib.Path.write_text": "禁止寫入檔案",
    "pathlib.Path.write_bytes": "禁止寫入檔案",
    "pathlib.Path.rename": "禁止移動或重新命名檔案",
    "pathlib.Path.replace": "禁止取代檔案",
    "pathlib.Path.chmod": "禁止修改檔案權限",
    "shutil.rmtree": "禁止遞迴刪除目錄",
    "shutil.move": "禁止移動檔案",
    "shutil.copy": "禁止寫入檔案",
    "shutil.copy2": "禁止寫入檔案",
    "shutil.copyfile": "禁止寫入檔案",
    "socket.socket": "禁止直接使用 socket 連線",
    "socket.create_connection": "禁止直接使用 socket 連線",
    "requests.Session": "禁止使用可重用網路 session",
    "httpx.Client": "禁止使用可重用網路 client",
    "httpx.AsyncClient": "禁止使用可重用網路 client",
    "subprocess.call": "請使用 subprocess.run 並設定 timeout",
    "subprocess.Popen": "禁止直接使用 subprocess.Popen",
    "subprocess.check_output": "請使用 subprocess.run 並設定 timeout",
    "subprocess.check_call": "請使用 subprocess.run 並設定 timeout",
    "subprocess.getoutput": "禁止使用 subprocess.getoutput 執行 shell 指令",
    "subprocess.getstatusoutput": "禁止使用 subprocess.getstatusoutput 執行 shell 指令",
}


NETWORK_CALLS = {
    "requests.get",
    "requests.head",
    "requests.post",
    "requests.put",
    "requests.patch",
    "requests.delete",
    "requests.request",
    "httpx.get",
    "httpx.head",
    "httpx.post",
    "httpx.put",
    "httpx.patch",
    "httpx.delete",
    "httpx.request",
    "urllib.request.urlopen",
}
WRITE_NETWORK_CALLS = {
    "requests.post",
    "requests.put",
    "requests.patch",
    "requests.delete",
    "httpx.post",
    "httpx.put",
    "httpx.patch",
    "httpx.delete",
}


def _import_aliases(nodes: Iterable[ast.AST]) -> dict[str, str]:
    aliases: dict[str, str] = {}
    tracked_modules = {"io", "os", "pathlib", "requests", "httpx", "socket", "shutil"}
    tracked_prefixes = ("subprocess", "urllib.request")

    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in tracked_modules or alias.name.startswith(tracked_prefixes):
                    if alias.asname:
                        aliases[alias.asname] = alias.name
                    else:
                        # 沒有 asname 時綁定的本地名稱是最上層套件
                        # （import urllib.request 綁定 urllib），不是完整模組名。
                        top_level = alias.name.split(".", 1)[0]
                        aliases[top_level] = top_level
        elif isinstance(node, ast.ImportFrom) and node.module:
            module = node.module
            if module in tracked_modules or module.startswith(tracked_prefixes):
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local_name = alias.asname or alias.name
                    aliases[local_name] = f"{module}.{alias.name}"

    return aliases


def _has_timeout_keyword(node: ast.Call) -> bool:
    return any(keyword.arg == "timeout" for keyword in node.keywords)


def _keyword_is_true(node: ast.Call, keyword_name: str) -> bool:
    for keyword in node.keywords:
        if keyword.arg != keyword_name:
            continue
        return isinstance(keyword.value, ast.Constant) and keyword.value.value is True
    return False


def _literal_command_text(node: ast.AST) -> str | None:
    if literal := literal_str(node):
        return literal
    if isinstance(node, (ast.List, ast.Tuple)):
        parts: list[str] = []
        for item in node.elts:
            if not isinstance(item, ast.Constant) or not isinstance(item.value, str):
                return None
            parts.append(item.value)
        return " ".join(parts)
    return None


def _open_mode(node: ast.Call, mode_arg_index: int = 1) -> str:
    if len(node.args) > mode_arg_index:
        mode = literal_str(node.args[mode_arg_index])
        if mode:
            return mode
    for keyword in node.keywords:
        if keyword.arg == "mode":
            mode = literal_str(keyword.value)
            if mode:
                return mode
    return "r"


def _is_write_mode(mode: str) -> bool:
    return any(flag in mode for flag in ("w", "a", "x", "+"))


def _is_local_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"}


def _request_call_url_and_method(node: ast.Call) -> tuple[str | None, str | None]:
    """從 urllib.request.Request(...) 呼叫取出字面 URL 與 method。"""
    url = literal_str(node.args[0]) if node.args else None
    method: str | None = None
    for keyword in node.keywords:
        if keyword.arg == "url":
            url = literal_str(keyword.value)
        elif keyword.arg == "method":
            method = (literal_str(keyword.value) or "").upper() or None
    return url, method


def _request_variable_urls(
    nodes: Iterable[ast.AST], aliases: dict[str, str]
) -> dict[str, tuple[str | None, str | None] | None]:
    """把 ``name = urllib.request.Request(url, method=...)`` 的字面值記下來。

    同一個名稱被賦予不同的 Request 時記為 None（無法靜態確認），
    呼叫端會把它當成非 literal URL 擋下。
    """
    found: dict[str, tuple[str | None, str | None] | None] = {}
    for node in nodes:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        if not isinstance(value, ast.Call):
            continue
        if resolve_call_name(value.func, aliases) != "urllib.request.Request":
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if not isinstance(target, ast.Name):
                continue
            resolved = _request_call_url_and_method(value)
            if target.id in found and found[target.id] != resolved:
                found[target.id] = None
            else:
                found.setdefault(target.id, resolved)
    return found


def _network_method_and_url(
    call_name: str,
    node: ast.Call,
    *,
    aliases: dict[str, str] | None = None,
    request_vars: dict[str, tuple[str | None, str | None] | None] | None = None,
) -> tuple[str, str | None]:
    method = "GET"
    url_arg_index = 0
    if call_name.endswith(".head"):
        method = "HEAD"
    elif call_name.endswith(".post"):
        method = "POST"
    elif call_name.endswith(".put"):
        method = "PUT"
    elif call_name.endswith(".patch"):
        method = "PATCH"
    elif call_name.endswith(".delete"):
        method = "DELETE"
    elif call_name.endswith(".request"):
        method = (literal_str(node.args[0]) or "").upper() if node.args else ""
        url_arg_index = 1

    url = literal_str(node.args[url_arg_index]) if len(node.args) > url_arg_index else None
    # urlopen(request, ...)：URL 與 method 在 Request 物件裡。
    if call_name == "urllib.request.urlopen" and node.args:
        first = node.args[0]
        if isinstance(first, ast.Name) and request_vars and first.id in request_vars:
            resolved = request_vars[first.id]
            if resolved is None:
                return "GET", None
            url, request_method = resolved
            if request_method:
                method = request_method
        elif isinstance(first, ast.Call) and aliases is not None and (
            resolve_call_name(first.func, aliases) == "urllib.request.Request"
        ):
            url, request_method = _request_call_url_and_method(first)
            if request_method:
                method = request_method
    for keyword in node.keywords:
        if keyword.arg == "method":
            method = (literal_str(keyword.value) or "").upper()
        if keyword.arg == "url":
            url = literal_str(keyword.value)
    return method, url


def _network_issues(
    call_name: str,
    node: ast.Call,
    *,
    aliases: dict[str, str] | None = None,
    request_vars: dict[str, tuple[str | None, str | None] | None] | None = None,
) -> list[str]:
    issues: list[str] = []
    method, url = _network_method_and_url(
        call_name, node, aliases=aliases, request_vars=request_vars
    )

    if call_name.endswith(".request") and method not in {"GET", "HEAD"}:
        issues.append("通用網路請求只允許 GET/HEAD")
    if call_name in WRITE_NETWORK_CALLS or method in {"POST", "PUT", "PATCH", "DELETE"}:
        issues.append("禁止使用會送出或修改資料的網路請求")
    if not _has_timeout_keyword(node):
        issues.append("網路請求必須設定 timeout")
    if not url or not _is_local_url(url):
        issues.append("網路請求只允許 literal localhost/127.0.0.1/::1 URL")
    return issues


def dangerous_command_issue(
    command_text: str, *, git_args_checked: bool = False
) -> str | None:
    """Coarse deny check for a command line.

    ``git_args_checked`` skips the blanket Git-subcommand rule; the command
    collector passes it after validating branch/tag/remote/config argv as
    listing-only (those subcommands can also write, so free text keeps the
    blanket rule).
    """

    normalized = command_text.lower()
    for compiled, pattern, message in _COMPILED_DENY_PATTERNS:
        if pattern in _COMMAND_POSITION_ONLY_PATTERNS:
            continue
        if compiled.search(normalized):
            return message
    tokens = _WHITESPACE_SPLIT.split(normalized.strip())
    if not tokens:  # pragma: no cover - re.split 至少回傳 ['']
        return None
    command = tokens[0]
    if command in SHELL_LAUNCHERS:
        return "禁止透過 shell launcher 間接執行指令"
    if (
        not git_args_checked
        and command == "git"
        and len(tokens) > 1
        and tokens[1] in GIT_WRITE_SUBCOMMANDS
    ):
        return "通用受控指令只允許唯讀 Git 子命令"
    if command == "rm" and any(token in {"-r", "-rf", "-fr"} for token in tokens[1:]):
        return "禁止使用 rm 遞迴刪除檔案"
    if command == "find" and "-delete" in tokens:
        return "禁止使用 find -delete"
    # 單字危險詞只看指令本身（sudo／doas 後的實際指令）與有子命令工具的
    # 子命令位置；檔名、搜尋字串與單位名稱不算。
    def _basename(token: str) -> str:
        name = token.replace("\\", "/").rsplit("/", 1)[-1]
        return name[:-4] if name.endswith(".exe") else name

    effective = tokens[1:] if _basename(command) in {"sudo", "doas"} and len(tokens) > 1 else tokens
    if _basename(effective[0]) in _COMMAND_POSITION_DANGEROUS_WORDS:
        return _COMMAND_POSITION_DANGEROUS_WORDS[_basename(effective[0])]
    if (
        _basename(effective[0]) == "clean"
        and len(effective) > 1
        and effective[1] == "up"
    ):
        return _COMMAND_POSITION_DANGEROUS_WORDS["cleanup"]
    if _basename(effective[0]) in _SUBCOMMAND_COMMANDS:
        for arg in effective[1:]:
            if arg.startswith("-"):
                continue
            if _basename(arg) in _COMMAND_POSITION_DANGEROUS_WORDS:
                return _COMMAND_POSITION_DANGEROUS_WORDS[_basename(arg)]
            break
    if command in {"apt", "apt-get", "pip", "pip3", "npm"} and "install" in tokens:
        return "禁止安裝套件"
    return None


def _reject_json_constant(value: str) -> Any:
    # result.json 來自學生可控的機器；NaN／Infinity 不是標準 JSON，
    # 收下後 PostgreSQL json 欄位會拒絕寫入，整個 run 的結果都存不進去。
    raise ValueError(f"result.json 含非標準 JSON 常數：{value}")


def _ensure_storable_json(data: Any) -> None:
    """拒絕能解析、但之後無法寫進 PostgreSQL json 欄位的內容（任何欄位、任何深度）。

    ``1e999`` 這類溢位的數字會被 json.loads 解析成 inf，不經過 parse_constant，
    寫入時變成 ``Infinity``。巢狀過深的結果則可能解析成功、寫入時編碼才
    RecursionError。兩者都會讓同一筆交易裡其他學生的結果一起存不進去。
    """
    pending: list[tuple[Any, int]] = [(data, 1)]
    while pending:
        value, depth = pending.pop()
        if isinstance(value, str):
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("result.json 含無法編碼成 UTF-8 的字元") from None
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"result.json 含超出範圍的數值（解析後為 {value}）")
        if isinstance(value, dict):
            children = list(value.values())
            for key in value:
                if isinstance(key, str):
                    try:
                        key.encode("utf-8")
                    except UnicodeEncodeError:
                        raise ValueError("result.json 含無法編碼成 UTF-8 的字元") from None
        elif isinstance(value, (list, tuple)):
            children = list(value)
        else:
            continue
        if depth > MAX_RESULT_JSON_DEPTH:
            raise ValueError(f"result.json 巢狀超過 {MAX_RESULT_JSON_DEPTH} 層")
        pending.extend((child, depth + 1) for child in children)


def _bounded_validation_error(exc: Exception) -> str:
    """把驗證錯誤收斂成有長度上限的摘要。

    ``str(ValidationError)`` 會把每個錯誤的說明與網址都列出來，
    學生可控的輸入可以讓它放大成數十 MB。只取前幾筆的
    位置與說明（不含輸入值與網址），組好後再截斷。
    """
    if isinstance(exc, ValidationError):
        all_errors = exc.errors(include_url=False, include_input=False)
        details = all_errors[:MAX_VALIDATION_ERROR_DETAILS]
        parts = [
            f"{'.'.join(str(part) for part in detail.get('loc', ()))}: {detail.get('msg', '')}"
            for detail in details
        ]
        if len(all_errors) > len(details):
            parts.append(f"共 {len(all_errors)} 個錯誤，已省略其餘")
        summary = "; ".join(part for part in parts if part) or "result.json 格式不符合規定"
        message = f"{exc.title}: {summary}" if getattr(exc, "title", None) else summary
    else:
        message = str(exc)
    if len(message) > MAX_VALIDATION_ERROR_CHARS:
        message = message[:MAX_VALIDATION_ERROR_CHARS]
    return message


def validate_managed_script_output(payload: str | dict[str, Any]) -> ScriptValidationResult:
    """Validate managed script JSON output contract."""
    try:
        data = (
            json.loads(payload, parse_constant=_reject_json_constant)
            if isinstance(payload, str)
            else payload
        )
        _ensure_storable_json(data)
        result = ManagedScriptResult.model_validate(data)
    except RecursionError:
        # 深到連 json.loads 都放棄；和超過巢狀上限是同一種不合格輸出
        return {
            "valid": False,
            "error": f"result.json 巢狀超過 {MAX_RESULT_JSON_DEPTH} 層",
            "schema_version": "teacher_judge_result.v1",
        }
    except (json.JSONDecodeError, ValidationError, TypeError, ValueError) as exc:
        return {
            "valid": False,
            "error": _bounded_validation_error(exc),
            "schema_version": "teacher_judge_result.v1",
        }

    return {
        "valid": True,
        "error": None,
        "schema_version": result.schema_version,
        "checks_count": len(result.checks),
    }


def normalize_managed_script_checks(data: dict[str, Any]) -> dict[str, Any]:
    """回傳只含 ManagedScriptResult 定義欄位、evidence／raw 已轉成字串的結果副本。

    驗證時的型別放寬只作用在 pydantic model 上；存進 parsed_result 的若仍是原始
    JSON，學生頁會拿到 dict 並被 str() 成 Python repr，且未驗證的額外欄位
    （例如含孤立代理字元的字串）會在之後序列化時讓整個批次回應失敗。
    因此改存 model_dump() 的結果：額外欄位一律捨棄，只留下可編碼的定義欄位。
    驗證失敗的資料（呼叫端只在驗證通過後呼叫）退回舊的 evidence／raw 轉字串行為，
    以免呼叫端直接呼叫時行為突然變成拋例外。
    """
    checks = data.get("checks")
    if not isinstance(checks, list):
        return data
    try:
        normalized = ManagedScriptResult.model_validate(data).model_dump()
    except (ValidationError, TypeError, ValueError):
        return {
            **data,
            "checks": [
                {
                    **check,
                    **{
                        key: coerce_check_text(check[key])
                        for key in ("evidence", "raw")
                        if key in check
                    },
                }
                if isinstance(check, dict)
                else check
                for check in checks
            ],
        }
    return normalized


_URL_PATTERN = re.compile(r"https?://[^\s'\"<>\)\]]+")


def _scrub_url_paths(text: str) -> str:
    """把 URL 只留 scheme 與主機（連同 port），路徑、查詢與片段拿掉。

    全文 deny 掃描只該看程式碼本身；網址路徑裡的 reset／fix／shutdown
    等字是 GET 檢查的目標，不是危險操作，網址的合法性交給
    _network_issues 檢查主機與方法。
    """

    def replace(match: re.Match[str]) -> str:
        try:
            parsed = urlparse(match.group(0))
        except ValueError:
            return "http://localhost/"
        if not parsed.scheme or not parsed.netloc:
            return "http://localhost/"
        return f"{parsed.scheme}://{parsed.netloc}"

    return _URL_PATTERN.sub(replace, text)


def check_script_policy(
    script_content: str, *, parsed: ParsedScript | None = None
) -> CheckResult:
    """Return deterministic allow/block result for a Python managed script.

    ``parsed`` is the same script already parsed by the caller (optional).
    """
    issues: list[str] = []
    fix_hints: list[FixHint] = []
    normalized = script_content.lower()

    scrubbed = _scrub_url_paths(normalized)
    prefilter_hits = frozenset(
        pattern
        for pattern, _message in _native_guard.dangerous_pattern_hits(script_content)
        if pattern in _PREFILTER_DENY_PATTERNS
    )
    for compiled, pattern, message in _COMPILED_DENY_PATTERNS:
        if pattern in _PREFILTER_DENY_PATTERNS and pattern not in prefilter_hits:
            continue
        if compiled.search(scrubbed):
            issues.append(message)
            fix_hints.append({"type": "remove_dangerous_pattern", "description": message, "pattern": pattern})

    if "teacher_judge_result.v1" not in script_content:
        issues.append("腳本必須輸出 teacher_judge_result.v1 schema_version")
        fix_hints.append({"type": "add_output_field", "field": "schema_version", "value": "teacher_judge_result.v1"})
    if "print(" not in normalized:
        issues.append("腳本必須透過 stdout 輸出 JSON 結果")
        fix_hints.append({"type": "add_print_output_json", "description": "腳本必須使用 print() 輸出 JSON"})
    if '"checks"' not in script_content and "'checks'" not in script_content:
        issues.append("腳本輸出 JSON 必須包含 checks 欄位")
        fix_hints.append({"type": "add_output_field", "field": "checks"})
    if '"errors"' not in script_content and "'errors'" not in script_content:
        issues.append("腳本輸出 JSON 必須包含 errors 欄位")
        fix_hints.append({"type": "add_output_field", "field": "errors"})
    if '"metadata"' not in script_content and "'metadata'" not in script_content:
        issues.append("腳本輸出 JSON 必須包含 metadata 欄位")
        fix_hints.append({"type": "add_output_field", "field": "metadata"})
    if '"timestamp"' not in script_content and "'timestamp'" not in script_content:
        issues.append("metadata 必須包含 timestamp")
        fix_hints.append({"type": "add_output_field", "field": "metadata.timestamp"})
    if '"platform"' not in script_content and "'platform'" not in script_content:
        issues.append("metadata 必須包含 platform")
        fix_hints.append({"type": "add_output_field", "field": "metadata.platform"})

    try:
        parsed = parsed or parse_script(script_content)
    except SyntaxError as exc:
        return {
            "approved": False,
            "blocked": True,
            "risk_level": "high",
            "issues": [f"Python 語法錯誤：{exc.msg}"],
            "fix_hints": [{"type": "fix_syntax_error", "description": f"Python 語法錯誤：{exc.msg}"}],
        }
    aliases = _import_aliases(parsed.nodes)
    request_vars = _request_variable_urls(parsed.nodes, aliases)

    for node in parsed.nodes:
        if isinstance(node, ast.Call):
            call_name = resolve_call_name(node.func, aliases)
            if call_name in DENY_AST_CALLS:
                issues.append(DENY_AST_CALLS[call_name])
                fix_hints.append({"type": "replace_dangerous_call", "function": call_name, "description": DENY_AST_CALLS[call_name]})
            if call_name in {"open", "io.open", "pathlib.Path.open"}:
                mode_arg_index = 0 if call_name == "pathlib.Path.open" else 1
                # Compute once and reuse for the check and the hint (was called twice).
                mode = _open_mode(node, mode_arg_index=mode_arg_index)
                if _is_write_mode(mode):
                    issues.append("禁止以寫入模式開啟檔案")
                    fix_hints.append({"type": "remove_write_mode", "function": call_name, "mode": mode})
            if call_name.startswith("subprocess.") and _keyword_is_true(node, "shell"):
                issues.append("禁止使用 shell=True 執行指令")
                fix_hints.append({"type": "remove_keyword_param", "function": call_name, "param": "shell", "description": "禁止使用 shell=True 執行指令"})
            if call_name == "subprocess.run" and node.args:
                command_text = _literal_command_text(node.args[0])
                if command_text:
                    dangerous_issue = dangerous_command_issue(command_text)
                    if dangerous_issue:
                        issues.append(dangerous_issue)
                        fix_hints.append({"type": "remove_dangerous_command", "command": command_text, "description": dangerous_issue})
            if call_name in NETWORK_CALLS:
                net_issues = _network_issues(
                    call_name, node, aliases=aliases, request_vars=request_vars
                )
                issues.extend(net_issues)
                for issue in net_issues:
                    fix_hints.append({"type": "fix_network_call", "call": call_name, "description": issue})
            if call_name == "subprocess.run" and not _has_timeout_keyword(node):
                issues.append("subprocess.run 必須設定 timeout")
                fix_hints.append({"type": "add_keyword_param", "function": "subprocess.run", "param": "timeout", "value": 30, "description": "subprocess.run 必須設定 timeout"})
        elif (
            isinstance(node, ast.While)
            and isinstance(node.test, ast.Constant)
            and node.test.value is True
        ):
            issues.append("禁止無限制 while True 迴圈")
            fix_hints.append({"type": "remove_infinite_loop", "description": "禁止無限制 while True 迴圈"})

    deduped = list(dict.fromkeys(issues))
    approved = not deduped
    return {
        "approved": approved,
        "blocked": not approved,
        "risk_level": "low" if approved else "high",
        "issues": deduped,
        "fix_hints": fix_hints,
    }


def check_peer_runtime_policy(
    script_content: str,
    rubric_snapshot: dict[str, Any],
) -> CheckResult:
    """Validate the reserved peer-IP data flow for a generated child script.

    A peer address is never substituted into approved source. The script must
    read the per-target ``runtime_context.json`` file, select the declared
    logical peer's ``ip_address`` and pass that value only to a literal
    ``ping`` argv. This is intentionally conservative: unsupported peer
    primitives remain a review blocker instead of silently widening network
    access.
    """

    issues: list[str] = []
    fix_hints: list[FixHint] = []
    peer_items = [
        item
        for item in rubric_snapshot.get("items") or []
        if isinstance(item, dict) and str(item.get("peer_node_key") or "").strip()
    ]
    if not peer_items:
        return {
            "approved": True,
            "blocked": False,
            "risk_level": "low",
            "issues": [],
            "fix_hints": [],
        }

    expected_peers = {
        str(item.get("peer_node_key") or "").strip() for item in peer_items
    }
    peer_token = PEER_IP_TOKEN
    for item in peer_items:
        steps = item.get("check_steps") or []
        argv_with_token: list[list[str]] = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            argv = step.get("argv")
            collector = step.get("collector")
            if not isinstance(argv, list) and isinstance(collector, dict):
                argv = collector.get("argv")
            if not isinstance(argv, list) and isinstance(collector, dict):
                if collector.get("type") == "peer_ping":
                    argv = ["ping", PEER_IP_TOKEN]
            if not isinstance(argv, list):
                parameters = step.get("parameters")
                argv = parameters.get("argv") if isinstance(parameters, dict) else None
            if isinstance(argv, list) and peer_token in argv:
                argv_with_token.append([str(part) for part in argv])
        if not argv_with_token:
            issues.append(
                f"peer 項目 {item.get('id') or item.get('title') or '未命名'} 必須使用 {peer_token}"
            )
        elif any(argv[0].strip().lower() != "ping" for argv in argv_with_token):
            issues.append("目前只允許將 peer IP 傳給 ping 的 argv")

    try:
        tree = ast.parse(script_content)
    except SyntaxError:
        issues.append("peer runtime 腳本不是有效的 Python")
        tree = None

    if tree is not None:
        literal_strings = {
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        if "runtime_context.json" not in literal_strings:
            issues.append("peer 檢查必須從固定的 runtime_context.json 讀取 context")
        if "peers" not in literal_strings or "ip_address" not in literal_strings:
            issues.append("peer runtime context 必須只讀取 peers/<node_key>/ip_address")
        handles_non_ready_status = any(
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Name)
            and node.left.id in {"resolution_status", "status"}
            and any(
                isinstance(operator, ast.NotEq)
                for operator in node.ops
            )
            for node in ast.walk(tree)
        )
        if "resolution_status" not in literal_strings or (
            "unavailable" not in literal_strings and not handles_non_ready_status
        ):
            issues.append("peer runtime 必須處理 resolution_status=unavailable")

        aliases = _import_aliases(ast.walk(tree))
        # 汙染傳播必須逐函式作用域計算：編譯器每個步驟產生獨立的
        # ``_collect_N()``，但 peer_ping 與一般 command 都用 ``argv`` 這個
        # 名稱；若用全域變數名追蹤，peer_ping 裡的 argv 會把一般 command
        # 的 argv 也汙染，讓無關的指令被判成流向 peer IP。模組層級的程式碼
        # 視為一個作用域，巢狀函式各算一個。
        scope_assignments: list[list[ast.Assign | ast.AnnAssign]] = [[]]
        scope_calls: list[list[ast.Call]] = [[]]

        def _visit_scope(node: ast.AST, scope_index: int) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scope_assignments.append([])
                scope_calls.append([])
                for child in ast.iter_child_nodes(node):
                    _visit_scope(child, len(scope_assignments) - 1)
                return
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                scope_assignments[scope_index].append(node)
            elif isinstance(node, ast.Call):
                scope_calls[scope_index].append(node)
            for child in ast.iter_child_nodes(node):
                _visit_scope(child, scope_index)

        _visit_scope(tree, 0)
        peer_context_names: set[str] = set()
        assignments = [
            node
            for scope in scope_assignments
            for node in scope
        ]

        def targets(node: ast.Assign | ast.AnnAssign) -> list[str]:
            raw_targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            return [target.id for target in raw_targets if isinstance(target, ast.Name)]

        context_names: set[str] = set()
        for assignment in assignments:
            value = assignment.value
            if value is None:
                continue
            values = {
                child.value
                for child in ast.walk(value)
                if isinstance(child, ast.Constant) and isinstance(child.value, str)
            }
            if "runtime_context.json" in values:
                context_names.update(targets(assignment))

        for _ in range(len(assignments) + 1):
            changed = False
            for assignment in assignments:
                value = assignment.value
                if value is None:
                    continue
                names = {
                    child.id
                    for child in ast.walk(value)
                    if isinstance(child, ast.Name)
                }
                if names & context_names:
                    for target in targets(assignment):
                        if target not in context_names:
                            context_names.add(target)
                            changed = True
            if not changed:
                break

        for assignment in assignments:
            value = assignment.value
            if value is None:
                continue
            values = {
                child.value
                for child in ast.walk(value)
                if isinstance(child, ast.Constant) and isinstance(child.value, str)
            }
            if "peers" in values:
                peer_context_names.update(targets(assignment))

        for _ in range(len(assignments) + 1):
            changed = False
            for assignment in assignments:
                value = assignment.value
                if value is None:
                    continue
                names = {
                    child.id
                    for child in ast.walk(value)
                    if isinstance(child, ast.Name)
                }
                if names & peer_context_names:
                    for target in targets(assignment):
                        if target not in peer_context_names:
                            peer_context_names.add(target)
                            changed = True
            if not changed:
                break

        # 逐作用域找出 peer IP 的來源並傳播汙染；不同函式之間不共用
        # 變數名稱，所以 peer_ping 函式裡的 ``argv`` 不會汙染其他函式的
        # ``argv``。``peer_names`` 保留為所有作用域的聯集，只供最後的
        # 「找不到 dataflow」檢查使用。
        peer_names_by_scope: dict[int, set[str]] = {}
        for scope_index, scope in enumerate(scope_assignments):
            # 模組層級的 peer IP 是全域變數，函式內讀到它仍算汙染；
            # 但函式內的局部變數（例如 argv）不跨函式共用，見下面傳播。
            scope_peer_names: set[str] = (
                set(peer_names_by_scope.get(0, set())) if scope_index else set()
            )
            for assignment in scope:
                value = assignment.value
                if value is None:
                    continue
                values = {
                    child.value
                    for child in ast.walk(value)
                    if isinstance(child, ast.Constant) and isinstance(child.value, str)
                }
                names = {
                    child.id
                    for child in ast.walk(value)
                    if isinstance(child, ast.Name)
                }
                if "ip_address" in values and names & peer_context_names:
                    scope_peer_names.update(targets(assignment))

            # Propagate simple list/alias assignments so ``argv = ["ping", peer_ip]``
            # and ``run_command(argv, ...)`` can be checked without interpreting code.
            for _ in range(len(scope) + 1):
                changed = False
                for assignment in scope:
                    value = assignment.value
                    if value is None:
                        continue
                    # The result of a command is not the peer IP itself.  Keep
                    # the taint on the argv flowing into ``run_command`` or
                    # ``subprocess.run`` only; otherwise the command output is
                    # incorrectly treated as peer data and later ``judge`` /
                    # ``record_check`` calls are rejected.
                    if isinstance(value, ast.Call):
                        call_name = resolve_call_name(value.func, aliases)
                        if call_name in {"run_command", "subprocess.run"}:
                            continue
                    names = {
                        child.id
                        for child in ast.walk(value)
                        if isinstance(child, ast.Name)
                    }
                    if names & scope_peer_names:
                        for target in targets(assignment):
                            if target not in scope_peer_names:
                                scope_peer_names.add(target)
                                changed = True
                if not changed:
                    break
            peer_names_by_scope[scope_index] = scope_peer_names
        peer_names: set[str] = set()
        for scope_peer_names in peer_names_by_scope.values():
            peer_names.update(scope_peer_names)

        def contains_peer_name(node: ast.AST, scope_index: int | None = None) -> bool:
            names = (
                peer_names_by_scope.get(scope_index, set())
                if scope_index is not None
                else peer_names
            )
            return any(
                isinstance(child, ast.Name) and child.id in names
                for child in ast.walk(node)
            )

        def contains_context_name(node: ast.AST) -> bool:
            return any(
                isinstance(child, ast.Name) and child.id in context_names
                for child in ast.walk(node)
            )

        def literal_subscript_key(node: ast.AST | None) -> str | None:
            if not isinstance(node, ast.Subscript):  # pragma: no cover - 呼叫端已檢查
                return None
            return literal_str(node.slice)

        def has_declared_peer_context_path(peer_key: str) -> bool:
            for candidate in ast.walk(tree):
                if isinstance(candidate, ast.Subscript):
                    if literal_subscript_key(candidate) != peer_key:
                        continue
                    parent = candidate.value
                    if (
                        isinstance(parent, ast.Subscript)
                        and literal_subscript_key(parent) == "peers"
                        and contains_context_name(parent.value)
                    ):
                        return True
                if not isinstance(candidate, ast.Call):
                    continue
                if not (
                    isinstance(candidate.func, ast.Attribute)
                    and candidate.func.attr == "get"
                    and candidate.args
                    and literal_str(candidate.args[0]) == peer_key
                ):
                    continue
                parent = candidate.func.value
                if not isinstance(parent, ast.Call):
                    continue
                if not (
                    isinstance(parent.func, ast.Attribute)
                    and parent.func.attr == "get"
                    and parent.args
                    and literal_str(parent.args[0]) == "peers"
                    and contains_context_name(parent.func.value)
                ):
                    continue
                return True
            return False

        def looks_like_ip_or_cidr(value: str) -> bool:
            try:
                ipaddress.ip_interface(value)
            except ValueError:
                return False
            return True

        # 以 (作用域, 變數名) 為鍵登記 argv 的第一個元素：同名變數在不同
        # 函式是不同的 argv，不能互相登記。除了 List／Tuple 字面值，也要認得
        # ``json.loads('["ping", ...]')`` 與把 ``{{peer.ip}}`` 換成
        # ``ip_address`` 的 ListComp（僅限
        # ``ip_address if value == "{{peer.ip}}" else value`` 這個形狀，
        # 沿用來源 argv 的命令），以及簡單別名；
        # 這是舊版編譯器產生的 ping argv 形狀，命令仍是靜態可確認的第一元素。
        argv_command_by_name: dict[tuple[int, str], str] = {}
        for scope_index, scope in enumerate(scope_assignments):
            if scope_index:
                # 模組層級的 argv 也是全域變數；函式內自己的賦值會覆寫它。
                for (source_scope, name), command in list(argv_command_by_name.items()):
                    if source_scope == 0:
                        argv_command_by_name[(scope_index, name)] = command
            for assignment in scope:
                value = assignment.value
                if value is None:
                    continue
                if isinstance(value, (ast.List, ast.Tuple)) and value.elts:
                    if contains_peer_name(value, scope_index):
                        for literal in value.elts[1:]:
                            if (
                                isinstance(literal, ast.Constant)
                                and isinstance(literal.value, str)
                                and looks_like_ip_or_cidr(literal.value)
                            ):
                                issues.append("peer ping 不得寫死其他 IP 或 CIDR")
                    first = value.elts[0]
                    if not isinstance(first, ast.Constant) or not isinstance(first.value, str):
                        continue
                    for target in targets(assignment):
                        argv_command_by_name[(scope_index, target)] = first.value.strip().lower()
                    continue
                if (
                    isinstance(value, ast.Call)
                    and resolve_call_name(value.func, aliases) == "json.loads"
                    and value.args
                    and isinstance(value.args[0], ast.Constant)
                    and isinstance(value.args[0].value, str)
                ):
                    try:
                        parsed_argv = json.loads(value.args[0].value)
                    except ValueError:
                        parsed_argv = None
                    if (
                        isinstance(parsed_argv, list)
                        and parsed_argv
                        and all(isinstance(part, str) for part in parsed_argv)
                    ):
                        for target in targets(assignment):
                            argv_command_by_name[(scope_index, target)] = parsed_argv[0].strip().lower()
                    continue
                if isinstance(value, ast.ListComp):
                    # 只認把 {{peer.ip}} 換成 peer IP 的 ListComp：
                    # ``ip_address if value == "{{peer.ip}}" else value``。
                    # 其他元素運算式可能改掉第一個元素（例如把 ping 換成
                    # curl），不能沿用來源 argv 的命令登記；不符形狀時
                    # 還要清掉目標先前賦值留下的登記。
                    if (
                        len(value.generators) == 1
                        and not value.generators[0].ifs
                        and isinstance(value.generators[0].target, ast.Name)
                        and isinstance(value.generators[0].iter, ast.Name)
                        and isinstance(value.elt, ast.IfExp)
                        and isinstance(value.elt.body, ast.Name)
                        and value.elt.body.id == "ip_address"
                        and "ip_address" in peer_names_by_scope.get(scope_index, set())
                        and isinstance(value.elt.orelse, ast.Name)
                        and value.elt.orelse.id == value.generators[0].target.id
                        and isinstance(value.elt.test, ast.Compare)
                        and len(value.elt.test.ops) == 1
                        and isinstance(value.elt.test.ops[0], ast.Eq)
                        and len(value.elt.test.comparators) == 1
                        and isinstance(value.elt.test.left, ast.Name)
                        and value.elt.test.left.id == value.generators[0].target.id
                        and isinstance(value.elt.test.comparators[0], ast.Constant)
                        and value.elt.test.comparators[0].value == PEER_IP_TOKEN
                        and (scope_index, value.generators[0].iter.id) in argv_command_by_name
                    ):
                        source = value.generators[0].iter
                        for target in targets(assignment):
                            argv_command_by_name[(scope_index, target)] = argv_command_by_name[
                                (scope_index, source.id)
                            ]
                    else:
                        for target in targets(assignment):
                            argv_command_by_name.pop((scope_index, target), None)
                    continue
                if isinstance(value, ast.Name) and (scope_index, value.id) in argv_command_by_name:
                    for target in targets(assignment):
                        argv_command_by_name[(scope_index, target)] = argv_command_by_name[
                            (scope_index, value.id)
                        ]

        peer_command_calls = 0
        for scope_index, calls in enumerate(scope_calls):
            for node in calls:
                call_name = resolve_call_name(node.func, aliases)
                if call_name not in {"run_command", "subprocess.run"}:
                    continue
                if not any(contains_peer_name(argument, scope_index) for argument in node.args):
                    continue
                peer_command_calls += 1
                first_argument = node.args[0] if node.args else None
                if isinstance(first_argument, ast.Name):
                    if argv_command_by_name.get((scope_index, first_argument.id)) != "ping":
                        issues.append("peer IP 只能流入 ping argv，不得流向其他命令")
                elif not isinstance(first_argument, (ast.List, ast.Tuple)):
                    issues.append("peer IP 必須流入可靜態確認的 ping argv list")
                    continue
                else:
                    first_argv_element = (
                        first_argument.elts[0] if first_argument.elts else None
                    )
                    valid_ping_argv = (
                        isinstance(first_argv_element, ast.Constant)
                        and str(first_argv_element.value).lower() == "ping"
                    )
                    if not valid_ping_argv:
                        issues.append("peer IP 只能流入 ping argv，不得流向其他命令")
                    for literal in first_argument.elts[1:]:
                        if (
                            isinstance(literal, ast.Constant)
                            and isinstance(literal.value, str)
                            and looks_like_ip_or_cidr(literal.value)
                        ):
                            issues.append("peer ping 不得寫死其他 IP 或 CIDR")
                if any(contains_peer_name(keyword.value, scope_index) for keyword in node.keywords):
                    issues.append("peer IP 只能出現在 ping 的第一個 argv 參數")

        for scope_index, calls in enumerate(scope_calls):
            for node in calls:
                if not contains_peer_name(node, scope_index):
                    continue
                call_name = resolve_call_name(node.func, aliases)
                if call_name in {"run_command", "subprocess.run"}:
                    argument_nodes = list(node.args) + [
                        keyword.value for keyword in node.keywords
                    ]
                    if any(
                        contains_peer_name(argument, scope_index)
                        for argument in argument_nodes[1:]
                    ):
                        issues.append("peer IP 只能流入 ping argv，不得流向其他參數")
                    continue
                # 確認 ping argv 的第一個元素是查該命令是否存在，不是把
                # peer IP 送給其他 API；舊版編譯器就是這樣寫的。
                if (
                    call_name == "command_available"
                    and node.args
                    and isinstance(node.args[0], ast.Subscript)
                    and isinstance(node.args[0].value, ast.Name)
                    and argv_command_by_name.get(
                        (scope_index, node.args[0].value.id)
                    )
                    == "ping"
                ):
                    continue
                issues.append("peer IP 不得流向 ping 以外的 API、檔案或輸出")

        if not peer_names or peer_command_calls == 0:
            issues.append("找不到從 runtime context 到 ping argv 的 peer IP dataflow")

        for peer_key in expected_peers:
            if peer_key not in literal_strings:
                issues.append(f"腳本未限定宣告的 peer node_key：{peer_key}")
            if not has_declared_peer_context_path(peer_key):
                issues.append(
                    f"腳本未從 runtime_context.peers 讀取宣告的 peer node_key：{peer_key}"
                )

    deduped = list(dict.fromkeys(issues))
    for issue in deduped:
        fix_hints.append(
            {
                "type": "fix_peer_runtime_contract",
                "description": issue,
                "target": "peer_runtime_context",
                "required_pattern": "runtime_context.json -> peers[node_key].ip_address -> ping argv",
            }
        )
    return {
        "approved": not deduped,
        "blocked": bool(deduped),
        "risk_level": "high" if deduped else "low",
        "issues": deduped,
        "fix_hints": fix_hints,
    }
