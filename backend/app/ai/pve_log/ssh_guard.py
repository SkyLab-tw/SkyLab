"""SSH 指令安全守衛 — 黑名單過濾層

設計原則：
  - 黑名單匹配到 → 立即回傳 blocked=True，不執行
  - 黑名單未匹配 → 允許進入下一層（執行前確認）
  - 使用 re.search 全文匹配（不依賴字首），避免繞過
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import skylab_native.guard as _native_guard

# ---------------------------------------------------------------------------
# 黑名單規則
# ---------------------------------------------------------------------------

# 指令位置：字串開頭或分隔符（; && | 換行 ( ` { !）之後，或 then／do／else
# 等 shell 關鍵字之後，可帶 sudo／env 前綴、nohup／exec／timeout／xargs／
# watch／nice 等包裝與 VAR=val 指派。只認指令位置，避免把 grep／cat／last
# 的參數（passwd、reboot、shutdown）誤判成實際執行的指令。
# sudo／env 的旗標寫成無歧義的寫法：帶值旗標（-u 等、--user 等）的值
# 不可以 - 開頭，泛用短旗標排除單獨的 u／g／h／p／U，泛用長旗標只吃
# 旗標本身（--name=val 除外），避免同一段旗標有兩種切法造成指數回溯。
_FLAG = (
    r"(?:"
    r"--"
    r"|--(?:user|group|host|prompt|chroot|chdir|close-from|command-timeout|file|login-class|role|type|runas|unset)"
    r"(?:=\S+|\s+(?!\-)\S+)"
    r"|--[A-Za-z][\w-]*(?:=\S+)?"
    r"|-(?:u|g|h|p|U)(?:=\S+|\s+(?!\-)\S+|\S+)"
    r"|-(?![ughpU](?:\s|$))[A-Za-z0-9]+"
    r")"
)
_ASSIGN = r"[A-Za-z_][\w]*=\S+"
_SUDO_ENV = rf"(?:sudo|env)\s+(?:{_FLAG}\s+)*(?:{_ASSIGN}\s+)*"
_TIMEOUT = (
    r"timeout\s+"
    r"(?:-(?:k|s)\s+(?!\-)\S+\s+|--\S+(?:=\S+)?\s+|-[A-Za-z]+\s+)*"
    r"(?:\S+\s+)"
)
_XARGS = (
    r"xargs\s+(?:-[INPadLs]\s+(?!\-)\S+\s+|-[A-Za-z0-9]+\s+)*"
)
_WATCH = (
    r"watch\s+(?:-[nip]\s+(?!\-)\S+\s+|-[A-Za-z]+\s+)*"
)
_NICE = r"nice\s+(?:-n\s+-?\d+\s+|-[A-Za-z]+\s+)*"
_PREFIXES = (
    rf"(?:{_SUDO_ENV}|{_TIMEOUT}|{_XARGS}|{_WATCH}|{_NICE}"
    rf"|nohup\s+|exec\s+|{_ASSIGN}\s+)*"
)
_PATH_PREFIX = r"(?:/(?:[A-Za-z0-9_.\-]+/)+)?"
_CMD_POS = (
    rf"(?:^|[\n;&|(`{{!]\s*)(?:(?:then|do|else|elif|if)\s+)?{_PREFIXES}"
)
# 管線（或分隔符）後面的 shell：可帶 sudo／env 等前綴與路徑前綴；
# 結尾的 \b 避免把 sha256sum、shuf 等以 sh 開頭的指令誤判成 shell。
_SHELL_AFTER = rf"{_PREFIXES}{_PATH_PREFIX}(?:bash|sh|dash|ash|zsh|ksh)\b"

_BLACKLIST_RULES: list[tuple[str, str]] = [
    # (pattern, 中文說明)
    # 遞迴與強制旗標只要出現在同一段 rm 指令內就攔截，不限同一個旗標群組
    # 或短選項：rm -r -f、rm --recursive --force 與 rm -rf 效果相同。
    (
        r"(?<![\w.-])rm\b"
        r"(?=[^;&|\n]*?(?:\s-[a-zA-Z]*[rR][a-zA-Z]*(?![\w-])|\s--recursive\b))"
        r"(?=[^;&|\n]*?(?:\s-[a-zA-Z]*f[a-zA-Z]*(?![\w-])|\s--force\b))",
        "遞迴強制刪除（rm -rf）",
    ),
    (r"\bmkfs\b", "格式化磁碟（mkfs）"),
    (r"\bdd\b.+of=/dev/", "磁碟覆寫（dd ... of=/dev/）"),
    # 關機／重啟與 passwd 改用全文比對加唯讀寫法判斷，見
    # _shutdown_passwd_block_reason：列舉包裝指令位置會漏掉
    # time／setsid／command／doas／su 等等價寫法。
    # ( ) { } | 都是 regex 特殊字元，必須跳脫；允許空白才擋得到 :(){ :|:& };: 這種標準寫法
    (r"([\w:]+)\s*\(\s*\)\s*\{\s*\1\s*\|\s*\1\s*&", "Fork Bomb"),
    # 「/」後面接指令分隔符（; && |）也算對根目錄操作，不能只認字串結尾
    (r"chmod\s+[0-9]*7[0-9]*7\s+/(?:\s|$|[;&|)])|chmod\s+-R.+777\s+/", "危險全域權限設定"),
    (r">\s*/dev/(?:sd[a-z]|vd[a-z]|xvd[a-z]|nvme\d+n\d+|mmcblk\d+)", "直接寫入磁碟設備"),
    (rf"\b(?:curl|wget)\b\s+.+\|\s*{_SHELL_AFTER}", "下載後直接執行腳本"),
    (
        r"\bsystemctl\s+(?:--\S+\s+|-[A-Za-z]+\s+)*(?:stop|disable|mask)\s+(?:sshd|ssh|network|networking)\b",
        "停用 SSH 或網路服務",
    ),
    (
        r"\biptables\b[^;&|\n]*?(?:^|\s)(?:-F|--flush)\b|\bufw\s+(?:--force\s+)?disable\b"
        r"|\bufw\s+--force\s+reset\b|\bnft\s+flush\b",
        "清空防火牆規則",
    ),
    # 下載到檔案再執行、寫入 authorized_keys、反向 shell：curl|sh 之外最常見的植入手法
    (rf"\b(?:curl|wget)\b\s+.*-[oO]\s*\S+.*(?:;|&&|\|\||\n)\s*{_SHELL_AFTER}", "下載檔案後執行"),
    (r">>?\s*~?/?(root|home/[^/\s]+)?/?\.ssh/authorized_keys", "寫入 SSH 授權金鑰"),
    (r"\b(nc|ncat|netcat)\b.*\s-e\s|/dev/tcp/", "反向 shell"),
    (r"\b(useradd|adduser|usermod)\b", "新增或修改系統帳號"),
    # crontab 只擋寫入：crontab -l（列出）是唯讀診斷，放行；安裝
    # （crontab -、-r、-e、檔案）才攔截。/etc/cron* 的檔案存取另由
    # _cron_file_access_blocked 依每一段的 leading 指令判定：唯讀指令
    # （cat／grep／ls／head／tail／less／stat 等）讀取才放行，其餘一律
    # 攔截（重導向、tee、sed -i、cp／mv／ln／install、curl -o、rm、
    # vi 等寫入與刪除）。
    (
        rf"{_CMD_POS}{_PATH_PREFIX}crontab(?:\s+(?!-l\b)(?!--list\b)\S|\s*(?:;|&&|\|\||\n|$))",
        "修改排程",
    ),
    # 四碼權限第一碼 2～7 都是特殊位元（setuid／setgid／sticky），
    # 2755、5755、3755 這種不能漏；0755、1777 的第一碼不是特殊位元。
    (r"\bchmod\s+[ug]?\+s\b|\bchmod\s+0?[2-7][0-9]{3}\b", "設定 setuid/setgid"),
    (rf"\b(?:base64|xxd)\s+(?:-d|--decode|-r)\b.*\|\s*{_SHELL_AFTER}", "解碼後執行"),
    (r"\$\{IFS\}|\$IFS", "利用 IFS 拆解指令"),
]

# DOTALL：多行指令（換行分隔、反斜線續行）的 .+ 也要跨行比對，否則
# "dd if=/dev/zero \<換行> of=/dev/sda" 這類寫法會繞過規則
_COMPILED: list[tuple[re.Pattern, str]] = [
    (re.compile(pat, re.IGNORECASE | re.DOTALL), desc)
    for pat, desc in _BLACKLIST_RULES
]

# Rust 預篩選（skylab_native.guard）可直接對應的黑名單 pattern：不含
# lookaround、backreference 與指令位置判斷。預篩選只產生候選，命中後
# 仍由下方迴圈用原 pattern 重新驗證；其餘規則直接走 Python 檢查。
_PREFILTER_PATTERNS = frozenset(
    {
        r"\bmkfs\b",
        r"\bdd\b.+of=/dev/",
        r"chmod\s+[0-9]*7[0-9]*7\s+/(?:\s|$|[;&|)])|chmod\s+-R.+777\s+/",
        r">\s*/dev/(?:sd[a-z]|vd[a-z]|xvd[a-z]|nvme\d+n\d+|mmcblk\d+)",
        r"\bsystemctl\s+(?:--\S+\s+|-[A-Za-z]+\s+)*(?:stop|disable|mask)\s+(?:sshd|ssh|network|networking)\b",
        r"\biptables\b[^;&|\n]*?(?:^|\s)(?:-F|--flush)\b|\bufw\s+(?:--force\s+)?disable\b|\bufw\s+--force\s+reset\b|\bnft\s+flush\b",
        r">>?\s*~?/?(root|home/[^/\s]+)?/?\.ssh/authorized_keys",
        r"\b(nc|ncat|netcat)\b.*\s-e\s|/dev/tcp/",
        r"\b(useradd|adduser|usermod)\b",
        r"\bchmod\s+[ug]?\+s\b|\bchmod\s+0?[2-7][0-9]{3}\b",
        r"\$\{IFS\}|\$IFS",
    }
)


# ---------------------------------------------------------------------------
# 資料類別
# ---------------------------------------------------------------------------


@dataclass
class GuardResult:
    allowed: bool
    reason: str | None = None  # 若 allowed=False，說明被哪條規則攔截


# ---------------------------------------------------------------------------
# 主要函式
# ---------------------------------------------------------------------------


# /etc/cron* 只放行唯讀指令的讀取；重導向寫入的檢查先於 leading 指令
# 判定，因為 cat foo > /etc/crontab 的 leading 雖然是 cat，目標仍是寫入。
_CRON_READONLY_COMMANDS = {
    "cat",
    "grep",
    "egrep",
    "fgrep",
    "ls",
    "head",
    "tail",
    "less",
    "more",
    "stat",
    "wc",
    "file",
}
_SUDO_VALUED_FLAGS = {
    "-u",
    "-g",
    "-h",
    "-p",
    "-U",
    "--user",
    "--group",
    "--host",
    "--prompt",
    "--chroot",
    "--chdir",
    "--close-from",
    "--command-timeout",
    "--file",
    "--login-class",
    "--role",
    "--type",
    "--runas",
    "--unset",
}

# 關機／重啟與 passwd 用全文比對：命中後只放行唯讀寫法。
# 唯讀清單是查紀錄用的指令，這些詞出現在參數位置時不是實際執行。
_SHUTDOWN_READONLY_COMMANDS = {
    "getent",
    "last",
    "who",
    "grep",
    "egrep",
    "zgrep",
    "fgrep",
    "journalctl",
    "cat",
    "head",
    "tail",
    "ls",
    "stat",
    "echo",
    "which",
    "type",
    "wc",
    "file",
}
# 管線後段專用的唯讀指令：只在管線後段放行，管線第一段不放行。
# 手冊與分頁程式（man／less／more）可以執行外部程式，不列入唯讀清單。
_PIPELINE_TAIL_READONLY_COMMANDS = {"sort", "uniq", "cut", "tr", "nl", "column"}
_SHELL_NAMES = {"sh", "bash", "dash", "ash", "zsh", "ksh"}
_SYSTEMCTL_READONLY_ACTIONS = {
    "status",
    "show",
    "cat",
    "is-active",
    "is-enabled",
    "list-units",
    "list-unit-files",
    "list-timers",
}
_SHUTDOWN_PATTERN = re.compile(
    r"\b(?:shutdown|reboot|halt|poweroff)\b|\binit\s+[06]\b", re.IGNORECASE
)
_PASSWD_PATTERN = re.compile(r"\bpasswd\s+\w", re.IGNORECASE)


def _first_command_word(segment: str) -> tuple[str | None, int]:
    """取一段的第一個指令字，去掉 sudo／env 與其旗標與路徑前綴。"""
    tokens = segment.split()
    index = 0
    while index < len(tokens) and tokens[index] in {
        "{",
        "}",
        "!",
        "then",
        "do",
        "else",
        "elif",
        "if",
        "(",
    }:
        index += 1
    while index < len(tokens) and tokens[index] in {"sudo", "env"}:
        index += 1
        while (
            index < len(tokens)
            and tokens[index].startswith("-")
            and tokens[index] != "-"
        ):
            flag = tokens[index]
            index += 1
            if "=" in flag:
                continue
            if flag.startswith("--"):
                if flag in _SUDO_VALUED_FLAGS and index < len(tokens) and not tokens[index].startswith("-"):
                    index += 1
                continue
            if re.fullmatch(r"-[A-Za-z]+", flag):
                chars = flag[1:]
                if (
                    chars
                    and chars[-1] in "ughpU"
                    and not any(char in "ughpU" for char in chars[:-1])
                    and index < len(tokens)
                    and not tokens[index].startswith("-")
                ):
                    index += 1
        if index < len(tokens) and tokens[index] == "--":
            index += 1
    if index >= len(tokens):
        return None, index
    raw = tokens[index]
    word = raw
    if len(word) >= 2 and word[0] in "\"'" and word[-1] == word[0]:
        word = word[1:-1]
    word = word.lstrip("\\({").strip("\"'").rsplit("/", 1)[-1]
    word = word.strip("\"'").rstrip(");")
    return word, index


def _systemctl_action(tokens: list[str], start: int) -> str | None:
    index = start + 1
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("-") and token != "-":
            if "=" not in token and token in {"-H", "--host", "-M", "--machine"}:
                index += 1
                if index < len(tokens) and not tokens[index].startswith("-"):
                    index += 1
                continue
            index += 1
            continue
        return token.strip("\"'").rsplit("/", 1)[-1]
    return None


def _split_command_segments(command: str) -> tuple[list[str], list[bool], bool]:
    """依分隔符切段，引號內的分隔符不切；回傳 (段, 每個分隔符是否為單一 |, 引號未成對)。"""
    segments: list[str] = []
    is_pipe: list[bool] = []
    start = 0
    quote: str | None = None
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        if quote is not None:
            if quote == "'":
                if char == "'":
                    quote = None
            elif char == "\\":
                index += 2
                continue
            elif char == '"':
                quote = None
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "\\":
            index += 2
            continue
        if char in ";\n":
            segments.append(command[start:index])
            is_pipe.append(False)
            index += 1
            start = index
            continue
        if char == "|":
            segments.append(command[start:index])
            if index + 1 < length and command[index + 1] == "|":
                is_pipe.append(False)
                index += 2
            else:
                is_pipe.append(True)
                index += 1
            start = index
            continue
        if char == "&":
            if index + 1 < length and command[index + 1] == "&":
                segments.append(command[start:index])
                is_pipe.append(False)
                index += 2
                start = index
                continue
            # 2>&1、&>/dev/null 這類重導向裡的 & 不是背景分隔符。
            if (index > 0 and command[index - 1] == ">") or (
                index + 1 < length and command[index + 1] == ">"
            ):
                index += 1
                continue
            segments.append(command[start:index])
            is_pipe.append(False)
            index += 1
            start = index
            continue
        index += 1
    segments.append(command[start:])
    return segments, is_pipe, quote is not None


def _parse_redirection_target(segment: str, index: int) -> tuple[str | None, int]:
    """讀重導向目標，回傳 (目標, 目標結束位置)；沒有目標回 (None, index)。"""
    if index >= len(segment):
        return None, index
    if segment[index] in "'\"":
        quote = segment[index]
        end = index + 1
        while end < len(segment) and segment[end] != quote:
            end += 1
        return segment[index + 1 : end], min(end + 1, len(segment))
    end = index
    while end < len(segment) and not segment[end].isspace() and segment[end] not in ";|&<>":
        end += 1
    return (segment[index:end] or None), end


def _has_unsafe_redirection(segment: str) -> bool:
    """輸出重導向只放行目標為 /dev/null，或 2>&1；其他一律視為寫入。"""
    index = 0
    length = len(segment)
    while index < length:
        char = segment[index]
        if char == "\\":
            index += 2
            continue
        if char in "'\"":
            quote = char
            index += 1
            while index < length and segment[index] != quote:
                if quote == '"' and segment[index] == "\\":
                    index += 1
                index += 1
            index = min(index + 1, length)
            continue
        if char == "&" and index + 1 < length and segment[index + 1] == ">":
            target_index = index + 1
            while target_index < length and segment[target_index] == ">":
                target_index += 1
            while target_index < length and segment[target_index].isspace():
                target_index += 1
            target, index = _parse_redirection_target(segment, target_index)
            if target != "/dev/null":
                return True
            continue
        if char == ">":
            fd_start = index
            while fd_start > 0 and segment[fd_start - 1].isdigit():
                fd_start -= 1
            target_index = index
            while target_index < length and segment[target_index] == ">":
                target_index += 1
            if target_index < length and segment[target_index] == "|":
                target_index += 1
            while target_index < length and segment[target_index].isspace():
                target_index += 1
            if target_index < length and segment[target_index] == "&":
                # 檔案描述符複製只放行 2>&1。
                if segment[fd_start:index] != "2" or not (
                    target_index + 1 < length and segment[target_index + 1] == "1"
                ):
                    return True
                index = target_index + 2
                continue
            target, index = _parse_redirection_target(segment, target_index)
            if target != "/dev/null":
                return True
            continue
        index += 1
    return False


def _shell_c_argument_is_complete(segment: str) -> bool:
    """-c 的參數只有被完整抓到時才交給遞迴檢查：引號內容，或未加引號且不含反斜線的單一參數。"""
    for match in _SHELL_C_PATTERN.finditer(segment):
        quoted, double_quoted, unquoted = match.groups()
        if quoted is not None or double_quoted is not None:
            return True
        if unquoted is not None and "\\" not in unquoted:
            return True
    return False


def _hit_segment_is_readonly(segment: str, *, in_pipeline_tail: bool = False) -> bool:
    if "$(" in segment or "`" in segment:
        return False
    if "<(" in segment or ">(" in segment:
        return False
    if _has_unsafe_redirection(segment):
        return False
    word, index = _first_command_word(segment)
    if word is None:
        return False
    if word in _SHELL_NAMES:
        return _shell_c_argument_is_complete(segment)
    if word in _SHUTDOWN_READONLY_COMMANDS:
        return True
    if in_pipeline_tail and word in _PIPELINE_TAIL_READONLY_COMMANDS:
        return True
    if word == "systemctl":
        return _systemctl_action(segment.split(), index) in _SYSTEMCTL_READONLY_ACTIONS
    return False


def _pattern_hit_blocked(command: str, pattern: re.Pattern[str]) -> bool:
    segments, is_pipe, unterminated = _split_command_segments(command)
    if unterminated and pattern.search(command):
        return True
    pipeline: list[str] = []
    pipelines: list[list[str]] = []
    for segment, pipe_after in zip(segments, [*is_pipe, False], strict=True):
        pipeline.append(segment)
        if not pipe_after:
            pipelines.append(pipeline)
            pipeline = []
    if pipeline:
        pipelines.append(pipeline)
    for group in pipelines:
        if not any(pattern.search(segment) for segment in group):
            continue
        # 管線只要有一段命中，後段也必須是唯讀指令，否則內容會被執行或寫出。
        for position, segment in enumerate(group):
            if not _hit_segment_is_readonly(segment, in_pipeline_tail=position > 0):
                return True
    return False


def _shutdown_passwd_block_reason(command: str) -> str | None:
    if _pattern_hit_blocked(command, _SHUTDOWN_PATTERN):
        return "關機或重啟指令"
    if _pattern_hit_blocked(command, _PASSWD_PATTERN):
        return "修改帳號密碼（passwd）"
    return None


def _cron_file_segment_blocked(segment: str) -> bool:
    """判斷含 /etc/cron* 的單一段指令是否應攔截。"""
    if re.search(r">>?\s*[\"']?/etc/cron", segment):
        return True
    tokens = segment.split()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"{", "!", "then", "do", "else", "elif", "if", "time"}:
            index += 1
            continue
        if token in {"sudo", "env"}:
            index += 1
            while index < len(tokens) and tokens[index].startswith("-") and tokens[index] != "-":
                flag = tokens[index]
                index += 1
                if flag in _SUDO_VALUED_FLAGS and "=" not in flag:
                    if index < len(tokens) and not tokens[index].startswith("-"):
                        index += 1
            continue
        if token in {"nohup", "exec"}:
            index += 1
            continue
        if token == "timeout":
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                flag = tokens[index]
                index += 1
                if flag in {"-k", "-s"} and index < len(tokens) and not tokens[index].startswith("-"):
                    index += 1
            if index < len(tokens) and not tokens[index].startswith("-"):
                index += 1  # 逾時長度
            continue
        if token in {"xargs", "watch", "nice"}:
            index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                flag = tokens[index]
                index += 1
                valued = (
                    (token == "watch" and flag in {"-n", "-i", "-p"})
                    or (token == "xargs" and flag in {"-I", "-n", "-P", "-a", "-d", "-L", "-s"})
                    or (token == "nice" and flag == "-n")
                )
                if valued and index < len(tokens) and not tokens[index].startswith("-"):
                    index += 1
            continue
        if re.match(r"^[A-Za-z_][\w]*=", token):
            index += 1
            continue
        break
    if index >= len(tokens):
        return True
    command = tokens[index].strip("\"'").rsplit("/", 1)[-1]
    if command in _SHELL_NAMES:
        # 交給 shell -c 的遞迴檢查判定內層指令；旗標可任意排列，
        # 例如 bash -x -c、sh -e -c，-c 之前可以有其他旗標。
        cursor = index + 1
        while cursor < len(tokens) and tokens[cursor].startswith("-") and tokens[cursor] != "-":
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", tokens[cursor]):
                return False
            cursor += 1
        return True
    if command == "sed":
        if re.search(r"(?:^|\s)-[A-Za-z]*i|--in-place", segment):
            return True
        # 引號內的腳本含 /etc/cron 時是 w 寫入，不是獨立的檔案參數。
        for quoted in re.findall(r"'[^']*'|\"[^\"]*\"", segment):
            if "/etc/cron" in quoted:
                return True
        return False
    return command not in _CRON_READONLY_COMMANDS


def _cron_file_access_blocked(command: str) -> bool:
    if "/etc/cron" not in command:
        return False
    for segment in re.split(r"&&|\|\||[;&|\n()]", command):
        if "/etc/cron" in segment and _cron_file_segment_blocked(segment):
            return True
    return False


# bash／sh -c 的內層指令也要檢查：外層是安全的 shell 呼叫，內層仍可能是
# reboot、passwd、crontab 寫入等危險指令。只抽取 -c 後的第一個引號或
# 未引號參數，再遞迴檢查；深度上限避免巢狀引號無限遞迴。
# 帶路徑的寫法（/usr/bin/bash）不必另外比對：名稱前面是 / 也會命中。多比對一段路徑
# 只會讓很長的 /-/-/-… 反覆回溯，把檢查拖慢。
_SHELL_C_PATTERN = re.compile(
    r"(?<![\w.-])(?:bash|sh|dash|ash|zsh|ksh)\b"
    r"(?:\s+(?:--[\w-]+(?:=\S+)?|-[A-Za-z]+))*?\s+-(?=[A-Za-z]*c)[A-Za-z]+\s+"
    r"(?:'([^']*)'|\"([^\"]*)\"|(\S+))"
)


def check_command(command: str) -> GuardResult:
    """檢查指令是否符合黑名單。

    Returns:
        GuardResult(allowed=True)  → 指令安全，可進入下一層
        GuardResult(allowed=False, reason=...) → 指令被攔截
    """
    return _check_command(command, depth=0)


def _check_command(command: str, *, depth: int) -> GuardResult:
    cmd = command.strip()
    if not cmd:
        return GuardResult(allowed=True)
    prefilter_hits = frozenset(
        pattern
        for pattern, _desc in _native_guard.dangerous_pattern_hits(cmd)
        if pattern in _PREFILTER_PATTERNS
    )
    for (pattern_text, desc), (pattern, _compiled_desc) in zip(
        _BLACKLIST_RULES, _COMPILED, strict=True
    ):
        if pattern_text in _PREFILTER_PATTERNS and pattern_text not in prefilter_hits:
            continue
        if pattern.search(cmd):
            return GuardResult(
                allowed=False,
                reason=f"指令含有危險操作（{desc}），已被安全機制攔截。",
            )
    shutdown_reason = _shutdown_passwd_block_reason(cmd)
    if shutdown_reason is not None:
        return GuardResult(
            allowed=False,
            reason=f"指令含有危險操作（{shutdown_reason}），已被安全機制攔截。",
        )
    if _cron_file_access_blocked(cmd):
        return GuardResult(
            allowed=False,
            reason="指令含有危險操作（修改排程），已被安全機制攔截。",
        )
    if depth < 5:
        for match in _SHELL_C_PATTERN.finditer(cmd):
            inner = next((group for group in match.groups() if group), None)
            if inner:
                inner_result = _check_command(inner, depth=depth + 1)
                if not inner_result.allowed:
                    return inner_result
    return GuardResult(allowed=True)
