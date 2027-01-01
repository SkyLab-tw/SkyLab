import { afterEach, describe, expect, test, vi } from "vitest";
import { buildCredentialListParams } from "./AiApiKeysPage";

afterEach(() => {
  vi.useRealTimers();
});

describe("AiApiKeysPage query contract", () => {
  test("預設以啟用中狀態查詢第一頁", () => {
    expect(buildCredentialListParams({ status: "active" })).toEqual({
      status: "active",
      query: undefined,
      user_role: [],
      created_after: undefined,
      skip: 0,
      limit: 50,
    });
  });

  test("全部狀態與空白搜尋不會送出多餘條件", () => {
    expect(buildCredentialListParams({ status: "all", query: "  ", page: 2 })).toMatchObject({
      status: undefined,
      query: undefined,
      skip: 100,
      limit: 50,
    });
  });

  test("建立時間 7d 與 30d 換算成相差正確天數的起點，all 不送 created_after", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-31T12:00:00.000Z"));

    expect(buildCredentialListParams({ createdRange: "7d" }).created_after).toBe("2026-12-24T12:00:00.000Z");
    expect(buildCredentialListParams({ createdRange: "30d" }).created_after).toBe("2026-12-01T12:00:00.000Z");
    expect(buildCredentialListParams({ createdRange: "all" }).created_after).toBeUndefined();
  });
});
