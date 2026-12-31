// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  listConnections: vi.fn(),
  getNodes: vi.fn(),
  updateNode: vi.fn(),
  syncConnection: vi.fn(),
  resetNodeHostKey: vi.fn(),
  confirm: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn() },
}));

vi.mock("../../../services/proxmoxConfig", () => ({
  ProxmoxConfigService: {
    listConnections: mocks.listConnections,
    getNodes: mocks.getNodes,
    updateNode: mocks.updateNode,
    createConnection: vi.fn(),
    updateConnection: vi.fn(),
    deleteConnection: vi.fn(),
    testConnectionById: vi.fn(),
    syncConnection: mocks.syncConnection,
    resetNodeHostKey: mocks.resetNodeHostKey,
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({
  useConfirm: () => mocks.confirm,
}));

const { default: PveConnectionsPage } = await import("./PveConnectionsPage");
const { withQueryClient } = await import("../../../queries/testing");

let currentNodes;
let host;
let root;

async function flush() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}

async function renderPage() {
  await act(async () => {
    root.render(withQueryClient(<PveConnectionsPage />));
  });
  await flush();
}

async function typeInto(input, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function submitForm() {
  await act(async () => {
    document.body.querySelector('button[type="submit"]').click();
  });
  await flush();
}

function deferred() {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

function inputByValue(value) {
  return [...document.body.querySelectorAll("input")].find((input) => String(input.value) === String(value));
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  currentNodes = [
    {
      id: 1,
      name: "pve1",
      host: "pve1.example",
      port: 8006,
      is_primary: true,
      is_online: true,
      priority: 5,
      enabled: true,
    },
  ];
  mocks.listConnections.mockResolvedValue([]);
  mocks.getNodes.mockImplementation(() => Promise.resolve(currentNodes.map((node) => ({ ...node }))));
  mocks.updateNode.mockImplementation((id, payload) => {
    const existing = currentNodes.find((node) => node.id === id);
    return Promise.resolve({ ...existing, ...payload });
  });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

describe("節點編輯視窗的位址", () => {
  test("主機位址與連接埠唯讀，儲存時只送優先度", async () => {
    await renderPage();
    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.edit pve1"]').click();
    });
    await flush();

    expect(inputByValue("pve1.example").readOnly).toBe(true);
    expect(inputByValue(8006).readOnly).toBe(true);

    await typeInto(inputByValue(5), "3");
    /* 開窗之後另一位管理員已停用這台節點：只送 priority，後端部分更新
       不會用開窗當下的 enabled 快照把停用蓋掉 */
    currentNodes = [{ ...currentNodes[0], enabled: false }];

    await submitForm();

    expect(mocks.updateNode).toHaveBeenCalledWith(1, { priority: 3 });
  });
});

describe("節點開關與編輯的忙碌狀態", () => {
  test("開關請求進行中編輯鈕停用，開關只送啟用狀態", async () => {
    const pending = deferred();
    mocks.updateNode.mockReturnValue(pending.promise);
    await renderPage();
    /* 渲染之後優先度已由別人改成 2：只送 enabled，後端部分更新不會把
       畫面舊的 priority 送回去 */
    currentNodes = [{ ...currentNodes[0], priority: 2 }];

    await act(async () => {
      document.body.querySelector('button[role="switch"]').click();
    });
    await flush();

    expect(document.body.querySelector('button[aria-label="SettingsPage.edit pve1"]').disabled).toBe(true);
    expect(mocks.updateNode).toHaveBeenCalledWith(1, { enabled: false });

    await act(async () => pending.resolve({ ...currentNodes[0], enabled: false }));
    await flush();
    expect(document.body.querySelector('button[aria-label="SettingsPage.edit pve1"]').disabled).toBe(false);
  });
});

describe("節點 host key 重設", () => {
  test("確認後呼叫 resetNodeHostKey 並提示成功", async () => {
    mocks.confirm.mockResolvedValue(true);
    mocks.resetNodeHostKey.mockResolvedValue({ message: "ok" });
    await renderPage();

    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.resetNodeHostKey pve1"]').click();
    });
    await flush();

    expect(mocks.confirm).toHaveBeenCalledWith(
      expect.objectContaining({ title: "SettingsPage.resetNodeHostKeyTitle" }),
    );
    expect(mocks.resetNodeHostKey).toHaveBeenCalledWith(1);
    expect(mocks.toast.success).toHaveBeenCalledWith("SettingsPage.toastNodeHostKeyReset");
  });

  test("取消確認時不送出請求", async () => {
    mocks.confirm.mockResolvedValue(false);
    await renderPage();

    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.resetNodeHostKey pve1"]').click();
    });
    await flush();

    expect(mocks.resetNodeHostKey).not.toHaveBeenCalled();
  });
});

describe("連線同步的部分失敗", () => {
  test("有 warnings 時顯示警告 toast，不顯示同步完成", async () => {
    mocks.listConnections.mockResolvedValue([
      { id: 7, name: "lab", host: "pve.example", port: 8006, user: "root@pam", enabled: true, node_count: 2 },
    ]);
    mocks.syncConnection.mockResolvedValue({
      success: true,
      nodes: [{ id: 1, name: "pve1" }, { id: 2, name: "pve2" }],
      storage_count: 1,
      warnings: ["節點 pve2 的 Storage 讀取失敗：timeout"],
    });
    await renderPage();

    const syncButtons = [...document.body.querySelectorAll("button")].filter(
      (b) => b.textContent.includes("SettingsPage.sync"),
    );
    expect(syncButtons.length).toBeGreaterThan(0);
    await act(async () => syncButtons[0].click());
    await flush();

    expect(mocks.toast.warning).toHaveBeenCalledWith("SettingsPage.toastSyncPartial");
    expect(mocks.toast.success).not.toHaveBeenCalled();
  });
});
