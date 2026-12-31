// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const storage = vi.hoisted(() => ({ sessionId: "s1", expiry: null }));

vi.mock("sonner", () => ({
  toast: { dismiss: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));
// t 必須是穩定參照（真實的 react-i18next 也是），否則 callback 依賴一直變會重跑 effect。
const i18nStub = vi.hoisted(() => ({ t: (key) => key }));
vi.mock("react-i18next", () => ({ useTranslation: () => i18nStub }));
vi.mock("../services/auth", () => ({
  AuthStorage: {
    getSnapshot: () => ({ sessionId: storage.sessionId, refreshToken: null }),
    isSameSession: ({ sessionId }) => sessionId === storage.sessionId,
    isLoggedIn: () => storage.sessionId !== null,
    getTokenExpiry: () => storage.expiry,
    clearTokens: () => { storage.sessionId = null; },
    setTokens: () => { storage.sessionId = "s2"; },
    isRelevantStorageKey: () => false,
    clearTokensIfCurrent: () => true,
  },
  loginLdap: vi.fn(),
  loginTotp: vi.fn(),
  turnstileHeaders: (token) => (token ? { "X-Turnstile-Token": token } : {}),
}));
vi.mock("../services/api", () => ({
  apiPost: vi.fn(() => Promise.resolve({})),
  apiPostForm: vi.fn(() => Promise.resolve({ access_token: "a", refresh_token: "r" })),
  refreshTokens: vi.fn(),
}));
vi.mock("../services/authSession", () => ({
  AuthSessionStatus: {
    CHECKING: "checking",
    AUTHENTICATED: "authenticated",
    ANONYMOUS: "anonymous",
    UNAVAILABLE: "unavailable",
  },
  restoreStoredSession: vi.fn(() => Promise.resolve({
    status: "authenticated",
    user: { id: "u" },
    error: null,
  })),
}));
vi.mock("../services/webPush", () => ({ unsubscribePush: vi.fn(() => Promise.resolve()) }));
vi.mock("../services/aiAssistant", () => ({
  AiAssistantService: { resetSurfaces: vi.fn() },
}));

import { AiAssistantService } from "../services/aiAssistant";
import { refreshTokens } from "../services/api";
import { restoreStoredSession } from "../services/authSession";
import { unsubscribePush } from "../services/webPush";
import { AuthProvider, useAuth } from "./AuthContext";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;
let auth;

function Grab() {
  auth = useAuth();
  return null;
}

beforeEach(async () => {
  storage.sessionId = "s1";
  storage.expiry = null;
  i18nStub.t = (key) => key;
  AiAssistantService.resetSurfaces.mockClear();
  unsubscribePush.mockClear();
  refreshTokens.mockReset();
  restoreStoredSession.mockImplementation(() => Promise.resolve({
    status: "authenticated",
    user: { id: "u" },
    error: null,
  }));
  sessionStorage.clear();
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => root.render(<AuthProvider><Grab /></AuthProvider>));
});

afterEach(async () => {
  vi.useRealTimers();
  await act(async () => root.unmount());
  document.body.innerHTML = "";
});

test("身分依附的 AI 畫面清單快取在登出、換帳號登入時清掉，同一個 session 重驗不清", async () => {
  // 初次還原 s1：快取歸屬從「無」變成 s1
  expect(AiAssistantService.resetSurfaces).toHaveBeenCalledTimes(1);

  // 同一個 session 重驗不必清
  await act(async () => { await auth.retrySession(); });
  expect(AiAssistantService.resetSurfaces).toHaveBeenCalledTimes(1);

  await act(async () => { auth.logout(); });
  expect(AiAssistantService.resetSurfaces).toHaveBeenCalledTimes(2);

  // 同一分頁用另一個帳號登入，新的 sessionId 也要清
  await act(async () => { await auth.login("student", "pw"); });
  expect(AiAssistantService.resetSurfaces).toHaveBeenCalledTimes(3);
});

test("主動登出才設 signedOut、登入後清掉，登入過期不設 signedOut 但記下過期前使用者", async () => {
  expect(auth.signedOut).toBe(false);
  expect(auth.expiredUserId).toBeNull();

  await act(async () => { auth.logout(); });
  expect(auth.signedOut).toBe(true);

  await act(async () => { await auth.login("student", "pw"); });
  expect(auth.signedOut).toBe(false);
  expect(auth.expiredUserId).toBeNull();

  await act(async () => { window.dispatchEvent(new Event("auth:unauthorized")); });
  expect(auth.signedOut).toBe(false);
  expect(auth.expiredUserId).toBe("u");
});

test("token 失效被踢出時也清快取", async () => {
  expect(AiAssistantService.resetSurfaces).toHaveBeenCalledTimes(1);
  await act(async () => { window.dispatchEvent(new Event("auth:unauthorized")); });
  expect(AiAssistantService.resetSurfaces).toHaveBeenCalledTimes(2);
});

const CHAT_KEY = "skylab:ai-assistant:chat:u";

test("助手對話重新整理後還在：還原 session 與同一個 session 重驗都不清，登出才清", async () => {
  // beforeEach 已經還原過 s1（相當於重新整理後的第一次驗證）；之後才寫入的對話要留著
  sessionStorage.setItem(CHAT_KEY, "chat");
  await act(async () => { await auth.retrySession(); });
  expect(sessionStorage.getItem(CHAT_KEY)).toBe("chat");

  await act(async () => { auth.logout(); });
  expect(sessionStorage.getItem(CHAT_KEY)).toBeNull();
});

test("重新整理後第一次還原 session 不會清掉上一次留下的助手對話", async () => {
  await act(async () => root.unmount());
  sessionStorage.setItem(CHAT_KEY, "chat");
  root = createRoot(host);
  await act(async () => root.render(<AuthProvider><Grab /></AuthProvider>));
  expect(sessionStorage.getItem(CHAT_KEY)).toBe("chat");
});

test("token 失效被踢出時連助手對話一起清", async () => {
  sessionStorage.setItem(CHAT_KEY, "chat");
  await act(async () => { window.dispatchEvent(new Event("auth:unauthorized")); });
  expect(sessionStorage.getItem(CHAT_KEY)).toBeNull();
});

test("token 失效被踢出時解除推播訂閱", async () => {
  unsubscribePush.mockClear();
  await act(async () => { window.dispatchEvent(new Event("auth:unauthorized")); });
  expect(unsubscribePush).toHaveBeenCalledTimes(1);
});

test("驗證確認為匿名時解除推播訂閱", async () => {
  unsubscribePush.mockClear();
  restoreStoredSession.mockImplementationOnce(() => Promise.resolve({
    status: "anonymous",
    user: null,
  }));
  await act(async () => { await auth.retrySession(); });
  expect(unsubscribePush).toHaveBeenCalledTimes(1);
});

test("refresh 暫時失敗時第一次重試間隔短，之後再退避", async () => {
  vi.useFakeTimers();
  refreshTokens.mockResolvedValue({ kind: "unavailable", status: 0 });
  // 扣掉 60 秒安全邊際後，第一次續期排在 60 秒
  storage.expiry = Date.now() + 120 * 1000;
  await act(async () => { await auth.retrySession(); });

  await act(async () => { await vi.advanceTimersByTimeAsync(59_999); });
  expect(refreshTokens).not.toHaveBeenCalled();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(refreshTokens).toHaveBeenCalledTimes(1);

  // 第一次重試 5 秒（15 秒逾時 + 5 秒仍在後端 30 秒重用寬限內）
  await act(async () => { await vi.advanceTimersByTimeAsync(4_999); });
  expect(refreshTokens).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(refreshTokens).toHaveBeenCalledTimes(2);

  // 第二次重試退避到 10 秒
  await act(async () => { await vi.advanceTimersByTimeAsync(9_999); });
  expect(refreshTokens).toHaveBeenCalledTimes(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(refreshTokens).toHaveBeenCalledTimes(3);
});

test("token 已在本地看來過期時，續期成功後仍至少隔 30 秒才再續期", async () => {
  vi.useFakeTimers();
  refreshTokens.mockResolvedValue({ kind: "refreshed" });
  storage.expiry = Date.now() - 1_000;
  await act(async () => { await auth.retrySession(); });

  await act(async () => { await vi.advanceTimersByTimeAsync(29_999); });
  expect(refreshTokens).not.toHaveBeenCalled();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(refreshTokens).toHaveBeenCalledTimes(1);

  // 續期成功後不能立刻再排 0 毫秒的計時器
  await act(async () => { await vi.advanceTimersByTimeAsync(29_999); });
  expect(refreshTokens).toHaveBeenCalledTimes(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(refreshTokens).toHaveBeenCalledTimes(2);
});

test("token 效期遠超過 setTimeout 上限時，延遲夾在上限內而不是立即觸發", async () => {
  vi.useFakeTimers();
  refreshTokens.mockResolvedValue({ kind: "refreshed" });
  storage.expiry = Date.now() + 2_147_483_647 + 60 * 1000 + 1_000;
  await act(async () => { await auth.retrySession(); });

  await act(async () => { await vi.advanceTimersByTimeAsync(2_147_483_647 - 1); });
  expect(refreshTokens).not.toHaveBeenCalled();
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(refreshTokens).toHaveBeenCalledTimes(1);
});

test("驗證回應較慢時，期間 updateUser 寫入的較新資料不會被舊快照蓋掉", async () => {
  let resolveRestore;
  restoreStoredSession.mockImplementationOnce(
    () => new Promise((resolve) => { resolveRestore = resolve; }),
  );
  const pending = auth.retrySession();
  act(() => { auth.updateUser({ onboarding_completed: true }); });
  await act(async () => {
    resolveRestore({
      status: "authenticated",
      user: { id: "u", onboarding_completed: false, full_name: "Server" },
      error: null,
    });
    await pending;
  });
  expect(auth.user.onboarding_completed).toBe(true);
  expect(auth.user.full_name).toBe("Server");
});

test("切換介面語言（t 參照改變）不會重新驗證 session", async () => {
  const callsBefore = restoreStoredSession.mock.calls.length;
  i18nStub.t = (key) => `changed:${key}`;
  await act(async () => root.render(<AuthProvider><Grab /></AuthProvider>));
  expect(restoreStoredSession.mock.calls.length).toBe(callsBefore);
});
