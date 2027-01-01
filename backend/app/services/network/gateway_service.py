"""Gateway 主機管理服務：SSH 連線、nginx／WireGuard 的狀態、設定檔與版本。"""

from __future__ import annotations

import ipaddress
import logging
import shlex
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from app.core.config import settings
from app.core.i18n import t
from app.exceptions import BadRequestError, ProxmoxError, UpstreamServiceError
from app.infrastructure.ssh import (
    SSHAuthenticationError,
    create_key_client,
    exec_command,
    forget_host_key,
)
from app.infrastructure.ssh import (
    generate_ed25519_keypair as _generate_ed25519_keypair,
)
from app.schemas.gateway import GatewayConfigPublic, GatewayWireGuardOverview
from app.services.network.nginx_gateway_service import NGINX_CONF_PATH

logger = logging.getLogger(__name__)

# nginx.conf 是 install.sh 寫好的主設定；SkyLab 自動產生的 http.conf／stream.conf
# 由它 include 進來，不開放在這裡手動編輯（見 nginx_gateway_service）
SERVICE_CONFIG_PATHS: dict[str, str] = {
    "nginx": NGINX_CONF_PATH,
}
SERVICE_SYSTEMD_UNITS: dict[str, str] = {
    "nginx": "nginx",
    "wireguard": f"wg-quick@{settings.WIREGUARD_INTERFACE}",
}
# wg-quick@ 的 reload 會以 wg0.conf 重新套用設定（syncconf），把執行期以
# wg set 加入、設定檔裡沒有的 peer 全部移除，而 reconciler 偵測不到
# reload，因此 wireguard 不開放 reload，要重整就用 restart
_SERVICE_ALLOWED_ACTIONS: dict[str, frozenset[str]] = {
    "nginx": frozenset({"start", "stop", "restart", "reload"}),
    "wireguard": frozenset({"start", "stop", "restart"}),
}
_SERVICE_LOG_LINES_MIN = 1
_SERVICE_LOG_LINES_MAX = 2000

# Gateway 上每條 SSH 指令的總時限（逾時由 exec_command 關掉 channel 並丟
# TimeoutError）。一般指令要容得下 WireGuard 兩層 flock 各等 15 秒再跑腳本；
# systemctl 啟停服務時 systemd 預設最多等 90 秒才強制結束，restart 是先停再啟，
# 留到兩倍以上。
GATEWAY_EXEC_TIMEOUT_SECONDS = 120
GATEWAY_SERVICE_CONTROL_TIMEOUT_SECONDS = 300
# SFTP channel 的單次讀寫閒置逾時：與 nginx_gateway_service 的寫入逾時一致
_SFTP_READ_TIMEOUT_SECONDS = 60


def _systemd_unit(service: str) -> str:
    unit = SERVICE_SYSTEMD_UNITS.get(service)
    if unit is None:
        raise BadRequestError(t("gateway.unknownService", service=service))
    return unit


def generate_ed25519_keypair() -> tuple[str, str]:
    return _generate_ed25519_keypair()


def to_public_config(config: Any | None) -> GatewayConfigPublic:
    """Gateway 連線設定的對外樣貌：只帶公鑰，私鑰不出後端。"""
    if config is None:
        return GatewayConfigPublic(
            host="", ssh_port=22, ssh_user="root", public_key="", is_configured=False
        )
    return GatewayConfigPublic(
        host=config.host,
        ssh_port=config.ssh_port,
        ssh_user=config.ssh_user,
        public_key=config.public_key,
        is_configured=bool(config.host and config.encrypted_private_key),
    )


def test_saved_connection(session: object) -> tuple[bool, str]:
    """用已儲存的 Gateway 設定測一次 SSH；還沒設定好時回 (False, 原因)。"""
    from app.repositories import gateway_config as gw_repo

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host or not config.encrypted_private_key:
        return False, t("gateway.ssh_not_configured")
    return test_connection(
        host=config.host,
        ssh_port=config.ssh_port,
        ssh_user=config.ssh_user,
        private_key_pem=gw_repo.get_decrypted_private_key(config),
    )


def reset_host_key(session: object) -> str:
    """清除 Gateway VM 的 pinned SSH host key，回傳被清除的 host。

    Gateway VM 重灌或更換機器後 host key 會改變，導致 TOFU 釘選拒絕連線；
    管理員確認變更為預期後呼叫此函式，下次連線會重新記錄新的 host key。
    """
    from app.repositories import gateway_config as gw_repo

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host:
        raise BadRequestError(t("gateway.gatewayIpNotConfigured"))
    forget_host_key(config.host)
    return config.host


