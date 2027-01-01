import { apiGet } from "./api";
import { wsBaseUrl } from "../utils/wsUrl";
import { connectReconnectingWebSocket } from "../utils/reconnectingWebSocket";
import i18n from "../i18n";

export const JobsService = {
  /** 列出統一背景任務,支援篩選 */
  list(params) {
    const q = new URLSearchParams();
    if (params?.kinds?.length)    q.set("kinds",        params.kinds.join(","));
    if (params?.statuses?.length) q.set("statuses",     params.statuses.join(","));
    if (params?.activeOnly)       q.set("active_only",  "true");
    if (params?.limit != null)    q.set("limit",        String(params.limit));
    if (params?.offset != null)   q.set("offset",       String(params.offset));
    if (params?.historyDays)      q.set("history_days", String(params.historyDays));
    const qs = q.toString();
    return apiGet(`/api/v1/jobs/${qs ? `?${qs}` : ""}`);
  },

  /** 取得單一 Job 詳情 (id 格式: <kind>:<source_id>) */
  detail(jobId) {
    return apiGet(`/api/v1/jobs/${encodeURIComponent(jobId)}`);
  },
};

/**
 * 建立 /ws/jobs 即時推送連線，每次收到後端 snapshot 時呼叫 onSnapshot。
 * 斷線後以指數退避自動重連（5 秒起、最長 60 秒，連上後重置），後端重啟時
 * 不會讓所有分頁每 5 秒一起撞過來。回傳中止函式（供 useEffect cleanup 用）。
 *
 * @param {string | (() => string | null)} token access token，或每次連線時取得
 *   最新 token 的函式（token 會被 refresh 換掉，重連時要用新的才過得了認證）。
 * @param {(snapshot: object) => void} onSnapshot
 * @param {{ onStatusChange?: (connected: boolean) => void }} [options]
 *   連線狀態變化時通知（呼叫端可在 WS 正常時停掉 REST 輪詢）。
 */
export function connectJobsWebSocket(token, onSnapshot, { onStatusChange } = {}) {
  const resolveUrl = () => {
    const value = typeof token === "function" ? token() : token;
    if (!value) return null;
    /* 瀏覽器的 WebSocket 不能自訂 Accept-Language 標頭；把使用者選的
       介面語言帶在網址上，後端才會用它產生提醒文字，而不是瀏覽器語言 */
    return `${wsBaseUrl()}/ws/jobs?token=${encodeURIComponent(value)}&lang=${encodeURIComponent(i18n.language ?? "zh-TW")}`;
  };

  let stopCurrent = null;
  const start = () => {
    stopCurrent = connectReconnectingWebSocket(resolveUrl, {
      retryPolicyClose: true,
      onOpen: () => onStatusChange?.(true),
      onClose: () => onStatusChange?.(false),
      onMessage: (event) => {
        try { onSnapshot(JSON.parse(event.data)); } catch { /* Ignore invalid JSON. */ }
      },
    });
  };
  start();

  /* 已連上的連線不會自己帶新語言重連：切換介面語言時關掉舊連線、
     用新語言重新連一次 */
  const restartOnLanguageChange = () => {
    stopCurrent?.();
    start();
  };
  i18n.on("languageChanged", restartOnLanguageChange);

  return () => {
    i18n.off("languageChanged", restartOnLanguageChange);
    stopCurrent?.();
  };
}
