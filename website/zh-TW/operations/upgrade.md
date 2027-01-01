# 升級與 migration

如何把運行中的 SkyLab 升到新的 commit。整個 stack 就是一份 `docker-compose.yml`，升級就是拉新程式碼、重建映像，然後讓 `prestart` 套用資料庫 migration。

## 升級之前

1. **先備份。** 匯出資料庫、打包使用者上傳的檔案並複製 `.env`，見[備份與還原](/zh-TW/operations/backup)。沒有備份就無法安全地回退 migration。
2. **讀更新紀錄。** [更新紀錄](/zh-TW/changelog)列出你的 commit 之後的變更。提到 `.env`、閘道、LDAP 或 `SECRET_KEY` 的項目通常需要你動手。
3. **確認磁碟空間。** `docker compose build` 會保留舊的映像層直到你清理。
4. **挑離峰時間。** 後端與 worker 會重新啟動，主控台與執行中的任務會中斷，Proxmox 上的機器照常運行。
5. **留意 `db` 映像。** 升級若改了 `db` 服務的 PostgreSQL 大版本（目前是 `postgres:18`），既有的資料 volume 不能直接沿用：升級前先匯出，再還原到新版本。
6. **確認上傳的檔案已經放在 volume 上。** 執行 `docker compose exec backend grep -cE ' /app(/backend)?/data ' /proc/mounts`。印出 `0` 而不是 `2`，代表目前的容器把所有上傳的檔案都留在自己裡面，標準升級流程會把它們刪掉：改照[保留上傳的檔案](#保留上傳的檔案)做。

## 標準升級流程

```bash
cd /opt/skylab/app                       # 你的 checkout
git fetch origin
git log --oneline HEAD..origin/main      # 看看會拿到什麼
git pull --ff-only origin main

# 這一步會換掉容器：上面第 6 點的檢查印出 2 才能繼續
docker compose up -d --build --scale litellm=0   # 有 AI stack 時改跑：bash scripts/prepare-ai-stack.sh --start
docker compose logs -f prestart          # 等資料庫就緒、跑 "alembic upgrade head" 後結束
docker compose up -d --force-recreate --no-deps nginx   # 載入新的 nginx 範本
```

最後一行不能省：掛載進容器的檔案只有內容改變時，Compose 不會換掉容器，nginx 會一直用上次啟動時讀到的規則。有啟用監控 profile 的話，它的設定檔也要這樣重新載入：

```bash
docker compose --profile monitoring up -d --force-recreate --no-deps prometheus alloy loki
```

`prestart` 會套用舊版本到 `head` 之間的每一支 migration，起始管理員不存在時順便建立，然後結束。後端只在 `prestart` 成功結束後才啟動。就緒端點再次回 `200` 就表示升級完成：

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:8082/api/v1/utils/health-check/ready
```

測試環境改由 GitHub Actions 的「Deploy to PVE Test」workflow 升級，它在 self-hosted runner 上做同樣的事，見[部署指南](/zh-TW/guides/deployment#_8-持續部署-測試環境)。

## 保留上傳的檔案

使用者上傳的檔案存在磁碟上，資料庫只有檔名與大小。`backend`、`worker`、`prestart` 掛同樣的兩個 volume 來放這些檔案：

| Volume | 容器內的路徑 | 內容 |
| --- | --- | --- |
| `app-upload-data` | `/app/data` | 範本附件、頭像、AI 導師檢查的評分表與附件 |
| `app-course-file-data` | `/app/backend/data` | 班級的週次教材、教學環境的文件 |

2026 年 12 月之前的版本沒有替這兩個路徑掛 volume，檔案放在 `backend` 容器的可寫層，容器一換掉就沒了：`docker compose up -d --build`、改了 `.env` 之後的 `docker compose up -d`、`docker compose down` 都會。加上 volume 的這次升級一樣會換掉容器，所以要在啟動新版本**之前**把檔案搬好。每台伺服器只需要做一次。從 `git pull` 到最後一步之間，不要執行其他 `docker compose up` 或 `down`。

1. 拉新程式碼並建置映像，這時舊版本還在執行：

   ```bash
   cd /opt/skylab/app
   git pull --ff-only origin main
   docker compose build backend
   ```

2. 停掉會寫檔的服務，再把兩個目錄從舊容器複製出來。`stop` 會留著容器，`down` 則會把它刪掉。出現「Could not find the file」代表從來沒有人上傳過這類檔案，可以繼續：

   ```bash
   docker compose stop backend worker
   mkdir -p ~/skylab-uploads/data ~/skylab-uploads/backend/data
   docker compose cp backend:/app/data/. ~/skylab-uploads/data/
   docker compose cp backend:/app/backend/data/. ~/skylab-uploads/backend/data/
   find ~/skylab-uploads -type f | wc -l        # 複製出來的檔案數
   ```

3. 用一次性的容器把檔案放進新的 volume。它會建立 volume，而且不會動到舊容器；它以應用程式的使用者執行，所以檔案的擁有者是對的（用 `docker compose cp` 放回去的檔案會屬於 root，之後後端換不掉也刪不掉）：

   ```bash
   tar -C ~/skylab-uploads -cf - data backend/data \
     | docker compose run --rm -T --no-deps backend tar -xf - -C /app
   docker compose run --rm -T --no-deps backend \
     sh -c 'find /app/data /app/backend/data -type f | wc -l'        # 不可以比上面的數字少
   ```

4. 接著執行標準升級流程的啟動指令。這一步要放在最後：migration 可能會用到上傳的檔案，`prestart` 執行時檔案必須已經就位。

完成後在瀏覽器打開一份範本附件與一份週次教材，確認沒問題再刪除 `~/skylab-uploads`。之後的升級會保留 volume，不必再做這些步驟。伺服器上的 `docker compose down` 絕對不要加 `-v`：它會把上傳的檔案連同資料庫一起刪掉。

這次升級如果由「Deploy to PVE Test」workflow 執行，它會直接啟動新版本。執行 workflow 之前，先在 runner 的 checkout 裡做第 2 步；跑完之後，在同一個目錄用 `tar -C ~/skylab-uploads -cf - data backend/data | docker compose exec -T backend tar -xf - -C /app` 把檔案放回去。

## 新增的環境變數

拉完程式碼後比對範本與你的檔案：

```bash
diff <(grep -oE '^#? ?[A-Z_]+=' .env.example | tr -d '# ' | sort) \
     <(grep -oE '^[A-Z_]+=' .env | sort)
```

只出現在 `.env.example` 的變數就是新增的。大多數有預設值；[環境變數對照表](/zh-TW/operations/environment)標出哪些必填。有跑 AI stack 的話，`vllm-service/litellm/.env` 也要比對。

## 檢查 migration 狀態

```bash
docker compose exec backend alembic current      # 資料庫目前的 revision
docker compose exec backend alembic history | head
docker compose exec backend alembic heads        # 必須只印出一個 head
```

- 升級成功後 `current` 會等於 `heads`。
- `heads` 讀的是映像裡的 migration 腳本，不是資料庫。出現一個以上的 head 代表程式碼裡有沒合併的 migration 分支，`upgrade head` 會拒絕執行；先在程式碼裡合併 head。
- `current` 出現「Can't locate revision」時，代表資料庫被這份 checkout 沒有的程式碼升級過（共用開發資料庫常見）。不要硬改，先找出建立那支 revision 的程式碼。
- migration 失敗時交易會回滾，資料庫停在 `current` 顯示的 revision。修好原因後再跑一次上面的啟動指令，`prestart` 會從那裡繼續。

migration 直接連 PostgreSQL、不經 PgBouncer，因為它要在長交易裡執行 DDL。這部分不用設定，`prestart` 已經接好（`POSTGRES_SERVER=db`）。

## 回退

沒有自動降級。要撤回一個版本：

1. `docker compose down`（保留 volume：不要加 `-v`）。
2. 還原升級前的資料庫備份（見[備份與還原](/zh-TW/operations/backup#還原資料庫)）。
3. `git checkout <previous commit>`，再用標準升級流程的同一個指令重建並啟動。

上傳的檔案會留在 volume 裡。要退回的 commit 如果比[這兩個 volume](#保留上傳的檔案)還舊，它的 `docker-compose.yml` 不會掛載它們，檔案看起來就像不見了：在第 1 步之前先打包（[備份上傳的檔案](/zh-TW/operations/backup#備份上傳的檔案)），第 3 步之後用 `docker compose exec -T backend tar xzf - -C /app < <打包檔>` 解開到執行中的容器。這時檔案又回到容器裡面，下次升級要再照[保留上傳的檔案](#保留上傳的檔案)做一次。

只回退程式碼而不還原資料庫，只有在新 migration 純粹是新增欄位時才安全，而更新紀錄不保證這一點。

## 需要動手的重大變更

這些變更可能需要維運者動手。跨過它們升級時，照表格裡的動作處理。

| 變更 | 動作 |
| --- | --- |
| LDAP 連線會驗證伺服器憑證與主機名稱 | 把校內 CA 掛進 `backend` 與 `worker` 並設 `LDAP_CA_CERT_FILE`，見[部署指南](/zh-TW/guides/deployment#_6-ldap-active-directory-over-tls)。 |
| SMTP 連線會驗證伺服器憑證與主機名稱 | 郵件伺服器用私有 CA 或自簽憑證時，把校內 CA 掛進 `backend` 與 `worker` 並設 `SMTP_CA_CERT_FILE`，見[部署指南](/zh-TW/guides/deployment#smtp-over-tls)。使用 465 埠的 `SMTP_SSL=true` 時也要把 `SMTP_TLS` 設成 `false`：兩者同時為 true 時 backend 拒絕啟動。 |
| Compose 不再把空的 `SMTP_HOST` 補成 MailCatcher | 靠舊預設收信的本機環境升級後不寄信。要繼續用 MailCatcher，在 `.env` 設 `SMTP_HOST=mailcatcher`、`SMTP_PORT=1025`、`SMTP_TLS=False`、`SMTP_SSL=False` 與 `EMAILS_FROM_EMAIL`；不是 `local` 時主機是 `mailcatcher` 視同未設定寄信。 |
| `SECRET_KEY` 同時加密儲存的憑證 | 絕不手改，用 `backend/scripts/rotate_secret_key.py` 輪替。 |
| 閘道從 HAProxy／Traefik／certbot 改為 nginx，憑證由管理員自備 | 在 Debian 13 的閘道重跑安裝程式（會停掉舊的 HAProxy／Traefik 服務），再到「閘道 VM」頁的「HTTPS 憑證」分頁填憑證路徑。certbot 已簽好的憑證可以沿用：填 `/etc/letsencrypt/live/<名稱>/fullchain.pem` 與 `privkey.pem`，之後要自己續期。 |
| Proxmox 設定從 `.env` 移到逐連線紀錄 | `PROXMOX_*` 變數已不讀，到「PVE 管理」頁設定連線。 |
| 內建 nginx 只信任 `SKYLAB_TRUSTED_PROXY` 送來的 `X-Real-IP`／`X-Forwarded-Proto` | SkyLab 經閘道對外時，把這個變數設成閘道的位址。 |
| 資料庫正規化到 3NF（2026 年 10 月） | 從未記錄在批次任務裡的班級機器升級後顯示為「未建機」，從班級工作頁重建。 |
| 範本改為平台範本，移除 PVE 端轉換 | 既有的 PVE 範本照常可用；新範本從「範本」頁建立，不再轉換母機。 |
| 上傳的檔案改放在 `app-upload-data` 與 `app-course-file-data` 兩個 volume（2026 年 12 月） | 啟動新版本**之前**先把檔案從舊的 `backend` 容器複製出來，否則會跟著舊容器一起被刪掉，見[保留上傳的檔案](#保留上傳的檔案)。 |
| 防火牆的出站放行規則不再能蓋過封鎖網段（2026 年 12 月） | 有設定「預設封鎖網段 / IP」時需要處理。到「IP 管理」頁按「編輯子網設定」，不改任何內容直接按「更新設定」，機器上既有的放行規則就會排到封鎖規則後面。管理員在升級前為封鎖網段寫的放行規則沒有標記，也會一起失效；之後請以管理員身分重新建立，平台會在註解開頭加上 `SkyLab:admin-allow`，規則才會生效。見[防火牆](/zh-TW/manual/firewall)。 |
| 請求內容的大小上限調低（2026 年 12 月） | 以前 API 每個請求最多收 256 MB，現在是 2 MiB，沒有登入的請求是 64 KiB，超過回 413。只有上傳檔案的端點可以更大，各有自己的上限，最大的是班級教材的 101 MiB。AI API（`/api/v1/ai-proxy`）的上限是 `AI_API_MAX_REQUEST_BODY_BYTES`，最多調到 16 MiB。請檢查會送出大型請求的腳本；SkyLab 前面如果有自己的反向代理限制請求大小，要確認它至少允許 101 MiB。全部上限都在 `backend/app/core/request_body_limit.py`。 |
| `/ws/vnc/{vmid}` 不再使用 `vnc_port`，而且只接受同一位使用者剛取得的 `vnc_ticket`（2026 年 12 月） | 只有自己寫用戶端連這個端點的人才需要注意，見 [VNC 主控台](/zh-TW/reference/websocket#vnc-主控台)。 |
| 教學環境的 LXC 容器一律是非特權容器（2026 年 12 月） | 既有環境不用處理：存著特權設定的，發布與建機時會改成非特權。會送出 `custom_unprivileged: false` 的腳本要改掉，API 會拒絕這個設定。 |
| 快速練習的機器不再計入個人配額（2026 年 12 月） | 不用處理。如果曾經為了快速練習調高配額，可以調回來。 |
| 連接埠轉發只接受 TCP 與 UDP（2026 年 12 月） | 請擁有者或管理員刪除使用其他協定（例如 sctp）的規則。以前的版本收得下這種規則，並在閘道上設成 TCP。現在不會再寫進閘道，刪除之前每次同步都會在後端日誌為每一條記一則 ERROR。 |
| 克隆機器的自訂登入密碼轉成雜湊（2027 年 1 月） | **無法還原**，升級前先備份資料庫。用 2026 年 10 月以前的版本從範本克隆的機器，自訂密碼還是以可解密的形式保存。升級後 SkyLab 不再顯示這些密碼，忘記就只能重設。機器裡的密碼不變，SkyLab 代發的密碼擁有者仍看得到。 |
| 封鎖網段套不上時，新機器不會建立（2027 年 1 月） | 不用處理。以前的版本照樣建好機器，只在日誌記錯誤。現在如果建機失敗並顯示「設定防火牆預設規則」的錯誤，到後端日誌看原因，並檢查 PVE 連線。 |
| AI 模型改名時，新舊名稱共用同一份容量（2027 年 1 月） | 只有在 `vllm-service/models.json` 用了 `legacy_aliases` 時才需要處理：執行一次 `bash scripts/prepare-ai-stack.sh --start` 重寫 LiteLLM 設定，在那之前新舊名稱仍各算各的。 |
| 機器只能用配發給它的 IP 送封包（2027 年 1 月） | 這項限制預設開啟。容器，以及透過 cloud-init 套用位址的 VM，會在下次從平台開機時，或你在「IP 管理」頁儲存子網設定時加上限制。升級前先找出第一張網卡上有用其他位址（例如虛擬 IP），或替別台機器轉送封包的機器：這些封包會被擋下，直到你在 PVE 把那些位址加進該機器的 `ipfilter-net0` IPSet。也請確認沒有 cloud-init 的範本都標示了「密碼無法由平台設定」，沒標示的範本建立的 VM 可能會斷網。不想開啟的話，在啟動新版之前到 `.env` 設定 `FIREWALL_IPFILTER_ENABLED=false`；見[限制來源 IP](/zh-TW/manual/firewall#限制來源-ip-管理員)。 |
| AI API 的請求內容上限預設改為 8 MiB（2027 年 1 月） | 以前預設是 1 MiB，多數圖片放不下。你的 `.env` 如果有從舊的 `.env.example` 複製來的 `AI_API_MAX_REQUEST_BODY_BYTES=1048576`，請改成 `8388608`，否則仍是舊的上限。 |
| 建立途中被中斷的機器，開著也會刪除（2027 年 1 月） | 新的機器不用處理。後端或 worker 如果在機器開機之後、登記之前停掉，平台會替已核准的申請單重新建立一台，並刪除原本那台。以前的版本留下的機器不會自動刪除：請到「資源管理」頁找出只在 PVE 上、平台沒有登記的機器，刪掉沒有人在用的。 |
| 刪掉上網線的機器會真的斷網（2027 年 1 月） | 以前的版本刪掉線之後，機器其實還連得到外網。升級後約 10 分鐘內，平台會擋下所有「上網線已刪掉、也沒有重新建立」的機器的對外連線。其中如果有應該要能上網的機器，替它重新建立「讓機器能上網」。 |

## 升級閘道與桌面端

- 閘道 VM 從「閘道 VM」頁的「安裝服務」分頁更新：「重新安裝」執行的是 backend 映像裡附的 `gateway/install.sh`，所以要先升級 SkyLab。重新安裝會清空自動產生的 nginx 設定檔，「同步規則到 Gateway」會把規則寫回（分頁看到安裝結束時也會自動做一次）。安裝程式只接受 Debian 13。
- SkyLab Connect 啟動時會到 GitHub（`SkyLab-tw/SkyLab-Connect`）檢查有沒有新版，有的話提示下載新的安裝程式。`DESKTOP_CLIENT_DOWNLOAD_URL` 只決定平台上的下載連結指到哪裡；桌面端發版不需要改後端。

## 升級 AI stack

LiteLLM 跑在 Compose stack 裡，有自己的 `vllm-service/litellm/.env`；vLLM 推論引擎則在 Compose 之外執行。拉完程式碼後改跑 `bash scripts/prepare-ai-stack.sh --start`（取代 `docker compose up -d --build`）：它會重新讀 `vllm-service/models.json`、重寫 LiteLLM 設定與 Prometheus 目標、重建 LiteLLM 容器、同步 service key 的模型白名單，最後執行 `docker compose up -d --build`。LiteLLM 映像預設是 `litellm/litellm:latest`，`up` 不會自己拉新版的 `latest`：要更新就跑 `docker compose pull litellm`，或在 `vllm-service/litellm/.env` 用 `LITELLM_IMAGE` 固定一個測過的版本。見 [AI API 使用與部署手冊](/zh-TW/guides/ai-api-user-manual#_5-修改連線、重啟與回滾)。

## 獨立桌面客戶端

SkyLab Connect 原始碼、Windows 建置與桌面端 CI 位於 [SkyLab-tw/SkyLab-Connect](https://github.com/SkyLab-tw/SkyLab-Connect)。平台下載統一走 `GET /api/v1/desktop-client/download`，由後端重新導向 `DESKTOP_CLIENT_DOWNLOAD_URL`，預設值指向新 repo。前端可用 `VITE_DESKTOP_CLIENT_DOWNLOAD_URL` 額外指定直接下載位置；留空時會採用後端設定，也支援 `VITE_API_URL` 指定的獨立 API 網域。

既有部署請在下次部署時將舊的發行網址改為 `https://github.com/SkyLab-tw/SkyLab-Connect/releases/latest/download/SkyLab-Connect-Setup.exe`。GitHub 重新導向會保留舊的下載與更新網址。平台 repo 不再建置客戶端，也不再搜尋主專案中的桌面端建置目錄。

`/api/v1/desktop-client/auth/*` 與 `/api/v1/desktop-client/wireguard/*` 仍是平台 API；repo 改名不會改動裝置登入或通道協定。
