/**
 * teachingClassesTimeout.test.js
 * 驗證週任務檔案上傳、重試失敗項目與對帳會放寬逾時，不落在一般請求的
 * 15 秒預設值：上傳時間全算在逾時內，套用全班拓樸則是上百次依序的 PVE 呼叫。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";

const { apiPostMock, apiPostMultipartMock } = vi.hoisted(() => ({
  apiPostMock: vi.fn(),
  apiPostMultipartMock: vi.fn(),
}));

vi.mock("./api", () => ({
  apiDelete: vi.fn(),
  apiGet: vi.fn(),
  apiPatch: vi.fn(),
  apiPost: apiPostMock,
  apiPostMultipart: apiPostMultipartMock,
  apiPut: vi.fn(),
}));

import { CLASS_TOPOLOGY_TIMEOUT_MS, TeachingClassesService } from "./teachingClasses";

beforeEach(() => {
  apiPostMock.mockReset();
  apiPostMultipartMock.mockReset();
});

describe("TeachingClassesService 逾時", () => {
  test("週任務檔案上傳用放寬的逾時（後端上限 100 MB）", async () => {
    const file = new File(["教材"], "week.pdf", { type: "application/pdf" });

    await TeachingClassesService.uploadWeekFile("class-1", "week-1", file);

    expect(apiPostMultipartMock).toHaveBeenCalledTimes(1);
    const [url, form, options] = apiPostMultipartMock.mock.calls[0];
    expect(url).toContain("/api/v1/teaching-classes/class-1/weeks/week-1/files");
    expect(form).toBeInstanceOf(FormData);
    expect(form.get("file")).toBeInstanceOf(File);
    expect(form.get("file").name).toBe("week.pdf");
    expect(options).toEqual({ timeoutMs: 120_000 });
  });

  test("重試失敗項目用拓樸逾時，不用一般請求的 15 秒", async () => {
    await TeachingClassesService.retryFailed("class-1");

    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/teaching-classes/class-1/retry-failed",
      {},
      { timeoutMs: CLASS_TOPOLOGY_TIMEOUT_MS },
    );
    expect(CLASS_TOPOLOGY_TIMEOUT_MS).toBe(120_000);
  });

  test("對帳也用拓樸逾時（建機完成時可能同步套用拓樸）", async () => {
    await TeachingClassesService.reconcile("class-1");

    expect(apiPostMock).toHaveBeenCalledWith(
      "/api/v1/teaching-classes/class-1/reconcile",
      {},
      { timeoutMs: CLASS_TOPOLOGY_TIMEOUT_MS },
    );
  });
});
