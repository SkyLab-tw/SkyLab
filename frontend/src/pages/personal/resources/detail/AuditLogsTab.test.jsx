// @vitest-environment happy-dom
/**
 * 操作紀錄分頁：首載失敗要顯示可重試的錯誤畫面，不可停在沒有重試按鈕的錯誤狀態。
 */
import { act } from "react";
import { beforeEach, describe, expect, test, vi } from "vitest";
import AuditLogsTab from "./AuditLogsTab";
import { withQueryClient } from "../../../../queries/testing";
import { flush, host, root, setupRoot } from "../../../../testUtils";

const mocks = vi.hoisted(() => ({ listForResource: vi.fn(), t: (key) => key }));
vi.mock("../../../../services/auditLogs", () => ({ AuditLogsService: { listForResource: mocks.listForResource } }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t, i18n: { language: "zh-TW" } }),
}));

const LOGS = [
  { id: 1, created_at: "2026-12-10T02:00:00Z", action: "resource_start", details: "開機", user_full_name: "王小明", user_email: "wang@campus.edu.tw" },
];

beforeEach(() => {
  vi.clearAllMocks();
});

setupRoot();

describe("AuditLogsTab", () => {
  test("載入失敗時顯示重試按鈕，按了重試成功就列出紀錄", async () => {
    mocks.listForResource.mockRejectedValueOnce(new Error("502 Bad Gateway"));
    await act(async () => root.render(withQueryClient(<AuditLogsTab vmid={105} />)));
    await flush();

    const retryButton = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("Error.retry"));
    expect(retryButton).toBeTruthy();
    expect(host.querySelector("tbody")).toBeNull();

    mocks.listForResource.mockResolvedValue({ count: LOGS.length, data: LOGS });
    await act(async () => retryButton.click());
    await flush();

    expect([...host.querySelectorAll("tbody tr")]).toHaveLength(1);
    expect(host.textContent).toContain("王小明");
  });
});
