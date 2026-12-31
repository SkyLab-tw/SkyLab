#!/usr/bin/env bash
# =============================================================================
# SkyLab - Gateway 主機安裝腳本
# 支援系統：只支援 Debian 13（trixie）；其他系統（含 Debian 12）一開始就停止
# 安裝服務：nginx（Port 轉發 stream + 網域反向代理 http）+ WireGuard
#           + nftables ACL / SNAT
# HTTPS 憑證不由這台簽發：管理員自行準備後放在 Gateway 上（建議 /etc/ssl/skylab/），
# 再到 SkyLab「閘道 VM → HTTPS 憑證」填路徑
# =============================================================================

set -euo pipefail
export LC_ALL=C

# ── 接受 SkyLab 公鑰參數 ────────────────────────────────────────────────
# 用法：bash install.sh "<ssh-ed25519 AAAA...>"
# 若提供公鑰，自動寫入 /root/.ssh/authorized_keys
skylab_PUBKEY="${1:-}"

# ── Port 轉發設定（可用同名環境變數覆寫）──────────────────────────────────
# 對外 port 自動配號池（與 SkyLab「IP 管理」子網設定的 forward_port_start/end 一致），
# UFW 會放行這段 TCP/UDP；手動填其他 port 的轉發要自己再 ufw allow
FORWARD_PORT_RANGE="${FORWARD_PORT_RANGE:-30000:39999}"
# 配號池外仍在使用的單一 port，格式為逗號分隔的 port/proto（例如 30000/tcp,30001/udp），
# 由後端安裝流程帶入；重裝時一併放行，格式不正確的項目會忽略
FORWARD_PORT_EXTRAS="${FORWARD_PORT_EXTRAS:-}"

# ── 監控設定（可用同名環境變數覆寫）──────────────────────────────────────
# Prometheus 所在主機（通常就是跑 SkyLab docker compose 的那台）的 IP／CIDR，
# 可用空白或逗號分隔多個；UFW 只對它們開放下面兩個 exporter port。
# 留空就不開放，Prometheus 會抓不到 Gateway（安裝完成時會提醒）。
MONITORING_ALLOW_FROM="${MONITORING_ALLOW_FROM:-}"
# Debian prometheus-node-exporter／prometheus-nginx-exporter 的預設 port，
# 與後端 GATEWAY_NODE_EXPORTER_PORT／GATEWAY_NGINX_EXPORTER_PORT 一致
NODE_EXPORTER_PORT=9100
NGINX_EXPORTER_PORT=9113
# nginx stub_status 只綁 127.0.0.1，給本機的 nginx exporter 讀
NGINX_STATUS_PORT=9180

# ── WireGuard 設定（可用同名環境變數覆寫）──────────────────────────────────
WG_INTERFACE="${WG_INTERFACE:-wg0}"
WG_ADDRESS="${WG_ADDRESS:-10.250.0.1/16}"
WG_CLIENT_SUBNET="${WG_CLIENT_SUBNET:-10.250.0.0/16}"
WG_VM_SUBNET="${WG_VM_SUBNET:-10.10.0.0/16}"
WG_VM_INTERFACE="${WG_VM_INTERFACE:-eth1}"
WG_SNAT_ADDRESS="${WG_SNAT_ADDRESS:-10.10.0.2}"
WG_INGRESS_INTERFACE="${WG_INGRESS_INTERFACE:-eth0}"
WG_LISTEN_PORT="${WG_LISTEN_PORT:-51821}"
WG_ACL_TIMEOUT="${WG_ACL_TIMEOUT:-8h}"
WG_UFW_FORWARD_COMMENT="SkyLab WireGuard routed traffic after nft ACL"

WG_DIR="/etc/wireguard"
WG_CONFIG="${WG_DIR}/${WG_INTERFACE}.conf"
NFT_DIR="/etc/nftables.d"
NFT_CONFIG="${NFT_DIR}/skylab-wg.nft"
FIREWALL_UNIT="/etc/systemd/system/skylab-wg-firewall.service"
WG_OVERRIDE_DIR="/etc/systemd/system/wg-quick@${WG_INTERFACE}.service.d"
WG_OVERRIDE="${WG_OVERRIDE_DIR}/skylab.conf"
BACKUP_ROOT="/root/skylab-backups"
MANAGED_WG_MARKER="# SkyLab managed WireGuard interface"
LEGACY_WG_MARKER="# Campus Cloud managed WireGuard interface"
NGINX_DIR="/etc/nginx"
NGINX_CONF="${NGINX_DIR}/nginx.conf"
NGINX_MANAGED_DIR="${NGINX_DIR}/skylab"
NGINX_MARKER="# SkyLab managed nginx.conf"
NGINX_CONFIG_PREEXISTED=false
if [[ -s "$NGINX_CONF" ]]; then
    NGINX_CONFIG_PREEXISTED=true
fi

# ── 顏色輸出 ──────────────────────────────────────────────────────────────────
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

info()    { echo -e "${GREEN}[INFO]${NC} $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC} $*"; }
error()   { echo -e "${RED}[ERROR]${NC} $*"; exit 1; }
section() { echo -e "\n${GREEN}══════ $* ══════${NC}"; }

