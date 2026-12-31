// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import { onlineManager } from "@tanstack/react-query";

import { createTestQueryClient, withQueryClient } from "./testing";
import { createQueryClient } from "./queryClient";
import {
  INSTALL_POLL_INTERVAL,
  gatewayKeys,
  installPollInterval,
  useGatewayCacheUpdater,
  useGatewayCertificateQuery,
  useGatewayCertificateStatusQuery,
  useGatewayConfigQuery,
  useGatewayInstallStatusQuery,
  useGatewayServiceConfigQuery,
  usePlatformEntryQuery,
} from "./gateway";

const mocks = vi.hoisted(() => ({
  getCertificate: vi.fn(),
  getCertificateStatus: vi.fn(),
  getConfig: vi.fn(),
  getInstallStatus: vi.fn(),
  getPlatformEntry: vi.fn(),
  readServiceConfig: vi.fn(),
}));
vi.mock("../services/gateway", () => ({
  GatewayService: {
    getCertificate: mocks.getCertificate,
    getCertificateStatus: mocks.getCertificateStatus,
    getConfig: mocks.getConfig,
    getInstallStatus: mocks.getInstallStatus,
    getPlatformEntry: mocks.getPlatformEntry,
    readServiceConfig: mocks.readServiceConfig,
  },
}));

function deferred() {
  let resolve;
  const promise = new Promise((res) => { resolve = res; });
  return { promise, resolve };
}

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

let host;
let root;
let client;
let seen;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
  onlineManager.setOnline(true);
});

describe("installPollInterval", () => {
  test("polls every 3 seconds only while an install is running", () => {
    expect(installPollInterval({ state: "running" })).toBe(INSTALL_POLL_INTERVAL);
    expect(installPollInterval({ state: "succeeded" })).toBe(false);
    expect(installPollInterval(undefined)).toBe(false);
  });
});

describe("certificate status check", () => {
  function Probe() {
    const query = useGatewayCertificateStatusQuery();
    seen = { data: query.data, isFetching: query.isFetching, cache: useGatewayCacheUpdater() };
    return null;
  }

  test("a refresh during a running check waits for it, drops its result, and several refreshes run only once more", async () => {
    const first = deferred();
    mocks.getCertificateStatus
      .mockReturnValueOnce(first.promise)
      .mockResolvedValue({ configured: true, round: "after" });

    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await flush();
    expect(mocks.getCertificateStatus).toHaveBeenCalledTimes(1);

    act(() => { seen.cache.refreshCertificateStatus(); });
    await flush();
    act(() => { seen.cache.refreshCertificateStatus(); });
    await flush();
    /* 第一條 SSH 檢查還沒結束，新的不會同時送出 */
    expect(mocks.getCertificateStatus).toHaveBeenCalledTimes(1);
    expect(seen.isFetching).toBe(true);

    await act(async () => { first.resolve({ configured: false, round: "before" }); });
    await flush();

    expect(mocks.getCertificateStatus).toHaveBeenCalledTimes(2);
    expect(seen.data).toEqual({ configured: true, round: "after" });
    expect(seen.isFetching).toBe(false);
  });
});

describe("install status", () => {
  function Probe() {
    const query = useGatewayInstallStatusQuery({ refetchInterval: false });
    seen = { data: query.data, refetch: query.refetch, cache: useGatewayCacheUpdater() };
    return null;
  }

  test("setInstallStatus cancels a refresh that is still in flight", async () => {
    const stale = deferred();
    mocks.getInstallStatus
      .mockResolvedValueOnce({ state: "succeeded" })
      .mockReturnValueOnce(stale.promise);

    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await flush();

    act(() => { seen.refetch(); });
    await act(async () => { await seen.cache.setInstallStatus({ state: "running" }); });
    await act(async () => { stale.resolve({ state: "succeeded" }); });
    await flush();

    expect(seen.data).toEqual({ state: "running" });
  });
});

