// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import ResourcesPage from "./ResourcesPage";
import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

/**
 * 手機寬度（收到底仍放不下）：我的資源改成卡片，只留主要資訊——
 * 第一行名稱＋狀態徽章，一行說明（系統；有環境名稱、到期日才多寫，一段一個 <span>、分隔點由樣式畫），
 * 按鈕列左邊是連線資訊（IP、對外網址），機器開著才放；
 * 類型、VMID、「個人申請」徽章、預設的 Custom 環境不畫，群組有開有關時直接寫台數
 */

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listMySessions: vi.fn(),
  listRequests: vi.fn(),
  t: (key) => key,
}));

vi.mock("../../../services/resources", () => ({ ResourcesService: { list: mocks.list } }));
vi.mock("../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: mocks.listMySessions } }));
vi.mock("../../../services/vmRequests", () => ({ VmRequestsService: { list: mocks.listRequests } }));
vi.mock("react-router-dom", () => ({ useNavigate: () => vi.fn() }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "u1", role: "teacher" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/QuotaUsageBar/QuotaUsageBar", () => ({ default: () => null }));
vi.mock("../../../components/MachineKindBadge/MachineKindBadge", () => ({
  default: ({ kind, plain }) => <span data-kind={kind} data-plain={plain ? "true" : "false"} />,
}));

const RESOURCES = [
  { vmid: 103, name: "web-new", type: "lxc", status: "running", request_id: "r103", machine_kind: "personal",
    environment_type: "Docker", os_info: "Ubuntu 24.04", ip_address: "10.20.0.18", expiry_date: "2027-01-31" },
  { vmid: 109, name: "shared-lab", type: "lxc", status: "running", request_id: "r109", machine_kind: "shared",
    owner_name: "李小華", environment_type: "Python", os_info: "Ubuntu 22.04", ip_address: "10.20.0.9" },
  /* 沒選環境範本（後端存 Custom）、關機中 */
  { vmid: 110, name: "api-off", type: "qemu", status: "stopped", request_id: "r110", machine_kind: "personal",
    environment_type: "Custom", os_info: "Debian 12", ip_address: "10.20.0.10", public_urls: ["https://api-off.example.test"] },
  /* 同一個課程班級的兩台：一台開著、一台關著 */
  { vmid: 201, name: "c-1", type: "lxc", status: "running", request_id: "r201", machine_kind: "teaching_class",
    teaching_class_id: "class-1", teaching_class_name: "網路實務", os_info: "Kali" },
  { vmid: 202, name: "c-2", type: "lxc", status: "stopped", request_id: "r202", machine_kind: "teaching_class",
    teaching_class_id: "class-1", teaching_class_name: "網路實務", os_info: "Ubuntu" },
];

let root;
let host;
let client;
const originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");

async function renderPage() {
  await act(async () => { root.render(withQueryClient(<ResourcesPage />, client)); });
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const rowNamed = (name) => [...host.querySelectorAll("tbody tr")]
  .find((tr) => tr.querySelector('td:first-child :is(strong, [data-guide="resource-open-detail"])')?.textContent === name);

/* 說明行的每一段（分隔點是樣式畫的，不在文字裡） */
const metaChunks = (row) => [...row.querySelectorAll("td:first-child small > span")].map((chunk) => chunk.textContent);

beforeEach(() => {
  vi.resetAllMocks();
  window.localStorage.clear();
  client = createTestQueryClient();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.t = (key) => key;
  mocks.list.mockResolvedValue(RESOURCES);
  mocks.listMySessions.mockResolvedValue([]);
  mocks.listRequests.mockResolvedValue({ data: [] });
  /* happy-dom 沒有版面：表格區給手機的寬度（比收到底的 566px 窄） */
  Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, get: () => 320 });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
});

describe("ResourcesPage 手機卡片", () => {
  test("單台機器：名稱＋狀態、一行環境與到期日、IP 在按鈕列；不畫類型、VMID 與個人申請徽章", async () => {
    await renderPage();
    expect(host.querySelector("table").getAttribute("data-layout")).toBe("cards");

    const row = rowNamed("web-new");
    const cells = row.querySelectorAll(":scope > td");
    expect(cells).toHaveLength(3);
    const meta = metaChunks(row);
    expect(meta.slice(0, 2)).toEqual(["Docker", "Ubuntu 24.04"]);
    expect(meta).toHaveLength(3);
    expect(meta[2]).toContain("ResourcesPage.colExpiry");
    expect(cells[0].textContent).not.toContain("ResourcesPage.typeLxc");
    expect(cells[0].textContent).not.toContain("ResourceRow.vmidSuffix");
    expect(row.querySelector("[data-kind]")).toBeNull();
    /* 狀態格只有徽章 */
    expect(cells[1].children).toHaveLength(1);
    expect(cells[1].textContent).toBe("ResourcesPage.statusRunning");
    expect(cells[2].textContent).toContain("10.20.0.18");
  });

  test("不是自己申請的機器照樣標來源；沒有到期日就不寫", async () => {
    await renderPage();
    const row = rowNamed("shared-lab");
    expect(row.querySelector('[data-kind="shared"]')).not.toBeNull();
    expect(metaChunks(row)).toEqual(["Python", "Ubuntu 22.04"]);
  });

  test("沒選環境範本的機器不寫 Custom；關機時按鈕列不放 IP 與對外網址", async () => {
    await renderPage();
    const row = rowNamed("api-off");
    expect(metaChunks(row)).toEqual(["Debian 12"]);
    const actions = row.querySelector(":scope > td:last-child");
    expect(actions.textContent).not.toContain("10.20.0.10");
    expect(actions.querySelector("a")).toBeNull();
    expect(actions.textContent).toContain("ResourceRow.launchStartAndEnter");
  });

  test("群組裡的機器：開著的放 IP，關著的不放；預設的 Custom 角色不寫", async () => {
    mocks.list.mockResolvedValue(RESOURCES.map((resource) => resource.teaching_class_id
      ? { ...resource, environment_type: "Custom", ip_address: resource.vmid === 201 ? "10.40.1.11" : "10.40.1.12" }
      : resource));
    await renderPage();
    const running = rowNamed("Kali");
    const stopped = rowNamed("Ubuntu");
    expect(running.querySelector(":scope > td:last-child").textContent).toContain("10.40.1.11");
    expect(stopped.querySelector(":scope > td:last-child").textContent).not.toContain("10.40.1.12");
    expect(metaChunks(running)).toEqual([]);
  });

  test("群組有開有關：徽章直接寫台數，說明行是來源與台數", async () => {
    await renderPage();
    const row = rowNamed("網路實務");
    const cells = row.querySelectorAll(":scope > td");
    expect(cells[1].textContent).toBe("EnvironmentGroupRows.runningCount");
    expect(cells[0].querySelector('[data-kind="teaching_class"][data-plain="true"]')).not.toBeNull();
    expect(cells[0].textContent).toContain("EnvironmentGroupRows.cardMachineCount");
    expect(cells[0].textContent).not.toContain("EnvironmentGroupRows.byCourseSchedule");
  });
});

describe("ResourcesPage 群組狀態（表格）", () => {
  test("有開有關寫成部分執行中，不把後端的 active 原字印出來", async () => {
    Object.defineProperty(HTMLElement.prototype, "clientWidth", { configurable: true, get: () => 1400 });
    await renderPage();
    expect(host.querySelector("table").hasAttribute("data-layout")).toBe(false);
    const row = rowNamed("網路實務");
    expect(row.textContent).toContain("ResourcesPage.statusPartialRunning");
    expect(row.textContent).not.toContain("active");
  });
});
