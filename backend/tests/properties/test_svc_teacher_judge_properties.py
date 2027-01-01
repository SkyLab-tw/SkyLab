"""AI 導師檢查（teacher judge）的不變量：執行位置、指令白名單、腳本編譯。

只測 ``check_plan_contract``／``deterministic_compiler``／``execution_paths`` 的純邏輯；
產生的檢查腳本只在本行程 ``exec`` 定義（不跑 ``main``），不碰學生機器、資料庫或網路。
"""

from __future__ import annotations

import ast
import copy
import json
import re
import string
from typing import Any

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from app.ai.teacher_judge import deterministic_compiler as dc
from app.ai.teacher_judge.check_plan_contract import (
    reconcile_finalizer_locations,
    typed_step_issues,
)
from app.ai.teacher_judge.execution_paths import (
    absolute_execution_path,
    is_generated_location_gap,
)
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricAnalysis,
    TeacherJudgeRubricCheckStep,
    TeacherJudgeRubricItem,
    TeacherJudgeTypedCheckStep,
)
from app.ai.teacher_judge.script_policy import (
    PEER_IP_TOKEN,
    RAW_RESULT_LIMIT,
    SHELL_LAUNCHERS,
)

# ── 共用策略 ──────────────────────────────────────────────────────────────

_WORD_ALPHABET = string.ascii_letters + string.digits + "._-"
words = st.text(alphabet=_WORD_ALPHABET, min_size=1, max_size=10)
# 相對路徑：不以 / 或磁碟代號開頭，也不以 - 開頭（免得被當成選項）
relative_paths = st.lists(words, min_size=1, max_size=3).map("/".join).filter(
    lambda value: not value.startswith("-") and not absolute_execution_path(value)
)
posix_absolute_paths = st.lists(words, min_size=1, max_size=3).map(
    lambda parts: "/" + "/".join(parts)
)
drive_absolute_paths = st.tuples(
    st.sampled_from("CDcd"), st.lists(words, min_size=1, max_size=3)
).map(lambda pair: f"{pair[0]}:\\" + "\\".join(pair[1]))
absolute_paths = st.one_of(posix_absolute_paths, drive_absolute_paths)
any_paths = st.one_of(relative_paths, absolute_paths, st.text(max_size=20))

# 隨機 argv：白名單指令加上常見選項、路徑與任意字串混在一起
_COMMANDS = sorted(dc._READ_ONLY_COMMANDS) + ["bash", "rm", "./run.sh", "C:\\x\\py.exe"]
_TOKENS = [
    "-", "--", "-c", "-C", "-f", "-e", "-i", "-I", "-L", "-cp", "-jar", "-h",
    "--file", "--file=", "--host", "-T", "-x", "-r", "-n", "status", "compose",
    "config", "diff", "--no-index", "run", "verify", "-in", "=", ":", "a::b",
    "--version", "--help", "-H", "-P", "(", "!", "-newer", "-nt",
]
argv_tokens = st.one_of(st.sampled_from(_TOKENS), any_paths, words)
random_argv = st.builds(
    lambda head, rest: [head, *rest],
    st.sampled_from(_COMMANDS),
    st.lists(argv_tokens, max_size=8),
)

_GAP_SHAPE = re.compile(r"(?:程式／檔案|檔案)「.*」的絕對路徑", re.DOTALL)


def _collector_for(path: str, kind: str) -> dict[str, Any]:
    return {"type": kind, "path": path}


# ── 絕對路徑判斷 ──────────────────────────────────────────────────────────


@given(value=st.text(max_size=30))
def test_absolute_path_is_posix_root_or_drive_root(value: str) -> None:
    """絕對路徑只認「/ 開頭」或「磁碟代號:/ 開頭」，反斜線與斜線視為相同。"""
    normalized = value.replace("\\", "/")
    expected = bool(value.strip()) and (
        normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized) is not None
    )
    assert absolute_execution_path(value) is expected
    assert absolute_execution_path(value.replace("/", "\\")) is absolute_execution_path(
        value.replace("\\", "/")
    )


@given(value=st.one_of(st.none(), st.integers(), st.lists(st.text()), st.binary()))
def test_absolute_path_check_is_false_for_non_strings(value: object) -> None:
    """不是字串的值一律不算路徑，也不會拋例外。"""
    assert absolute_execution_path(value) is False


# ── 執行位置（missing_execution_location）────────────────────────────────


@given(
    kind=st.sampled_from(["file_text", "file_stat"]),
    path=any_paths,
    cwd=st.one_of(st.none(), absolute_paths, relative_paths),
)
def test_file_collectors_need_an_absolute_path_and_ignore_cwd(
    kind: str, path: str, cwd: str | None
) -> None:
    """檔案收集器沒有絕對路徑就報一個缺口；工作目錄完全不參與判斷。

    Regression: 42b2286a 之前相對路徑配上絕對的 cwd 就算「找得到」，
    改成檔案與程式位置一律要絕對路徑、不套用工作目錄。
    """
    collector = _collector_for(path, kind)
    gaps = dc.missing_execution_location(collector)
    assert dc.missing_execution_location({**collector, "cwd": cwd}) == gaps
    located = (
        bool(path.strip())
        and not path.startswith(("~", "$"))
        and absolute_execution_path(path)
    )
    if located:
        assert gaps == []
    else:
        assert len(gaps) == 1
        assert _GAP_SHAPE.fullmatch(gaps[0])


