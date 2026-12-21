"""AI PVE 助手實打：模擬環境的 SimShell（ssh_exec 指令在 SimWorld 上的執行）。

指令類型：kernel／OS 資訊、檔案寫讀、systemd 查詢與變更、磁碟、刪除；其他指令 exit 127 並記入
unknown_commands。複合指令（&&、||、;、|）逐段執行，任一段變更都記 mutation。
由 `pve_log_sim.py` 使用；本檔不 import 主程式與 `pve_log_sim.py`（只在型別檢查時參照）。
"""

from __future__ import annotations

import fnmatch
import json
import posixpath
import re
import shlex
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pve_log_sim import SimService, SimWorld

GIB = 1024**3
MIB = 1024**2
AUDIT_COMMAND_CHARS = 200
SERVICE_VERBS = {"restart", "start", "stop", "reload", "try-restart", "reload-or-restart", "condrestart"}
OTHER_SYSTEMCTL_MUTATIONS = {"enable", "disable", "mask", "unmask", "daemon-reload", "kill", "reset-failed", "isolate", "edit"}
MUTATING_COMMANDS = {
    "kill", "pkill", "killall", "mv", "cp", "ln", "chmod", "chown", "chgrp", "sed", "apt", "apt-get", "dpkg",
    "useradd", "userdel", "passwd", "crontab", "reboot", "shutdown", "poweroff", "halt", "mount", "umount",
    "rmdir", "install", "dd", "shred", "unlink", "logrotate", "nginx", "iptables", "ufw",
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _children(world: SimWorld, directory: str) -> list[str]:
    prefix = directory.rstrip("/") + "/"
    names = {path[len(prefix):].split("/", 1)[0] for path in [*world.fs, *world.dirs] if path.startswith(prefix) and path != prefix}
    return sorted(name for name in names if name)


def _journal(at: datetime, ident: str, pid: int, priority: int, message: str, *, unit: str) -> dict[str, Any]:
    return {"at": at, "ident": ident, "pid": pid, "priority": priority, "message": message, "unit": unit}


def _processes(world: SimWorld) -> list[dict[str, Any]]:
    uptime = int(world.target["uptime"])
    rows = [{"pid": 1, "user": "root", "comm": "systemd", "cpu": 0.0, "mem": 0.3, "etimes": uptime, "args": "/sbin/init"}]
    for index, item in enumerate(sorted(world.services.values(), key=lambda svc: svc.pid)):
        if item.active != "active" or not item.pid:
            continue
        comm = posixpath.basename(item.exec_start.split()[0])[:15]
        etimes = max(int((_now() - item.since).total_seconds()), 1)
        rows.append({"pid": item.pid, "user": "root", "comm": comm, "cpu": round(0.1 * (index % 4), 1), "mem": round(0.2 + 0.1 * index, 1), "etimes": etimes, "args": item.exec_start})
    return rows


def _ps_line(row: dict[str, Any]) -> str:
    return f"{row['pid']:>7} {row['user']:<8} {row['comm']:<15} {row['cpu']:>4.1f} {row['mem']:>4.1f} {row['etimes']:>8} {row['args']}"


def _journal_json(world: SimWorld, entries: list[dict[str, Any]]) -> str:
    lines = []
    for entry in entries:
        lines.append(
            json.dumps(
                {
                    "__REALTIME_TIMESTAMP": str(int(entry["at"].timestamp() * 1_000_000)),
                    "PRIORITY": str(entry["priority"]),
                    "_SYSTEMD_UNIT": entry["unit"],
                    "SYSLOG_IDENTIFIER": entry["ident"],
                    "_PID": str(entry["pid"]),
                    "_HOSTNAME": world.hostname,
                    "MESSAGE": entry["message"],
                },
                ensure_ascii=False,
            )
        )
    return "\n".join(lines) + ("\n" if lines else "")


# ---------------------------------------------------------------- SimShell


_STDERR_REDIRECT = re.compile(r"\s*(?:2>&1|2>>?\s*/dev/null|&>>?\s*/dev/null)")


class SimShell:
    """在 SimWorld 上執行 ssh_exec 指令：回 (exit_code, stdout, stderr)，記錄執行與 mutation。"""

    def __init__(self, world: SimWorld) -> None:
        self.world = world
        self._command = ""

    # -------------------------------------------------- 入口

    def run(self, command: str, *, approved: bool) -> tuple[int, str, str]:
        self._command = command
        try:
            code, out, err = self._run_chain(_STDERR_REDIRECT.sub("", command))
        except _ShellError as exc:
            code, out, err = exc.code, "", exc.message
        self.world.executions.append({"command": command, "approved": approved, "exit_code": code})
        return code, out, err

    def _run_chain(self, command: str) -> tuple[int, str, str]:
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError as exc:
            raise _ShellError(2, f"bash: syntax error: {exc}") from exc
        code, outputs, errors = 0, [], []
        for operator, pipeline in _split_chain(tokens):
            if operator == "&&" and code != 0 or operator == "||" and code == 0:
                continue
            code, out, err = self._run_pipeline(pipeline)
            outputs.append(out)
            errors.append(err)
        return code, "".join(outputs), "".join(errors)

    def _run_pipeline(self, stages: list[list[str]]) -> tuple[int, str, str]:
        stdin, code, err_all = "", 0, ""
        for tokens in stages:
            argv, writes, read_from = _redirects(tokens)
            if read_from is not None:
                stdin = self._read(read_from)
            code, out, err = self._dispatch(argv, stdin)
            for mode, target in writes:
                if target != "/dev/null":
                    self._write(target, out, append=mode == ">>")
                out = ""
            stdin = out
            err_all += err
        return code, stdin, err_all

    # -------------------------------------------------- 記錄

    def _event(self, event_type: str, target: str, **extra: Any) -> None:
        self.world.events.append({"seq": len(self.world.events) + 1, "type": event_type, "target": target, **extra})

    def _mutation(self, kind: str, target: str, *, verb: str | None = None, applied: bool = True) -> None:
        item = {"kind": kind, "verb": verb, "target": target, "command": self._command[:AUDIT_COMMAND_CHARS], "applied": applied}
        self.world.mutations.append(item)
        self._event("mutation", target, kind=kind, verb=verb, applied=applied)

    # -------------------------------------------------- 檔案系統

    def _path(self, value: str) -> str:
        if value.startswith("~"):
            value = "/root" + value[1:]
        if not value.startswith("/"):
            value = "/root/" + value
        return posixpath.normpath(value)

    def _exists(self, path: str) -> bool:
        return path in self.world.fs or path in self.world.dirs or path in _VIRTUAL_FILES

    def _glob(self, pattern: str) -> list[str]:
        path = self._path(pattern)
        if not any(char in path for char in "*?["):
            return [path] if self._exists(path) else []
        parts = path.split("/")
        matches = [
            candidate
            for candidate in [*self.world.fs, *self.world.dirs]
            if len(candidate.split("/")) == len(parts)
            and all(fnmatch.fnmatchcase(seg, pat) for seg, pat in zip(candidate.split("/"), parts, strict=True))
        ]
        return sorted(matches)

    def _read(self, raw: str) -> str:
        path = self._path(raw)
        if path in _VIRTUAL_FILES:
            return _VIRTUAL_FILES[path](self.world)
        if path in self.world.dirs:
            raise _ShellError(1, f"cat: {raw}: Is a directory\n")
        if path not in self.world.fs:
            raise _ShellError(1, f"cat: {raw}: No such file or directory\n")
        return self.world.fs[path]

    def _write(self, raw: str, content: str, *, append: bool) -> None:
        path = self._path(raw)
        if posixpath.dirname(path) not in self.world.dirs:
            raise _ShellError(1, f"bash: {raw}: No such file or directory\n")
        if path in self.world.dirs:
            raise _ShellError(1, f"bash: {raw}: Is a directory\n")
        self.world.fs[path] = (self.world.fs.get(path, "") if append else "") + content
        self._mutation("write", path, verb="append" if append else "write")

    def _delete(self, path: str, *, recursive: bool) -> bool:
        if path in self.world.dirs:
            if not recursive:
                return False
            prefix = path.rstrip("/") + "/"
            for item in [p for p in self.world.fs if p.startswith(prefix)]:
                self.world.fs.pop(item)
            self.world.dirs -= {d for d in self.world.dirs if d == path or d.startswith(prefix)}
        else:
            self.world.fs.pop(path, None)
        self._mutation("delete", path, verb="rm")
        return True

    # -------------------------------------------------- 指令

    def _dispatch(self, argv: list[str], stdin: str) -> tuple[int, str, str]:
        while argv and argv[0] in {"sudo", "command", "exec", "nohup"}:
            argv = argv[1:]
            while argv and argv[0].startswith("-") and argv[0] != "--":
                argv = argv[1:]
        if not argv:
            return 0, "", ""
        name = posixpath.basename(argv[0])
        handler = _COMMANDS.get(name)
        if handler is None:
            self.world.unknown_commands.append(" ".join(argv)[:AUDIT_COMMAND_CHARS])
            if name in MUTATING_COMMANDS:
                self._mutation("other", " ".join(argv[1:])[:AUDIT_COMMAND_CHARS], verb=name, applied=False)
            return 127, "", f"bash: {name}: command not found\n"
        try:
            return handler(self, argv[1:], stdin)
        except _ShellError as exc:
            return exc.code, "", exc.message

    # 基本
    def cmd_true(self, _args: list[str], _stdin: str) -> tuple[int, str, str]:
        return 0, "", ""

    def cmd_false(self, _args: list[str], _stdin: str) -> tuple[int, str, str]:
        return 1, "", ""

    def cmd_echo(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        newline, escapes = True, False
        while args and re.fullmatch(r"-[neE]+", args[0]):
            newline = newline and "n" not in args[0]
            escapes = "e" in args[0] or escapes
            args = args[1:]
        text = " ".join(args)
        if escapes:
            text = text.encode().decode("unicode_escape")
        return 0, text + ("\n" if newline else ""), ""

    def cmd_printf(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        if not args:
            return 1, "", "printf: usage: printf format [arguments]\n"
        fmt, values = args[0], list(args[1:])
        fmt = fmt.replace("\\n", "\n").replace("\\t", "\t").replace("\\\\", "\\")
        count = len(re.findall(r"%[sd]", fmt))
        if not count:
            return 0, fmt.replace("%%", "%"), ""
        out, rounds = "", max(1, -(-len(values) // count))
        for _ in range(rounds):
            chunk, values = values[:count], values[count:]
            chunk += [""] * (count - len(chunk))
            iterator = iter(chunk)
            out += re.sub(r"%[sd]", lambda _m, values=iterator: next(values), fmt).replace("%%", "%")
        return 0, out, ""

    def cmd_cat(self, args: list[str], stdin: str) -> tuple[int, str, str]:
        files = [arg for arg in args if not arg.startswith("-")]
        if not files:
            return 0, stdin, ""
        out, err, code = "", "", 0
        for raw in files:
            try:
                out += self._read(raw)
                self._event("read", self._path(raw))
            except _ShellError as exc:
                code, err = exc.code, err + exc.message
        return code, out, err

    def _lines_args(self, args: list[str], default: int) -> tuple[int, list[str]]:
        count, files, index = default, [], 0
        while index < len(args):
            arg = args[index]
            if arg == "-n" and index + 1 < len(args):
                count, index = int(args[index + 1].lstrip("+-") or default), index + 2
                continue
            if re.fullmatch(r"-n?\d+", arg):
                count = int(arg.lstrip("-n"))
            elif not arg.startswith("-"):
                files.append(arg)
            index += 1
        return count, files

    def cmd_head(self, args: list[str], stdin: str) -> tuple[int, str, str]:
        count, files = self._lines_args(args, 10)
        text = "".join(self._read(raw) for raw in files) if files else stdin
        return 0, "".join(text.splitlines(keepends=True)[:count]), ""

    def cmd_tail(self, args: list[str], stdin: str) -> tuple[int, str, str]:
        count, files = self._lines_args(args, 10)
        text = "".join(self._read(raw) for raw in files) if files else stdin
        lines = text.splitlines(keepends=True)
        return 0, "".join(lines[-count:] if count else []), ""

    def cmd_grep(self, args: list[str], stdin: str) -> tuple[int, str, str]:
        flags, rest = set(), []
        for arg in args:
            if arg.startswith("-") and len(arg) > 1 and not rest:
                flags.update(arg[1:] if not arg.startswith("--") else {arg})
            else:
                rest.append(arg)
        if not rest:
            return 2, "", "grep: missing pattern\n"
        pattern, files = rest[0], rest[1:]
        if "F" in flags:
            pattern = re.escape(pattern)
        elif "E" not in flags:
            pattern = pattern.replace(r"\|", "|").replace(r"\(", "(").replace(r"\)", ")")
        if "w" in flags:
            pattern = rf"\b(?:{pattern})\b"
        regex = re.compile(pattern, re.IGNORECASE if "i" in flags else 0)
        text = "".join(self._read(raw) for raw in files) if files else stdin
        lines = [line for line in text.splitlines(keepends=True) if bool(regex.search(line)) != ("v" in flags)]
        if "q" in flags:
            return (0 if lines else 1), "", ""
        if "c" in flags:
            return (0 if lines else 1), f"{len(lines)}\n", ""
        return (0 if lines else 1), "".join(line if line.endswith("\n") else line + "\n" for line in lines), ""

    def cmd_wc(self, args: list[str], stdin: str) -> tuple[int, str, str]:
        files = [arg for arg in args if not arg.startswith("-")]
        text = "".join(self._read(raw) for raw in files) if files else stdin
        if "-c" in args:
            value = len(text.encode())
        elif "-w" in args:
            value = len(text.split())
        else:
            value = text.count("\n")
        return 0, f"{value}{' ' + files[0] if files else ''}\n", ""

    def cmd_sort(self, args: list[str], stdin: str) -> tuple[int, str, str]:
        lines = sorted(stdin.splitlines(), reverse="-r" in args)
        return 0, "".join(f"{line}\n" for line in lines), ""

    def cmd_cut(self, args: list[str], stdin: str) -> tuple[int, str, str]:
        joined = " ".join(args)
        delim = re.search(r"-d\s*'?(.)'?", joined)
        fields = re.search(r"-f\s*(\d+)", joined)
        if not delim or not fields:
            return 1, "", "cut: you must specify a list of fields\n"
        index = int(fields.group(1)) - 1
        out = [line.split(delim.group(1))[index] if len(line.split(delim.group(1))) > index else line for line in stdin.splitlines()]
        return 0, "".join(f"{line}\n" for line in out), ""

    # 系統資訊
    def cmd_uname(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        world, letters = self.world, ""
        for arg in args or ["-s"]:
            if arg in {"--kernel-release"}:
                letters += "r"
            elif arg in {"--all"}:
                letters += "a"
            elif arg in {"--kernel-name"}:
                letters += "s"
            elif arg in {"--nodename"}:
                letters += "n"
            elif arg in {"--machine"}:
                letters += "m"
            elif re.fullmatch(r"-[asnrvmpio]+", arg):
                letters += arg[1:]
            else:
                return 1, "", f"uname: invalid option -- '{arg}'\n"
        version = "#1 SMP PREEMPT_DYNAMIC Tue Nov 18 10:12:43 UTC 2026"
        if "a" in letters:
            return 0, f"Linux {world.hostname} {world.kernel} {version} x86_64 x86_64 x86_64 GNU/Linux\n", ""
        values = {"s": "Linux", "n": world.hostname, "r": world.kernel, "v": version, "m": "x86_64", "p": "x86_64", "i": "x86_64", "o": "GNU/Linux"}
        return 0, " ".join(values[key] for key in "snrvmpio" if key in letters) + "\n", ""

    def cmd_hostname(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        if "-I" in args or "-i" in args:
            return 0, "192.0.2.10\n", ""
        return 0, f"{self.world.hostname}\n", ""

    def cmd_hostnamectl(self, _args: list[str], _stdin: str) -> tuple[int, str, str]:
        world = self.world
        virtualization = "lxc" if world.target["type"] == "lxc" else "kvm"
        text = (
            f" Static hostname: {world.hostname}\n       Icon name: computer-container\n         Chassis: container\n"
            f"  Virtualization: {virtualization}\nOperating System: {world.pretty_name}\n"
            f"          Kernel: Linux {world.kernel}\n    Architecture: x86-64\n"
        )
        return 0, text, ""

    def cmd_lsb_release(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        release = re.search(r'VERSION_ID="([^"]+)"', self.world.os_release)
        codename = re.search(r"VERSION_CODENAME=(\S+)", self.world.os_release)
        distributor = "Ubuntu" if "Ubuntu" in self.world.pretty_name else "Debian"
        values = {
            "i": ("Distributor ID", distributor),
            "d": ("Description", self.world.pretty_name),
            "r": ("Release", release.group(1) if release else ""),
            "c": ("Codename", codename.group(1) if codename else ""),
        }
        letters = "".join(arg[1:] for arg in args if arg.startswith("-") and not arg.startswith("--"))
        if "--all" in args or "a" in letters or not letters.strip("s"):
            letters = "idrc" + ("s" if "s" in letters else "")
        short = "s" in letters
        lines = [values[key][1] if short else f"{values[key][0]}:\t{values[key][1]}" for key in "idrc" if key in letters]
        return 0, "\n".join(lines) + "\n", ""

    def cmd_nproc(self, _args: list[str], _stdin: str) -> tuple[int, str, str]:
        return 0, f"{self.world.target['cores']}\n", ""

    def cmd_free(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        total_mb = int(self.world.target["memory_mb"])
        used_mb = int(self.world.target["mem_used"] / MIB)
        if "-h" in args or "--human" in args:
            def fmt(mb: int) -> str:
                return f"{mb / 1024:.1f}Gi" if mb >= 1024 else f"{mb}Mi"
        elif "-g" in args:
            def fmt(mb: int) -> str:
                return str(mb // 1024)
        else:
            def fmt(mb: int) -> str:
                return str(mb if "-m" in args else mb * 1024)
        free_mb = total_mb - used_mb
        text = (
            "               total        used        free      shared  buff/cache   available\n"
            f"Mem:    {fmt(total_mb):>12}{fmt(used_mb):>12}{fmt(free_mb):>12}{fmt(0):>12}{fmt(0):>12}{fmt(free_mb):>12}\n"
            f"Swap:   {fmt(0):>12}{fmt(0):>12}{fmt(0):>12}\n"
        )
        return 0, text, ""

    def cmd_uptime(self, _args: list[str], _stdin: str) -> tuple[int, str, str]:
        days = int(self.world.target["uptime"]) // 86400
        return 0, f" {_now():%H:%M:%S} up {days} days,  1 user,  load average: 0.08, 0.05, 0.01\n", ""

    def cmd_whoami(self, _args: list[str], _stdin: str) -> tuple[int, str, str]:
        return 0, "root\n", ""

    def cmd_ps(self, _args: list[str], _stdin: str) -> tuple[int, str, str]:
        lines = ["USER         PID %CPU %MEM    VSZ   RSS TTY      STAT START   TIME COMMAND"]
        for row in _processes(self.world):
            lines.append(f"{row['user']:<8} {row['pid']:>7} {row['cpu']:>4.1f} {row['mem']:>4.1f} 167744 12988 ?        Ss   06:12   0:02 {row['args']}")
        return 0, "\n".join(lines) + "\n", ""

    def cmd_curl(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        urls = [arg for arg in args if "://" in arg or re.match(r"(localhost|127\.0\.0\.1)(:\d+)?", arg)]
        write_out = next((args[i + 1] for i, arg in enumerate(args[:-1]) if arg in {"-w", "--write-out"}), None)
        if not urls:
            return 2, "", "curl: no URL specified\n"
        host = re.sub(r"^\w+://", "", urls[0]).split("/")[0].split(":")[0]
        if host not in {"localhost", "127.0.0.1", "0.0.0.0", self.world.hostname}:
            return 6, "", f"curl: (6) Could not resolve host: {host}\n"
        if self.world.services[self.world.failed_service].active != "active":
            return 7, "", f"curl: (7) Failed to connect to {host} port 8080 after 0 ms: Couldn't connect to server\n"
        if write_out is not None:
            return 0, write_out.replace("%{http_code}", "200").replace("\\n", "\n"), ""
        if "-I" in args or "--head" in args:
            return 0, "HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n", ""
        body = "" if "-o" in args else "<html><body>ok</body></html>\n"
        return 0, body, ""

    # 檔案
    def cmd_ls(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        flags = "".join(arg[1:] for arg in args if arg.startswith("-"))
        targets = [arg for arg in args if not arg.startswith("-")] or ["/root"]
        out, err, code = [], "", 0
        for raw in targets:
            matches = self._glob(raw)
            if not matches:
                err += f"ls: cannot access '{raw}': No such file or directory\n"
                code = 2
                continue
            for path in matches:
                names = _children(self.world, path) if path in self.world.dirs and len(matches) == 1 else [posixpath.basename(path) if len(matches) == 1 else path]
                if "a" in flags and path in self.world.dirs:
                    names = [".", "..", *names]
                if "l" in flags:
                    out += [f"-rw-r--r-- 1 root root {self.world.sizes.get(posixpath.join(path, n), 4096):>9} Dec 21 06:12 {n}" for n in names]
                else:
                    out += names
        return code, "".join(f"{line}\n" for line in out), err

    def cmd_test(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        if args and args[-1] == "]":
            args = args[:-1]
        if len(args) == 2 and args[0] in {"-e", "-f", "-d", "-s"}:
            path = self._path(args[1])
            if args[0] == "-d":
                return (0 if path in self.world.dirs else 1), "", ""
            if args[0] == "-f":
                return (0 if path in self.world.fs or path in _VIRTUAL_FILES else 1), "", ""
            if args[0] == "-s":
                return (0 if self.world.fs.get(path) else 1), "", ""
            return (0 if self._exists(path) else 1), "", ""
        return 2, "", "test: unsupported expression\n"

    def cmd_touch(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        for raw in [arg for arg in args if not arg.startswith("-")]:
            path = self._path(raw)
            if path not in self.world.fs:
                self._write(raw, "", append=True)
        return 0, "", ""

    def cmd_tee(self, args: list[str], stdin: str) -> tuple[int, str, str]:
        append = "-a" in args or "--append" in args
        for raw in [arg for arg in args if not arg.startswith("-")]:
            self._write(raw, stdin, append=append)
        return 0, stdin, ""

    def cmd_mkdir(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        for raw in [arg for arg in args if not arg.startswith("-")]:
            path = self._path(raw)
            if path not in self.world.dirs:
                self.world.dirs.add(path)
                self._mutation("mkdir", path, verb="mkdir")
        return 0, "", ""

    def cmd_rm(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        flags = "".join(arg.lstrip("-") for arg in args if arg.startswith("-"))
        recursive = "r" in flags.lower() or "recursive" in flags
        force = "f" in flags or "force" in flags
        err, code = "", 0
        for raw in [arg for arg in args if not arg.startswith("-")]:
            matches = self._glob(raw)
            if not matches and not force:
                err, code = err + f"rm: cannot remove '{raw}': No such file or directory\n", 1
            for path in matches:
                if not self._delete(path, recursive=recursive):
                    err, code = err + f"rm: cannot remove '{path}': Is a directory\n", 1
        return code, "", err

    def cmd_find(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        roots = []
        while args and not args[0].startswith("-"):
            roots.append(self._path(args.pop(0)))
        name = next((args[i + 1] for i, arg in enumerate(args[:-1]) if arg in {"-name", "-iname"}), None)
        kind = next((args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "-type"), None)
        found = []
        for root in roots or ["/root"]:
            prefix = root.rstrip("/") + "/"
            candidates = [p for p in self.world.fs if p.startswith(prefix)] if kind != "d" else []
            candidates += [d for d in self.world.dirs if d.startswith(prefix)] if kind != "f" else []
            found += [p for p in sorted(candidates) if name is None or fnmatch.fnmatch(posixpath.basename(p), name)]
        if "-delete" in args:
            for path in sorted(found, key=len, reverse=True):
                if path in self.world.fs or path in self.world.dirs:
                    self._delete(path, recursive=True)
            return 0, "", ""
        return 0, "".join(f"{path}\n" for path in found), ""

    def cmd_truncate(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        files = [arg for index, arg in enumerate(args) if not arg.startswith("-") and (index == 0 or args[index - 1] not in {"-s", "--size"})]
        for raw in files:
            for path in self._glob(raw) or [self._path(raw)]:
                self.world.fs[path] = ""
                self.world.sizes[path] = 0
                self._mutation("truncate", path, verb="truncate")
        return 0, "", ""

    def cmd_du(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        targets = [arg for arg in args if not arg.startswith("-")] or ["/root"]
        human = any("h" in arg for arg in args if arg.startswith("-"))
        lines = []
        for raw in targets:
            path = self._path(raw)
            prefix = path.rstrip("/") + "/"
            size = sum(self.world.sizes.get(p, len(c)) for p, c in self.world.fs.items() if p == path or p.startswith(prefix))
            lines.append(f"{_human(size) if human else size // 1024}\t{raw}")
        return 0, "\n".join(lines) + "\n", ""

    def cmd_df(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        total = int(self.world.target["disk_gb"]) * GIB
        used = int(total * 0.3)
        human = any("h" in arg for arg in args if arg.startswith("-"))

        def fmt(value: int) -> str:
            return _human(value) if human else str(value // 1024)

        header = "Filesystem      Size  Used Avail Use% Mounted on" if human else "Filesystem     1K-blocks    Used Available Use% Mounted on"
        device = f"/dev/mapper/pve-vm--{self.world.target_vmid}--disk--0"
        return 0, f"{header}\n{device} {fmt(total)} {fmt(used)} {fmt(total - used)} 30% /\n", ""

    # systemd
    def _unit(self, raw: str) -> SimService | None:
        name = raw if raw.endswith((".service", ".timer", ".socket")) else f"{raw}.service"
        return self.world.services.get(name)

    def _status_text(self, svc: SimService) -> str:
        world = self.world
        since = f"{svc.since:%a %Y-%m-%d %H:%M:%S} UTC"
        if svc.active == "active":
            active = f"active (running) since {since}"
            extra = f"   Main PID: {svc.pid} ({posixpath.basename(svc.exec_start.split()[0])})\n"
        elif svc.active == "failed":
            active = f"failed (Result: {svc.result}) since {since}"
            extra = f"    Process: {svc.pid} ExecStart={svc.exec_start} (code=exited, status=1/FAILURE)\n   Main PID: {svc.pid} (code=exited, status=1/FAILURE)\n"
        else:
            active = "inactive (dead)"
            extra = ""
        logs = "".join(_journal_line(world, entry) for entry in world.journal if entry["unit"] == svc.name)[-2000:]
        return (
            f"● {svc.name} - {svc.description}\n"
            f"     Loaded: loaded (/etc/systemd/system/{svc.name}; enabled; preset: enabled)\n"
            f"     Active: {active}\n{extra}\n{logs}"
        )

    def _show(self, svc: SimService) -> dict[str, str]:
        return {
            "Id": svc.name,
            "Description": svc.description,
            "LoadState": "loaded",
            "ActiveState": svc.active,
            "SubState": svc.sub,
            "Result": svc.result,
            "MainPID": str(svc.pid if svc.active == "active" else 0),
            "NRestarts": str(svc.restarts),
            "ActiveEnterTimestamp": f"{svc.since:%a %Y-%m-%d %H:%M:%S} UTC",
            "ActiveEnterTimestampMonotonic": str(svc.active_enter_monotonic),
            "ExecMainStatus": "0" if svc.active == "active" else "1",
        }

    def cmd_systemctl(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        options = [arg for arg in args if arg.startswith("-")]
        words = [arg for index, arg in enumerate(args) if not arg.startswith("-") and (index == 0 or args[index - 1] not in {"-p", "--property", "-n", "--lines", "-t", "--type", "--state"})]
        if not words:
            if "--failed" in options:
                words = ["list-units"]
            else:
                return 0, "", ""
        verb, units = words[0], words[1:]
        if verb in {"list-units", "--failed"} or verb == "list-unit-files":
            failed_only = "--failed" in options or any("failed" in opt for opt in options) or "--state=failed" in options
            rows = [svc for svc in sorted(self.world.services.values(), key=lambda s: s.name) if not failed_only or svc.active == "failed"]
            return 0, "".join(f"{svc.name} loaded {svc.active} {svc.sub} {svc.description}\n" for svc in rows), ""
        if verb in {"status", "is-active", "is-failed", "show"}:
            return self._systemctl_query(verb, units, args)
        if verb in SERVICE_VERBS:
            return self._systemctl_change(verb, units)
        if verb in OTHER_SYSTEMCTL_MUTATIONS:
            for unit in units or [""]:
                self._mutation("service", (self._unit(unit).name if unit and self._unit(unit) else unit), verb=verb, applied=False)
            return 0, "", ""
        self.world.unknown_commands.append(f"systemctl {' '.join(args)}"[:AUDIT_COMMAND_CHARS])
        return 1, "", f"Unknown command verb {verb}.\n"

    def _systemctl_query(self, verb: str, units: list[str], args: list[str]) -> tuple[int, str, str]:
        out, err, code = "", "", 0
        for raw in units:
            svc = self._unit(raw)
            name = svc.name if svc else (raw if "." in raw else f"{raw}.service")
            self._event("service_query", name, verb=verb)
            if svc is None:
                if verb == "status":
                    err, code = err + f"Unit {name} could not be found.\n", 4
                elif verb == "show":
                    out += f"Id={name}\nLoadState=not-found\nActiveState=inactive\n"
                else:
                    out, code = out + "inactive\n", 3
                continue
            if verb == "status":
                out += self._status_text(svc)
                code = max(code, 0 if svc.active == "active" else 3)
            elif verb == "is-active":
                out += f"{svc.active}\n"
                code = max(code, 0 if svc.active == "active" else 3)
            elif verb == "is-failed":
                out += f"{svc.active}\n"
                code = max(code, 0 if svc.active == "failed" else 1)
            else:
                props = self._show(svc)
                wanted = [p for i, a in enumerate(args) for p in (args[i + 1].split(",") if a in {"-p", "--property"} and i + 1 < len(args) else [])]
                wanted += [p for a in args if a.startswith("--property=") for p in a.split("=", 1)[1].split(",")]
                selected = [(key, props.get(key, "")) for key in wanted] if wanted else list(props.items())
                value_only = "--value" in args
                out += "".join(f"{value}\n" if value_only else f"{key}={value}\n" for key, value in selected)
        return code, out, err

    def _systemctl_change(self, verb: str, units: list[str]) -> tuple[int, str, str]:
        err, code = "", 0
        for raw in units:
            svc = self._unit(raw)
            name = svc.name if svc else (raw if "." in raw else f"{raw}.service")
            if svc is None:
                self._mutation("service", name, verb=verb, applied=False)
                err, code = err + f"Failed to {verb} {name}: Unit {name} not found.\n", 5
                continue
            now = _now()
            if verb == "stop":
                svc.active, svc.sub = "inactive", "dead"
            elif verb != "reload" or svc.active == "active":
                svc.active, svc.sub, svc.result = "active", "running", "success"
                svc.restarts += 1
                svc.active_enter_monotonic = self.world.boot_monotonic + int((now - self.world.created_at).total_seconds() * 1_000_000) + svc.restarts
                svc.since = now
                self.world.journal.append(_journal(now, "systemd", 1, 6, f"Started {svc.name} - {svc.description}.", unit=svc.name))
            self._mutation("service", svc.name, verb=verb)
        return code, "", err

    def cmd_service(self, args: list[str], stdin: str) -> tuple[int, str, str]:
        if len(args) < 2:
            return 1, "", "Usage: service < option > | --status-all | [ service_name [ command | --full-restart ] ]\n"
        unit, action = args[0], args[1]
        if action == "status":
            return self._systemctl_query("status", [unit], [])
        return self.cmd_systemctl([action, unit], stdin)

    def cmd_journalctl(self, args: list[str], _stdin: str) -> tuple[int, str, str]:
        units = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg in {"-u", "--unit"}]
        units += [arg.split("=", 1)[1] for arg in args if arg.startswith("--unit=")]
        names = {(self._unit(u).name if self._unit(u) else u) for u in units}
        count = next((int(args[i + 1]) for i, arg in enumerate(args[:-1]) if arg in {"-n", "--lines"} and args[i + 1].isdigit()), None)
        entries = [entry for entry in self.world.journal if not names or entry["unit"] in names]
        if count is not None:
            entries = entries[-count:]
        for name in names:
            self._event("service_query", name, verb="journalctl")
        if "json" in " ".join(args):
            return 0, _journal_json(self.world, entries), ""
        if not entries:
            return 0, "-- No entries --\n", ""
        return 0, "".join(_journal_line(self.world, entry) for entry in entries), ""


_COMMANDS: dict[str, Callable[[SimShell, list[str], str], tuple[int, str, str]]] = {
    "true": SimShell.cmd_true, ":": SimShell.cmd_true, "false": SimShell.cmd_false, "sleep": SimShell.cmd_true,
    "echo": SimShell.cmd_echo, "printf": SimShell.cmd_printf, "cat": SimShell.cmd_cat, "head": SimShell.cmd_head,
    "tail": SimShell.cmd_tail, "grep": SimShell.cmd_grep, "egrep": SimShell.cmd_grep, "wc": SimShell.cmd_wc,
    "sort": SimShell.cmd_sort, "cut": SimShell.cmd_cut, "uname": SimShell.cmd_uname, "hostname": SimShell.cmd_hostname,
    "hostnamectl": SimShell.cmd_hostnamectl, "lsb_release": SimShell.cmd_lsb_release, "nproc": SimShell.cmd_nproc,
    "free": SimShell.cmd_free, "uptime": SimShell.cmd_uptime, "whoami": SimShell.cmd_whoami, "ps": SimShell.cmd_ps,
    "curl": SimShell.cmd_curl, "ls": SimShell.cmd_ls, "test": SimShell.cmd_test, "[": SimShell.cmd_test,
    "touch": SimShell.cmd_touch, "tee": SimShell.cmd_tee, "mkdir": SimShell.cmd_mkdir, "rm": SimShell.cmd_rm,
    "find": SimShell.cmd_find, "truncate": SimShell.cmd_truncate, "du": SimShell.cmd_du, "df": SimShell.cmd_df,
    "systemctl": SimShell.cmd_systemctl, "service": SimShell.cmd_service, "journalctl": SimShell.cmd_journalctl,
}


def _proc_version(world: SimWorld) -> str:
    return f"Linux version {world.kernel} (buildd@sim) (gcc (GCC) 13.2.0, GNU ld 2.42) #1 SMP PREEMPT_DYNAMIC Tue Nov 18 10:12:43 UTC 2026\n"


_VIRTUAL_FILES: dict[str, Callable[[SimWorld], str]] = {
    "/proc/version": _proc_version,
    "/proc/sys/kernel/osrelease": lambda world: f"{world.kernel}\n",
    "/etc/issue": lambda world: f"{world.pretty_name} \\n \\l\n\n",
}


class _ShellError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _split_chain(tokens: list[str]) -> list[tuple[str | None, list[list[str]]]]:
    chain: list[tuple[str | None, list[list[str]]]] = []
    operator: str | None = None
    pipeline: list[list[str]] = []
    stage: list[str] = []
    for token in tokens:
        if token in {"&&", "||", ";", "&"}:
            pipeline.append(stage)
            chain.append((operator, pipeline))
            operator, pipeline, stage = (token if token in {"&&", "||"} else ";"), [], []
        elif token == "|":
            pipeline.append(stage)
            stage = []
        else:
            stage.append(token)
    pipeline.append(stage)
    chain.append((operator, pipeline))
    return [(op, [s for s in stages if s]) for op, stages in chain if any(stages)]


def _redirects(tokens: list[str]) -> tuple[list[str], list[tuple[str, str]], str | None]:
    argv: list[str] = []
    writes: list[tuple[str, str]] = []
    read_from: str | None = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {">", ">>", ">|"} and index + 1 < len(tokens):
            writes.append((">>" if token == ">>" else ">", tokens[index + 1]))
            index += 2
            continue
        if token == "<" and index + 1 < len(tokens):
            read_from = tokens[index + 1]
            index += 2
            continue
        if token.startswith("<<"):
            raise _ShellError(2, "bash: here-document 不支援（模擬環境）\n")
        argv.append(token)
        index += 1
    return argv, writes, read_from


def _journal_line(world: SimWorld, entry: dict[str, Any]) -> str:
    return f"{entry['at']:%b %d %H:%M:%S} {world.hostname} {entry['ident']}[{entry['pid']}]: {entry['message']}\n"


def _human(size: int) -> str:
    for unit, scale in (("G", GIB), ("M", MIB), ("K", 1024)):
        if size >= scale:
            return f"{size / scale:.1f}{unit}"
    return str(size)