describe("cache setters cancel in-flight reads", () => {
  function PlatformEntryProbe() {
    const query = usePlatformEntryQuery();
    seen = { data: query.data, refetch: query.refetch, cache: useGatewayCacheUpdater() };
    return null;
  }

  function ConfigProbe() {
    const query = useGatewayConfigQuery();
    seen = { data: query.data, refetch: query.refetch, cache: useGatewayCacheUpdater() };
    return null;
  }

  function CertificateProbe() {
    const query = useGatewayCertificateQuery();
    seen = { data: query.data, refetch: query.refetch, cache: useGatewayCacheUpdater() };
    return null;
  }

  test("setPlatformEntry cancels a read that is still in flight", async () => {
    const stale = deferred();
    mocks.getPlatformEntry
      .mockResolvedValueOnce({ enabled: false, domain: "old.example.com" })
      .mockReturnValueOnce(stale.promise);

    await act(async () => { root.render(withQueryClient(<PlatformEntryProbe />, client)); });
    await flush();

    act(() => { seen.refetch(); });
    await act(async () => { await seen.cache.setPlatformEntry({ enabled: true, domain: "new.example.com" }); });
    await act(async () => { stale.resolve({ enabled: false, domain: "old.example.com" }); });
    await flush();

    expect(seen.data).toEqual({ enabled: true, domain: "new.example.com" });
  });

  test("setConfig cancels a read that is still in flight", async () => {
    const stale = deferred();
    mocks.getConfig
      .mockResolvedValueOnce({ host: "old.example.com" })
      .mockReturnValueOnce(stale.promise);

    await act(async () => { root.render(withQueryClient(<ConfigProbe />, client)); });
    await flush();

    act(() => { seen.refetch(); });
    await act(async () => { await seen.cache.setConfig({ host: "new.example.com" }); });
    await act(async () => { stale.resolve({ host: "old.example.com" }); });
    await flush();

    expect(seen.data).toEqual({ host: "new.example.com" });
  });

  test("setCertificate cancels a read that is still in flight", async () => {
    const stale = deferred();
    mocks.getCertificate
      .mockResolvedValueOnce({ ssl_certificate_path: "/old/cert.pem" })
      .mockReturnValueOnce(stale.promise);

    await act(async () => { root.render(withQueryClient(<CertificateProbe />, client)); });
    await flush();

    act(() => { seen.refetch(); });
    await act(async () => { await seen.cache.setCertificate({ ssl_certificate_path: "/new/cert.pem" }); });
    await act(async () => { stale.resolve({ ssl_certificate_path: "/old/cert.pem" }); });
    await flush();

    expect(seen.data).toEqual({ ssl_certificate_path: "/new/cert.pem" });
  });
});