# ── 系統版本檢查 ──────────────────────────────────────────────────────────────
# BEGIN supported OS check
# 下面的 nftables 規則用到 `nft destroy table`（nftables ≥ 1.0.8），Debian 12 的
# 1.0.6 不支援，會在改完 nginx、UFW 之後才失敗、留下半套設定，所以動手前先擋下。
# Debian 13 的開發版（testing）os-release 沒有 VERSION_ID，改看 VERSION_CODENAME。
os_fields=()
if [[ -r /etc/os-release ]]; then
    # 在子 shell 讀，避免 os-release 的 NAME、ID 等變數蓋掉本腳本的設定
    mapfile -t os_fields < <(
        # shellcheck source=/dev/null
        . /etc/os-release
        printf '%s\n' "${ID:-}" "${VERSION_ID:-}" "${VERSION_CODENAME:-}" "${PRETTY_NAME:-}"
    )
fi
os_id="${os_fields[0]:-}"
os_version_id="${os_fields[1]:-}"
os_codename="${os_fields[2]:-}"
os_pretty="${os_fields[3]:-未知系統}"
if [[ "$os_id" != debian ]] \
    || { [[ "$os_version_id" != 13 ]] \
        && ! [[ -z "$os_version_id" && "$os_codename" == trixie ]]; }; then
    error "此安裝腳本只支援 Debian 13（trixie），偵測到：${os_pretty}。Debian 12 的 nftables 不支援 nft destroy table，請改用 Debian 13 建立 Gateway 主機。"
fi
# END supported OS check

# ── Root 檢查 ─────────────────────────────────────────────────────────────────
[[ $EUID -eq 0 ]] || error "請以 root 執行此腳本（sudo bash install.sh）"

# ── 系統更新 ──────────────────────────────────────────────────────────────────
section "系統更新"
apt-get update -qq
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq \
    curl wget ca-certificates gnupg lsb-release openssl tar iproute2

for command in ip ss systemctl tar flock; do
    command -v "$command" >/dev/null || error "缺少必要指令：${command}"
done

ip link show "$WG_VM_INTERFACE" >/dev/null 2>&1 \
    || error "找不到 VM 內網介面：${WG_VM_INTERFACE}"
ip link show "$WG_INGRESS_INTERFACE" >/dev/null 2>&1 \
    || error "找不到 WireGuard 對外介面：${WG_INGRESS_INTERFACE}"
ip -4 address show dev "$WG_VM_INTERFACE" | grep -Fq "${WG_SNAT_ADDRESS}/" \
    || error "${WG_VM_INTERFACE} 未設定 SNAT 位址 ${WG_SNAT_ADDRESS}"

if [[ -f "$WG_CONFIG" ]] && ! grep -Fq "$MANAGED_WG_MARKER" "$WG_CONFIG" \
    && ! grep -Fq "$LEGACY_WG_MARKER" "$WG_CONFIG"; then
    error "拒絕覆寫非 SkyLab 管理的 WireGuard 設定：${WG_CONFIG}"
fi

if ss -H -lun "sport = :${WG_LISTEN_PORT}" | grep -q .; then
    current_port=""
    if command -v wg >/dev/null 2>&1; then
        current_port="$(wg show "$WG_INTERFACE" listen-port 2>/dev/null || true)"
    fi
    [[ "$current_port" == "$WG_LISTEN_PORT" ]] \
        || error "UDP ${WG_LISTEN_PORT} 已被其他服務使用"
fi

# 修改任何 Gateway 設定前先建立可驗證備份。
section "備份現有 Gateway 設定"
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
backup="${BACKUP_ROOT}/gateway-${stamp}"
install -d -m 700 "$backup"
if command -v iptables-save >/dev/null 2>&1; then
    iptables-save >"${backup}/iptables-save.txt"
else
    printf '%s\n' "iptables-save unavailable" >"${backup}/iptables-save.txt"
fi
ip -details address show >"${backup}/ip-address.txt"
ip route show table all >"${backup}/ip-routes.txt"
if command -v ufw >/dev/null 2>&1; then
    ufw status numbered >"${backup}/ufw-status.txt"
else
    printf '%s\n' "ufw unavailable" >"${backup}/ufw-status.txt"
fi
tar_paths=()
for path in \
    etc/nginx etc/letsencrypt etc/haproxy etc/traefik \
    etc/wireguard etc/nftables.d etc/ufw \
    etc/systemd/network etc/systemd/system etc/sysctl.d; do
    [[ -e "/${path}" ]] && tar_paths+=("${path}")
