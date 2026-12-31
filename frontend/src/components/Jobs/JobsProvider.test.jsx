// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import { toast } from "sonner";
import { createTestQueryClient, withQueryClient } from "../../queries/testing";
import { jobKeys } from "../../queries/jobs";
import JobsProvider, { useJobs } from "./JobsProvider";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listReminders: vi.fn(),
  connect: vi.fn(),
  t: (key) => key,
  confirmLeave: vi.fn(),
  showNotification: vi.fn(),
  showNotificationAsync: vi.fn(),
  isPushSubscribed: vi.fn(),
  pushSupported: false,
  inBackground: false,
  requestPermission: vi.fn(),
  subscribePush: vi.fn(),
  unsubscribePush: vi.fn(),
  sendTestPush: vi.fn(),
  setEnabled: vi.fn(),
  desktopPermission: "denied",
  desktopSupported: false,
  desktopPromptDismissed: true,
  desktopPrefEnabled: false,
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("sonner", () => ({ toast: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn(), dismiss: vi.fn() }) }));
vi.mock("../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "admin" } }) }));
vi.mock("../../contexts/UnsavedChangesContext", () => ({
  useUnsavedChangesOptional: () => ({ confirmLeave: mocks.confirmLeave }),
}));
vi.mock("../../services/auth", () => ({ AuthStorage: { getAccessToken: () => "token" } }));
vi.mock("../../services/browserNotifications", () => ({
  dismissPrompt: vi.fn(),
  getPermission: () => mocks.desktopPermission,
  isEnabled: () => mocks.desktopPrefEnabled,
  isPageInBackground: () => mocks.inBackground,
  isPromptDismissed: () => mocks.desktopPromptDismissed,
  isSupported: () => mocks.desktopSupported,
  requestPermission: mocks.requestPermission,
  setEnabled: mocks.setEnabled,
  showNotification: mocks.showNotification,
  showNotificationAsync: mocks.showNotificationAsync,
}));
vi.mock("../../services/webPush", () => ({
  isPushSupported: () => mocks.pushSupported,
  isPushSubscribed: mocks.isPushSubscribed,
  sendTestPush: mocks.sendTestPush,
  subscribePush: mocks.subscribePush,
  unsubscribePush: mocks.unsubscribePush,
}));
vi.mock("../../services/jobs", () => ({
  JobsService: { list: mocks.list },
  connectJobsWebSocket: (...args) => mocks.connect(...args),
}));
vi.mock("../../services/courses", () => ({
  CoursesService: { listReminders: mocks.listReminders },
}));
vi.mock("./JobDetailDialog", () => ({ default: () => null }));

const RUNNING_KEY = jobKeys.list({ statuses: ["running"], limit: 200, historyDays: 30 });

let host;
let root;
let client;
let ctx;
let ws;
let currentPath;

function Probe() {
  ctx = useJobs();
  currentPath = useLocation().pathname;
  return null;
}

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function mount() {
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter>
        <JobsProvider><Probe /></JobsProvider>
      </MemoryRouter>,
      client,
    ));
  });
  await flush();
}

const running = (id) => ({ id, kind: "deletion", status: "running", title: id });

function restObserver() {
  return client.getQueryCache().find({ queryKey: RUNNING_KEY }).observers[0];
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  localStorage.clear();
  mocks.t = (key) => key;
  mocks.confirmLeave.mockResolvedValue(true);
  mocks.isPushSubscribed.mockResolvedValue(false);
  mocks.pushSupported = false;
  mocks.inBackground = false;
  mocks.requestPermission.mockResolvedValue("granted");
  mocks.subscribePush.mockResolvedValue("subscribed");
  mocks.unsubscribePush.mockResolvedValue(false);
  mocks.sendTestPush.mockResolvedValue({ sent: 1, removed: 0 });
  mocks.showNotificationAsync.mockResolvedValue(true);
  mocks.desktopPermission = "denied";
  mocks.desktopSupported = false;
  mocks.desktopPromptDismissed = true;
  mocks.desktopPrefEnabled = false;
  ws = null;
  mocks.connect.mockImplementation((token, onSnapshot, options) => {
    ws = { onSnapshot, onStatusChange: options.onStatusChange };
    return () => {};
  });
  mocks.listReminders.mockResolvedValue([]);
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
});