@given(argv=random_argv, cwd=st.one_of(absolute_paths, relative_paths))
def test_command_location_check_is_total_and_ignores_cwd(
    argv: list[str], cwd: str
) -> None:
    """任何字串 argv 都判得出缺口清單（不拋例外、不重複、不含 stdin 的 -），cwd 不影響結果。

    Regression: 42b2286a 移除 cwd：程式與檔案位置不再依工作目錄補成完整路徑。
    """
    collector = {"type": "command", "argv": argv}
    gaps = dc.missing_execution_location(collector)
    assert dc.missing_execution_location({**collector, "cwd": cwd}) == gaps
    assert len(gaps) == len(set(gaps))
    assert "程式／檔案「-」的絕對路徑" not in gaps
    for gap in gaps:
        assert _GAP_SHAPE.fullmatch(gap)


@given(
    command=st.sampled_from(["cat", "wc", "md5sum", "sha256sum", "cksum", "readlink"]),
    before=st.lists(st.one_of(relative_paths, absolute_paths), max_size=4),
    after=st.lists(
        st.one_of(relative_paths, absolute_paths, words.map(lambda w: "-" + w)),
        max_size=3,
    ),
    separator=st.booleans(),
)
def test_file_reading_commands_report_exactly_their_relative_operands(
    command: str,
    before: list[str],
    after: list[str],
    separator: bool,
) -> None:
    """讀檔指令的缺口恰好是不是絕對路徑的檔名（照出現順序、去重）；``--`` 之後的也算檔名。

    Regression: e05f66ec 起讀檔指令的 operand 也要能定位，相對檔名不再默默放行。
    """
    operands = before + (after if separator else [])
    argv = [command, *before, *(["--", *after] if separator else [])]
    expected = [
        f"程式／檔案「{path}」的絕對路徑"
        for path in dict.fromkeys(
            path for path in operands
            if path.startswith(("~", "$")) or not absolute_execution_path(path)
        )
    ]
    assert dc.missing_execution_location({"type": "command", "argv": argv}) == expected


_INTERPRETER_FLAG = {
    "python3": "-u", "python": "-u", "node": "--trace-warnings",
    "ruby": "-w", "perl": "-w", "php": "-n",
}
_INTERPRETER_EXT = {
    "python3": ".py", "python": ".py", "node": ".js", "ruby": ".rb",
    "perl": ".pl", "php": ".php",
}


@given(
    interpreter=st.sampled_from(sorted(_INTERPRETER_FLAG)),
    name=relative_paths,
    with_flag=st.booleans(),
    absolute=st.booleans(),
)
def test_interpreter_scripts_must_be_absolute(
    interpreter: str, name: str, with_flag: bool, absolute: bool
) -> None:
    """直譯器要執行的腳本必須是絕對路徑；相對路徑一定列為缺口，絕對路徑不列。

    Regression: e05f66ec 要求可執行檔的位置；42b2286a 之後也不再用 cwd 補。
    """
    script = name + _INTERPRETER_EXT[interpreter]
    if absolute:
        script = "/srv/" + script
    argv = [interpreter, *([_INTERPRETER_FLAG[interpreter]] if with_flag else []), script]
    gaps = dc.missing_execution_location({"type": "command", "argv": argv})
    gap = f"程式／檔案「{script}」的絕對路徑"
    assert (gap in gaps) is (not absolute)
    if absolute:
        assert gaps == []


@given(head=relative_paths.filter(lambda value: "/" in value), rest=st.lists(words, max_size=2))
def test_program_given_by_relative_path_is_a_gap(head: str, rest: list[str]) -> None:
    """argv[0] 寫成相對路徑（含 / 或 \\）時，程式本身就是缺口。"""
    gaps = dc.missing_execution_location({"type": "command", "argv": [head, *rest]})
    assert f"程式／檔案「{head}」的絕對路徑" in gaps


# (指令, 產生 argv 的函式)：選項值是檔案位置的寫法
_OPTION_PATH_CASES: list[tuple[str, Any]] = [
    ("git -C", lambda p: ["git", "-C", p, "status"]),
    ("git --git-dir=", lambda p: ["git", f"--git-dir={p}", "log"]),
    ("compose -f", lambda p: ["docker", "compose", "-f", p, "ps"]),
    ("compose --file=", lambda p: ["docker", "compose", f"--file={p}", "config"]),
    ("nginx -c", lambda p: ["nginx", "-t", "-c", p]),
    ("openssl -in", lambda p: ["openssl", "x509", "-in", p, "-noout"]),
    ("ssh-keygen -f", lambda p: ["ssh-keygen", "-l", "-f", p]),
    ("java -jar", lambda p: ["java", "-jar", p]),
    ("journalctl --directory", lambda p: ["journalctl", "--directory", p]),
    ("grep -f", lambda p: ["grep", "-f", p, "/var/log/syslog"]),
]


@given(
    case=st.sampled_from(_OPTION_PATH_CASES),
    relative=relative_paths,
    absolute=posix_absolute_paths,
)
def test_paths_inside_command_options_must_be_absolute(
    case: tuple[str, Any], relative: str, absolute: str
) -> None:
    """指令選項裡的檔案位置（git -C、compose -f、nginx -c…）相對就是缺口，換成絕對就沒有。

    Regression: 957afa96 從選項抽出檔案路徑參與驗證，之前 ``git -C repo status``
    這類相對位置會被當成已定位。
    """
    _label, build = case
    relative_gaps = dc.missing_execution_location({"type": "command", "argv": build(relative)})
    assert f"程式／檔案「{relative}」的絕對路徑" in relative_gaps
    assert dc.missing_execution_location({"type": "command", "argv": build(absolute)}) == []


# ── 缺口文字與「我們產生的缺口」辨識要一致 ─────────────────────────────