def make_client(host: str, ssh_port: int, ssh_user: str, private_key_pem: str):
    return create_key_client(
        host,
        ssh_port,
        ssh_user,
        private_key_pem,
        timeout=10,
    )


def privileged_command(command: str) -> str:
    """以 root 執行遠端指令：本身是 root 直接跑，否則試免密碼 sudo。

    SSH 帳號可能是非 root 的免密碼 sudo 帳號（安裝流程支援），但
    systemctl、journalctl、wg、nft、flock 等操作只有 root 能做；
    執行期指令要和安裝流程共用同一套提權包裝，否則安裝成功後
    任何操作都會被拒絕。指令用 ``bash -c`` 包起來再 sudo，否則
    含分號的複合指令只有第一段會經 sudo。
    """
    run = f"bash -c {shlex.quote(command)} skylab-gateway"
    return (
        f'if [ "$(id -u)" = 0 ]; then {run}; '
        f"elif sudo -n true 2>/dev/null; then sudo -n {run}; "
        'else echo "sudo required"; exit 3; fi'
    )


def _exec(
    client: Any, command: str, *, timeout: float = GATEWAY_EXEC_TIMEOUT_SECONDS
) -> tuple[int, str, str]:
    return exec_command(client, command, timeout=timeout)


def exec_checked(
    client: Any,
    command: str,
    error_message: str,
    *,
    timeout: float = GATEWAY_EXEC_TIMEOUT_SECONDS,
) -> str:
    code, out, err = _exec(client, command, timeout=timeout)
    if code != 0:
        detail = (err or out).strip() or t("gateway.noOutput")
        raise ProxmoxError(t("gateway.commandFailedWithDetail", message=error_message, detail=detail))
    return out


def _get_config(session: object) -> Any:
    from app.repositories import gateway_config as gw_repo

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host or not config.encrypted_private_key:
        raise BadRequestError(t("gateway.gatewayNotConfigured"))
    return config


def _get_credentials(session: object) -> tuple[Any, str]:
    """回傳 (Gateway 設定, 解密後的 SSH 私鑰)；未設定時 raise BadRequestError。"""
    from app.repositories.gateway_config import get_decrypted_private_key

    config = _get_config(session)
    return config, get_decrypted_private_key(config)


@contextmanager
def _ssh_client(config: Any, private_key_pem: str) -> Iterator[Any]:
    """用已驗證的設定開 SSH 連線，離開時一定關閉（連線失敗的例外原樣拋出）。"""
    client = make_client(config.host, config.ssh_port, config.ssh_user, private_key_pem)
    try:
        yield client
    finally:
        client.close()


@contextmanager
def gateway_client(session: object) -> Iterator[Any]:
    """讀 Gateway 設定、解密金鑰並開 SSH 連線；未設定時 raise BadRequestError。"""
    config, private_key_pem = _get_credentials(session)
    with _ssh_client(config, private_key_pem) as client:
        yield client


@contextmanager
def gateway_client_or_502(session: object) -> Iterator[Any]:
    """同 ``gateway_client``，但連不上 Gateway 時改丟 502（給要回應管理員的 API 用）。"""
    config, private_key_pem = _get_credentials(session)
    try:
        client = make_client(config.host, config.ssh_port, config.ssh_user, private_key_pem)
    except Exception as exc:
        raise UpstreamServiceError(t("gateway.installConnectFailed", error=exc)) from exc
    try:
        yield client
    finally:
        client.close()


def test_connection(
    host: str,
    ssh_port: int,
    ssh_user: str,
    private_key_pem: str,
) -> tuple[bool, str]:
    client = None
    try:
        client = make_client(host, ssh_port, ssh_user, private_key_pem)
        _, out, _ = _exec(client, "echo ok")
        if out.strip() == "ok":
            return True, t("gateway.connectionOk")
        return False, t("gateway.unexpectedEchoResponse", output=out)
    except SSHAuthenticationError:
        return False, t("gateway.sshAuthFailed")
    except Exception as exc:
        return False, t("gateway.connectionFailed", error=exc)
    finally:
        if client is not None:
            client.close()


