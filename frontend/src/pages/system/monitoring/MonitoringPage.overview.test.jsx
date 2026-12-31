// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  state: { overview: null, loading: false, error: false },
  t: (key, params) => (params?.node ? `${key}:${params.node}` : key),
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
  default: () => mocks.state,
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
  data_status: "ok",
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

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.state = { overview: OVERVIEW, loading: false, error: false };
  window.localStorage.setItem("skylab.monitoringNodesOpen", "1");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  window.localStorage.removeItem("skylab.monitoringNodesOpen");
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

test("有舊資料時背景重抓失敗：用量卡、節點表與 Top 5 照舊顯示，並標示資料可能過時", async () => {
  mocks.state = { overview: OVERVIEW, loading: false, error: true };
  await renderPage();

  expect(host.textContent).toContain("MonitoringPage.cpuUsage");
  expect(host.textContent).toContain("MonitoringPage.topCpuTitle");
  expect(host.textContent).toContain("MonitoringPage.overviewStale");
  expect(host.textContent).not.toContain("MonitoringPage.errorFetchOverview");
  expect(host.querySelectorAll("[data-guide='monitoring-nodes'] tbody tr")).toHaveLength(2);
});

test("完全沒有資料且失敗：顯示錯誤卡，不顯示用量卡", async () => {
  mocks.state = { overview: null, loading: false, error: true };
  await renderPage();

  expect(host.textContent).toContain("MonitoringPage.errorFetchOverview");
  expect(host.textContent).not.toContain("MonitoringPage.cpuUsage");
});

test("data_status 為 partial 時標示用量可能不完整", async () => {
  mocks.state = { overview: { ...OVERVIEW, data_status: "partial" }, loading: false, error: false };
  await renderPage();

  expect(host.textContent).toContain("MonitoringPage.overviewPartial");
  expect(host.textContent).not.toContain("MonitoringPage.overviewStale");
});

test("data_status 為 stale 時標示資料可能過時", async () => {
  mocks.state = { overview: { ...OVERVIEW, data_status: "stale" }, loading: false, error: false };
  await renderPage();

  expect(host.textContent).toContain("MonitoringPage.overviewStale");
  expect(host.textContent).not.toContain("MonitoringPage.overviewPartial");
});

test("partial 優先於背景重抓失敗的提示", async () => {
  mocks.state = { overview: { ...OVERVIEW, data_status: "partial" }, loading: false, error: true };
  await renderPage();

  expect(host.textContent).toContain("MonitoringPage.overviewPartial");
  expect(host.textContent).not.toContain("MonitoringPage.overviewStale");
});

test("正常資料（data_status 為 ok、未出錯）：用量卡照常顯示，不印出註解文字，也不顯示過時或不完整提示", async () => {
  mocks.state = { overview: OVERVIEW, loading: false, error: false };
  await renderPage();

  expect(host.textContent).toContain("MonitoringPage.cpuUsage");
  expect(host.textContent).not.toContain("/*");
  expect(host.textContent).not.toContain("叢集用量卡片");
  expect(host.textContent).not.toContain("MonitoringPage.overviewStale");
  expect(host.textContent).not.toContain("MonitoringPage.overviewPartial");
});

test("表格模式：節點列的展開按鈕可聚焦、帶 aria-expanded，點一次只展開一次", async () => {
  await renderPage();

  const table = host.querySelector("[data-guide='monitoring-nodes'] table");
  expect(table.getAttribute("data-layout")).not.toBe("cards");
  const [onlineRow, offlineRow] = [...table.querySelectorAll("tbody tr")];

  const toggle = onlineRow.querySelector("button");
  expect(toggle).not.toBeNull();
  expect(toggle.getAttribute("aria-label")).toBe("MonitoringPage.expandNodeTrends:pve1");
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  /* 離線列沒有趨勢可看，沒有展開按鈕 */
  expect(offlineRow.querySelector("button")).toBeNull();

  await act(async () => toggle.click());
  await flush();
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  expect(table.querySelectorAll("tbody tr")).toHaveLength(3);
  expect(host.textContent).toContain("MonitoringPage.noTrendData");

  await act(async () => toggle.click());
  await flush();
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
  expect(table.querySelectorAll("tbody tr")).toHaveLength(2);
});
