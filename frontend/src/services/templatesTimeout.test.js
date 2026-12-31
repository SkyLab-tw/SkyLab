/**
 * templatesTimeout.test.js
 * 驗證範本附件上傳放寬逾時：上限 50 MB，上傳時間全算在逾時內，
 * 一般請求的 15 秒預設值在慢的網路上一定被切斷。
 */

import { beforeEach, describe, expect, test, vi } from "vitest";

const { apiPostMultipartMock } = vi.hoisted(() => ({
  apiPostMultipartMock: vi.fn(),
}));

vi.mock("./api", () => ({
  apiDelete: vi.fn(),
  apiGet: vi.fn(),
  apiGetBlob: vi.fn(),
  apiPatch: vi.fn(),
  apiPost: vi.fn(),
  apiPostMultipart: apiPostMultipartMock,
}));

import { TemplatesService } from "./templates";

beforeEach(() => {
  apiPostMultipartMock.mockReset();
});

describe("TemplatesService 上傳逾時", () => {
  test("uploadAttachment 帶放寬的逾時並把檔案放進表單", async () => {
    const file = new File(["manual"], "manual.pdf", { type: "application/pdf" });

    await TemplatesService.uploadAttachment("tpl-1", file);

    expect(apiPostMultipartMock).toHaveBeenCalledTimes(1);
    const [url, form, options] = apiPostMultipartMock.mock.calls[0];
    expect(url).toContain("/api/v1/templates/tpl-1/attachments");
    expect(form).toBeInstanceOf(FormData);
    expect(form.get("file")).toBeInstanceOf(File);
    expect(form.get("file").name).toBe("manual.pdf");
    expect(options).toEqual({ timeoutMs: 120_000 });
  });
});