describe("REST fallback for running jobs", () => {
  test("loads running jobs once on mount", async () => {
    mocks.list.mockResolvedValue({ items: [running("a")] });
    await mount();

    expect(mocks.list).toHaveBeenCalledTimes(1);
    expect(mocks.list).toHaveBeenCalledWith({ statuses: ["running"], limit: 200, historyDays: 30 });
    expect(ctx.items).toEqual([running("a")]);
  });

  test("polls every 15 seconds only while the WebSocket is down, and never on window focus", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    expect(restObserver().options.refetchInterval).toBe(15_000);
    expect(restObserver().options.refetchOnWindowFocus).toBe(false);

    await act(async () => ws.onStatusChange(true));
    await flush();
    expect(restObserver().options.refetchInterval).toBe(false);
    expect(mocks.list).toHaveBeenCalledTimes(1);
  });

  test("a WebSocket disconnect triggers an immediate REST refresh and resumes polling", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    await act(async () => ws.onStatusChange(true));
    await flush();

    await act(async () => ws.onStatusChange(false));
    await flush();
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(restObserver().options.refetchInterval).toBe(15_000);
  });

  test("every successful REST response is written back, even when identical to the previous one", async () => {
    /* REST [a] → WS 推來 [a, b] → 斷線補抓 REST 又是 [a]：b 已結束，items 要回到 [a] */
    mocks.list.mockResolvedValue({ items: [running("a")] });
    await mount();
    await act(async () => ws.onSnapshot({ items: [running("a"), running("b")] }));
    expect(ctx.items).toEqual([running("a"), running("b")]);

    await act(async () => ws.onStatusChange(false));
    await flush();
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(ctx.items).toEqual([running("a")]);
  });

  test("a failed REST refresh keeps the current items", async () => {
    mocks.list
      .mockResolvedValueOnce({ items: [running("a")] })
      .mockRejectedValueOnce(new Error("502"));
    await mount();

    await act(async () => { await client.refetchQueries({ queryKey: RUNNING_KEY }); });
    await flush();
    expect(ctx.items).toEqual([running("a")]);
  });
});

describe("job completion toasts", () => {
  /* 第一份快照只建基準；第二份同一個任務變成 completed 才通知 */
  async function finish(job) {
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    await act(async () => ws.onSnapshot({ items: [{ ...running("job-1"), kind: "resource_reset" }] }));
    await act(async () => ws.onSnapshot({ items: [{ id: "job-1", kind: "resource_reset", status: "completed", ...job }] }));
  }

  test("a completed job with a warning shows a warning toast with that text", async () => {
    await finish({ title: "重置：VMID 101", message: "顯卡沒有恢復", warning: "顯卡沒有恢復" });

    expect(toast.success).not.toHaveBeenCalled();
    expect(toast.warning).toHaveBeenCalledTimes(1);
    const [title, options] = toast.warning.mock.calls[0];
    expect(title).toBe("JobsProvider.jobCompleted");
    expect(options.description).toBe("顯卡沒有恢復");
  });

  test("a completed job with only a message (no warning) keeps the plain success toast", async () => {
    await finish({ title: "規格變更：VMID 101（cpu）", message: "need more cores", warning: null });

    expect(toast.warning).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledTimes(1);
    const [title, options] = toast.success.mock.calls[0];
    expect(title).toBe("JobsProvider.jobCompleted");
    expect(options.description).toBe("規格變更：VMID 101（cpu）");
  });
});