done
[[ -f /etc/sysctl.conf ]] && tar_paths+=(etc/sysctl.conf)
if ((${#tar_paths[@]})); then
    tar -C / -czf "${backup}/gateway-config.tgz" "${tar_paths[@]}"
else
    tar -C / -czf "${backup}/gateway-config.tgz" --files-from /dev/null
fi
find "$backup" -maxdepth 1 -type f ! -name SHA256SUMS -print0 \
    | sort -z \
    | xargs -0 sha256sum >"${backup}/SHA256SUMS"
sha256sum -c "${backup}/SHA256SUMS" >/dev/null
info "備份完成：${backup}"

apt-get install -y -qq \
    nginx libnginx-mod-stream \
    wireguard-tools nftables ufw

# Debian 的全域 nftables.service 可能載入含 `flush ruleset` 的規則；SkyLab
# 使用自己的獨立 unit，避免清除 UFW、NetBird 或其他既有服務的規則。
systemctl disable --now nftables.service >/dev/null 2>&1 || true

for command in wg nft ufw nginx openssl; do
    command -v "$command" >/dev/null || error "缺少必要指令：${command}"
done

# =============================================================================
# 1. nginx（Port 轉發 + 網域反向代理）
# =============================================================================
section "安裝 nginx"

# 舊版 Gateway 裝過 haproxy / traefik：它們佔著 80/443 與轉發 port，nginx 起不來，
# 先停掉並取消開機啟動（設定檔留在原位、已列入本次備份）。
for legacy in haproxy traefik; do
    if systemctl list-unit-files "${legacy}.service" 2>/dev/null | grep -q "^${legacy}.service"; then
        warn "停用舊的 ${legacy} 服務（已被 nginx 取代）"
        systemctl disable --now "${legacy}.service" >/dev/null 2>&1 || true
    fi
done

nginx -V 2>&1 | grep -q -- "--with-stream" \
    || error "這個 nginx 沒有 stream 模組，無法做 Port 轉發（需要 libnginx-mod-stream 或 nginx-full）"

install -d -m 755 "$NGINX_MANAGED_DIR"

# nginx.conf 由 SkyLab 持有：初次安裝寫入；重跑時保留；若是別人改過的設定則停下來。
# Debian 剛裝好、沒動過的預設 nginx.conf 可以直接覆寫（dpkg -V 查不到修改紀錄）。
if grep -Fq "$NGINX_MARKER" "$NGINX_CONF" 2>/dev/null; then
    info "保留現有 SkyLab nginx.conf"
elif [[ "$NGINX_CONFIG_PREEXISTED" == true ]] \
    && dpkg -V nginx-common 2>/dev/null | grep -q "${NGINX_CONF}$"; then
    error "偵測到既有且非 SkyLab 管理的 nginx.conf，已停止避免覆寫"
else
    cat > "$NGINX_CONF" << 'NGINX_EOF'
# SkyLab managed nginx.conf
# 此檔案由 SkyLab Gateway 安裝腳本產生。可以在 SkyLab「閘道」頁面編輯，
# 但 /etc/nginx/skylab/http.conf 與 stream.conf 由 SkyLab 後端自動重建，請勿手動修改。

user www-data;
worker_processes auto;
pid /run/nginx.pid;
error_log /var/log/nginx/error.log;
worker_rlimit_nofile 65536;
include /etc/nginx/modules-enabled/*.conf;

events {
    worker_connections 4096;
}

# ── 網域反向代理（domain → VM）─────────────────────────────────────────────
http {
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    sendfile on;
    server_tokens off;
    access_log /var/log/nginx/access.log;
    # 上傳大小交給後面的 VM 服務自己限制
    client_max_body_size 0;

    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;
    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 1d;

    # server_names_hash_bucket_size / server_names_hash_max_size 由 SkyLab 寫在 http.conf
    # （依最長的網域計算），這裡不要再設，重複宣告會讓 nginx -t 失敗

    # 沒對到任何已發布網域的請求一律關閉連線（443 用安裝時產生的自簽憑證完成握手）
    server {
        listen 80 default_server;
        server_name _;
        return 444;
    }
    server {
        listen 443 ssl default_server;
        server_name _;
        ssl_certificate /etc/nginx/skylab/fallback.crt;
        ssl_certificate_key /etc/nginx/skylab/fallback.key;
        return 444;
    }

    # 本機 stub_status（給 prometheus-nginx-exporter；install.sh 每次重寫）
    include /etc/nginx/skylab/status.conf;

    # SkyLab 自動管理：每個對外網址一個 server 區塊
    include /etc/nginx/skylab/http.conf;
}

# ── Port 轉發（對外 port → VM:port，TCP/UDP）──────────────────────────────
stream {
    log_format skylab_stream '$remote_addr [$time_local] $protocol $status '
                             '$bytes_sent $bytes_received $session_time "$upstream_addr"';
    access_log /var/log/nginx/stream.log skylab_stream;

    # SkyLab 自動管理：每條轉發規則一個 server 區塊
    include /etc/nginx/skylab/stream.conf;
}
NGINX_EOF
fi

# Debian 預設站台也監聽 80，會搶走 default_server；SkyLab 不用它
rm -f "${NGINX_DIR}/sites-enabled/default"

# SkyLab 自動管理的兩份設定：初次安裝建空檔（nginx.conf 有 include，缺檔會起不來），
# 重跑時保留後端已同步的內容
for managed in http.conf stream.conf; do
    if [[ ! -f "${NGINX_MANAGED_DIR}/${managed}" ]]; then
        printf '# SkyLab 自動管理的設定，請勿手動修改\n' > "${NGINX_MANAGED_DIR}/${managed}"
    fi
done

# stub_status 只聽 127.0.0.1，外面連不到；每次安裝都重寫（port 以本腳本為準）
cat > "${NGINX_MANAGED_DIR}/status.conf" << STATUS_EOF
# SkyLab：給本機 prometheus-nginx-exporter 讀的 stub_status，由 install.sh 產生
server {
    listen 127.0.0.1:${NGINX_STATUS_PORT};
    server_name _;
    access_log off;
    location = /stub_status {
        stub_status;
    }
    location / {
        return 404;
    }
}
STATUS_EOF
# BEGIN nginx.conf include checks
# 重跑時保留現有 nginx.conf（見上），所以這裡要檢查關鍵 include 有沒有
# 被手動刪掉：刪掉 stream.conf 的 include 時 nginx -t 仍會通過，
# 但 Port 轉發會全部失效；只警告，不擅自改管理員編輯過的主設定檔。
if ! grep -Eq '^[^#]*include[[:space:]]+/etc/nginx/skylab/status\.conf;' "$NGINX_CONF"; then
    warn "nginx.conf 沒有 include /etc/nginx/skylab/status.conf，nginx exporter 會讀不到 stub_status；"
    warn "請在 http { } 區塊裡補上這一行後執行 nginx -t && systemctl reload nginx"
fi
if ! grep -Eq '^[^#]*include[[:space:]]+/etc/nginx/skylab/http\.conf;' "$NGINX_CONF"; then
    warn "nginx.conf 沒有 include /etc/nginx/skylab/http.conf，網域反向代理規則不會生效；"
    warn "請在 http { } 區塊裡補上這一行後執行 nginx -t && systemctl reload nginx"
fi
if ! grep -Eq '^[^#]*include[[:space:]]+/etc/nginx/skylab/stream\.conf;' "$NGINX_CONF"; then
    warn "nginx.conf 沒有 include /etc/nginx/skylab/stream.conf，Port 轉發規則不會生效；"
    warn "請在 stream { } 區塊裡補上這一行後執行 nginx -t && systemctl reload nginx"
fi
# END nginx.conf include checks

# 自簽備援憑證：給 443 的 default_server，以及管理員還沒設定 HTTPS 憑證時先頂著用
if [[ ! -s "${NGINX_MANAGED_DIR}/fallback.crt" || ! -s "${NGINX_MANAGED_DIR}/fallback.key" ]]; then
    openssl req -x509 -nodes -newkey rsa:2048 -days 3650 \
        -subj "/CN=skylab-gateway" \
        -keyout "${NGINX_MANAGED_DIR}/fallback.key" \
        -out "${NGINX_MANAGED_DIR}/fallback.crt" >/dev/null 2>&1
    chmod 600 "${NGINX_MANAGED_DIR}/fallback.key"
fi

# 管理員自備 HTTPS 憑證的建議存放位置（私鑰只給 root 讀）；路徑在 SkyLab 裡填，
# 換新憑證後 reload nginx 即可
install -d -m 750 /etc/ssl/skylab

# BEGIN nginx file descriptor limit
# worker_rlimit_nofile 只對 worker 生效，master 開 listen socket 靠
# nginx.service 的 LimitNOFILE；systemd 預設 soft limit 1024 時
# worker_connections 4096 達不到。每次都寫（重跑時 nginx.conf 會保留）。
install -d -m 755 /etc/systemd/system/nginx.service.d
cat > /etc/systemd/system/nginx.service.d/skylab.conf <<EOF
[Service]
LimitNOFILE=65536
EOF
systemctl daemon-reload
# END nginx file descriptor limit

nginx -t
systemctl enable nginx
systemctl restart nginx
info "nginx 安裝完成（stream + http）"

# =============================================================================
# 2. 監控 exporter（Prometheus：主機資源、網卡流量含 wg0、nginx 連線數）
# =============================================================================
section "安裝監控 exporter"

# 裝不起來只警告：監控是加值功能，不該讓 Gateway 的轉發／反向代理跟著裝不完
EXPORTERS_READY=false
if apt-get install -y -qq --no-install-recommends \
    prometheus-node-exporter prometheus-nginx-exporter; then
    # Debian 的 unit 從 /etc/default 讀 ARGS；新舊版 exporter 都接受 --nginx.scrape-uri
    cat > /etc/default/prometheus-nginx-exporter << NGINX_EXPORTER_EOF
# SkyLab：讀本機 nginx 的 stub_status（見 /etc/nginx/skylab/status.conf）
ARGS="--nginx.scrape-uri=http://127.0.0.1:${NGINX_STATUS_PORT}/stub_status"
NGINX_EXPORTER_EOF
    systemctl enable prometheus-node-exporter prometheus-nginx-exporter >/dev/null 2>&1 || true
    # restart 失敗（例如 port 被占用）也只走下面的警告，不中斷安裝
    if systemctl restart prometheus-node-exporter prometheus-nginx-exporter \
        && systemctl is-active --quiet prometheus-node-exporter \
        && systemctl is-active --quiet prometheus-nginx-exporter; then
        EXPORTERS_READY=true
        info "exporter 已啟動（node :${NODE_EXPORTER_PORT}、nginx :${NGINX_EXPORTER_PORT}）"
    else
        warn "exporter 啟動失敗，請看 journalctl -u prometheus-node-exporter -u prometheus-nginx-exporter"
    fi
else
    warn "安裝 prometheus-node-exporter／prometheus-nginx-exporter 失敗，Grafana 將看不到 Gateway 主機指標"
fi

# =============================================================================
# 3. WireGuard + nftables ACL / SNAT
# =============================================================================
section "安裝 WireGuard 資料平面"

# Serialize policy migration with both old and upgraded backend processes.
exec 8>/run/lock/campus-cloud-wg.lock
flock -w 60 8
exec 9>/run/lock/skylab-wg.lock
flock -w 60 9

install -d -m 700 "$WG_DIR"
install -d -m 755 "$NFT_DIR" "$WG_OVERRIDE_DIR"

# 重跑安裝器時沿用原有伺服器私鑰，避免所有 Desktop peer 失效。
if [[ ! -s "${WG_DIR}/server_private.key" ]]; then
    umask 077
    wg genkey >"${WG_DIR}/server_private.key"
fi
wg pubkey <"${WG_DIR}/server_private.key" >"${WG_DIR}/server_public.key"
private_key="$(<"${WG_DIR}/server_private.key")"

umask 077
cat >"$WG_CONFIG" <<EOF
${MANAGED_WG_MARKER}
[Interface]
Address = ${WG_ADDRESS}
ListenPort = ${WG_LISTEN_PORT}
PrivateKey = ${private_key}
SaveConfig = false
EOF
chmod 600 "$WG_CONFIG" "${WG_DIR}/server_private.key" "${WG_DIR}/server_public.key"
unset private_key

cat >"$NFT_CONFIG" <<EOF
destroy table inet skylab_wg

table inet skylab_wg {
    set allowed_tcp {
        type ipv4_addr . ipv4_addr . inet_service
        flags timeout
        timeout ${WG_ACL_TIMEOUT}
        gc-interval 5m
        comment "Authorized WireGuard client, VM and TCP port tuples"
    }

    chain forward_guard {
        type filter hook forward priority -10; policy accept;
        iifname "${WG_INTERFACE}" ip saddr ${WG_CLIENT_SUBNET} ip daddr ${WG_VM_SUBNET} ip saddr . ip daddr . tcp dport @allowed_tcp counter accept
        iifname "${WG_INTERFACE}" counter drop
    }

    chain postrouting {
        type nat hook postrouting priority srcnat; policy accept;
        ip saddr ${WG_CLIENT_SUBNET} ip daddr ${WG_VM_SUBNET} oifname "${WG_VM_INTERFACE}" counter snat ip to ${WG_SNAT_ADDRESS}
    }
}
EOF
chmod 600 "$NFT_CONFIG"
nft --check --file "$NFT_CONFIG"

cat >"$FIREWALL_UNIT" <<EOF
[Unit]
Description=SkyLab WireGuard nftables policy
After=network-online.target ufw.service
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft --file ${NFT_CONFIG}
ExecReload=/usr/sbin/nft --file ${NFT_CONFIG}
ExecStop=-/usr/sbin/nft destroy table inet skylab_wg

[Install]
WantedBy=multi-user.target
EOF

cat >"$WG_OVERRIDE" <<EOF
[Unit]
Requires=skylab-wg-firewall.service
After=skylab-wg-firewall.service
BindsTo=skylab-wg-firewall.service
EOF

cat >/etc/sysctl.d/90-skylab-wireguard.conf <<EOF
# SkyLab WireGuard gateway forwarding
net.ipv4.ip_forward = 1
EOF
sysctl -w net.ipv4.ip_forward=1 >/dev/null

# Port 轉發配號池：預設臨時 port 範圍（32768 起）與配號池重疊，Gateway
# 自己的對外連線可能先佔住某個 port，nginx 綁不到卻 reload 靜默成功。
# 把配號池寫進 ip_local_reserved_ports，臨時連線就不再用這段 port
forward_start="${FORWARD_PORT_RANGE%%:*}"
forward_end="${FORWARD_PORT_RANGE##*:}"
if [[ "$forward_start" =~ ^[0-9]+$ ]] && [[ "$forward_end" =~ ^[0-9]+$ ]] \
    && (( forward_start <= forward_end )); then
    reserved_ports="${forward_start}-${forward_end}"
    # 配號池外仍在用的 port 也要保留，否則臨時連線先佔住時 nginx 綁不到
    extra_seen_ports=""
    for entry in ${FORWARD_PORT_EXTRAS//,/ }; do
        if [[ "$entry" =~ ^([0-9]+)/(tcp|udp)$ ]]; then
            extra_port="${BASH_REMATCH[1]}"
            if (( extra_port < 1 || extra_port > 65535 )); then
                continue
            fi
            if (( extra_port >= forward_start && extra_port <= forward_end )); then
                continue
            fi
            case " ${extra_seen_ports} " in
                *" ${extra_port} "*) continue ;;
            esac
            extra_seen_ports+=" ${extra_port}"
            reserved_ports+=",${extra_port}"
        fi
    done
    cat >/etc/sysctl.d/91-skylab-forward-ports.conf <<EOF
# SkyLab Port 轉發配號池：保留給 nginx stream，不給臨時連線用
net.ipv4.ip_local_reserved_ports = ${reserved_ports}
EOF
    sysctl -w "net.ipv4.ip_local_reserved_ports=${reserved_ports}" >/dev/null
fi

# 既有 UFW 規則保持不動；全新主機才建立最小安全基線。
# ufw status 先存進變數再比對：pipefail 下 `ufw status | grep -q` 在 grep 提早結束、
# ufw 收到 SIGPIPE 時會被當成沒比對到。
ufw_was_active=false
ufw_status="$(ufw status)" || error "無法讀取 UFW 狀態（ufw status 失敗）"
if grep -Fq "Status: active" <<<"$ufw_status"; then
    ufw_was_active=true
else
    warn "UFW 尚未啟用，將先允許 SSH、HTTP、HTTPS 與 WireGuard 再啟用"
    ufw default deny incoming
    ufw default allow outgoing
    ssh_ports="$(sshd -T 2>/dev/null | awk '$1 == "port" {print $2}' | sort -u || true)"
    [[ -n "$ssh_ports" ]] || ssh_ports="22"
    while read -r ssh_port; do
        [[ -n "$ssh_port" ]] && ufw allow "${ssh_port}/tcp" comment "SSH"
    done <<<"$ssh_ports"
    ufw allow 80/tcp comment "HTTP"
    ufw allow 443/tcp comment "HTTPS"
fi

# BEGIN managed WireGuard UFW reconciliation
# Numbered status includes stored rules only while UFW is active. SSH/HTTP
# bootstrap allowances above must be installed before enabling it.
if [[ "$ufw_was_active" == false ]]; then
    ufw --force enable
fi
# Remove only exact SkyLab/legacy comments, descending to keep rule numbers
# stable. IPv4 and IPv6 ingress entries are distinct, not duplicates.
managed_ufw_status="$(ufw status numbered)"
managed_ufw_numbers="$(printf '%s\n' "$managed_ufw_status" | awk '
    /^[[:space:]]*\[[[:space:]]*[0-9]+\]/ {
        comment = $0
        sub(/^.*# /, "", comment)
        sub(/[[:space:]]+$/, "", comment)
        if (comment == "Campus Cloud WireGuard" || comment == "SkyLab WireGuard" ||
            comment == "Campus Cloud WireGuard routed traffic after nft ACL" ||
            comment == "SkyLab WireGuard routed traffic after nft ACL") {
            line = $0
            sub(/^[[:space:]]*\[[[:space:]]*/, "", line)
            sub(/\].*$/, "", line)
            print line
        }
    }
