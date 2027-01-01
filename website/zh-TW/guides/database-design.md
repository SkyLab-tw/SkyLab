# SkyLab 資料庫設計與正規化

本文件說明 SkyLab 的 PostgreSQL schema 如何正規化、哪些冗餘是刻意保留的，以及這些冗餘如何保持一致。資料表模型在 `backend/app/models/`；正規化由 migration `norm3nf01_normalize_schema` 完成。

## 目標：第三正規化

schema 維持在第三正規化（3NF）。每個階段各解決一類問題：

| 正規化 | 去除 | 在 SkyLab 的規則 |
| --- | --- | --- |
| 1NF | 重複群組與多值欄位 | 會逐項讀取、比對或編輯的清單一律拆成子表；欄位裡不放逗號分隔的清單。 |
| 2NF | 對複合鍵一部分的部分相依 | 資料表使用單欄的代理鍵（UUID 或整數）；複合的自然鍵以 `UNIQUE` 約束表示，其他欄位都相依於整個鍵。 |
| 3NF | 遞移相依（非鍵欄位由另一個非鍵欄位決定） | 能經由外鍵取得的值就經由該外鍵讀取，不另外複製到這一列。 |
| BCNF | 決定因子不是候選鍵時殘留的異常 | 不逐表追求；上面的 3NF 規則已涵蓋這裡會遇到的情況。 |

未正規化的資料表會造成三種異常：

- **新增異常**：要記錄一件事時，非得連帶記錄另一件無關的事。例如班級機器對應若同時存機器的 vmid，在 vmid 確定之前這筆對應就無法存在。
- **刪除異常**：刪掉一件事時連帶失去另一件事。例如要移除一個已完成項目，就得改寫整個 JSON 清單。
- **更新異常**：同一件事存了兩份，卻只更新其中一份。這是實務上最常見的問題。在 `norm3nf01` 之前，刪除班級機器時 `batch_provision_tasks.vmid` 會經由外鍵被清空，但 `teaching_class_student_machines.vmid` 那份複本仍然指向已刪除的 VM。

## `norm3nf01_normalize_schema` 改了什麼

### 1NF：多值欄位改成子表

| 改前 | 改後 | 說明 |
| --- | --- | --- |
| `subnet_config.dns_servers`（逗號分隔字串） | `subnet_dns_servers (subnet_config_id, position, address)` | 順序存在 `position`。API 仍收送逗號分隔字串，每一項都必須是 IP 位址。 |
| `subnet_config.extra_blocked_subnets`（逗號／換行分隔文字） | `subnet_blocked_subnets (subnet_config_id, position, cidr)` | 重複的項目會移除，保留第一次出現的位置。 |
| `teacher_judge_student_submissions.completed_item_ids`（JSON 陣列） | `teacher_judge_submission_items (submission_id, item_id)` | 每個已完成的評分項目一列。 |
| `wireguard_peers.allowed_endpoints`（物件組成的 JSON 陣列） | `wireguard_peer_endpoints (peer_id, position, vmid, name, service, host, port)` | `WireGuardPeer.allowed_endpoints` 仍是 property，讀取與整批替換都經由子表。 |

### 3NF：移除能經由外鍵取得的複製欄位

| 移除的欄位 | 現在從哪裡讀 | 原本造成的異常 |
| --- | --- | --- |
| `teacher_judge_script_runs.teaching_class_id` | `artifact.teaching_class_id`（run 會一併載入它的 artifact） | run 記的班級可能和它的腳本不同。 |
| `teacher_judge_student_submissions.teaching_class_id` | `artifact.teaching_class_id` | 同上。 |
| `teacher_judge_student_submissions.is_ready` | `ready_at IS NOT NULL` | 旗標和時間可能互相矛盾。 |
| `teacher_judge_session_attachments.message_id` | `teacher_judge_message_attachments (attachment_id, message_id)` | 訊息已經決定了 session，附件列不再同時存兩者。還沒送出的附件沒有連結列。 |
| `quick_practice_session_machines.name / role / resource_type / sort_order` | Session 所屬、已發佈（不可再改）的環境版本中，`node_key` 相同的節點 | 這些是不會變動的來源的複本。 |
| `teaching_class_student_machines.vmid / status / error` | `batch_task_id` 指向的 batch task | 已刪除的機器會留下過時的 vmid。「已回收」改為推導：task 已完成但 vmid 已被清空。 |

### 讓保留下來的冗餘保持安全的約束

| 約束 | 保證 |
| --- | --- |
| `audit_logs`、`deletion_requests`、`spec_change_requests`、`ip_allocation` 上的 `ck_<table>_resource_vmid_matches` | `resource_vmid` 只能是 `NULL` 或等於 `vmid`（見下方「vmid 快照加資源連結」）。 |
| `fk_teacher_judge_artifacts_session_same_class`、`fk_teacher_judge_artifacts_file_same_class` | artifact 選填的 session 與來源檔案都屬於 artifact 所在的班級。 |
| `fk_teacher_judge_sessions_week_same_class`、`fk_teacher_judge_sessions_file_same_class` | session 選填的週次與選定檔案都屬於 session 所在的班級。 |
| `fk_ai_api_usage_credential_owner` | 用 API 金鑰記下的用量一定算在金鑰擁有者名下。 |
| `fk_batch_provision_jobs_late_join_node_same_class` | 補加工作選填的機器節點屬於工作所在的班級（見下方「班級可以上課後補加學生」）。 |

這些複合外鍵參照上層資料表新增的 `UNIQUE (id, <上層>)` 約束。原本的單欄外鍵仍然保留，所以刪除被參照的列時，選填欄位照樣會被設成 `NULL`。選填欄位是 `NULL` 的列不會被複合外鍵檢查。

## 刻意保留的冗餘

為了效能或保存歷史而反正規化是可以接受的，前提是重複的值只有單一寫入者，或有資料庫約束把關。以下列出每一項保留的冗餘與控管方式。

