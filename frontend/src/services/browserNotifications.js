/**
 * browserNotifications.js
 * Web Notifications API 封裝（Windows／macOS 的系統通知；Android Chrome
 * 頁面無法直接建構 Notification，改用已註冊的 Service Worker 顯示）。
 *
 * 兩層閘門：瀏覽器權限（Notification.permission，由瀏覽器管）與使用者偏好
 * （localStorage，預設開；關掉後即使權限已授予也不發）。
 * 所有函式在不支援的環境（SSR、舊瀏覽器、測試）都安全回退，不丟例外。
 */

const ENABLED_KEY = "jobs:desktopNotifications";
const PROMPT_DISMISSED_KEY = "jobs:desktopNotificationsPromptDismissed";
const ICON_URL = "/favicon.png";

export function isSupported() {
  return typeof window !== "undefined" && typeof window.Notification === "function";
}

/**
 * 是否為安全來源（https 或 localhost）。瀏覽器在不安全來源上不會詢問通知權限，
 * Chrome 會直接把 permission 回成 "denied"；用 http://IP 存取的部署會踩到這點。
 */
export function isSecureOrigin() {
  if (typeof window === "undefined") return false;
  return window.isSecureContext !== false;
}

/** "default" | "granted" | "denied" | "insecure" | "unsupported" */
export function getPermission() {
  if (!isSupported()) return "unsupported";
  if (!isSecureOrigin()) return "insecure";
  return window.Notification.permission;
}

function readFlag(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function writeFlag(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // localStorage 不可用時該設定僅本次瀏覽生效
  }
}

/** 使用者偏好：未設定視為開（真正的閘門是瀏覽器權限） */
export function isEnabled() {
  return readFlag(ENABLED_KEY) !== "0";
}

export function setEnabled(next) {
  writeFlag(ENABLED_KEY, next ? "1" : "0");
}

export function isPromptDismissed() {
  return readFlag(PROMPT_DISMISSED_KEY) === "1";
}

export function dismissPrompt() {
  writeFlag(PROMPT_DISMISSED_KEY, "1");
}

/**
 * 向瀏覽器要權限。必須在使用者手勢（點擊）內呼叫，否則 Chrome 會靜默忽略。
 * 同時相容 Promise 與舊版 Safari 的 callback 簽章。
 */
export function requestPermission() {
  if (!isSupported()) return Promise.resolve("unsupported");
  if (!isSecureOrigin()) return Promise.resolve("insecure");
  return new Promise((resolve) => {
    let settled = false;
    const done = (value) => {
      if (settled) return;
      settled = true;
      resolve(value ?? getPermission());
    };
    try {
      const maybePromise = window.Notification.requestPermission(done);
      if (maybePromise && typeof maybePromise.then === "function") {
        maybePromise.then(done, () => done(getPermission()));
      }
    } catch {
      done(getPermission());
    }
  });
}

export function canNotify() {
  return getPermission() === "granted" && isEnabled();
}

/** 使用者是否不在這個分頁／視窗（切到別的分頁、最小化、或其他應用程式在前景） */
export function isPageInBackground() {
  if (typeof document === "undefined") return false;
  if (document.hidden) return true;
  return typeof document.hasFocus === "function" ? !document.hasFocus() : false;
}

/**
 * 建構子無法使用時改用已註冊的 Service Worker 顯示通知。
 * 點擊由 public/sw.js 的 notificationclick 處理（聚焦既有分頁或開新視窗），
 * 傳不進 onClick 這類閉包；data 沿用推播的形狀 { url, kind, id }，呼叫端
 * 帶 kind／id 時點通知才能開到任務詳情或提醒目標，沒帶時 url 用目前頁面
 * 網址，點了至少回到平台。data 沒帶 url 時也用目前頁面網址補上。
 * 沒有已註冊的 Service Worker、或顯示失敗時回 false，不丟例外。
 */
async function showViaServiceWorker(title, { body, tag, data } = {}) {
  if (
    typeof navigator === "undefined"
    || !("serviceWorker" in navigator)
    || typeof navigator.serviceWorker?.getRegistration !== "function"
  ) {
    return false;
  }
  try {
    const registration = await navigator.serviceWorker.getRegistration();
    if (!registration || typeof registration.showNotification !== "function") return false;
    await registration.showNotification(title, {
      body,
      tag,
      icon: ICON_URL,
      badge: ICON_URL,
      data: {
        url: data?.url || (typeof window !== "undefined" ? window.location?.href ?? "/" : "/"),
        ...(data?.kind ? { kind: data.kind } : {}),
        ...(data?.id ? { id: data.id } : {}),
      },
    });
    return true;
  } catch {
    return false;
  }
}

function bindNotificationClick(notification, onClick) {
  notification.onclick = (event) => {
    event?.preventDefault?.();
    try {
      window.focus();
    } catch {
      // 部分瀏覽器不允許腳本聚焦視窗
    }
    onClick?.();
    notification.close();
  };
}

/**
 * 發一則系統通知；權限未授予或使用者關閉偏好時回 null。
 * 點擊通知會把視窗拉回前景並執行 onClick。同 tag 的通知會互相取代。
 * data 只在改走 Service Worker 時用（見 showViaServiceWorker）。
 * 建構子丟例外（例如 Android 版 Chrome 頁面不允許直接建構 Notification）
 * 時改走 Service Worker：那條路是非同步的，同步回 null 只表示沒有拿到
 * Notification 物件，不代表 Service Worker 通知一定沒送出；需要確認
 * 是否真的送出的呼叫端改用 showNotificationAsync。
 */
export function showNotification(title, { body, tag, onClick, data } = {}) {
  if (!canNotify()) return null;
  let notification;
  try {
    notification = new window.Notification(title, { body, tag, icon: ICON_URL });
  } catch {
    void showViaServiceWorker(title, { body, tag, data });
    return null;
  }
  bindNotificationClick(notification, onClick);
  return notification;
}

/**
 * showNotification 的可等待版本：建構子丟例外時等 Service Worker 退路
 * 完成才回傳，呼叫端據此判斷示範通知是否真的送出。
 * 回 true 表示通知已建立或 Service Worker 已顯示；權限未授予、偏好
 * 關閉、或兩條路都失敗時回 false，不丟例外。
 */
export async function showNotificationAsync(title, { body, tag, onClick, data } = {}) {
  if (!canNotify()) return false;
  let notification;
  try {
    notification = new window.Notification(title, { body, tag, icon: ICON_URL });
  } catch {
    return showViaServiceWorker(title, { body, tag, data });
  }
  bindNotificationClick(notification, onClick);
  return true;
}
