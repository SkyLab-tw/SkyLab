// 測試共用的小工具。頁面測試要包 QueryClient 時用 queries/testing.jsx 的 withQueryClient。
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, vi } from "vitest";

/** 目前這支測試的掛載點，由 setupRoot 建立。 */
export let host;
export let root;

/**
 * 每支測試前建立 host 與 root，測試後卸載並移除。
 * 放在檔案自己的 beforeEach／afterEach 之後：後置是倒著跑的，這樣會先卸載再還原其他替身。
 */
export function setupRoot() {
  beforeEach(() => {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
    host = document.createElement("div");
    document.body.append(host);
    root = createRoot(host);
  });
  afterEach(() => {
    act(() => root.unmount());
    host.remove();
  });
}

// 等一個 timer tick 再清 microtask：TanStack Query 以 macrotask 批次通知，只等 Promise 不夠。
async function drain(microtasks) {
  await new Promise((resolve) => setTimeout(resolve, 0));
  for (let i = 0; i < microtasks; i += 1) await Promise.resolve();
}

/** 等畫面把這一輪的查詢結果畫完。 */
export async function flush() {
  await act(() => drain(5));
}

/** 一次非同步之後還有一長串 then 時用。 */
export async function flushLong() {
  await act(() => drain(10));
}

/** 查詢會接著觸發下一支查詢時用：連續等三輪。 */
export async function flushChain() {
  for (let round = 0; round < 3; round += 1) await flush();
}

/** 不在 React 裡的程式用：只等非同步，不包 act。 */
export const flushPromises = () => drain(5);

/** 假計時器往前推，並讓畫面跟上。 */
export async function advance(ms) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

/** 可以從外面決定何時成功或失敗的 Promise。 */
export function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

export function fakeStorage() {
  const values = new Map();
  return {
    getItem: (key) => (values.has(key) ? values.get(key) : null),
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: (key) => values.delete(key),
  };
}

/** fetch 的假回應。 */
export const jsonRes = (status, body = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

/** 改輸入框的值並送出 input 事件（React 會攔 value 的 setter，要用原生的）。 */
export function setNativeValue(element, value) {
  Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), "value").set.call(element, value);
  element.dispatchEvent(new Event("input", { bubbles: true }));
}

/** 同 setNativeValue，並等畫面更新。 */
export function typeInto(element, value) {
  act(() => setNativeValue(element, value));
}

/** 輸入後會觸發非同步處理時用。 */
export async function typeIntoAsync(element, value) {
  await act(async () => setNativeValue(element, value));
}
