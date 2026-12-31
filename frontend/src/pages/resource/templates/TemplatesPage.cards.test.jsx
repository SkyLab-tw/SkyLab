// @vitest-environment happy-dom
/* 窄版（useTableFit）：表格區放得下就照表格收欄；手機收到底仍放不下改成一個範本一張卡片：
   名稱＋VMID、狀態徽章、⋮，類型、可見範圍、版本點卡片原地展開（範本沒有詳情頁） */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { notifyManager } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";
import TemplatesPage from "./TemplatesPage";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  t: (key, options) => (options?.version != null ? `${key}:${options.version}` : key),
  toast: { success: vi.fn(), error: vi.fn() },
  auth: { user: { id: "teacher-1", role: "teacher" } },
}));

vi.mock("../../../services/templates", () => ({
  TemplatesService: {
    list: mocks.list,
    listAttachments: vi.fn(),
    downloadAttachment: vi.fn(),
    startUpdateCycle: vi.fn(),
    finishUpdateCycle: vi.fn(),
    cancelUpdateCycle: vi.fn(),
    retry: vi.fn(),
    remove: vi.fn(),
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({ ...await importOriginal(), useTranslation: () => ({ t: mocks.t }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => mocks.auth }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("./TemplateFormDialog", () => ({ default: () => null }));
vi.mock("./TemplateCloneDialog", () => ({ default: () => null }));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
let tableWidth;
let host;
let root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  notifyManager.setScheduler((cb) => cb());
  /* happy-dom 沒有版面：表格區（導覽錨點 templates-table 底下那一層）的寬度由測試指定 */
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.parentElement?.getAttribute("data-guide") === "templates-table" ? tableWidth : 0; },
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  notifyManager.setScheduler((cb) => setTimeout(cb, 0));
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
});

const TEMPLATE = {
  id: 1,
  name: "ubuntu-base",
  description: "Ubuntu 24.04 基本映像",
  status: "ready",
  resource_type: "qemu",
  visibility: "global",
  version: 3,
  pve_vmid: 9001,
  attachment_count: 0,
  owner_id: "teacher-1",
};

async function renderAt(width) {
  tableWidth = width;
  mocks.list.mockResolvedValue({ data: [TEMPLATE] });
  await act(async () => { root.render(withQueryClient(<TemplatesPage />)); });
  await flush();
}

const headers = () => [...host.querySelectorAll("thead th")].map((th) => th.textContent);
const cardCells = () => [...host.querySelector("tbody tr").children].filter((cell) => !cell.hasAttribute("data-card-part"));

test("1440 開著 AI 助手（約 567px）：收掉 VMID、類型、版本，照樣是表格", async () => {
  await renderAt(567);
  expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
  expect(headers()).toEqual([
    "TemplatesPage.columnName",
    "TemplatesPage.columnStatus",
    "TemplatesPage.columnVisibility",
    "TemplatesPage.columnActions",
  ]);
  /* 收起的 VMID、類型、版本寫在名稱底下，描述照常 */
  expect(cardCells()[0].textContent).toContain("9001 · VM · TemplatesPage.versionLabel:3");
  expect(cardCells()[0].textContent).toContain("Ubuntu 24.04 基本映像");
});

test("手機（表格區約 325px）：一張卡片只有名稱＋VMID、狀態、⋮；類型、可見範圍、版本與說明點卡片展開", async () => {
  await renderAt(325);
  expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");

  const [name, status, actions] = cardCells();
  expect(cardCells()).toHaveLength(3);
  expect(name.textContent).toContain("ubuntu-base");
  expect(name.textContent).toContain("TemplatesPage.columnVmid 9001");
  /* 描述、類型、版本不擠在卡片上 */
  expect(name.textContent).not.toContain("Ubuntu 24.04");
  expect(name.textContent).not.toContain("VM ·");
  expect(status.querySelector("p")).toBeNull();
  expect(actions.querySelector('[data-guide="templates-menu"]')).not.toBeNull();

  const toggle = host.querySelector("[data-card-part='toggle'] button");
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  /* 按 ⋮ 不會展開卡片 */
  await act(async () => { actions.querySelector("button").click(); });
  expect(toggle.getAttribute("aria-expanded")).toBe("false");

  await act(async () => { name.click(); });
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  const details = host.querySelector("[data-card-part='details']");
  expect([...details.querySelectorAll("dt")].map((dt) => dt.textContent)).toEqual([
    "TemplatesPage.columnType",
    "TemplatesPage.columnVisibility",
    "TemplatesPage.columnVersion",
    "TemplatesPage.cardDescription",
  ]);
  expect([...details.querySelectorAll("dd")].map((dd) => dd.textContent)).toEqual([
    "VM",
    "TemplatesPage.visibilityGlobal",
    "TemplatesPage.versionLabel:3",
    "Ubuntu 24.04 基本映像",
  ]);
});

test("表格模式：錯誤原因的 title 帶全文，滑鼠移上去看得到被截掉的部分", async () => {
  const errorMessage = "轉換失敗：磁碟空間不足，詳細原因請看背景任務紀錄（這段很長，欄位放不下）";
  tableWidth = 1000;
  mocks.list.mockResolvedValue({ data: [{ ...TEMPLATE, status: "failed", error_message: errorMessage }] });
  await act(async () => { root.render(withQueryClient(<TemplatesPage />)); });
  await flush();
  const errorEl = [...host.querySelectorAll("p")].find((p) => p.textContent === errorMessage);
  expect(errorEl).not.toBeUndefined();
  expect(errorEl.getAttribute("title")).toBe(errorMessage);
});

test("手機卡片展開：錯誤原因完整列出，不只顯示一行", async () => {
  const errorMessage = "轉換失敗：磁碟空間不足，詳細原因請看背景任務紀錄（這段很長，欄位放不下）";
  tableWidth = 325;
  mocks.list.mockResolvedValue({ data: [{ ...TEMPLATE, status: "failed", error_message: errorMessage }] });
  await act(async () => { root.render(withQueryClient(<TemplatesPage />)); });
  await flush();
  const name = cardCells()[0];
  await act(async () => { name.click(); });
  const details = host.querySelector("[data-card-part='details']");
  expect([...details.querySelectorAll("dt")].map((dt) => dt.textContent)).toEqual([
    "TemplatesPage.columnType",
    "TemplatesPage.columnVisibility",
    "TemplatesPage.columnVersion",
    "TemplatesPage.cardError",
    "TemplatesPage.cardDescription",
  ]);
  expect([...details.querySelectorAll("dd")].map((dd) => dd.textContent)).toEqual([
    "VM",
    "TemplatesPage.visibilityGlobal",
    "TemplatesPage.versionLabel:3",
    errorMessage,
    "Ubuntu 24.04 基本映像",
  ]);
});

test("建立中還沒有 VMID 的範本：卡片不寫空的 VMID 行", async () => {
  tableWidth = 325;
  mocks.list.mockResolvedValue({ data: [{ ...TEMPLATE, status: "creating", pve_vmid: null }] });
  await act(async () => { root.render(withQueryClient(<TemplatesPage />)); });
  await flush();
  expect(cardCells()[0].textContent).not.toContain("TemplatesPage.columnVmid");
});
