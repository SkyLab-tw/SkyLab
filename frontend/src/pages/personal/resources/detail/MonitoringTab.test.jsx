// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { service, chartCalls } = vi.hoisted(() => ({
  service: { getCurrentStats: vi.fn(), getStats: vi.fn() },
  chartCalls: [],
}));

vi.mock("../../../../services/resources", () => ({ ResourcesService: service }));
vi.mock("../../../../components/RrdChart/RrdChart", () => ({
  default: (props) => {
    chartCalls.push(props);
    return <div data-chart={props.series[0].key}>{props.unit}</div>;
  },
}));

import "../../../../i18n";
import MonitoringTab from "./MonitoringTab";
import styles from "./ResourceDetailPage.module.scss";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";

const GB = 1024 ** 3;
let host, toolbar, root, client;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderTab() {
  await act(async () => {
    root.render(withQueryClient(<MonitoringTab vmid={150} toolbar={toolbar} />, client));
  });
  await flush();
  await flush();
}

const buttonsByText = (scope, text) =>
  [...scope.querySelectorAll("button")].filter((b) => b.textContent.trim() === text);
const timeframeButton = (text) => buttonsByText(toolbar, text)[0];
const chartTabButton = (text) => buttonsByText(host, text)[0];
const retryButton = () => [...host.querySelectorAll("button")].find((b) => b.textContent.includes("重試"));
const lastChart = () => chartCalls[chartCalls.length - 1];
/* 不同 ICU 在日期與時間之間可能放窄不換行空白，比對前統一成一般空白 */
const plain = (value) => value?.replace(/\s/g, " ");
const usageBars = () => host.querySelectorAll(`.${styles.usageBar}`);

async function click(button) {
  await act(async () => button.click());
  await flush();
  await flush();
}

const at = (year, month, day, hour, minute = 0) =>
  Math.floor(new Date(year, month - 1, day, hour, minute).getTime() / 1000);

const current = (over = {}) => ({
  cpu: 0.5, maxcpu: 2, mem: 2 * GB, maxmem: 4 * GB,
  disk: 0, maxdisk: 40 * GB, netin: 1024, netout: 2048, ...over,
});

const point = (time, over = {}) => ({
  time, cpu: 0.1, mem: GB, maxmem: 4 * GB, netin: 1024, netout: 2048, ...over,
});

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  chartCalls.length = 0;
  client = createTestQueryClient();
  service.getCurrentStats.mockResolvedValue(current());
  service.getStats.mockResolvedValue({ data: [point(at(2026, 12, 24, 8))] });
  host = document.createElement("div");
  toolbar = document.createElement("div");
  document.body.append(host, toolbar);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  toolbar.remove();
});

describe("磁碟用量", () => {
  it("disk 為 0 時不畫成 0%，只顯示配置容量", async () => {
    await renderTab();
    expect(host.textContent).toContain("—");
    expect(host.textContent).toContain("已配置：40.00 GB");
    expect(host.textContent).not.toContain("0 B / 40.00 GB");
    expect(usageBars()).toHaveLength(2); // CPU 與記憶體；磁碟沒有用量條
  });

  it("有磁碟用量時照常顯示百分比與已用／總量", async () => {
    service.getCurrentStats.mockResolvedValue(current({ disk: 20 * GB }));
    await renderTab();
    expect(host.textContent).toContain("50.00%");
    expect(host.textContent).toContain("20.00 GB / 40.00 GB");
    expect(usageBars()).toHaveLength(3);
  });
});

describe("趨勢圖的時間標籤", () => {
  it("依時間範圍帶日期：小時只顯示時分，一週與一年帶日期", async () => {
    service.getStats.mockImplementation((_, timeframe) => Promise.resolve({
      data: [point(at(2026, 12, 24, 8))],
    }));
    await renderTab();
    expect(lastChart().data[0].time).toBe("08:00");

    await click(timeframeButton("最近 1 週"));
    expect(plain(lastChart().data[0].time)).toBe("12/24 08:00");

    await click(timeframeButton("最近 1 年"));
    expect(lastChart().data[0].time).toBe("2026/12/24");
  });
});

describe("網路趨勢圖的單位", () => {
  it("小流量標成 KB/s", async () => {
    service.getStats.mockResolvedValue({
      data: [point(at(2026, 12, 24, 8), { netin: 100 * 1024, netout: 50 * 1024 })],
    });
    await renderTab();
    await click(chartTabButton("網路"));
    expect(lastChart().unit).toBe("KB/s");
    expect(lastChart().yAxisWidth).toBe(64);
    expect(lastChart().data[0].netin).toBe(100);
    expect(lastChart().data[0].netout).toBe(50);
  });

  it("大流量標成 MB/s", async () => {
    service.getStats.mockResolvedValue({
      data: [point(at(2026, 12, 24, 8), { netin: 2 * 1024 * 1024, netout: 1024 * 1024 })],
    });
    await renderTab();
    await click(chartTabButton("網路"));
    expect(lastChart().unit).toBe("MB/s");
    expect(lastChart().yAxisWidth).toBe(64);
    expect(lastChart().data[0].netin).toBe(2);
    expect(lastChart().data[0].netout).toBe(1);
  });
});

describe("趨勢讀取失敗", () => {
  it("首次載入就失敗時在圖表區顯示錯誤與重試", async () => {
    service.getStats.mockRejectedValueOnce(new Error("pve down"));
    await renderTab();
    expect(host.textContent).toContain("發生錯誤");
    expect(retryButton()).toBeTruthy();
    expect(chartCalls).toHaveLength(0);

    service.getStats.mockResolvedValueOnce({ data: [point(at(2026, 12, 24, 8))] });
    await click(retryButton());
    expect(retryButton()).toBeFalsy();
    expect(lastChart().data).toHaveLength(1);
  });

  it("切到新範圍失敗時顯示錯誤，不拿上一個範圍的曲線頂著", async () => {
    let weekAttempts = 0;
    service.getStats.mockImplementation((_, timeframe) => {
      if (timeframe === "week") {
        weekAttempts += 1;
        return weekAttempts === 1
          ? Promise.reject(new Error("502"))
          : Promise.resolve({ data: [point(at(2026, 12, 24, 8))] });
      }
      return Promise.resolve({ data: [point(at(2026, 12, 24, 8))] });
    });
    await renderTab();
    expect(lastChart().data[0].time).toBe("08:00");

    await click(timeframeButton("最近 1 週"));
    expect(host.textContent).toContain("發生錯誤");
    expect(retryButton()).toBeTruthy();

    await click(retryButton());
    expect(retryButton()).toBeFalsy();
    expect(plain(lastChart().data[0].time)).toBe("12/24 08:00");
  });
});