def read_service_config(session: object, service: str) -> str:
    config, private_key_pem = _get_credentials(session)

    path = SERVICE_CONFIG_PATHS.get(service)
    if path is None:
        raise BadRequestError(t("gateway.unknownService", service=service))

    with _ssh_client(config, private_key_pem) as client:
        try:
            sftp = client.open_sftp()
            try:
                # connect 的 timeout 不管 SFTP 之後的讀寫，卡住的主機會
                # 讓讀取無限等著；設 channel 逾時後由外層轉成 502
                sftp.get_channel().settimeout(_SFTP_READ_TIMEOUT_SECONDS)
                try:
                    with sftp.open(path, "r") as handle:
                        return handle.read().decode()
                except FileNotFoundError:
                    return ""
            finally:
                sftp.close()
        except Exception as exc:
            raise ProxmoxError(
                t("gateway.readServiceConfigFailed", service=service, error=exc)
            )


def write_service_config(session: object, service: str, content: str) -> None:
    config, private_key_pem = _get_credentials(session)

    path = SERVICE_CONFIG_PATHS.get(service)
    if path is None:
        raise BadRequestError(t("gateway.unknownService", service=service))

    from app.services.network import nginx_gateway_service as nginx

    with _ssh_client(config, private_key_pem) as client:
        try:
            # 管理員手動改 nginx.conf 也要先過 nginx -t，壞設定會被還原；
            # 不自動 reload，讓管理員決定何時套用
            nginx.write_validated_config(client, path, content, reload=False)
        except ProxmoxError:
            raise
        except Exception as exc:
            raise ProxmoxError(
                t("gateway.writeServiceConfigFailed", service=service, error=exc)
            )


def control_service(session: object, service: str, action: str) -> tuple[bool, str]:
    config, private_key_pem = _get_credentials(session)

    valid_actions = {"start", "stop", "restart", "reload"}
    if action not in valid_actions:
        raise BadRequestError(t("gateway.invalidAction", action=action))

    unit = _systemd_unit(service)
    if action not in _SERVICE_ALLOWED_ACTIONS.get(service, frozenset()):
        raise BadRequestError(
            t("gateway.serviceActionNotAllowed", service=service, action=action)
        )

    # 連不上 Gateway 或指令出錯都回 (False, 訊息)，不往外拋
    try:
        with _ssh_client(config, private_key_pem) as client:
            if action == "restart":
                # Some services hang on restart; do stop+start with a kill fallback
                _exec(
                    client,
                    privileged_command(
                        f"systemctl stop {unit} 2>&1; sleep 1; "
                        f"systemctl kill -s SIGKILL {unit} 2>/dev/null; "
                        f"systemctl start {unit} 2>&1"
                    ),
                    timeout=GATEWAY_SERVICE_CONTROL_TIMEOUT_SECONDS,
                )
                code, out, err = _exec(
                    client, privileged_command(f"systemctl is-active {unit} 2>&1")
                )
                if out.strip() == "active":
                    return True, t("gateway.serviceRestartDone", service=service)
                return False, t(
                    "gateway.serviceRestartState", service=service, state=out.strip()
                )
            code, out, err = _exec(
                client,
                privileged_command(f"systemctl {action} {unit} 2>&1"),
                timeout=GATEWAY_SERVICE_CONTROL_TIMEOUT_SECONDS,
            )
            output = (out + err).strip()
            return code == 0, output or t(
                "gateway.serviceActionDone", service=service, action=action
            )
    except Exception as exc:
        return False, str(exc)


def get_service_logs(session: object, service: str, lines: int = 50) -> tuple[bool, str]:
    """Read recent journalctl logs for a service on the Gateway VM."""
    if not _SERVICE_LOG_LINES_MIN <= lines <= _SERVICE_LOG_LINES_MAX:
        raise BadRequestError(t("gateway.serviceLogLinesInvalid", lines=lines))

    config, private_key_pem = _get_credentials(session)

    unit = _systemd_unit(service)

    with _ssh_client(config, private_key_pem) as client:
        code, out, err = _exec(
            client,
            privileged_command(
                f"journalctl -u {unit} --no-pager -n {lines} 2>&1"
            ),
        )
        if code != 0:
            detail = (err or out).strip() or t("gateway.noOutput")
            raise ProxmoxError(
                t("gateway.serviceLogsReadFailed", service=service, detail=detail)
            )
        return True, (out + err).strip()


