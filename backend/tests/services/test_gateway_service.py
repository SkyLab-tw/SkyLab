from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace

import pytest

from app.services.network import gateway_service

# 模組層級取一次 bash 的完整路徑：Windows 上 subprocess.run(["bash", …])
# 由 CreateProcess 依 PATH 順序找執行檔，可能先找到 System32 的 WSL
# bash，和 shutil.which 找到的 Git Bash 不是同一支；所有執行都用這支，
# _bash_path 也依這支是不是 WSL 決定路徑格式
_BASH = shutil.which("bash")


def test_gateway_installer_uses_wireguard() -> None:
    gateway_dir = Path(__file__).resolve().parents[3] / "gateway"
    script = (gateway_dir / "install.sh").read_text(encoding="utf-8")

    assert "wireguard-tools" in script
    assert "skylab-wg-firewall.service" in script
    assert not (gateway_dir / "install-wireguard.sh").exists()


def test_gateway_installer_installs_nginx_stream_without_certbot() -> None:
    """Gateway 由 nginx 一手包辦 Port 轉發與反向代理；憑證由管理員自備，不裝 certbot。"""
    gateway_dir = Path(__file__).resolve().parents[3] / "gateway"
    script = (gateway_dir / "install.sh").read_text(encoding="utf-8")

    assert "libnginx-mod-stream" in script
    assert "include /etc/nginx/skylab/http.conf;" in script
    assert "include /etc/nginx/skylab/stream.conf;" in script
    # 還沒設定憑證時 HTTPS 站台要有自簽憑證可掛
    assert "fallback.crt" in script
    assert "install -d -m 750 /etc/ssl/skylab" in script
    assert "python3-certbot-dns-cloudflare" not in script
    assert "certbot.timer" not in script
    assert "TRAEFIK_VERSION" not in script
    assert "BEGIN_skylab_MANAGED" not in script


def test_gateway_installer_sets_up_exporters_matching_backend_ports() -> None:
    """install.sh 裝的 exporter port 要和後端 http_sd 回報給 Prometheus 的一致。"""
    gateway_dir = Path(__file__).resolve().parents[3] / "gateway"
    script = (gateway_dir / "install.sh").read_text(encoding="utf-8")
    settings = gateway_service.settings

    assert "prometheus-node-exporter prometheus-nginx-exporter" in script
    assert f"NODE_EXPORTER_PORT={settings.GATEWAY_NODE_EXPORTER_PORT}" in script
    assert f"NGINX_EXPORTER_PORT={settings.GATEWAY_NGINX_EXPORTER_PORT}" in script
    assert "include /etc/nginx/skylab/status.conf;" in script
    # stub_status 只能綁本機，exporter 只對 MONITORING_ALLOW_FROM 開放
    assert "listen 127.0.0.1:${NGINX_STATUS_PORT};" in script
    assert 'ufw allow from "$source" to any port "$port" proto tcp' in script


def test_only_nginx_config_is_exposed_for_editing() -> None:
    assert gateway_service.SERVICE_CONFIG_PATHS == {"nginx": "/etc/nginx/nginx.conf"}
    assert gateway_service._systemd_unit("nginx") == "nginx"


def test_forward_port_sync_command_replaces_old_rules() -> None:
    # 新規則先放行、舊規則最後才刪：中途失敗時舊規則還在，轉發不斷線
    command = gateway_service.build_forward_port_sync_command(40000, 49999)

    assert 'ufw allow "40000:49999/tcp" comment "SkyLab port forwarding"' in command
    assert 'ufw allow "40000:49999/udp" comment "SkyLab port forwarding"' in command
    assert 'ufw --force delete "$rule_number"' in command
    assert "sort -rn" in command
    assert 'echo "SYNCED 40000:49999"' in command
    assert command.index('ufw allow "40000:49999/tcp"') < command.index(
        "ufw --force delete"
    )