describe("job rejection toasts", () => {
  /* 第一份快照任務是 pending（等審核）；第二份變成 rejected 才通知 */
  async function reject(job) {
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    await act(async () => ws.onSnapshot({ items: [{ id: "job-1", kind: "vm_request", status: "pending", title: "VM 申請：VMID 101" }] }));
    await act(async () => ws.onSnapshot({ items: [{ id: "job-1", kind: "vm_request", status: "rejected", ...job }] }));
  }

  test("a job rejected from pending shows a warning toast with the review note, not an error", async () => {
    await reject({ title: "VM 申請：VMID 101", message: "資源不足，請改期" });

    expect(toast.error).not.toHaveBeenCalled();
    expect(toast.warning).toHaveBeenCalledTimes(1);
    const [title, options] = toast.warning.mock.calls[0];
    expect(title).toBe("JobsProvider.jobRejected");
    expect(options.description).toBe("資源不足，請改期");
  });

  test("a rejected job without a review note falls back to the job title", async () => {
    await reject({ title: "VM 申請：VMID 101", message: null });

    expect(toast.error).not.toHaveBeenCalled();
    expect(toast.warning).toHaveBeenCalledTimes(1);
    const [title, options] = toast.warning.mock.calls[0];
    expect(title).toBe("JobsProvider.jobRejected");
    expect(options.description).toBe("VM 申請：VMID 101");
  });
});

describe("reminders", () => {
  test("load once, refresh on demand and follow WebSocket snapshots", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    mocks.listReminders
      .mockResolvedValueOnce([{ id: "r1", title: "t1" }])
      .mockResolvedValueOnce([{ id: "r1", title: "t1" }, { id: "r2", title: "t2" }]);
    await mount();
    expect(ctx.reminders).toEqual([{ id: "r1", title: "t1" }]);

    await act(async () => { await ctx.refreshReminders(); });
    await flush();
    expect(mocks.listReminders).toHaveBeenCalledTimes(2);
    expect(ctx.reminders.map((r) => r.id)).toEqual(["r1", "r2"]);

    await act(async () => ws.onSnapshot({ items: [], reminders: [{ id: "r3", title: "t3" }] }));
    expect(ctx.reminders.map((r) => r.id)).toEqual(["r3"]);
  });

  test("a failed first load falls back to an empty list instead of staying unloaded", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    mocks.listReminders.mockRejectedValue(new Error("403"));
    await mount();
    expect(ctx.reminders).toEqual([]);
  });
});

describe("Service Worker ping", () => {
  test("replies pong on the MessageChannel port so the Service Worker knows this is a logged-in page", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    const listeners = new Map();
    Object.defineProperty(window.navigator, "serviceWorker", {
      value: {
        addEventListener: vi.fn((type, handler) => listeners.set(type, handler)),
        removeEventListener: vi.fn((type) => listeners.delete(type)),
      },
      configurable: true,
    });
    await mount();

    const onMessage = listeners.get("message");
    expect(typeof onMessage).toBe("function");
    const reply = vi.fn();
    onMessage({ data: { type: "skylab:ping" }, ports: [{ postMessage: reply }] });

    expect(reply).toHaveBeenCalledTimes(1);
    expect(reply).toHaveBeenCalledWith({ type: "skylab:pong" });
  });

  test("a ping without a MessageChannel port does not throw", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    const listeners = new Map();
    Object.defineProperty(window.navigator, "serviceWorker", {
      value: {
        addEventListener: vi.fn((type, handler) => listeners.set(type, handler)),
        removeEventListener: vi.fn((type) => listeners.delete(type)),
      },
      configurable: true,
    });
    await mount();

    const onMessage = listeners.get("message");
    expect(() => onMessage({ data: { type: "skylab:ping" }, ports: [] })).not.toThrow();
  });
});

describe("job notifications after a language switch", () => {
  test("a transition toast uses the t from the latest render, not the mount-time one", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    await act(async () => ws.onSnapshot({ items: [running("job-1")] }));

    // 切換語言後重新渲染（新任務進來），WS callback 仍是掛載時的閉包
    mocks.t = (key) => `new:${key}`;
    await act(async () => ws.onSnapshot({ items: [running("job-1"), running("job-2")] }));
    await act(async () => {
      ws.onSnapshot({ items: [{ id: "job-1", kind: "deletion", status: "completed", title: "job-1" }] });
    });

    expect(toast.success).toHaveBeenCalledTimes(1);
    expect(toast.success.mock.calls[0][0]).toBe("new:JobsProvider.jobCompleted");
  });
});