_NO_CORNER = st.text(
    alphabet=st.characters(exclude_categories=("Cs",), exclude_characters="」"),
    min_size=1,
    max_size=20,
)


@given(kind=st.sampled_from(["file_text", "file_stat"]), path=_NO_CORNER)
def test_generated_file_gaps_are_recognised_as_generated(kind: str, path: str) -> None:
    """檔案收集器產生的缺口文字，都要被 ``is_generated_location_gap`` 認出來。

    定稿核對（``reconcile_finalizer_locations``）靠它在路徑補齊後把舊缺口移除；
    認不出來的缺口會一直留在 missing_information。
    """
    for gap in dc.missing_execution_location(_collector_for(path, kind)):
        assert is_generated_location_gap(gap)


_PLAIN_TOKEN = st.text(alphabet=_WORD_ALPHABET + "/\\~$", min_size=1, max_size=12)


@given(
    head=st.sampled_from(_COMMANDS),
    rest=st.lists(st.one_of(st.sampled_from([t for t in _TOKENS if t not in {"=", ":", "a::b", "--file="}]), _PLAIN_TOKEN), max_size=6),
    tail=words.filter(lambda value: not value.startswith("-")),
)
def test_generated_command_gaps_are_recognised_as_generated(
    head: str, rest: list[str], tail: str
) -> None:
    """指令收集器產生的缺口文字（沒有懸空選項時）都要被認成「我們產生的缺口」。"""
    argv = [head, *rest, tail]
    for gap in dc.missing_execution_location({"type": "command", "argv": argv}):
        assert is_generated_location_gap(gap), gap


@pytest.mark.parametrize(
    "collector",
    [
        # 選項放在最後沒有值：路徑是空字串
        {"type": "command", "argv": ["nginx", "-t", "-c"]},
        # 檔名含全形右引號
        {"type": "file_stat", "path": "作業「一」.py"},
        # 指令 operand 含全形右引號
        {"type": "command", "argv": ["cat", "作業「一」.txt"]},
        # 路徑含換行：辨識的 ``.*`` 要能跨行（re.DOTALL）
        {"type": "file_stat", "path": "作業\n一.py"},
    ],
)
def test_degenerate_gap_text_is_recognised(collector: dict[str, Any]) -> None:
    """空路徑、含「」」或換行的路徑產生的缺口，辨識函式也要認得。

    ``missing_execution_location`` 對這些路徑都照樣組出缺口文字；
    辨識函式若認不出，定稿核對就清不掉舊缺口，項目會停在 partial。
    """
    gaps = dc.missing_execution_location(collector)
    assert gaps
    for gap in gaps:
        assert is_generated_location_gap(gap)


@pytest.mark.parametrize(
    "gap",
    [
        # 舊格式的路徑也可能是空字串或含「」」
        "程式／檔案「」的完整路徑，或所在工作目錄與相對路徑",
        "檔案「作業「一」.py」的完整路徑（或提供工作目錄與相對路徑）",
    ],
)
def test_legacy_gap_text_with_degenerate_path_is_recognised(gap: str) -> None:
    assert is_generated_location_gap(gap)


@pytest.mark.parametrize(
    "value",
    [
        "檔案「main.py」的絕對路徑，請老師補上",
        "檔案「main.py」",
        "老師說的路徑缺口",
    ],
)
def test_non_generated_text_is_not_recognised(value: str) -> None:
    """放寬路徑部分後，整句仍要與缺口格式完全相符才算我們產生的。"""
    assert not is_generated_location_gap(value)


# ── 指令白名單（_command_argv_issue）─────────────────────────────────────

_CONTROL_TOKENS = ("|", ">", "<", "$(", "`", "&&", ";")


@given(
    argv=random_argv,
    token=st.sampled_from(_CONTROL_TOKENS),
    position=st.integers(min_value=0, max_value=8),
    prefix=st.text(max_size=4),
)
def test_shell_control_characters_are_always_rejected(
    argv: list[str], token: str, position: int, prefix: str
) -> None:
    """argv 任何一段含管線、轉向、命令替換或串接符號，一律不放行。"""
    index = min(position, len(argv) - 1)
    tampered = list(argv)
    tampered[index] = prefix + token + tampered[index]
    assert dc._command_argv_issue(tampered) is not None


@given(
    launcher=st.sampled_from(sorted(SHELL_LAUNCHERS)),
    directory=st.sampled_from(["", "/bin/", "/usr/bin/", "C:\\Windows\\System32\\"]),
    rest=st.lists(words, max_size=3),
)
def test_shell_launchers_are_rejected_even_with_a_directory(
    launcher: str, directory: str, rest: list[str]
) -> None:
    """bash／sh／powershell 這類 shell 不論寫不寫目錄、大小寫，都不放行。"""
    assert dc._command_argv_issue([directory + launcher.upper(), *rest]) is not None
    assert dc._command_argv_issue([directory + launcher, *rest]) is not None


@given(command=words, rest=st.lists(words, max_size=3))
def test_commands_outside_the_whitelist_are_rejected(command: str, rest: list[str]) -> None:
    """不在唯讀白名單的指令一律拒絕（白名單，不是黑名單）。"""
    assume(command.strip().lower() not in dc._READ_ONLY_COMMANDS)
    assert dc._command_argv_issue([command, *rest]) is not None


_LOCAL = {"localhost", "127.0.0.1", "::1"}
domain_names = st.from_regex(r"[a-z][a-z0-9]{0,8}(\.[a-z]{2,5}){1,2}", fullmatch=True)
ipv4_hosts = st.ip_addresses(v=4).map(str)
remote_hosts = st.one_of(domain_names, ipv4_hosts).filter(
    lambda host: host.strip("[]").lower() not in _LOCAL
)