def test_forward_port_sync_command_keeps_out_of_range_ports() -> None:
    command = gateway_service.build_forward_port_sync_command(
        40000,
        49999,
        [(30001, "udp"), (30000, "tcp"), (40010, "tcp"), (30000, "tcp")],
    )

    assert 'ufw allow "40000:49999/tcp" comment "SkyLab port forwarding"' in command
    assert 'ufw allow "40000:49999/udp" comment "SkyLab port forwarding"' in command
    assert 'ufw allow "30000/tcp" comment "SkyLab port forwarding"' in command
    assert 'ufw allow "30001/udp" comment "SkyLab port forwarding"' in command
    # 落在新範圍內的 port 已由範圍放行，不重複放行
    assert 'ufw allow "40010' not in command
    # 外層指令有 root 與 sudo 兩支分支，各含一份 inner 腳本；同一筆只放行一次
    assert command.count('ufw allow "30000/tcp"') == 2
    # reserved ports 要含新範圍與範圍外仍在用的 port
    assert "net.ipv4.ip_local_reserved_ports = 40000-49999,30000,30001" in command
    assert (
        'sysctl -w "net.ipv4.ip_local_reserved_ports=40000-49999,30000,30001"'
        in command
    )
    assert "91-skylab-forward-ports.conf" in command