| 位置 | 為什麼保留 | 如何保持一致 |
| --- | --- | --- |
| `batch_provision_jobs.total / done / failed_count` | 每次更新班級狀態都會讀的計數（類似商品庫存或剩餘點數） | 由該工作的 task 以 `sum(...)` 重新計算，不是盲目累加（`class_provision_service`、`batch_provision_service`）。 |
| `ai_api_usage.source` | 可由 `credential_id IS NOT NULL` 推導，但它是每個用量儀表板都會用到的熱點索引 `ix_ai_usage_user_source_created` 的開頭欄位 | `ck_ai_api_usage_source_credential` 讓兩者一致。 |
| 金鑰呼叫的 `ai_api_usage.user_id` | 用量表資料量大，查詢都依使用者過濾 | `fk_ai_api_usage_credential_owner`。 |
| vmid 快照加資源連結（`audit_logs`、`deletion_requests`、`spec_change_requests`、`ip_allocation`） | Proxmox 會回收 VMID。`vmid` 記下當時用的編號；`resource_vmid` 連到那一台資源，資源刪除後變成 `NULL`。`resource_vmid` 無法由 `vmid` 推導。 | `ck_<table>_resource_vmid_matches`；寫入一律經由 `linked_resource_vmid()`。 |
| 快照欄位：`spec_change_requests.current_*`、`deletion_requests.name / node / resource_type`、`mining_incidents.node / resource_type`、`vm_requests.vmid` | 記錄申請或事件建立當下的狀態；來源之後可能改變或消失 | 只寫一次、之後不更新；它們是歷史紀錄，不是快取。 |
| 顯卡調整：`spec_change_request_gpus` 中 `current` 那一側的列，以及 `spec_change_requests.target_node` | 機器原本掛的顯卡、要搬去的節點，都是最近一次對照 PVE 的結果。實際狀態在 PVE 上，但申請審核、我的申請與背景任務要顯示「調整前 → 調整後」，不能每一列都去問 PVE；已核准的調整佔的名額也是算在 `target_node` 上。和上面的快照欄位不同，申請還沒結束時這些會重寫，因為從送出到套用之間機器可能變了 | 只由 `spec_change_service` 寫入：建立申請時寫一次，之後在核准時、以及每次開始套用時（包括重新套用）經由 `_store_gpu_validation` 再寫，每次都照當下 PVE 回報的狀態。套用完成後就不再動。`requested` 那一側只在建立申請時寫一次。寫入它們的 repository 函式（`replace_spec_change_gpus`、`set_spec_change_target_node`）沒有其他呼叫端。 |
| `wireguard_peers.config_fingerprint` | 使用者下載的 WireGuard 設定檔內容（通道位址、Gateway 公鑰、端點、路由、keepalive）的 SHA-256。這些設定存在別處（`.env`、IP 管理的子網、Gateway 本身），之後可能改變，這一欄就是拿來跟改變後的設定比對的 | 只由 `wireguard_manual_config_service.register` 寫入，和開出這份檔案的租約在同一個 commit；啟用時拿它來比對，從不更新。`wgcfgfp01` 之前的列是 `NULL`。 |
| `resources.trash_snapshot` | 機器移到資源回收桶當下記下來的兩樣東西：PVE 上的名稱與類型（回收桶清單不必為每台機器去問 PVE），以及連結的申請單被標成「已消耗」之前的欄位值（還原時照這份寫回）。機器在回收桶期間 PVE 上的名稱不會變，申請單的原值之後也無法從現況推回 | 只由 `machine_trash.move_to_trash` 寫入一次；`machine_trash.restore_machine` 用完就清成 `NULL`。不在回收桶的機器一律是 `NULL`。 |
| `trashed_backups.description / backup_created_at` | 備份移到資源回收桶當下，從 PVE 抄下來的說明與建立時間。真正的值在 PVE 的備份檔上，但回收桶清單不能為每一份備份去問一次 PVE | 只在 `backup_service.delete_backup` 寫入一次，之後不更新；備份在回收桶期間無法編輯說明。 |
| `user.trash_was_active` | 帳號進資源回收桶之前的 `is_active`。刪除會把 `is_active` 改成 false，還原時無法從現況知道它原本是不是被停用的 | 只由 `user_service._prepare_user_delete` 寫入；`restore_deleted_user` 與 `forget_deleted_user` 清成 `NULL`。 |
| `nat_rule.vm_ip`、`reverse_proxy_rule.vm_ip` | 已對照 IP 配發紀錄驗證過、並寫進 Gateway 的位址。若改成每次重新推導，就會再次信任 guest agent 回報的 IP，Gateway 同步也會依賴 Proxmox 連得上。`vmid → vm_ip` 在設計上本來就不成立。 | 建立時由 `publish_target_policy` 驗證。 |
| `teaching_class_machine_nodes`（從課程環境節點複製） | 班級會調整版本的節點，例如把 `disk_gb` 拉到範本的大小、記下自己的建機工作 | 班級切換課程版本時整批重建。 |
| `teaching_classes.first_active_at` | 班級第一次進入「可以上課」的時間。有值之後，名單上的學生就看得到這門課，之後班級狀態怎麼變（補機器、部分失敗、封存）都不影響，所以無法由目前的 `status` 推導。學生看得到課程的另一個條件是老師發布過任何一週的內容（由 `teaching_class_weeks` 即時查出，不另存欄位），兩個條件成立一個就夠 | 只在還沒有值時由 `mark_class_active`（`class_status_service`）寫入一次，之後不再變動。 |
| `teaching_class_weeks.session_date` | 能從課程期間、週次與課次所屬時段的星期推算出來，但學生頁面、提醒與老師首頁都依日期排序與篩選課次 | 只由 `class_lifecycle_service` 寫入（`save_schedule`，以及延長班級時的 `generate_weeks`）；課表或期間一有變動，就重寫每個課次的日期。 |
| `class_capacity_reservations` 的總量 | 保留量是某個時間點做出的承諾 | 重新保留時整批替換。 |
| 逐節點的 `proxmox_storages` | Proxmox storage 清單的同步副本，以 `(node_name, storage)` 為鍵供放置查詢使用 | 每次同步連線時由 `upsert_storages`（`repositories/proxmox_storage.py`）整批改寫，保留使用者設定、刪掉已消失的 storage；共享 storage 的設定由 `update_storage_settings` 一次套用到所有節點。 |
| `ai_api_credentials.api_key_name` | 核發金鑰時從申請單複製，之後可以單獨修改，所以是金鑰自己的屬性 | 不相依於申請單。 |
| `resources.expiry_date` 與 `vm_requests.end_at` | 兩個不同的期限（資源使用期限與核准使用時段），實際生效的是較早的那個 | 延期時兩者一起更新（見申請流程）。 |
| `resource_networks.ip_address` 與 `ip_allocation.ip_address` | 觀測到的位址（guest agent 快取）和配發的位址是兩件不同的事 | `resource_networks` 是帶 `cached_at` 的快取。 |
| `resources.allocation_scope` | 班級連結被清除後仍保持 `teaching_class`，因此不是由 `teaching_class_id` 決定 | 由 resource repository 連同 `control_policy` 一起設定。 |
| JSON 文件（`task_records.payload / result`、`teacher_judge_*_json`、`batch_provision_jobs.template_params`、`course_environment_versions.draft_data`、`resources.guest_os`） | 整份存取的不透明文件，不會逐項查詢 | 視為單一值；一旦需要逐項查詢就改成子表。 |