_PING_FLAGS = st.lists(
    st.sampled_from([["-n"], ["-q"], ["-4"], ["-c", "3"], ["-W", "2"], ["-c1"], ["-nq"]]),
    max_size=3,
).map(lambda groups: [flag for group in groups for flag in group])


def _probe_argvs(host: str, flags: list[str]) -> list[list[str]]:
    return [
        ["ping", *flags, host],
        ["ping6", *flags, host],
        ["traceroute", "-n", host],
        ["tracepath", host],
        ["nc", "-z", host, "22"],
        ["nc", "-zv", "-w", "3", host, "80"],
        ["curl", "-s", f"http://{host}/"],
        ["curl", "--url", f"https://{host}:8443/health"],
        ["wget", "--spider", f"http://{host}/"],
        ["wget", "-q", "-O", "-", f"{host}/index.html"],
        ["dig", f"@{host}", "example.com"],
        ["nslookup", "example.com", host],
        ["host", "example.com", host],
        ["psql", "-h", host, "-c1"][:3],
        ["psql", f"-h{host}"],
        ["pg_isready", "--host", host],
        ["mysql", f"--host={host}"],
        ["redis-cli", "-h", host, "ping"],
        ["psql", f"postgresql://u@{host}/db"],
        ["psql", f"host={host} dbname=x"],
        ["git", "-C", "/srv/app", "remote", "show", f"http://{host}:8080/"],
        ["pip", "list", "--outdated", "--index-url", f"http://{host}:8080/"],
        ["npm", "view", "x", "--registry", f"http://{host}:8080/"],
        ["npm", "view", f"http://{host}:8080/x.tgz"],
    ]


@given(host=remote_hosts, flags=_PING_FLAGS)
def test_network_probes_never_reach_a_remote_host(host: str, flags: list[str]) -> None:
    """會主動連線的工具（ping、nc、curl、dig、資料庫客戶端…）目標不是本機就拒絕。

    Regression: 8eea37ef 之前目標不設限，整班學生機可以被拿來當內網掃描跳板。
    """
    for argv in _probe_argvs(host, flags):
        assert dc._command_argv_issue(argv) is not None, argv


@given(host=st.sampled_from(sorted(_LOCAL)), flags=_PING_FLAGS)
def test_the_same_probes_against_localhost_are_allowed(host: str, flags: list[str]) -> None:
    """同樣的寫法改成本機就放行，上面的拒絕不是因為寫法本身錯。"""
    url_host = f"[{host}]" if ":" in host else host
    allowed = [
        ["ping", *flags, host],
        ["nc", "-z", host, "22"],
        ["curl", "-s", f"http://{url_host}/"],
        ["dig", f"@{host}", "example.com"],
        ["redis-cli", "-h", host, "ping"],
        ["psql", "-h", host],
    ]
    for argv in allowed:
        assert dc._command_argv_issue(argv) is None, argv


@given(
    host=remote_hosts,
    form=st.sampled_from([
        lambda h: ["psql", f"postgresql://{h}/db"],
        lambda h: ["psql", f"postgres://u:p@{h}:5432/db"],
        lambda h: ["pg_isready", "-d", f"host={h} port=5432"],
        lambda h: ["psql", f"hostaddr={h} dbname=x"],
        lambda h: ["redis-cli", "-u", f"redis://{h}:6379", "ping"],
    ]),
)
def test_database_connection_strings_never_reach_a_remote_host(host: str, form: Any) -> None:
    """資料庫客戶端的 URI 主機與 conninfo 的 host=／hostaddr= 不是本機就拒絕。

    Regression: 8eea37ef 資料庫客戶端的 -h／--host／URI／conninfo host= 只能本機或 unix socket。
    """
    assert dc._command_argv_issue(form(host)) is not None


@pytest.mark.parametrize(
    "argv",
    [
        ["psql", "postgresql:///db?host=evil.example"],
        ["psql", "postgresql://localhost/db?host=10.0.0.5"],
        ["pg_isready", "-d", "postgresql:///db?hostaddr=10.0.0.5"],
    ],
)
def test_libpq_uri_query_host_is_checked(argv: list[str]) -> None:
    """URI 的 ``?host=``（libpq 的連線參數，會蓋過或補上主機）也必須是本機。

    8eea37ef 的說明：「psql／pg_isready … 的 -h／--host／URI／conninfo host= 只能本機或
    unix socket」；``_db_host_issue`` 對含 ``://`` 的參數只看 ``urlparse().hostname``，
    主機留空、改寫在查詢字串裡就繞過了。
    """
    assert dc._command_argv_issue(argv) is not None


@given(command=st.sampled_from(["traceroute", "tracepath", "ping6", "nc"]))
def test_only_ping_may_target_the_peer_token(command: str) -> None:
    """跨節點只有 ping 可以接 ``{{peer.ip}}``，其他探測工具不行。"""
    assert dc._command_argv_issue(["ping", "-c", "1", PEER_IP_TOKEN]) is None
    argv = [command, "-z", PEER_IP_TOKEN, "22"] if command == "nc" else [command, PEER_IP_TOKEN]
    assert dc._command_argv_issue(argv) is not None


_INTERPRETERS = sorted(dc._INTERPRETER_SHORT_RULES)


