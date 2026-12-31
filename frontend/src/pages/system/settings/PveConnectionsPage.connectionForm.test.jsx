// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  listConnections: vi.fn(),
  getNodes: vi.fn(),
  createConnection: vi.fn(),
  updateConnection: vi.fn(),
  deleteConnection: vi.fn(),
  testConnectionById: vi.fn(),
  syncConnection: vi.fn(),
  confirm: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/proxmoxConfig", () => ({
  ProxmoxConfigService: {
    listConnections: mocks.listConnections,
    getNodes: mocks.getNodes,
    createConnection: mocks.createConnection,
    updateConnection: mocks.updateConnection,
    deleteConnection: mocks.deleteConnection,
    testConnectionById: mocks.testConnectionById,
    syncConnection: mocks.syncConnection,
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

const CONN_A = {
  id: 1,
  name: "A",
  host: "pve-a.example",
  port: 8006,
  user: "root@pam",
  verify_ssl: true,
  api_timeout: 30,
  pool_name: "SkyLab",
  iso_storage: "local",
  backup_storage: null,
  task_check_interval: 2,
  gateway_ip: null,
  default_node: null,
  enabled: true,
  is_default: true,
  has_ca_cert: true,
  node_count: 1,
};
const CONN_B = {
  ...CONN_A,
  id: 2,
  name: "B",
  host: "pve-b.example",
  verify_ssl: false,
  is_default: false,
  has_ca_cert: false,
};
/* 舊版取消勾選後留下的資料：沒驗證，但還存著 CA 憑證 */
const CONN_C = {
  ...CONN_A,
  id: 3,
  name: "C",
  host: "pve-c.example",
  verify_ssl: false,
  is_default: false,
  has_ca_cert: true,
};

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

function buttonByText(text) {
  return [...document.body.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

function rowByName(name) {
  return [...document.body.querySelectorAll('[data-guide="pve-connection-row"]')]
    .find((row) => row.querySelector('[class*="rowName"]')?.textContent.startsWith(name));
}

function rowButton(name, text) {
  return [...rowByName(name).querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

function verifySslCheckbox() {
  const label = [...document.body.querySelectorAll("label")]
    .find((el) => el.textContent.includes("SettingsPage.verifySslCert"));
  return label.querySelector('input[type="checkbox"]');
}

async function setChecked(checkbox, checked) {
  if (checkbox.checked !== checked) {
    await act(async () => checkbox.click());
    await flush();
  }
}

async function typeInto(input, value) {
  await act(async () => {
    const proto = input.tagName === "TEXTAREA" ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(input, value);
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

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.listConnections.mockResolvedValue([{ ...CONN_A }, { ...CONN_B }]);
  mocks.getNodes.mockResolvedValue([]);
  mocks.createConnection.mockResolvedValue({ ...CONN_B });
  mocks.updateConnection.mockResolvedValue({ ...CONN_A });
  mocks.testConnectionById.mockResolvedValue({ success: true });
  mocks.syncConnection.mockResolvedValue({ success: true, nodes: [], storage_count: 0 });
  mocks.confirm.mockResolvedValue(true);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

describe("PVE 連線表單的 CA 憑證", () => {
  test("編輯時貼了 CA 後取消驗證，送出空字串清除已存的 CA", async () => {
    await renderPage();
    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.edit A"]').click();
    });
    await flush();

    const textarea = document.body.querySelector("textarea");
    expect(textarea).toBeTruthy();
    await typeInto(textarea, "-----BEGIN CERTIFICATE-----\nWRONG\n-----END CERTIFICATE-----");
    await setChecked(verifySslCheckbox(), false);
    expect(document.body.querySelector("textarea")).toBeNull();

    await submitForm();

    expect(mocks.updateConnection).toHaveBeenCalledTimes(1);
    expect(mocks.updateConnection).toHaveBeenCalledWith(
      1,
      expect.objectContaining({ verify_ssl: false, ca_cert: "" }),
    );
  });

  test("新增時貼了 CA 後取消驗證，不送出看不到的 CA 輸入", async () => {
    await renderPage();
    await act(async () => {
      document.body.querySelector('[data-guide="pve-add-connection"]').click();
    });
    await flush();

    await typeInto(
      document.body.querySelector('input[placeholder="SettingsPage.connectionNamePlaceholder"]'),
      "C",
    );
    await typeInto(
      document.body.querySelector('input[placeholder="SettingsPage.hostPlaceholder"]'),
      "pve-c.example",
    );
    await typeInto(document.body.querySelector('input[type="password"]'), "secret");
    await setChecked(verifySslCheckbox(), true);
    await typeInto(
      document.body.querySelector("textarea"),
      "-----BEGIN CERTIFICATE-----\nWRONG\n-----END CERTIFICATE-----",
    );
    await setChecked(verifySslCheckbox(), false);

    await submitForm();

    expect(mocks.createConnection).toHaveBeenCalledTimes(1);
    const payload = mocks.createConnection.mock.calls[0][0];
    expect(payload.verify_ssl).toBe(false);
    expect(payload).not.toHaveProperty("ca_cert");
  });

  test("編輯時依 has_ca_cert 顯示已設定，並可用移除按鈕送空字串清除", async () => {
    await renderPage();
    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.edit A"]').click();
    });
    await flush();

    expect(document.body.textContent).toContain("SettingsPage.caCertConfigured");
    await act(async () => buttonByText("SettingsPage.removeCaCert").click());
    await flush();
    expect(document.body.textContent).toContain("SettingsPage.caCertWillBeRemoved");

    await submitForm();

    expect(mocks.updateConnection).toHaveBeenCalledWith(
      1,
      expect.objectContaining({ verify_ssl: true, ca_cert: "" }),
    );
  });

  test("編輯時 CA 欄留空且仍驗證，送 null 保留已存的 CA", async () => {
    await renderPage();
    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.edit A"]').click();
    });
    await flush();

    await submitForm();

    expect(mocks.updateConnection).toHaveBeenCalledWith(
      1,
      expect.objectContaining({ verify_ssl: true, ca_cert: null }),
    );
  });

  test("原本就沒驗證但還存著 CA 的連線，只改名稱時送 null 不清 CA", async () => {
    mocks.listConnections.mockResolvedValue([{ ...CONN_A }, { ...CONN_C }]);
    await renderPage();
    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.edit C"]').click();
    });
    await flush();

    await typeInto(
      document.body.querySelector('input[placeholder="SettingsPage.connectionNamePlaceholder"]'),
      "C2",
    );
    await submitForm();

    expect(mocks.updateConnection).toHaveBeenCalledWith(
      3,
      expect.objectContaining({ name: "C2", verify_ssl: false, ca_cert: null }),
    );
  });

  test("原本就沒驗證但還存著 CA 的連線，按移除 CA 憑證後送空字串清除", async () => {
    mocks.listConnections.mockResolvedValue([{ ...CONN_A }, { ...CONN_C }]);
    await renderPage();
    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.edit C"]').click();
    });
    await flush();

    await act(async () => buttonByText("SettingsPage.removeCaCert").click());
    await flush();
    expect(document.body.textContent).toContain("SettingsPage.passwordReentryRequired");

    await submitForm();

    expect(mocks.updateConnection).toHaveBeenCalledWith(
      3,
      expect.objectContaining({ verify_ssl: false, ca_cert: "" }),
    );
  });

  test("編輯已設定 CA 的連線取消驗證後，提示 CA 將被移除且密碼需重新輸入", async () => {
    await renderPage();
    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.edit A"]').click();
    });
    await flush();

    await setChecked(verifySslCheckbox(), false);

    expect(document.body.textContent).toContain("SettingsPage.caCertWillBeRemoved");
    expect(document.body.textContent).toContain("SettingsPage.passwordReentryRequired");
    expect(document.body.textContent).not.toContain("SettingsPage.leaveBlankUnchanged");
    expect(buttonByText("SettingsPage.removeCaCert")).toBeUndefined();
  });
});