`ip_allocation` 也會留著已經沒有機器在用的位址。機器的 IP 釋放後，那一列會以 `purpose = "released"` 留下來，因為其他機器的防火牆規則可能還放行這個位址，不能讓新機器繼承這些存取權。這種列的 `vmid`、`resource_vmid`、`reservation_key` 與 `teaching_class_id` 都是 `NULL`，`allocated_at` 記的是位址釋放的時間，不是配發的時間。`peer_rule_cleanup` 確認那些規則都清完後才刪除這一列，位址到那時才能重新配發。還原成班級或快速練習預留的 IP 不會這樣保留。

單列設定表（`governance_config`、`proxmox_config`、`quota_config`、`ldap_config` 等）欄位很多，但只有一列 `id = 1`，列與列之間不存在相依。

## schema 變更檢查清單

1. 新增欄位前，先確認這個值能不能經由既有外鍵取得；能的話就經由外鍵讀取。
2. 如果一定要複製某個值（保存歷史或熱點路徑），把它列進上面的表格，並加上約束或單一寫入者來維持一致。
3. 只要有任何地方會過濾、比對或編輯單一元素，就不要把清單存在字串或 JSON 欄位裡。改用子表，需要順序時加 `position` 欄位。
4. 選填參照若指向同一個上層底下的東西，使用 `(子參照, 上層 id)` 的複合外鍵。
5. 每次修改 model 都要建立 Alembic migration（revision id 不超過 32 字元）。會搬移資料的 migration 必須先檢查既有資料，有問題時以清楚的訊息失敗，不可以默默改寫。

## 既有資料庫升級到 `norm3nf01`

migration 在單一交易內執行。修改任何東西之前會先檢查既有資料，遇到下列情況時會停止並列出問題：

- quick practice 的機器在它的環境版本中找不到對應節點；
- 班級機器對應沒有 batch task，但它的 vmid 是現存的資源；
- 存放的 JSON 清單不是陣列；
- 附件被綁到其他 session 的訊息上；
- 有任何一列會違反新的約束。

沒有 batch task、vmid 也找不到資源的班級機器對應原本就是懸空資料，不會被當成錯誤。migration 會以警告記下筆數，升級後這些列會顯示為尚未建機。`downgrade` 會從新的資料表還原舊的欄位。

## Teacher Judge 執行紀錄（`tjrec01`）

| 層級 | 資料表與來源 | 寫入時機 |
| --- | --- | --- |
| 整班 | `teacher_judge_run_batches` | 接受執行後先提交主紀錄，再準備 child runs；前置失敗仍保留失敗紀錄。 |
| 節點腳本 | `teacher_judge_script_runs` | 保存 artifact、目標快照、進度與摘要；班級仍經 artifact 取得。 |
| 執行目標 | `teacher_judge_run_targets` | 執行前建立每個目標，包括沒有 VMID 的前置失敗；由協調執行緒約每秒批次提交狀態與已完成結果，結束時強制提交剩餘結果。 |

target 以 `(run_id, target_key)` 唯一識別；有學生時 key 包含學生與邏輯節點，否則使用 VMID。學生識別與 VMID 是執行當時的快照。SSH key、host 與 runtime context 不複製到 target metadata。新執行與教師覆核以 target 表為結果來源，`TeacherJudgeScriptRun.results_document` 組回既有 API 的 `target_results_json` 格式；舊欄位只作歷史回退，不持續雙寫。

target 保存 `queued_at`、`started_at`、`script_finished_at`、`received_at`、`finished_at`，以及準備、腳本、下載、清理、驗證的耗時。`finished_at` 是後端觀察到處理完成或決定失敗的時間；失聯時不能推定遠端腳本的實際結束時間。失敗紀錄包含 `reason_code` 與 `failure_stage`。`total_seconds` 不含排隊；`run_wait_seconds` 是 target 完成到 run 收尾的間隔，batch API 另外推算 `completion_wait_seconds`（target 完成到整班收尾）。舊 `finalize_wait_seconds` 與 `batch_wait_seconds` 保留原本的回傳語意。

batch 的 `timing.total_seconds` 為接受執行到所有 child runs 進入終態的經過時間；不是各 target 耗時相加。`preparation_seconds`、`queue_seconds`、`execution_seconds` 分別對應前置準備、等待第一個 run、整個執行跨度；尚未完成時總耗時為 `null`，`elapsed_seconds` 可查目前經過時間。run 的排隊時間從 `prepared_at` 起算；舊 run 缺少此時間時沿用 `created_at`。收尾時間在最終交易提交前取值，不包含最後一次 commit、HTTP 傳輸或畫面輪詢。

教師端沿用 `/teaching-classes/{class_id}/judge/sessions/{session_id}` 權限邊界：

- `GET /run-batches`：以 `skip`／`limit` 分頁讀取整班摘要，SQL 聚合數量，不載入核查結果內容。
- `GET /run-batches/{run_batch_id}`：整班時間、數量、run 與學生結果。
- `GET /runs/{run_id}/targets`：以 `skip`／`limit` 分頁，可依 `status`、`student_id`、`vmid` 篩選；回傳 `data`、`total`。

