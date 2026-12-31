import { apiDelete, apiGet, apiPost } from "./api";

const BASE = "/api/v1/recycle-bin";

/* kind 與 id 都放進網址：id 可能是 VMID 或 UUID，保險起見一律編碼 */
function itemPath(kind, id) {
  return `${BASE}/${encodeURIComponent(kind)}/${encodeURIComponent(String(id))}`;
}

/**
 * 資源回收桶：使用者按「刪除」的東西先移到這裡，保留 retention_days 天後自動永久刪除。
 * 一般使用者只看得到自己刪的；管理員看得到全部（can_see_all，項目多帶刪除者）。
 */
export const RecycleBinService = {
  /** { items: [{ kind, id, name, detail, trashed_at, expires_at, trashed_by_name, trashed_by_email }], retention_days, can_see_all } */
  list() {
    return apiGet(BASE);
  },

  /**
   * 放回原本的功能；放不回去（例如名稱已被新的東西用掉）時後端回 4xx 與原因。
   * 成功回 { message, notice }：notice 平常是 null；還原成功但使用者還有事要處理時是一句
   * 要顯示給他看的話（機器已到期或快到期，不申請延期會被永久刪除），已依介面語言翻好
   */
  restore(kind, id) {
    return apiPost(`${itemPath(kind, id)}/restore`, {});
  },

  /** 永久刪除，不能復原 */
  purge(kind, id) {
    return apiDelete(itemPath(kind, id));
  },
};
