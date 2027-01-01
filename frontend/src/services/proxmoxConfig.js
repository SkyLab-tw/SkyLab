import { apiDelete, apiGet, apiPost, apiPut } from "./api";

/** PVE 連線操作的最小前端逾時：比照初始化精靈的 90 秒，讓後端依連線
 * 的 api_timeout 查詢 PVE 時，前端不會在 15 秒的一般逾時就先中止。 */
export const PROXMOX_CONNECTION_TIMEOUT_MS = 90_000;
/** 後端 schema 的 api_timeout 預設與上限（秒） */
const DEFAULT_API_TIMEOUT_SECONDS = 30;
const MAX_API_TIMEOUT_SECONDS = 300;
/** 後端逾時之外再留一筆整體緩衝，給連線建立重試與資料庫寫入 */
const PROXMOX_TIMEOUT_BUFFER_MS = 30_000;

function apiTimeoutSeconds(apiTimeout) {
  if (!Number.isFinite(apiTimeout) || apiTimeout <= 0) {
    return DEFAULT_API_TIMEOUT_SECONDS;
  }
  return Math.min(Math.max(apiTimeout, 1), MAX_API_TIMEOUT_SECONDS);
}

function nodeCountForSync(nodeCount) {
  return Number.isFinite(nodeCount) && nodeCount > 0 ? Math.floor(nodeCount) : 1;
}

/**
 * 依後端會依序做的 PVE 請求數估算前端逾時：每次請求最久 api_timeout 秒，
 * 再加一筆整體緩衝；未帶連線資訊時至少用上面的最小逾時。
 * 呼叫端明確給 timeoutMs 時照用，不再重算。
 * 估算超過 nginx 代理的 130 秒時，代理會先中止並回 504，頁面把 504 當逾時處理。
 */
function proxmoxTimeoutMs({ timeoutMs, apiTimeout, requestCount }) {
  if (Number.isFinite(timeoutMs) && timeoutMs > 0) return timeoutMs;
  const estimated =
    requestCount * apiTimeoutSeconds(apiTimeout) * 1000 + PROXMOX_TIMEOUT_BUFFER_MS;
  return Math.max(PROXMOX_CONNECTION_TIMEOUT_MS, estimated);
}

export const ProxmoxConfigService = {
  /** 連線列表（多 PVE 入口） */
  listConnections() {
    return apiGet("/api/v1/proxmox-config/connections");
  },

  /**
   * 新增連線。
   * 連線層：name / host / port / user / password / verify_ssl / ca_cert / api_timeout
   * 該叢集自身：pool_name / iso_storage / backup_storage / task_check_interval /
   *             gateway_ip / default_node
   * 其他：enabled / is_default
   */
  createConnection(body) {
    return apiPost("/api/v1/proxmox-config/connections", body);
  },

  /** 更新連線（password 為 null 表示不更新） */
  updateConnection(connectionId, body) {
    return apiPut(`/api/v1/proxmox-config/connections/${connectionId}`, body);
  },

  /** 刪除連線（其節點與 Storage 記錄一併移除）；force=true 只在 PVE 永久連不上（後端回 503）時使用。
   * options 可帶 apiTimeout（秒）或連線物件的 api_timeout，讓前端逾時跟著該連線的後端逾時走。 */
  deleteConnection(connectionId, options = {}) {
    const { force = false } = options;
    return apiDelete(
      `/api/v1/proxmox-config/connections/${connectionId}${force ? "?force=true" : ""}`,
      {
        timeoutMs: proxmoxTimeoutMs({
          timeoutMs: options.timeoutMs,
          apiTimeout: options.apiTimeout ?? options.api_timeout,
          requestCount: 1,
        }),
      },
    );
  },

  /** 測試指定連線；options 可帶 apiTimeout（秒）或連線物件的 api_timeout */
  testConnectionById(connectionId, options = {}) {
    return apiPost(`/api/v1/proxmox-config/connections/${connectionId}/test`, {}, {
      timeoutMs: proxmoxTimeoutMs({
        timeoutMs: options.timeoutMs,
        apiTimeout: options.apiTimeout ?? options.api_timeout,
        requestCount: 1,
      }),
    });
  },

  /** 同步指定連線的節點與 Storage；後端會先查叢集節點，再逐節點查 Storage，
   * options 可帶 apiTimeout／nodeCount（或連線物件的 api_timeout／node_count）估算總逾時。 */
  syncConnection(connectionId, options = {}) {
    return apiPost(`/api/v1/proxmox-config/connections/${connectionId}/sync`, {}, {
      timeoutMs: proxmoxTimeoutMs({
        timeoutMs: options.timeoutMs,
        apiTimeout: options.apiTimeout ?? options.api_timeout,
        requestCount: nodeCountForSync(options.nodeCount ?? options.node_count) + 1,
      }),
    });
  },

  /** 取得放置與排程策略（PVE 連線本身見 connections） */
  getConfig() {
    return apiGet("/api/v1/proxmox-config/");
  },

  /** 更新放置與排程策略（部分更新，只送要改的欄位） */
  updateConfig(body) {
    return apiPut("/api/v1/proxmox-config/", body);
  },

  /** 節點列表 */
  getNodes() {
    return apiGet("/api/v1/proxmox-config/nodes");
  },

  /** 更新節點（host / port / priority） */
  updateNode(nodeId, body) {
    return apiPut(`/api/v1/proxmox-config/nodes/${nodeId}`, body);
  },

  /** 重設節點的 pinned SSH host key（節點重灌後 host key 變更時使用） */
  resetNodeHostKey(nodeId) {
    return apiPost(`/api/v1/proxmox-config/nodes/${nodeId}/reset-host-key`);
  },

  /**
   * Storage 列表。共享 Storage 是叢集共用同一份實體儲存，每個連線只回一筆，
   * 涵蓋的節點在 node_names；非共享（local / local-lvm）仍逐節點列出。
   */
  getStorages() {
    return apiGet("/api/v1/proxmox-config/storages");
  },

  /** 更新 Storage（enabled / speed_tier / user_priority；共享者整組套用） */
  updateStorage(storageId, body) {
    return apiPut(`/api/v1/proxmox-config/storages/${storageId}`, body);
  },
};
