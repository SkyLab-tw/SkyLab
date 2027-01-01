"""Guest 廣度診斷的固定契約層（純函式，不做網路 I/O）。

本模組只負責：
  1. 固定 probe 定義（server-owned，模型不可控任何 shell 內容）。
  2. systemctl / ps / journalctl 輸出 parser。
  3. 敏感資訊遮蔽（process args、journal message、service description）。
  4. section collection_status（ok/partial/unavailable/error）與整體狀態組裝。
  5. 固定 JSON 結果組裝（欄位名稱與型別固定，不依發行版改變）。

工具只收集、解析、遮蔽與截斷，不判斷根因或健康狀態；SSH 執行由
``app.ai.pve_log.ssh_exec`` 的 server-owned batch runner 完成，agent dispatch
由 ``app.ai.pve_log.chat`` 完成。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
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
MAX_WARNINGS = 20

STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_UNAVAILABLE = "unavailable"
STATUS_ERROR = "error"

ERROR_CODE_PROBE_TIMEOUT = "probeTimedOut"
ERROR_CODE_COMMAND_FAILED = "commandFailed"
ERROR_CODE_CONNECTION_FAILED = "connectionFailed"
ERROR_CODE_RESOLVE_FAILED = "resolveFailed"
ERROR_CODE_SYSTEMD_UNAVAILABLE = "systemdUnavailable"
ERROR_CODE_SCOPE_RESTRICTED = "scopeRestricted"

# ---------------------------------------------------------------------------
# 固定 probe 定義
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class GuestProbe:
    name: str
    command: str
    max_output_bytes: int
    exec_timeout: int
    # 非 root 登入時需以 sudo -n 執行（systemctl／journalctl 的系統層資料
    # 一般帳號讀不到）；root 登入時不加前綴。
    requires_privilege: bool = False


@dataclass(frozen=True, slots=True)
class GuestProbeGroup:
    section: str
    probes: tuple[GuestProbe, ...]


_PROBE_SERVICE_UNITS = GuestProbe(
    name="service_units",
    command=(
        "systemctl list-units --type=service --all "
        "--no-legend --plain --no-pager"
    ),
    max_output_bytes=256 * 1024,
    exec_timeout=10,
    requires_privilege=True,
)
_PROBE_FAILED_SERVICES = GuestProbe(
    name="failed_services",
    command="systemctl --failed --type=service --no-legend --plain --no-pager",
    max_output_bytes=64 * 1024,
    exec_timeout=10,
    requires_privilege=True,
)
_PROBE_PROCESSES_TOP_CPU = GuestProbe(
    name="processes_top_cpu",
    command=(
        "ps -eo pid=,user=,comm=,%cpu=,%mem=,etimes=,args= --sort=-%cpu"
    ),
    max_output_bytes=512 * 1024,
    exec_timeout=10,
)
_PROBE_PROCESSES_TOP_MEMORY = GuestProbe(
    name="processes_top_memory",
    command=(
        "ps -eo pid=,user=,comm=,%cpu=,%mem=,etimes=,args= --sort=-%mem"
    ),
    max_output_bytes=512 * 1024,
    exec_timeout=10,
)
_PROBE_RECENT_LOGS = GuestProbe(
    name="recent_logs",
    command=(
        'journalctl --since "-1 hour" -p warning -n '
        f"{JOURNAL_MAX_ENTRIES} --no-pager -o json"
    ),
    max_output_bytes=512 * 1024,
    exec_timeout=15,
    requires_privilege=True,
)

GUEST_DIAGNOSTIC_PROBE_GROUPS: tuple[GuestProbeGroup, ...] = (
    GuestProbeGroup("services", (_PROBE_SERVICE_UNITS, _PROBE_FAILED_SERVICES)),
    GuestProbeGroup(
        "processes", (_PROBE_PROCESSES_TOP_CPU, _PROBE_PROCESSES_TOP_MEMORY)
    ),
    GuestProbeGroup("recent_logs", (_PROBE_RECENT_LOGS,)),
)

GUEST_DIAGNOSTIC_PROBES: tuple[GuestProbe, ...] = tuple(
    probe for group in GUEST_DIAGNOSTIC_PROBE_GROUPS for probe in group.probes
)


def _find_group(section: str) -> GuestProbeGroup:
    for group in GUEST_DIAGNOSTIC_PROBE_GROUPS:
        if group.section == section:
            return group
    raise KeyError(section)


# ---------------------------------------------------------------------------
# Probe 執行結果（由 ssh_exec 的 batch runner 回傳）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ProbeResult:
    name: str
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    truncated: bool = False
    error_code: str | None = None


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


# ---------------------------------------------------------------------------
# Section status 組裝
# ---------------------------------------------------------------------------

_SYSTEMD_UNAVAILABLE_MARKERS = (
    "system has not been booted with systemd",
    "failed to connect to bus",
    "no journal files",
)


def _is_systemd_unavailable(
    result: ProbeResult, *, systemd_probe: bool = False
) -> bool:
    text = f"{result.stderr}\n{result.stdout}".lower()
    # 沒有 systemctl／journalctl 的系統（例如 OpenRC）shell 會回
    # exit 127 與 not found；只有 systemd／journal probe 才視為
    # systemd 不可用，ps probe 維持原本判斷。not found 只看 stderr
    # 且 stdout 必須為空：已印出的日誌內容（stdout）裡也可能出現
    # not found，不可據此丟掉已取得的日誌。找不到的是 sudo 時（非
    # root 會加 sudo -n 前綴）也不是 systemd 不可用，必須看到
    # systemctl／journalctl 本身找不到；exit 127 而 stderr 為空時
    # 仍視為不可用。
    if systemd_probe and not result.stdout.strip():
        stderr_lower = result.stderr.lower()
        mentions_tool = (
            "systemctl" in stderr_lower or "journalctl" in stderr_lower
        )
        if "not found" in stderr_lower and mentions_tool:
            return True
        if result.exit_code == 127 and (
            mentions_tool or not stderr_lower.strip()
        ):
            return True
    return any(marker in text for marker in _SYSTEMD_UNAVAILABLE_MARKERS)


def _probe_outcome(
    result: ProbeResult | None, *, systemd_probe: bool = False
) -> tuple[str, str | None]:
    """回傳 (probe_status_hint, error_code)。

    ok = exit 0 且可解析；partial = 非 0 但有 stdout 可解析；
    unavailable = systemd/journal 不可用；error = 沒有可信資料。
    """
    if result is None:
        return STATUS_ERROR, ERROR_CODE_COMMAND_FAILED
    if result.error_code:
        return STATUS_ERROR, result.error_code
    if result.exit_code == 0:
        return STATUS_OK, None
    if _is_systemd_unavailable(result, systemd_probe=systemd_probe):
        return STATUS_UNAVAILABLE, ERROR_CODE_SYSTEMD_UNAVAILABLE
    if result.stdout.strip():
        return STATUS_PARTIAL, ERROR_CODE_COMMAND_FAILED
    return STATUS_ERROR, ERROR_CODE_COMMAND_FAILED


def combine_group_status(statuses: Sequence[str]) -> str:
    """同一 section 內多個 probe 的狀態組合。"""
    if all(s == STATUS_OK for s in statuses):
        return STATUS_OK
    if all(s == STATUS_UNAVAILABLE for s in statuses):
        return STATUS_UNAVAILABLE
    if any(s in {STATUS_OK, STATUS_PARTIAL} for s in statuses):
        return STATUS_PARTIAL
    return STATUS_ERROR


def combine_collection_status(statuses: Sequence[str]) -> str:
    """整體 collection_status（依固定契約：沒有可信資料即 error）。"""
    if all(s == STATUS_OK for s in statuses):
        return STATUS_OK
    if any(s in {STATUS_OK, STATUS_PARTIAL} for s in statuses):
        return STATUS_PARTIAL
    return STATUS_ERROR


def _append_probe_failure_warnings(
    statuses: Sequence[str], warnings: list[str]
) -> None:
    for status in statuses:
        if status == STATUS_UNAVAILABLE:
            warnings.append(t("pveLog.guestDiagSystemdUnavailable"))
        elif status == STATUS_ERROR:
            warnings.append(t("pveLog.guestDiagWarnProbeFailed"))


def _first_error_code(*codes: str | None) -> str | None:
    for code in codes:
        if code:
            return code
    return None


# ---------------------------------------------------------------------------
# Section 解析
# ---------------------------------------------------------------------------


def _parse_services_group(
    results: Mapping[str, ProbeResult], warnings: list[str]
) -> dict[str, Any]:
    units_probe, failed_probe = _find_group("services").probes
    units_result = results.get(units_probe.name)
    failed_result = results.get(failed_probe.name)
    units_status, units_error = _probe_outcome(
        units_result, systemd_probe=True
    )
    failed_status, failed_error = _probe_outcome(
        failed_result, systemd_probe=True
    )

    total = 0
    by_active: dict[str, int] = {}
    by_sub: dict[str, int] = {}
    if units_status in {STATUS_OK, STATUS_PARTIAL} and units_result is not None:
        stats = parse_service_units(units_result.stdout)
        total = stats.total
        by_active = stats.by_active_state
        by_sub = stats.by_sub_state
        if stats.skipped_rows:
            warnings.append(
                t("pveLog.guestDiagWarnUnparsedRows", count=stats.skipped_rows)
            )
        if stats.hit_row_cap:
            units_status = STATUS_PARTIAL
            warnings.append(t("pveLog.guestDiagWarnRowLimit"))
        if units_result.truncated:
            units_status = STATUS_PARTIAL
            warnings.append(t("pveLog.guestDiagWarnOutputTruncated"))

    failed: list[dict[str, str]] = []
    if failed_status in {STATUS_OK, STATUS_PARTIAL} and failed_result is not None:
        failed, skipped, failed_hit_cap = parse_failed_services(
            failed_result.stdout
        )
        if skipped:
            warnings.append(t("pveLog.guestDiagWarnUnparsedRows", count=skipped))
        if failed_hit_cap:
            failed_status = STATUS_PARTIAL
            warnings.append(t("pveLog.guestDiagWarnRowLimit"))
        if failed_result.truncated:
            failed_status = STATUS_PARTIAL
            warnings.append(t("pveLog.guestDiagWarnOutputTruncated"))

    _append_probe_failure_warnings(
        (units_status, failed_status), warnings
    )
    section_status = combine_group_status([units_status, failed_status])
    section: dict[str, Any] = {
        "collection_status": section_status,
        "total": total,
        "by_active_state": by_active,
        "by_sub_state": by_sub,
        "failed_services": failed,
    }
    error_code = _first_error_code(units_error, failed_error)
    if section_status in {STATUS_ERROR, STATUS_UNAVAILABLE} and error_code:
        section["error_code"] = error_code
    return section


def _parse_process_probe(
    result: ProbeResult | None, status: str, warnings: list[str]
) -> tuple[list[dict[str, Any]], str]:
    """解析單一 ps probe，回傳 (top entries, 調整後的 probe status)。"""
    if status not in {STATUS_OK, STATUS_PARTIAL} or result is None:
        return [], status
    parsed = parse_process_list(result.stdout, limit=TOP_PROCESSES_LIMIT)
    if parsed.skipped_rows:
        warnings.append(
            t("pveLog.guestDiagWarnUnparsedRows", count=parsed.skipped_rows)
        )
    # 只取前 TOP_PROCESSES_LIMIT 名是設計（limit_per_list 說明），
    # 達到上限不代表資料不完整；只有輸出真的被截斷才降為 partial。
    if result.truncated:
        status = STATUS_PARTIAL
        warnings.append(t("pveLog.guestDiagWarnOutputTruncated"))
    return parsed.entries, status


def _parse_processes_group(
    results: Mapping[str, ProbeResult], warnings: list[str]
) -> dict[str, Any]:
    cpu_probe, mem_probe = _find_group("processes").probes
    cpu_result = results.get(cpu_probe.name)
    mem_result = results.get(mem_probe.name)
    cpu_status, cpu_error = _probe_outcome(
        cpu_result, systemd_probe=False
    )
    mem_status, mem_error = _probe_outcome(
        mem_result, systemd_probe=False
    )

    top_cpu, cpu_status = _parse_process_probe(cpu_result, cpu_status, warnings)
    top_memory, mem_status = _parse_process_probe(mem_result, mem_status, warnings)

    _append_probe_failure_warnings((cpu_status, mem_status), warnings)
    section_status = combine_group_status([cpu_status, mem_status])
    section: dict[str, Any] = {
        "collection_status": section_status,
        "limit_per_list": TOP_PROCESSES_LIMIT,
        "top_cpu": top_cpu,
        "top_memory": top_memory,
    }
    error_code = _first_error_code(cpu_error, mem_error)
    if section_status in {STATUS_ERROR, STATUS_UNAVAILABLE} and error_code:
        section["error_code"] = error_code
    return section


def _parse_recent_logs_group(
    results: Mapping[str, ProbeResult], warnings: list[str]
) -> dict[str, Any]:
    probe = _find_group("recent_logs").probes[0]
    result = results.get(probe.name)
    status, error_code = _probe_outcome(result, systemd_probe=True)

    entries: list[dict[str, Any]] = []
    may_be_truncated = False
    if status in {STATUS_OK, STATUS_PARTIAL} and result is not None:
        parsed = parse_journal_entries(result.stdout, limit=JOURNAL_MAX_ENTRIES)
        entries = parsed.entries
        if parsed.skipped_rows:
            warnings.append(
                t("pveLog.guestDiagWarnUnparsedRows", count=parsed.skipped_rows)
            )
        may_be_truncated = bool(
            parsed.hit_row_cap
            or result.truncated
            or len(entries) >= JOURNAL_MAX_ENTRIES
        )
        if result.truncated:
            warnings.append(t("pveLog.guestDiagWarnOutputTruncated"))
        if may_be_truncated:
            warnings.append(
                t("pveLog.guestDiagWarnJournalLimit", limit=JOURNAL_MAX_ENTRIES)
            )

    _append_probe_failure_warnings((status,), warnings)
    section: dict[str, Any] = {
        "collection_status": status,
        "window_minutes": JOURNAL_WINDOW_MINUTES,
        "minimum_priority": JOURNAL_MINIMUM_PRIORITY,
        "returned_entries": len(entries),
        "limit": JOURNAL_MAX_ENTRIES,
        "may_be_truncated": may_be_truncated,
        "entries": entries,
    }
    if status in {STATUS_ERROR, STATUS_UNAVAILABLE} and error_code:
        section["error_code"] = error_code
    return section


def parse_guest_probe_results(
    results: Mapping[str, ProbeResult],
    *,
    warnings: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """把 batch runner 回傳的 probe 結果解析成固定 sections。

    各 section 獨立解析；單一 probe 失敗不得清空其他成功結果。
    """
    collected_warnings: list[str] = warnings if warnings is not None else []
    sections: dict[str, dict[str, Any]] = {}
    for group in GUEST_DIAGNOSTIC_PROBE_GROUPS:
        if group.section == "services":
            sections["services"] = _parse_services_group(
                results, collected_warnings
            )
        elif group.section == "processes":
            sections["processes"] = _parse_processes_group(
                results, collected_warnings
            )
        elif group.section == "recent_logs":
            sections["recent_logs"] = _parse_recent_logs_group(
                results, collected_warnings
            )
    return sections


# ---------------------------------------------------------------------------
# 固定 JSON 結果組裝
# ---------------------------------------------------------------------------


def empty_guest_section(
    section: str, status: str, *, error_code: str | None = None
) -> dict[str, Any]:
    """組出固定 shape 的空 section（error/unavailable 時使用）。"""
    data: dict[str, Any]
    if section == "services":
        data = {
            "collection_status": status,
            "total": 0,
            "by_active_state": {},
            "by_sub_state": {},
            "failed_services": [],
        }
    elif section == "processes":
        data = {
            "collection_status": status,
            "limit_per_list": TOP_PROCESSES_LIMIT,
            "top_cpu": [],
            "top_memory": [],
        }
    else:
        data = {
            "collection_status": status,
            "window_minutes": JOURNAL_WINDOW_MINUTES,
            "minimum_priority": JOURNAL_MINIMUM_PRIORITY,
            "returned_entries": 0,
            "limit": JOURNAL_MAX_ENTRIES,
            "may_be_truncated": False,
            "entries": [],
        }
    if error_code:
        data["error_code"] = error_code
    return data


def build_resource_section(
    resource_detail: Mapping[str, Any] | None,
    *,
    status: str,
    error_code: str | None = None,
) -> dict[str, Any]:
    section: dict[str, Any] = {
        "collection_status": status,
        "data": dict(resource_detail) if resource_detail else None,
    }
    if error_code:
        section["error_code"] = error_code
    return section


def resource_detail_says_stopped(resource_detail: Mapping[str, Any] | None) -> bool:
    summary = (resource_detail or {}).get("summary")
    if not isinstance(summary, Mapping):
        return False
    return str(summary.get("status") or "").strip().lower() == "stopped"


def resource_detail_says_paused(resource_detail: Mapping[str, Any] | None) -> bool:
    """VM 被暫停時 PVE 的 status 仍是 running，真正的狀態在 status.qmp_status。"""
    status = (resource_detail or {}).get("status")
    if not isinstance(status, Mapping):
        return False
    return str(status.get("qmp_status") or "").strip().lower() == "paused"


def build_guest_diagnostics_result(
    *,
    vmid: int | None,
    collected_at: datetime,
    collection_duration_ms: int,
    resource: Mapping[str, Any],
    sections: Mapping[str, Mapping[str, Any]],
    warnings: Sequence[str],
) -> dict[str, Any]:
    """組出固定頂層 JSON（欄位名稱與型別固定）。"""
    status_list = [
        str(resource.get("collection_status", STATUS_ERROR)),
        str(sections.get("services", {}).get("collection_status", STATUS_ERROR)),
        str(sections.get("processes", {}).get("collection_status", STATUS_ERROR)),
        str(sections.get("recent_logs", {}).get("collection_status", STATUS_ERROR)),
    ]
    ordered_warnings: list[str] = []
    seen: set[str] = set()
    for warning in warnings:
        if warning and warning not in seen:
            seen.add(warning)
            ordered_warnings.append(warning)
    if collected_at.tzinfo is None:
        collected_at = collected_at.replace(tzinfo=timezone.utc)
    return {
        "vmid": vmid,
        "collected_at": collected_at.astimezone(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "collection_duration_ms": int(collection_duration_ms),
        "collection_status": combine_collection_status(status_list),
        "resource": dict(resource),
        "services": dict(sections.get("services", {})),
        "processes": dict(sections.get("processes", {})),
        "recent_logs": dict(sections.get("recent_logs", {})),
        "warnings": ordered_warnings[:MAX_WARNINGS],
    }


__all__ = [
    "ERROR_CODE_COMMAND_FAILED",
    "ERROR_CODE_CONNECTION_FAILED",
    "ERROR_CODE_PROBE_TIMEOUT",
    "ERROR_CODE_RESOLVE_FAILED",
    "ERROR_CODE_SCOPE_RESTRICTED",
    "ERROR_CODE_SYSTEMD_UNAVAILABLE",
    "GUEST_DIAGNOSTIC_PROBES",
    "GUEST_DIAGNOSTIC_PROBE_GROUPS",
    "GuestProbe",
    "GuestProbeGroup",
    "JOURNAL_MAX_ENTRIES",
    "JOURNAL_MINIMUM_PRIORITY",
    "JOURNAL_WINDOW_MINUTES",
    "JournalEntries",
    "MAX_ARGS_CHARS",
    "MAX_FAILED_SERVICES",
    "MAX_MESSAGE_CHARS",
    "MAX_PROBE_ROWS",
    "MAX_SERVICE_DESCRIPTION_CHARS",
    "MAX_WARNINGS",
    "ProbeResult",
    "ProcessList",
    "STATUS_ERROR",
    "STATUS_OK",
    "STATUS_PARTIAL",
    "STATUS_UNAVAILABLE",
    "ServiceUnitStats",
    "TOP_PROCESSES_LIMIT",
    "build_guest_diagnostics_result",
    "build_resource_section",
    "combine_collection_status",
    "combine_group_status",
    "empty_guest_section",
    "parse_failed_services",
    "parse_guest_probe_results",
    "parse_journal_entries",
    "parse_process_list",
    "parse_service_units",
    "redact_sensitive_text",
    "resource_detail_says_paused",
    "resource_detail_says_stopped",
]