@given(interpreter=st.sampled_from(_INTERPRETERS), data=st.data())
def test_interpreter_inline_code_is_rejected_in_any_flag_cluster(
    interpreter: str, data: st.DataObject
) -> None:
    """直譯器的 inline code／eval 旗標（python -c、node -e、perl -e…）混在合併旗標裡也擋得到。"""
    denied, value_letters = dc._INTERPRETER_SHORT_RULES[interpreter]
    harmless = [
        letter for letter in string.ascii_letters
        if letter not in value_letters and letter not in denied
    ]
    before = data.draw(st.lists(st.sampled_from(harmless), max_size=3))
    letter = data.draw(st.sampled_from(denied))
    after = data.draw(st.lists(st.sampled_from(string.ascii_letters), max_size=3))
    cluster = "-" + "".join(before) + letter + "".join(after)
    code = data.draw(words)
    assert dc._command_argv_issue([interpreter, cluster, code]) is not None


# 直譯器白名單外的長旗標一律拒絕，這裡直接列出要驗證的危險寫法，
# 不依賴編譯器模組裡的常數。
_INTERPRETER_DENIED_LONG_OPTIONS = (
    "--command", "--eval", "--print", "--require", "--import", "--loader",
    "--experimental-loader", "--exec", "--module", "--run",
)


@given(
    interpreter=st.sampled_from(_INTERPRETERS),
    option=st.sampled_from(_INTERPRETER_DENIED_LONG_OPTIONS),
    inline=st.booleans(),
)
def test_interpreter_long_eval_options_are_rejected(
    interpreter: str, option: str, inline: bool
) -> None:
    """``--eval``、``--require`` 這類長旗標不論 ``=值`` 或分開寫都拒絕。"""
    argv = [interpreter, f"{option}=x"] if inline else [interpreter, option, "x"]
    assert dc._command_argv_issue(argv) is not None


# ── sed 腳本 ──────────────────────────────────────────────────────────────

_SED_DELIMITERS = "/|#,:@"


@given(
    delimiter=st.sampled_from(_SED_DELIMITERS),
    data=st.data(),
    flags=st.text(alphabet="gpiImMew0123456789 ", max_size=4),
    address=st.sampled_from(["", "1", "$", "1,5", "/x/", "2,$", "3~2"]),
)
def test_sed_substitution_is_read_only_iff_its_flags_are_safe(
    delimiter: str, data: st.DataObject, flags: str, address: str
) -> None:
    """``s/a/b/旗標`` 只有旗標都在安全清單（沒有 e、w）時才算唯讀。"""
    body_alphabet = "".join(ch for ch in string.ascii_letters + " .*" if ch != delimiter)
    pattern = data.draw(st.text(alphabet=body_alphabet, max_size=5))
    replacement = data.draw(st.text(alphabet=body_alphabet, max_size=5))
    script = f"{address}s{delimiter}{pattern}{delimiter}{replacement}{delimiter}{flags}"
    expected = set(flags.strip()) <= dc._SED_SUBSTITUTE_FLAGS
    assert dc._sed_script_is_read_only(script) is expected


@given(script=st.text(max_size=20), at=st.integers(min_value=0, max_value=20))
def test_multi_line_sed_scripts_are_never_read_only(script: str, at: int) -> None:
    """含換行的 sed 腳本（可以塞第二個指令）一律不算唯讀。"""
    index = min(at, len(script))
    assert not dc._sed_script_is_read_only(script[:index] + "\n" + script[index:])


# ── 產生的 Python 程式碼 ──────────────────────────────────────────────────

_JSON_NAMES = {"null", "true", "false"}
# surrogate 寫不成 UTF-8 的腳本檔，NUL 進不了 argv
safe_text = st.text(
    alphabet=st.characters(exclude_categories=("Cs",), exclude_characters="\x00"),
    min_size=1,
    max_size=24,
).filter(lambda value: value.strip() != "")


@given(
    value=st.one_of(
        st.none(), st.text(), st.integers(), st.booleans(),
        st.floats(allow_nan=False, allow_infinity=False),
    )
)
def test_python_literal_round_trips(value: object) -> None:
    """``_python_literal`` 產生的字面值放回 Python 解析得到同一個值（None 不會變成 null）。

    目前只用在 peer_node_key（字串或 None）；無限大不是 Python 字面值，不在範圍內。

    Regression: ef2c1e45 用 JSON 字面值嵌進 Python，沒有 cwd 時產生 ``null``，
    每一個步驟執行時都 NameError。
    """
    assert ast.literal_eval(dc._python_literal(value)) == value


def _collector_dumps() -> st.SearchStrategy[dict[str, Any]]:
    command = st.builds(
        lambda argv, timeout: {"type": "command", "argv": argv, "timeout_seconds": timeout},
        st.lists(safe_text, min_size=1, max_size=4),
        st.integers(min_value=1, max_value=300),
    )
    file_text = st.builds(
        lambda path, mode, lines: {
            "type": "file_text", "path": path, "read_mode": mode,
            **({"lines": lines} if mode != "full" else {}),
        },
        safe_text,
        st.sampled_from(["full", "head", "tail"]),
        st.integers(min_value=1, max_value=1000),
    )
    file_stat = st.builds(lambda path: {"type": "file_stat", "path": path}, safe_text)
    http = st.builds(
        lambda method, port, tail: {
            "type": "localhost_http", "method": method,
            "url": f"http://127.0.0.1:{port}/{tail}",
        },
        st.sampled_from(["GET", "HEAD"]),
        st.integers(min_value=1, max_value=65535),
        st.text(alphabet=string.ascii_letters + "/-_", max_size=8),
    )
    peer = st.just({"type": "peer_ping"})
    return st.one_of(command, file_text, file_stat, http, peer)