程序取消、背景執行器拒收與 stale 回收只收尾尚未完成的目標，保留已提交結果。硬中斷仍可能遺失尚未提交的短週期結果；已接受但尚未建立 child runs 的 batch 也由既有 stale 排程回收。AI 分析訊息保存與 `ai_api_usage` 相同的 request ID，可經來源檔案／分析版本連回 artifact、batch、run 與 target。

升級會搬移既有目標快照、前置失敗與結果，不推造未觀察到的 target 完成時間或 batch 請求時間；無結果的歷史終態目標標記 `legacy_result_missing`。舊 JSON 保留原始內容，downgrade 會先將新 target 結果與教師覆核還原到 run JSON。資料仍遵循既有 class／artifact／run 刪除關聯，並非永久保留的稽核封存。

`tjrec02` 修復已經跑過舊版 `tjrec01` 的資料庫：把 `fk_teacher_judge_batches_session_same_class` 刪掉再重建（名稱與內容不變），讓複合外鍵排在單欄的 `ON DELETE SET NULL` 外鍵之後；並從 run 的原始 JSON 補回舊版回填誤寫成 NULL 的 exit_code 0。降版不做任何事：約束定義沒有變，改回舊的建立順序只會把刪對話的錯誤帶回來。

## 一週多個上課時段的課表（`clsslot01`）

班級可以一週上好幾次課，各天的時間可以不同。`clsslot01_schedule_slots` 讓課表只存一份、存在班級上，並移除它的副本。

| 變更 | 原因 |
| --- | --- |
| 新表 `teaching_class_schedule_slots`（`class_id`、`weekday`、`start_time`、`end_time`）取代 `teaching_classes.weekday / start_time / end_time` | 每週上課時段是清單，所以放子表：一個班級有 1 到 7 個時段。`ck_teaching_class_schedule_slots_weekday` 與 `ck_teaching_class_schedule_slots_time_order` 檢查每一列。 |
| `teaching_class_weeks.slot_id`；唯一鍵是 `uq_teaching_class_week_slot (class_id, week_number, slot_id)` | 一列是一個課次：第幾週加上它所屬的時段。表名與 `week_number` 沿用一週只上一次課時的名稱。課次的上課時間從時段讀，不複製到這一列。 |
| `fk_teaching_class_weeks_slot_same_class`：`teaching_class_weeks (slot_id, class_id)` 參照 `teaching_class_schedule_slots (id, class_id)` | 課次的時段屬於課次所在的班級。 |
| 移除 `batch_provision_jobs.recurrence_rule / recurrence_duration_minutes / schedule_timezone` | 它們是班級課表的副本，而且一條每週規則加一個時長表達不了長度不同的時段。排程器每一輪直接從班級的時段算出下一次開機時段。`next_window_start / next_window_end` 保留：它們記的是排程器的進度，不是課表的副本。 |

資料庫表達不了的規則（至少要有一個時段、同一天的時段不重疊、課程期間內至少有一次上課）由課表唯一的寫入者 `class_lifecycle_service.save_schedule` 檢查。

`week_number` 是從所有時段裡第一次上課的那一週起算的日曆週序（星期一到星期日），同一個日曆週裡的課次週次相同。第 1 週由所有時段一起決定，所以課表一變，週次就重新編：週三開學、只上週一時，第 1 週是下週一那一週；加上週五，開學那週的週五那一週就成了第 1 週，每個週一的週次都多 1。因此既有課次不用日期、也不用週次對應，而是逐個時段對應：一個時段的第 n 次上課，對到新課表裡同一個時段的第 n 次，主題、教材、發布狀態與 AI 導師檢查都留著，週次與日期改寫成新的。只有一個時段的班級，改星期或改課程期間時第 n 課還是第 n 課；有好幾個時段時，新增、移除或搬動其中一個，不會動到其他時段的課次。某個時段的上課次數變少時，少掉的是它最後的幾次；拿掉的時段，課次全部少掉。這些課次是空的就刪除；其中只要有一個已經有內容，整個變更會在寫入任何一列之前被擋下。次數變多的時段或新增的時段，會多出空的課次。

升級時，每個班級原本的星期與時間會變成一個時段，班級既有的課次全部掛到這個時段；週次、主題與教材都不動。降版只有在每個班級剛好一個時段時才做得到，否則會報錯中止，因為舊結構放不下其他時段與它們的課次。降版時會從時段重建每個批次工作的週期規則。

## 班級可以上課後補加學生（`latejoin01`）

班級可以上課之後，老師可以補加學生：系統立刻替補加的學生建一套和同學相同的機器，不經管理員審核，而且班級一直維持「可以上課」。`latejoin01_class_late_join` 為此加了三個欄位；「誰是補加的學生」則不另外存。

| 變更 | 原因 |
| --- | --- |
| `batch_provision_jobs.late_join_node_id`（選填，參照 `teaching_class_machine_nodes.id`，`ON DELETE SET NULL`，索引 `ix_batch_provision_jobs_late_join_node_id`） | 補加學生的建機工作是班級另開的工作，建立時就已核准，用這個欄位指向它要建的機器節點。一般工作反過來由節點的 `batch_job_id` 指過來，兩者不會同時成立：補加工作不掛在節點上，所以重算班級狀態時看不到它，補加也就不會讓班級離開「可以上課」。只有 `class_provision_service.submit_node_job` 會設定它（建立工作時寫入）；只有 `student_machine_mapping.clear_late_join_markers` 會清掉它，由 `class_provision_service.revert_class_to_planning` 呼叫：班級退回準備中後，名單會由一般工作重新建機，沒有人再算是補加的。機器節點刪除時資料庫也會把它設成 `NULL`，而節點只會在班級準備中時刪除。 |
| `fk_batch_provision_jobs_late_join_node_same_class`：`batch_provision_jobs (late_join_node_id, teaching_class_id)` 參照 `teaching_class_machine_nodes (id, class_id)`（新增的 `uq_teaching_class_machine_nodes_id_class`） | 補加工作指向的節點屬於工作所在的班級。單欄外鍵 `fk_batch_provision_jobs_late_join_node` 保留下來，負責在節點刪除時把欄位設成 `NULL`。單欄外鍵刻意比複合外鍵先建立。PostgreSQL 依名稱順序觸發同一個事件的觸發程序，而參照觸發程序的名稱結尾是它自己的 OID（十進位數字），所以接連建立的兩條約束，名稱順序通常就是建立順序：刪除節點時欄位先被設成 `NULL`，同班檢查就不會擋下這次刪除。這只在兩個 OID 位數相同時成立。實際上不會碰到：節點只在班級準備中時刪除，那時已經沒有補加工作指向它，因為班級只有在可以上課時才會有補加工作，退回準備中時 `clear_late_join_markers` 會把它們的標記清掉。 |
| `teaching_class_students.late_join_error`（選填，最多 500 字） | 補加學生的機器建好後，網路設定（防火牆等拓樸）失敗時記下的內部訊息，給重試判斷與排查用。原文不出現在任何 API 回應：API 只回有沒有失敗（`late_join_failed`），名單上顯示「網路設定失敗」。由 `class_late_join_service` 寫入，網路設定成功時由它清空；`clear_late_join_markers` 也會清空。 |
| `governance_config.class_late_join_limit`（預設 5，範圍 0–50） | 班級可以上課後，老師每班最多能補加幾位學生。算的是全班補加的總人數，不論是誰補加的；管理員不受限，但管理員補加的學生也算進人數；0 代表只有管理員能補加。既有的設定列補上預設值 5。 |

