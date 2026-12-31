/**
 * useClassroomSocket.js
 * 教室信令 WebSocket：常駐連線、斷線後指數退避重連（5 秒起，上限 60 秒），
 * 把後端推播的 live/takeover 事件轉給 handler。
 * handler 以 ref 保存，避免每次 render 重建連線。
 *
 * token 被拒（close code 1008）也照一般退避重連：多半是 access token 過期，
 * 期間 api 層的 refresh 會換上新 token，每次重連都重新讀最新的 token
 * （與 services/jobs.js 的 connectJobsWebSocket 相同做法），
 * 不必等元件重掛載才恢復推播；退避上限 60 秒，不會一直敲後端。
 *
 * 事件型別：live_started | live_stopped | takeover_started |
 *          takeover_stopped | watch_force_closed
 */

import { useEffect, useRef, useState } from "react";
import i18n from "../i18n";
import { AuthStorage } from "../services/auth";
import { wsBaseUrl } from "../utils/wsUrl";
import { connectReconnectingWebSocket } from "../utils/reconnectingWebSocket";

/* 相容舊的匯入路徑；新程式請直接從 utils/wsUrl 匯入 */
export { wsBaseUrl };

/** 重連退避：起始 5 秒、上限 60 秒 */
export function useClassroomSocket(onEvent, { enabled = true } = {}) {
  const handlerRef = useRef(onEvent);
  handlerRef.current = onEvent;
  const [connected, setConnected] = useState(false);
  /* 訂閱語言變化：切換介面語言時效果重跑、重連一次，網址上的 lang
     才會是新的語言（已連上的連線不會自己帶新語言） */
  const [language, setLanguage] = useState(() => i18n.language);
  useEffect(() => {
    const onLanguageChanged = (lng) => setLanguage(lng);
    i18n.on("languageChanged", onLanguageChanged);
    return () => i18n.off("languageChanged", onLanguageChanged);
  }, []);

  useEffect(() => {
    if (!enabled) return undefined;

    setConnected(false);
    return connectReconnectingWebSocket(() => {
      const token = AuthStorage.getAccessToken();
      /* 瀏覽器的 WebSocket 不能自訂 Accept-Language 標頭；把使用者選的
         介面語言帶在網址上，後端關線原因等文字才會用選的語言 */
      return token
        ? `${wsBaseUrl()}/ws/classroom?token=${encodeURIComponent(token)}&lang=${encodeURIComponent(language ?? "zh-TW")}`
        : null;
    }, {
      onOpen: () => setConnected(true),
      onClose: () => setConnected(false),
      onMessage: (event) => {
        try { handlerRef.current(JSON.parse(event.data)); } catch { /* Ignore invalid JSON. */ }
      },
      /* 1008 被拒後 refresh 可能已換上新 token，照退避重連並重新讀 token */
      retryPolicyClose: true,
    });
  }, [enabled, language]);

  return { connected };
}
