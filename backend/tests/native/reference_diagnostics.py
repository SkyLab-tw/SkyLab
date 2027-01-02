"""敏感資訊遮蔽的 Python 參考實作。

正式環境用的是 Rust 版（``native/skylab_native/src/diagnostics.rs``）；這份
是搬過去之前的原始實作，只給差異測試與效能比較用。改遮蔽規則時兩邊要
一起改。
"""

from __future__ import annotations

import re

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