`late_join_node_id` 和節點的 `batch_job_id` 讓 `batch_provision_jobs` 與 `teaching_class_machine_nodes` 互相參照、形成循環，所以模型裡 `late_join_node_id` 上的兩條外鍵（單欄的與複合的）都有名稱並設 `use_alter`，兩張表都建好之後才用 `ALTER TABLE` 加上。

「誰是補加的學生」不存欄位，由 `student_machine_mapping.late_join_user_ids` 推得：在這個班級的補加工作（`late_join_node_id` 不是 `NULL`）裡有建機 task 的使用者。其他地方都不另外判斷，也不比較加入時間。因此清掉工作上的標記，這些學生就不再算是補加的，補加名額也跟著還回來。

已知限制：補加工作還在執行時班級就被退回準備中，這份工作會失去標記，之後被當成一般工作處理。

降版會拿掉這三個欄位，連同欄位裡的值一起刪除，所以記下的網路設定錯誤與設定好的上限都會消失；工作與它們建好的機器會保留。既有的補加工作會留成班級底下的一般工作，但沒有任何節點指向它；它建好的機器照常運作，只是這些學生再也認不出是補加的，不能再單獨重試。

## WireGuard 設定檔指紋（`wgcfgfp01`）

`wgcfgfp01_peer_config_fp` 加上 `wireguard_peers.config_fingerprint`（選填，64 字），也就是上表說明的、使用者下載的 WireGuard 設定檔的指紋。只有手動設定檔那幾列會寫；桌面 App 每次連線都拿到當下的設定，用不到它。既有的列不回填：已經發出去的檔案當時寫了什麼無從得知，`NULL` 代表「不知道、不提示」。降版會拿掉這個欄位，之後啟用時不再提示檔案過期，其他行為不變。

移除手動設定檔不需要另外的欄位：那一筆會留著，改成停用、已撤銷，`device_id` 換成 `manual/removed/` 加一串隨機字元，跟撤銷的 App 裝置一樣過了 `WIREGUARD_REVOKED_RETENTION_DAYS` 天才由 reconciler 釋出（見 [WireGuard 架構](/zh-TW/guides/wireguard-desktop-architecture)）。

## 資源回收桶（`trash01`）

使用者刪除的東西先移到資源回收桶，30 天內可以還原，期滿由排程永久刪除（操作方式見[資源回收桶](/zh-TW/manual/recycle-bin)）。回收桶沒有自己的「項目表」：在不在回收桶是每一列自己的狀態。`trash01_recycle_bin` 為此做了下列變更。

| 變更 | 原因 |
| --- | --- |
| 十一張表各加 `trashed_at` 與 `trashed_by_id`：`resources`、`vm_templates`、`template_attachments`、`course_environments`、`course_environment_files`、`teaching_class_task_files`、`user_groups`、`user`、`user_feedback`、`teacher_judge_sessions`、`teacher_judge_script_artifacts` | 移到回收桶的時間，以及按刪除的人（參照 `user.id`，`ON DELETE SET NULL`）。兩欄都是 `NULL` 代表不在回收桶，既有資料不用回填。到期時間不另外存，由 `trashed_at` 加上固定的 30 天算出（`recycle_bin.core.RETENTION_DAYS`）。 |
| `resources.trash_snapshot`（選填，JSON）、`user.trash_was_active`（選填） | 還原時要寫回、但無法從現況推回的值，見上方「刻意保留的冗餘」。 |
| `ck_user_trashed_deleted`：`trashed_at IS NULL OR deleted_at IS NOT NULL` | 帳號的刪除沿用原本的 `deleted_at`，帳號列永遠保留；`trashed_at` 只表示「還在可以還原的 30 天內」。在回收桶裡的帳號一定是已刪除的。期滿或永久刪除只清掉 `trashed_at`。 |
| 新表 `trashed_backups`（`resource_vmid` 參照 `resources.vmid`，`ON DELETE CASCADE`；`uq_trashed_backups_resource_volid`） | 備份是 PVE 上的檔案，沒有資料列可以標記，所以另外記下哪一份備份在回收桶裡。機器刪除時跟著消失。 |
| `uq_user_groups_name_lower` 與 `uq_teacher_judge_sessions_week` 改成不含回收桶裡的列（加上 `trashed_at IS NULL`） | 回收桶裡的東西不佔名稱與週次：刪掉群組後可以馬上建立同名的新群組，刪掉某一週的 AI 導師檢查後可以重新開始。還原時若已被新的佔用，由服務層拒絕，不會自動改名。 |

讀取的規則：