@pytest.mark.skipif(_BASH is None, reason="bash not available")
def test_forward_port_sync_command_is_valid_bash() -> None:
    command = gateway_service.build_forward_port_sync_command(
        40000, 49999, [(30000, "tcp"), (30001, "udp")]
    )
    result = subprocess.run(
        [_BASH, "-n", "-c", command], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_forward_port_sync_command_without_extras_only_allows_new_range() -> None:
    command = gateway_service.build_forward_port_sync_command(40000, 49999)

    assert 'ufw allow "40000:49999/tcp" comment "SkyLab port forwarding"' in command
    assert 'ufw allow "40000:49999/udp" comment "SkyLab port forwarding"' in command
    assert "net.ipv4.ip_local_reserved_ports = 40000-49999" in command
    assert 'sysctl -w "net.ipv4.ip_local_reserved_ports=40000-49999"' in command


@pytest.mark.parametrize(
    "extra",
    [
        (("not-a-port", "tcp"),),
        ((30000, "sctp"),),
        ((0, "tcp"),),
        ((70000, "tcp"),),
        (("30000", "tcp"),),
        ((30000,),),
    ],
)
def test_forward_port_sync_command_rejects_invalid_extra_ports(extra) -> None:
    with pytest.raises(ValueError):
        gateway_service.build_forward_port_sync_command(40000, 49999, extra)


# ── 用假的 ufw／sysctl 實際執行產生的指令 ──────────────────────────────────
# 假的 ufw 把規則存在狀態檔裡：`ufw allow` 同時加 IPv4 與 IPv6 兩條（和真
# 實 ufw 一樣），`ufw status numbered` 的輸出格式照真實的編號列表。

_FORWARD_COMMENT = "SkyLab port forwarding"


def _state_lines(rules: list[tuple[str, str]]) -> list[str]:
    lines: list[str] = []
    for spec, comment in rules:
        lines.append(f"{spec}|{comment}")
        lines.append(f"{spec} (v6)|{comment}")
    return lines


_FAKE_GATEWAY_DRIVER = r"""#!/usr/bin/env bash
ufw() {
    case "$1" in
        status)
            if [ "${2:-}" = "numbered" ]; then
                printf 'Status: active\n\n     To                         Action      From\n     --                         ------      ----\n'
                local i=1 spec comment
                while IFS='|' read -r spec comment; do
                    [ -n "$spec" ] || continue
                    printf '[%2s] %-28s ALLOW IN    Anywhere                   # %s\n' "$i" "$spec" "$comment"
                    i=$((i + 1))
                done < "$FAKE_UFW_STATE"
            else
                printf 'Status: active\n'
            fi
            ;;
        allow)
            printf 'allow %s\n' "$2" >> "$FAKE_LOG"
            if ! grep -Fxq "$2|$4" "$FAKE_UFW_STATE"; then
                printf '%s|%s\n' "$2" "$4" >> "$FAKE_UFW_STATE"
                printf '%s (v6)|%s\n' "$2" "$4" >> "$FAKE_UFW_STATE"
            fi
            ;;
        --force)
            local n="$3" i=1 spec comment
            : > "$FAKE_UFW_STATE.tmp"
            while IFS='|' read -r spec comment; do
                [ -n "$spec" ] || continue
                if [ "$i" = "$n" ]; then
                    printf 'delete %s %s\n' "$n" "$spec" >> "$FAKE_LOG"
                else
                    printf '%s|%s\n' "$spec" "$comment" >> "$FAKE_UFW_STATE.tmp"
                fi
                i=$((i + 1))
            done < "$FAKE_UFW_STATE"
            mv "$FAKE_UFW_STATE.tmp" "$FAKE_UFW_STATE"
            ;;
        *)
            printf 'unexpected ufw invocation: %s\n' "$*" >&2
            return 1
            ;;
    esac
}
sysctl() {
    printf 'sysctl %s\n' "$*" >> "$FAKE_LOG"
    if [ "${FAKE_SYSCTL_FAIL:-0}" = "1" ]; then
        printf 'sysctl: setting key failed: Permission denied\n' >&2
        return 1
    fi
}
id() {
    if [ "$1" = "-u" ]; then
        printf '0\n'
        return 0
    fi
    command id "$@"
}
export -f ufw sysctl id
"""


def _bash_path(path: Path) -> str:
    """把 Windows 路徑換成 bash 看得到的 POSIX 路徑。

    WSL 的 bash 用 ``/mnt/<磁碟機>/...``；其他 Windows 上的 bash
    （例如 Git Bash）直接用 ``C:/...`` 這種寫法，不論它把磁碟機掛在
    ``/c`` 還是 ``/cygdrive/c`` 都認得。在真正的 Linux 上也直接用
    as_posix()。
    """
    parts = path.parts
    if len(parts) > 1 and parts[0][1:2] == ":" and "system32" in (_BASH or "").lower():
        return f"/mnt/{parts[0][0].lower()}/{'/'.join(parts[1:])}"
    return path.as_posix()


def _run_forward_port_sync_with_fake_gateway(
    tmp_path: Path,
    command: str,
    initial_rules: list[tuple[str, str]],
    *,
    sysctl_fails: bool = False,
) -> subprocess.CompletedProcess[str]:
    state_path = tmp_path / "ufw_state.txt"
    log_path = tmp_path / "ufw_log.txt"
    sysctl_conf = tmp_path / "91-skylab-forward-ports.conf"
    # 給 bash 讀的檔案一律用 LF 寫入：Windows 預設的 CRLF 會讓
    # export -f 的函式名稱被 \r 污染，子行程就找不到假的 ufw
    state_path.write_bytes(
        ("\n".join(_state_lines(initial_rules)) + "\n").encode("utf-8")
    )
    log_path.write_bytes(b"")
    # 執行時把 sysctl 設定檔路徑換到暫存目錄，免得寫進真正的 /etc
    command = command.replace(
        "/etc/sysctl.d/91-skylab-forward-ports.conf", _bash_path(sysctl_conf)
    )
    driver_path = tmp_path / "fake_gateway.sh"
    # 產生的命令直接接在驅動腳本後面執行，不經 argv：WSL 的 bash
    # 啟動程式會在命令進驅動腳本前就把 $(id -u) 展開，root 分支永遠不會走。
    # 假環境的路徑也直接寫進腳本開頭，不靠環境變數：WSL 的 bash 啟動程式
    # 不會把 Python 傳的環境變數帶進 Linux 行程
    header = (
        f"FAKE_UFW_STATE={shlex.quote(_bash_path(state_path))}\n"
        f"FAKE_LOG={shlex.quote(_bash_path(log_path))}\n"
        f"FAKE_SYSCTL_FAIL={'1' if sysctl_fails else '0'}\n"
        "export FAKE_UFW_STATE FAKE_LOG FAKE_SYSCTL_FAIL\n"
    )
    driver_path.write_bytes(
        (header + _FAKE_GATEWAY_DRIVER + "\n" + command + "\n").encode("utf-8")
    )
    return subprocess.run(
        [_BASH, _bash_path(driver_path)],
        capture_output=True,
        text=True,
        check=False,
    )


def _fake_gateway_log(tmp_path: Path) -> list[str]:
    return (tmp_path / "ufw_log.txt").read_text(encoding="utf-8").splitlines()


def _final_rules(tmp_path: Path) -> list[str]:
    return (tmp_path / "ufw_state.txt").read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("bash_path", "expected"),
    [
        (r"C:\Windows\System32\bash.exe", "/mnt/c/Users/test/ufw_state.txt"),
        (r"C:\Program Files\Git\bin\bash.exe", "C:/Users/test/ufw_state.txt"),
        (r"C:\Program Files\Git\usr\bin\bash.EXE", "C:/Users/test/ufw_state.txt"),
    ],
)
def test_bash_path_follows_the_resolved_bash(
    monkeypatch, bash_path: str, expected: str
) -> None:
    # 路徑格式要跟著模組層級取到的那支 bash 走：System32 的是 WSL，
    # 用 /mnt/<磁碟機>；其他的（例如 Git Bash，不論磁碟機掛在 /c
    # 還是 /cygdrive/c）直接用 C:/ 這種寫法
    monkeypatch.setattr(sys.modules[__name__], "_BASH", bash_path)
    assert _bash_path(PureWindowsPath("C:/Users/test/ufw_state.txt")) == expected


