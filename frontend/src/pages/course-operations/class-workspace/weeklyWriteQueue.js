/**
 * weeklyWriteQueue.js
 * 每週內容的寫入（上傳教材、刪除教材、儲存）同一個班級一次只做一個，依按下的順序做。
 *
 * 儲存送出的是整份教材清單，後端把不在清單裡的檔案移到資源回收桶；每個寫入又都回傳整個班級，
 * 拿來換掉快取。兩個寫入同時在路上時，先做完的那份回應裡沒有後做的檔案，晚到就把它從清單蓋掉，
 * 下一次儲存便會把剛上傳的教材移進回收桶。
 *
 * 狀態放在模組層級而不是元件裡：切到別的分頁會卸載每週內容，還在傳的檔案不會停。
 * 切回來的新畫面要知道還有寫入沒做完，才不會讓老師在檔案傳到一半時按下儲存。
 */

import { useSyncExternalStore } from "react";

/** 儲存整份每週內容（其餘的 target 是課次 id） */
export const WEEKLY_SAVE = "save";

const IDLE = Object.freeze([]);
/** classId → 還沒做完的寫入（target 陣列，依順序）；做完的班級不留 */
const pendingByClass = new Map();
/** classId → 排在最後的那個寫入（不會 reject） */
const tailByClass = new Map();
const listeners = new Set();

function setPending(classId, targets) {
  if (targets.length) pendingByClass.set(classId, targets);
  else pendingByClass.delete(classId);
  for (const listener of listeners) listener();
}

function subscribe(listener) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

/**
 * 把一個寫入排進這個班級的佇列。work 要等回應寫進班級快取之後才算做完，
 * 下一個寫入（或下一次儲存）才看得到它的結果。
 *
 * @template T
 * @param {string} classId
 * @param {string} target  課次 id，或 WEEKLY_SAVE
 * @param {() => Promise<T>} work
 * @returns {Promise<T>} work 的結果；失敗照樣 reject，不影響後面排隊的寫入
 */
export function runWeeklyWrite(classId, target, work) {
  const key = String(classId);
  const result = (tailByClass.get(key) ?? Promise.resolve()).then(work);
  const settle = () => {
    const rest = [...(pendingByClass.get(key) ?? IDLE)];
    rest.shift();
    if (!rest.length) tailByClass.delete(key);
    setPending(key, rest);
  };
  tailByClass.set(key, result.then(settle, settle));
  setPending(key, [...(pendingByClass.get(key) ?? IDLE), target]);
  return result;
}

/** 這個班級還沒做完的寫入（target 陣列）；空陣列＝可以儲存 */
export function useWeeklyWrites(classId) {
  const key = String(classId);
  return useSyncExternalStore(subscribe, () => pendingByClass.get(key) ?? IDLE);
}
