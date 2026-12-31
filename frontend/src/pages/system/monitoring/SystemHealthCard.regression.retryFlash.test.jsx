// @vitest-environment happy-dom
/*
 * 回歸重現：平台健康第一次就抓不到時，背景重試（30 秒輪詢／切回視窗）進行中卡片會從
 * 「讀取失敗」閃回「載入中」。
 * 舊版（ce7675b9^ SystemHealthCard.jsx:72-91）error 只在成功時才清掉，背景重抓期間錯誤畫面維持。
 * 新版 error = healthQuery.isError：沒有資料時 TanStack Query v5 每次重抓都把 status 改回 pending。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { monitoringKeys } from "../../../queries/monitoring";

const mocks = vi.hoisted(() => ({
  getSystemHealth: vi.fn(),
  t: (key) => key,
}));

vi.mock("../../../services/monitoring", () => ({
  MonitoringService: { getSystemHealth: mocks.getSystemHealth },
}));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { default: SystemHealthCard } = await import("./SystemHealthCard");

let host;
let root;
let client;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  client.clear();
});

/* TanStack Query 以 macrotask 批次通知：多等幾個 timer tick，確保重試中的 pending 狀態已經 render */
async function flush() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}

test("a background retry after the first load failed keeps the error message instead of flashing back to loading", async () => {
  let rejectRetry;
  mocks.getSystemHealth
    .mockRejectedValueOnce(new Error("503"))
    .mockImplementationOnce(() => new Promise((_, reject) => { rejectRetry = reject; }));

  await act(async () => root.render(withQueryClient(<SystemHealthCard />, client)));
  await flush();
  expect(host.textContent).toContain("SystemHealth.errorFetch");

  /* 一次背景輪詢（原本 useAutoRefresh 的 tick） */
  let retrying;
  act(() => { retrying = client.refetchQueries({ queryKey: monitoringKeys.systemHealth }); });
  await flush();

  expect(mocks.getSystemHealth).toHaveBeenCalledTimes(2);
  expect(host.querySelector('[data-testid="loading"]')).toBeNull();
  expect(host.textContent).toContain("SystemHealth.errorFetch");

  await act(async () => { rejectRetry(new Error("503")); await retrying; });
  await flush();
});

test("a failed background refresh with previous data marks it stale instead of keeping the old green status", async () => {
  /* 快照取三天前：正常時「多久以前」以快照時間為基準是 1 分鐘前，過時後改用實際現在就變成天前 */
  const generatedAt = new Date(Date.now() - 3 * 86_400_000).toISOString();
  const generatedEpoch = new Date(generatedAt).getTime() / 1000;
  const health = {
    status: "ok",
    generated_at: generatedAt,
    heartbeat_source: "redis",
    components: [{ name: "database", label: "資料庫", status: "ok", latency_ms: 12, detail: null }],
    loops: [],
    tasks: [{
      loop: "scheduler", task: "cleanup", status: "ok",
      last_run_at: generatedEpoch - 60, last_success_at: generatedEpoch - 60,
      consecutive_failures: 0, last_duration_ms: 50, last_error: null,
    }],
  };
  mocks.getSystemHealth
    .mockResolvedValueOnce(health)
    .mockRejectedValueOnce(new Error("500"));

  window.localStorage.setItem("skylab.monitoringHealthOpen", "1");
  await act(async () => root.render(withQueryClient(<SystemHealthCard />, client)));
  await flush();

  expect(host.textContent).toContain("SystemHealth.status.ok");
  expect(host.textContent).toContain("SystemHealth.agoMinutes");
  expect(host.textContent).not.toContain("SystemHealth.staleUpdate");
  expect(host.textContent).not.toContain("SystemHealth.staleNotice");

  await act(async () => { await client.refetchQueries({ queryKey: monitoringKeys.systemHealth }); });
  await flush();

  /* 舊資料還在，但整體徽章不再是舊快照的「正常」，標題列與下方提示標出過時 */
  expect(host.textContent).toContain("SystemHealth.component.database");
  expect(host.textContent).not.toContain("SystemHealth.errorFetch");
  expect(host.textContent).toContain("SystemHealth.status.unknown");
  expect(host.textContent).toContain("SystemHealth.staleUpdate");
  expect(host.textContent).toContain("SystemHealth.staleNotice");
  /* 「多久以前」不再凍結在快照時間 */
  expect(host.textContent).toContain("SystemHealth.agoDays");
});
