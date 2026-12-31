/**
 * sw.test.js
 * 驗證 public/sw.js 的推播與通知點擊行為：只有掛著 JobsProvider 的登入後
 * 頁面才會處理訊息。client.url 不隨 SPA 換頁更新，不能用網址分辨登入頁與
 * 登入後頁面，所以要經 MessageChannel ping 分頁、收到 pong 才算登入後分頁；
 * Grafana、文件等 nginx 直送路徑則直接排除。
 */

import { describe, expect, test, vi } from "vitest";

import swSource from "../../public/sw.js?raw";

const ORIGIN = "https://skylab.example";

function fakeClient(
  url,
  { focused = false, visibilityState = "visible", respondsToPing = false } = {},
) {
  const client = {
    url,
    focused,
    visibilityState,
    focus: vi.fn(async () => client),
    postMessage: vi.fn((message, transfer) => {
      // 模擬掛著 JobsProvider 的頁面：收到 ping 就經 MessageChannel 回 pong
      if (
        respondsToPing
        && message?.type === "skylab:ping"
        && Array.isArray(transfer)
        && typeof transfer[0]?.postMessage === "function"
      ) {
        transfer[0].postMessage({ type: "skylab:pong" });
      }
    }),
  };
  return client;
}

function loadServiceWorker(clients) {
  const handlers = new Map();
  const self = {
    location: { origin: ORIGIN },
    skipWaiting: vi.fn(),
    clients: {
      claim: vi.fn(async () => {}),
      matchAll: vi.fn(async () => clients),
      openWindow: vi.fn(async () => null),
    },
    registration: {
      showNotification: vi.fn(async () => {}),
      getNotifications: vi.fn(async () => [{ close: vi.fn() }]),
    },
    addEventListener: (type, handler) => handlers.set(type, handler),
  };
  new Function("self", swSource)(self);
  return { self, handlers };
}

async function dispatchPush(handlers, payload) {
  let pending;
  handlers.get("push")({
    data: { json: () => payload },
    waitUntil: (promise) => {
      pending = promise;
    },
  });
  await pending;
}

async function dispatchNotificationClick(handlers, data) {
  let pending;
  const notification = { data, close: vi.fn() };
  handlers.get("notificationclick")({
    notification,
    waitUntil: (promise) => {
      pending = promise;
    },
  });
  await pending;
  return notification;
}

describe("sw.js push", () => {
  const payload = { title: "建立完成", body: "機器已就緒", tag: "job-1", url: "/jobs?job=1", kind: "job", id: "1" };

  test("只有 Grafana 分頁聚焦時仍顯示系統通知，不誤認前景已有 toast", async () => {
    const { self, handlers } = loadServiceWorker([
      fakeClient(`${ORIGIN}/grafana/d/abc`, { focused: true }),
    ]);

    await dispatchPush(handlers, payload);

    expect(self.registration.showNotification).toHaveBeenCalledTimes(1);
    const [, options] = self.registration.showNotification.mock.calls[0];
    expect(options.body).toBe("機器已就緒");
    expect(options.silent).not.toBe(true);
    expect(self.registration.getNotifications).not.toHaveBeenCalled();
  });

  test("client.url 是 /login 但頁面沒有回覆 ping 時仍顯示系統通知", async () => {
    const { self, handlers } = loadServiceWorker([
      fakeClient(`${ORIGIN}/login`, { focused: true, respondsToPing: false }),
    ]);

    await dispatchPush(handlers, payload);

    expect(self.registration.showNotification).toHaveBeenCalledTimes(1);
    const [, options] = self.registration.showNotification.mock.calls[0];
    expect(options.body).toBe("機器已就緒");
    expect(options.silent).not.toBe(true);
  });

  test("client.url 是 /login 但頁面已登入（回覆 ping）時只補佔位通知", async () => {
    // 從 /login 登入進來的分頁 url 會永遠停在 /login，不能用網址排除
    const { self, handlers } = loadServiceWorker([
      fakeClient(`${ORIGIN}/login`, { focused: true, respondsToPing: true }),
    ]);

    await dispatchPush(handlers, payload);

    expect(self.registration.showNotification).toHaveBeenCalledTimes(1);
    const [, options] = self.registration.showNotification.mock.calls[0];
    expect(options.body).toBe("");
    expect(options.silent).toBe(true);
    expect(self.registration.getNotifications).toHaveBeenCalledWith({ tag: "skylab-placeholder" });
  });

  test("登入後頁面聚焦時只補一則立刻關掉的佔位通知", async () => {
    const { self, handlers } = loadServiceWorker([
      fakeClient(`${ORIGIN}/dashboard`, { focused: true, respondsToPing: true }),
    ]);

    await dispatchPush(handlers, payload);

    expect(self.registration.showNotification).toHaveBeenCalledTimes(1);
    const [, options] = self.registration.showNotification.mock.calls[0];
    expect(options.body).toBe("");
    expect(options.silent).toBe(true);
    expect(self.registration.getNotifications).toHaveBeenCalledWith({ tag: "skylab-placeholder" });
  });

  test("client.url 是 /dashboard 但沒有回覆 ping 時仍顯示系統通知", async () => {
    // 例如從首頁被轉到登入頁的分頁 url 還是首頁，不能用網址誤認已登入
    const { self, handlers } = loadServiceWorker([
      fakeClient(`${ORIGIN}/dashboard`, { focused: true, respondsToPing: false }),
    ]);

    await dispatchPush(handlers, payload);

    expect(self.registration.showNotification).toHaveBeenCalledTimes(1);
    const [, options] = self.registration.showNotification.mock.calls[0];
    expect(options.body).toBe("機器已就緒");
    expect(options.silent).not.toBe(true);
  });
});

