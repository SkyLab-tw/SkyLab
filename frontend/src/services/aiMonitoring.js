import { apiGet, apiGetBlob } from "./api";
import { browserTimeZone } from "../utils/timeZone";

const BASE = "/api/v1/ai-api/monitoring";

function buildRange(q, params) {
  if (params?.startDate) q.set("start_date", params.startDate);
  if (params?.endDate)   q.set("end_date",   params.endDate);
}

export const AiMonitoringService = {
  /** 用量、錯誤與模型聚合趨勢 */
  overview(params) {
    const q = new URLSearchParams();
    buildRange(q, params);
    if (params?.bucket) q.set("bucket", params.bucket);
    if (params?.compare != null) q.set("compare", String(params.compare));
    if (params?.source) q.set("source", params.source);
    /* day／hour bucket 以瀏覽器時區切日，否則 00:00–08:00 的呼叫會被算到前一天 */
    const tz = params?.tz ?? browserTimeZone();
    if (tz) q.set("tz", tz);
    const qs = q.toString();
    return apiGet(`${BASE}/overview${qs ? `?${qs}` : ""}`);
  },

  /** Proxy 呼叫清單 */
  listProxyCalls(params) {
    const q = new URLSearchParams();
    buildRange(q, params);
    if (params?.userId)     q.set("user_id",    params.userId);
    if (params?.modelName)  q.set("model_name", params.modelName);
    if (params?.status)     q.set("status",     params.status);
    if (params?.skip != null)  q.set("skip",  String(params.skip));
    if (params?.limit != null) q.set("limit", String(params.limit));
    const qs = q.toString();
    return apiGet(`${BASE}/api-calls${qs ? `?${qs}` : ""}`);
  },

  /** Template 呼叫清單 */
  listTemplateCalls(params) {
    const q = new URLSearchParams();
    buildRange(q, params);
    if (params?.userId)     q.set("user_id",    params.userId);
    if (params?.callType)   q.set("call_type",  params.callType);
    if (params?.preset)     q.set("preset",     params.preset);
    if (params?.modelName)  q.set("model_name", params.modelName);
    if (params?.status)    q.set("status",    params.status);
    if (params?.skip != null)  q.set("skip",  String(params.skip));
    if (params?.limit != null) q.set("limit", String(params.limit));
    const qs = q.toString();
    return apiGet(`${BASE}/template-calls${qs ? `?${qs}` : ""}`);
  },

  /** 使用者用量彙總 */
  listUsersUsage(params) {
    const q = new URLSearchParams();
    buildRange(q, params);
    if (params?.skip != null)  q.set("skip",  String(params.skip));
    if (params?.limit != null) q.set("limit", String(params.limit));
    if (params?.source) q.set("source", params.source);
    const qs = q.toString();
    return apiGet(`${BASE}/users${qs ? `?${qs}` : ""}`);
  },

  /** LiteLLM gateway 與目前模型健康摘要（Admin only） */
  runtime() {
    return apiGet(`${BASE}/litellm-runtime`);
  },

  /** AI 使用量 CSV 匯出（回傳 Blob，呼叫端負責下載） */
  exportCsv(params) {
    const q = new URLSearchParams();
    buildRange(q, params);
    if (params?.source) q.set("source", params.source);
    if (params?.status) q.set("status", params.status);
    if (params?.modelName) q.set("model_name", params.modelName);
    if (params?.callType) q.set("call_type", params.callType);
    if (params?.userId) q.set("user_id", params.userId);
    const qs = q.toString();
    return apiGetBlob(`${BASE}/export${qs ? `?${qs}` : ""}`);
  },
};