def get_service_status(session: object, service: str) -> tuple[bool, str]:
    config, private_key_pem = _get_credentials(session)

    unit = _systemd_unit(service)

    # 查不到狀態（連不上 Gateway、指令失敗）要拋錯讓路由回 502，前端才會
    # 顯示「無法取得狀態」；只有真的查到 is-active 非 0 才回 active=False
    # is-active／show 不需要 root，直接執行：包進 privileged_command 時 SSH
    # 帳號沒有免密碼 sudo 會印 "sudo required" 並以 exit 3 結束，和
    # inactive 同碼，查不到的狀態會被誤報成「已停止」
    try:
        with _ssh_client(config, private_key_pem) as client:
            code, _, _ = _exec(client, f"systemctl is-active {unit}")
            _, status_out, _ = _exec(
                client,
                f"systemctl show {unit} --no-page "
                f"-p ActiveState,SubState,MainPID 2>&1 | head -5",
            )
            return code == 0, status_out.strip()
    except Exception as exc:
        logger.error("取得 %s 服務狀態失敗：%s", service, exc, exc_info=True)
        raise UpstreamServiceError(
            t("gateway.serviceStatusUnavailable", service=service, error=exc)
        ) from exc


def _parse_wireguard_dump(
    output: str, *, now_timestamp: int | None = None
) -> dict[str, int | bool | None]:
    """Parse `wg show <interface> dump` without returning any key material."""
    lines = [line.split("\t") for line in output.splitlines() if line.strip()]
    if not lines:
        return {
            "listen_port": None,
            "live_peers": 0,
            "recent_handshakes": 0,
            "transfer_rx_bytes": 0,
            "transfer_tx_bytes": 0,
            "inspection_available": False,
        }

    now_value = (
        now_timestamp
        if now_timestamp is not None
        else int(datetime.now(timezone.utc).timestamp())
    )

    def integer(value: str | None) -> int:
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    interface = lines[0]
    peers = lines[1:]
    handshakes = [integer(peer[4] if len(peer) > 4 else None) for peer in peers]
    return {
        # `wg show <interface> dump` interface row:
        # private-key, public-key, listen-port, fwmark.
        "listen_port": integer(interface[2] if len(interface) > 2 else None) or None,
        "live_peers": len(peers),
        "recent_handshakes": sum(
            1
            for handshake in handshakes
            if handshake > 0 and 0 <= now_value - handshake <= 180
        ),
        "transfer_rx_bytes": sum(
            integer(peer[5] if len(peer) > 5 else None) for peer in peers
        ),
        "transfer_tx_bytes": sum(
            integer(peer[6] if len(peer) > 6 else None) for peer in peers
        ),
        "inspection_available": True,
    }


def wireguard_endpoint_host(config: object | None) -> str:
    """WireGuard 用戶端要連的主機：``WIREGUARD_ENDPOINT_HOST`` 優先，否則用 Gateway 位址。

    兩者都沒有時回空字串，由呼叫端決定要不要報錯。
    """
    return settings.WIREGUARD_ENDPOINT_HOST.strip() or (
        getattr(config, "host", None) or ""
    )


