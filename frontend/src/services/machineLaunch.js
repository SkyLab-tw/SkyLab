import { ResourcesService } from "./resources";

/* 「啟動並進入」共用流程：機器沒開就先送開機、等到 running，開好了才讓呼叫端打開控制台／終端機。
   學生首頁、課程頁的課堂機器卡與「我的資源」的機器列都走這裡，輪詢間隔與等待上限只維護一份。 */

const POLL_INTERVAL_MS = 2000;
/* 約 90 秒：後端在開機 task 跑完前回報 starting；GPU 直通機開機可達 40 秒以上 */
const POLL_ATTEMPTS = 45;

/* 等待時掛在 signal 上的 abort 監聽要在正常醒來時拆掉，否則輪詢 45 次就累積 45 個 */
function sleep(ms, signal) {
  return new Promise((resolve) => {
    const onAbort = () => {
      clearTimeout(timer);
      resolve();
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/** 送出開機後輪詢資源狀態，直到 running 或次數用盡；被 signal 中止時回 null。 */
export async function waitForMachineRunning(vmid, { attempts = POLL_ATTEMPTS, signal } = {}) {
  let resource = null;
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    if (signal?.aborted) return null;
    resource = await ResourcesService.get(vmid);
    if (resource.status === "running") return resource;
    if (attempt < attempts - 1) await sleep(POLL_INTERVAL_MS, signal);
  }
  return signal?.aborted ? null : resource;
}

/**
 * 確保機器在執行中：已在執行就直接回傳；沒開就送開機（已在開機中不重送）並等它開完。
 * onStarting 只在真的要等開機時呼叫一次，讓呼叫端顯示「正在啟動」。
 * 回傳最後拿到的資源（呼叫端看 status 是否為 running）；被 signal 中止時回 null。
 */
export async function ensureMachineRunning(vmid, { onStarting, signal } = {}) {
  const current = await ResourcesService.get(vmid);
  if (current.status === "running") return current;
  if (signal?.aborted) return null;
  onStarting?.(current);
  if (current.status !== "starting") {
    try {
      await ResourcesService.start(vmid);
    } catch (error) {
      // 後端等 PVE 開機任務跑完才回應，慢的機器會超過前端逾時：逾時只代表
      // 回應還沒到、開機可能仍在進行，繼續輪詢狀態即可，不要把這次請求
      // 逾時直接當成開機失敗。其餘錯誤（例如被拒絕）照樣往外拋。
      if (error?.timeout !== true) throw error;
    }
  }
  return waitForMachineRunning(vmid, { signal });
}
