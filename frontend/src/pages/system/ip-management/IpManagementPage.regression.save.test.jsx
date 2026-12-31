// @vitest-environment happy-dom
/*
 * 存檔流程：封鎖網段同步失敗的提示要以去重後的台數計數（同一台每個網段各一筆錯誤，
 * 機器清單拿不到時是一筆 vmid 為 null 的錯誤）；存檔回應要先寫進快取，
 * 重抓還沒回來時再開編輯也不能拿到舊值。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";
import { ipManagementKeys } from "../../../queries/ipManagement";

const mocks = vi.hoisted(() => ({
  listAllocations: vi.fn(),
  getSubnet: vi.fn(),
  getStatus: vi.fn(),
  upsertSubnet: vi.fn(),
  t: (key, params) => (params ? `${key} ${JSON.stringify(params)}` : key),
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../services/ipManagement", () => ({
  IpManagementService: {
    listAllocations: mocks.listAllocations,
    getSubnet: mocks.getSubnet,
    getStatus: mocks.getStatus,
    upsertSubnet: mocks.upsertSubnet,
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
vi.mock("../../../components/Modal/Modal", () => ({
  default: ({ title, children, actions, onSubmit }) => (
    <form role="dialog" onSubmit={onSubmit}>
      <h2>{title}</h2>
      {children}
      <div>{actions}</div>
    </form>
  ),
}));

const { default: IpManagementPage } = await import("./IpManagementPage");

const SAVED = {
  cidr: "10.10.0.0/24",
  gateway: "10.10.0.1",
  bridge_name: "vmbr1",
  vlan_tag: null,
  gateway_vm_ip: "10.10.0.2",
  platform_ip: "10.10.0.3",
  dns_servers: null,
  extra_blocked_subnets: ["10.0.0.0/8"],
  forward_port_start: 30000,
  forward_port_end: 39999,
  forward_public_host: null,
};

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

/* 尚未設定子網時開建立表單 */
async function renderAndOpenCreate() {
  mocks.listAllocations.mockResolvedValue({ allocations: [] });
  mocks.getStatus.mockResolvedValue({ configured: false });
  mocks.getSubnet.mockResolvedValue(null);
  await act(async () => { root.render(withQueryClient(<IpManagementPage />, client)); });
  await flush();
  await act(async () => { host.querySelector('[data-guide="ip-create-subnet"]').click(); });
  await flush();
}

function submitForm() {
  act(() => {
    host.querySelector("form").dispatchEvent(
      new Event("submit", { bubbles: true, cancelable: true }),
    );
  });
}

test("封鎖網段同步失敗的提示以去重後的台數計數，VMID 不重複", async () => {
  await renderAndOpenCreate();
  mocks.upsertSubnet.mockResolvedValue({
    ...SAVED,
    block_sync: {
      errors: [
        { vmid: 101, error: "rule list failed" },
        { vmid: 101, error: "platform-ssh failed" },
        { vmid: 102, error: "rule list failed" },
      ],
    },
  });
  submitForm();
  await flush();

  expect(mocks.toast.success).not.toHaveBeenCalled();
  expect(mocks.toast.error).toHaveBeenCalledTimes(1);
  const message = mocks.toast.error.mock.calls[0][0];
  expect(message).toContain("IpManagementPage.toastBlockSyncPartial");
  expect(message).toContain('"count":2');
  expect(message).toContain('"vmids":"101, 102"');
});

test("機器清單拿不到時改用整批未執行的文案，並附上錯誤內容", async () => {
  await renderAndOpenCreate();
  mocks.upsertSubnet.mockResolvedValue({
    ...SAVED,
    block_sync: { errors: [{ vmid: null, error: "PVE unreachable" }] },
  });
  submitForm();
  await flush();

  expect(mocks.toast.error).toHaveBeenCalledTimes(1);
  const message = mocks.toast.error.mock.calls[0][0];
  expect(message).toContain("IpManagementPage.toastBlockSyncFailed");
  expect(message).toContain("PVE unreachable");
  expect(message).not.toContain("toastBlockSyncPartial");
});

