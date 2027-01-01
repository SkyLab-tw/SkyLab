"""Python 參考實作（Task 0 基準）：複製自 ``backend/app/ai/pve_log/guest_diagnostics.py``。

只複製敏感資訊遮蔽與 systemctl / ps / journalctl 的 parser（Task 5
將搬到 Rust 的部分），逐字取自原始檔，不改行為；probe 定義、section
狀態組裝與固定 JSON 組裝留在原始模組。勿在此修改邏輯，要改行為請改
原始碼後重新產生本檔。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.core.i18n import t

# ---------------------------------------------------------------------------
# 固定限制（契約的一部分）
# ---------------------------------------------------------------------------

TOP_PROCESSES_LIMIT = 10
JOURNAL_MAX_ENTRIES = 100
JOURNAL_WINDOW_MINUTES = 60
JOURNAL_MINIMUM_PRIORITY = "warning"
MAX_FAILED_SERVICES = 20
MAX_PROBE_ROWS = 2000
MAX_ARGS_CHARS = 200
MAX_MESSAGE_CHARS = 300
MAX_SERVICE_DESCRIPTION_CHARS = 120

# ---------------------------------------------------------------------------
# 敏感資訊遮蔽
# ---------------------------------------------------------------------------

# 旗標名稱與 URI scheme 的前綴長度必須有上限：不設上限時，每個起點都會把
# 一整串英數字吃到底再回溯，256 KB 的連續字元要跑十幾分鐘（O(n²)），
# 卡死 SSH worker thread。超過上限的旗標名稱仍由 _ENV_SECRET 兜底遮蔽。
# 敏感關鍵字的核心字詞，鍵名前後都可再接有限長度的前／後綴片段
# （例如 DB_PASS、AWS_SECRET_ACCESS_KEY、POSTGRES_PASSWORD）。
_SECRET_CORE = (
    r"(?:password|passwd|private[_-]?key|access[_-]?key|api[_-]?key|apikey"
    r"|secret|token|pwd|pass)"
)
# 引號字串要認跳脫字元（"a\"bcd" 的收尾引號在跳脫引號之後），引號
# 前後可帶反斜線（日誌裡字串化的 JSON：{\"password\": \"...\"}）。
# 內容字元類排除引號與反斜線，兩個替代式互斥，不會回溯爆量；
# 引號字串不可跨行，避免未閉合的引號把後面的內容整段吃掉。
_QUOTED_STRING = (
    r"(?P<dopen>\\?\")(?P<dcontent>(?:\\.|[^\"\\\r\n])*)(?P<dclose>\\?\")"
    r"|"
    r"(?P<sopen>\\?')(?P<scontent>(?:\\.|[^'\\\r\n])*)(?P<sclose>\\?')"
)
# 引號配對成功後，緊接結尾引號且不是分隔符的內容仍屬於同一個值
# （shell 的 '\'' 跳脫、YAML 的 '' 跳脫、引號後直接接字元），要一併
# 吃掉並遮蔽。第一個字元排除空白、逗號、分號、}、]、)，保留後面的
# 結構符號與參數；後續字元只停在空白、逗號、分號，不跨行、不跨參數。
_QUOTED_TAIL = r"(?:[^\s,;}\])][^\s,;]*)?"


def _secret_value_pattern(plain: str) -> str:
    """遮蔽值的形狀：先試完整的引號字串（保留引號，並吃掉緊接結尾
    引號的同值內容），配不到時退回從開頭引號遮到行尾（未閉合的引號），
    最後才遮到 ``plain`` 允許的邊界為止。``plain`` 故意不排除 ``}``、
    引號：寧可多遮，不可漏遮。"""
    return (
        rf"(?:(?:{_QUOTED_STRING}){_QUOTED_TAIL}"
        rf"|(?P<unterminated>\\?[\"'])[^\r\n]*"
        rf"|(?P<plain>{plain}))"
    )


_CLI_SECRET_ASSIGN = re.compile(
    rf"(?i)(--?[a-z0-9_-]{{0,64}}{_SECRET_CORE})\s*[=:]\s*"
    + _secret_value_pattern(r"\S+")
)
_CLI_SECRET_SPACE = re.compile(
    rf"(?i)(--?[a-z0-9_-]{{0,64}}{_SECRET_CORE})\s+"
    + _secret_value_pattern(r"\S+")
)
_URI_CREDENTIALS = re.compile(
    # 使用者名稱可為空（redis://:pw@host），但不可含冒號：含冒號時
    # 每個冒號都會讓使用者名稱回溯重掃，長串冒號是 O(n²)。密碼不可
    # 為空，否則會把沒有帳密的 URI 誤判為含憑證。
    r"(?i)([a-z][a-z0-9+.-]{0,31}://)[^\s/@:]*:[^\s/@]+@"
)
_ENV_SECRET = re.compile(
    rf"(?i)((?:[A-Za-z0-9_-]{{0,32}}?{_SECRET_CORE}[A-Za-z0-9_-]{{0,32}}?)"
    rf"\\?[\"']?\s*[:=]\s*)"
    + _secret_value_pattern(r"[^\s,;]+")
)
# Authorization／Proxy-Authorization 的值不限 scheme：整段遮到行尾，
# 但外層引號收尾時停下（curl -H "Authorization: ..."），保留結尾
# 引號與後面的參數。引號後接空白才算外層結尾，Digest 內的
# username="a", response="zz" 仍整段遮。
_AUTHORIZATION = re.compile(
    rf"(?i)((?:proxy-)?authorization\\?[\"']?\s*[:=]\s*)"
    rf"(?:(?:{_QUOTED_STRING}){_QUOTED_TAIL}"
    rf"|(?P<rest>(?:[^\"'\r\n]|\"(?!\s|$)|'(?!\s|$))+))"
)
_BEARER_TOKEN = re.compile(
    r"(?i)\b((?:bearer|basic)\s+)" + _secret_value_pattern(r"[^\s,;]+")
)
_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z ]*?PRIVATE KEY-----")
_PRIVATE_KEY_END = re.compile(r"-----END [A-Z ]*?PRIVATE KEY-----")


def _redacted_value(match: re.Match[str]) -> str:
    """把已配到的值遮掉：引號形式保留引號（含前綴反斜線），未閉合
    的引號只保留開頭引號，其餘整段換成 [REDACTED]。"""
    groups = match.groupdict()
    for open_name, close_name in (("dopen", "dclose"), ("sopen", "sclose")):
        opening = groups.get(open_name)
        if opening is not None:
            return f"{opening}[REDACTED]{groups[close_name]}"
    unterminated = groups.get("unterminated")
    if unterminated is not None:
        return f"{unterminated}[REDACTED]"
    return "[REDACTED]"


def _redact_cli_assign(match: re.Match[str]) -> str:
    return f"{match.group(1)}={_redacted_value(match)}"


def _redact_cli_space(match: re.Match[str]) -> str:
    return f"{match.group(1)} {_redacted_value(match)}"


def _redact_env_secret(match: re.Match[str]) -> str:
    return f"{match.group(1)}{_redacted_value(match)}"


def _redact_authorization(match: re.Match[str]) -> str:
    return f"{match.group(1)}{_redacted_value(match)}"


def _redact_bearer_token(match: re.Match[str]) -> str:
    # 後面緊接的只是一般英文單字、且整串少於 16 字元時，多半是
    # systemd 目標名之類的正常文字（如「Basic System」），不是憑證；
    # 其餘情況一律遮蔽，包括含數字或符號、或較長的未加引號值。
    # 句末標點（例如 systemd 訊息結尾的句點）不屬於單字本身，
    # 判斷時先去掉，再用去掉後的字判斷字母與長度，內容仍原樣回傳。
    # 關鍵字前面緊接著「=」或「:」（中間可有空白或引號）時，
    # 是標頭或設定值，不屬於一般文字，即使後面是短的字母也要遮蔽。
    plain = match.groupdict().get("plain")
    if plain is not None:
        core = plain.rstrip(".!?:)")
        prefix = match.string[: match.start()].rstrip(" \t\"'\\")
        if (
            core
            and not (prefix and prefix[-1] in ("=", ":"))
            and len(match.group(0).rstrip(".!?:)")) < 16
            and core.isascii()
            and core.isalpha()
        ):
            return match.group(0)
    return f"{match.group(1)}{_redacted_value(match)}"


def _redact_private_key_blocks(value: str) -> str:
    """線性掃描遮蔽 private key 區塊。

    用正規表示式的 ``.+?`` 搭配 DOTALL 時，每個 BEGIN 找不到 END 都會
    掃到字串結尾，BEGIN 很多時是 O(n²)。這裡每次只從目前位置往後找
    下一個 BEGIN，再從它之後找第一個 END；找不到 END 就遮到結尾並
    停止，位置只往前推進，因此整體是線性的。
    """
    parts: list[str] = []
    pos = 0
    while True:
        begin = _PRIVATE_KEY_BEGIN.search(value, pos)
        if begin is None:
            parts.append(value[pos:])
            return "".join(parts)
        parts.append(value[pos : begin.start()])
        end = _PRIVATE_KEY_END.search(value, begin.end())
        parts.append("[REDACTED PRIVATE KEY]")
        if end is None:
            return "".join(parts)
        pos = end.end()


def redact_sensitive_text(value: str) -> str:
    """遮蔽 CLI secret、URI credentials、環境變數 secret 與 private key block。

    ssh_exec 的指令輸出也共用這個函式遮蔽：寧可多遮，不可漏遮。
    """
    redacted = _redact_private_key_blocks(value)
    redacted = _CLI_SECRET_ASSIGN.sub(_redact_cli_assign, redacted)
    redacted = _CLI_SECRET_SPACE.sub(_redact_cli_space, redacted)
    redacted = _URI_CREDENTIALS.sub(
        lambda match: f"{match.group(1)}[REDACTED]@", redacted
    )
    redacted = _AUTHORIZATION.sub(_redact_authorization, redacted)
    redacted = _BEARER_TOKEN.sub(_redact_bearer_token, redacted)
    return _ENV_SECRET.sub(_redact_env_secret, redacted)


def _truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: max(limit - 1, 0)] + "…"


def _redact_and_truncate(value: str, limit: int) -> str:
    """遮蔽後截斷到 ``limit``，但遮蔽前先把待處理文字截到上限的數倍。

    單列 args／message 可能長達數百 KB，最後只會保留 ``limit`` 字元；
    先截窗可避免為此掃描整列。遮蔽規則本身是線性的，這只是額外的
    防線，截窗仍遠大於最終保留長度，遮蔽收縮後拉進來的內容不會
    因此整段消失。
    """
    window_limit = limit * 16
    window = value[:window_limit] if len(value) > window_limit else value
    return _truncate(redact_sensitive_text(window), limit)

# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ServiceUnitStats:
    total: int
    by_active_state: dict[str, int]
    by_sub_state: dict[str, int]
    skipped_rows: int
    hit_row_cap: bool


@dataclass(frozen=True, slots=True)
class ProcessList:
    entries: list[dict[str, Any]]
    skipped_rows: int
    hit_row_cap: bool


@dataclass(frozen=True, slots=True)
class JournalEntries:
    entries: list[dict[str, Any]]
    skipped_rows: int
    hit_row_cap: bool


def parse_service_units(output: str) -> ServiceUnitStats:
    """解析 ``systemctl list-units --no-legend --plain`` 輸出。

    欄位格式固定為 UNIT LOAD ACTIVE SUB DESCRIPTION；破損列略過並計數。
    """
    total = 0
    skipped = 0
    hit_cap = False
    active_counts: Counter[str] = Counter()
    sub_counts: Counter[str] = Counter()
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        fields = line.split(None, 4)
        if len(fields) < 4:
            skipped += 1
            continue
        # 只認 .service 單元列：cloud-init 的 root 拒絕訊息或任何其他
        # 四欄以上的文字都不是服務統計，計入略過而不是算成一筆服務。
        if not fields[0].endswith(".service"):
            skipped += 1
            continue
        if total >= MAX_PROBE_ROWS:
            hit_cap = True
            break
        total += 1
        active_counts[fields[2]] += 1
        sub_counts[fields[3]] += 1
    return ServiceUnitStats(
        total=total,
        by_active_state=dict(active_counts),
        by_sub_state=dict(sub_counts),
        skipped_rows=skipped,
        hit_row_cap=hit_cap,
    )

def parse_failed_services(
    output: str,
) -> tuple[list[dict[str, str]], int, bool]:
    """解析 ``systemctl --failed --no-legend --plain`` 輸出。

    回傳 (failed_services, skipped_rows, hit_row_cap)；只保留
    ``.service`` units。達到 ``MAX_FAILED_SERVICES`` 且後面還有
    ``.service`` 列時 ``hit_row_cap`` 為 True，呼叫端據此警告並標
    partial，不得把截斷後的清單當成全部。
    """
    entries: list[dict[str, str]] = []
    skipped = 0
    hit_cap = False
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        fields = line.split(None, 4)
        if len(fields) < 5:
            skipped += 1
            continue
        name = fields[0]
        if not name.endswith(".service"):
            continue
        if len(entries) >= MAX_FAILED_SERVICES:
            hit_cap = True
            break
        entries.append(
            {
                "name": name,
                "description": _redact_and_truncate(
                    fields[4], MAX_SERVICE_DESCRIPTION_CHARS
                ),
            }
        )
    return entries, skipped, hit_cap

# ps 的欄位順序是 pid, user, comm, %cpu, %mem, etimes, args，但 Linux 的
# comm 可以含空白（例如 Firefox 的 ``Isolated Web Co``、``tmux: server``），
# 不能依空白固定切欄。改以「後面連續三個數字欄位」定位 comm：pid 與 user
# 在前，comm 是介於 user 與 %cpu 之間的任意文字（非貪婪，取最早的一組
# 三個數字），args 是 etimes 之後的其餘文字。
_PROCESS_LINE_RE = re.compile(
    r"^\s*(\d+)\s+(\S+)\s+(.+?)\s+"
    r"(\d+(?:\.\d*)?|\.\d+)\s+(\d+(?:\.\d*)?|\.\d+)\s+(\d+)"
    r"(?:\s+(.*))?$"
)


def parse_process_list(output: str, *, limit: int = TOP_PROCESSES_LIMIT) -> ProcessList:
    """解析 ``ps -eo pid=,user=,comm=,%cpu=,%mem=,etimes=,args=`` 輸出。

    解析失敗的單行略過並計數，不讓整個 section 失敗；args 遮蔽並截斷。
    """
    entries: list[dict[str, Any]] = []
    skipped = 0
    hit_cap = False
    for line in output.splitlines():
        line = line.rstrip()
        if not line:
            continue
        if len(entries) >= limit:
            hit_cap = True
            break
        match = _PROCESS_LINE_RE.match(line)
        if match is None:
            skipped += 1
            continue
        try:
            pid = int(match.group(1))
            cpu_pct = float(match.group(4))
            mem_pct = float(match.group(5))
            etimes = int(match.group(6))
        except ValueError:
            skipped += 1
            continue
        entries.append(
            {
                "pid": pid,
                "user": match.group(2),
                "comm": match.group(3),
                "cpu_pct": cpu_pct,
                "mem_pct": mem_pct,
                "uptime_seconds": etimes,
                "args": _redact_and_truncate(
                    match.group(7) or "", MAX_ARGS_CHARS
                ),
            }
        )
    return ProcessList(
        entries=entries, skipped_rows=skipped, hit_row_cap=hit_cap
    )

def _journal_timestamp(record: Mapping[str, Any]) -> str | None:
    raw = record.get("__REALTIME_TIMESTAMP")
    if raw is None:
        return None
    try:
        micros = int(str(raw))
    except ValueError:
        return None
    return datetime.fromtimestamp(micros / 1_000_000, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _journal_priority(record: Mapping[str, Any]) -> int | None:
    try:
        return int(str(record.get("PRIORITY") or "").strip())
    except ValueError:
        return None


def _journal_unit(record: Mapping[str, Any]) -> str:
    # PID 1 寫入的單元訊息（例如「Failed to start …」）的 _SYSTEMD_UNIT
    # 是 init.scope，真正相關的服務在 UNIT（使用者服務是 USER_UNIT）。
    for key in ("UNIT", "USER_UNIT", "_SYSTEMD_UNIT", "SYSLOG_IDENTIFIER", "_COMM"):
        value = record.get(key)
        if value:
            text = str(value).strip()
            if text:
                return text
    return ""

# journalctl -o json 對含不可列印字元或非 UTF-8 的欄位輸出整數陣列，
# 還原後要去掉 ANSI 控制碼，否則會混進遮蔽與截斷前的文字。
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _strip_ansi_and_controls(value: str) -> str:
    return _CONTROL_CHARS_RE.sub("", _ANSI_ESCAPE_RE.sub("", value))


def _journal_message(record: Mapping[str, Any]) -> str | None:
    """還原 journalctl -o json 的 MESSAGE；位元組陣列格式異常時回 None。

    欄位超過 4096 位元組時 journalctl 輸出 null，此時填入標記而非
    空字串，讓讀者知道內容未取得。欄位缺失維持空字串。
    """
    if "MESSAGE" not in record:
        return ""
    raw = record.get("MESSAGE")
    if raw is None:
        return t("pveLog.guestDiagMessageTooLong")
    if isinstance(raw, list):
        try:
            decoded = bytes(raw).decode("utf-8", "replace")
        except (TypeError, ValueError):
            return None
        return _strip_ansi_and_controls(decoded)
    if isinstance(raw, str):
        return _strip_ansi_and_controls(raw)
    return str(raw)

def parse_journal_entries(
    output: str, *, limit: int = JOURNAL_MAX_ENTRIES
) -> JournalEntries:
    """解析 ``journalctl -o json`` 逐行 JSON 輸出。

    每筆只保留 timestamp、unit、priority、message；message 遮蔽並截斷。
    達到 limit 後若仍有非空行，``hit_row_cap`` 為 True（可能被截斷）。
    """
    entries: list[dict[str, Any]] = []
    skipped = 0
    hit_cap = False
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        if len(entries) >= limit:
            hit_cap = True
            break
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if not isinstance(record, dict):
            skipped += 1
            continue
        unit = _journal_unit(record)
        message = _journal_message(record)
        if message is None:
            skipped += 1
            continue
        entries.append(
            {
                "timestamp": _journal_timestamp(record),
                "unit": unit,
                "priority": _journal_priority(record),
                "message": _redact_and_truncate(message, MAX_MESSAGE_CHARS),
            }
        )
    return JournalEntries(
        entries=entries, skipped_rows=skipped, hit_row_cap=hit_cap
    )

__all__ = [
    "MAX_ARGS_CHARS",
    "MAX_FAILED_SERVICES",
    "MAX_MESSAGE_CHARS",
    "MAX_PROBE_ROWS",
    "MAX_SERVICE_DESCRIPTION_CHARS",
    "TOP_PROCESSES_LIMIT",
    "JournalEntries",
    "ProcessList",
    "ServiceUnitStats",
    "parse_failed_services",
    "parse_journal_entries",
    "parse_process_list",
    "parse_service_units",
    "redact_sensitive_text",
]