def test_forward_port_sync_runner_uses_the_resolved_bash(
    tmp_path: Path, monkeypatch
) -> None:
    # 執行假閘道時要直接用模組層級取到的 bash，不可只寫 "bash" 讓
    # CreateProcess 另外找一支
    seen: list[list[str]] = []

    def fake_run(argv, **_kwargs):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sys.modules[__name__], "_BASH", "/usr/bin/bash")

    _run_forward_port_sync_with_fake_gateway(tmp_path, "true", [])

    assert seen == [["/usr/bin/bash", _bash_path(tmp_path / "fake_gateway.sh")]]


@pytest.mark.skipif(_BASH is None, reason="bash not available")
def test_forward_port_sync_keeps_old_rules_when_sysctl_fails(tmp_path: Path) -> None:
    initial = [
        ("22/tcp", "SSH"),
        ("30000:39999/tcp", _FORWARD_COMMENT),
        ("30000:39999/udp", _FORWARD_COMMENT),
    ]
    command = gateway_service.build_forward_port_sync_command(40000, 49999)
    result = _run_forward_port_sync_with_fake_gateway(
        tmp_path, command, initial, sysctl_fails=True
    )

    assert result.returncode != 0
    log = _fake_gateway_log(tmp_path)
    assert any(line.startswith("sysctl ") for line in log)
    assert not any(line.startswith("allow ") for line in log)
    assert not any(line.startswith("delete ") for line in log)
    assert _final_rules(tmp_path) == _state_lines(initial)


@pytest.mark.skipif(_BASH is None, reason="bash not available")
def test_forward_port_sync_does_not_delete_when_range_unchanged(tmp_path: Path) -> None:
    initial = [
        ("22/tcp", "SSH"),
        ("40000:49999/tcp", _FORWARD_COMMENT),
        ("40000:49999/udp", _FORWARD_COMMENT),
        ("30000/tcp", _FORWARD_COMMENT),
    ]
    command = gateway_service.build_forward_port_sync_command(
        40000, 49999, [(30000, "tcp")]
    )
    result = _run_forward_port_sync_with_fake_gateway(tmp_path, command, initial)

    assert result.returncode == 0, result.stderr
    assert "SYNCED 40000:49999" in result.stdout
    log = _fake_gateway_log(tmp_path)
    assert not any(line.startswith("delete ") for line in log)
    assert _final_rules(tmp_path) == _state_lines(initial)


@pytest.mark.skipif(_BASH is None, reason="bash not available")
def test_forward_port_sync_deletes_old_range_after_allowing_new_range(
    tmp_path: Path,
) -> None:
    initial = [
        ("22/tcp", "SSH"),
        ("30000:39999/tcp", _FORWARD_COMMENT),
        ("30000:39999/udp", _FORWARD_COMMENT),
        ("25000/tcp", _FORWARD_COMMENT),
    ]
    command = gateway_service.build_forward_port_sync_command(
        40000, 49999, [(25000, "tcp")]
    )
    result = _run_forward_port_sync_with_fake_gateway(tmp_path, command, initial)

    assert result.returncode == 0, result.stderr
    assert "SYNCED 40000:49999" in result.stdout

    log = _fake_gateway_log(tmp_path)
    sysctl_indexes = [i for i, line in enumerate(log) if line.startswith("sysctl ")]
    allow_indexes = [i for i, line in enumerate(log) if line.startswith("allow ")]
    delete_indexes = [i for i, line in enumerate(log) if line.startswith("delete ")]
    assert sysctl_indexes and allow_indexes and delete_indexes
    assert max(sysctl_indexes) < min(allow_indexes)
    assert max(allow_indexes) < min(delete_indexes)
    # 刪掉的只有舊範圍的規則（IPv4 與 IPv6 各一條）；範圍外仍在用的
    # 25000 與其他備註的規則都不刪
    deleted = {line.split(" ", 2)[2] for line in log if line.startswith("delete ")}
    assert deleted == {
        "30000:39999/tcp",
        "30000:39999/tcp (v6)",
        "30000:39999/udp",
        "30000:39999/udp (v6)",
    }
    assert _final_rules(tmp_path) == _state_lines(
        [
            ("22/tcp", "SSH"),
            ("25000/tcp", _FORWARD_COMMENT),
            ("40000:49999/tcp", _FORWARD_COMMENT),
            ("40000:49999/udp", _FORWARD_COMMENT),
        ]
    )