def format_endpoint(host: str, port: int) -> str:
    """``host:port``；IPv6 位址加中括號（WireGuard Endpoint 的寫法）。"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return f"{host}:{port}"
    return f"[{address}]:{port}" if address.version == 6 else f"{address}:{port}"


def get_wireguard_overview(session: object) -> GatewayWireGuardOverview:
    """Return a secret-free WireGuard control-plane and runtime summary."""
    from app.repositories import wireguard_peer as peer_repo
    from app.services.network import ip_management_service

    now = datetime.now(timezone.utc)
    config, private_key_pem = _get_credentials(session)
    interface = settings.WIREGUARD_INTERFACE
    unit = _systemd_unit("wireguard")
    active_sessions = peer_repo.list_active_unexpired(  # type: ignore[arg-type]
        session=session, now=now
    )
    expired_sessions = peer_repo.list_expired_active(  # type: ignore[arg-type]
        session=session, now=now
    )
    subnet = ip_management_service.get_subnet_config(session)  # type: ignore[arg-type]

    metrics = _parse_wireguard_dump("")
    try:
        with _ssh_client(config, private_key_pem) as client:
            code, out, _err = _exec(
                client,
                privileged_command(
                    f"wg show {shlex.quote(interface)} dump 2>/dev/null"
                ),
            )
            if code == 0:
                metrics = _parse_wireguard_dump(out)
    except Exception as exc:
        logger.warning("Unable to inspect WireGuard runtime on Gateway VM: %s", exc)

    return GatewayWireGuardOverview(
        mode="wireguard",
        interface=interface,
        systemd_unit=unit,
        endpoint=format_endpoint(
            wireguard_endpoint_host(config), settings.WIREGUARD_ENDPOINT_PORT
        ),
        client_subnet=settings.WIREGUARD_CLIENT_SUBNET,
        vm_subnet=subnet.cidr if subnet else settings.WIREGUARD_VM_SUBNET,
        session_ttl_seconds=settings.WIREGUARD_SESSION_TTL_SECONDS,
        reconcile_enabled=settings.WIREGUARD_RECONCILE_ENABLED,
        authorized_sessions=len(active_sessions),
        expired_sessions=len(expired_sessions),
        inspected_at=now,
        **metrics,
    )


# ─── UFW 對外 port 放行範圍同步 ────────────────────────────────────────────────
# install.sh 只在安裝時放行當時的 FORWARD_PORT_RANGE；IP 管理改了配號池之後，
# nginx 會監聽新範圍，UFW 卻還是舊規則，外部連入會被預設拒絕且畫面沒有錯誤。
# 子網設定存檔時若配號池有變，就經 SSH 把「SkyLab port forwarding」規則換成新範圍。

_FORWARD_UFW_COMMENT = "SkyLab port forwarding"


def normalize_extra_forward_ports(
    start: int,
    end: int,
    extra_ports: Iterable[tuple[int, str]] | None,
) -> list[tuple[int, str]]:
    """驗證並整理新範圍外仍要放行的單一 port。

    每一筆都必須是整數 port 與 ``tcp``／``udp``，否則拋 ``ValueError``；
    落在新範圍內的 port 不重複列出，相同 (port, protocol) 只保留一筆。
    """
    normalized: set[tuple[int, str]] = set()
    for item in extra_ports or ():
        try:
            port, protocol = item
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid extra forward port: {item!r}") from exc
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
            or not isinstance(protocol, str)
            or protocol.lower() not in {"tcp", "udp"}
        ):
            raise ValueError(f"invalid extra forward port: {item!r}")
        if start <= port <= end:
            continue
        normalized.add((port, protocol.lower()))
    return sorted(normalized)


def out_of_range_forward_ports(
    rules: Iterable[Any], start: int, end: int
) -> list[tuple[int, str]]:
    """從 NAT 規則挑出新範圍外、仍在使用的 (port, protocol)。

    只收 tcp／udp 且 port 為整數的規則；其他協定或壞資料直接略過，
    避免一筆舊規則擋住整批同步。
    """
    found: set[tuple[int, str]] = set()
    for rule in rules:
        port = getattr(rule, "external_port", None)
        protocol = getattr(rule, "protocol", None)
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
            or not isinstance(protocol, str)
            or protocol.lower() not in {"tcp", "udp"}
            or start <= port <= end
        ):
            continue
        found.add((port, protocol.lower()))
    return sorted(found)


def build_forward_port_sync_command(
    start: int,
    end: int,
    extra_ports: Iterable[tuple[int, str]] | None = None,
) -> str:
    """組出在 Gateway 上放行新範圍、再清掉舊放行規則的指令（純函式，方便測試）。

    先寫入並套用 ``ip_local_reserved_ports``，再放行新範圍的 TCP 與 UDP
    以及新範圍外仍在使用的單一 port；最後才從 ``ufw status numbered`` 挑出
    備註為 ``SkyLab port forwarding``、但 port／協定不在這次清單裡的舊規則
    刪除（UFW 啟用時才列得出編號，未啟用時直接放行即可）。順序是刻意的：
    前面任何一步失敗（例如 ``sysctl -w`` 被拒或指令逾時）時舊規則還在，
    轉發不會中斷；範圍沒變時已存在的規則不會被重刪。SSH 帳號不是 root 時
    試免密碼 sudo，兩者皆否印 ``ROOT=0`` 讓呼叫端判斷。
    """
    extras = normalize_extra_forward_ports(start, end, extra_ports)
    reserved_ports = f"{start}-{end}" + "".join(
        f",{port}" for port in sorted({port for port, _protocol in extras})
    )
    desired_specs = f"{start}:{end}/tcp {start}:{end}/udp" + "".join(
        f" {port}/{protocol}" for port, protocol in extras
    )
    extra_allows = "".join(
        f'ufw allow "{port}/{protocol}" comment "{_FORWARD_UFW_COMMENT}"\n'
        for port, protocol in extras
    )
    inner = f"""set -eu
