// @vitest-environment happy-dom
/* 窄版（useTableFit）：申請紀錄、規格調整兩張表收到底仍放不下（手機）時改成一筆一張卡片：
   名稱＋一行說明、狀態徽章、一顆主要動作（其餘進 ⋮）；其他欄點卡片開申請詳情（跟點整列一樣）。
   放得下時的表格操作欄也是同一套：一顆主要動作＋⋮ */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listMy: vi.fn(),
  retry: vi.fn(),
  confirm: vi.fn(),
  canApply: vi.fn(() => false),
  canCancelSpec: vi.fn(() => false),
  auth: { user: { role: "student" } },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));
vi.mock("../../../services/vmRequests", () => ({
  VmRequestsService: { list: (...args) => mocks.list(...args), retry: (...args) => mocks.retry(...args) },
}));
vi.mock("../../../services/specChangeRequests", async (original) => ({
  ...await original(),
  SpecChangeRequestsService: { listMy: (...args) => mocks.listMy(...args) },
  canApplySpecRequest: (req) => mocks.canApply(req),
  canCancelSpecRequest: (req) => mocks.canCancelSpec(req),
  specRequestChangeLabel: () => "CPU 2 → 4",
  specRequestDisplayStatus: () => ({ key: "ready", labelKey: "spec.ready", color: "success" }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => mocks.auth }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("./RequestFormPage", () => ({ default: () => null }));

const { default: RequestsPage } = await import("./RequestsPage");
const { withQueryClient } = await import("../../../queries/testing");

const VM_REQUEST = {
  id: "r1", hostname: "docker-dify", resource_type: "vm", status: "pending",
  cores: 4, memory: 8192, storage: "local-lvm", os_info: "Ubuntu 26.04", username: "student",
  reason: "課堂要用", review_comment: null,
  created_at: "2026-12-02T06:00:00Z", reviewed_at: null,
  start_at: "2026-12-02T06:06:05Z", end_at: "2026-12-06T15:59:59Z",
  vmid: null, provisioning_status: "idle",
};

const SPEC_REQUEST = {
  id: "s1", vmid: 321, resource_name: "stayscope", status: "approved", apply_status: "ready",
  reason: "跑模型記憶體不夠", review_comment: null, created_at: "2026-12-01T06:00:00Z", applied_at: null,
};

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

async function renderPage({ requests = [VM_REQUEST], specs = [], width = 325 } = {}) {
  tableWidth = width;
  mocks.list.mockResolvedValue({ data: requests });
  mocks.listMy.mockResolvedValue({ data: specs });
  await act(async () => root.render(withQueryClient(<MemoryRouter initialEntries={["/my-requests"]}><RequestsPage /><LocationProbe /></MemoryRouter>)));
  await flush();
}

/* 目前網址：檢查「前往我的資源」有沒有換頁 */
function LocationProbe() {
  return <output data-testid="location">{useLocation().pathname}</output>;
}
const currentPath = () => host.querySelector("[data-testid='location']").textContent;

const rowOf = (name) => [...host.querySelectorAll("tbody tr")].find((tr) => tr.textContent.includes(name));
const cellsOf = (name) => [...rowOf(name).children];
const dialog = () => document.body.querySelector("[role='dialog']");
/* 選單項目文字前面帶 Material 圖示的 ligature 名稱（小寫開頭），只取 i18n key */
const menuItems = () => [...document.body.querySelectorAll("[role='menuitem']")].map((item) => item.textContent.match(/[A-Z]\w*\.\w+$/)?.[0]);

async function click(element) {
  await act(async () => element.dispatchEvent(new MouseEvent("click", { bubbles: true })));
  await flush();
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  mocks.auth.user = { role: "student" };
  mocks.canApply.mockReturnValue(false);
  mocks.canCancelSpec.mockReturnValue(false);
  mocks.confirm.mockResolvedValue(false);
  /* happy-dom 沒有版面：表格外框（直接包著 <table> 的那層）的寬度由測試指定 */
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.firstElementChild?.tagName === "TABLE" ? tableWidth : 0; },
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

test("1440 開著 AI 助手（約 567px）：收到只剩資源、狀態、操作，照樣是表格", async () => {
  await renderPage({ width: 567 });
  const table = host.querySelector("table");
  expect(table.hasAttribute("data-layout")).toBe(false);
  expect(host.querySelectorAll("thead th")).toHaveLength(3);
});

test("手機（表格區約 325px）的申請紀錄卡片：名稱＋預約期間、只有徽章、主要動作；系統、規格、原因不擠在卡片上", async () => {
  await renderPage();
  expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");
  /* 有詳情對話框：不另外加卡片展開 */
  expect(host.querySelector("[data-card-part]")).toBeNull();

  const [name, status, actions] = cellsOf("docker-dify");
  expect(cellsOf("docker-dify")).toHaveLength(3);
  expect(name.querySelector("button[aria-haspopup='dialog']").textContent).toBe("docker-dify");
  expect(name.textContent).toContain(" ~ ");
  expect(name.textContent).not.toContain("Ubuntu 26.04");
  expect(name.textContent).not.toContain("課堂要用");
  expect(name.textContent).not.toContain("RequestsPage.typeVm");
  expect(status.textContent).toBe("RequestsPage.statusPending");
  /* 待審核只能撤銷：撤銷就是那一顆，沒有 ⋮ */
  expect([...actions.querySelectorAll("button")].map((button) => button.textContent)).toEqual(["closeRequestRow.cancelRequest"]);
});

test("沒有預約時段的申請：說明行寫類型", async () => {
  await renderPage({ requests: [{ ...VM_REQUEST, start_at: null, end_at: null }] });
  expect(cellsOf("docker-dify")[0].textContent).toContain("RequestsPage.typeVm");
});

test("點卡片（不是按鈕）開申請詳情，跟點整列一樣", async () => {
  await renderPage();
  expect(dialog()).toBeNull();
  await click(cellsOf("docker-dify")[1]);
  expect(dialog()?.textContent).toContain("課堂要用");
});

test("開通失敗：重試是主要動作，撤銷與管理員的錯誤記錄進 ⋮；狀態欄不再放錯誤記錄鈕", async () => {
  mocks.auth.user = { role: "admin" };
  await renderPage({
    requests: [{ ...VM_REQUEST, status: "approved", provisioning_status: "failed", provisioning_error: "boom" }],
  });
  const [, status, actions] = cellsOf("docker-dify");
  expect(status.querySelector("button")).toBeNull();
  const buttons = [...actions.querySelectorAll("button")];
  expect(buttons[0].textContent).toContain("RequestRow.retry");
  expect(buttons).toHaveLength(2);

  await click(buttons[1]);
  expect(menuItems()).toEqual(["RequestRow.viewErrorLog", "RequestRow.cancelRequest"]);
  /* 開選單不會順便開詳情 */
  expect(dialog()).toBeNull();
});

test("已開好、沒有動作的申請：操作欄不畫內容（卡片不留空的按鈕列）", async () => {
  await renderPage({ requests: [{ ...VM_REQUEST, status: "approved", vmid: 120, provisioning_status: "idle" }] });
  const actions = cellsOf("docker-dify")[2];
  expect(actions.childNodes).toHaveLength(0);
});

test("快速練習的申請：沒有取消按鈕（整組建立、整組回收，不能單獨撤銷）", async () => {
  await renderPage({
    requests: [{ ...VM_REQUEST, status: "approved", vmid: null, provisioning_status: "idle", request_kind: "quick_template" }],
  });
  const actions = cellsOf("docker-dify")[2];
  expect(actions.querySelectorAll("button")).toHaveLength(0);
  expect(actions.textContent).not.toContain("RequestRow.cancelRequest");
});

test("課程實驗的申請：沒有取消按鈕（整組建立、整組回收，不能單獨撤銷）", async () => {
  await renderPage({
    requests: [{ ...VM_REQUEST, status: "approved", vmid: null, provisioning_status: "idle", request_kind: "course" }],
  });
  const actions = cellsOf("docker-dify")[2];
  expect(actions.querySelectorAll("button")).toHaveLength(0);
  expect(actions.textContent).not.toContain("RequestRow.cancelRequest");
});

test("一般研究的申請：仍有取消按鈕", async () => {
  await renderPage({
    requests: [{ ...VM_REQUEST, status: "approved", vmid: null, provisioning_status: "idle", request_kind: "research" }],
  });
  const actions = cellsOf("docker-dify")[2];
  expect([...actions.querySelectorAll("button")].map((button) => button.textContent)).toEqual(["closeRequestRow.cancelRequest"]);
});

test("規格調整卡片：機器名稱＋變更內容、只有徽章；能套用時套用是主要動作、撤銷進 ⋮", async () => {
  mocks.canApply.mockReturnValue(true);
  mocks.canCancelSpec.mockReturnValue(true);
  await renderPage({ requests: [], specs: [SPEC_REQUEST] });
  expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");

  const [name, status, actions] = cellsOf("stayscope");
  expect(name.textContent).toContain("CPU 2 → 4");
  expect(name.textContent).not.toContain("跑模型記憶體不夠");
  expect(status.textContent).toBe("spec.ready");
  const buttons = [...actions.querySelectorAll("button")];
  expect(buttons).toHaveLength(2);
  expect(buttons[0].textContent).toContain("SpecRequestRow.apply");

  await click(buttons[1]);
  expect(menuItems()).toEqual(["SpecRequestRow.cancel"]);
});

test("規格調整待審核：只能撤銷，撤銷就是那一顆", async () => {
  mocks.canCancelSpec.mockReturnValue(true);
  await renderPage({ requests: [], specs: [{ ...SPEC_REQUEST, status: "pending" }] });
  const buttons = [...cellsOf("stayscope")[2].querySelectorAll("button")];
  expect(buttons.map((button) => button.textContent)).toEqual(["closeSpecRequestRow.cancel"]);
});

/* 表格（放得下時）的操作欄跟卡片同一套：一顆主要動作＋⋮，不再兩三顆彩色按鈕並排 */
test("表格：開通失敗只放重試＋⋮，撤銷在選單裡；管理員的錯誤記錄仍掛在狀態欄、不進 ⋮", async () => {
  mocks.auth.user = { role: "admin" };
  await renderPage({
    width: 1400,
    requests: [{ ...VM_REQUEST, status: "approved", provisioning_status: "failed", provisioning_error: "boom" }],
  });
  expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
  const cells = cellsOf("docker-dify");
  const status = cells.at(-2);
  const actions = cells.at(-1);
  expect(status.querySelector("button[aria-label='RequestRow.viewErrorLog']")).not.toBeNull();
  const buttons = [...actions.querySelectorAll("button")];
  expect(buttons).toHaveLength(2);
  expect(buttons[0].textContent).toContain("RequestRow.retry");
  expect(buttons[1].getAttribute("aria-haspopup")).toBe("menu");

  await click(buttons[1]);
  expect(menuItems()).toEqual(["RequestRow.cancelRequest"]);
});

test("表格：沒有動作的申請畫「—」；規格調整能套用時是套用＋⋮", async () => {
  mocks.canApply.mockReturnValue(true);
  mocks.canCancelSpec.mockReturnValue(true);
  await renderPage({
    width: 1400,
    requests: [{ ...VM_REQUEST, status: "approved", vmid: 120, provisioning_status: "idle" }],
    specs: [SPEC_REQUEST],
  });
  expect(cellsOf("docker-dify").at(-1).textContent).toBe("—");
  const buttons = [...cellsOf("stayscope").at(-1).querySelectorAll("button")];
  expect(buttons).toHaveLength(2);
  expect(buttons[0].textContent).toContain("SpecRequestRow.apply");
  await click(buttons[1]);
  expect(menuItems()).toEqual(["SpecRequestRow.cancel"]);
});

test("機器異常（機器已建立、之後的處理失敗）：重試是主要動作，前往我的資源進 ⋮；選了換到我的資源", async () => {
  await renderPage({
    width: 1400,
    requests: [{ ...VM_REQUEST, status: "approved", vmid: 120, provisioning_status: "failed" }],
  });
  const buttons = [...cellsOf("docker-dify").at(-1).querySelectorAll("button")];
  expect(buttons[0].textContent).toContain("RequestRow.retry");
  expect(buttons).toHaveLength(2);
  expect(buttons[1].getAttribute("aria-haspopup")).toBe("menu");

  await click(buttons[1]);
  expect(menuItems()).toEqual(["RequestRow.goToResources"]);
  expect(dialog()).toBeNull();

  await click(document.body.querySelector("[role='menuitem']"));
  expect(currentPath()).toBe("/my-resources");
  expect(dialog()).toBeNull();
});

test("從 ⋮ 選撤銷：跟列上的撤銷一樣先跳確認，不會順便開詳情", async () => {
  await renderPage({
    width: 1400,
    requests: [{ ...VM_REQUEST, status: "approved", provisioning_status: "failed" }],
  });
  const [, menuButton] = cellsOf("docker-dify").at(-1).querySelectorAll("button");
  await click(menuButton);
  const cancelItem = document.body.querySelector("[role='menuitem']");
  await click(cancelItem);
  expect(mocks.confirm).toHaveBeenCalledTimes(1);
  expect(dialog()).toBeNull();
});

test("重試送出中：重試鈕停用但字不換（寬度不變），⋮ 裡的撤銷也停用", async () => {
  mocks.retry.mockReturnValue(new Promise(() => {}));
  await renderPage({
    width: 1400,
    requests: [{ ...VM_REQUEST, status: "approved", provisioning_status: "failed" }],
  });
  const [retryButton, menuButton] = cellsOf("docker-dify").at(-1).querySelectorAll("button");
  await click(retryButton);
  expect(mocks.retry).toHaveBeenCalledWith("r1");
  expect(retryButton.disabled).toBe(true);
  expect(retryButton.textContent).toContain("RequestRow.retry");

  await click(menuButton);
  expect(document.body.querySelector("[role='menuitem']").disabled).toBe(true);
});