def _canonical_step(step_id: str, title: str, raw_collector: dict[str, Any], peer: str | None) -> dict[str, Any]:
    collector = TeacherJudgeTypedCheckStep.model_validate(
        {"id": "x", "title": "x", "collector": raw_collector}
    ).collector.model_dump(mode="json")
    return {
        "id": step_id,
        "title": title,
        "collector": collector,
        "judgement_mode": "system",
        "peer_node_key": peer,
    }


canonical_steps = st.builds(
    _canonical_step,
    safe_text,
    safe_text,
    _collector_dumps(),
    st.one_of(st.none(), safe_text),
)


def _names(source: str) -> set[str]:
    return {node.id for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Name)}


@settings(max_examples=60)
@given(step=canonical_steps, indexes=st.tuples(*(st.integers(0, 50),) * 3))
def test_rendered_step_function_is_valid_python_without_json_names(
    step: dict[str, Any], indexes: tuple[int, int, int]
) -> None:
    """任何 id、標題、argv、路徑、peer（含 None）組出的步驟函式都是合法 Python，
    而且不會出現 ``null``／``true``／``false`` 這種 JSON 名稱。

    Regression: ef2c1e45 ``run_command(argv, null, 30)``／``context['peers'][null]``
    在執行時 NameError。
    """
    source = dc._render_step_function(*indexes, step)
    assert not (_names(source) & _JSON_NAMES)


plans = st.lists(
    st.lists(canonical_steps, min_size=1, max_size=3), min_size=1, max_size=3
).map(
    lambda items: {
        "schema_version": dc.CHECK_PLAN_SCHEMA_VERSION,
        "compiler_version": dc.DETERMINISTIC_COMPILER_VERSION,
        "items": [
            {
                "id": f"item-{index}",
                "title": f"item {index}",
                "target_node_key": "web",
                "peer_node_key": None,
                "judgement_mode": "system",
                "check_steps": steps,
            }
            for index, steps in enumerate(items)
        ],
    }
)


def _script_namespace(plan: dict[str, Any]) -> dict[str, Any]:
    namespace: dict[str, Any] = {"__name__": "teacher_judge_property_test"}
    exec(compile(dc._render_script(plan), "<teacher-judge-script>", "exec"), namespace)  # noqa: S102
    return namespace


@settings(max_examples=30)
@given(plan=plans)
def test_rendered_script_embeds_the_plan_exactly(plan: dict[str, Any]) -> None:
    """編譯出的腳本是合法 Python，裡面的 PLAN 與輸入的計畫完全相同，也沒有 JSON 名稱。"""
    source = dc._render_script(plan)
    assert not (_names(source) & _JSON_NAMES)
    namespace = _script_namespace(plan)
    assert namespace["PLAN"] == json.loads(json.dumps(plan))
    assert 64 <= namespace["RESULT_TEXT_LIMIT"] <= 4000


@settings(max_examples=25)
@given(
    count=st.integers(min_value=1, max_value=60),
    step_id=st.text(alphabet=st.characters(exclude_categories=("Cs",)), min_size=1, max_size=120),
    title=st.text(alphabet=st.characters(exclude_categories=("Cs",)), min_size=1, max_size=240),
)
def test_worst_case_script_output_fits_the_executor_budget(
    count: int, step_id: str, title: str
) -> None:
    """每一項證據都塞滿最貴的字元（JSON 一個字 6 位元組）時，腳本輸出仍不超過執行端上限；
    放不下時在編譯階段就擋下，不會產生超量的腳本。

    Regression: 24eb065c 之前結果固定截 4000 字，步驟多時整份輸出超過執行端上限。
    """
    step = _canonical_step(step_id, title, {"type": "file_stat", "path": "/x"}, None)
    plan = {
        "schema_version": dc.CHECK_PLAN_SCHEMA_VERSION,
        "compiler_version": dc.DETERMINISTIC_COMPILER_VERSION,
        "items": [{
            "id": "item", "title": "t", "target_node_key": "web", "peer_node_key": None,
            "judgement_mode": "system", "check_steps": [step] * count,
        }],
    }
    try:
        namespace = _script_namespace(plan)
    except dc.CheckPlanContractError:
        return
    worst = "\x00" * 100_000
    checks = [
        namespace["record_check"](step_id, title, "collected", worst, worst)
        for _ in range(count)
    ]
    result = {
        "schema_version": "teacher_judge_result.v1",
        "metadata": {"timestamp": "2026-12-20T00:00:00.000000+00:00", "platform": "\x00" * 240},
        "summary": f"{count} checks collected",
        "checks": checks,
        "errors": [namespace["truncate_output"](worst, 128) for _ in range(count)],
    }
    assert len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= RAW_RESULT_LIMIT


@given(counts=st.lists(st.integers(min_value=1, max_value=40), min_size=2, max_size=2))
def test_result_text_limit_never_grows_with_more_steps(counts: list[int]) -> None:
    """步驟越多，每項證據分到的字數只會變少或不變，且永遠落在 64–4000。"""
    small, large = sorted(counts)

    def limit(count: int) -> int | None:
        steps = [{"id": "s", "title": "t"}] * count
        try:
            return dc._result_text_limit({"items": [{"check_steps": steps}]})
        except dc.CheckPlanContractError:
            return None

    small_limit, large_limit = limit(small), limit(large)
    for value in (small_limit, large_limit):
        assert value is None or 64 <= value <= 4000
    if small_limit is None:
        assert large_limit is None
    elif large_limit is not None:
        assert large_limit <= small_limit


# ── 產生的 judge()：老師模式保留證據 ─────────────────────────────────────


