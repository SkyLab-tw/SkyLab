"""gateway/install.sh 的防呆：只支援 Debian 13、exporter 失敗只警告、pipefail 下的 ufw 判斷。

直接執行安裝腳本裡的真實片段，搭配假的 ufw／systemctl／apt-get，不碰主機。
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parents[3] / "gateway/install.sh"

_HELPERS = r"""set -euo pipefail
info()  { echo "INFO: $*"; }
warn()  { echo "WARN: $*"; }
error() { echo "ERROR: $*"; exit 1; }
"""


def _bash() -> str:
    if os.name == "nt":
        candidate = (
            Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"
        )
        if candidate.exists():
            return str(candidate)
        pytest.skip("Git Bash required on Windows")
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash required")
    return bash


def _installer() -> str:
    return INSTALLER.read_text(encoding="utf-8")


def _between(start: str, end: str) -> str:
    text = _installer()
    begin = text.index(start)
    return text[begin : text.index(end, begin)]


def _run(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_bash(), "-c", _HELPERS + script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "TMPDIR": tempfile.gettempdir()},
        check=False,
    )


# ── 只支援 Debian 13 ─────────────────────────────────────────────────────────

_DEBIAN_13 = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nID=debian\nVERSION_ID="13"\nVERSION_CODENAME=trixie\n'
_DEBIAN_TESTING_TRIXIE = 'PRETTY_NAME="Debian GNU/Linux trixie/sid"\nID=debian\nVERSION_CODENAME=trixie\n'
_DEBIAN_12 = 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nID=debian\nVERSION_ID="12"\nVERSION_CODENAME=bookworm\n'
_DEBIAN_TESTING_FORKY = 'PRETTY_NAME="Debian GNU/Linux forky/sid"\nID=debian\nVERSION_CODENAME=forky\n'
_UBUNTU = 'PRETTY_NAME="Ubuntu 24.04.1 LTS"\nID=ubuntu\nID_LIKE=debian\nVERSION_ID="24.04"\nVERSION_CODENAME=noble\n'


def _run_os_check(tmp_path: Path, os_release: str | None) -> subprocess.CompletedProcess[str]:
    release = tmp_path / "os-release"
    if os_release is not None:
        release.write_text(os_release, encoding="utf-8")
    block = _between("# BEGIN supported OS check", "# END supported OS check")
    assert block.count("/etc/os-release") >= 2
    block = block.replace("/etc/os-release", shlex.quote(release.as_posix()))
    # os-release 的 NAME／ID 不可蓋掉安裝腳本自己的變數
    return _run('ID=keep\nNAME=keep\n' + block + '\necho "PASS $ID $NAME"\n')


@pytest.mark.parametrize("os_release", [_DEBIAN_13, _DEBIAN_TESTING_TRIXIE])
def test_os_check_accepts_debian_13(tmp_path: Path, os_release: str) -> None:
    result = _run_os_check(tmp_path, os_release)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "PASS keep keep"


@pytest.mark.parametrize(
    ("os_release", "detected"),
    [
        (_DEBIAN_12, "Debian GNU/Linux 12 (bookworm)"),
        (_DEBIAN_TESTING_FORKY, "Debian GNU/Linux forky/sid"),
        (_UBUNTU, "Ubuntu 24.04.1 LTS"),
        (None, "未知系統"),
    ],
)
def test_os_check_rejects_everything_else(
    tmp_path: Path, os_release: str | None, detected: str
) -> None:
    result = _run_os_check(tmp_path, os_release)

    assert result.returncode == 1
    assert "PASS" not in result.stdout
    assert "只支援 Debian 13" in result.stdout
    assert f"偵測到：{detected}" in result.stdout


def test_os_check_runs_before_any_change() -> None:
    text = _installer()
    check = text.index("# BEGIN supported OS check")

    assert check < text.index("apt-get update")
    assert check < text.index('install -d -m 700 "$backup"')
    assert "Debian 12 / 13" not in text


# ── exporter 失敗只警告 ──────────────────────────────────────────────────────


@pytest.mark.parametrize("failing", ["restart", "is-active"])
def test_exporter_start_failure_only_warns(tmp_path: Path, failing: str) -> None:
    defaults = tmp_path / "prometheus-nginx-exporter"
    block = _between("EXPORTERS_READY=false", "# 3. WireGuard")
    assert "/etc/default/prometheus-nginx-exporter" in block
    block = block.replace(
        "/etc/default/prometheus-nginx-exporter", shlex.quote(defaults.as_posix())
    )
    mocks = f"""NGINX_STATUS_PORT=9180