describe("PVE 連線表單與列動作的忙碌狀態", () => {
  test("儲存中取消鈕停用，請求完成後才解除", async () => {
    const pending = deferred();
    mocks.updateConnection.mockReturnValue(pending.promise);
    await renderPage();
    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.edit A"]').click();
    });
    await flush();

    await act(async () => {
      document.body.querySelector('button[type="submit"]').click();
    });
    await flush();

    expect(buttonByText("SettingsPage.cancel").disabled).toBe(true);
    expect(document.body.querySelector('button[type="submit"]').disabled).toBe(true);

    await act(async () => pending.resolve({ ...CONN_A }));
    await flush();
    expect(mocks.updateConnection).toHaveBeenCalledTimes(1);
  });

  test("兩列同時動作時各自停用，一列完成不清除另一列的忙碌狀態", async () => {
    const testPending = deferred();
    const syncPending = deferred();
    mocks.testConnectionById.mockReturnValue(testPending.promise);
    mocks.syncConnection.mockReturnValue(syncPending.promise);
    await renderPage();

    await act(async () => rowButton("A", "SettingsPage.test").click());
    await flush();
    expect(rowButton("A", "SettingsPage.testing").disabled).toBe(true);
    expect(rowButton("B", "SettingsPage.sync").disabled).toBe(false);

    await act(async () => rowButton("B", "SettingsPage.sync").click());
    await flush();
    expect(rowButton("B", "SettingsPage.syncing").disabled).toBe(true);
    /* B 開始後 A 仍在測試中，不能提早恢復 */
    expect(rowButton("A", "SettingsPage.testing").disabled).toBe(true);

    await act(async () => syncPending.resolve({ success: true, nodes: [], storage_count: 0 }));
    await flush();
    expect(rowButton("B", "SettingsPage.sync").disabled).toBe(false);
    expect(rowButton("A", "SettingsPage.testing").disabled).toBe(true);

    await act(async () => testPending.resolve({ success: true }));
    await flush();
    expect(rowButton("A", "SettingsPage.test").disabled).toBe(false);
  });
});

