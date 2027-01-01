import { apiDelete, apiGet, apiPatch, apiPost, apiPut } from "./api";

const BASE = "/api/v1/users";

const PAGE_SIZE = 200;
const MAX_PAGES = 25; // 上限保護：最多載入 5000 位使用者

export const UsersService = {
  getRegistrationPolicy() {
    return apiGet(`${BASE}/registration-policy`);
  },

  saveRegistrationPolicy(payload) {
    return apiPut(`${BASE}/registration-policy`, payload);
  },

  listPendingRegistrations() {
    return apiGet(`${BASE}/pending-registrations`);
  },

  reviewRegistration(userId, approve) {
    return apiPost(`${BASE}/${userId}/registration/${approve ? "approve" : "reject"}`, {});
  },
  list({ skip = 0, limit = 100 } = {}) {
    return apiGet(`${BASE}/?skip=${skip}&limit=${limit}`);
  },

  /**
   * 逐頁取回全部使用者（供前端搜尋／選單用，避免只拿到第一頁）。
   * 回傳 { data, count, truncated }：count 是後端回報的總筆數。
   * 抓滿上限還沒看到結尾（最後一頁仍是滿頁、或後端 count 還沒到）時
   * truncated 為 true，data 仍是已抓到的清單：照常顯示並在頁面上提示不完整，
   * 不要整頁失敗；一般的網路錯誤照舊往外拋。
   */
  async listAll() {
    const all = [];
    let total = null;
    for (let page = 0; page < MAX_PAGES; page += 1) {
      const res = await UsersService.list({
        skip: page * PAGE_SIZE,
        limit: PAGE_SIZE,
      });
      const batch = res?.data ?? [];
      all.push(...batch);
      if (typeof res?.count === "number") total = res.count;
      if (batch.length < PAGE_SIZE) return { data: all, count: total ?? all.length, truncated: false };
      if (total !== null && all.length >= total) return { data: all, count: total, truncated: false };
    }
    return { data: all, count: total ?? all.length, truncated: true };
  },

  create(payload) {
    return apiPost(`${BASE}/`, payload);
  },

  update(userId, payload) {
    return apiPatch(`${BASE}/${userId}`, payload);
  },

  delete(userId) {
    return apiDelete(`${BASE}/${userId}`);
  },

  /** 管理員解除某使用者的兩步驟驗證（手機遺失救援；對方需重新登入） */
  resetTotp(userId) {
    return apiDelete(`${BASE}/${userId}/totp`);
  },
};
