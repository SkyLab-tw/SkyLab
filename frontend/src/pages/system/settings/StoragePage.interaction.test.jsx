// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { createTestQueryClient, withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  getStorages: vi.fn(),
  updateStorage: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/proxmoxConfig", () => ({
  ProxmoxConfigService: { getStorages: mocks.getStorages, updateStorage: mocks.updateStorage },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { default: StoragePage } = await import("./StoragePage");

const STORAGE = {
  id: 1,
  storage: "local-lvm",
  node_name: "pve1",
  node_names: ["pve1"],
  connection_name: "cluster",
  storage_type: "dir",
  used_gb: 1,
  total_gb: 10,
  can_vm: true,
  can_lxc: true,
  can_iso: false,
  can_backup: false,
  is_shared: false,
  enabled: true,
  speed_tier: "ssd",
  user_priority: 5,
};

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.getStorages.mockResolvedValue([STORAGE]);
  mocks.updateStorage.mockImplementation(async (id, payload) => ({ ...STORAGE, ...payload }));
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
  });
}

async function renderPage(client) {
  await act(async () => root.render(withQueryClient(<StoragePage />, client)));
  await flush();
  await flush();
}

function priorityInputs() {
  return [...host.querySelectorAll('input[type="number"]')];
}

function checkboxes() {
  return [...host.querySelectorAll('input[type="checkbox"]')];
}

async function setPriority(index, value) {
  const input = priorityInputs()[index];
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, String(value));
    input.dispatchEvent(new FocusEvent("focusout", { bubbles: true }));
  });
  await flush();
}

test("首載失敗顯示錯誤狀態與重試，不誤報成沒有 Storage 設定", async () => {
  mocks.getStorages
    .mockRejectedValueOnce(new Error("boom"))
    .mockResolvedValue([STORAGE]);
  await renderPage();

  expect(host.textContent).toContain("Error.title");
  expect(host.textContent).not.toContain("SettingsPage.emptyNoStorageConfig");

  const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("Error.retry"));
  expect(retry).toBeTruthy();
  await act(async () => retry.click());
  await flush();
  await flush();

  expect(mocks.getStorages).toHaveBeenCalledTimes(2);
  expect(host.textContent).toContain("local-lvm");
  expect(host.textContent).not.toContain("Error.title");
});

test("優先度存檔中點啟用不會被吃掉，後一筆以最新值排隊送出", async () => {
  let resolveFirst;
  let first = true;
  mocks.updateStorage.mockImplementation((id, payload) => {
    if (first) {
      first = false;
      return new Promise((resolve) => { resolveFirst = resolve; });
    }
    return Promise.resolve({ ...STORAGE, ...payload });
  });
  await renderPage();

  await setPriority(0, 3);
  expect(mocks.updateStorage).toHaveBeenCalledTimes(1);
  /* 只送改到的欄位，後端部分更新不回送整份三欄 */
  expect(mocks.updateStorage.mock.calls[0][1]).toEqual({ user_priority: 3 });

  /* 第一筆還沒回來時勾選框仍可用；點了只排隊，不立刻送出第二筆 */
  expect(checkboxes()[0].disabled).toBe(false);
  await act(async () => checkboxes()[0].click());
  await flush();
  expect(mocks.updateStorage).toHaveBeenCalledTimes(1);

  resolveFirst({ ...STORAGE, user_priority: 3 });
  await flush();
  await flush();

  expect(mocks.updateStorage).toHaveBeenCalledTimes(2);
  /* 第二筆只送勾選的 enabled：優先度已由第一筆存成 3，不回送舊值 */
  expect(mocks.updateStorage.mock.calls[1][1]).toEqual({ enabled: false });
});

test("一列存檔中不影響另一列存檔", async () => {
  const other = { ...STORAGE, id: 2, storage: "local", user_priority: 4, speed_tier: "hdd" };
  mocks.getStorages.mockResolvedValue([STORAGE, other]);
  let resolveFirst;
  let first = true;
  mocks.updateStorage.mockImplementation((id, payload) => {
    if (first) {
      first = false;
      return new Promise((resolve) => { resolveFirst = resolve; });
    }
    return Promise.resolve({ ...(id === 2 ? other : STORAGE), ...payload });
  });
  await renderPage();

  await setPriority(0, 3);
  expect(mocks.updateStorage).toHaveBeenCalledTimes(1);

  await setPriority(1, 2);
  expect(mocks.updateStorage).toHaveBeenCalledTimes(2);
  expect(mocks.updateStorage.mock.calls[1]).toEqual([2, expect.objectContaining({ user_priority: 2 })]);
  expect(checkboxes()[1].disabled).toBe(false);

  resolveFirst({ ...STORAGE, user_priority: 3 });
  await flush();
});

test("排隊中的存檔要等前一筆的快取寫入完成才送出", async () => {
  const client = createTestQueryClient();
  let releaseCancel;
  const cancelSpy = vi.spyOn(client, "cancelQueries").mockImplementationOnce(
    () => new Promise((resolve) => { releaseCancel = resolve; }),
  );
  try {
    await renderPage(client);

    /* 第一筆存檔的回應已到，但寫入快取前的取消還沒完成 */
    await setPriority(0, 3);
    expect(mocks.updateStorage).toHaveBeenCalledTimes(1);

    /* 排隊的勾選不能搶在快取寫入前送出第二筆 */
    await act(async () => checkboxes()[0].click());
    await flush();
    expect(mocks.updateStorage).toHaveBeenCalledTimes(1);

    await act(async () => { releaseCancel(); });
    await flush();
    await flush();
    expect(mocks.updateStorage).toHaveBeenCalledTimes(2);
    expect(mocks.updateStorage.mock.calls[1][1]).toEqual({ enabled: false });
  } finally {
    cancelSpy.mockRestore();
  }
});
