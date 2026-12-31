import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { toast } from "sonner";
import { useTranslation } from "react-i18next";
import { useAuth } from "../../contexts/AuthContext";
import { useUnsavedChangesOptional } from "../../contexts/UnsavedChangesContext";
import { AuthStorage } from "../../services/auth";
import {
  dismissPrompt as dismissDesktopPrompt,
  getPermission as getDesktopPermission,
  isEnabled as isDesktopPrefEnabled,
  isPageInBackground,
  isPromptDismissed as isDesktopPromptDismissed,
  isSupported as isDesktopSupported,
  requestPermission as requestDesktopPermission,
  setEnabled as setDesktopPref,
  showNotification as showDesktopNotification,
  showNotificationAsync as showDesktopNotificationAsync,
} from "../../services/browserNotifications";
import { connectJobsWebSocket } from "../../services/jobs";
import { useJobsQuery } from "../../queries/jobs";
import { useCourseRemindersQuery } from "../../queries/courses";
import {
  isPushSupported,
  isPushSubscribed,
  sendTestPush,
  subscribePush,
  unsubscribePush,
} from "../../services/webPush";
import JobDetailDialog from "./JobDetailDialog";
import { JOB_KIND_LABEL_KEYS } from "./JobRow";
import { diffJobSnapshot } from "./jobSnapshotDiff";
import { isAdminUser } from "../../utils/roles";

const NOTIFY_ONLY_MINE_KEY = "jobs:notifyOnlyMine";
const DESKTOP_PROMPT_TOAST_ID = "desktop-notifications-prompt";
/* REST fallback：只抓執行中任務；WS 斷線期間每 15 秒補抓一次 */
const RUNNING_JOBS_PARAMS = Object.freeze({ statuses: ["running"], limit: 200, historyDays: 30 });
const REST_FALLBACK_POLL_INTERVAL = 15_000;
// 登入後稍等再問通知權限，避免跟首頁載入的其他 toast 擠在一起
const DESKTOP_PROMPT_DELAY_MS = 2500;

/* 沿用學生首頁提醒中心時代的 key，保留使用者既有的已讀紀錄 */
/** 新清單內容與舊的相同時沿用舊陣列（讓 React 跳過重繪） */
function keepIfUnchanged(prev, next) {
  if (prev && prev.length === next.length && JSON.stringify(prev) === JSON.stringify(next)) {
    return prev;
  }
  return next;
}

function reminderStorageKey(user) {
  return `skylab:student-reminders:v1:${user?.id ?? user?.email ?? "student"}`;
}

function loadReadReminderIds(user) {
  try {
    const stored = JSON.parse(window.localStorage.getItem(reminderStorageKey(user)) ?? "[]");
    return Array.isArray(stored) ? stored : [];
  } catch {
    return [];
  }
}

function saveReadReminderIds(user, ids) {
  try {
    window.localStorage.setItem(reminderStorageKey(user), JSON.stringify(ids));
  } catch {
    // localStorage 不可用時，已讀狀態僅本次瀏覽生效
  }
}

/**
 * 終態任務的通知內容；哪些任務算「剛轉成終態」由 jobSnapshotDiff 決定，
 * 這裡只負責把狀態翻成文案。不認得的狀態回 null。
 * 完成的任務只看後端的 warning（成功了、但有一件事要注意，例如重置後顯卡沒恢復）：
 * message 常是審核意見或申請理由這類一般說明，不拿來判斷要不要警告
 */
