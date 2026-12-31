import { apiPost } from "./api";
import { browserTimeZone } from "../utils/timeZone";

export const VmRequestAvailabilityService = {
  /**
   * 預覽草稿規格的可用時段
   * @param {object} draft  { resource_type, cores, memory, disk_size?, rootfs_size?, ... }
   */
  preview(draft, options = {}) {
    return apiPost("/api/v1/vm-requests/availability", {
      ...draft,
      days: 90,
      /* 後端要以瀏覽器當地日期分日：月曆格子與送出的 start_at／end_at 都是
         以當地時區換算的，寫死台北時間時兩邊會切到不同的一天 */
      timezone: browserTimeZone(),
      detail: false,
    }, options);
  },

  windowAvailability(draft) {
    return apiPost("/api/v1/vm-requests/window-availability", draft);
  },
};
