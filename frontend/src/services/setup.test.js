/**
 * setup.test.js
 * 驗證 SetupService 各函式的 URL、method 與 body 組裝。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";
import { SetupService, proxmoxTimeoutMs } from "./setup";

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

describe("SetupService", () => {
  test("getStatus 走 GET /setup/status 且不帶 Authorization", async () => {
    fetchMock.mockResolvedValueOnce(
      jsonRes(200, { completed: false, steps: { admin: false, proxmox: false, subnet: false } }),
    );

    const result = await SetupService.getStatus();

    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/setup/status");
    expect(options.method).toBe("GET");
    expect(options.headers.Authorization).toBeUndefined();
    expect(result.completed).toBe(false);
  });

  test("createAdmin 走 POST /setup/admin 帶 JSON body", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { email: "a@b.c", created: true }));

    await SetupService.createAdmin({ email: "a@b.c", password: "secret-123" });

    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/setup/admin");
    expect(options.method).toBe("POST");
    expect(JSON.parse(options.body)).toEqual({ email: "a@b.c", password: "secret-123" });
  });

  test("testProxmox 與 createProxmox 各走自己的端點", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, { success: true, nodes: [] }));
    const testBody = { host: "pve", user: "root@pam", password: "x" };
    const createBody = { name: "lab", host: "pve", user: "root@pam", password: "x" };

    await SetupService.testProxmox(testBody);
    await SetupService.createProxmox(createBody);

    expect(fetchMock.mock.calls[0][0]).toMatch(/\/api\/v1\/setup\/proxmox\/test$/);
    expect(fetchMock.mock.calls[0][1].method).toBe("POST");
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual(testBody);
    expect(fetchMock.mock.calls[1][0]).toMatch(/\/api\/v1\/setup\/proxmox$/);
    expect(fetchMock.mock.calls[1][1].method).toBe("POST");
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual(createBody);
  });

  test("proxmoxTimeoutMs 依 api_timeout 放寬，不再固定 90 秒", () => {
    expect(proxmoxTimeoutMs()).toBe(90_000);
    expect(proxmoxTimeoutMs({ api_timeout: 30 })).toBe(90_000);
    expect(proxmoxTimeoutMs({ api_timeout: 120 })).toBe(270_000);
    expect(proxmoxTimeoutMs({ api_timeout: 300 })).toBe(630_000);
  });

  test("configureSubnet 走 POST /setup/subnet", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { cidr: "10.0.0.0/24" }));

    await SetupService.configureSubnet({ cidr: "10.0.0.0/24", gateway: "10.0.0.1" });

    const [url, options] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/v1/setup/subnet");
    expect(JSON.parse(options.body).cidr).toBe("10.0.0.0/24");
  });

  test("Gateway 步驟：讀取、儲存、測試各走自己的端點", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, { host: "10.0.0.2", is_configured: true }));

    await SetupService.getGateway();
    await SetupService.saveGateway({ host: "10.0.0.2", ssh_port: 22, ssh_user: "root" });
    await SetupService.testGateway();

    expect(fetchMock.mock.calls[0][0]).toMatch(/\/api\/v1\/setup\/gateway$/);
    expect(fetchMock.mock.calls[0][1].method).toBe("GET");
    expect(fetchMock.mock.calls[1][0]).toMatch(/\/api\/v1\/setup\/gateway$/);
    expect(fetchMock.mock.calls[1][1].method).toBe("PUT");
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({
      host: "10.0.0.2",
      ssh_port: 22,
      ssh_user: "root",
    });
    expect(fetchMock.mock.calls[2][0]).toContain("/api/v1/setup/gateway/test");
    expect(fetchMock.mock.calls[2][1].method).toBe("POST");
  });

  test("Gateway 一鍵安裝：GET 讀狀態、POST 帶參數啟動", async () => {
    fetchMock.mockResolvedValue(jsonRes(202, { state: "running" }));
    const options = { ingress_interface: "ens18", vm_interface: "ens19", snat_address: "10.10.0.2" };

    await SetupService.getGatewayInstallStatus();
    const started = await SetupService.startGatewayInstall(options);

    expect(fetchMock.mock.calls[0][0]).toContain("/api/v1/setup/gateway/install");
    expect(fetchMock.mock.calls[0][1].method).toBe("GET");
    expect(fetchMock.mock.calls[1][1].method).toBe("POST");
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual(options);
    expect(started.state).toBe("running");
  });

  test("平台入口步驟：讀取、測試上游、儲存（可帶 HTTPS 憑證路徑）", async () => {
    fetchMock.mockResolvedValue(jsonRes(200, { enabled: true, reachable: true }));
    const body = {
      enabled: true,
      domain: "skylab.example.com",
      upstream_host: "192.168.100.20",
      upstream_port: 8082,
      enable_https: true,
      ssl_certificate_path: "/etc/ssl/skylab/fullchain.pem",
      ssl_certificate_key_path: "/etc/ssl/skylab/privkey.pem",
    };

    await SetupService.getPlatformEntry();
    await SetupService.testPlatformEntryUpstream({ upstream_host: "192.168.100.20", upstream_port: 8082 });
    await SetupService.savePlatformEntry(body);

    expect(fetchMock.mock.calls[0][0]).toMatch(/\/api\/v1\/setup\/platform-entry$/);
    expect(fetchMock.mock.calls[0][1].method).toBe("GET");
    expect(fetchMock.mock.calls[1][0]).toContain("/api/v1/setup/platform-entry/test-upstream");
    expect(fetchMock.mock.calls[1][1].method).toBe("POST");
    expect(fetchMock.mock.calls[2][0]).toMatch(/\/api\/v1\/setup\/platform-entry$/);
    expect(fetchMock.mock.calls[2][1].method).toBe("PUT");
    expect(JSON.parse(fetchMock.mock.calls[2][1].body)).toEqual(body);
  });

  test("complete 走 POST /setup/complete", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(200, { completed: true }));

    const result = await SetupService.complete();

    expect(fetchMock.mock.calls[0][0]).toContain("/api/v1/setup/complete");
    expect(fetchMock.mock.calls[0][1].method).toBe("POST");
    expect(result.completed).toBe(true);
  });

  test("失敗時丟出 { status, message }", async () => {
    fetchMock.mockResolvedValueOnce(jsonRes(403, { detail: "已完成初始化" }));

    await expect(SetupService.complete()).rejects.toMatchObject({
      status: 403,
      message: "已完成初始化",
    });
  });
});