@pytest.fixture(scope="module")
def judge_namespace() -> dict[str, Any]:
    plan = {
        "schema_version": dc.CHECK_PLAN_SCHEMA_VERSION,
        "compiler_version": dc.DETERMINISTIC_COMPILER_VERSION,
        "items": [{
            "id": "i", "title": "t", "target_node_key": "web", "peer_node_key": None,
            "judgement_mode": "teacher",
            "check_steps": [_canonical_step("s", "t", {"type": "file_stat", "path": "/x"}, None)],
        }],
    }
    return _script_namespace(plan)


json_scalars = st.one_of(
    st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False), st.text(max_size=10)
)


@given(value=json_scalars)
def test_teacher_mode_evidence_keeps_falsy_values(
    judge_namespace: dict[str, Any], value: object
) -> None:
    """老師核查模式的證據就是收集到的值本身：0、False、空字串都照原樣顯示，只有 None 是空白。

    Regression: 8d00c9b5 原本寫成 ``str(value or '')``，檔案不存在（False）、
    數值 0 都被顯示成空白。
    """
    status, evidence, _raw = judge_namespace["judge"](
        {"judgement_mode": "teacher"}, {"ok": True, "value": value, "raw": {}}
    )
    assert status == "collected"
    assert evidence == ("" if value is None else str(value))


@given(
    returncode=st.integers(min_value=-255, max_value=255),
    kind=st.sampled_from(["returncode_equals", "text_equals", "text_contains"]),
    mode=st.sampled_from(["system", "teacher"]),
    expected=st.integers(min_value=-3, max_value=3),
)
def test_nonzero_returncode_is_unknown_unless_it_is_the_assertion(
    judge_namespace: dict[str, Any], returncode: int, kind: str, mode: str, expected: int
) -> None:
    """指令結束碼不是 0 時，除非斷言本身就是「結束碼等於」，結果一律是 unknown（command_failed）。

    Regression: 6ad4a9e9 之前非 0 結束碼仍拿 stdout 比對文字，失敗的指令可能被判通過。
    """
    assertion = {"type": kind, "expected": expected if kind == "returncode_equals" else "x"}
    collected = {
        "ok": True, "value": "x", "stdout": "x", "stderr": "boom",
        "returncode": returncode, "raw": {},
    }
    status, _evidence, raw = judge_namespace["judge"](
        {"judgement_mode": mode, "assertion": assertion}, collected
    )
    if returncode != 0 and (mode == "teacher" or kind != "returncode_equals"):
        assert status == "unknown"
        assert raw["error_code"] == "command_failed"
    elif mode == "system" and kind == "returncode_equals":
        assert status == ("pass" if returncode == expected else "fail")


# ── 檢查計畫的寫入驗證 ────────────────────────────────────────────────────

_VALID_STEP = {
    "id": "s",
    "title": "t",
    "collector": {"type": "file_stat", "path": "/etc/hosts"},
    "assertion": {"type": "exists", "expected": True},
}
raw_steps = st.one_of(
    st.just(_VALID_STEP),
    st.builds(lambda i: {**_VALID_STEP, "id": i}, st.text(max_size=5)),
    st.builds(lambda c: {**_VALID_STEP, "collector": {**_VALID_STEP["collector"], "cwd": c}}, st.text(max_size=5)),
    st.builds(lambda t: {**_VALID_STEP, "collector": {"type": t}}, st.sampled_from(["command", "file_text", "nope", "peer_ping"])),
    st.builds(lambda k: {key: value for key, value in _VALID_STEP.items() if key != k}, st.sampled_from(sorted(_VALID_STEP))),
    st.text(max_size=5),
    st.none(),
)


@given(steps=st.lists(raw_steps, max_size=6))
def test_typed_step_issues_report_every_malformed_step(steps: list[Any]) -> None:
    """寫入驗證對每一個格式錯的步驟都回報（以 step_index 指出），格式正確的步驟不回報。

    Regression: e56ed127 之前格式錯的步驟會被丟掉、其餘照存，老師看不到少了哪一步。
    """
    issues = typed_step_issues(steps, item_id="item")
    invalid = set()
    for index, raw in enumerate(steps):
        try:
            TeacherJudgeTypedCheckStep.model_validate(raw)
        except ValidationError:
            invalid.add(index)
    assert {issue["step_index"] for issue in issues} == invalid
    assert all(issue["item_id"] == "item" for issue in issues)


@given(value=st.one_of(st.none(), st.text(), st.dictionaries(st.text(), st.integers())))
def test_non_list_check_steps_are_one_issue(value: object) -> None:
    """check_steps 不是陣列時只回一則「必須是陣列」，不會拋例外。"""
    issues = typed_step_issues(value, item_id="item")
    assert [issue["field"] for issue in issues] == ["check_steps"]


@given(cwd=st.one_of(absolute_paths, relative_paths, st.just(" ")))
def test_any_legacy_cwd_blocks_compilation(cwd: str) -> None:
    """舊資料的 collector.cwd 不論值是什麼（連絕對路徑也是）都不能進入編譯。

    Regression: 42b2286a 不再支援工作目錄，舊的 cwd 必須改寫成絕對路徑後才能產生腳本。
    """
    collector = {"type": "file_stat", "path": "/etc/hosts", "cwd": cwd}
    step = TeacherJudgeRubricCheckStep(
        id="s", title="t", collector=collector, assertion={"type": "exists", "expected": True}
    )
    item = TeacherJudgeRubricItem(
        id="i", title="t", detectable="auto", target_node_key="web", check_steps=[step]
    )
    stored_cwd = step.collector.model_dump(mode="json").get("cwd")  # type: ignore[union-attr]
    if stored_cwd is None:
        return  # 空白在讀取時就視為沒有 cwd
    with pytest.raises(dc.CheckPlanContractError) as caught:
        dc.canonicalize_check_plan(TeacherJudgeRubricAnalysis(items=[item]))
    assert any("cwd" in str(issue.get("message")) for issue in caught.value.issues)


