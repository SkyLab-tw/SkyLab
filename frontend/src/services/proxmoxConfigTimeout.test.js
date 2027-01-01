/**
 * proxmoxConfigTimeout.test.js
 * 驗證 deleteConnection／testConnectionById／syncConnection 會把足夠的
 * timeoutMs 傳給 api 層，不再落在一般請求的 15 秒預設值。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";

const { apiDeleteMock, apiPostMock } = vi.hoisted(() => ({
  apiDeleteMock: vi.fn(),
  apiPostMock: vi.fn(),
}));

vi.mock("./api", () => ({
  apiDelete: apiDeleteMock,
  apiGet: vi.fn(),
  apiPost: apiPostMock,
  apiPut: vi.fn(),
}));

import {
  PROXMOX_CONNECTION_TIMEOUT_MS,
  ProxmoxConfigService,
} from "./proxmoxConfig";

beforeEach(() => {
  apiDeleteMock.mockReset();
  apiPostMock.mockReset();
});

describe("ProxmoxConfigService PVE 操作逾時", () => {
  test("最小逾時比照初始化精靈的 90 秒", () => {
    expect(PROXMOX_CONNECTION_TIMEOUT_MS).toBe(90_000);
  });

  test("deleteConnection 未帶連線資訊時用最小逾時", async () => {
    await ProxmoxConfigService.deleteConnection(3);

    expect(apiDeleteMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/3",
      { timeoutMs: 90_000 },
    );
  });

  test("deleteConnection 依 apiTimeout 加緩衝估算逾時", async () => {
    await ProxmoxConfigService.deleteConnection(3, { apiTimeout: 120 });

    expect(apiDeleteMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/3",
      { timeoutMs: 150_000 },
    );
  });

  test("deleteConnection 也認連線物件的 api_timeout，force 旗標不變", async () => {
    await ProxmoxConfigService.deleteConnection(3, {
      force: true,
      api_timeout: 300,
    });

    expect(apiDeleteMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/3?force=true",
      { timeoutMs: 330_000 },
    );
  });

  test("testConnectionById 未帶連線資訊時用最小逾時", async () => {
    await ProxmoxConfigService.testConnectionById(2);

    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/2/test",
      {},
      { timeoutMs: 90_000 },
    );
  });

  test("testConnectionById 依 apiTimeout 加緩衝估算逾時", async () => {
    await ProxmoxConfigService.testConnectionById(2, { apiTimeout: 90 });

    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/2/test",
      {},
      { timeoutMs: 120_000 },
    );
  });

  test("syncConnection 未帶連線資訊時用最小逾時", async () => {
    await ProxmoxConfigService.syncConnection(2);

    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/2/sync",
      {},
      { timeoutMs: 90_000 },
    );
  });

  test("syncConnection 依節點數加一的請求數估算逾時", async () => {
    await ProxmoxConfigService.syncConnection(2, { apiTimeout: 30, nodeCount: 4 });

    // 先查叢集節點一次，再逐節點查 Storage：5 次請求 × 30 秒 ＋ 30 秒緩衝
    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/2/sync",
      {},
      { timeoutMs: 180_000 },
    );
  });

  test("syncConnection 也認連線物件的 api_timeout 與 node_count", async () => {
    await ProxmoxConfigService.syncConnection(2, { api_timeout: 60, node_count: 2 });

    // 3 次請求 × 60 秒 ＋ 30 秒緩衝
    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/2/sync",
      {},
      { timeoutMs: 210_000 },
    );
  });

  test("syncConnection 的 nodeCount 為 0 時保守假設至少一台節點", async () => {
    // node_count 0 代表尚未同步過，後端查到的節點數未知，不能只算叢集查詢一次
    await ProxmoxConfigService.syncConnection(2, { apiTimeout: 120, nodeCount: 0 });

    // 叢集查詢 1 次 ＋ 假設 1 台節點的 Storage 查詢：2 次 × 120 秒 ＋ 30 秒緩衝
    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/2/sync",
      {},
      { timeoutMs: 270_000 },
    );
  });

  test("明確給 timeoutMs 時照用，不再依 apiTimeout 重算", async () => {
    await ProxmoxConfigService.testConnectionById(2, {
      timeoutMs: 200_000,
      apiTimeout: 300,
    });

    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/2/test",
      {},
      { timeoutMs: 200_000 },
    );
  });

  test("apiTimeout 髒值時退回預設 30 秒並維持最小逾時", async () => {
    await ProxmoxConfigService.deleteConnection(3, { apiTimeout: 0 });

    expect(apiDeleteMock).toHaveBeenCalledWith(
      "/api/v1/proxmox-config/connections/3",
      { timeoutMs: 90_000 },
    );
  });
});
