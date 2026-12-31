// @vitest-environment happy-dom
/*
 * 回歸重現：挖礦事件第一次就抓不到時（面板顯示錯誤狀態），背景重試（30 秒輪詢／切回視窗）進行中
 * 面板閃回載入中。
 * 舊版失敗時把清單當成空陣列顯示空狀態；新版 incidents = isError ? EMPTY : null，重抓期間
 * isError 變回 false → null → LoadingState。正確行為是錯誤狀態在重試期間保持，
 * 不能把讀取失敗說成沒有事件，也不能閃回載入中。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { miningIncidentKeys } from "../../../queries/miningIncidents";

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  listExemptions: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../services/miningIncidents", () => ({
  MiningIncidentsService: {
    list: mocks.list,
    listExemptions: mocks.listExemptions,
    ban: vi.fn(),
    dismiss: vi.fn(),
    setExemption: vi.fn(),
  },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { default: MiningIncidentsPanel } = await import("./MiningIncidentsPanel");

let host;
let root;
let client;

beforeEach(() => {
  vi.resetAllMocks();
  mocks.listExemptions.mockResolvedValue([]);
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
  mocks.list
    .mockRejectedValue(new Error("503"))
    .mockRejectedValueOnce(new Error("503"))
    .mockRejectedValueOnce(new Error("503"))
    .mockRejectedValueOnce(new Error("503"))
    .mockRejectedValueOnce(new Error("503"))
    .mockImplementationOnce(() => new Promise((_, reject) => { rejectRetry = reject; }));

  await act(async () => root.render(withQueryClient(
    <MemoryRouter><MiningIncidentsPanel /></MemoryRouter>,
    client,
  )));
  await flush();
  expect(host.textContent).toContain("Error.retry");
  expect(host.textContent).not.toContain("MiningIncidentsPanel.emptyNone");

  /* 四個狀態查詢各自重抓；只有其中一個掛起等待 reject，其餘先失敗 */
  let retrying;
  act(() => { retrying = client.refetchQueries({ queryKey: miningIncidentKeys.all }); });
  await flush();

  expect(mocks.list.mock.calls.length).toBeGreaterThan(4);
  expect(host.querySelector('[data-testid="loading"]')).toBeNull();
  expect(host.textContent).toContain("Error.retry");

  await act(async () => { rejectRetry(new Error("503")); await retrying; });
  await flush();
  expect(host.textContent).toContain("Error.retry");
});