describe("sw.js notificationclick", () => {
  const jobData = { url: "/jobs?job=1", kind: "job", id: "1" };

  test("Grafana 分頁排在前面時仍選登入後分頁送訊息", async () => {
    const grafana = fakeClient(`${ORIGIN}/grafana/d/abc`);
    const app = fakeClient(`${ORIGIN}/my-resources`, { respondsToPing: true });
    const { self, handlers } = loadServiceWorker([grafana, app]);

    await dispatchNotificationClick(handlers, jobData);

    expect(grafana.focus).not.toHaveBeenCalled();
    expect(grafana.postMessage).not.toHaveBeenCalled();
    expect(app.focus).toHaveBeenCalledTimes(1);
    expect(app.postMessage).toHaveBeenCalledWith({ type: "skylab:open-job", jobId: "1", url: "/jobs?job=1" });
    expect(self.clients.openWindow).not.toHaveBeenCalled();
  });

  test("沒有登入後分頁時開新視窗，不聚焦 Grafana／文件／登入頁", async () => {
    const grafana = fakeClient(`${ORIGIN}/grafana/d/abc`);
    const docs = fakeClient(`${ORIGIN}/docs`);
    const login = fakeClient(`${ORIGIN}/login`);
    const { self, handlers } = loadServiceWorker([grafana, docs, login]);

    await dispatchNotificationClick(handlers, jobData);

    expect(grafana.focus).not.toHaveBeenCalled();
    expect(docs.focus).not.toHaveBeenCalled();
    expect(login.focus).not.toHaveBeenCalled();
    expect(self.clients.openWindow).toHaveBeenCalledWith(`${ORIGIN}/jobs?job=1`);
  });

  test("只有登入後分頁時聚焦並送任務訊息", async () => {
    const app = fakeClient(`${ORIGIN}/dashboard`, { respondsToPing: true });
    const { self, handlers } = loadServiceWorker([app]);

    await dispatchNotificationClick(handlers, jobData);

    expect(app.focus).toHaveBeenCalledTimes(1);
    expect(app.postMessage).toHaveBeenCalledWith({ type: "skylab:open-job", jobId: "1", url: "/jobs?job=1" });
    expect(self.clients.openWindow).not.toHaveBeenCalled();
  });

  test("client.url 是 /login 但頁面已登入（回覆 ping）時聚焦該分頁且不開新視窗", async () => {
    const app = fakeClient(`${ORIGIN}/login`, { respondsToPing: true });
    const { self, handlers } = loadServiceWorker([app]);

    await dispatchNotificationClick(handlers, jobData);

    expect(app.postMessage).toHaveBeenCalledWith(
      { type: "skylab:ping" },
      expect.any(Array),
    );
    expect(app.focus).toHaveBeenCalledTimes(1);
    expect(app.postMessage).toHaveBeenCalledWith({ type: "skylab:open-job", jobId: "1", url: "/jobs?job=1" });
    expect(self.clients.openWindow).not.toHaveBeenCalled();
  });

  test("client.url 是 /dashboard 但沒有回覆 ping 時開新視窗，不聚焦該分頁", async () => {
    const app = fakeClient(`${ORIGIN}/dashboard`, { respondsToPing: false });
    const { self, handlers } = loadServiceWorker([app]);

    await dispatchNotificationClick(handlers, jobData);

    expect(app.focus).not.toHaveBeenCalled();
    expect(app.postMessage).not.toHaveBeenCalledWith(
      expect.objectContaining({ type: "skylab:open-job" }),
    );
    expect(self.clients.openWindow).toHaveBeenCalledWith(`${ORIGIN}/jobs?job=1`);
  });

  test("非任務通知在沒有登入後分頁時開新視窗到目標路徑", async () => {
    const login = fakeClient(`${ORIGIN}/login`);
    const { self, handlers } = loadServiceWorker([login]);

    await dispatchNotificationClick(handlers, { url: "/my-requests", kind: "reminder" });

    expect(login.focus).not.toHaveBeenCalled();
    expect(self.clients.openWindow).toHaveBeenCalledWith(`${ORIGIN}/my-requests`);
  });

  test("提醒通知在有登入後分頁時送 open-reminder 訊息，頁面才能標已讀", async () => {
    const app = fakeClient(`${ORIGIN}/dashboard`, { respondsToPing: true });
    const { self, handlers } = loadServiceWorker([app]);

    await dispatchNotificationClick(handlers, { url: "/classes", kind: "reminder", id: "r1" });

    expect(app.focus).toHaveBeenCalledTimes(1);
    expect(app.postMessage).toHaveBeenCalledWith({ type: "skylab:open-reminder", reminderId: "r1", url: "/classes" });
    expect(self.clients.openWindow).not.toHaveBeenCalled();
  });

  test("沒有 data 的通知維持原本行為：聚焦並送 navigate", async () => {
    const app = fakeClient(`${ORIGIN}/dashboard`, { respondsToPing: true });
    const { self, handlers } = loadServiceWorker([app]);

    await dispatchNotificationClick(handlers, { url: "/my-requests" });

    expect(app.focus).toHaveBeenCalledTimes(1);
    expect(app.postMessage).toHaveBeenCalledWith({ type: "skylab:navigate", url: "/my-requests" });
    expect(self.clients.openWindow).not.toHaveBeenCalled();
  });
});