describe("desktop fallback when Web Push is subscribed", () => {
  async function mountSubscribed() {
    mocks.pushSupported = true;
    mocks.desktopPermission = "granted";
    mocks.desktopPrefEnabled = true;
    mocks.isPushSubscribed.mockResolvedValue(true);
    mocks.subscribePush.mockResolvedValue("subscribed");
    mocks.inBackground = true;
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    await flush();
  }

  test("another user's finished job still gets a desktop notification", async () => {
    await mountSubscribed();
    await act(async () => {
      ws.onSnapshot({ items: [{ id: "job-1", kind: "deletion", status: "running", title: "job-1", user_id: "u2" }] });
    });
    await act(async () => {
      ws.onSnapshot({ items: [{ id: "job-1", kind: "deletion", status: "completed", title: "job-1", user_id: "u2" }] });
    });

    expect(mocks.showNotification).toHaveBeenCalledTimes(1);
    expect(mocks.showNotification.mock.calls[0][0]).toBe("JobsProvider.jobCompleted");
  });

  test("the current user's finished job is left to Web Push", async () => {
    await mountSubscribed();
    await act(async () => {
      ws.onSnapshot({ items: [{ id: "job-1", kind: "deletion", status: "running", title: "job-1", user_id: "u1" }] });
    });
    await act(async () => {
      ws.onSnapshot({ items: [{ id: "job-1", kind: "deletion", status: "completed", title: "job-1", user_id: "u1" }] });
    });

    expect(mocks.showNotification).not.toHaveBeenCalled();
    expect(toast.success).toHaveBeenCalledTimes(1);
  });
});

describe("navigating from a system notification", () => {
  function installServiceWorker() {
    const listeners = new Map();
    Object.defineProperty(window.navigator, "serviceWorker", {
      value: {
        addEventListener: vi.fn((type, handler) => listeners.set(type, handler)),
        removeEventListener: vi.fn((type) => listeners.delete(type)),
      },
      configurable: true,
    });
    return listeners;
  }

  test("a Service Worker navigate stays put when leaving is declined", async () => {
    const listeners = installServiceWorker();
    mocks.confirmLeave.mockResolvedValue(false);
    mocks.list.mockResolvedValue({ items: [] });
    await mount();

    await act(async () => {
      listeners.get("message")({ data: { type: "skylab:navigate", url: "/my-requests" } });
    });
    await flush();

    expect(mocks.confirmLeave).toHaveBeenCalledTimes(1);
    expect(currentPath).toBe("/");
  });

  test("a Service Worker navigate goes through once leaving is confirmed", async () => {
    const listeners = installServiceWorker();
    mocks.list.mockResolvedValue({ items: [] });
    await mount();

    await act(async () => {
      listeners.get("message")({ data: { type: "skylab:navigate", url: "/my-requests" } });
    });
    await flush();

    expect(currentPath).toBe("/my-requests");
  });

  async function showReminderNotification() {
    mocks.inBackground = true;
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    await act(async () => ws.onSnapshot({ items: [], reminders: [] }));
    await act(async () => {
      ws.onSnapshot({
        items: [],
        reminders: [{ id: "r1", title: "機器即將到期", description: "明天到期", target: "/classes" }],
      });
    });
    expect(mocks.showNotification).toHaveBeenCalledTimes(1);
    return mocks.showNotification.mock.calls[0][1].onClick;
  }

  test("clicking a reminder notification stays put when leaving is declined", async () => {
    mocks.confirmLeave.mockResolvedValue(false);
    const onClick = await showReminderNotification();

    await act(async () => {
      await onClick();
    });
    await flush();

    expect(mocks.confirmLeave).toHaveBeenCalledTimes(1);
    expect(currentPath).toBe("/");
  });

  test("clicking a reminder notification navigates once leaving is confirmed", async () => {
    const onClick = await showReminderNotification();

    await act(async () => {
      await onClick();
    });
    await flush();

    expect(currentPath).toBe("/classes");
  });

  test("reminder desktop notifications carry kind, id and target for the Service Worker fallback", async () => {
    await showReminderNotification();

    expect(mocks.showNotification).toHaveBeenCalledTimes(1);
    expect(mocks.showNotification.mock.calls[0][1].data).toEqual({
      kind: "reminder",
      id: "r1",
      url: "/classes",
    });
  });

  test("finished-job desktop notifications carry kind, id and the job detail url", async () => {
    mocks.inBackground = true;
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    await act(async () => ws.onSnapshot({ items: [running("job-1")] }));
    await act(async () => {
      ws.onSnapshot({ items: [{ id: "job-1", kind: "deletion", status: "completed", title: "job-1" }] });
    });

    expect(mocks.showNotification).toHaveBeenCalledTimes(1);
    expect(mocks.showNotification.mock.calls[0][1].data).toEqual({
      kind: "job",
      id: "job-1",
      url: "/jobs?job=job-1",
    });
  });

  test("a Service Worker open-reminder message marks the reminder read and navigates", async () => {
    const listeners = installServiceWorker();
    mocks.list.mockResolvedValue({ items: [] });
    await mount();

    await act(async () => {
      listeners.get("message")({ data: { type: "skylab:open-reminder", reminderId: "r1", url: "/classes" } });
    });
    await flush();

    expect(ctx.readReminderIds).toContain("r1");
    expect(currentPath).toBe("/classes");
  });
});

