// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  overview: null,
  t: (key) => key,
}));

vi.mock("../../../services/monitoring", () => ({
  MonitoringService: {
    listAlerts: () => Promise.resolve([]),
    createGrafanaSession: () => Promise.resolve({ enabled: false }),
    getNodeRrd: () => Promise.resolve([]),
  },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../hooks/usePveOverview", () => ({
  default: () => ({ overview: mocks.overview, loading: false, error: null }),
}));
vi.mock("../../../components/RrdChart/RrdChart", () => ({ default: () => null }));
vi.mock("./MiningIncidentsPanel", () => ({ default: () => null }));
vi.mock("./SystemHealthCard", () => ({ default: () => null }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { default: MonitoringPage } = await import("./MonitoringPage");

const GB = 1024 ** 3;

const OVERVIEW = {
  cpu_used: 7.2, cpu_total: 32,
  mem_used: 60 * GB, mem_total: 128 * GB,
  disk_used: 1000 * GB, disk_total: 4000 * GB,
  nodes_online: 1, nodes_total: 2,
  vms_running: 3, vms_stopped: 1, lxc_running: 0, lxc_stopped: 0,
  nodes: [
    {
      node: "pve1", status: "online", connection_name: "主叢集",
      cpu: 0.452, maxcpu: 16, mem: 6 * GB, maxmem: 10 * GB, disk: 200 * GB, maxdisk: 1000 * GB,
      vm_count: 12, uptime: 90_000,
    },
    {
      node: "pve2", status: "offline", connection_name: null,
      cpu: 0, maxcpu: 16, mem: 0, maxmem: 0, disk: 0, maxdisk: 0, vm_count: 0, uptime: 0,
    },
  ],
  top_cpu: [{ vmid: 101, name: "web-01", node: "pve1", type: "qemu", cpu: 0.45, mem: 2 * GB }],
  top_mem: [{ vmid: 202, name: "db-01", node: "pve1", type: "lxc", cpu: 0.1, mem: 8 * GB }],
};

let host;
let root;
let originalClientWidth;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.overview = OVERVIEW;
  /* 節點用量卡預設收起：測試要看表格，先記成展開 */
  window.localStorage.setItem("skylab.monitoringNodesOpen", "1");
  /* happy-dom 沒有版面：包著表格的那一層（.tableScroll）一律當成手機寬（約 325px） */
  originalClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "clientWidth");
  Object.defineProperty(HTMLElement.prototype, "clientWidth", {
    configurable: true,
    get() { return this.firstElementChild?.tagName === "TABLE" ? 325 : 0; },
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  window.localStorage.removeItem("skylab.monitoringNodesOpen");
  if (originalClientWidth) Object.defineProperty(HTMLElement.prototype, "clientWidth", originalClientWidth);
  else delete HTMLElement.prototype.clientWidth;
});

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage() {
  await act(async () => root.render(withQueryClient(<MonitoringPage />)));
  await flush();
}

const cardCells = (row) => [...row.children].filter((td) => !td.hasAttribute("data-card-part"));

async function expand(row) {
  await act(async () => cardCells(row)[0].click());
  const details = row.querySelector("[data-card-part='details']");
  return {
    labels: [...details.querySelectorAll("dt")].map((dt) => dt.textContent),
    values: [...details.querySelectorAll("dd")].map((dd) => dd.textContent),
  };
}

test("手機（約 325px）Top 5：名稱當標題、底下一行 VMID，用量在右上；節點、類型點卡片展開", async () => {
  await renderPage();

  const [cpuTable, memTable] = host.querySelectorAll("[data-guide='monitoring-top'] table");
  expect(cpuTable.getAttribute("data-layout")).toBe("cards");
  expect(memTable.getAttribute("data-layout")).toBe("cards");

  const row = cpuTable.querySelector("tbody tr");
  const [title, metric] = cardCells(row);
  expect(cardCells(row)).toHaveLength(2);
  expect(title.textContent).toBe("web-01VMID101");
  expect(metric.textContent).toBe("45.0%");

  expect(await expand(row)).toEqual({
    labels: ["MonitoringPage.colNode", "MonitoringPage.colType"],
    values: ["pve1", "VM"],
  });
});

test("手機（約 325px）節點用量：名稱＋狀態、一行 CPU／記憶體；點卡片展開用量明細與趨勢圖（沒有另外的展開列）", async () => {
  await renderPage();

  const table = host.querySelector("[data-guide='monitoring-nodes'] table");
  expect(table.getAttribute("data-layout")).toBe("cards");
  const [onlineCard, offlineCard] = [...table.querySelectorAll("tbody tr")];

  const [name, status] = cardCells(onlineCard);
  expect(cardCells(onlineCard)).toHaveLength(2);
  expect(name.textContent).toBe("pve1主叢集CPU45.2% · MonitoringPage.memoryLabel60.0%");
  /* 展開箭頭、VM／LXC 數、運行時間不擠在卡片上 */
  expect(name.textContent).not.toContain("chevron_right");
  expect(status.textContent).toBe("MonitoringPage.online");
  /* 離線節點沒有用量可看，狀態徽章用翻譯的離線文字，不是 PVE 的原始狀態 */
  expect(cardCells(offlineCard)[0].textContent).toBe("pve2");
  expect(cardCells(offlineCard)[1].textContent).toBe("MonitoringPage.offline");

  const { labels, values } = await expand(onlineCard);
  expect(labels).toEqual([
    "CPU",
    "MonitoringPage.memoryLabel",
    "MonitoringPage.diskLabel",
    "VM / LXC",
    "MonitoringPage.colUptime",
    "MonitoringPage.cardTrends",
  ]);
  expect(values[0]).toContain("45.2%");
  expect(values[3]).toBe("12");
  /* 趨勢圖在展開區最後（點開才抓），卡片模式沒有表格那種展開列 */
  expect(table.querySelectorAll("tbody tr")).toHaveLength(2);
});

test("手機 Top 5：同號 VMID 在不同節點的兩列，展開其中一列不會連帶展開另一列", async () => {
  mocks.overview = {
    ...OVERVIEW,
    top_cpu: [
      { vmid: 100, name: "web-a", node: "pve1", type: "qemu", cpu: 0.6, mem: 2 * GB },
      { vmid: 100, name: "web-b", node: "pve2", type: "qemu", cpu: 0.5, mem: 2 * GB },
    ],
  };
  await renderPage();

  const cpuTable = host.querySelectorAll("[data-guide='monitoring-top'] table")[0];
  const rows = [...cpuTable.querySelectorAll("tbody tr")];
  expect(rows).toHaveLength(2);

  const expanded = await expand(rows[0]);
  expect(expanded.values).toContain("pve1");
  /* 另一列的展開區仍是收合的空狀態，沒有明細內容 */
  expect(rows[1].querySelectorAll("[data-card-part='details'] dt")).toHaveLength(0);
});