describe("PVE 連線操作的逾時處理", () => {
  test("測試連線帶連線自己的 api_timeout", async () => {
    await renderPage();

    await act(async () => rowButton("A", "SettingsPage.test").click());
    await flush();

    expect(mocks.testConnectionById).toHaveBeenCalledWith(1, { api_timeout: 30 });
  });

  test("同步帶 api_timeout 與 node_count，逾時時重抓列表並顯示逾時提示", async () => {
    mocks.listConnections.mockResolvedValue([{ ...CONN_A, api_timeout: 60, node_count: 3 }]);
    mocks.syncConnection.mockRejectedValueOnce({ status: 408, timeout: true, message: "請求逾時" });
    await renderPage();
    const initialListCalls = mocks.listConnections.mock.calls.length;

    await act(async () => rowButton("A", "SettingsPage.sync").click());
    await flush();

    expect(mocks.syncConnection).toHaveBeenCalledWith(1, { api_timeout: 60, node_count: 3 });
    expect(mocks.toast.error).toHaveBeenCalledWith("SettingsPage.toastSyncTimeout");
    expect(mocks.listConnections.mock.calls.length).toBeGreaterThan(initialListCalls);
  });

  test("同步非逾時錯誤不重抓列表，照舊顯示錯誤訊息", async () => {
    mocks.syncConnection.mockRejectedValueOnce({ status: 500, message: "同步出錯" });
    await renderPage();
    const initialListCalls = mocks.listConnections.mock.calls.length;

    await act(async () => rowButton("A", "SettingsPage.sync").click());
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledWith("同步出錯");
    expect(mocks.listConnections.mock.calls.length).toBe(initialListCalls);
  });

  test("刪除帶 api_timeout，逾時時重抓列表、提示稍後重試且不進強制刪除", async () => {
    mocks.deleteConnection.mockRejectedValueOnce({ status: 408, timeout: true, message: "請求逾時" });
    await renderPage();
    const initialListCalls = mocks.listConnections.mock.calls.length;

    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.delete A"]').click();
    });
    await flush();

    expect(mocks.deleteConnection).toHaveBeenCalledWith(1, { api_timeout: 30 });
    expect(mocks.toast.error).toHaveBeenCalledWith("SettingsPage.toastDeleteConnectionTimeout");
    expect(mocks.listConnections.mock.calls.length).toBeGreaterThan(initialListCalls);
    /* 只問了第一次刪除確認，沒有再問強制刪除 */
    expect(mocks.confirm).toHaveBeenCalledTimes(1);
  });

  test("強制刪除也帶 api_timeout，逾時時重抓列表並提示稍後重試", async () => {
    mocks.deleteConnection
      .mockRejectedValueOnce({ status: 503, message: "連不上 PVE" })
      .mockRejectedValueOnce({ status: 408, timeout: true, message: "請求逾時" });
    await renderPage();
    const initialListCalls = mocks.listConnections.mock.calls.length;

    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.delete A"]').click();
    });
    await flush();

    expect(mocks.deleteConnection).toHaveBeenNthCalledWith(1, 1, { api_timeout: 30 });
    expect(mocks.deleteConnection).toHaveBeenNthCalledWith(2, 1, { force: true, api_timeout: 30 });
    expect(mocks.toast.error).toHaveBeenCalledWith("SettingsPage.toastDeleteConnectionTimeout");
    expect(mocks.listConnections.mock.calls.length).toBeGreaterThan(initialListCalls);
  });

  test("同步收到代理的 504 時重抓列表並顯示逾時提示", async () => {
    mocks.listConnections.mockResolvedValue([{ ...CONN_A, api_timeout: 60, node_count: 3 }]);
    mocks.syncConnection.mockRejectedValueOnce({ status: 504, message: "HTTP 504" });
    await renderPage();
    const initialListCalls = mocks.listConnections.mock.calls.length;

    await act(async () => rowButton("A", "SettingsPage.sync").click());
    await flush();

    expect(mocks.syncConnection).toHaveBeenCalledWith(1, { api_timeout: 60, node_count: 3 });
    expect(mocks.toast.error).toHaveBeenCalledWith("SettingsPage.toastSyncTimeout");
    expect(mocks.listConnections.mock.calls.length).toBeGreaterThan(initialListCalls);
  });

  test("刪除收到代理的 504 時重抓列表、提示稍後重試且不進強制刪除", async () => {
    mocks.deleteConnection.mockRejectedValueOnce({ status: 504, message: "HTTP 504" });
    await renderPage();
    const initialListCalls = mocks.listConnections.mock.calls.length;

    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.delete A"]').click();
    });
    await flush();

    expect(mocks.deleteConnection).toHaveBeenCalledWith(1, { api_timeout: 30 });
    expect(mocks.toast.error).toHaveBeenCalledWith("SettingsPage.toastDeleteConnectionTimeout");
    expect(mocks.listConnections.mock.calls.length).toBeGreaterThan(initialListCalls);
    /* 只問了第一次刪除確認，沒有再問強制刪除 */
    expect(mocks.confirm).toHaveBeenCalledTimes(1);
  });

  test("強制刪除收到代理的 504 時重抓列表並提示稍後重試", async () => {
    mocks.deleteConnection
      .mockRejectedValueOnce({ status: 503, message: "連不上 PVE" })
      .mockRejectedValueOnce({ status: 504, message: "HTTP 504" });
    await renderPage();
    const initialListCalls = mocks.listConnections.mock.calls.length;

    await act(async () => {
      document.body.querySelector('button[aria-label="SettingsPage.delete A"]').click();
    });
    await flush();

    expect(mocks.deleteConnection).toHaveBeenNthCalledWith(1, 1, { api_timeout: 30 });
    expect(mocks.deleteConnection).toHaveBeenNthCalledWith(2, 1, { force: true, api_timeout: 30 });
    expect(mocks.toast.error).toHaveBeenCalledWith("SettingsPage.toastDeleteConnectionTimeout");
    expect(mocks.listConnections.mock.calls.length).toBeGreaterThan(initialListCalls);
  });
});
