/**
 * auth.insecureContext.test.js
 * 用 http://<IP>:8082 開站（非 secure context，沒有 crypto.randomUUID）時，
 * AuthStorage 照樣能儲存、輪替與清除 tokens。
 */

import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { AuthStorage } from "./auth";

const realCrypto = globalThis.crypto;
let store;

beforeEach(() => {
  store = new Map();
  vi.stubGlobal("localStorage", {
    getItem: (k) => (store.has(k) ? store.get(k) : null),
    setItem: (k, v) => store.set(k, String(v)),
    removeItem: (k) => store.delete(k),
  });
  vi.stubGlobal("crypto", { getRandomValues: (bytes) => realCrypto.getRandomValues(bytes) });
});

afterEach(() => vi.unstubAllGlobals());

test("沒有 crypto.randomUUID 時，登入、輪替與登出的 token 讀寫都正常", () => {
  AuthStorage.setTokens({ access_token: "a1", refresh_token: "r1" });
  const first = AuthStorage.getSnapshot();
  expect(first).toMatchObject({ accessToken: "a1", refreshToken: "r1", revoked: false });
  expect(first.sessionId).not.toBe(first.recordId);

  expect(AuthStorage.setTokensIfCurrent(first, { access_token: "a2", refresh_token: "r2" })).toBe(true);
  const second = AuthStorage.getSnapshot();
  expect(second).toMatchObject({ sessionId: first.sessionId, accessToken: "a2", refreshToken: "r2" });
  expect(second.recordId).not.toBe(first.recordId);

  AuthStorage.clearTokens();
  expect(AuthStorage.isLoggedIn()).toBe(false);
  expect(store.size).toBe(0);
});

test("升級前以 32 位十六進位存下的 session 仍讀得到", () => {
  const sessionId = "0123456789abcdef0123456789abcdef";
  const recordId = "fedcba9876543210fedcba9876543210";
  store.set("auth_session_id", sessionId);
  store.set(`auth_session_version:${sessionId}`, recordId);
  store.set(`auth_session_tokens:${sessionId}:${recordId}`, JSON.stringify({ accessToken: "a", refreshToken: "r" }));

  const snapshot = AuthStorage.getSnapshot();
  expect(snapshot).toMatchObject({ sessionId, recordId, accessToken: "a", refreshToken: "r" });
  expect(AuthStorage.setTokensIfCurrent(snapshot, { access_token: "a2", refresh_token: "r2" })).toBe(true);
  expect(AuthStorage.getAccessToken()).toBe("a2");
});