' | sort -rn)"
while IFS= read -r rule_number; do
    [[ -n "$rule_number" ]] || continue
    ufw --force delete "$rule_number"
done <<<"$managed_ufw_numbers"
ufw allow in on "$WG_INGRESS_INTERFACE" to any port "$WG_LISTEN_PORT" \
    proto udp comment "SkyLab WireGuard"
ufw route allow in on "$WG_INTERFACE" out on "$WG_VM_INTERFACE" \
    from "$WG_CLIENT_SUBNET" to "$WG_VM_SUBNET" \
    comment "$WG_UFW_FORWARD_COMMENT"
# END managed WireGuard UFW reconciliation
# Port 轉發配號池：nginx stream 在這段 port 監聽，外面連不進來轉發就沒用。
# 先移除舊的「SkyLab port forwarding」規則再放行新範圍，否則重裝時舊範圍
# 的規則會一直留著（UFW 啟用時才列得出編號，未啟用時直接放行即可）
ufw_status="$(ufw status)" || error "無法讀取 UFW 狀態（ufw status 失敗）"
if grep -Fq "Status: active" <<<"$ufw_status"; then
    managed_ufw_numbers="$(ufw status numbered | awk '
        /^[[:space:]]*\[[[:space:]]*[0-9]+\]/ && /# SkyLab port forwarding[[:space:]]*$/ {
            line = $0
            sub(/^[[:space:]]*\[[[:space:]]*/, "", line)
            sub(/\].*$/, "", line)
            print line
        }
    ' | sort -rn)"
    while IFS= read -r rule_number; do
        [[ -n "$rule_number" ]] || continue
        ufw --force delete "$rule_number"
    done <<<"$managed_ufw_numbers"
