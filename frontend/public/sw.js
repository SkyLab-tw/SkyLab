/* eslint-disable no-restricted-globals */
/**
 * sw.js — SkyLab Web Push Service Worker
 *
 * 只做一件事：接收後端經推播服務（FCM／Mozilla autopush 等）送來的訊息，
 * 在分頁關掉時也能顯示系統通知；點通知時把使用者帶回站內對應位置。
 * 不做離線快取、不攔截 fetch，避免影響開發與部署時的資源更新。
 *
 * 推播 payload（JSON，由後端 web_push_service 產生）：
 *   { title, body, tag, url, kind: "job" | "reminder" | "test", id }
 *
 * 登入後頁面在前景且聚焦時不顯示系統通知（頁面自己會出 toast），只補一則立刻關掉的
 * 佔位通知滿足瀏覽器規定；其餘情況顯示通知。
 */

const OPEN_JOB_MESSAGE = "skylab:open-job";
const OPEN_REMINDER_MESSAGE = "skylab:open-reminder";
const NAVIGATE_MESSAGE = "skylab:navigate";
const PING_MESSAGE = "skylab:ping";
const PONG_MESSAGE = "skylab:pong";
/** 詢問分頁是否為登入後頁面的等待時間：逾時視為不是 */
const PING_TIMEOUT_MS = 500;
/** 佔位通知用的固定 tag：同一則會一直被取代，不會在通知中心堆積 */
const PLACEHOLDER_TAG = "skylab-placeholder";

