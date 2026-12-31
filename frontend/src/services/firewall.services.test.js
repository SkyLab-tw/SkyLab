/**
 * firewall.services.test.js
 * 驗證單台 VM 的迷你拓撲／對外服務端點，以及反向代理的網域可用性檢查。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { createConnection, deleteConnection, getVmTopology, publishService, replacePublishedService, setServiceIndexing } from "./firewall";
import { ReverseProxyService } from "./reverseProxy";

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

function lastCall() {
  const [url, init] = fetchMock.mock.calls.at(-1);
  return { url, init, body: init?.body ? JSON.parse(init.body) : undefined };
}

/** 讓 fetch 在 delayMs 後才回應；被逾時中止時照 abort 拒絕。 */
function mockDelayedResponse(delayMs) {
  fetchMock.mockImplementation((_url, init) => new Promise((resolve, reject) => {
    const timer = setTimeout(() => resolve(jsonRes(200, {})), delayMs);
    init.signal.addEventListener("abort", () => {
      clearTimeout(timer);
      reject(new DOMException("aborted", "AbortError"));
    });
  }));
}

async function expectResolvesAfterDelay(call, delayMs) {
  vi.useFakeTimers();
  try {
    mockDelayedResponse(delayMs);
    const pending = call();
    pending.catch(() => {});
    await vi.advanceTimersByTimeAsync(delayMs);
    await expect(pending).resolves.toEqual({});
  } finally {
    vi.useRealTimers();
  }
}

describe("firewall 單台 VM 端點", () => {
  test("getVmTopology 的路徑", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, { nodes: [], edges: [] }));
    await getVmTopology(105);
    expect(lastCall().url).toContain("/api/v1/firewall/105/topology");
  });

  test("publishService 送出 mode 與網域", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, {}));
    await publishService(105, { port: 80, mode: "domain", domain: "app.example.com", enable_https: true });
    const { url, init, body } = lastCall();
    expect(url).toContain("/api/v1/firewall/105/services");
    expect(init.method).toBe("POST");
    expect(body).toEqual({ port: 80, mode: "domain", domain: "app.example.com", enable_https: true });
  });

  test("replacePublishedService 包成 current + replacement", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, {}));
    await replacePublishedService(105, { port: 80, protocol: "tcp" }, { port: 80, mode: "port_forward", external_port: 8080 });
    const { init, body } = lastCall();
    expect(init.method).toBe("PUT");
    expect(body).toEqual({
      current: { port: 80, protocol: "tcp" },
      replacement: { port: 80, mode: "port_forward", external_port: 8080 },
    });
  });

  test("publishService 20 秒才回也不算逾時（後端要依序查 Cloudflare 與同步 Gateway）", async () => {
    await expectResolvesAfterDelay(
      () => publishService(105, { port: 80, mode: "domain", domain: "app.example.com" }),
      20_000,
    );
  });

  test("createConnection 20 秒才回也不算逾時", async () => {
    await expectResolvesAfterDelay(
      () => createConnection({ source_vmid: null, target_vmid: 105, ports: [{ port: 80, protocol: "tcp" }] }),
      20_000,
    );
  });

  test("replacePublishedService 20 秒才回也不算逾時", async () => {
    await expectResolvesAfterDelay(
      () => replacePublishedService(105, { port: 80, protocol: "tcp" }, { port: 80, mode: "port_forward", external_port: 8080 }),
      20_000,
    );
  });

  test("deleteConnection 20 秒才回也不算逾時（刪入站連線也要清 NAT 與反向代理）", async () => {
    await expectResolvesAfterDelay(
      () => deleteConnection({ source_vmid: null, target_vmid: 105, ports: null }),
      20_000,
    );
  });

  test("setServiceIndexing 20 秒才回也不算逾時（切換收錄也要同步 Gateway）", async () => {
    await expectResolvesAfterDelay(() => setServiceIndexing(105, 80, true), 20_000);
  });

  test("setServiceIndexing 以 PATCH 切換一條網址的搜尋引擎收錄", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { message: "ok" }));
    await setServiceIndexing(105, 80, true);
    const { url, init, body } = lastCall();
    expect(url).toContain("/api/v1/firewall/105/services/indexing");
    expect(init.method).toBe("PATCH");
    expect(body).toEqual({ port: 80, allow_indexing: true });
  });
});

describe("ReverseProxyService.syncRules", () => {
  test("syncRules 20 秒才回也不算逾時（依序經 SSH 同步兩份 Gateway 設定）", async () => {
    await expectResolvesAfterDelay(() => ReverseProxyService.syncRules(), 20_000);
  });
});

describe("ReverseProxyService.checkDomainAvailability", () => {
  test("把網域放進 query，並可排除自己的規則", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { available: true }));
    await ReverseProxyService.checkDomainAvailability("app.example.com", "rule-1");
    const { url } = lastCall();
    expect(url).toContain("/api/v1/reverse-proxy/domain-availability?");
    expect(url).toContain("domain=app.example.com");
    expect(url).toContain("exclude_rule_id=rule-1");
  });
});
