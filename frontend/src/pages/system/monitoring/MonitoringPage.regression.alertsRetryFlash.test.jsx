// @vitest-environment happy-dom
/*
 * 回歸重現：監控頁「警告」面板（AlertsCard）第一次就抓不到時顯示錯誤狀態，背景重試（30 秒輪詢／切回視窗）
 * 進行中閃回載入中。
 * 舊版（ce7675b9^ MonitoringPage.jsx:150-160）失敗時 setAlerts((prev) => prev ?? [])，背景重抓不動畫面；
 * 新版 alerts = isError ? EMPTY : null，重抓期間 isError 變回 false → null → LoadingState。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  listAlerts: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/monitoring", () => ({
  MonitoringService: { listAlerts: mocks.listAlerts, ackAlert: vi.fn() },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../hooks/usePveOverview", () => ({ default: () => ({}) }));
vi.mock("../../../components/RrdChart/RrdChart", () => ({ default: () => null }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("./MiningIncidentsPanel", () => ({ default: () => null }));
vi.mock("./SystemHealthCard", () => ({ default: () => null }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { AlertsCard } = await import("./MonitoringPage");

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

test("a background retry after the first load failed keeps the error state instead of flashing back to loading", async () => {
  let rejectRetry;
  mocks.listAlerts
    .mockRejectedValueOnce(new Error("503"))
    .mockImplementationOnce(() => new Promise((_, reject) => { rejectRetry = reject; }));

  await act(async () => root.render(withQueryClient(<AlertsCard />, client)));
  await flush();
  expect(host.textContent).toContain("Error.title");
  expect(host.textContent).not.toContain("MonitoringPage.emptyNoAlerts");

  let retrying;
  act(() => { retrying = client.refetchQueries({ queryKey: ["monitoring", "alerts"] }); });
  await flush();

  expect(mocks.listAlerts).toHaveBeenCalledTimes(2);
  expect(host.querySelector('[data-testid="loading"]')).toBeNull();
  expect(host.textContent).toContain("Error.title");

  await act(async () => { rejectRetry(new Error("503")); await retrying; });
  await flush();
  expect(host.textContent).toContain("Error.title");
});