NODE_EXPORTER_PORT=9100
NGINX_EXPORTER_PORT=9113
apt-get() {{ return 0; }}
systemctl() {{
    case "$1" in
        {failing}) return 1 ;;
        *) return 0 ;;
    esac
}}
"""

    result = _run(mocks + block + '\necho "READY=$EXPORTERS_READY"\n')

    assert result.returncode == 0, result.stdout + result.stderr
    assert "WARN: exporter 啟動失敗" in result.stdout
    assert result.stdout.strip().endswith("READY=false")
    assert "9180/stub_status" in defaults.read_text(encoding="utf-8")


def test_exporter_ready_when_services_start(tmp_path: Path) -> None:
    block = _between("EXPORTERS_READY=false", "# 3. WireGuard").replace(
        "/etc/default/prometheus-nginx-exporter",
        shlex.quote((tmp_path / "exporter").as_posix()),
    )
    mocks = """NGINX_STATUS_PORT=9180
NODE_EXPORTER_PORT=9100
NGINX_EXPORTER_PORT=9113
apt-get() { return 0; }
systemctl() { return 0; }
"""

    result = _run(mocks + block + '\necho "READY=$EXPORTERS_READY"\n')

    assert result.returncode == 0, result.stderr
    assert "WARN" not in result.stdout
    assert result.stdout.strip().endswith("READY=true")


# ── pipefail 下判斷 ufw status ───────────────────────────────────────────────

# 第一行就比對到、後面還有大量輸出：舊寫法 `ufw status | grep -q` 會讓 ufw 吃到
# SIGPIPE，pipefail 把整條管線當失敗，於是誤判成「UFW 尚未啟用」。
_UFW_MOCK = r"""
calls=()
ufw() {
    if [[ "$1" == status ]]; then
        printf '%s\n' "$UFW_FIRST_LINE"
        for ((i = 0; i < 20000; i++)); do
            printf '%s\n' "10.0.0.$((i % 250))/32 ALLOW IN Anywhere # padding $i"
        done
        return 0
    fi
    calls+=("$*")
}
"""


def test_active_ufw_detected_despite_long_status_output() -> None:
    block = _between("ufw_was_active=false", "# BEGIN managed WireGuard UFW reconciliation")
    script = (
        'UFW_FIRST_LINE="Status: active"\n'
        + _UFW_MOCK
        + block
        + '\necho "ACTIVE=$ufw_was_active CALLS=${#calls[@]}"\n'
    )

    result = _run(script)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("ACTIVE=true CALLS=0")


def test_inactive_ufw_gets_bootstrap_rules() -> None:
    block = _between("ufw_was_active=false", "# BEGIN managed WireGuard UFW reconciliation")
    script = (
        'UFW_FIRST_LINE="Status: inactive"\n'
        + "sshd() { echo 'port 2222'; }\n"
        + _UFW_MOCK
        + block
        + '\necho "ACTIVE=$ufw_was_active"; printf "CALL %s\\n" "${calls[@]}"\n'
    )

    result = _run(script)

    assert result.returncode == 0, result.stderr
    assert "ACTIVE=false" in result.stdout
    assert "CALL allow 2222/tcp comment SSH" in result.stdout
    assert "CALL default deny incoming" in result.stdout


def test_forward_range_rule_detected_despite_long_status_output() -> None:
    # 用較具體的開頭：另一個「Port 轉發配號池」註解是寫 sysctl 的，
    # 那段會寫 /etc/sysctl.d，不適合在測試裡執行。
    block = _between(
        "# Port 轉發配號池：nginx stream 在這段 port 監聽",
        "# 監控 exporter：只開給 Prometheus 所在主機",
    )
    script = (
        "FORWARD_PORT_RANGE=30000:39999\n"
        # 安裝腳本開頭會把 FORWARD_PORT_EXTRAS 預設成空字串，
        # 抽出片段執行時要自己補上，set -u 下未定義會直接失敗。
        "FORWARD_PORT_EXTRAS=\n"
        'UFW_FIRST_LINE="30000:39999/tcp ALLOW IN Anywhere # SkyLab port forwarding"\n'
        + _UFW_MOCK
        + block
        + '\nprintf "CALL %s\\n" "${calls[@]}"\n'
    )

    result = _run(script)

    assert result.returncode == 0, result.stderr
    # 舊規則先刪掉再無條件新增 tcp/udp 兩種：mock 的 status 沒有編號，
    # 刪不到舊規則，所以兩種都會新增。
    assert result.stdout.splitlines() == [
        "CALL allow 30000:39999/tcp comment SkyLab port forwarding",
        "CALL allow 30000:39999/udp comment SkyLab port forwarding",
    ]


# ── nginx.conf include 檢查：重跑保留現有檔案時要警告缺失的 include ────────


def _run_include_checks(tmp_path: Path, content: str) -> subprocess.CompletedProcess[str]:
    conf = tmp_path / "nginx.conf"
    conf.write_text(content, encoding="utf-8")
    block = _between("# BEGIN nginx.conf include checks", "# END nginx.conf include checks")
    return _run(f"NGINX_CONF={shlex.quote(conf.as_posix())}\n" + block)


def test_include_checks_warn_for_missing_http_and_stream_includes(tmp_path: Path) -> None:
    result = _run_include_checks(
        tmp_path, "include /etc/nginx/skylab/status.conf;\n"
    )

    assert result.returncode == 0, result.stderr
    assert "沒有 include /etc/nginx/skylab/http.conf" in result.stdout
    assert "沒有 include /etc/nginx/skylab/stream.conf" in result.stdout
    assert "沒有 include /etc/nginx/skylab/status.conf" not in result.stdout


def test_include_checks_quiet_when_all_includes_present(tmp_path: Path) -> None:
    result = _run_include_checks(
        tmp_path,
        "include /etc/nginx/skylab/status.conf;\n"
        "include /etc/nginx/skylab/http.conf;\n"
        "include /etc/nginx/skylab/stream.conf;\n",
    )

    assert result.returncode == 0, result.stderr
    assert "WARN" not in result.stdout


def test_include_checks_warn_when_all_includes_commented_out(tmp_path: Path) -> None:
    result = _run_include_checks(
        tmp_path,
        "# include /etc/nginx/skylab/status.conf;\n"
        "# include /etc/nginx/skylab/http.conf;\n"
        "# include /etc/nginx/skylab/stream.conf;\n",
    )

    assert result.returncode == 0, result.stderr
    assert "沒有 include /etc/nginx/skylab/status.conf" in result.stdout
    assert "沒有 include /etc/nginx/skylab/http.conf" in result.stdout
    assert "沒有 include /etc/nginx/skylab/stream.conf" in result.stdout


def test_nginx_template_raises_worker_file_descriptor_limit() -> None:
    text = _installer()

    assert "worker_rlimit_nofile 65536;" in text
    assert "LimitNOFILE=65536" in text
    assert text.index("LimitNOFILE=65536") < text.index("systemctl restart nginx")


def test_nginx_drop_in_written_on_every_run(tmp_path: Path) -> None:
    block = _between("# BEGIN nginx file descriptor limit", "# END nginx file descriptor limit")
    drop_in = tmp_path / "skylab.conf"
    block = block.replace(
        "/etc/systemd/system/nginx.service.d/skylab.conf", shlex.quote(drop_in.as_posix())
    ).replace(
        "/etc/systemd/system/nginx.service.d", shlex.quote(tmp_path.as_posix())
    )

    result = _run("systemctl() { return 0; }\n" + block)

    assert result.returncode == 0, result.stderr
    assert drop_in.read_text(encoding="utf-8").strip() == "[Service]\nLimitNOFILE=65536"


# ── 監控放行來源：重跑要先刪舊的「SkyLab monitoring」規則 ───────────────────


_UFW_RULES_MOCK_BODY = r"""
ufw() {
    if [[ "$1" == status && $# -eq 1 ]]; then
        printf '%s\n' 'Status: active'
        return 0
    fi
    if [[ "$1" == status && "${2:-}" == numbered ]]; then
        local i
        for ((i = 0; i < ${#rules[@]}; i++)); do
            printf '[%2d] %s\n' "$((i + 1))" "${rules[i]}"
        done
        return 0
    fi
    if [[ "$1" == --force && "$2" == delete ]]; then
        unset 'rules[$3-1]'
        rules=("${rules[@]}")
        return 0
    fi
    if [[ "$1" == allow ]]; then
        rules+=("$*")
        return 0
    fi
    return 1
}
"""


def _ufw_rules_mock(initial_rules: list[str]) -> str:
    rules_bash = "\n".join(f"    {shlex.quote(rule)}" for rule in initial_rules)
    return f"rules=(\n{rules_bash}\n)\n" + _UFW_RULES_MOCK_BODY


_MONITORING_UFW_MOCK = _ufw_rules_mock(
    [
        "22/tcp # SSH",
        "9100/tcp # SkyLab monitoring",
        "9113/tcp # SkyLab monitoring",
        "custom # SkyLab monitoring notes",
    ]
)


def _run_monitoring_reconciliation(
    monitoring_allow_from: str,
) -> subprocess.CompletedProcess[str]:
    block = _between(
        "# BEGIN managed monitoring UFW reconciliation", "# Remove the legacy dependency"
    )
    script = (
        f"MONITORING_ALLOW_FROM={shlex.quote(monitoring_allow_from)}\n"
        "NODE_EXPORTER_PORT=9100\n"
        "NGINX_EXPORTER_PORT=9113\n"
        + _MONITORING_UFW_MOCK
        + block
        + '\nprintf "%s\\n" "${rules[@]}"\n'
    )
    return _run(script)


def test_monitoring_reinstall_replaces_old_sources() -> None:
    result = _run_monitoring_reconciliation("192.168.1.10")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "22/tcp # SSH",
        "custom # SkyLab monitoring notes",
        "allow from 192.168.1.10 to any port 9100 proto tcp comment SkyLab monitoring",
        "allow from 192.168.1.10 to any port 9113 proto tcp comment SkyLab monitoring",
    ]


def test_monitoring_reinstall_with_no_sources_removes_old_rules() -> None:
    result = _run_monitoring_reconciliation("")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "22/tcp # SSH",
        "custom # SkyLab monitoring notes",
    ]


# ── Port 轉發範圍：重跑要先刪舊的「SkyLab port forwarding」規則 ───────────


def _run_forward_port_reconciliation(
    forward_port_range: str,
    forward_port_extras: str,
    initial_rules: list[str],
) -> subprocess.CompletedProcess[str]:
    block = _between(
        "# Port 轉發配號池：nginx stream 在這段 port 監聽",
        "# BEGIN managed monitoring UFW reconciliation",
    )
    script = (
        f"FORWARD_PORT_RANGE={shlex.quote(forward_port_range)}\n"
        f"FORWARD_PORT_EXTRAS={shlex.quote(forward_port_extras)}\n"
        + _ufw_rules_mock(initial_rules)
        + block
        + '\nprintf "%s\\n" "${rules[@]}"\n'
    )
    return _run(script)


def test_forward_port_range_shrink_removes_old_range_rules() -> None:
    result = _run_forward_port_reconciliation(
        "31000:31999",
        "30005/tcp",
        [
            "22/tcp # SSH",
            "30000:39999/tcp ALLOW IN Anywhere # SkyLab port forwarding",
            "30000:39999/udp (v6) ALLOW IN Anywhere (v6) # SkyLab port forwarding",
            "custom # SkyLab port forwarding notes",
        ],
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "22/tcp # SSH",
        "custom # SkyLab port forwarding notes",
        "allow 31000:31999/tcp comment SkyLab port forwarding",
        "allow 31000:31999/udp comment SkyLab port forwarding",
        "allow 30005/tcp comment SkyLab port forwarding",
    ]


# ── 執行中的 wg-quick：套用 ListenPort / Address 的新設定 ─────────────────


_WG_APPLY_MOCK = r"""
calls=()
systemctl() {
    if [[ "$1" == is-active ]]; then
        return 0
    fi
    if [[ "$1" == restart ]]; then
        calls+=("$*")
        CURRENT_PORT="$WG_LISTEN_PORT"
        CURRENT_ADDR="$WG_ADDRESS"
        return 0
    fi
    calls+=("$*")
    return 0
}
wg() {
    if [[ "$1" == show && "$3" == listen-port ]]; then
        printf '%s\n' "$CURRENT_PORT"
        return 0
    fi
    if [[ "$1" == set ]]; then
        calls+=("wg $*")
        if [[ "${WG_SET_APPLIES:-1}" == 1 ]]; then
            CURRENT_PORT="$4"
        fi
        return 0
    fi
    return 1
}
ip() {
    printf '%s\n' "2: wg0    inet $CURRENT_ADDR brd 10.250.255.255 scope global wg0"
    return 0
}
"""


def _run_wg_apply(
    current_port: str, current_addr: str, *, wg_set_applies: bool = True
) -> subprocess.CompletedProcess[str]:
    block = _between(
        "# BEGIN apply WireGuard listen port and address to a running wg-quick",
        "# END apply WireGuard listen port and address to a running wg-quick",
    )
    script = (
        "WG_INTERFACE=wg0\n"
        "WG_LISTEN_PORT=51900\n"
        "WG_ADDRESS=10.250.0.1/16\n"
        f"CURRENT_PORT={shlex.quote(current_port)}\n"
        f"CURRENT_ADDR={shlex.quote(current_addr)}\n"
        f"WG_SET_APPLIES={1 if wg_set_applies else 0}\n"
        + _WG_APPLY_MOCK
        + block
        + '\nif ((${#calls[@]})); then printf "CALL %s\\n" "${calls[@]}"; fi\n'
    )
    return _run(script)


def test_wg_apply_uses_wg_set_when_only_listen_port_changed() -> None:
    result = _run_wg_apply("51821", "10.250.0.1/16")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["CALL wg set wg0 listen-port 51900"]


def test_wg_apply_restarts_when_address_changed() -> None:
    result = _run_wg_apply("51821", "10.250.0.2/16")

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["CALL restart wg-quick@wg0.service"]


def test_wg_apply_does_nothing_when_already_applied() -> None:
    result = _run_wg_apply("51900", "10.250.0.1/16")

    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


def test_wg_apply_fails_when_listen_port_does_not_take_effect() -> None:
    result = _run_wg_apply("51821", "10.250.0.1/16", wg_set_applies=False)

    assert result.returncode == 1
    assert "WireGuard 監聽 port 套用失敗" in result.stdout


# ── authorized_keys：沒有結尾換行時先補換行，整行比對避免誤判已存在 ──────


def _run_authorized_keys_append(
    tmp_path: Path, initial: bytes, pubkey: str
) -> tuple[subprocess.CompletedProcess[str], bytes]:
    keys = tmp_path / "authorized_keys"
    if initial:
        keys.write_bytes(initial)
    block = _between(
        "# BEGIN authorized_keys append", "# END authorized_keys append"
    ).replace("/root/.ssh/authorized_keys", shlex.quote(keys.as_posix()))
    result = _run(f"skylab_PUBKEY={shlex.quote(pubkey)}\n" + block)
    return result, keys.read_bytes() if keys.exists() else b""


def test_authorized_keys_append_separates_key_without_trailing_newline(
    tmp_path: Path,
) -> None:
    result, content = _run_authorized_keys_append(
        tmp_path, b"ssh-ed25519 AAAAold admin", "ssh-ed25519 BBBBnew skylab"
    )

    assert result.returncode == 0, result.stderr
    assert content == b"ssh-ed25519 AAAAold admin\nssh-ed25519 BBBBnew skylab\n"


def test_authorized_keys_append_does_not_duplicate_existing_key(
    tmp_path: Path,
) -> None:
    result, content = _run_authorized_keys_append(
        tmp_path,
        b"ssh-ed25519 BBBBnew skylab\n",
        "ssh-ed25519 BBBBnew skylab",
    )

    assert result.returncode == 0, result.stderr
    assert content == b"ssh-ed25519 BBBBnew skylab\n"


def test_authorized_keys_append_repairs_key_glued_to_previous_line(
    tmp_path: Path,
) -> None:
    result, content = _run_authorized_keys_append(
        tmp_path,
        b"ssh-ed25519 AAAAold ssh-ed25519 BBBBnew skylab",
        "ssh-ed25519 BBBBnew skylab",
    )

    assert result.returncode == 0, result.stderr
    assert content.splitlines() == [
        b"ssh-ed25519 AAAAold ssh-ed25519 BBBBnew skylab",
        b"ssh-ed25519 BBBBnew skylab",
    ]