command -v ufw >/dev/null 2>&1 || {{ echo "ufw not installed"; exit 1; }}
cat >/etc/sysctl.d/91-skylab-forward-ports.conf <<EOF
# SkyLab Port 轉發配號池：保留給 nginx stream，不給臨時連線用
net.ipv4.ip_local_reserved_ports = {reserved_ports}
EOF
sysctl -w "net.ipv4.ip_local_reserved_ports={reserved_ports}" >/dev/null
ufw allow "{start}:{end}/tcp" comment "{_FORWARD_UFW_COMMENT}"
ufw allow "{start}:{end}/udp" comment "{_FORWARD_UFW_COMMENT}"
{extra_allows}ufw_status="$(ufw status)"
if grep -Fq "Status: active" <<<"$ufw_status"; then
  stale_numbers="$(ufw status numbered | awk -v desired="{desired_specs}" '
    BEGIN {{ n = split(desired, want, " "); for (i = 1; i <= n; i++) keep[want[i]] = 1 }}
    /^[[:space:]]*\\[[[:space:]]*[0-9]+\\]/ && /# {_FORWARD_UFW_COMMENT}[[:space:]]*$/ {{
        rest = $0
        sub(/^.*\\]/, "", rest)
        sub(/^[[:space:]]+/, "", rest)
        spec = rest
        sub(/[[:space:]].*$/, "", spec)
        if (spec !~ /^[0-9]+:[0-9]+\\/(tcp|udp)$/ && spec !~ /^[0-9]+\\/(tcp|udp)$/) next
        if (!(spec in keep)) {{
            line = $0
            sub(/^[[:space:]]*\\[[[:space:]]*/, "", line)
            sub(/\\].*$/, "", line)
            print line
        }}
    }}
  ' | sort -rn)"
  for rule_number in $stale_numbers; do
    ufw --force delete "$rule_number"
  done
fi
echo "SYNCED {start}:{end}"
"""
    run = f"bash -c {shlex.quote(inner)}"
    return (
        'if [ "$(id -u)" = 0 ]; then '
        f"{run}; "
        f'elif sudo -n true 2>/dev/null; then sudo -n {run}; '
        'else echo ROOT=0; exit 3; fi'
    )


def sync_forward_port_range(session: object, start: int, end: int) -> bool:
    """把 Gateway 的 UFW 對外 port 放行範圍換成新的配號池。

    Gateway 尚未設定（沒 host 或沒 SSH 金鑰）時跳過並回 ``False``，不算失敗；
    SSH 或指令失敗時拋 ``UpstreamServiceError``，由呼叫端記錄並回報。
    """
    if not isinstance(start, int) or not isinstance(end, int) or not (
        1024 <= start <= end <= 65535
    ):
        raise BadRequestError(t("ip.forward_port_range_invalid"))

    from app.repositories import gateway_config as gw_repo
    from app.repositories import nat_rule as nat_rule_repo

    config = gw_repo.get_gateway_config(session)  # type: ignore[arg-type]
    if config is None or not config.host or not config.encrypted_private_key:
        return False
    # 配號池外仍有 NAT 規則的 port 還在用，換範圍時不能一起刪掉放行；
    # 下一次同步若規則已不存在，就會自動停止放行那個 port。
    extra_ports = out_of_range_forward_ports(
        nat_rule_repo.list_rules(session), start, end  # type: ignore[arg-type]
    )
    private_key_pem = gw_repo.get_decrypted_private_key(config)

    try:
        with _ssh_client(config, private_key_pem) as client:
            code, out, err = _exec(
                client, build_forward_port_sync_command(start, end, extra_ports)
            )
    except Exception as exc:
        raise UpstreamServiceError(
            t(
                "gateway.forwardPortSyncFailed",
                start=start,
                end=end,
                detail=str(exc),
            )
        ) from exc
    if code != 0 or f"SYNCED {start}:{end}" not in out:
        detail = (err or out).strip() or t("gateway.noOutput")
        raise UpstreamServiceError(
            t(
                "gateway.forwardPortSyncFailed",
                start=start,
                end=end,
                detail=detail,
            )
        )
    return True
