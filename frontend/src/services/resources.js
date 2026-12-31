import { apiDelete, apiDeleteJson, apiGet, apiGetBlob, apiPost, apiPut } from "./api";
import { joinClauses } from "../utils/joinList";

/** 會同步等 PVE 任務結束的請求（電源、快照、憑證、放大磁碟、批次操作）：
 * 後端在租約內逐台等任務，15 秒預設逾時會在操作還沒做完時先中止等待，
 * 放寬到略低於代理的 130 秒上限 */
export const PVE_TASK_TIMEOUT_MS = 120_000;
const pveTask = { timeoutMs: PVE_TASK_TIMEOUT_MS };

/** 重設登入密碼：執行中的 VM 要等 PVE 的重開機任務結束，租約等待上限是 300 秒，
 * 15 秒預設與 120 秒的一般 PVE 任務上限都會在還沒做完時先中止等待。
 * 單獨放寬到 320 秒（300 秒上限＋取得租約與回應的餘裕）；萬一仍逾時，
 * 呼叫端以警告提示「仍在套用」並重抓憑證，不說成失敗 */
export const RESET_PASSWORD_TIMEOUT_MS = 320_000;
const resetPasswordTimeout = { timeoutMs: RESET_PASSWORD_TIMEOUT_MS };

/** 每批台數：10 台 LXC 開機（含補金鑰／密碼／防火牆）遠低於代理逾時 */
export const BATCH_CHUNK_SIZE = 10;

/** 關機一批只送一台：要等客體真的關好才算完（約 60 秒上限），
 * 一批多台會在後端逐台等到超過前端 120 秒逾時與代理 130 秒上限，
 * 整批被誤報失敗。台數仍照序送，只是每台分開計時。 */
export const SHUTDOWN_BATCH_CHUNK_SIZE = 1;

/**
 * 把批次逐台結果分成成功、真正失敗、結果未知三類的 vmid。
 * 結果未知只來自逾時等「不知道後端有沒有做完」的情況：不算失敗，
 * 也不保留勾選（後端仍在執行，重送會重複執行），呼叫端要重抓狀態確認。
 */
export function partitionBatchResults(results) {
  const succeeded = [];
  const failed = [];
  const unknown = [];
  for (const item of results ?? []) {
    if (item?.success) succeeded.push(item.vmid);
    else if (item?.unknown) unknown.push(item.vmid);
    else failed.push(item.vmid);
  }
  return { succeeded, failed, unknown };
}

/**
 * 批次結果的台數。`failed` 只算真正失敗的：batchActionInChunks 的 failed
 * 把結果未知的也算進去，有逐台結果時以逐台結果為準，否則用 failed 扣掉 unknown。
 */
export function batchOutcomeCounts(res) {
  const results = Array.isArray(res?.results) && res.results.length ? res.results : null;
  if (results) {
    const partition = partitionBatchResults(results);
    return {
      succeeded: partition.succeeded.length,
      failed: partition.failed.length,
      unknown: partition.unknown.length,
    };
  }
  const succeeded = res?.succeeded ?? 0;
  const unknown = res?.unknown ?? 0;
  return { succeeded, failed: Math.max(0, (res?.failed ?? 0) - unknown), unknown };
}

/**
 * 結果未知的警告文案（批次電源操作的四個呼叫端共用）：接在呼叫端自己的
 * 基本提示後面，說明這幾台仍在處理、狀態會自動更新；沒有未知時回傳原提示。
 */
export function withBatchUnknownNotice(t, baseMessage, unknown) {
  if (!unknown) return baseMessage;
  return joinClauses([
    baseMessage,
    t("BatchResult.unknownStillProcessing", { ns: "common", count: unknown }),
  ]);
}

