// @vitest-environment happy-dom
/**
 * sentry.test.js
 * 驗證前端 Sentry 只有在建置時帶 VITE_SENTRY_DSN 才載入，並把 React 錯誤帶 componentStack 回報。
 *
 * 用真的 @sentry/react SDK，只把 transport 換成記錄用的假實作：事件還是由真 SDK
 * 組裝、序列化，transport 是唯一的出口，換掉它就不會真的連到 Sentry 伺服器。
 */

import { afterEach, describe, expect, test, vi } from "vitest";

// 送出的 envelope 全部收在這裡，transport 的 send 是同步記錄、回傳假的 200
const sentEnvelopes = [];
const fakeTransport = {
  send: vi.fn(async (envelope) => {
    sentEnvelopes.push(envelope);
    return { statusCode: 200 };
  }),
  flush: vi.fn(async () => true),
};

// 記錄 sentry.js 傳給 SDK 的原始 init 選項（注入 transport 之前的那份）
const initCalls = [];

vi.mock("@sentry/react", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    init: (options) => {
      initCalls.push(options);
      return actual.init({ ...options, transport: () => fakeTransport });
    },
  };
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
  vi.clearAllMocks();
  initCalls.length = 0;
  sentEnvelopes.length = 0;
});

/** 從收到的 envelope 裡取出所有 event 的內容（session 等其他項目不算） */
function eventPayloads() {
  const payloads = [];
  const visit = (node) => {
    if (!Array.isArray(node)) return;
    if (node[0]?.type === "event" && node.length >= 2) {
      payloads.push(node[1]);
      return;
    }
    node.forEach(visit);
  };
  sentEnvelopes.forEach(visit);
  return payloads;
}

describe("utils/sentry", () => {
  test("沒有 DSN 時不載入 SDK、回報是 no-op", async () => {
    vi.stubEnv("VITE_SENTRY_DSN", "");
    const { initSentry, reportError } = await import("./sentry");

    expect(initSentry()).toBeNull();
    reportError(new Error("ignored"));
    await Promise.resolve();
    expect(initCalls).toHaveLength(0);
    expect(sentEnvelopes).toHaveLength(0);
  });

  test("有 DSN 時只初始化一次，並依是否有 componentStack 選擇回報方式", async () => {
    vi.stubEnv("VITE_SENTRY_DSN", "https://public@example.ingest.sentry.io/1");
    vi.stubEnv("VITE_SENTRY_ENVIRONMENT", "staging");
    const { initSentry, reportError } = await import("./sentry");

    await initSentry();
    await initSentry();
    expect(initCalls).toHaveLength(1);
    const initOptions = initCalls[0];
    expect(initOptions).toMatchObject({
      dsn: "https://public@example.ingest.sentry.io/1",
      environment: "staging",
      /* 11.x 已移除 sendDefaultPii，改由 dataCollection 控制；四項都關才不會送 IP、cookie 等個資 */
      dataCollection: {
        userInfo: false,
        cookies: false,
        httpHeaders: false,
        urlQueryParams: false,
      },
    });
    expect(initOptions).not.toHaveProperty("sendDefaultPii");

    const plain = new Error("plain");
    reportError(plain);
    const renderError = new Error("render");
    reportError(renderError, { componentStack: "\n    at Broken" });
    await initSentry();
    await vi.waitFor(() => {
      expect(eventPayloads()).toHaveLength(2);
    });

    const [plainEvent, renderEvent] = eventPayloads();
    expect(plainEvent.exception.values).toHaveLength(1);
    expect(plainEvent.exception.values[0]).toMatchObject({
      type: "Error",
      value: "plain",
    });
    // 有 componentStack 時，SDK 會把 React ErrorBoundary 的錯誤串進例外鏈
    expect(renderEvent.exception.values).toHaveLength(2);
    expect(renderEvent.exception.values[0]).toMatchObject({
      type: "React ErrorBoundary Error",
      value: "render",
    });
    expect(renderEvent.exception.values[1]).toMatchObject({
      type: "Error",
      value: "render",
    });
  });

  test("送出的事件不讓 Relay 推測 IP：infer_ip 為 never", async () => {
    vi.stubEnv("VITE_SENTRY_DSN", "https://public@example.ingest.sentry.io/1");
    const { initSentry } = await import("./sentry");
    await initSentry();
    expect(initCalls).toHaveLength(1);

    // 只比對 init 選項只能證明傳了什麼，證明不了 SDK 現在還認得這些選項名稱。
    // 用 sentry.js 實際傳的那份選項建真的 BrowserClient（transport 換成假的，
    // 不會真的連到 Sentry），送出的事件才證明 dataCollection.userInfo: false
    // 還真的讓 SDK 把 infer_ip 設成 never。
    const { BrowserClient, getCurrentScope } = await import("@sentry/react");
    const client = new BrowserClient({
      ...initCalls[0],
      integrations: [],
      transport: () => fakeTransport,
    });
    const scope = getCurrentScope();
    scope.setClient(client);
    client.init();
    client.captureException(new Error("no-ip-inference"), undefined, scope);
    await vi.waitFor(() => {
      expect(eventPayloads()).toHaveLength(1);
    });

    const [event] = eventPayloads();
    expect(event.sdk.settings.infer_ip).toBe("never");
    expect(event).not.toHaveProperty("user");
    await client.close();
  });
});
