// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  testProxmox: vi.fn(),
  createProxmox: vi.fn(),
  toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn() },
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key, opts) => (opts?.nodes ? `${key}:${opts.nodes}` : key) }),
}));
vi.mock("../../services/setup", () => ({
  SetupService: {
    testProxmox: mocks.testProxmox,
    createProxmox: mocks.createProxmox,
  },
}));
vi.mock("../../hooks/useToast", () => ({ useToast: () => mocks.toast }));

import { ProxmoxStep } from "./SetupPage";

let container;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.resetAllMocks();
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

function typeInto(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  act(() => {
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function selectValue(select, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set;
  act(() => {
    setter.call(select, value);
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
}

function inputByPlaceholder(key) {
  return container.querySelector(`input[placeholder="${key}"]`);
}

function buttonByText(text) {
  return [...container.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

async function click(el) {
  await act(async () => { el.dispatchEvent(new MouseEvent("click", { bubbles: true })); });
  await flush();
}

const hostA = {
  success: true,
  is_cluster: false,
  nodes: [{ name: "pve-a1", host: "10.0.0.1", is_primary: true }],
  storages: [
    { storage: "local", storage_type: "dir", avail_gb: 100, can_iso: true, is_shared: false, nodes: ["pve-a1"] },
    { storage: "nfs-iso", storage_type: "nfs", avail_gb: 200, can_iso: true, is_shared: true, nodes: ["pve-a1"] },
  ],
};

const hostB = {
  success: true,
  is_cluster: false,
  nodes: [{ name: "pve-b1", host: "10.0.0.2", is_primary: true }],
  storages: [
    { storage: "local", storage_type: "dir", avail_gb: 100, can_iso: true, is_shared: false, nodes: ["pve-b1"] },
    { storage: "nfs-iso", storage_type: "nfs", avail_gb: 200, can_iso: true, is_shared: true, nodes: ["pve-b1"] },
  ],
};

function renderStep(extraProps = {}) {
  const onSaved = vi.fn();
  act(() => {
    root.render(
      <ProxmoxStep
        alreadyDone={false}
        onSaved={onSaved}
        onSkip={vi.fn()}
        onBack={vi.fn()}
        onNext={vi.fn()}
        {...extraProps}
      />,
    );
  });
  return onSaved;
}

async function fillAndTest(host) {
  typeInto(inputByPlaceholder("SetupPage.hostPlaceholder"), host);
  typeInto(inputByPlaceholder("SetupPage.pvePasswordPlaceholder"), "secret");
  await click(buttonByText("SetupPage.testConnection"));
}

describe("ProxmoxStep 測試成功後的預設值", () => {
  test("換主機再測：自動帶入的名稱與使用者選的 ISO 都要跟著新結果走", async () => {
    mocks.testProxmox.mockResolvedValueOnce(hostA).mockResolvedValueOnce(hostB);
    renderStep();

    await fillAndTest("10.0.0.1");
    expect(inputByPlaceholder("SetupPage.connectionNamePlaceholder").value).toBe("pve-a1");

    /* 使用者改選 nfs-iso，之後只改主機再測一次 */
    const isoSelect = () => [...container.querySelectorAll("select")].find((s) =>
      [...s.options].some((o) => o.value === "nfs-iso"));
    selectValue(isoSelect(), "nfs-iso");
    expect(isoSelect().value).toBe("nfs-iso");

    await fillAndTest("10.0.0.2");
    expect(inputByPlaceholder("SetupPage.connectionNamePlaceholder").value).toBe("pve-b1");
    expect(isoSelect().value).toBe("nfs-iso");
  });

  test("使用者自己改過的連線名稱換主機再測時保留", async () => {
    mocks.testProxmox.mockResolvedValueOnce(hostA).mockResolvedValueOnce(hostB);
    renderStep();

    await fillAndTest("10.0.0.1");
    typeInto(inputByPlaceholder("SetupPage.connectionNamePlaceholder"), "my-cluster");

    await fillAndTest("10.0.0.2");
    expect(inputByPlaceholder("SetupPage.connectionNamePlaceholder").value).toBe("my-cluster");
  });

  test("叢集各節點同名 local 只顯示一個選項，並列出全部節點", async () => {
    mocks.testProxmox.mockResolvedValue({
      success: true,
      is_cluster: true,
      nodes: [
        { name: "pve1", host: "10.0.0.1", is_primary: true },
        { name: "pve2", host: "10.0.0.2", is_primary: false },
        { name: "pve3", host: "10.0.0.3", is_primary: false },
      ],
      storages: [
        { storage: "local", storage_type: "dir", avail_gb: 100, can_iso: true, is_shared: false, nodes: ["pve1"] },
        { storage: "local", storage_type: "dir", avail_gb: 90, can_iso: true, is_shared: false, nodes: ["pve2"] },
        { storage: "local", storage_type: "dir", avail_gb: 80, can_iso: true, is_shared: false, nodes: ["pve3"] },
      ],
    });
    renderStep();
    await fillAndTest("10.0.0.1");

    const options = [...container.querySelectorAll("select option")].filter((o) => o.value === "local");
    expect(options).toHaveLength(1);
    expect(options[0].textContent).toContain("pve1, pve2, pve3");
  });
});

describe("ProxmoxStep 部分節點 storage 讀不到", () => {
  test("測試成功但部分節點失敗時顯示警告並列出節點名稱", async () => {
    mocks.testProxmox.mockResolvedValue({
      ...hostA,
      storage_failed_nodes: ["pve-down"],
    });
    renderStep();
    await fillAndTest("10.0.0.1");

    expect(container.textContent).toContain("SetupPage.storageReadPartialWarning");
    expect(container.textContent).toContain("pve-down");
  });

  test("全部節點都讀到時不顯示警告", async () => {
    mocks.testProxmox.mockResolvedValue(hostA);
    renderStep();
    await fillAndTest("10.0.0.1");

    expect(container.textContent).not.toContain("SetupPage.storageReadPartialWarning");
  });
});

describe("ProxmoxStep 儲存失敗時重讀進度", () => {
  test("逾時但連線已建好：重讀到 steps.proxmox 就往下走，不重送", async () => {
    mocks.testProxmox.mockResolvedValue(hostA);
    mocks.createProxmox.mockRejectedValue({ status: 408, message: "timeout" });
    const refreshStatus = vi.fn().mockResolvedValue({ completed: false, steps: { proxmox: true } });
    const onSaved = renderStep({ refreshStatus });

    await fillAndTest("10.0.0.1");
    await act(async () => {
      container.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();

    expect(refreshStatus).toHaveBeenCalledTimes(1);
    expect(onSaved).toHaveBeenCalledWith(null);
    expect(container.textContent).not.toContain("timeout");
  });

  test("重讀仍未設定就顯示原本的錯誤", async () => {
    mocks.testProxmox.mockResolvedValue(hostA);
    mocks.createProxmox.mockRejectedValue({ status: 500, message: "server error" });
    const refreshStatus = vi.fn().mockResolvedValue({ completed: false, steps: { proxmox: false } });
    const onSaved = renderStep({ refreshStatus });

    await fillAndTest("10.0.0.1");
    await act(async () => {
      container.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    });
    await flush();

    expect(onSaved).not.toHaveBeenCalled();
    expect(container.textContent).toContain("server error");
  });
});