- 繼承 `Trashable`（`app/models/trash.py`）的表，ORM 的查詢、`session.get` 與關聯載入預設都讀不到回收桶裡的列，所以既有功能不必逐一加條件。要讀回收桶裡的列，用 `with_trashed(...)` 或 `get_with_trashed(...)`。
- 這層過濾只作用在 ORM 的 SELECT。`update()`、`delete()` 與直接寫的 SQL 不會被過濾；同一個 session 已經載入過的物件，`session.get` 會直接回傳，不再查詢。
- Alembic 執行 migration 的期間整個不過濾（`alembic/env.py` 用 `trash_filter_suspended()` 包住）：比 `trash01_recycle_bin` 早的版本執行時資料表還沒有 `trashed_at`，而有的舊版本會用現行模型查資料。這個開關只給 Alembic 用，應用程式的程式碼一律用 `with_trashed`。
- `user` 表不套這層過濾：稽核紀錄、AI 用量等查詢都要對得到已刪除的帳號，照舊用 `deleted_at` 明寫條件。
- 回收桶裡的列仍然存在，外鍵與其他唯一約束照樣算它。需要把回收桶裡的列算進去的查詢要明寫 `with_trashed`：配額、VMID 分配、平台範本的 VMID、刪除帳號或 PVE 連線之前「底下還有沒有機器」的檢查都是。漏掉的後果是把還在 PVE 上的東西當成不存在。
- 機器、範本與備份在回收桶期間仍留在 PVE 上。不讀資料列就動得到它們的路徑，這層過濾幫不上忙，要各自檢查：不看擁有者就放行管理員的權限檢查、被分享的使用者、直接列舉 PVE 清單的排程，以及把 VMID 記在別張表上的功能（挖礦事件、班級的建機紀錄、規格調整申請）。機器用 `access.ensure_not_in_recycle_bin`、`resource_repo.is_resource_trashed` 或 `trashed_vmids`，範本用 `operations.trashed_template_vmids`。
- `trashed_at`／`trashed_by_id` 只由 `recycle_bin.core.mark_trashed` 與 `clear_trashed` 寫入。

要讓另一種資料也能進回收桶：模型繼承 `Trashable` 並在 migration 加兩個欄位與外鍵；該功能的刪除改成 `mark_trashed`，原本的硬刪留成給永久刪除用的函式；在 `services/recycle_bin/handlers/` 加一個 handler 並登記到 `TrashKind` 與 `HANDLERS`；前端三個語系加 `RecycleBinPage.kind.<種類>`；最後逐一檢查讀這張表的查詢，哪些應該把回收桶裡的列算進去。

降版會拿掉這些欄位與 `trashed_backups`，並把兩個索引改回原樣。當時還在回收桶裡的東西會變回一般資料重新出現（帳號除外，它的 `deleted_at` 還在），回收桶裡的備份回到備份清單。若回收桶裡的群組與現有群組同名，或同一週同時有回收桶裡的檢查與新的檢查，索引建不回去，降版會停下來並列出是哪些；先到資源回收桶還原或永久刪除再降版。

## 顯卡調整（`gpuchg01`）

虛擬機的顯卡經由自己的一種規格調整申請來改：擁有者申請一張（或不要顯卡），管理員可以直接加上或移除好幾張，一台最多 16 張（用法見[資源詳情](/zh-TW/manual/resource-detail)的「申請或調整顯卡」）。管理員直接調整也存成一張申請，建立時就是已核准，擁有者才看得到進度、也能重新套用。`gpuchg01_spec_change_gpu` 做了下面這些變更。

| 變更 | 原因 |
| --- | --- |
| `specchangetype` 多一個值 `gpu` | 顯卡調整是另一種申請；它的 CPU、記憶體、磁碟與到期日欄位都是 `NULL`。 |
| `spec_change_requests.target_node`（選填，最多 255 字元） | 機器要搬去哪個節點，申請的每一張顯卡在那裡才都有空位。`NULL` 表示不搬。什麼時候會重寫見上面的「刻意保留的冗餘」。 |
| `spec_change_requests.direct`（布林值，`NOT NULL`，預設 `false`；既有的列補 `false`） | 標示管理員直接做的調整。建立時就是已核准，擁有者可以重新套用，只有管理員可以撤銷。 |
| 新表 `spec_change_request_gpus`：`id`；`request_id`（參照 `spec_change_requests.id`，`ON DELETE CASCADE`，索引 `ix_spec_change_request_gpus_request_id`）；`side`；`position`；`mapping_id`（最多 128 字元）；`mdev_profile`（選填，最多 64 字元，直通時為空） | 申請的顯卡清單，一張顯卡一列，一台機器才能有好幾張。`side` 是 `current`（機器原本掛的）或 `requested`（調整後要掛的），存成字串並以 `ck_spec_change_request_gpus_side` 檢查，不另建 PostgreSQL enum；`position`（`ck_spec_change_request_gpus_position`：`>= 0`）決定順序，`uq_spec_change_request_gpus_slot` 讓 `(request_id, side, position)` 不重複。最多 16 張由服務層檢查，資料庫不檢查。 |

機器實際掛著哪些顯卡一律讀 PVE；這些列只描述申請。重置、快照回滾或從備份還原之後，機器應該掛的是它最近一次已套用的顯卡調整的 `requested` 清單。

這個 migration 升版、降版都可以重複執行。降版會先刪掉所有顯卡調整（比對的是 `change_type::text`，所以從沒有這個值的資料庫也能跑），它們的顯卡列經由 cascade 一起刪除，再拿掉這張表與那兩個欄位。`gpu` 這個 enum 值會留著，因為 PostgreSQL 不能刪除 enum 值；降版後的程式不會用到它。PVE 上已經掛著的顯卡不受影響。

## 操作租約與 GPU 搬移預留（`oplease01_vm_ops`、`oplease02_pending_tasks`、`oplease03_legacy_backfill`、`gpustor01_gpu_move_storage`）

`resource_operation_leases` 是跨程式、以 VM 為範圍的 PVE 設定變更互斥鎖。原有欄位為 `vmid`（主鍵）、`operation`、`owner`（本次操作的唯一 token）與 `expires_at`（帶時區），並有 `ix_resource_operation_leases_expires_at` 索引。取得與釋放都是短交易，PVE 呼叫在取得交易 commit 後執行；過期列只有在 `pending_tasks`（見下）是空的時候，才可由其他操作接管。還有紀錄的列要先和 PVE 對帳，只要有一筆還沒結清，這台 VM 就算忙碌中。舊擁有者也不能釋放別人的租約。

`oplease02_pending_tasks` 新增 `resource_operation_leases.pending_tasks`，它是不可為 NULL 的 JSON 文字欄位，新插入資料列的預設值是 `[]`。每一筆紀錄都是一個圍欄：結清之前擋住這個 VMID，通常是因為 PVE 任務可能還在改動這台機器。`submitted_at` 以下的鍵只有用得到時才會出現：

