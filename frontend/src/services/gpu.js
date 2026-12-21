import { apiDelete, apiGet } from "./api";

export const GpuService = {
  /**
   * 取得可用 GPU 選項（node = 範本所在節點，只回同一 PVE 叢集的 GPU）。
   * openEnded：無期限的申請只有開始時間，後端從開始時間起一直算到之後的預約。
   */
  listOptions(params) {
    const query = new URLSearchParams();
    if (params?.startAt) query.set("start_at", params.startAt);
    if (params?.endAt)   query.set("end_at",   params.endAt);
    if (params?.openEnded) query.set("open_ended", "true");
    if (params?.node)    query.set("node",     params.node);
    const qs = query.toString();
    return apiGet(`/api/v1/gpu/options${qs ? `?${qs}` : ""}`);
  },

  /** 取得所有 GPU mapping (含使用狀態) */
  listMappings() {
    return apiGet("/api/v1/gpu/mappings");
  },

  /** 刪除 mapping；node 用來明確指定 mapping 所屬的 PVE 連線。 */
  deleteMapping(mappingId, node) {
    const query = node ? `?node=${encodeURIComponent(node)}` : "";
    return apiDelete(
      `/api/v1/gpu/mappings/${encodeURIComponent(mappingId)}${query}`,
    );
  },
};
