import { apiDelete, apiGet, apiPost, apiPut } from "./api";

/** 資源配額：admin 管理個人配額；所有登入者可查自己的用量。 */
export const QuotasService = {
  /** 自己的配額與目前用量 */
  getMyUsage(options) {
    return apiGet("/api/v1/quotas/my-usage", options);
  },

  /** 全部配額（admin） */
  list() {
    return apiGet("/api/v1/quotas");
  },

  /** 全域預設配額：未設定個人覆寫者套用（admin） */
  getGlobal() {
    return apiGet("/api/v1/quotas/global");
  },

  /** 更新全域預設配額（partial，admin） */
  updateGlobal(body) {
    return apiPut("/api/v1/quotas/global", body);
  },

  /** AI 模型每人上限：LiteLLM 模型清單合併後台設定，回生效值（沒設定 = 20、null = 不限）（admin） */
  getAiModelLimits() {
    return apiGet("/api/v1/quotas/ai-model-limits");
  },

  /** 整批取代 AI 模型每人上限；沒列出的模型回到預設 20、user_rpm null = 不限（admin） */
  updateAiModelLimits(body) {
    return apiPut("/api/v1/quotas/ai-model-limits", body);
  },

  /** 建立個人配額覆寫。 */
  create(body) {
    return apiPost("/api/v1/quotas", body);
  },

  /** 更新配額（partial） */
  update(quotaId, body) {
    return apiPut(`/api/v1/quotas/${quotaId}`, body);
  },

  /** 刪除配額 */
  remove(quotaId) {
    return apiDelete(`/api/v1/quotas/${quotaId}`);
  },
};
