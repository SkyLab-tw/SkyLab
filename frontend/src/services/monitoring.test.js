/**
 * monitoring.test.js
 * 驗證 MonitoringService 的 URL 組裝（timeframe / active / limit 參數）。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { MonitoringService } from "./monitoring";

/** 假 localStorage */
function fakeStorage() {
  const m = new Map();
  return {
    getItem: (k) => (m.has(k) ? m.get(k) : null),
    setItem: (k, v) => m.set(k, String(v)),
    removeItem: (k) => m.delete(k),
  };
}

/** 模擬 fetch Response */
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

describe("MonitoringService", () => {
  test("getNodeRrd 組出節點 RRD 路徑與 timeframe 參數", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, []));

    await MonitoringService.getNodeRrd("pve-01", "day");

    const [url] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/monitoring/nodes/pve-01/rrd?timeframe=day");
  });

  test("listAlerts 帶 active 與 limit 參數", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, []));

    await MonitoringService.listAlerts({ active: true, limit: 50 });

    const [url] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/monitoring/alerts?");
    expect(url).toContain("active=true");
    expect(url).toContain("limit=50");
  });

  test("getSystemHealth 呼叫平台健康端點並回傳內容", async () => {
    const body = { status: "ok", components: [], loops: [], tasks: [] };
    fetchMock.mockResolvedValueOnce(jsonRes(200, body));

    const result = await MonitoringService.getSystemHealth();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/monitoring/system-health");
    expect(init?.method ?? "GET").toBe("GET");
    expect(result).toEqual(body);
  });

  test("getSystemHealth 在一般逾時（15 秒）之後仍等待後端探測", async () => {
    vi.useFakeTimers();
    try {
      fetchMock.mockImplementationOnce((_url, init) => new Promise((_resolve, reject) => {
        init.signal.addEventListener(
          "abort",
          () => reject(new DOMException("aborted", "AbortError")),
          { once: true },
        );
      }));
      let settled = false;
      const pending = MonitoringService.getSystemHealth().then(
        (value) => { settled = true; return value; },
        (error) => { settled = true; throw error; },
      );
      const assertion = expect(pending).rejects.toMatchObject({ status: 408, timeout: true });
      await vi.advanceTimersByTimeAsync(15_001);
      expect(settled).toBe(false);
      await vi.advanceTimersByTimeAsync(90_000);
      await assertion;
    } finally {
      vi.useRealTimers();
    }
  });

  test("createGrafanaSession 以 POST 呼叫 Grafana session 端點並回傳內容", async () => {
    const body = { enabled: true, url: "/grafana/" };
    fetchMock.mockResolvedValueOnce(jsonRes(200, body));

    const result = await MonitoringService.createGrafanaSession();

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/monitoring/grafana/session");
    expect(init?.method).toBe("POST");
    expect(result).toEqual(body);
  });
});