@pytest.mark.skipif(_BASH is None, reason="bash not available")
def test_forward_port_sync_keeps_non_port_sky_lab_rules_and_deletes_stale_port(
    tmp_path: Path,
) -> None:
    # 清理只認得 port／協定規格的規則：備註是 SkyLab 但規格不是
    # port（例如 Anywhere）的規則不刪；不在這次清單裡的舊單一 port 要刪
    initial = [
        ("22/tcp", "SSH"),
        ("40000:49999/tcp", _FORWARD_COMMENT),
        ("40000:49999/udp", _FORWARD_COMMENT),
        ("9999/tcp", _FORWARD_COMMENT),
        ("Anywhere", _FORWARD_COMMENT),
    ]
    command = gateway_service.build_forward_port_sync_command(40000, 49999)
    result = _run_forward_port_sync_with_fake_gateway(tmp_path, command, initial)

    assert result.returncode == 0, result.stderr
    assert "SYNCED 40000:49999" in result.stdout
    deleted = {
        line.split(" ", 2)[2]
        for line in _fake_gateway_log(tmp_path)
        if line.startswith("delete ")
    }
    assert deleted == {"9999/tcp", "9999/tcp (v6)"}
    assert _final_rules(tmp_path) == _state_lines(
        [
            ("22/tcp", "SSH"),
            ("40000:49999/tcp", _FORWARD_COMMENT),
            ("40000:49999/udp", _FORWARD_COMMENT),
            ("Anywhere", _FORWARD_COMMENT),
        ]
    )


def test_gateway_installer_replaces_forwarding_rules_on_reinstall() -> None:
    gateway_dir = Path(__file__).resolve().parents[3] / "gateway"
    script = (gateway_dir / "install.sh").read_text(encoding="utf-8")

    assert 'ufw --force delete "$rule_number"' in script
    assert script.index("# SkyLab port forwarding[[:space:]]*$") < script.index(
        'ufw allow "${FORWARD_PORT_RANGE}/${proto}"'
    )


def test_gateway_installer_reserves_forward_port_range() -> None:
    # 配號池與臨時 port 範圍重疊：要寫進 ip_local_reserved_ports，
    # 否則 Gateway 自己的連線先佔住 port，nginx 綁不到卻 reload 靜默成功
    gateway_dir = Path(__file__).resolve().parents[3] / "gateway"
    script = (gateway_dir / "install.sh").read_text(encoding="utf-8")

    assert "ip_local_reserved_ports" in script
    assert "91-skylab-forward-ports.conf" in script
    assert 'forward_start="${FORWARD_PORT_RANGE%%:*}"' in script
    assert 'forward_end="${FORWARD_PORT_RANGE##*:}"' in script


def test_privileged_command_uses_sudo_for_non_root() -> None:
    command = gateway_service.privileged_command("systemctl restart nginx")
    assert 'if [ "$(id -u)" = 0 ]' in command
    assert "sudo -n" in command
    assert "bash -c" in command
    assert "systemctl restart nginx" in command


def test_service_control_uses_privileged_command(monkeypatch) -> None:
    seen: list[str] = []

    def fake_exec_command(_client, command: str, *, timeout=None):
        seen.append(command)
        return 0, "active\n", ""

    class _Client:
        def close(self) -> None:
            return None

    config = SimpleNamespace(host="gw", ssh_port=22, ssh_user="debian")
    monkeypatch.setattr(gateway_service, "exec_command", fake_exec_command)
    monkeypatch.setattr(
        gateway_service, "_get_credentials", lambda _session: (config, "key")
    )
    monkeypatch.setattr(gateway_service, "make_client", lambda *a, **k: _Client())

    ok, _ = gateway_service.control_service(object(), "nginx", "restart")

    assert ok is True
    assert any("sudo -n" in command for command in seen)
    assert any("systemctl stop" in command for command in seen)


