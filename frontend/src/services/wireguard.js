import { apiDelete, apiGet, apiPost, apiPut } from "./api";

/** 啟用、中斷、撤銷都要等後端用 SSH 改 Gateway 的設定，比一般請求的 15 秒寬 */
export const WIREGUARD_GATEWAY_TIMEOUT_MS = 45_000;
const gateway = { timeoutMs: WIREGUARD_GATEWAY_TIMEOUT_MS };

/**
 * 不裝連線 App、把設定檔匯入自己的 WireGuard：每人一份。
 * 金鑰在瀏覽器（或使用者自己的 WireGuard）產生，送出去的只有公鑰。
 */
export const WireGuardService = {
  /** 有沒有設定檔、現在是否啟用中、能連到哪些機器 */
  getManualConfig(options) {
    return apiGet("/api/v1/wireguard/manual-config", options);
  },

  /** 註冊（或換掉）公鑰並啟用；回應是組設定檔要的內容（不含私鑰） */
  registerManualConfig(publicKey) {
    return apiPut("/api/v1/wireguard/manual-config", { public_key: publicKey }, gateway);
  },

  /**
   * 用已經註冊的公鑰啟用或延長；設定檔不變。回應的 config_outdated 為 true 時，
   * 表示管理員在發檔之後改過連線設定，使用者手上的檔案要重新產生
   */
  activateManualConfig() {
    return apiPost("/api/v1/wireguard/manual-config/activate", undefined, gateway);
  },

  /** 立刻中斷；之後還能再啟用 */
  deactivateManualConfig() {
    return apiPost("/api/v1/wireguard/manual-config/deactivate", undefined, gateway);
  },

  /** 撤銷設定檔；下載過的檔案從此不能用 */
  removeManualConfig() {
    return apiDelete("/api/v1/wireguard/manual-config", gateway);
  },
};