export const ResourcesService = {
  /** 克隆機來源範本的使用手冊（資源擁有者即可，不受範本可見範圍影響） */
  getTemplateManual(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/template-manual`);
  },

  /** 下載來源範本手冊（回傳 Blob，配 downloadBlob 使用） */
  downloadTemplateManual(vmid, attachmentId) {
    return apiGetBlob(
      `/api/v1/resources/${vmid}/template-manual/${attachmentId}/download`,
    );
  },

  /** 取得我的資源列表 */
  list(options) {
    return apiGet("/api/v1/resources/my", options);
  },

  /** 取得單一資源 */
  get(vmid) {
    return apiGet(`/api/v1/resources/${vmid}`);
  },

  /** 取得所有資源列表（管理員） */
  listAll(options) {
    return apiGet("/api/v1/resources/", options);
  },

  /** 啟動 */
  start(vmid) {
    return apiPost(`/api/v1/resources/${vmid}/start`, {}, pveTask);
  },

  /** 強制停止 */
  stop(vmid) {
    return apiPost(`/api/v1/resources/${vmid}/stop`, {}, pveTask);
  },

  /** 正常關機 */
  shutdown(vmid) {
    return apiPost(`/api/v1/resources/${vmid}/shutdown`, {}, pveTask);
  },

  /** 重新啟動 */
  reboot(vmid) {
    return apiPost(`/api/v1/resources/${vmid}/reboot`, {}, pveTask);
  },

  /** 強制重置 */
  reset(vmid) {
    return apiPost(`/api/v1/resources/${vmid}/reset`, {}, pveTask);
  },

  /** 刪除（非同步，返回 202） */
  delete(vmid) {
    return apiDelete(`/api/v1/resources/${vmid}`);
  },

  /** 批次操作（action: start|stop|shutdown|reboot|reset|delete）→ { succeeded, failed } */
  batchAction(vmids, action) {
    return apiPost("/api/v1/resources/batch", { vmids, action }, pveTask);
  },

  /**
   * 分批送出的批次操作，回傳合併後的 { total, succeeded, failed, results }。
   *
   * 後端一次最多收 100 台，而且在同一個請求裡逐台開機（LXC 還要補金鑰、
   * 密碼與防火牆），整班一起送會撞到代理的 130 秒逾時。拆小批依序送，
   * 某一批請求失敗只記成那批失敗，其餘照送。
   */
  async batchActionInChunks(
    vmids,
    action,
    {
      chunkSize = action === "shutdown" ? SHUTDOWN_BATCH_CHUNK_SIZE : BATCH_CHUNK_SIZE,
      onProgress,
    } = {},
  ) {
    const results = [];
    for (let index = 0; index < vmids.length; index += chunkSize) {
      const chunk = vmids.slice(index, index + chunkSize);
      try {
        const response = await ResourcesService.batchAction(chunk, action);
        results.push(...(response?.results ?? []));
      } catch (error) {
        const message = error?.message ?? "Request failed";
        /* 逾時只代表瀏覽器等不及，後端同步路由仍會跑完：標成結果未知，
         * 不要和真的失敗混為一談（failed 仍計入，避免呼叫端誤報全部成功） */
        const unknown = error?.timeout === true || error?.status === 408;
        results.push(
          ...chunk.map((vmid) => ({ vmid, success: false, message, ...(unknown ? { unknown: true } : {}) })),
        );
      }
      onProgress?.({ done: Math.min(index + chunkSize, vmids.length), total: vmids.length });
    }
    const succeeded = results.filter((item) => item.success).length;
    const unknown = results.filter((item) => item.unknown).length;
    return { total: results.length, succeeded, failed: results.length - succeeded, unknown, results };
  },

  /** 本人所有執行中機器的練習階段狀態（一次取回） */
  mySessionStatuses() {
    return apiGet("/api/v1/resources/my/session-status");
  },

  /** 延長練習階段 → { vmid, auto_stop_at, extended_minutes } */
  extendSession(vmid) {
    return apiPost(`/api/v1/resources/${vmid}/extend-session`, {});
  },

  /** 平台提供的 LXC 作業系統映像清單 */
  listLxcOsImages() {
    return apiGet("/api/v1/lxc/templates");
  },

  /** 平台提供的 VM 作業系統範本清單 */
  listVmOsTemplates() {
    return apiGet("/api/v1/vm/templates");
  },

  /** 取得 VNC 控制台資訊（QEMU VM） */
  getConsole(vmid) {
    return apiGet(`/api/v1/vm/${vmid}/console`);
  },

  /** 取得 SSH 金鑰（含私鑰與系統代發密碼的明文）；signal 讓離頁時能真的中止請求 */
  getSshKey(vmid, { signal } = {}) {
    return apiGet(`/api/v1/resources/${vmid}/ssh-key`, { signal });
  },

  /* ── 詳情頁端點（resource_details.py） ── */

  /** 即時狀態（CPU/記憶體/磁碟/網路目前值） */
  getCurrentStats(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/current-stats`);
  },

  /** RRD 歷史趨勢（timeframe: hour|day|week） */
  getStats(vmid, timeframe = "hour") {
    return apiGet(`/api/v1/resources/${vmid}/stats?timeframe=${timeframe}`);
  },

  /**
   * 這台機器當下能否使用快照 → { available, reason }
   * （reason: "unsupported"＝磁碟所在 storage 不支援、"unknown"＝查不到；可用時為 null）。
   * 不可用時整組快照功能（含一鍵重置、初始快照）都要藏起來，後端也會拒絕這些操作。
   */
  getSnapshotCapability(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/snapshot-capability`);
  },

  /** 快照列表 */
  listSnapshots(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/snapshots`);
  },

  /** 建立快照（body: { snapname, description, vmstate }） */
  createSnapshot(vmid, body) {
    return apiPost(`/api/v1/resources/${vmid}/snapshots`, body, pveTask);
  },

  /** 刪除快照 */
  deleteSnapshot(vmid, snapname) {
    return apiDelete(
      `/api/v1/resources/${vmid}/snapshots/${encodeURIComponent(snapname)}`,
      pveTask,
    );
  },

  /** 還原到指定快照 */
  rollbackSnapshot(vmid, snapname) {
    return apiPost(
      `/api/v1/resources/${vmid}/snapshots/${encodeURIComponent(snapname)}/rollback`,
      {},
      pveTask,
    );
  },

  /** 管理員直改規格（body: { cores, memory, requested_disk? }；disk_size 已停用） */
  updateSpecDirect(vmid, body) {
    return apiPut(`/api/v1/resources/${vmid}/spec/direct`, body, pveTask);
  },

  /**
   * 管理員直接改到期日，不經審核（body: { expiry_date, timezone }；expiry_date 為 null＝無期限，欄位一定要帶；
   * timezone 是管理員瀏覽器的 IANA 時區，日期以他當地的那一天計，不帶時後端以 UTC 計）
   */
  updateExpiryDirect(vmid, body) {
    return apiPut(`/api/v1/resources/${vmid}/expiry/direct`, body);
  },

  /** 一鍵重置到初始快照（202，背景任務） */
  resetToInit(vmid) {
    return apiPost(`/api/v1/resources/${vmid}/reset-to-init`, {});
  },

  /** 建立初始快照（教師/管理員） */
  createInitSnapshot(vmid) {
    return apiPost(`/api/v1/resources/${vmid}/init-snapshot`, {}, pveTask);
  },

  /* ── 備份（快照不能用的機器以備份當還原點；備份與還原都是背景任務） ── */

  /**
   * 這台機器能否使用備份 → { available, reason, requires_shutdown, max_count }
   * （reason: "not_configured"＝所屬叢集沒設備份 storage、"storage_unavailable"、"unknown"；
   * requires_shutdown＝備份期間機器會先關機；max_count＝可保留份數，null 表示不限）。
   */
  getBackupCapability(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/backup-capability`);
  },

  /** 備份列表 → [{ volid, created_at, size, description }]（只含 SkyLab 為這台機器建立的備份） */
  listBackups(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/backups`);
  },

  /** 建立備份（202，背景任務；body: { description? }）→ { message, task_id } */
  createBackup(vmid, body = {}) {
    return apiPost(`/api/v1/resources/${vmid}/backups`, body);
  },

  /** 以備份還原整台機器（202，背景任務）→ { message, task_id } */
  restoreBackup(vmid, volid) {
    return apiPost(`/api/v1/resources/${vmid}/backups/restore`, { volid });
  },

  /** 刪除備份；volid 含斜線與冒號，放 query 而不是路徑 */
  deleteBackup(vmid, volid) {
    return apiDelete(
      `/api/v1/resources/${vmid}/backups?volid=${encodeURIComponent(volid)}`,
    );
  },

  /* ── 進階設定端點（resource_settings.py） ── */

  /** 規格摘要 → { cpu_cores, memory_mb, disk_gb, resource_type } */
  getSpecs(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/specs`);
  },

  /** 開機選項 → { boot_order, boot_devices, cdrom_iso, ... }（onboot 由後端隨開關機自動對齊，不在此） */
  getBootOptions(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/boot-options`);
  },

  /** 更新開機選項（body: { boot_order?, cdrom_iso?, eject_cdrom? }） */
  updateBootOptions(vmid, body) {
    return apiPut(`/api/v1/resources/${vmid}/boot-options`, body);
  },

  /** 可掛載的 ISO 映像清單 */
  listIsoImages(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/iso-images`);
  },

  /**
   * 目前掛的顯卡 → { data: [{ slot, mapping_id, mdev_profile, model, profile_name, vram_mb }],
   * node, adjustable, locked_reason }（locked_reason 是代碼：lxc｜template｜fixed_spec｜not_registered，可調整時為 null）
   */
  getGpus(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/gpus`);
  },

  /**
   * 可選的顯卡 → { data: [VmGpuOption], current_node }；每張多帶 selectable、blocked_reason（後端已在地化的句子）、
   * needs_move、target_node、node_free。mode：replace＝換成這一張、add＝目前的再加這一張；不給時不帶查詢字串（後端預設 replace）
   */
  getGpuOptions(vmid, { mode } = {}) {
    const query = mode ? `?mode=${encodeURIComponent(mode)}` : "";
    return apiGet(`/api/v1/resources/${vmid}/gpu-options${query}`);
  },

  /**
   * 管理員直接調整顯卡（gpus：調整後完整的清單 [{ mapping_id, mdev_profile }]，空清單＝全部拔掉；
   * expected：送出時畫面上的那份清單，後端和 PVE 現況比對，不同就回 409）
   * → 202 { message, task_id, request }，request 是那張 direct 的顯卡申請
   */
  setGpus(vmid, gpus, expected) {
    return apiPut(`/api/v1/resources/${vmid}/gpus`, { gpus, expected });
  },

  /** 登入憑證狀態（使用者、授權公鑰、是否需執行中） */
  getCredentials(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/credentials`);
  },

  /** 重設登入密碼（password 留空由系統產生）→ { password, applied_immediately, rebooting, message }；執行中的 VM 會自動重新開機套用 */
  resetPassword(vmid, password) {
    return apiPost(
      `/api/v1/resources/${vmid}/credentials/reset-password`,
      {
        password: password || null,
      },
      resetPasswordTimeout,
    );
  },

  /** 重新產生平台 SSH 金鑰 → { ssh_public_key, ssh_private_key, ... } */
  regenerateSshKey(vmid) {
    return apiPost(`/api/v1/resources/${vmid}/credentials/regenerate-ssh-key`, {}, pveTask);
  },

  /** 匯入自己的公鑰 */
  addAuthorizedKey(vmid, publicKey) {
    return apiPost(
      `/api/v1/resources/${vmid}/credentials/authorized-keys`,
      {
        public_key: publicKey,
      },
      pveTask,
    );
  },

  /** 移除一把授權公鑰（平台金鑰不可移除） */
  removeAuthorizedKey(vmid, publicKey) {
    return apiDeleteJson(
      `/api/v1/resources/${vmid}/credentials/authorized-keys`,
      {
        public_key: publicKey,
      },
      pveTask,
    );
  },

  /** 共享名單 */
  listShares(vmid) {
    return apiGet(`/api/v1/resources/${vmid}/shares`);
  },

  /** 用信箱把機器共享給另一位使用者 */
  addShare(vmid, email) {
    return apiPost(`/api/v1/resources/${vmid}/shares`, { email });
  },

  /** 撤銷一筆共享 */
  removeShare(vmid, shareId) {
    return apiDelete(`/api/v1/resources/${vmid}/shares/${shareId}`);
  },

  /** 把機器轉移給另一位使用者（keepAccess 保留自己在共享名單） */
  transferOwnership(vmid, email, keepAccess = false) {
    return apiPost(`/api/v1/resources/${vmid}/transfer`, {
      email,
      keep_access: keepAccess,
    });
  },
};