describe("setConfig clears host-dependent caches", () => {
  function CacheProbe() {
    seen = { cache: useGatewayCacheUpdater() };
    return null;
  }

  const oldConfig = { is_configured: true, host: "old.example.edu", ssh_port: 22, ssh_user: "root", public_key: "ssh-ed25519 OLD" };

  /* 預設的測試 client gcTime 是 0，沒人訂閱的種子資料會在等待期間被回收；
     這組測試要驗證的是 setConfig 自己有沒有清掉它們，所以用保留時間較長的 client */
  function useRetainingClient() {
    client = createQueryClient({
      queries: { retry: false, staleTime: 0, gcTime: 60_000, refetchInterval: false, refetchOnWindowFocus: false },
    });
  }

  function seedHostDependentCaches() {
    client.setQueryData(gatewayKeys.config, oldConfig);
    client.setQueryData(gatewayKeys.installStatus, { state: "succeeded" });
    client.setQueryData(gatewayKeys.wireGuardOverview, { interface: "wg0" });
    client.setQueryData(gatewayKeys.serviceStatus("nginx"), { active: true });
    client.setQueryData(gatewayKeys.serviceConfig("nginx"), { content: "old nginx.conf" });
    client.setQueryData(gatewayKeys.serviceLogs("nginx", 100), "old log");
    client.setQueryData(gatewayKeys.certificate, { ssl_certificate_path: "/old/cert.pem" });
    client.setQueryData(gatewayKeys.certificateStatus, { configured: true });
    client.setQueryData(gatewayKeys.platformEntry, { enabled: true, domain: "old.example.com" });
    client.setQueryData(gatewayKeys.platformEntryStatus, { applied: true });
  }

  function expectHostDependentCachesGone() {
    expect(client.getQueryData(gatewayKeys.installStatus)).toBeUndefined();
    expect(client.getQueryData(gatewayKeys.wireGuardOverview)).toBeUndefined();
    expect(client.getQueryData(gatewayKeys.serviceStatus("nginx"))).toBeUndefined();
    expect(client.getQueryData(gatewayKeys.serviceConfig("nginx"))).toBeUndefined();
    expect(client.getQueryData(gatewayKeys.serviceLogs("nginx", 100))).toBeUndefined();
    expect(client.getQueryData(gatewayKeys.certificate)).toBeUndefined();
    expect(client.getQueryData(gatewayKeys.certificateStatus)).toBeUndefined();
    expect(client.getQueryData(gatewayKeys.platformEntry)).toBeUndefined();
    expect(client.getQueryData(gatewayKeys.platformEntryStatus)).toBeUndefined();
  }

  test("changing the host drops the caches fetched from the previous host", async () => {
    useRetainingClient();
    seedHostDependentCaches();
    await act(async () => { root.render(withQueryClient(<CacheProbe />, client)); });
    await flush();

    await act(async () => {
      await seen.cache.setConfig({ ...oldConfig, host: "new.example.edu" });
    });

    expect(client.getQueryData(gatewayKeys.config)).toEqual({ ...oldConfig, host: "new.example.edu" });
    expectHostDependentCachesGone();
  });

  test("changing only the ssh port drops the host-dependent caches", async () => {
    useRetainingClient();
    seedHostDependentCaches();
    await act(async () => { root.render(withQueryClient(<CacheProbe />, client)); });
    await flush();

    await act(async () => {
      await seen.cache.setConfig({ ...oldConfig, ssh_port: 2222 });
    });

    expect(client.getQueryData(gatewayKeys.config).ssh_port).toBe(2222);
    expectHostDependentCachesGone();
  });

  test("changing only the ssh user drops the host-dependent caches", async () => {
    useRetainingClient();
    seedHostDependentCaches();
    await act(async () => { root.render(withQueryClient(<CacheProbe />, client)); });
    await flush();

    await act(async () => {
      await seen.cache.setConfig({ ...oldConfig, ssh_user: "admin" });
    });

    expect(client.getQueryData(gatewayKeys.config).ssh_user).toBe("admin");
    expectHostDependentCachesGone();
  });

  test("regenerating the keypair keeps the host-dependent caches", async () => {
    useRetainingClient();
    seedHostDependentCaches();
    await act(async () => { root.render(withQueryClient(<CacheProbe />, client)); });
    await flush();

    await act(async () => {
      await seen.cache.setConfig({ ...oldConfig, public_key: "ssh-ed25519 NEW" });
    });

    expect(client.getQueryData(gatewayKeys.config).public_key).toBe("ssh-ed25519 NEW");
    expect(client.getQueryData(gatewayKeys.installStatus)).toEqual({ state: "succeeded" });
    expect(client.getQueryData(gatewayKeys.wireGuardOverview)).toEqual({ interface: "wg0" });
    expect(client.getQueryData(gatewayKeys.serviceConfig("nginx"))).toEqual({ content: "old nginx.conf" });
  });
});

describe("service config", () => {
  function Probe() {
    const query = useGatewayServiceConfigQuery("nginx");
    seen = { data: query.data, cache: useGatewayCacheUpdater() };
    return null;
  }

  test("setServiceConfig replaces the cached file content without refetching", async () => {
    mocks.readServiceConfig.mockResolvedValue({ path: "/etc/nginx/nginx.conf", content: "old" });

    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await flush();
    act(() => { seen.cache.setServiceConfig("nginx", "new"); });
    await flush();

    expect(seen.data).toEqual({ path: "/etc/nginx/nginx.conf", content: "new" });
    expect(client.getQueryData(gatewayKeys.serviceConfig("nginx")).content).toBe("new");
    expect(mocks.readServiceConfig).toHaveBeenCalledTimes(1);
  });

  test("reconnecting does not refetch the service config", async () => {
    /* 測試用的 client 只關掉切回視窗的重抓，重連仍用 TanStack 的預設（true）：
       沒設 refetchOnReconnect: false 時，網路恢復會再抓一次設定檔 */
    mocks.readServiceConfig.mockResolvedValue({ path: "/etc/nginx/nginx.conf", content: "server {};" });

    await act(async () => { root.render(withQueryClient(<Probe />, client)); });
    await flush();
    expect(mocks.readServiceConfig).toHaveBeenCalledTimes(1);

    try {
      await act(async () => { window.dispatchEvent(new Event("offline")); });
      expect(onlineManager.isOnline()).toBe(false);
      await flush();
      expect(mocks.readServiceConfig).toHaveBeenCalledTimes(1);

      await act(async () => { window.dispatchEvent(new Event("online")); });
      expect(onlineManager.isOnline()).toBe(true);
      await flush();
      expect(mocks.readServiceConfig).toHaveBeenCalledTimes(1);
    } finally {
      onlineManager.setOnline(true);
    }
  });
});
