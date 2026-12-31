// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import ResourcesPage from "./ResourcesPage";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

/** 我的資源的搜尋：機器列、群組、建立中的申請一起篩；機器列維持後端給的順序 */

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listMySessions: vi.fn(),
  listRequests: vi.fn(),
  t: (key, options) => (options?.shown != null ? `${key}:${options.shown}/${options.count}` : key),
}));

vi.mock("../../../services/resources", () => ({ ResourcesService: { list: mocks.list } }));
vi.mock("../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: mocks.listMySessions } }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: { list: mocks.listRequests } }));
vi.mock("react-router-dom", () => ({ useNavigate: () => vi.fn() }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "student" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({ default: () => null }));

let root;
let host;
let client;

async function flush() {
  await act(async () => {
    /* TanStack Query 以 macrotask 批次通知，先等一個 timer tick */
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<ResourcesPage />, client)); });
  await flush();
}

const searchBox = () => host.querySelector('input[aria-label="ResourcesPage.searchPlaceholder"]');

async function search(value) {
  const input = searchBox();
  const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  await act(async () => {
    setValue.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

/* 表格裡每一列的名稱照畫面順序：可進詳情的名稱是按鈕，其他列仍是 strong */
const rowNames = () => [...host.querySelectorAll('tbody tr > td:first-child :is(strong, [data-guide="resource-open-detail"])')].map((el) => el.textContent);

/* 後端已依建立時間新到舊排好：web-new 最新 */
const RESOURCES = [
  { vmid: 103, name: "web-new", type: "lxc", status: "running", request_id: "r103", environment_type: "Docker", os_info: "Ubuntu 24.04" },
  { vmid: 101, name: "db-old", type: "qemu", status: "stopped", request_id: "r101", environment_type: "PostgreSQL", os_info: "Debian 12" },
  { vmid: 102, name: "web-mid", type: "lxc", status: "stopped", request_id: "r102", environment_type: "Docker", os_info: "Ubuntu 22.04" },
  /* 同一個課程班級的兩台：前端收成一組 */
  { vmid: 201, name: "c-1", type: "lxc", status: "running", request_id: "r201", teaching_class_id: "class-1", teaching_class_name: "網路實務", os_info: "Kali" },
  { vmid: 202, name: "c-2", type: "lxc", status: "running", request_id: "r202", teaching_class_id: "class-1", teaching_class_name: "網路實務", os_info: "Ubuntu" },
];

beforeEach(() => {
  vi.resetAllMocks();
  window.localStorage.clear();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.list.mockResolvedValue(RESOURCES);
  mocks.listMySessions.mockResolvedValue([]);
  mocks.listRequests.mockResolvedValue({ data: [
    { id: "q1", hostname: "lab-pending", status: "pending", resource_type: "lxc", vmid: null },
  ] });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  window.localStorage.clear();
});

describe("ResourcesPage search", () => {
  test("machine rows keep the order the API returned (newest first)", async () => {
    await renderPage();
    const names = rowNames();
    expect(names.indexOf("web-new")).toBeLessThan(names.indexOf("db-old"));
    expect(names.indexOf("db-old")).toBeLessThan(names.indexOf("web-mid"));
  });

  test("searching filters machines, groups and creating rows together, keeping order", async () => {
    await renderPage();

    await search("web");
    expect(rowNames()).toEqual(["web-new", "web-mid"]);

    await search("ubuntu");
    /* 群組只列符合的那台（課程機的名稱顯示老師取的 os_info），名稱下寫出 2 台中有 1 台符合 */
    expect(rowNames()).toEqual(["網路實務", "Ubuntu", "web-new", "web-mid"]);
    expect(host.textContent).toContain("EnvironmentGroupRows.matchCount:1/2");

    await search("lab-pending");
    expect(rowNames()).toEqual(["lab-pending"]);
  });

  test("no match shows the filtered empty state, and clearing restores the list", async () => {
    await renderPage();
    await search("windows");
    expect(host.querySelector("table")).toBeNull();
    expect(host.textContent).toContain("ResourcesPage.emptyFilteredTitle");
    /* 搜尋框留著讓人改字 */
    expect(searchBox()).toBeTruthy();

    const clear = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("EmptyState.clearSearch"));
    await act(async () => { clear.click(); });
    expect(searchBox().value).toBe("");
    expect(rowNames()).toContain("web-new");
  });

  test("an empty list shows the empty state without a search box", async () => {
    mocks.list.mockResolvedValue([]);
    mocks.listRequests.mockResolvedValue({ data: [] });
    await renderPage();
    expect(searchBox()).toBeNull();
  });
});