function describeJobTransition(job, t) {
  const kindLabel = JOB_KIND_LABEL_KEYS[job.kind] ? t(JOB_KIND_LABEL_KEYS[job.kind]) : job.kind;
  const detail = job.message ?? job.title;

  switch (job.status) {
    case "completed":
      if (job.warning) {
        return { level: "warning", title: t("JobsProvider.jobCompleted", { kindLabel }), description: job.warning };
      }
      return { level: "success", title: t("JobsProvider.jobCompleted", { kindLabel }), description: job.title };
    case "failed":
      return { level: "error", title: t("JobsProvider.jobFailed", { kindLabel }), description: detail };
    case "blocked":
      return { level: "warning", title: t("JobsProvider.jobBlocked", { kindLabel }), description: detail };
    case "rejected":
      /* 駁回是審核決定，不是執行失敗：用 warning 而非 error，內文是審核意見 */
      return { level: "warning", title: t("JobsProvider.jobRejected", { kindLabel }), description: detail };
    case "cancelled":
      /* info 藍：取消是中性事實通知，用 richColors 家族色才不會像樣式壞掉 */
      return { level: "info", title: t("JobsProvider.jobCancelled", { kindLabel }), description: job.title };
    default:
      return null;
  }
}

/* Service Worker → 頁面的訊息型別（與 public/sw.js 對應） */
const SW_OPEN_JOB_MESSAGE = "skylab:open-job";
const SW_OPEN_REMINDER_MESSAGE = "skylab:open-reminder";
const SW_NAVIGATE_MESSAGE = "skylab:navigate";
const SW_PING_MESSAGE = "skylab:ping";
const SW_PONG_MESSAGE = "skylab:pong";

/** 把 subscribePush 的結果對應成 pushState（subscribed | unsubscribed | unsupported | disabled）；
 *  "error" 等其他結果一律當成未訂閱 */
function describePushResult(result) {
  switch (result) {
    case "subscribed":
      return "subscribed";
    case "unsupported":
    case "disabled":
      return result;
    default:
      return "unsubscribed";
  }
}

function notifyJobTransition(job, onView, t, { desktopFallback = true } = {}) {
  const info = describeJobTransition(job, t);
  if (!info) return;

  const action = { label: t("JobsProvider.viewAction"), onClick: () => onView(job.id) };
  const options = { description: info.description, action };
  switch (info.level) {
    case "success":
      toast.success(info.title, options);
      break;
    case "error":
      toast.error(info.title, options);
      break;
    case "warning":
      toast.warning(info.title, options);
      break;
    case "info":
      toast.info(info.title, options);
      break;
    default:
      toast(info.title, options);
  }

  // 桌面（系統）通知只在使用者不在這個分頁／視窗時補一則，
  // 人在頁面上時 toast 已經看得到，避免同一件事跳兩次。
  // 已訂閱 Web Push 時背景通知交給後端推播（Service Worker 顯示），頁面不再自己發。
  if (desktopFallback && isPageInBackground()) {
    showDesktopNotification(info.title, {
      body: info.description,
      tag: job.id,
      onClick: () => onView(job.id),
      // Service Worker 退路傳不進 onClick：帶 kind／id 與 ?job= 網址，
      // 點通知時才能開任務詳情（沿用推播的 data 形狀）。
      data: { kind: "job", id: job.id, url: `/jobs?job=${encodeURIComponent(job.id)}` },
    });
  }
}

const JobsContext = createContext(null);

/** 任務狀態（執行中清單、通知設定、開詳情），由 JobsProvider 提供 */
export function useJobs() {
  return useContext(JobsContext);
}

/**
 * 全站任務狀態來源（無 UI）：
 * - /ws/jobs WebSocket 即時推送為主，REST 每 15 秒輪詢為 fallback
 * - 任務進入終態（完成／失敗／受阻／取消）時彈 toast，不論當前頁面
 * - 桌面（系統）通知：登入後以 toast 詢問一次瀏覽器通知權限；開啟後，
 *   使用者不在本分頁／視窗時，任務終態與新提醒會再發一則系統通知
 * - 掛載共用的 JobDetailDialog；顯示用的按鈕（JobsButton）放在 Sidebar 底部
 */
