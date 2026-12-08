# Desktop WireGuard 架構與部署

SkyLab Connect 使用 WireGuard 建立桌面端到 Gateway VM 的加密 L3 網路。桌面端取得授權後，直接連到 VM 的實際位址與服務埠。

桌面端在獨立的 repo 開發，發佈在 [SkyLab-tw/SkyLab-Connect](https://github.com/SkyLab-tw/SkyLab-Connect)；本 repo 只有它呼叫的後端 API（`/api/v1/desktop-client/...`）與下面說明的閘道端。

## 連線流程

1. Desktop Client 在本機產生 X25519 金鑰；私鑰只以 Electron `safeStorage` 加密保存。
2. Client 以登入 token 呼叫 `POST /api/v1/desktop-client/wireguard/connect`，只送出裝置 ID 與公鑰。
3. Backend 從既有 `resources/my` 授權邏輯取得使用者目前可控制、正在執行的 VM。
4. Backend 透過 Gateway 既有的 SSH 管理通道加入 WireGuard peer，並加入限時 nftables ACL。
5. Client 安裝短效 WireGuard tunnel，路由只包含 VM 子網，SSH/RDP 直接連線到 `VM_IP:22` 或 `VM_IP:3389`。
6. 使用者中斷或登出時，Client 移除本機 tunnel，Backend 同步移除 peer 與 ACL。

ACL tuple 為 `client_tunnel_ip . vm_ip . tcp_port`。LXC 僅開 SSH；QEMU VM 開 SSH 與 RDP。ACL 預設八小時到期，Gateway 即使無法收到中斷請求也會自動停止放行資料流。

## Gateway VM

安裝腳本的預設值（每一項都能用 `gateway/install.sh` 開頭的同名環境變數覆寫；從「閘道 VM」頁「安裝服務」分頁一鍵安裝時，會依偵測到的網卡與後端的 `WIREGUARD_*` 設定自動填入）：

- WireGuard 介面：`wg0`／`10.250.0.1/16`（`WG_INTERFACE`、`WG_ADDRESS`）
- UDP 監聽 port：`51821`（`WG_LISTEN_PORT`；`51820` 留給 NetBird），由 `eth0` 接收（`WG_INGRESS_INTERFACE`）
- VM 網路：`10.10.0.0/16`，由 `eth1` 送出（`WG_VM_SUBNET`、`WG_VM_INTERFACE`）
- SNAT 位址：`10.10.0.2`，必須事先設在 `eth1` 上（`WG_SNAT_ADDRESS`）
- nftables table：`inet skylab_wg`
- systemd units：`wg-quick@wg0`、`skylab-wg-firewall.service`

Gateway 必須是 Debian 13（trixie）；其他系統（含 Debian 12，它的 nftables 太舊、不支援 `nft destroy table`）安裝腳本會在動到任何設定前拒絕執行。在新 Gateway 上先確認介面、位址與 UDP port 沒有衝突，再從「安裝服務」分頁執行安裝，或在 Gateway 上以 root 執行：

```bash
sudo ./gateway/install.sh
```

這是 Gateway 的唯一安裝入口，會安裝 nginx（Port 轉發與網域反向代理）、WireGuard、nftables ACL 與 SNAT，以及 Prometheus exporter；HTTPS 憑證由管理員自備。安裝腳本會先將網路、防火牆及服務設定備份到 `/root/skylab-backups/`，不會移除既有 NetBird，也不會清空整份 UFW ruleset。若 `/etc/wireguard/wg0.conf` 不是 SkyLab 管理的檔案，安裝腳本會拒絕覆寫。

Gateway 上游防火牆或 NAT 還必須將對外的 UDP `51821` 轉送到 Gateway。若 Client 與 Gateway 位於同一個可路由網路，可直接使用 Gateway 的內部位址。

舊版安裝的 Gateway 仍使用 `campus_cloud_wg` 規則表。請先部署新版 Backend（它仍能操作舊規則），再從「安裝服務」分頁重新安裝。安裝腳本會保留 WireGuard 金鑰、建立 `skylab_wg` 與 `skylab-wg-firewall.service`、移除舊的 unit 與規則表，並更新 UFW 中舊名及新名的受管規則；不要手動改服務或規則表名稱。重新安裝會重建動態 ACL，需等 Backend 重播授權或讓 APP 重新連線。UFW 裡的 IPv4 與 `(v6)` 列，以及不同 VM IP 的 SSH ACL，是不同的規則，不是重複。

## Backend 設定

```dotenv
WIREGUARD_ENDPOINT_HOST=vpn.example.edu      # Client 連得到的 DNS 名稱或公網 IP
WIREGUARD_ENDPOINT_PORT=51821
WIREGUARD_INTERFACE=wg0
WIREGUARD_CLIENT_SUBNET=10.250.0.0/16
WIREGUARD_VM_SUBNET=10.10.0.0/16
WIREGUARD_KEEPALIVE_SECONDS=25
WIREGUARD_SESSION_TTL_SECONDS=28800
```

除了 `WIREGUARD_ENDPOINT_HOST`，以上都是預設值；reconciler 相關設定（`WIREGUARD_RECONCILE_*`、`WIREGUARD_REVOKED_RETENTION_DAYS`、`WIREGUARD_ALLOW_INACTIVE_PEER_TRANSFER`）列在[環境變數對照表](/zh-TW/operations/environment)。

`WIREGUARD_VM_SUBNET` 只是 IP 管理設定好之前的備援值。設定之後，桌面端路由、連線目標、Gateway ACL 與 SNAT 安裝一律以 IP 管理的平台子網為準。

正式環境的 `WIREGUARD_ENDPOINT_HOST` 應填 Client 可以到達的 DNS 名稱或公網 IP。留空時，Client 拿到的是「閘道 VM」連線設定裡的 Gateway 位址，也就是管理用的 SSH 位址，外部通常連不到。

## Desktop Client

- **Windows（`x64`）**：使用官方 WireGuard for Windows 的 tunnel service。正式 Setup EXE 內含經 SHA-256 與 Authenticode 驗證的官方 MSI，安裝 SkyLab Connect 時會一併安裝；portable EXE 若偵測到系統尚未安裝 WireGuard，會在第一次連線時要求 UAC 並安裝同一份 MSI。因此學生不需要事先另外下載 WireGuard。
- **macOS（Universal：`Intel x64` + `Apple Silicon arm64`）**：內嵌 Universal 架構的 `wireguard-go`、`wg` 與受保護的 `skylab-wg-helper`。首次連線時會透過 macOS 系統認證（Touch ID 或管理員密碼）將 helper 安裝至 `/Library/Application Support/SkyLabConnect/wireguard/`（`root:wheel` 權限保護）並設定免密規則，後續日常連線、中斷與關閉 App 自動清理皆不需重複輸入密碼。

WireGuard 是共用的系統網路元件，移除 SkyLab Connect 時不會連帶移除 Windows WireGuard，以免中斷其他應用程式的 tunnel。第三方授權聲明會一起放在 App resources 的 `wireguard/THIRD_PARTY_NOTICES.txt`。

Client 不會把私鑰傳給 Backend（macOS 以 Keychain、Windows 以 DPAPI 透過 Electron `safeStorage` 加密存放），產生 tunnel 設定後也會立即刪除暫存明文設定檔。

## 手動設定檔（不安裝 App）

不想安裝 SkyLab Connect 的使用者，可以在「我的資源」頁按「WireGuard 設定檔」，取得一份能匯入官方 WireGuard 的設定檔（`skylab-manual.conf`）。它走同一套控制面：同一張 peer 表、同一組 Gateway peer 與限時 ACL、同一個 reconciler；差別只在由使用者回網頁啟用，沒有 App 在背景續期。操作方式見使用手冊的[我的資源](/zh-TW/manual/my-resources)。

| 動作 | API | 結果 |
| --- | --- | --- |
| 查看狀態 | `GET /api/v1/wireguard/manual-config` | 有沒有設定檔、是否啟用中、到期時間、現在連得到的機器 |
| 產生或重新產生 | `PUT /api/v1/wireguard/manual-config` | 只送公鑰；登記 peer 並開始一段租約，回傳寫設定檔需要的 Gateway 公鑰、端點、通道位址與路由 |
| 啟用或延長 | `POST /api/v1/wireguard/manual-config/activate` | 用登記過的公鑰重新開一段租約；`config_outdated` 表示下載的檔案是不是用舊的連線設定寫的 |
| 中斷 | `POST /api/v1/wireguard/manual-config/deactivate` | 立刻移除 Gateway peer 與 ACL，保留登記 |
| 移除 | `DELETE /api/v1/wireguard/manual-config` | 先移除 Gateway peer 與 ACL，成功後才把登記作廢 |

幾個設計上的決定：

- **一人一份。** 手動設定檔在 `wireguard_peers` 佔用固定的 `device_id = "manual"`，`(user_id, device_id)` 的唯一約束保證每個帳號只有一筆，不需要另外的資料表或欄位。App 自己送來的 `device_id` 至少 8 個字元，撞不到這個值。App 的每台裝置仍各有自己的金鑰與通道位址，可以多台同時連線，不受手動設定檔影響。同一份設定檔在兩台電腦同時啟動時，兩邊用的是同一把金鑰，Gateway 只會把封包送給最後一次握手的那一台。
- **租約長度不變，回網頁啟用。** 租約同樣是 `WIREGUARD_SESSION_TTL_SECONDS`（預設八小時）。到期後 reconciler 移除 Gateway peer 與 ACL；使用者回網頁按「啟用連線」，就以原來的金鑰與通道位址重新開通，設定檔不必重新下載。App 用的 `refresh` 會拒絕已過期的租約，所以手動設定檔另有 `activate`。
- **通道位址長期保留。** 已撤銷的 peer 平常在 `WIREGUARD_REVOKED_RETENTION_DAYS` 天後清除並釋出通道位址；手動設定檔那一筆不會被清，因為位址已經寫在使用者下載的檔案裡。只有重新產生（換公鑰、位址不變）或移除會動到它。
- **移除是把那一筆作廢，不是刪掉。** Gateway 的 ACL 以通道位址為鍵；資料庫不知道的 ACL（啟用與移除同時發生，或租約到期當下 Gateway 連不上）會被下一個拿到同一位址的人繼承。所以 Gateway peer 移除之後，那一筆改成停用、已撤銷，`device_id` 換成 `manual/removed/` 加一串隨機字元。這樣「一人一份」那一格空出來，使用者可以馬上產生新的設定檔（新的位址）；舊的那一筆則跟撤銷的 App 裝置一樣，過了 `WIREGUARD_REVOKED_RETENTION_DAYS` 天由 reconciler 再從 Gateway 移除一次 peer，才刪掉並釋出位址。在那之前，誰都不能再登記它的公鑰。
- **公鑰成功開過租約才算有設定檔。** 瀏覽器只有在產生成功時才留下私鑰，所以第一次開租約就在 Gateway 失敗的公鑰不算數：狀態回「沒有設定檔」，使用者再產生一次即可（同一筆、同一個位址、新的金鑰）。租約會把新公鑰和 `last_connected_at` 一起寫入，從這一欄就認得出登記了卻從沒開過租約的公鑰。重新產生失敗時，原本的公鑰仍然登記著，按「啟用連線」後舊檔案照樣能用。
- **偵測過期的檔案。** 發檔時 `wireguard_peers.config_fingerprint` 記下檔案內容的 SHA-256：通道位址、Gateway 公鑰、端點、`AllowedIPs` 與 `PersistentKeepalive`。每次啟用都用當下的設定再算一次，不一樣時（管理員改了端點或 VM 子網，或 Gateway 重建換了金鑰）回應帶 `config_outdated: true`，對話框請使用者重新產生設定檔；啟用本身照樣成功。Gateway 公鑰要在啟用時從 Gateway 讀，所以查看狀態看不出來。記錄指紋之前發出的檔案不會被標成過期。
- **不在帳號之間轉移。** `WIREGUARD_ALLOW_INACTIVE_PEER_TRANSFER` 是給同一台電腦的 App 換帳號登入用的。手動設定檔大家共用同一個 `device_id`，所以一律不適用：屬於別的帳號的手動設定檔或已移除設定檔的公鑰，都以衝突拒絕。
- **私鑰不離開瀏覽器。** 金鑰由瀏覽器的 WebCrypto（X25519）產生，Backend 只收到公鑰；設定檔在瀏覽器裡組好後直接存檔，所以只有產生的當下能下載。瀏覽器不支援 X25519，或網站不是用 https 開啟（此時沒有 `crypto.subtle`）時，使用者改貼自己的公鑰，頁面只列出不含 `PrivateKey` 的設定內容。

設定檔的 `AllowedIPs` 只有 VM 子網，實際放行的範圍仍由 Gateway 的 ACL 決定：使用者目前可控制、正在執行的機器的 `22`，以及 QEMU VM 的 `3389`。機器開機或關機後，reconciler 會在下一輪（預設 60 秒）更新 ACL。

## 驗證

Gateway 健康檢查：

```bash
systemctl is-active wg-quick@wg0 skylab-wg-firewall.service
wg show wg0
nft list set inet skylab_wg allowed_tcp
```

連線後應看到一個 peer，以及只屬於該使用者 VM 的限時 ACL。中斷後 peer 與對應 ACL 應立即消失。從 Client 測試時，應直接連 VM IP。
