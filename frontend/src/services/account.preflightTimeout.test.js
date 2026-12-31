/**
 * account.preflightTimeout.test.js
 * 驗證登入服務檢查放寬逾時：後端要等 Gateway／AI 各自的探測上限
 * 做完才回應，一般請求的 15 秒預設值會在後端還沒算完時先逾時，
 * 頁面誤判成六項全壞。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";

const { apiGetMock } = vi.hoisted(() => ({
  apiGetMock: vi.fn(),
}));

vi.mock("./api", () => ({
  apiGet: apiGetMock,
  apiPatch: vi.fn(),
  apiDelete: vi.fn(),
  apiPost: vi.fn(),
  apiPostMultipart: vi.fn(),
}));

import { AccountService, PREFLIGHT_TIMEOUT_MS } from "./account";

beforeEach(() => {
  apiGetMock.mockReset();
  apiGetMock.mockResolvedValue({ ok: true, checks: [] });
});

describe("AccountService.preflight 逾時", () => {
  test("帶比後端探測上限長的逾時，而不是一般請求的 15 秒預設值", async () => {
    await AccountService.preflight();

    expect(PREFLIGHT_TIMEOUT_MS).toBeGreaterThan(15_000);
    expect(apiGetMock).toHaveBeenCalledTimes(1);
    expect(apiGetMock).toHaveBeenCalledWith("/api/v1/users/me/preflight", {
      timeoutMs: PREFLIGHT_TIMEOUT_MS,
    });
  });

  test("refresh=true 時一樣帶逾時", async () => {
    await AccountService.preflight({ refresh: true });

    expect(apiGetMock).toHaveBeenCalledWith("/api/v1/users/me/preflight?refresh=true", {
      timeoutMs: PREFLIGHT_TIMEOUT_MS,
    });
  });
});