fi
for proto in tcp udp; do
    ufw allow "${FORWARD_PORT_RANGE}/${proto}" comment "SkyLab port forwarding"
done
# 配號池外仍在用的單一 port 也要放行，否則重裝後既有轉發會斷線；
# 格式不正確、落在新範圍內或重複的項目不重複放行
extra_start="${FORWARD_PORT_RANGE%%:*}"
extra_end="${FORWARD_PORT_RANGE##*:}"
extra_seen=""
for entry in ${FORWARD_PORT_EXTRAS//,/ }; do
    if [[ "$entry" =~ ^([0-9]+)/(tcp|udp)$ ]]; then
        extra_port="${BASH_REMATCH[1]}"
        extra_proto="${BASH_REMATCH[2]}"
        if (( extra_port < 1 || extra_port > 65535 )); then
            continue
        fi
        if [[ "$extra_start" =~ ^[0-9]+$ ]] && [[ "$extra_end" =~ ^[0-9]+$ ]] \
            && (( extra_port >= extra_start && extra_port <= extra_end )); then
            continue
        fi
        case " ${extra_seen} " in
            *" ${extra_port}/${extra_proto} "*) continue ;;
        esac
        extra_seen+=" ${extra_port}/${extra_proto}"
        ufw allow "${extra_port}/${extra_proto}" comment "SkyLab port forwarding"
    fi