self.addEventListener("install", () => {
  // 新版本立刻接手，不等舊的 SW 釋放
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

function parsePayload(event) {
  if (!event.data) return null;
  try {
    return event.data.json();
  } catch {
    const text = event.data.text();
    return text ? { title: text } : null;
  }
}

/**
 * nginx 直送給其他服務、一定是整頁載入（不是 SPA）的路徑前綴。
 * 這些分頁不可能是 SkyLab 應用程式，不需要再詢問。
 *
 * 登入頁（/login、/reset-password、/setup）不在此列：Client.url 是文件載入時的
 * 網址，react-router 換頁不會更新它。從 /login 登入進來的分頁 url 會永遠停在
 * /login，從首頁被轉到登入頁的分頁 url 也還是首頁，所以不能用 url 分辨登入與
 * 登入後頁面；要分辨時改用下面的 ping 問頁面本身（只有掛著 JobsProvider 的
 * 登入後頁面會回覆）。
 */
const NON_APP_PATH_PREFIXES = [
  "/grafana",
  "/docs",
  "/redoc",
  "/openapi.json",
  "/api",
  "/ws",
  "/metrics",
  "/nginx-health",
];

/** 網址上看起來可能是 SkyLab 應用程式分頁（同源且不在 nginx 直送路徑）。 */
function isCandidateAppClient(client) {
  if (!client || typeof client.url !== "string" || !client.url) return false;
  let parsed;
  try {
    parsed = new URL(client.url, self.location.origin);
  } catch {
    return false;
  }
  if (parsed.origin !== self.location.origin) return false;
  return !NON_APP_PATH_PREFIXES.some(
    (prefix) => parsed.pathname === prefix || parsed.pathname.startsWith(`${prefix}/`),
  );
}

/**
 * 問分頁是否為登入後頁面：經 MessageChannel 送 ping，約 PING_TIMEOUT_MS 內
 * 收到 pong 才算（掛著 JobsProvider 的頁面會回覆，登入頁與其他分頁不會）。
 */
function pingAppClient(client) {
  return new Promise((resolve) => {
    if (typeof MessageChannel === "undefined" || typeof client?.postMessage !== "function") {
      resolve(false);
      return;
    }
    let channel;
    try {
      channel = new MessageChannel();
    } catch {
      resolve(false);
      return;
    }
    let settled = false;
    let timer;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try {
        channel.port1.close();
      } catch {
        // 關閉失敗不影響判斷結果
      }
      resolve(value);
    };
    channel.port1.onmessage = (event) => {
      if (event?.data?.type === PONG_MESSAGE) finish(true);
    };
    if (typeof channel.port1.start === "function") channel.port1.start();
    timer = setTimeout(() => finish(false), PING_TIMEOUT_MS);
    try {
      client.postMessage({ type: PING_MESSAGE }, [channel.port2]);
    } catch {
      finish(false);
    }
  });
}

/** 這個 client 是否是登入後 SkyLab 應用程式分頁（掛著 JobsProvider）。 */
async function isAppClient(client) {
  if (!isCandidateAppClient(client)) return false;
  return pingAppClient(client);
}

async function hasFocusedClient() {
  const clients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  const candidates = clients.filter(
    (c) => isCandidateAppClient(c) && c.visibilityState === "visible" && c.focused,
  );
  if (candidates.length === 0) return false;
  const results = await Promise.all(candidates.map((c) => isAppClient(c)));
  return results.some(Boolean);
}

/**
 * 顯示一則固定 tag 的低干擾通知再立刻關掉。
 *
 * 瀏覽器規定 push 事件一定要顯示通知，否則會自行補上一則「此網站已在背景更新」，
 * 連續幾次還可能撤銷推播訂閱。payload 讀不出來、或前景已經有 toast 不需要再跳
 * 系統通知時，就用這則佔位通知滿足規定。
 */
async function showPlaceholderNotification() {
  try {
    await self.registration.showNotification("SkyLab", {
      tag: PLACEHOLDER_TAG,
      body: "",
      icon: "/favicon.png",
      badge: "/favicon.png",
      silent: true,
    });
    const shown = await self.registration.getNotifications({ tag: PLACEHOLDER_TAG });
    for (const notification of shown) notification.close();
  } catch {
    // 顯示或關閉失敗都不影響推播本身
  }
}

self.addEventListener("push", (event) => {
  const payload = parsePayload(event);
  if (!payload) {
    // 解析失敗也得交代一則通知，否則瀏覽器會自己跳「背景更新」那一則
    event.waitUntil(showPlaceholderNotification());
    return;
  }

  event.waitUntil(
    (async () => {
      // 使用者正看著登入後頁面：頁面的 toast 已經足夠，不重複跳系統通知
      if (payload.kind !== "test" && (await hasFocusedClient())) {
        await showPlaceholderNotification();
        return;
      }
      await self.registration.showNotification(payload.title || "SkyLab", {
        body: payload.body || "",
        tag: payload.tag || undefined,
        icon: "/favicon.png",
        badge: "/favicon.png",
        data: { url: payload.url || "/", kind: payload.kind, id: payload.id },
        // 同 tag 的通知只取代既有項目，不再次震動或提示。
        renotify: false,
      });
    })(),
  );
});

/**
 * 把通知帶來的 url 收斂成同源網址。
 * data.url 來自推播 payload，是外部輸入；直接丟給 openWindow 等於讓推播內容
 * 決定要開哪個網站。非同源（或根本不是合法網址）一律退回首頁。
 */
function sameOriginUrl(raw) {
  try {
    const target = new URL(raw || "/", self.location.origin);
    return target.origin === self.location.origin ? target.href : "/";
  } catch {
    return "/";
  }
}

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const data = event.notification.data || {};
  const url = data.url || "/";

  event.waitUntil(
    (async () => {
      const clients = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
      // 已有登入後分頁：聚焦並請頁面自己開詳情／跳轉（SPA 內導航，不重新載入）；
      // Grafana、文件、登入頁等分頁沒有 JobsProvider、ping 沒回覆，不能算「已有站內分頁」
      const candidates = clients.filter((c) => "focus" in c && isCandidateAppClient(c));
      const results = await Promise.all(candidates.map((c) => isAppClient(c)));
      const existing = candidates[results.findIndex(Boolean)];
      if (existing) {
        await existing.focus();
        if (data.kind === "job" && data.id) {
          existing.postMessage({ type: OPEN_JOB_MESSAGE, jobId: data.id, url });
        } else if (data.kind === "reminder" && data.id) {
          // 提醒要標已讀再跳轉，單靠 navigate 頁面不知道是哪一則
          existing.postMessage({ type: OPEN_REMINDER_MESSAGE, reminderId: data.id, url });
        } else {
          existing.postMessage({ type: NAVIGATE_MESSAGE, url });
        }
        return;
      }
      // 沒有任何分頁：開新視窗到目標路徑（任務會帶 ?job= 讓頁面開詳情）
      await self.clients.openWindow(sameOriginUrl(url));
    })(),
  );
});