_PLAN_CHANGES = {
    "detection_method": "changed method",
    "judgement_mode": "teacher",
    "missing_information": ["新的缺口"],
    "target_node_key": "db",
}


@given(
    title=st.text(max_size=12),
    checked=st.booleans(),
    change=st.one_of(st.none(), st.sampled_from(sorted(_PLAN_CHANGES))),
)
def test_unchanged_legacy_plans_stay_writable(
    title: str, checked: bool, change: str | None
) -> None:
    """舊格式（flat argv）的檢查計畫只要計畫欄位沒動就照常能存（改標題、勾選不算）；
    計畫欄位一改，就必須改寫成 typed 步驟才放行。

    Regression: 854b62d0 typed 契約上線後，沒改過的舊項目一存檔就被擋下。
    """
    from app.ai.teacher_judge.check_plan_contract import analysis_write_issues

    stored = TeacherJudgeRubricItem(
        id="legacy", title="old", detectable="auto", detection_method="cat",
        target_node_key="web",
        check_steps=[TeacherJudgeRubricCheckStep(argv=["cat", "/etc/hostname"])],
    )
    edited = stored.model_copy(
        update={"title": title, "checked": checked, **({change: _PLAN_CHANGES[change]} if change else {})}
    )
    issues = analysis_write_issues(
        TeacherJudgeRubricAnalysis(items=[edited]),
        {"items": [stored.model_dump(mode="json")]},
    )
    if change is None:
        assert issues == []
    else:
        assert issues


# ── 定稿核對保留已知位置 ──────────────────────────────────────────────────


def _item(steps: list[tuple[str, str]], gaps: list[str], detectable: str) -> dict[str, Any]:
    return {
        "id": "item",
        "title": "t",
        "detectable": detectable,
        "target_node_key": "web",
        "missing_information": gaps,
        "check_steps": [
            {
                "id": step_id,
                "title": "t",
                "collector": {"type": "file_stat", "path": path},
                "assertion": {"type": "exists", "expected": True},
            }
            for step_id, path in steps
        ],
    }


teacher_gaps = st.text(min_size=1, max_size=12).filter(
    lambda value: not is_generated_location_gap(value)
)


@given(
    old_paths=st.lists(absolute_paths, min_size=1, max_size=3),
    data=st.data(),
    teacher=st.lists(teacher_gaps, max_size=3),
    detectable=st.sampled_from(["auto", "partial"]),
)
def test_finalizer_reconciliation_keeps_teacher_gaps_and_known_paths(
    old_paths: list[str], data: st.DataObject, teacher: list[str], detectable: str
) -> None:
    """定稿核對只會移除「我們產生的路徑缺口」：老師寫的缺口原樣保留、順序不變，
    候選內容本身不被改動；把已知的絕對路徑換成相對路徑的步驟一定回報。

    Regression: 13e51bfd／42b2286a 已知執行位置不再被當成老師缺口、
    相對路徑取代既有絕對路徑時回報可修復的錯誤而不是默默吞掉。
    """
    step_ids = [f"s{index}" for index in range(len(old_paths))]
    choices = data.draw(
        st.lists(st.sampled_from(["same", "new_absolute", "relative"]),
                 min_size=len(old_paths), max_size=len(old_paths))
    )
    new_paths = []
    for old, choice in zip(old_paths, choices, strict=True):
        if choice == "same":
            new_paths.append(old)
        elif choice == "new_absolute":
            new_paths.append(data.draw(absolute_paths))
        else:
            new_paths.append(data.draw(relative_paths))
    generated = [
        gap
        for path in new_paths
        for gap in dc.missing_execution_location({"type": "file_stat", "path": path})
    ] + data.draw(st.lists(relative_paths.map(lambda p: f"檔案「{p}」的絕對路徑"), max_size=2))
    gaps = data.draw(st.permutations(teacher + generated))
    current = _item(list(zip(step_ids, old_paths, strict=True)), [], "auto")
    candidate = _item(list(zip(step_ids, new_paths, strict=True)), list(gaps), detectable)
    snapshot = copy.deepcopy(candidate)

    result, issues = reconcile_finalizer_locations(current, candidate)

    assert candidate == snapshot
    remaining = result.get("missing_information") or []
    assert [gap for gap in remaining if gap in teacher] == [gap for gap in gaps if gap in teacher]
    assert all(gap in gaps for gap in remaining)
    relative_ids = {
        step_id for step_id, path, old in zip(step_ids, new_paths, old_paths, strict=True)
        if path != old and not absolute_execution_path(path)
    }
    assert {issue["step_id"] for issue in issues} == relative_ids
    if relative_ids:
        # 還有步驟缺位置：缺口清單一個都不動
        assert remaining == list(gaps)
    if result.get("detectable") != detectable:
        assert (detectable, result["detectable"]) == ("partial", "auto")
        assert remaining == []


@given(
    field=st.sampled_from(["id", "target_node_key", "peer_node_key"]),
    other=words,
)
def test_reconciliation_leaves_a_different_item_untouched(field: str, other: str) -> None:
    """不同項目、不同機器或不同 peer 的候選內容原樣回傳，不套用舊項目的位置。"""
    current = _item([("s", "/etc/hosts")], [], "auto")
    candidate = _item([("s", "relative.txt")], ["檔案「relative.txt」的絕對路徑"], "partial")
    candidate[field] = other + "-changed"
    result, issues = reconcile_finalizer_locations(current, candidate)
    assert result is candidate
    assert issues == []
