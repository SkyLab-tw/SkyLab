import { apiGet, apiPost } from "./api";

/** 重新同步要依序經 SSH 重寫 Gateway 的兩份 nginx 設定並重載，
 * 15 秒預設逾時會在後端還沒同步完時先中止等待，放寬到略低於代理的 130 秒上限 */
export const REVERSE_PROXY_SYNC_TIMEOUT_MS = 120_000;

export const ReverseProxyService = {
  /** 建立規則前的環境檢查（gateway / cloudflare / 可用 zones） */
  setupContext() {
    return apiGet("/api/v1/reverse-proxy/setup-context");
  },

  /** Admin: 重新同步所有規則到 Gateway */
  syncRules() {
    return apiPost("/api/v1/reverse-proxy/rules/sync", {}, {
      timeoutMs: REVERSE_PROXY_SYNC_TIMEOUT_MS,
    });
  },

  /**
   * 網域是否可用（同時查本系統紀錄與 Cloudflare 既有紀錄）
   * → { domain, available, reason: system|external|invalid|no_zone|unverified|null, message }
   */
  checkDomainAvailability(domain, excludeRuleId) {
    const query = new URLSearchParams({ domain });
    if (excludeRuleId) query.set("exclude_rule_id", excludeRuleId);
    return apiGet(`/api/v1/reverse-proxy/domain-availability?${query.toString()}`);
  },
};
