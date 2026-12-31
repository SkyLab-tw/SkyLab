"""SSH 指令安全守衛 — 黑名單過濾層

設計原則：
  - 黑名單匹配到 → 立即回傳 blocked=True，不執行
  - 黑名單未匹配 → 允許進入下一層（執行前確認）
  - 使用 re.search 全文匹配（不依賴字首），避免繞過
"""

from __future__ import annotations

import re
from dataclasses import dataclass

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
_SHELL_AFTER = rf"{_PREFIXES}{_PATH_PREFIX}(ba)?sh\b"

_BLACKLIST_RULES: list[tuple[str, str]] = [
    # (pattern, 中文說明)
    # 遞迴與強制旗標只要出現在同一段 rm 指令內就攔截，不限同一個旗標群組
    # 或短選項：rm -r -f、rm --recursive --force 與 rm -rf 效果相同。
    (
        r"(?<![\w.-])rm\b"
        r"(?=[^;&|\n]*?(?:\s-[a-zA-Z]*[rR][a-zA-Z]*(?=\s|;|&|\||\)|'|$)|\s--recursive\b))"
        r"(?=[^;&|\n]*?(?:\s-[a-zA-Z]*f[a-zA-Z]*(?=\s|;|&|\||\)|'|$)|\s--force\b))",
        "遞迴強制刪除（rm -rf）",
    ),
    (r"\bmkfs\b", "格式化磁碟（mkfs）"),
    (r"\bdd\b.+of=/dev/", "磁碟覆寫（dd ... of=/dev/）"),
    (
        rf"{_CMD_POS}{_PATH_PREFIX}(?:shutdown|reboot|halt|poweroff)\b"
        rf"|{_CMD_POS}{_PATH_PREFIX}init\s+[06]\b"
        rf"|{_CMD_POS}{_PATH_PREFIX}systemctl\s+(?:--\S+\s+|-[A-Za-z]+\s+)*"
        rf"(?:reboot|poweroff|halt)\b",
        "關機或重啟指令",
    ),
    (rf"{_CMD_POS}{_PATH_PREFIX}passwd\b", "修改帳號密碼（passwd）"),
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
        r"\biptables\s+(?:-F|--flush)\b|\bufw\s+(?:--force\s+)?disable\b"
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
    if command in {"sh", "bash"}:
        # 交給 shell -c 的遞迴檢查判定內層指令。
        if index + 1 < len(tokens) and re.match(r"^-[A-Za-z]*c[A-Za-z]*$", tokens[index + 1]):
            return False
        return True
    if command == "sed":
        return bool(re.search(r"(?:^|\s)-[A-Za-z]*i(?:\s|$)|--in-place", segment))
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
_SHELL_C_PATTERN = re.compile(
    r"(?<![\w.-])(?:/(?:[A-Za-z0-9_.\-]+/)+)?(?:ba)?sh\b"
    r"(?:\s+(?:-[A-Za-z]*c[A-Za-z]*|--login|-i|-s))+\s+"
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
    for pattern, desc in _COMPILED:
        if pattern.search(cmd):
            return GuardResult(
                allowed=False,
                reason=f"指令含有危險操作（{desc}），已被安全機制攔截。",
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
