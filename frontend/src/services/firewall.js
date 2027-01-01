/**
 * firewall.js
 * 防火牆相關 API 封裝。
 * 端點參考：backend/app/api/routes/firewall.py
 */

import { apiDelete, apiGet, apiPatch, apiPost, apiPut, apiDeleteJson } from "./api";

/**
 * 會依序查 Cloudflare、寫 PVE 規則再經 SSH 同步 Gateway 的操作，比一般請求的
 * 15 秒寬；上限低於 nginx /api 的 130 秒，否則前端等不到後端做完就先放棄。
 */
export const FIREWALL_GATEWAY_SYNC_TIMEOUT_MS = 120_000;

/** 取得拓撲（節點 + 連線） */
export function getTopology(options) {
  return apiGet("/api/v1/firewall/topology", options);
}

/**
 * 建立連線
 * @param {{ source_vmid: number|null, target_vmid: number|null, ports: PortSpec[], direction?: string }} data
 */
export function createConnection(data) {
  return apiPost("/api/v1/firewall/connections", data, {
    timeoutMs: FIREWALL_GATEWAY_SYNC_TIMEOUT_MS,
  });
}

/**
 * 刪除連線（或特定 port）
 * @param {{ source_vmid: number|null, target_vmid: number|null, ports?: PortSpec[]|null }} data
 */
export function deleteConnection(data) {
  /* 刪入站連線也要依序清 NAT、反向代理與 DNS 並經 SSH 同步 Gateway，逾時比照發布放寬 */
  return apiDeleteJson("/api/v1/firewall/connections", data, {
    timeoutMs: FIREWALL_GATEWAY_SYNC_TIMEOUT_MS,
  });
}

/** 儲存節點佈局位置 */
export function saveLayout(nodes) {
  return apiPut("/api/v1/firewall/layout", { nodes });
}

/** 取得指定 VM 的防火牆規則 */
export function getVmRules(vmid) {
  return apiGet(`/api/v1/firewall/${vmid}/rules`);
}

/** 取得指定 VM 的防火牆選項（啟用狀態、預設策略） */
export function getVmOptions(vmid) {
  return apiGet(`/api/v1/firewall/${vmid}/options`);
}

/** 在指定 VM 上新增一條自訂防火牆規則（body: FirewallRuleCreate） */
export function createVmRule(vmid, rule) {
  return apiPost(`/api/v1/firewall/${vmid}/rules`, rule);
}

/** 更新指定 VM 的一條規則（SkyLab 受管規則不可改） */
export function updateVmRule(vmid, pos, rule) {
  return apiPut(`/api/v1/firewall/${vmid}/rules/${pos}`, rule);
}

/** 刪除指定 VM 的一條規則（SkyLab 受管規則不可刪） */
export function deleteVmRule(vmid, pos) {
  return apiDelete(`/api/v1/firewall/${vmid}/rules/${pos}`);
}

/* ── 單台 VM：迷你拓撲與對外服務 ── */

/** 以這台 VM 為中心的迷你拓撲（Internet、這台 VM、有連線的其他 VM） */
export function getVmTopology(vmid) {
  return apiGet(`/api/v1/firewall/${vmid}/topology`);
}

/**
 * 發布一條對外服務
 * @param {{ port:number, protocol?:string, mode:"domain"|"port_forward"|"firewall_only", domain?:string, enable_https?:boolean, allow_indexing?:boolean, external_port?:number }} data
 */
export function publishService(vmid, data) {
  return apiPost(`/api/v1/firewall/${vmid}/services`, data, {
    timeoutMs: FIREWALL_GATEWAY_SYNC_TIMEOUT_MS,
  });
}

/** 換掉一條服務的發布方式（current: {port, protocol}，replacement 同 publishService） */
export function replacePublishedService(vmid, current, replacement) {
  return apiPut(`/api/v1/firewall/${vmid}/services`, { current, replacement }, {
    timeoutMs: FIREWALL_GATEWAY_SYNC_TIMEOUT_MS,
  });
}

/** 切換一條對外網址是否讓搜尋引擎收錄（port 是機器內部 port；網址與 DNS 不動） */
export function setServiceIndexing(vmid, port, allowIndexing) {
  /* 切換收錄也要經 SSH 重寫 Gateway 設定，逾時比照發布放寬 */
  return apiPatch(`/api/v1/firewall/${vmid}/services/indexing`, { port, allow_indexing: allowIndexing }, {
    timeoutMs: FIREWALL_GATEWAY_SYNC_TIMEOUT_MS,
  });
}