describe("read reminders across tabs", () => {
  const STORAGE_KEY = "skylab:student-reminders:v1:u1";
  const stored = () => JSON.parse(localStorage.getItem(STORAGE_KEY) ?? "[]");

  test("marking one read keeps ids another tab already wrote", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    expect(ctx.readReminderIds).toEqual([]);
    // 另一個分頁先把 r1 標成已讀（這個分頁記憶體裡還沒有）
    localStorage.setItem(STORAGE_KEY, JSON.stringify(["r1"]));

    await act(async () => {
      ctx.markReminderRead("r2");
    });
    await flush();

    expect(ctx.readReminderIds).toEqual(["r1", "r2"]);
    expect(stored()).toEqual(["r1", "r2"]);
  });

  test("marking all read keeps ids stored by another tab", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    mocks.listReminders.mockResolvedValue([{ id: "r1", title: "t1" }, { id: "r2", title: "t2" }]);
    await mount();
    localStorage.setItem(STORAGE_KEY, JSON.stringify(["r9"]));

    await act(async () => {
      ctx.markAllRemindersRead();
    });
    await flush();

    expect(stored()).toEqual(expect.arrayContaining(["r9", "r1", "r2"]));
    expect(ctx.readReminderIds).toEqual(expect.arrayContaining(["r9", "r1", "r2"]));
  });

  test("a storage event from another tab refreshes the read list", async () => {
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    localStorage.setItem(STORAGE_KEY, JSON.stringify(["r9"]));
    const event = new Event("storage");
    Object.defineProperty(event, "key", { value: STORAGE_KEY });

    await act(async () => {
      window.dispatchEvent(event);
    });

    expect(ctx.readReminderIds).toEqual(["r9"]);
  });
});