def test_read_service_config_sets_sftp_channel_timeout(monkeypatch) -> None:
    class _Handle:
        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def read(self) -> bytes:
            return b"events {}\n"

    class _Channel:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def settimeout(self, seconds: float) -> None:
            self.timeouts.append(seconds)

    channel = _Channel()

    class _Sftp:
        def get_channel(self) -> _Channel:
            return channel

        def open(self, _path: str, _mode: str) -> _Handle:
            return _Handle()

        def close(self) -> None:
            return None

    class _Client:
        def open_sftp(self) -> _Sftp:
            return _Sftp()

    config = SimpleNamespace(host="gw", ssh_port=22, ssh_user="root")
    monkeypatch.setattr(
        gateway_service, "_get_credentials", lambda _session: (config, "key")
    )

    @contextmanager
    def fake_ssh(_config, _key):
        yield _Client()

    monkeypatch.setattr(gateway_service, "_ssh_client", fake_ssh)

    assert gateway_service.read_service_config(object(), "nginx") == "events {}\n"
    assert channel.timeouts == [gateway_service._SFTP_READ_TIMEOUT_SECONDS]


def _fake_gateway_config() -> SimpleNamespace:
    return SimpleNamespace(
        host="10.0.0.2", ssh_port=22, ssh_user="root", encrypted_private_key="enc"
    )


def test_sync_forward_port_range_applies_new_range(monkeypatch) -> None:
    commands: list[str] = []

    def fake_exec(_client, command: str, **_kwargs) -> tuple[int, str, str]:
        commands.append(command)
        return 0, "SYNCED 40000:49999\n", ""

    @contextmanager
    def fake_ssh(_config, _key):
        yield object()

    monkeypatch.setattr(gateway_service, "_ssh_client", fake_ssh)
    monkeypatch.setattr(gateway_service, "_exec", fake_exec)

    from app.repositories import gateway_config as gw_repo
    from app.repositories import nat_rule as nat_rule_repo

    monkeypatch.setattr(
        gw_repo, "get_gateway_config", lambda _s: _fake_gateway_config()
    )
    monkeypatch.setattr(gw_repo, "get_decrypted_private_key", lambda _c: "pem")
    monkeypatch.setattr(
        nat_rule_repo,
        "list_rules",
        lambda _s: [
            SimpleNamespace(external_port=30000, protocol="tcp"),
            SimpleNamespace(external_port=30001, protocol="udp"),
            SimpleNamespace(external_port=40010, protocol="tcp"),
        ],
    )

    assert gateway_service.sync_forward_port_range(object(), 40000, 49999) is True
    assert len(commands) == 1
    assert "40000:49999" in commands[0]
    assert 'ufw allow "30000/tcp" comment "SkyLab port forwarding"' in commands[0]
    assert 'ufw allow "30001/udp" comment "SkyLab port forwarding"' in commands[0]
    assert 'ufw allow "40010' not in commands[0]
    assert "net.ipv4.ip_local_reserved_ports = 40000-49999,30000,30001" in commands[0]


def test_sync_forward_port_range_skips_when_gateway_not_configured(monkeypatch) -> None:
    from app.repositories import gateway_config as gw_repo

    monkeypatch.setattr(gw_repo, "get_gateway_config", lambda _s: None)

    assert gateway_service.sync_forward_port_range(object(), 40000, 49999) is False


def test_sync_forward_port_range_rejects_bad_range() -> None:
    from app.exceptions import BadRequestError

    with pytest.raises(BadRequestError):
        gateway_service.sync_forward_port_range(object(), 80, 90)
    with pytest.raises(BadRequestError):
        gateway_service.sync_forward_port_range(object(), 50000, 40000)


def test_sync_forward_port_range_raises_on_remote_failure(monkeypatch) -> None:
    @contextmanager
    def fake_ssh(_config, _key):
        yield object()

    def fake_exec(_client, _command: str, **_kwargs) -> tuple[int, str, str]:
        return 1, "", "ufw: command failed"

    monkeypatch.setattr(gateway_service, "_ssh_client", fake_ssh)
    monkeypatch.setattr(gateway_service, "_exec", fake_exec)

    from app.exceptions import UpstreamServiceError
    from app.repositories import gateway_config as gw_repo
    from app.repositories import nat_rule as nat_rule_repo

    monkeypatch.setattr(
        gw_repo, "get_gateway_config", lambda _s: _fake_gateway_config()
    )
    monkeypatch.setattr(gw_repo, "get_decrypted_private_key", lambda _c: "pem")
    monkeypatch.setattr(nat_rule_repo, "list_rules", lambda _s: [])

    with pytest.raises(UpstreamServiceError):
        gateway_service.sync_forward_port_range(object(), 40000, 49999)


