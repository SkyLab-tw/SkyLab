import { apiGet, apiPost, apiPut } from "./api";

/**
 * 後端把同一個 connect_timeout_seconds 同時當連線與接收逾時，兩者可能累加；
 * 前端逾時要比兩倍再加緩衝。表單上限是 60 秒，算出來最高 125 秒，
 * 低於 nginx /api 的 130 秒。未帶覆寫時後端用已存設定，照最大值算。
 */
const LDAP_TEST_BUFFER_MS = 5_000;
const LDAP_TEST_MAX_TIMEOUT_MS = 2 * 60_000 + LDAP_TEST_BUFFER_MS;

function ldapTestTimeoutMs(body) {
  const seconds = body?.connect_timeout_seconds;
  if (Number.isFinite(seconds) && seconds > 0) {
    return Math.min(2 * seconds * 1000 + LDAP_TEST_BUFFER_MS, LDAP_TEST_MAX_TIMEOUT_MS);
  }
  return LDAP_TEST_MAX_TIMEOUT_MS;
}

/** LDAP 連線設定（管理員）。bind_password 只在有輸入時送出（後端才會覆寫）。 */
export const LdapConfigService = {
  get() {
    return apiGet("/api/v1/admin/ldap-config");
  },

  update(body) {
    return apiPut("/api/v1/admin/ldap-config", body);
  },

  /** 測試 service bind；body 可帶未儲存的欄位覆寫（不落 DB） */
  test(body = null) {
    return apiPost("/api/v1/admin/ldap-config/test", body, {
      timeoutMs: ldapTestTimeoutMs(body),
    });
  },
};
