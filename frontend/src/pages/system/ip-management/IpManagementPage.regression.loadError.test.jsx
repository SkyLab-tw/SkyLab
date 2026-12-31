// @vitest-environment happy-dom
/*
 * 讀取失敗不能顯示成「尚未設定子網」或「沒有配發資料」：後端暫時連不上跟真的沒有設定長得一樣，
 * 管理員會以為設定不見了而重建、蓋掉原設定；子網還沒讀到時頁首不該開出空白的新建表單。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  listAllocations: vi.fn(),
  getSubnet: vi.fn(),
  getStatus: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/ipManagement", () => ({
  IpManagementService: {
    listAllocations: mocks.listAllocations,
    getSubnet: mocks.getSubnet,
    getStatus: mocks.getStatus,
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "me", role: "admin", is_superuser: true } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({
  default: ({ children }) => <div>{children}</div>,
}));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));
vi.mock("../../../components/ErrorState/ErrorState", () => ({
  default: ({ onRetry }) => <button type="button" data-testid="error" onClick={onRetry}>retry</button>,
}));

const { default: IpManagementPage } = await import("./IpManagementPage");

let root;
let host;
let client;

async function flush() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  client = createTestQueryClient();
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  client.clear();
});

test("三支查詢首載都失敗時顯示錯誤與重試，不顯示成尚未設定；按重試成功後才顯示建立入口", async () => {
  mocks.listAllocations
    .mockRejectedValueOnce(new Error("alloc failed"))
    .mockResolvedValue({ allocations: [] });
  mocks.getSubnet
    .mockRejectedValueOnce(new Error("subnet failed"))
    .mockResolvedValue(null);
  mocks.getStatus
    .mockRejectedValueOnce(new Error("status failed"))
    .mockResolvedValue({ configured: false });

  await act(async () => { root.render(withQueryClient(<IpManagementPage />, client)); });
  await flush();

  expect(host.querySelector('[data-testid="error"]')).not.toBeNull();
  expect(host.querySelector('[data-guide="ip-create-subnet"]')).toBeNull();
  expect(host.textContent).not.toContain("IpManagementPage.emptyUnconfigured");

  await act(async () => { host.querySelector('[data-testid="error"]').click(); });
  await flush();

  expect(host.querySelector('[data-testid="error"]')).toBeNull();
  expect(host.querySelector('[data-guide="ip-create-subnet"]')).not.toBeNull();
  expect(mocks.listAllocations).toHaveBeenCalledTimes(2);
});

test("只有配發清單失敗時顯示錯誤，不顯示成沒有配發資料", async () => {
  mocks.listAllocations.mockRejectedValue(new Error("alloc failed"));
  mocks.getSubnet.mockResolvedValue(null);
  mocks.getStatus.mockResolvedValue({ configured: false });

  await act(async () => { root.render(withQueryClient(<IpManagementPage />, client)); });
  await flush();

  expect(host.querySelector('[data-testid="error"]')).not.toBeNull();
  expect(host.textContent).not.toContain("IpManagementPage.emptyNoData");
});

test("子網還在路上時頁首不顯示編輯按鈕，拿到設定後才顯示", async () => {
  let resolveSubnet;
  mocks.getSubnet.mockImplementationOnce(
    () => new Promise((resolve) => { resolveSubnet = resolve; }),
  );
  mocks.getStatus.mockResolvedValue({ configured: true });
  mocks.listAllocations.mockResolvedValue({ allocations: [] });

  await act(async () => { root.render(withQueryClient(<IpManagementPage />, client)); });
  await flush();

  expect(host.querySelector('[data-guide="ip-edit-subnet"]')).toBeNull();

  await act(async () => { resolveSubnet({ cidr: "10.10.0.0/24", bridge_name: "vmbr1" }); });
  await flush();

  expect(host.querySelector('[data-guide="ip-edit-subnet"]')).not.toBeNull();
});

test("子網讀取失敗時頁首不顯示編輯按鈕", async () => {
  mocks.getSubnet.mockRejectedValue(new Error("subnet failed"));
  mocks.getStatus.mockResolvedValue({ configured: true });
  mocks.listAllocations.mockResolvedValue({ allocations: [] });

  await act(async () => { root.render(withQueryClient(<IpManagementPage />, client)); });
  await flush();

  expect(host.querySelector('[data-guide="ip-edit-subnet"]')).toBeNull();
});