# ── Gateway 上的 SSH 指令都有總時限 ─────────────────────────────────────


def test_gateway_commands_default_to_bounded_timeout(monkeypatch) -> None:
    seen: list[float | None] = []

    def fake_exec_command(_client, _command: str, *, timeout=None):
        seen.append(timeout)
        return 0, "ok\n", ""

    monkeypatch.setattr(gateway_service, "exec_command", fake_exec_command)

    gateway_service._exec(object(), "true")
    gateway_service.exec_checked(object(), "true", "failed")

    assert seen == [gateway_service.GATEWAY_EXEC_TIMEOUT_SECONDS] * 2
    # 要容得下 WireGuard 兩層 flock（各 15 秒）再加上腳本本身
    assert gateway_service.GATEWAY_EXEC_TIMEOUT_SECONDS >= 60


@pytest.mark.parametrize("action", ["restart", "start", "stop", "reload"])
def test_service_control_allows_slow_systemd_units(monkeypatch, action: str) -> None:
    seen: list[tuple[str, float | None]] = []

    def fake_exec_command(_client, command: str, *, timeout=None):
        seen.append((command, timeout))
        return 0, "active\n", ""

    class _Client:
        def close(self) -> None:
            return None

    config = SimpleNamespace(host="gw", ssh_port=22, ssh_user="root")
    monkeypatch.setattr(gateway_service, "exec_command", fake_exec_command)
    monkeypatch.setattr(
        gateway_service, "_get_credentials", lambda _session: (config, "key")
    )
    monkeypatch.setattr(gateway_service, "make_client", lambda *a, **k: _Client())

    ok, _ = gateway_service.control_service(object(), "nginx", action)

    assert ok is True
    # restart 是一條「stop; sleep; kill; start」指令，其餘動作就是 systemctl <action>
    marker = "systemctl stop" if action == "restart" else f"systemctl {action}"
    control = [timeout for command, timeout in seen if marker in command]
    assert control == [gateway_service.GATEWAY_SERVICE_CONTROL_TIMEOUT_SECONDS]
    # systemd 預設啟停各最多等 90 秒，restart 先停再啟
    assert gateway_service.GATEWAY_SERVICE_CONTROL_TIMEOUT_SECONDS > 2 * 90


def test_wireguard_uses_wg_quick_systemd_unit_without_exposing_raw_config() -> None:
    assert gateway_service._systemd_unit("wireguard") == (
        f"wg-quick@{gateway_service.settings.WIREGUARD_INTERFACE}"
    )
    assert "wireguard" not in gateway_service.SERVICE_CONFIG_PATHS


def test_parse_wireguard_dump_returns_aggregate_metrics_without_keys() -> None:
    now = 1_700_000_000
    dump = "\n".join(
        [
            "SERVER_PRIVATE\tSERVER_PUBLIC\t51821\toff",
            (
                "PEER_ONE\tPRESHARED_ONE\t198.51.100.1:51820\t10.210.0.2/32"
                f"\t{now - 100}\t1024\t2048\t25"
            ),
            (
                "PEER_TWO\tPRESHARED_TWO\t198.51.100.2:51820\t10.210.0.3/32"
                f"\t{now - 600}\t4096\t8192\t25"
            ),
        ]
    )

    metrics = gateway_service._parse_wireguard_dump(dump, now_timestamp=now)

    assert metrics == {
        "listen_port": 51821,
        "live_peers": 2,
        "recent_handshakes": 1,
        "transfer_rx_bytes": 5120,
        "transfer_tx_bytes": 10240,
        "inspection_available": True,
    }
    rendered = repr(metrics)
    assert "SERVER_PRIVATE" not in rendered
    assert "PEER_ONE" not in rendered
    assert "PRESHARED_ONE" not in rendered


def test_parse_wireguard_dump_marks_unavailable_runtime() -> None:
    assert gateway_service._parse_wireguard_dump("") == {
        "listen_port": None,
        "live_peers": 0,
        "recent_handshakes": 0,
        "transfer_rx_bytes": 0,
        "transfer_tx_bytes": 0,
        "inspection_available": False,
    }