| 鍵 | 意義 |
| --- | --- |
| `fence_id` | 這筆紀錄的唯一 id。 |
| `task_id`、`node` | UPID（還不知道時是空的）與執行任務的節點。 |
| `unknown` | 還沒有 UPID 時是 `true`：請求正要送出，或送出後沒收到回應。 |
| `active_wait` | 有程式正在等這個任務結束。 |
| `owner`、`operation` | 寫下這筆紀錄的那一次租約。 |
| `context_active` | 寫下這筆紀錄的操作還沒有結束。 |
| `submitted_at` | 寫下這筆紀錄的時間；有任務時就是送出請求的前一刻。 |
| `creates` | 只有任務要建立的正是租約這個 VMID 的機器時才有：機器的 `resource_type` 與 `name`，複製的話還有 `source_vmid`。 |
| `abandoned` | 機器建出來了，但操作後來失敗，把機器交出來等著刪除。 |
| `started` | PVE 已經確認機器建好，而且平台正要開機，或已經把它開機。 |
| `reclaim_attempts` | 對帳已經試過幾次刪除這台機器。 |
| `ip_only` | 沒有任務，只記著這個 VMID 的 IP 還沒釋放。它的 `creates` 裡名稱是空的，所以永遠不會導致刪除機器。 |
| `legacy` | 由下面說明的 migration 寫入。 |

每一個任務提交都有唯一的 `fence_id`（包含未知暫存圍欄）；後備寫入與 compare-and-swap 移除都依這個 id 識別，不把空的 task/node 組合當成共享身分。在產生 PVE 任務的呼叫之前，租約會先寫入帶有該 `fence_id` 的未知暫存圍欄；一般或擁有者範圍的寫入其中一項成功後，才允許呼叫 PVE。PVE 回傳的 UPID 會取代同一個暫存項目，因此租約過期或被取代也不會暴露未經圍欄的 UPID。確定 PVE 拒絕了請求時，暫存圍欄會再拿掉。紀錄一律用 compare-and-swap 修改，擁有者與操作都要仍然相符；損壞的圍欄資料一律 fail closed。任務登記失敗時，操作會中止，並嘗試以擁有者範圍的持久化後備寫入，不會只依賴記憶體中的圍欄繼續執行；如果兩個送出前寫入都失敗，則不呼叫 PVE。多個未解析的未知暫存圍欄會保持獨立，互不覆蓋。

**圍欄什麼時候拿掉。** 沒有 `creates` 的圍欄，PVE 一回報 UPID 已停止就拿掉。帶 `creates` 的圍欄即使 PVE 已經做完任務，也會留到租約的工作階段結束：程式如果在登記機器之前被中止，這個圍欄就是那台機器與它的 IP 唯一的線索。操作正常結束時，任務已結束的圍欄會拿掉，沒有剩下任何紀錄就釋放這一列。操作因例外結束時，除非確認新機器已經不在，否則這一列會留著它的紀錄：它的建立圍欄，或是收尾時刪不掉機器而另外寫下的一筆。PVE 已經成功建立機器的，紀錄會標成 `abandoned`；租約也會立刻到期，讓對帳可以接手。只要某次建立的結果還不明，同一份租約就拒絕再建立一次這個 VMID（409）。

**對帳**會自動結清操作已經不在的圍欄，不需要管理員處理（`operation_lease_service`、`lease_reconcile_service`）。執行的時機有三個：其他操作要用這個 VMID 時；`create_lxc`、`create_vm` 與 `execute_provision` 建立機器之前；以及排程的刪除任務（`process_pending_deletions_task`）每五分鐘做一次，這一步失敗只記日誌。後兩者以隨機順序處理最多五筆過期的列，超過 15 秒就不再開始下一筆。工作階段從來沒有交代結束的列，要等租約到期十分鐘後才會處理；還活著的工作階段會一直續約，所以到那時它已經不能再用這份租約做任何事。程式等待任務時，每次最多只把租約往後續 15 分鐘，所以程式被中止不會讓一台 VM 被擋住好幾個小時。接著逐一向 PVE 確認每個圍欄的任務結束了沒：

- 有 UPID：PVE 回報任務已停止，或 PVE 已經沒有這筆任務，而且它也不在執行中的清單上。
- 沒有 UPID：`submitted_at` 之後已經過了十分鐘，而且節點上除了開著的主控台，沒有任何執行中的任務和這個 VMID 有關，也沒有任務正在複製它的來源機器。沒有 `creates` 的圍欄，PVE 上沒有這個 VMID 的機器時也算結束。`ip_only` 的紀錄只需要等滿十分鐘。

問不到 PVE 時圍欄保留，並記一則 WARNING。全部圍欄都結清後，這一列就刪除。

**建到一半的機器。** 帶 `creates` 的圍欄光是任務結束還不夠，因為機器可能已經建出來卻沒有人知道：

| 狀態 | 處理 |
| --- | --- |
| PVE 上沒有這個 VMID 的機器 | 圍欄結清。平台上沒有東西登記這個 VMID 時，IP 也一併釋放。 |
| 平台上有東西登記這個 VMID（資源，包含在回收桶裡的；範本；已核准的申請） | 圍欄結清，其他都不動。 |
| 節點離線 | 圍欄保留。 |
| 機器類型相符，但沒有名稱，又被 `create`、`clone` 或 `destroyed` 鎖住 | 永遠不會自動刪除。圍欄保留，VMID 與 IP 繼續擋著，每次都記一則 WARNING，直到 PVE 把機器建完，或管理員在 PVE 上移除它。 |
| 名稱與類型都和 `creates` 完全相同、不是 PVE 範本，而且已關機，或圍欄標了 `abandoned` 或 `started` | 刪除這台機器，前提是這一列的其他圍欄都已結清，或指向同一台半成品。 |
| 其他情況，例如機器開著，卻不是平台開的 | 記一則 WARNING、拿掉圍欄，機器與它的 IP 留給管理員處理。 |

名稱、範本標記、鎖與電源狀態都直接向機器所在的節點讀，因為叢集資源清單上的名稱與狀態會落後。開著的機器會先關掉，之後的一輪才刪除。圍欄會留到 PVE 上確實沒有這台機器為止；沒刪成的十分鐘後再試，間隔每次加倍，最長六小時。