describe("desktop notification toggle", () => {
  async function mountForDesktop() {
    mocks.pushSupported = true;
    mocks.desktopPermission = "granted";
    mocks.desktopPrefEnabled = false;
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    await flush();
  }

  test("disabling while subscribePush is still pending cancels the pending enable", async () => {
    await mountForDesktop();
    let resolveSubscribe;
    mocks.subscribePush.mockImplementation(
      () => new Promise((resolve) => { resolveSubscribe = resolve; }),
    );

    let enablePromise;
    await act(async () => {
      enablePromise = ctx.desktopNotifications.enable();
    });
    await flush();
    expect(mocks.subscribePush).toHaveBeenCalledTimes(1);

    await act(async () => {
      await ctx.desktopNotifications.disable();
    });
    // 關閉當下的退訂發生在訂閱建立之前，算是撈不到訂閱
    expect(mocks.unsubscribePush).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveSubscribe("subscribed");
      await enablePromise;
    });
    await flush();

    // 訂閱回來後發現意圖已改成關，必須再退訂一次，且不送測試推播也不報成功
    expect(mocks.unsubscribePush).toHaveBeenCalledTimes(2);
    expect(mocks.sendTestPush).not.toHaveBeenCalled();
    expect(mocks.showNotification).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
    expect(ctx.desktopNotifications.enabled).toBe(false);
    expect(ctx.desktopNotifications.push).toBe("unsubscribed");
  });

  test("disabling does not report unsubscribed when the subscription is still there", async () => {
    await mountForDesktop();
    mocks.unsubscribePush.mockResolvedValue(false);
    mocks.isPushSubscribed.mockResolvedValue(true);

    await act(async () => {
      await ctx.desktopNotifications.disable();
    });

    expect(ctx.desktopNotifications.push).toBe("subscribed");
  });

  test("disabling reports unsubscribed when the subscription is really gone", async () => {
    await mountForDesktop();
    mocks.unsubscribePush.mockResolvedValue(true);

    await act(async () => {
      await ctx.desktopNotifications.disable();
    });

    expect(ctx.desktopNotifications.push).toBe("unsubscribed");
  });

  test("login alignment unsubscribes a leftover subscription when the preference is off", async () => {
    mocks.pushSupported = true;
    mocks.desktopPermission = "granted";
    mocks.desktopPrefEnabled = false;
    mocks.isPushSubscribed.mockResolvedValue(true);
    mocks.unsubscribePush.mockResolvedValue(true);
    mocks.list.mockResolvedValue({ items: [] });
    await mount();
    await flush();
    await flush();

    expect(mocks.unsubscribePush).toHaveBeenCalledTimes(1);
    expect(ctx.desktopNotifications.push).toBe("unsubscribed");
  });

  test("enabling falls back to a local demo when the test push sends nothing", async () => {
    await mountForDesktop();
    mocks.sendTestPush.mockResolvedValue({ sent: 0, removed: 0 });

    await act(async () => {
      await ctx.desktopNotifications.enable();
    });
    await flush();

    expect(mocks.sendTestPush).toHaveBeenCalledTimes(1);
    expect(mocks.showNotificationAsync).toHaveBeenCalledTimes(1);
    expect(mocks.showNotificationAsync.mock.calls[0][0]).toBe("JobsProvider.desktopEnabledTitle");
    // 推播鏈不通時不標成已訂閱，讓頁面之後自己補背景通知
    expect(ctx.desktopNotifications.push).toBe("unsubscribed");
    expect(toast.success).toHaveBeenCalledTimes(1);
  });

  test("enabling does not claim success when the local demo cannot be delivered", async () => {
    await mountForDesktop();
    mocks.sendTestPush.mockResolvedValue({ sent: 0, removed: 0 });
    mocks.showNotificationAsync.mockResolvedValue(false);

    await act(async () => {
      await ctx.desktopNotifications.enable();
    });
    await flush();

    expect(toast.success).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledWith("JobsProvider.desktopDemoFailed");
    expect(ctx.desktopNotifications.enabled).toBe(false);
    expect(ctx.desktopNotifications.push).toBe("unsubscribed");
  });

  test("enabling keeps the subscribed state when the test push is delivered", async () => {
    await mountForDesktop();
    mocks.sendTestPush.mockResolvedValue({ sent: 1, removed: 0 });

    await act(async () => {
      await ctx.desktopNotifications.enable();
    });
    await flush();

    expect(mocks.showNotification).not.toHaveBeenCalled();
    expect(mocks.showNotificationAsync).not.toHaveBeenCalled();
    expect(ctx.desktopNotifications.push).toBe("subscribed");
  });
});

describe("desktop notification prompt", () => {
  test("unmounting dismisses the prompt toast so it cannot be clicked after logout", async () => {
    mocks.desktopSupported = true;
    mocks.desktopPermission = "default";
    mocks.desktopPrefEnabled = true;
    mocks.desktopPromptDismissed = false;
    mocks.list.mockResolvedValue({ items: [] });
    await mount();

    act(() => root.unmount());

    expect(toast.dismiss).toHaveBeenCalledWith("desktop-notifications-prompt");
  });
});
