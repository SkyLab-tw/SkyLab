/**
 * ldapConfig.test.js
 * 驗證 LDAP 連線測試的逾時會依 connect_timeout_seconds 放寬：
 * 後端把同一個值同時當連線與接收逾時，前端不能在 15 秒就放棄。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { LdapConfigService } from "./ldapConfig";

function fakeStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

const jsonRes = (status, body = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  json: async () => body,
});

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

/** 讓 fetch 在 delayMs 後才回應；被逾時中止時照 abort 拒絕。 */
function mockDelayedResponse(delayMs) {
  fetchMock.mockImplementation((_url, init) => new Promise((resolve, reject) => {
    const timer = setTimeout(() => resolve(jsonRes(200, { ok: true })), delayMs);
    init.signal.addEventListener("abort", () => {
      clearTimeout(timer);
      reject(new DOMException("aborted", "AbortError"));
    });
  }));
}

async function expectTestResolvesAfterDelay(body, delayMs) {
  vi.useFakeTimers();
  try {
    mockDelayedResponse(delayMs);
    const pending = LdapConfigService.test(body);
    pending.catch(() => {});
    await vi.advanceTimersByTimeAsync(delayMs);
    await expect(pending).resolves.toEqual({ ok: true });
  } finally {
    vi.useRealTimers();
  }
}

describe("LdapConfigService.test 逾時", () => {
  test("connect_timeout_seconds 設 30 秒時，20 秒才回也不算逾時", async () => {
    await expectTestResolvesAfterDelay({ connect_timeout_seconds: 30 }, 20_000);
  });

  test("connect_timeout_seconds 設 30 秒時，逾時要涵蓋連線與接收兩段（60 秒才回仍算成功）", async () => {
    await expectTestResolvesAfterDelay({ connect_timeout_seconds: 30 }, 60_000);
  });

  test("未帶 connect_timeout_seconds 時照最大值放寬，20 秒才回也不算逾時", async () => {
    await expectTestResolvesAfterDelay({ server_uri: "ldap://dc.example.edu" }, 20_000);
  });
});