export default function JobsProvider({ children }) {
  const { t } = useTranslation("components");
  const { user } = useAuth();
  const navigate = useNavigate();
  // WebSocket callback 以 [] 依賴掛載，t 要走 ref 才拿得到切換語言後的版本
  const tRef = useRef(t);
  tRef.current = t;
  // 系統通知點進來也要先經過未儲存確認，否則表單內容會直接遺失；
  // 用 Optional 版：沒有 Provider 時直接導覽（正式掛載一律在 Provider 內）
  const unsavedChanges = useUnsavedChangesOptional();
  const confirmLeaveRef = useRef(null);
  confirmLeaveRef.current = unsavedChanges?.confirmLeave ?? null;
  const navigateAfterConfirm = async (path) => {
    if ((await confirmLeaveRef.current?.()) ?? true) navigate(path);
  };
  const [items, setItems] = useState(null); // 執行中任務；null = 尚未載入
  const [focusJobId, setFocusJobId] = useState(null);
  const [notifyOnlyMine, setNotifyOnlyMineState] = useState(
    () => localStorage.getItem(NOTIFY_ONLY_MINE_KEY) === "1",
  );
  const [reminders, setReminders] = useState(null); // 提醒；null = 尚未載入
  const [readReminderIds, setReadReminderIds] = useState(() => loadReadReminderIds(user));

  const isAdmin = isAdminUser(user);
  const myUserId = user?.id ?? null;
  // 使用 ref 送進 WS callback，避免 closure 抓舊設定導致 effect 重連
  const filterRef = useRef({ enabled: false, myUserId: null });
  filterRef.current = { enabled: notifyOnlyMine && isAdmin, myUserId };
  // 上一次 WS snapshot 的基準（各 job 狀態 + 時間高水位），用於 diff 觸發通知
  const snapshotBaselineRef = useRef(null);
  // 本次連線已看過的提醒 id；短暫消失後再出現也不重複發桌面通知
  const seenReminderIdsRef = useRef(null);

  /* 桌面（系統）通知：瀏覽器權限狀態 + 使用者偏好 */
  const [desktopPermission, setDesktopPermission] = useState(() => getDesktopPermission());
  const [desktopPrefEnabled, setDesktopPrefEnabled] = useState(() => isDesktopPrefEnabled());
  // WS callback 以 [] 依賴掛載，點擊提醒通知的處理要走 ref 才拿得到最新的 user／navigate
  const reminderClickRef = useRef(() => {});
  // Service Worker 訊息處理同樣以掛載時閉包掛上，提醒標已讀要走 ref 拿最新的 markReminderRead
  const openReminderRef = useRef(() => {});
  const readReminderIdsRef = useRef(readReminderIds);
  readReminderIdsRef.current = readReminderIds;

  /* Web Push（分頁關掉也能收到）：訂閱狀態 unknown（尚未查）| subscribed | unsubscribed | unsupported | disabled；
     WS callback 用 ref 讀，決定要不要自己發背景通知 */
  const [pushState, setPushState] = useState(() => (isPushSupported() ? "unknown" : "unsupported"));
  const pushSubscribedRef = useRef(false);
  pushSubscribedRef.current = pushState === "subscribed";
  // 桌面通知開關的最新意圖與世代：enable 還在訂閱推播時使用者改按關閉，
  // 訂閱回來後要看最新意圖決定是否撤銷，不能照舊送示範通知並顯示成功。
  const desktopGenerationRef = useRef(0);
  const desktopWantedRef = useRef(isDesktopPrefEnabled());
  const [searchParams, setSearchParams] = useSearchParams();

  // WS 連著時 snapshot 每幾秒就來一次，REST 輪詢只在斷線時補位
  const [wsConnected, setWsConnected] = useState(false);

  useEffect(() => {
    seenReminderIdsRef.current = null;
  }, [myUserId]);

  /* REST fallback（TanStack Query）：掛載時抓一次執行中任務，WS 斷線期間每 15 秒補抓
     （分頁隱藏時暫停）；WS 連著時完全不打 REST，切回視窗也不重抓。
     失敗靜默、維持現有畫面，WS 重連後會補上。 */
  const runningJobsQuery = useJobsQuery(RUNNING_JOBS_PARAMS, {
    refetchInterval: wsConnected ? false : REST_FALLBACK_POLL_INTERVAL,
    refetchOnWindowFocus: false,
  });
  const refetchRunningJobs = runningJobsQuery.refetch;
  const runningJobsData = runningJobsQuery.data;
  const runningJobsUpdatedAt = runningJobsQuery.dataUpdatedAt;

  /* REST 結果併進與 WS 共用的 items（同原本 setItems 的合併方式）。
     依 dataUpdatedAt 觸發：內容與上次 REST 相同時 query 會沿用同一個物件，
     但這期間 WS 可能已改過 items，每次成功的 REST 都要照原本一樣寫回去 */
  useEffect(() => {
    if (runningJobsData === undefined) return;
    setItems((prev) => keepIfUnchanged(prev, runningJobsData?.items ?? []));
  }, [runningJobsData, runningJobsUpdatedAt]);

  /* WebSocket 即時推送。token 用函式取：access token 過期後 refresh 會換新值，
     重連時要拿當下的，否則後端 1008 拒絕、前端每 5 秒重連卻永遠連不上。 */
  useEffect(() => {
    if (!AuthStorage.getAccessToken()) return;
    return connectJobsWebSocket(() => AuthStorage.getAccessToken(), (snapshot) => {
      const all = snapshot?.items ?? [];
      // 內容沒變就保留原陣列：snapshot 每幾秒一次，換新陣列會讓所有消費者重繪
      setItems((prev) => keepIfUnchanged(prev, all.filter((j) => j.status === "running")));

      // /ws/jobs 的 snapshot 會附帶個人提醒（約每 30 秒重算一次）；
      // 缺欄位（舊後端）時維持 REST 載入的結果
      if (Array.isArray(snapshot?.reminders)) {
        setReminders((prev) => keepIfUnchanged(prev, snapshot.reminders));

        // ── 新出現且未讀的提醒 → 桌面通知（首次 snapshot 只建 baseline）──
        const seenIds = seenReminderIdsRef.current;
        if (seenIds !== null && !pushSubscribedRef.current && isPageInBackground()) {
          for (const reminder of snapshot.reminders) {
            if (seenIds.has(reminder.id)) continue;
            if (readReminderIdsRef.current.includes(reminder.id)) continue;
            showDesktopNotification(reminder.title, {
              body: reminder.description,
              tag: reminder.id,
              onClick: () => reminderClickRef.current(reminder),
              // Service Worker 退路傳不進 onClick：帶 kind／id 與提醒目標，
              // 點通知時才能標已讀並跳到目標（沿用推播的 data 形狀）。
              data: { kind: "reminder", id: reminder.id, url: reminder.target },
            });
          }
        }
        const nextSeenIds = new Set(seenIds ?? []);
        for (const reminder of snapshot.reminders) nextSeenIds.add(reminder.id);
        seenReminderIdsRef.current = nextSeenIds;
      }

      // ── Diff: 比對上一次 snapshot，找出剛轉成終態的任務 ──
      // 首次連線只建立基準；之後除了狀態變化，也涵蓋「兩次推送之間
      // 就建立並完成」的任務（首次看到即終態、時間晚於高水位），
      // 否則範本轉換／刪除這類幾秒內結束的任務永遠不會通知。
      const { transitions, baseline } = diffJobSnapshot(all, snapshotBaselineRef.current);
      snapshotBaselineRef.current = baseline;
      const { enabled, myUserId } = filterRef.current;
      for (const j of transitions) {
        // admin 開「只通知自己」：跳過非本人的 job
        if (enabled && j.user_id !== myUserId) continue;
        // 後端推播只送本人任務：他人任務即使已訂閱推播，也要由頁面補桌面通知
        notifyJobTransition(j, setFocusJobId, tRef.current, {
          desktopFallback: !pushSubscribedRef.current || j.user_id !== myUserId,
        });
      }
    }, {
      onStatusChange: (connected) => {
        setWsConnected(connected);
        // 剛斷線：立刻用 REST 補一次，不必等下一個 15 秒（refetch 是 query observer 的穩定方法）
        if (!connected) refetchRunningJobs();
      },
    });
  }, []);

  /* 由推播通知點進來：Service Worker 聚焦既有分頁後送訊息，或開新視窗帶 ?job= */
  useEffect(() => {
    const jobId = searchParams.get("job");
    if (!jobId) return;
    setFocusJobId(jobId);
    const next = new URLSearchParams(searchParams);
    next.delete("job");
    setSearchParams(next, { replace: true });
  }, [searchParams, setSearchParams]);

  useEffect(() => {
    if (typeof navigator === "undefined" || !navigator.serviceWorker) return undefined;
    const onMessage = (event) => {
      const data = event.data;
      if (!data || typeof data !== "object") return;
      if (data.type === SW_PING_MESSAGE) {
        // Service Worker 問這是不是登入後分頁：只有掛著 JobsProvider 的頁面
        // 才會收到這個訊息，回 pong 讓它知道可以把通知導回這裡。
        // client.url 不隨 SPA 換頁更新，不能用網址判斷，所以要問頁面本身。
        event.ports?.[0]?.postMessage({ type: SW_PONG_MESSAGE });
        return;
      }
      if (data.type === SW_OPEN_JOB_MESSAGE && data.jobId) {
        setFocusJobId(data.jobId);
      } else if (data.type === SW_OPEN_REMINDER_MESSAGE && data.reminderId) {
        // 提醒通知：標已讀再跳目標；url 同 navigate 一樣只認同源路徑
        try {
          const url = new URL(typeof data.url === "string" ? data.url : "/", window.location.origin);
          if (url.origin === window.location.origin) {
            void openReminderRef.current(data.reminderId, url.pathname + url.search + url.hash);
          }
        } catch {
          // 非法 URL 直接忽略
        }
      } else if (data.type === SW_NAVIGATE_MESSAGE && typeof data.url === "string") {
        // 推播帶的是站內相對路徑；防禦性地去掉 origin 避免整頁重載
        try {
          const url = new URL(data.url, window.location.origin);
          if (url.origin === window.location.origin) {
            void navigateAfterConfirm(url.pathname + url.search + url.hash);
          }
        } catch {
          // 非法 URL 直接忽略
        }
      }
    };
    navigator.serviceWorker.addEventListener("message", onMessage);
    return () => navigator.serviceWorker.removeEventListener("message", onMessage);
  }, [navigate]);

  /**
   * 推播訂閱與後端對齊：權限已授予且偏好開啟時，登入後（或換帳號後）重新訂閱一次。
   * subscribePush 會沿用瀏覽器既有訂閱、只向後端 upsert，所以重複呼叫沒有副作用；
   * 這也讓同一台瀏覽器換帳號登入時，endpoint 歸屬跟著換到新使用者。
   */
  useEffect(() => {
    if (!isPushSupported()) return undefined;
    let cancelled = false;
    const generation = desktopGenerationRef.current;
    (async () => {
      if (getDesktopPermission() !== "granted" || !isDesktopPrefEnabled()) {
        const subscribed = await isPushSubscribed();
        if (cancelled || generation !== desktopGenerationRef.current) return;
        if (subscribed && !isDesktopPrefEnabled()) {
          // 偏好已關但瀏覽器還訂著推播：不退訂的話後端仍會照訂閱送通知，
          // 開關顯示關閉卻還收到推播。
          const removed = await unsubscribePush();
          if (cancelled || generation !== desktopGenerationRef.current) return;
          if (removed) {
            setPushState("unsubscribed");
            return;
          }
          const stillSubscribed = await isPushSubscribed();
          if (!cancelled && generation === desktopGenerationRef.current) {
            setPushState(stillSubscribed ? "subscribed" : "unsubscribed");
          }
          return;
        }
        setPushState(subscribed ? "subscribed" : "unsubscribed");
        return;
      }
      const result = await subscribePush();
      if (cancelled || generation !== desktopGenerationRef.current) {
        // 意圖在訂閱期間改變（例如已改按關閉）：若訂閱已建立就撤掉，
        // 免得關閉的開關仍收到推播；狀態交給新的開關操作決定。
        if (result === "subscribed" && !desktopWantedRef.current) {
          await unsubscribePush();
        }
        return;
      }
      setPushState(describePushResult(result));
    })();
    return () => {
      cancelled = true;
    };
  }, [user?.id]);

  /* 提醒（機器期限、審核結果、近期課堂任務）：登入後載入一次，popover 開啟時再刷新；
     平常靠 WS snapshot 附帶的提醒更新，所以不定期輪詢。
     換帳號時 AuthContext 會清掉整個 query 快取，新身分自然重抓。 */
  /* 原本只在掛載與手動 refresh 時抓：不輪詢、切回分頁也不重抓 */
  const remindersQuery = useCourseRemindersQuery({ refetchInterval: false, refetchOnWindowFocus: false });
  const refetchReminders = remindersQuery.refetch;
  const remindersData = remindersQuery.data;
  const remindersUpdatedAt = remindersQuery.dataUpdatedAt;
  const remindersFailed = remindersQuery.isError;

  /* REST 結果併進與 WS 共用的 reminders；依 dataUpdatedAt 觸發，理由同上方的 items */
  useEffect(() => {
    if (remindersData === undefined) return;
    setReminders(Array.isArray(remindersData) ? remindersData : []);
  }, [remindersData, remindersUpdatedAt]);

  /* 靜默失敗：沒有提醒權限或暫時取不到時，維持現有清單（還沒有清單就當作沒有提醒） */
  useEffect(() => {
    if (remindersFailed) setReminders((current) => current ?? []);
  }, [remindersFailed]);

  const refreshReminders = useCallback(() => refetchReminders(), [refetchReminders]);

  /* 依身分（而非 user 物件引用）重載已讀紀錄：token refresh 會換新 user 物件 */
  useEffect(() => {
    setReadReminderIds(loadReadReminderIds(user));
  }, [user?.id]);

  /* 另一個分頁改了已讀紀錄時同步進來，免得這個分頁之後寫回舊清單蓋掉它 */
  useEffect(() => {
    const onStorage = (event) => {
      if (event.key !== reminderStorageKey(user)) return;
      setReadReminderIds(loadReadReminderIds(user));
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [user?.id]);

  const persistReadReminderIds = useCallback((ids) => {
    setReadReminderIds(ids);
    saveReadReminderIds(user, ids);
  }, [user]);

  /* 用函式型 updater：連點好幾則提醒時，每次都接在最新的已讀清單後面，不會互相蓋掉；
     寫入前先重讀 localStorage 取聯集，另一個分頁剛標已讀的不要被整份寫回蓋掉 */
  const markReminderRead = useCallback((id) => {
    setReadReminderIds((current) => {
      const next = [...new Set([...loadReadReminderIds(user), ...current, id])];
      if (next.length === current.length && next.every((value, index) => value === current[index])) {
        return current;
      }
      saveReadReminderIds(user, next);
      return next;
    });
  }, [user]);

  const markAllRemindersRead = useCallback(() => {
    const ids = [
      ...new Set([
        ...loadReadReminderIds(user),
        ...readReminderIdsRef.current,
        ...(reminders ?? []).map((item) => item.id),
      ]),
    ];
    persistReadReminderIds(ids);
  }, [persistReadReminderIds, reminders, user]);

  const setNotifyOnlyMine = useCallback((next) => {
    setNotifyOnlyMineState(next);
    try {
      localStorage.setItem(NOTIFY_ONLY_MINE_KEY, next ? "1" : "0");
    } catch {
      // localStorage 不可用時該設定僅本次瀏覽生效
    }
  }, []);

  /* 點擊提醒的桌面通知：標已讀並跳到目標頁（跳離前先確認未儲存內容） */
  reminderClickRef.current = async (reminder) => {
    markReminderRead(reminder.id);
    if (reminder.target) await navigateAfterConfirm(reminder.target);
  };

  /* Service Worker 退路：同樣標已讀並跳到目標頁（跳離前先確認未儲存內容） */
  openReminderRef.current = async (reminderId, path) => {
    markReminderRead(reminderId);
    if (path) await navigateAfterConfirm(path);
  };

  /* 使用者可能在瀏覽器的網站設定改過權限：popover 開啟時重新讀一次 */
  const syncDesktopPermission = useCallback(() => {
    setDesktopPermission(getDesktopPermission());
  }, []);

  /**
   * 開啟桌面通知：向瀏覽器要權限（必須由使用者點擊觸發）。
   * 拿到權限就立刻發一則示範通知，讓使用者確認系統通知真的會出現。
   */
  const enableDesktopNotifications = useCallback(async () => {
    const generation = ++desktopGenerationRef.current;
    const result = await requestDesktopPermission();
    setDesktopPermission(getDesktopPermission());
    if (result === "granted") {
      desktopWantedRef.current = true;
      setDesktopPref(true);
      setDesktopPrefEnabled(true);
      toast.dismiss(DESKTOP_PROMPT_TOAST_ID);
      // 有推播就走整條鏈（後端 → 推播服務 → Service Worker）發示範通知，
      // 順便驗證分頁關掉後也收得到；沒有推播才由頁面自己發
      const pushResult = isPushSupported() ? await subscribePush() : "unsupported";
      if (generation !== desktopGenerationRef.current || !desktopWantedRef.current) {
        // 訂閱期間使用者已改按關閉（或重新開啟）：舊流程不送示範通知、
        // 不顯示成功；若已訂上且最新意圖是關，就把訂閱撤掉（關閉當下的
        // 退訂可能早於訂閱完成）。
        if (pushResult === "subscribed" && !desktopWantedRef.current) {
          await unsubscribePush();
          setPushState("unsubscribed");
        }
        return result;
      }
      setPushState(describePushResult(pushResult));
      let demoSent = false;
      if (pushResult === "subscribed") {
        let testReport;
        try {
          testReport = await sendTestPush();
          // 後端送不出去時仍回 200、只是 sent 為 0：沒送出一則就不算送達，
          // 退回頁面自己發示範通知。
          demoSent = (testReport?.sent ?? 0) > 0;
        } catch {
          // 後端送不出去時退回頁面自己發
        }
        if (generation !== desktopGenerationRef.current || !desktopWantedRef.current) {
          if (!desktopWantedRef.current && isPushSupported()) {
            await unsubscribePush();
            setPushState("unsubscribed");
          }
          return result;
        }
        if (testReport && (testReport.sent ?? 0) === 0) {
          // 後端有回報但一則都沒送出：訂閱建好了、推播鏈卻不通，標成
          // 已訂閱的話背景通知就不再由頁面補發，改回未訂閱讓頁面接手。
          setPushState("unsubscribed");
        }
      }
      if (!demoSent) {
        // 頁面自己發示範通知時等 Service Worker 退路完成才判斷送達與否：
        // Android 版 Chrome 頁面建構子會丟例外，同步回 null 不代表沒送出。
        demoSent = await showDesktopNotificationAsync(t("JobsProvider.desktopEnabledTitle"), {
          body: t("JobsProvider.desktopEnabledBody"),
          tag: "skylab-desktop-notifications-enabled",
        });
        if (generation !== desktopGenerationRef.current || !desktopWantedRef.current) {
          return result;
        }
      }
      if (demoSent) {
        toast.success(t("JobsProvider.desktopEnabledTitle"));
      } else {
        // 推播與頁面兩條路都沒送出一則：權限雖已授予，但這台裝置收不到
        // 系統通知，撤回偏好讓開關不要顯示成已開啟，並說明失敗。
        desktopWantedRef.current = false;
        setDesktopPref(false);
        setDesktopPrefEnabled(false);
        if (pushResult === "subscribed" && isPushSupported()) {
          await unsubscribePush();
          if (generation === desktopGenerationRef.current) {
            setPushState("unsubscribed");
          }
        }
        if (generation === desktopGenerationRef.current) {
          toast.error(t("JobsProvider.desktopDemoFailed"));
        }
      }
    } else if (result === "denied") {
      toast.dismiss(DESKTOP_PROMPT_TOAST_ID);
      toast.error(t("JobsProvider.desktopDenied"));
    } else if (result === "insecure") {
      toast.dismiss(DESKTOP_PROMPT_TOAST_ID);
      toast.error(t("JobsProvider.desktopInsecure"));
    }
    return result;
  }, [t]);

  const disableDesktopNotifications = useCallback(async () => {
    const generation = ++desktopGenerationRef.current;
    desktopWantedRef.current = false;
    setDesktopPref(false);
    setDesktopPrefEnabled(false);
    if (!isPushSupported()) return;
    const removed = await unsubscribePush();
    if (generation !== desktopGenerationRef.current) return;
    if (removed) {
      setPushState("unsubscribed");
      return;
    }
    // 回 false 有兩種：本來就沒有訂閱，或解除失敗還訂著。直接顯示未訂閱
    // 會把仍訂著的情況說成已關閉；再查瀏覽器實際狀態才決定。
    const stillSubscribed = await isPushSubscribed();
    if (generation !== desktopGenerationRef.current) return;
    setPushState(stillSubscribed ? "subscribed" : "unsubscribed");
  }, []);

  /* 提示掛在全站 Toaster 上，登出後 JobsProvider 卸載、提示卻還在；
     只在卸載時關掉它，切換語言重跑提示 effect 時不要閃掉。 */
  useEffect(() => () => {
    toast.dismiss(DESKTOP_PROMPT_TOAST_ID);
  }, []);

  /* 登入後詢問一次通知權限：只在瀏覽器還沒決定、且使用者沒按過「稍後再說」時 */
  useEffect(() => {
    if (!isDesktopSupported()) return undefined;
    if (getDesktopPermission() !== "default") return undefined;
    if (!isDesktopPrefEnabled() || isDesktopPromptDismissed()) return undefined;

    const timer = setTimeout(() => {
      toast(t("JobsProvider.desktopPromptTitle"), {
        id: DESKTOP_PROMPT_TOAST_ID,
        className: "toast-stacked",
        description: t("JobsProvider.desktopPromptDescription"),
        duration: Infinity,
        /* 這一則要使用者明確選「允許」或「稍後再說」，不放右上角的關閉鈕 */
        closeButton: false,
        action: {
          label: t("JobsProvider.desktopPromptAllow"),
          onClick: () => {
            enableDesktopNotifications();
          },
        },
        cancel: {
          label: t("JobsProvider.desktopPromptLater"),
          onClick: () => dismissDesktopPrompt(),
        },
      });
    }, DESKTOP_PROMPT_DELAY_MS);
    return () => clearTimeout(timer);
  }, [enableDesktopNotifications, t]);

  const desktopNotifications = useMemo(() => ({
    supported: isDesktopSupported(),
    permission: desktopPermission,
    enabled: desktopPermission === "granted" && desktopPrefEnabled,
    enable: enableDesktopNotifications,
    disable: disableDesktopNotifications,
    sync: syncDesktopPermission,
    // Web Push 狀態：subscribed 代表分頁關掉也收得到
    push: pushState,
  }), [
    desktopPermission,
    desktopPrefEnabled,
    enableDesktopNotifications,
    disableDesktopNotifications,
    syncDesktopPermission,
    pushState,
  ]);

  const value = useMemo(() => ({
    items,
    isAdmin,
    notifyOnlyMine,
    setNotifyOnlyMine,
    openJob: setFocusJobId,
    reminders,
    readReminderIds,
    refreshReminders,
    markReminderRead,
    markAllRemindersRead,
    desktopNotifications,
  }), [
    items,
    isAdmin,
    notifyOnlyMine,
    setNotifyOnlyMine,
    reminders,
    readReminderIds,
    refreshReminders,
    markReminderRead,
    markAllRemindersRead,
    desktopNotifications,
  ]);

  return (
    <JobsContext.Provider value={value}>
      {children}
      <JobDetailDialog jobId={focusJobId} onClose={() => setFocusJobId(null)} />
    </JobsContext.Provider>
  );
}