test("存檔後把回應寫進快取：重抓還沒回來時再開編輯拿到剛存的值", async () => {
  mocks.listAllocations.mockResolvedValue({ allocations: [] });
  mocks.getStatus.mockResolvedValue({ configured: false });
  /* 第一次 GET /subnet 回 null（尚未設定）；之後的重抓卡住，模擬重抓還沒回來 */
  mocks.getSubnet
    .mockResolvedValueOnce(null)
    .mockImplementation(() => new Promise(() => {}));
  await act(async () => { root.render(withQueryClient(<IpManagementPage />, client)); });
  await flush();
  await act(async () => { host.querySelector('[data-guide="ip-create-subnet"]').click(); });
  await flush();

  mocks.upsertSubnet.mockResolvedValue({ ...SAVED, block_sync: { errors: [] } });
  submitForm();
  await flush();

  /* 快取先被寫成存檔回應（去掉 block_sync），不等重抓 */
  expect(client.getQueryData(ipManagementKeys.subnet)).toEqual(SAVED);

  /* 關窗動畫（useDialogPresence 150ms）結束後再開編輯 */
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 200)); });
  await act(async () => { host.querySelector('[data-guide="ip-edit-subnet"]').click(); });
  await flush();

  expect(host.querySelector("textarea").value).toBe("10.0.0.0/8");
  expect(
    host.querySelector('input[placeholder="SubnetConfigForm.cidrPlaceholder"]').value,
  ).toBe("10.10.0.0/24");
});

test("Gateway UFW 同步失敗時顯示警告並帶上新範圍，不顯示儲存成功", async () => {
  await renderAndOpenCreate();
  /* 存檔後的重抓卡住，模擬重抓還沒回來時快取仍是存檔回應 */
  mocks.getSubnet.mockImplementation(() => new Promise(() => {}));
  mocks.upsertSubnet.mockResolvedValue({
    ...SAVED,
    forward_port_start: 40000,
    forward_port_end: 49999,
    block_sync: { errors: [] },
    forward_ufw_sync: "failed",
  });
  submitForm();
  await flush();

  expect(mocks.toast.success).not.toHaveBeenCalled();
  expect(mocks.toast.error).not.toHaveBeenCalled();
  expect(mocks.toast.warning).toHaveBeenCalledTimes(1);
  const message = mocks.toast.warning.mock.calls[0][0];
  expect(message).toContain("IpManagementPage.toastForwardUfwSyncFailed");
  expect(message).toContain('"start":40000');
  expect(message).toContain('"end":49999');
  /* forward_ufw_sync 是這次同步的結果，不寫進子網快取 */
  expect(client.getQueryData(ipManagementKeys.subnet)).toEqual({
    ...SAVED,
    forward_port_start: 40000,
    forward_port_end: 49999,
  });
});

test("Gateway 尚未設定（not_configured）不算錯誤，照常顯示儲存成功", async () => {
  await renderAndOpenCreate();
  mocks.upsertSubnet.mockResolvedValue({
    ...SAVED,
    block_sync: { errors: [] },
    forward_ufw_sync: "not_configured",
  });
  submitForm();
  await flush();

  expect(mocks.toast.warning).not.toHaveBeenCalled();
  expect(mocks.toast.error).not.toHaveBeenCalled();
  expect(mocks.toast.success).toHaveBeenCalledWith("IpManagementPage.toastSubnetSaved");
});

test("存檔逾時時提示可能已儲存並重抓子網與清單", async () => {
  await renderAndOpenCreate();
  expect(mocks.getSubnet).toHaveBeenCalledTimes(1);
  expect(mocks.listAllocations).toHaveBeenCalledTimes(1);
  mocks.upsertSubnet.mockRejectedValue({ status: 408, timeout: true, message: "api.requestTimeout" });

  submitForm();
  await flush();

  expect(mocks.toast.error).toHaveBeenCalledTimes(1);
  expect(mocks.toast.error).toHaveBeenCalledWith("IpManagementPage.toastSaveTimeout");
  expect(mocks.toast.success).not.toHaveBeenCalled();
  expect(mocks.getSubnet).toHaveBeenCalledTimes(2);
  expect(mocks.listAllocations).toHaveBeenCalledTimes(2);
  expect(mocks.getStatus).toHaveBeenCalledTimes(2);
});

test("Gateway UFW 同步成功（synced）顯示儲存成功，不顯示警告", async () => {
  await renderAndOpenCreate();
  mocks.upsertSubnet.mockResolvedValue({
    ...SAVED,
    block_sync: { errors: [] },
    forward_ufw_sync: "synced",
  });
  submitForm();
  await flush();

  expect(mocks.toast.warning).not.toHaveBeenCalled();
  expect(mocks.toast.success).toHaveBeenCalledWith("IpManagementPage.toastSubnetSaved");
});
