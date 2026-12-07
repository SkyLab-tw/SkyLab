/**
 * wireguard.test.js
 * 驗證手動 WireGuard 設定檔 service 的 URL、method 與送出的 body。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { WireGuardService } from "./wireguard";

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

const PUBLIC_KEY = "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=";

let fetchMock;

beforeEach(() => {
  vi.stubGlobal("localStorage", fakeStorage());
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});

describe("WireGuardService 手動設定檔", () => {
  test("getManualConfig 以 GET 讀目前狀態", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { configured: false }));

    const status = await WireGuardService.getManualConfig();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/wireguard/manual-config");
    expect(init.method ?? "GET").toBe("GET");
    expect(status).toEqual({ configured: false });
  });

  test("registerManualConfig 以 PUT 只送公鑰", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { interface_address: "10.250.0.2/32" }));

    await WireGuardService.registerManualConfig(PUBLIC_KEY);

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/wireguard\/manual-config$/);
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body)).toEqual({ public_key: PUBLIC_KEY });
  });

  test("activateManualConfig 與 deactivateManualConfig 各打自己的端點", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, {}));

    await WireGuardService.activateManualConfig();
    await WireGuardService.deactivateManualConfig();

    const [activate, deactivate] = fetchMock.mock.calls;
    expect(activate[0]).toMatch(/\/api\/v1\/wireguard\/manual-config\/activate$/);
    expect(activate[1].method).toBe("POST");
    expect(deactivate[0]).toMatch(/\/api\/v1\/wireguard\/manual-config\/deactivate$/);
    expect(deactivate[1].method).toBe("POST");
  });

  test.each([
    ["registerManualConfig", () => WireGuardService.registerManualConfig(PUBLIC_KEY)],
    ["activateManualConfig", () => WireGuardService.activateManualConfig()],
    ["deactivateManualConfig", () => WireGuardService.deactivateManualConfig()],
    ["removeManualConfig", () => WireGuardService.removeManualConfig()],
  ])("%s 要等後端連到 Gateway，20 秒才回也不算逾時", async (_name, call) => {
    vi.useFakeTimers();
    try {
      fetchMock.mockImplementation((_url, init) => new Promise((resolve, reject) => {
        const timer = setTimeout(() => resolve(jsonRes(200, { ok: true })), 20_000);
        init.signal.addEventListener("abort", () => {
          clearTimeout(timer);
          reject(new DOMException("aborted", "AbortError"));
        });
      }));

      const pending = call();
      pending.catch(() => {});
      await vi.advanceTimersByTimeAsync(20_000);

      await expect(pending).resolves.toEqual({ ok: true });
    } finally {
      vi.useRealTimers();
    }
  });

  test("removeManualConfig 以 DELETE 撤銷並回傳新狀態", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { configured: false }));

    const status = await WireGuardService.removeManualConfig();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/wireguard\/manual-config$/);
    expect(init.method).toBe("DELETE");
    expect(status).toEqual({ configured: false });
  });
});