done
# BEGIN managed monitoring UFW reconciliation
# 監控放行來源是可改的安裝參數：先移除舊的「SkyLab monitoring」規則再
# 放行新來源，否則重裝時縮小來源舊規則仍會放行 exporter（UFW 啟用時
# 才列得出編號，未啟用時直接放行即可）
ufw_status="$(ufw status)" || error "無法讀取 UFW 狀態（ufw status 失敗）"
if grep -Fq "Status: active" <<<"$ufw_status"; then
    managed_ufw_numbers="$(ufw status numbered | awk '
        /^[[:space:]]*\[[[:space:]]*[0-9]+\]/ && /# SkyLab monitoring[[:space:]]*$/ {
            line = $0
            sub(/^[[:space:]]*\[[[:space:]]*/, "", line)
            sub(/\].*$/, "", line)
            print line
        }
    ' | sort -rn)"
    while IFS= read -r rule_number; do
        [[ -n "$rule_number" ]] || continue
        ufw --force delete "$rule_number"
    done <<<"$managed_ufw_numbers"
fi
# END managed monitoring UFW reconciliation
# 監控 exporter：只開給 Prometheus 所在主機（重複的規則 ufw 會自己略過）
for source in ${MONITORING_ALLOW_FROM//,/ }; do
    for port in "$NODE_EXPORTER_PORT" "$NGINX_EXPORTER_PORT"; do
        ufw allow from "$source" to any port "$port" proto tcp comment "SkyLab monitoring"
    done
done
# Remove the legacy dependency before stopping its service, otherwise BindsTo
# would tear down wg0. The verified backup above retains the old files.
rm -f "${WG_OVERRIDE_DIR}/campus-cloud.conf"
systemctl daemon-reload
# --man=no：精簡映像（雲端映像、容器）沒裝 man，預設會因 Documentation=man: 查不到而失敗
systemd-analyze verify --man=no skylab-wg-firewall.service "wg-quick@${WG_INTERFACE}.service"
systemctl enable skylab-wg-firewall.service
# An active oneshot service keeps its existing kernel rules with enable --now.
# Reload the regenerated subnet/SNAT policy without stopping the bound wg0 unit.
# Backend reconciliation or a client reconnect restores the dynamic peer ACLs.
if systemctl is-active --quiet skylab-wg-firewall.service; then
    systemctl reload skylab-wg-firewall.service
else
    systemctl start skylab-wg-firewall.service
fi
systemctl enable --now "wg-quick@${WG_INTERFACE}.service"

# BEGIN apply WireGuard listen port and address to a running wg-quick
# systemctl enable --now 對已在執行的 unit 沒有作用：wg0.conf 改了
# ListenPort 或 Address 後，執行中的介面仍用舊值，UFW 卻已改放行
# 新 port，所以安裝完要主動套用。只改 port 用 wg set 即時生效；
# 位址不同只能 restart wg-quick（restart 會讓後端的 state token 改變
# 而重播 peer）。
if systemctl is-active --quiet "wg-quick@${WG_INTERFACE}.service"; then
    current_listen_port="$(wg show "$WG_INTERFACE" listen-port 2>/dev/null || true)"
    current_address="$(ip -4 -o addr show dev "$WG_INTERFACE" 2>/dev/null | awk '{print $4}' | head -n 1)"
    if [[ -n "$current_address" && "$current_address" != "$WG_ADDRESS" ]]; then
        systemctl restart "wg-quick@${WG_INTERFACE}.service"
    elif [[ "$current_listen_port" != "$WG_LISTEN_PORT" ]]; then
        wg set "$WG_INTERFACE" listen-port "$WG_LISTEN_PORT"
    fi
    applied_listen_port="$(wg show "$WG_INTERFACE" listen-port 2>/dev/null || true)"
    [[ "$applied_listen_port" == "$WG_LISTEN_PORT" ]] \
        || error "WireGuard 監聽 port 套用失敗：設定為 ${WG_LISTEN_PORT}，實際為 ${applied_listen_port:-未知}"
fi
# END apply WireGuard listen port and address to a running wg-quick

# Only retire the old policy once the new fail-closed policy is active.
# A leftover legacy forward_guard would still DROP traffic accepted by SkyLab.
if [[ -f /etc/systemd/system/campus-cloud-wg-firewall.service ]]; then
    systemctl disable --now campus-cloud-wg-firewall.service
fi
nft destroy table inet campus_cloud_wg
rm -f /etc/systemd/system/campus-cloud-wg-firewall.service \
    /etc/nftables.d/campus-cloud-wg.nft \
    /etc/sysctl.d/90-campus-cloud-wireguard.conf
systemctl daemon-reload

systemctl is-active --quiet skylab-wg-firewall.service
systemctl is-active --quiet "wg-quick@${WG_INTERFACE}.service"
systemctl is-active --quiet ssh
flock -u 9
flock -u 8
info "WireGuard 安裝完成（${WG_INTERFACE} / UDP ${WG_LISTEN_PORT}）"

# =============================================================================
# 4. SkyLab SSH 公鑰（若有提供則自動寫入）
# =============================================================================
if [[ -n "$skylab_PUBKEY" ]]; then
    section "設定 SkyLab SSH 公鑰"
    mkdir -p /root/.ssh
    chmod 700 /root/.ssh
    # BEGIN authorized_keys append
    # 既有檔案最後一行沒有換行時先補一個，否則新公鑰會黏在前一把
    # 鑰匙的同一行後面、被 sshd 當成註解。$(...) 會吃掉結尾的換行，
    # 所以最後一個位元組是換行時結果為空、不是換行時結果非空。
    if [[ -s /root/.ssh/authorized_keys ]] \
        && [[ -n "$(tail -c 1 /root/.ssh/authorized_keys)" ]]; then
        printf '\n' >> /root/.ssh/authorized_keys
    fi
    # 整行比對，避免子字串比對誤判黏在別行後的公鑰已存在
    if ! grep -qxF "$skylab_PUBKEY" /root/.ssh/authorized_keys 2>/dev/null; then
        echo "$skylab_PUBKEY" >> /root/.ssh/authorized_keys
    fi
    # END authorized_keys append
    chmod 600 /root/.ssh/authorized_keys
    info "SkyLab 公鑰已加入 /root/.ssh/authorized_keys"
else
    warn "未提供公鑰，請手動將 SkyLab 公鑰加入 /root/.ssh/authorized_keys"
fi

# =============================================================================
# 完成
# =============================================================================
section "安裝完成"

cat <<SUMMARY_EOF

┌─────────────────────────────────────────────────────────────────┐
│              SkyLab Gateway 安裝完成                       │
├─────────────────────────────────────────────────────────────────┤
│  服務          狀態      設定檔                                  │
│  nginx         ✅ 運行   /etc/nginx/nginx.conf                  │
│    Port 轉發             /etc/nginx/skylab/stream.conf（自動）   │
│    反向代理              /etc/nginx/skylab/http.conf（自動）     │
│  HTTPS 憑證    自行準備  建議放 /etc/ssl/skylab/                 │
│  exporter      :${NODE_EXPORTER_PORT} node、:${NGINX_EXPORTER_PORT} nginx（Prometheus）       │
│  WireGuard     ✅ 運行   /etc/wireguard/${WG_INTERFACE}.conf                │
│  WG ACL/SNAT   ✅ 運行   /etc/nftables.d/skylab-wg.nft   │
├─────────────────────────────────────────────────────────────────┤
│  後續步驟：                                                      │
│  1. 將 TCP 80/443、TCP+UDP ${FORWARD_PORT_RANGE} 與 UDP ${WG_LISTEN_PORT}      │
│     轉送到此 Gateway 的 ${WG_INGRESS_INTERFACE}                                  │
│  2. 在 Backend 設定 WIREGUARD_ENDPOINT_HOST                    │
│  3. 回到 SkyLab 管理介面填入此主機的 IP                         │
│  4. 點擊「測試連線」確認 SSH 連線正常                           │
│  5. 把 HTTPS 憑證放到 Gateway，在「HTTPS 憑證」分頁填路徑       │
├─────────────────────────────────────────────────────────────────┤
│  常用指令：                                                      │
│  systemctl status nginx wg-quick@${WG_INTERFACE}                            │
│  nginx -t && systemctl reload nginx                              │
│  openssl x509 -noout -enddate -in /etc/ssl/skylab/fullchain.pem  │
│  systemctl status skylab-wg-firewall                       │
│  wg show ${WG_INTERFACE}                                                     │
└─────────────────────────────────────────────────────────────────┘

SUMMARY_EOF

echo "  備份：${backup}"
echo "  WireGuard：${WG_INTERFACE} (${WG_ADDRESS})"
echo "  監聽：${WG_INGRESS_INTERFACE}/udp/${WG_LISTEN_PORT}"
echo "  Public key：$(<"${WG_DIR}/server_public.key")"
if [[ "$EXPORTERS_READY" != true ]]; then
    warn "監控 exporter 沒有正常啟動，Grafana 的 Gateway 儀表板會沒有資料（見上方訊息）"
elif [[ -z "$MONITORING_ALLOW_FROM" ]]; then
    warn "未設定 MONITORING_ALLOW_FROM：UFW 沒有放行 exporter，Prometheus 抓不到這台 Gateway。"
    warn "  以 Prometheus 主機 IP 重跑：sudo MONITORING_ALLOW_FROM=<IP> bash install.sh"
else
    echo "  監控：已對 ${MONITORING_ALLOW_FROM} 開放 exporter（tcp/${NODE_EXPORTER_PORT}、tcp/${NGINX_EXPORTER_PORT}）"
fi
echo ""
