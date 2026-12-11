// @vitest-environment happy-dom
/**
 * 操作紀錄分頁的窄版收欄與卡片（樣式規範表格規則四）：
 * 先收動作（徽章改畫在詳細上方）、再收操作者（寫在時間底下）；手機寬度改成卡片，操作者的 Email 點卡片展開。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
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
  { id: 2, created_at: "2026-12-09T02:00:00Z", action: "mining_detected", details: "CPU 連續 6 小時超過 95%", user_full_name: null, user_email: null },
];

let host;
let root;
let tableWidth;
const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.listForResource.mockResolvedValue({ count: LOGS.length, data: LOGS });
  /* happy-dom 沒有版面：表格區（.tableFit）的寬度由測試指定 */
  tableWidth = 0;
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return String(this.className).includes("tableFit") ? tableWidth : 0; },
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
});

async function renderAt(width) {
  tableWidth = width;
  await act(async () => root.render(withQueryClient(<AuditLogsTab vmid={105} />)));
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
const rows = () => [...host.querySelectorAll("tbody tr")];

test("筆電寬度四欄都在", async () => {
  await renderAt(900);
  expect(headers()).toEqual([
    "AuditLogsTab.colTime", "AuditLogsTab.colOperator", "AuditLogsTab.colAction", "AuditLogsTab.colDetails",
  ]);
  expect(rows()[0].cells[1].textContent).toBe("王小明wang@campus.edu.tw");
});

test("開著 AI 助手時動作徽章收到詳細上方、操作者收到時間底下，不橫捲", async () => {
  await renderAt(552);
  expect(headers()).toEqual(["AuditLogsTab.colTime", "AuditLogsTab.colDetails"]);
  expect(host.querySelector("table").dataset.layout).toBeUndefined();
  const [time, details] = rows()[0].cells;
  expect(time.querySelector('[class*="foldedLine"]').textContent).toBe("王小明");
  expect(details.textContent).toBe("AuditLogsTab.action.resource_start開機");
  expect(details.getAttribute("title")).toBe("開機");
  /* 沒有操作者的紀錄寫「系統」 */
  expect(rows()[1].cells[0].querySelector('[class*="foldedLine"]').textContent).toBe("AuditLogsTab.system");
});

test("手機寬度改成卡片：時間＋動作徽章、操作者、詳細全文；Email 點卡片展開", async () => {
  await renderAt(310);
  expect(host.querySelector("table").dataset.layout).toBe("cards");
  const card = rows()[0];
  const [main, details] = card.cells;
  expect(main.textContent).toContain("AuditLogsTab.action.resource_start");
  expect(main.textContent).toContain("王小明");
  expect(main.textContent).toContain("開機");
  expect(main.textContent).not.toContain("wang@campus.edu.tw");
  /* 詳細欄在卡片上不畫（整張卡片由時間欄畫） */
  expect(details.childNodes).toHaveLength(0);

  const toggle = card.querySelector('[data-card-part="toggle"] button');
  await act(async () => toggle.click());
  const expanded = card.querySelector('[data-card-part="details"]');
  expect(expanded.querySelector("dt").textContent).toBe("AuditLogsTab.colOperator");
  expect(expanded.querySelector("dd").textContent).toBe("王小明wang@campus.edu.tw");
});
