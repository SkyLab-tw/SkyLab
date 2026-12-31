// @vitest-environment happy-dom
/**
 * 操作紀錄分頁：首載失敗要顯示可重試的錯誤畫面，不可停在沒有重試按鈕的錯誤狀態。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";
import AuditLogsTab from "./AuditLogsTab";
import { withQueryClient } from "../../../../queries/testing";

const mocks = vi.hoisted(() => ({ listForResource: vi.fn(), t: (key) => key }));
vi.mock("../../../../services/auditLogs", () => ({ AuditLogsService: { listForResource: mocks.listForResource } }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t, i18n: { language: "zh-TW" } }),
}));

const LOGS = [
  { id: 1, created_at: "2026-12-10T02:00:00Z", action: "resource_start", details: "開機", user_full_name: "王小明", user_email: "wang@campus.edu.tw" },
];

let host;
let root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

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
