// @vitest-environment happy-dom
/*
 * 閘道頁的未儲存攔截要接上全站的 UnsavedChangesContext：分頁內的 dirty
 * 除了攔頁內切分頁，還要回報給全站守衛，側欄、站內連結與重整／關閉
 * 才會先確認。沒有 Provider 時（單獨渲染）回報要安靜略過。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getServiceStatus: vi.fn(),
  readServiceConfig: vi.fn(),
  writeServiceConfig: vi.fn(),
  getServiceLogs: vi.fn(),
  setDirty: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/gateway", () => ({
  GatewayService: {
    getConfig: mocks.getConfig,
    getServiceStatus: mocks.getServiceStatus,
    readServiceConfig: mocks.readServiceConfig,
    writeServiceConfig: mocks.writeServiceConfig,
    getServiceLogs: mocks.getServiceLogs,
    getWireGuardOverview: vi.fn(),
    controlService: vi.fn(),
    updateConfig: vi.fn(),
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <div>{children}</div> }));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({
  useUnsavedChangesOptional: () => ({ setDirty: mocks.setDirty }),
}));
/* Monaco 很重：換成只顯示 props 的替身 */
vi.mock("./ConfigCodeEditor", () => ({
  default: ({ value, onChange, dirty, loadFailed, onSave }) => (
    <div data-testid="editor" data-dirty={String(dirty)} data-failed={String(loadFailed)}>
      <textarea value={value} onChange={(e) => onChange(e.target.value)} />
      <button type="button" onClick={onSave}>editor-save</button>
    </div>
  ),
}));

const { default: GatewayPage } = await import("./GatewayPage");
const { withQueryClient } = await import("../../../queries/testing");

let root;
let host;

async function flush() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}

async function openTab(key) {
  await act(async () => { host.querySelector(`[role="tab"][data-guide-tab="gateway-${key}"]`).click(); });
  await flush();
}

async function typeInto(textarea, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(textarea, value);
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.getConfig.mockResolvedValue({ is_configured: true, host: "gw.example.edu", ssh_port: 22, ssh_user: "root" });
  mocks.getServiceStatus.mockResolvedValue({ active: true, status_text: "active (running)" });
  mocks.getServiceLogs.mockResolvedValue("log line");
  mocks.readServiceConfig.mockResolvedValue({ content: "a" });
  mocks.writeServiceConfig.mockResolvedValue({});
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("GatewayPage leave guard", () => {
  test("editing the nginx config reports dirty to the page-level guard", async () => {
    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");

    await typeInto(host.querySelector("textarea"), "b");
    await flush();

    expect(mocks.setDirty).toHaveBeenLastCalledWith(true);
  });

  test("saving the nginx config clears the page-level guard", async () => {
    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");

    await typeInto(host.querySelector("textarea"), "b");
    await flush();
    expect(mocks.setDirty).toHaveBeenLastCalledWith(true);

    const saveButton = [...host.querySelectorAll("button")].find((button) => button.textContent === "editor-save");
    await act(async () => { saveButton.click(); });
    await flush();

    expect(mocks.writeServiceConfig).toHaveBeenCalledWith("nginx", "b");
    expect(mocks.setDirty).toHaveBeenLastCalledWith(false);
  });

  test("reverting the nginx config to its saved text clears the page-level guard", async () => {
    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");

    await typeInto(host.querySelector("textarea"), "b");
    await flush();
    expect(mocks.setDirty).toHaveBeenLastCalledWith(true);

    await typeInto(host.querySelector("textarea"), "a");
    await flush();
    expect(mocks.setDirty).toHaveBeenLastCalledWith(false);
  });

  test("editing the connection form reports dirty to the page-level guard", async () => {
    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();

    const hostInput = host.querySelector("form input");
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(hostInput, "gw2.example.edu");
      hostInput.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await flush();

    expect(mocks.setDirty).toHaveBeenLastCalledWith(true);
  });

  test("unmounting the page clears the page-level guard", async () => {
    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");

    await typeInto(host.querySelector("textarea"), "b");
    await flush();
    expect(mocks.setDirty).toHaveBeenLastCalledWith(true);

    act(() => root.unmount());
    expect(mocks.setDirty).toHaveBeenLastCalledWith(false);
  });
});
