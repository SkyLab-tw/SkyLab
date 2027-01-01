import { apiGet, apiPost, apiPut } from "./api";

/** 誤判解除要等後端刪完存證快照才回應，磁碟較大的機器可能超過一般逾時 */
export const DISMISS_TIMEOUT_MS = 120_000;

/** 反挖礦事件（管理員）：清單、停權、誤判解除（可一併加入豁免）、豁免名單。 */
export const MiningIncidentsService = {
  /** 事件列表（status: detected|suspended|banned|dismissed；不帶 = 全部） */
  list({ status, limit = 200 } = {}) {
    const q = new URLSearchParams();
    if (status) q.set("status", status);
    q.set("limit", String(limit));
    return apiGet(`/api/v1/mining-incidents?${q.toString()}`);
  },

  /** 確認挖礦 → 停權帳號（VM 維持暫停留證） */
  ban(incidentId) {
    return apiPost(`/api/v1/mining-incidents/${incidentId}/ban`, {});
  },

  /** 判定誤判 → 恢復 VM；exempt=true 一併加入豁免 */
  dismiss(incidentId, { exempt = false, note = null } = {}) {
    return apiPost(
      `/api/v1/mining-incidents/${incidentId}/dismiss`,
      { exempt, note },
      { timeoutMs: DISMISS_TIMEOUT_MS },
    );
  },

  /** 目前在挖礦偵測豁免名單的機器（{ vmid, exempt: true }） */
  listExemptions() {
    return apiGet("/api/v1/mining-incidents/exemptions");
  },

  /** 設定／解除某台機器的挖礦偵測豁免 */
  setExemption(vmid, exempt) {
    return apiPut(`/api/v1/mining-incidents/exemptions/${vmid}`, { exempt });
  },
};