**建機失敗時的 IP** 只有在確定 PVE 上沒有留下機器時才會馬上釋放。否則 IP 會一直保留到對帳確認機器不在，再和刪除這一列放在同一個交易裡釋放，這樣已經重新配發出去的 VMID 就不會失去它的新 IP。建機程式如果在取得租約之後、寫下第一個圍欄之前被中止，會留下一筆沒有紀錄的過期列；到期十分鐘後，這個 VMID 如果還佔著沒人登記的 IP，對帳就替這一列加上一筆 `ip_only` 紀錄。原本是班級或快速練習預留的 IP 會還原成預留，讓重試拿回同一個位址；但主人已經放掉預留時就不還原：快速練習已回收，或班級已封存，或班級退回規劃中而且沒有鎖定。`release_ip` 做這項檢查時會鎖住主人那一列，`class_capacity_service` 在保留或放掉位址之前也會先鎖班級那一列。`provision_class` 拿到這把鎖之後會重讀班級，如果這段期間班級已經被送出或封存就拒絕。

**重複使用 VMID。** 租約列還沒過期或還有紀錄的 VMID，不會配給新機器，申請單也不會把它底下的機器認領成自己的。因此，程式如果在新機器開機之後、登記之前被中止，申請單可能會另外再建一台。原本那台不論有沒有開機都由對帳刪除，確認機器不在之後釋放它的 IP。程式如果只是停頓太久，登記機器之前會再確認一次租約，所以不會登記到一台已經被刪掉的機器。

`oplease02_pending_tasks` 這個 migration 會在新增欄位時，為那個欄位加入前已存在的每一個資料列補上未知的舊版圍欄（`task_id=""`、`node=""`、`unknown=true`、`legacy=true`）。`oplease03_legacy_backfill` 則處理已套用較舊 migration、欄位已存在但資料列仍是 `[]` 的資料庫：它會保守地為那次升版時仍為空的每一個資料列補上圍欄，因為前一個版本只在程式記憶體中保存進行中的 UPID，而且沒有建立時間可證明資料列已閒置。非空的已知或未知圍欄不會被覆寫。這些圍欄同樣由對帳結清，不需要有人手動清除。舊版圍欄沒有寫入時間，也看不出任務在做什麼，所以十分鐘從租約到期起算，節點上任何執行中的複製任務都當成有關，而且永遠不會因為它而刪除機器。內部的 `resource_operation_lease_migration_markers` 會記錄 backfill 狀態，並在降版時記錄修正版本降版邊界的租約資料列快照。沒有中間降版而重複升版時，不會再次為已對帳或新建立的資料列圍欄。降版到 `oplease02` 會保留 marker 與圍欄，並記錄該邊界；較舊程式隨後可能建立新的 `[]` 資料列或清除現有圍欄。重新升版時，會為快照後新增或變更的 `[]` 資料列補上圍欄，同時保留降版邊界時已閒置或已對帳的資料列，以及所有非空圍欄。之前 revision 沒有快照的 marker 會觸發保守的整體空列 backfill。新資料列的伺服器預設值仍是 `[]`；`oplease02` 欄位降版仍會刪除該欄位。

`spec_change_requests.target_storage` 是可為 NULL、最長 255 字元的文字欄位。對 GPU 搬移而言，`NULL` 是舊資料尚未 backfill 的狀態（不搬移的申請也會維持 NULL）；`""` 是明確的共用磁碟 sentinel，表示搬移沒有本機磁碟、也不需要目標 pool；非空值是實際選定的目標 storage。核准／backfill 與套用會在 allocation transaction 中重新驗證搬移申請。GPU 預留以 `(connection_id, node, mapping_id, mdev_profile)` 為範圍；GPU 搬移的 storage 檢查使用 exact VM 足跡，讀不到時 fail closed，不退回只有開機碟的 `maxdisk`；一般 placement 預覽仍保留既有近似語意。

## 取消元資料（`cancel01_spec_change`）

`cancel01_spec_change` 新增可為 NULL 的 `cancelled_by_id`（參照 `user.id`、`ON DELETE SET NULL` 並建立索引）、帶時區的 `cancelled_at` 與 `cancel_comment`。透過取消 API 會紀錄取消者、取消時間與取消備註，同時保留原始的 `reviewer_id` 與 `reviewed_at`；為相容舊版用戶端，`review_comment` 會被取消標記覆寫，原始審核備註因此不會保留。部分自動取消路徑可能沒有取消者，因此 `cancelled_by_id` 可為 NULL。migration 可重複執行，父版本是 `gpustor01_gpu_move_storage`。

## 套用後待開機（`specrestart01`）

`specrestart01_apply_restart_pending` 新增 `spec_change_requests.apply_restart_pending`（布林值，`NOT NULL`，伺服器預設值 `false`；既有的列補 `false`）。套用要把執行中的機器關機時，會在送出關機之前把這個欄位設成 `true` 並提交，機器成功開回來、或確認不該開（例如機器已在資源回收桶）之後、或申請被取消時清成 `false`。後端行程中斷或開機失敗後重按套用時，會以這個標記加上目前的電源狀態決定套用完要不要開機，不再只靠上一次嘗試的區域變數 `was_running`。migration 升版、降版都可以重複執行，父版本是 `oplease03_legacy_backfill`。

## 教學環境草稿請求識別（`envdraft01`）

`envdraft01_draft_request_id` 新增 `course_environments.draft_request_id`（UUID，可為 NULL）。這是編輯器替新環境產生的識別碼，重送建立草稿時會再帶同一個，讓第一次回應遺失後的重試續寫同一份草稿，而不是多建一份；主鍵仍由伺服器產生。既有的列補 `NULL`，不回填。唯一索引 `uq_course_environments_owner_draft_request` 只涵蓋未進回收桶且有識別碼的列（`draft_request_id IS NOT NULL AND trashed_at IS NULL`）的 `(owner_id, draft_request_id)`，所以回收桶裡的草稿不擋住用同一個識別碼建新的，還原時若已被新列用掉，由還原路徑拒絕。migration 升版、降版都可以重複執行，父版本是 `specrestart01`。
