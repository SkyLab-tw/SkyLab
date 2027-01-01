// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  getConfig: vi.fn(),
  getServiceStatus: vi.fn(),
  readServiceConfig: vi.fn(),
  writeServiceConfig: vi.fn(),
  getServiceLogs: vi.fn(),
  getWireGuardOverview: vi.fn(),
  controlService: vi.fn(),
  updateConfig: vi.fn(),
  confirm: vi.fn(),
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
    getWireGuardOverview: mocks.getWireGuardOverview,
    controlService: mocks.controlService,
    updateConfig: mocks.updateConfig,
  },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: ({ children }) => <div>{children}</div> }));
/* Monaco 很重：換成只顯示 props 的替身 */
vi.mock("./ConfigCodeEditor", () => ({
  default: ({ value, onChange, dirty, loadFailed, onReload, onSave }) => (
    <div data-testid="editor" data-dirty={String(dirty)} data-failed={String(loadFailed)}>
      <textarea value={value} onChange={(e) => onChange(e.target.value)} />
      <button type="button" onClick={onReload}>editor-reload</button>
      <button type="button" onClick={onSave}>editor-save</button>
    </div>
  ),
}));

const { default: GatewayPage } = await import("./GatewayPage");
const { withQueryClient } = await import("../../../queries/testing");
const { createQueryClient } = await import("../../../queries/queryClient");

let root;
let host;

/* TanStack Query 以 macrotask 批次通知；lazy 載入的編輯器替身也要多等幾輪 */
async function flush() {
  for (let round = 0; round < 3; round += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
      for (let i = 0; i < 5; i += 1) await Promise.resolve();
    });
  }
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((b) => b.textContent === text);
}

function editor() {
  return host.querySelector('[data-testid="editor"]');
}

async function typeInto(textarea, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set.call(textarea, value);
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function buttonByTextIncludes(text) {
  return [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
}

async function submitConnectionForm() {
  await act(async () => {
    host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
}

/* 頁面分頁帶圖示，按鈕文字會混進圖示名稱：用分頁角色＋導覽錨點找 */
async function openTab(key) {
  await act(async () => { host.querySelector(`[role="tab"][data-guide-tab="gateway-${key}"]`).click(); });
  await flush();
}

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.getConfig.mockResolvedValue({ is_configured: true, host: "gw.example.edu", ssh_port: 22, ssh_user: "root" });
  mocks.getServiceStatus.mockResolvedValue({ active: true, status_text: "active (running)" });
  mocks.getServiceLogs.mockResolvedValue("log line");
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("GatewayPage nginx tab", () => {
  test("a config read failure locks the editor until a reload succeeds", async () => {
    mocks.readServiceConfig
      .mockRejectedValueOnce(new Error("ssh down"))
      .mockResolvedValueOnce({ content: "worker_processes 1;" });

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");

    expect(editor().dataset.failed).toBe("true");
    expect(host.querySelector("textarea").value).toBe("");
    expect(mocks.toast.error).toHaveBeenCalledWith("GatewayPage.toastConfigReadFailed");

    await act(async () => { buttonByText("editor-reload").click(); });
    await flush();

    expect(mocks.readServiceConfig).toHaveBeenCalledTimes(2);
    expect(editor().dataset.failed).toBe("false");
    expect(host.querySelector("textarea").value).toBe("worker_processes 1;");
    expect(editor().dataset.dirty).toBe("false");
    expect(host.textContent).toContain("log line");
  });

  test("reloading after a first-load failure shows loading, not an unlocked editor, until the retry settles", async () => {
    let resolveRetry;
    mocks.readServiceConfig
      .mockRejectedValueOnce(new Error("ssh down"))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveRetry = resolve; }));
    mocks.writeServiceConfig.mockResolvedValue({});

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");

    expect(editor().dataset.failed).toBe("true");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);

    await act(async () => { buttonByText("editor-reload").click(); });
    await flush();

    expect(mocks.readServiceConfig).toHaveBeenCalledTimes(2);
    expect(editor()).toBeNull();
    expect(mocks.writeServiceConfig).not.toHaveBeenCalled();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);

    await act(async () => { resolveRetry({ content: "worker_processes 1;" }); });
    await flush();

    expect(editor().dataset.failed).toBe("false");
    expect(host.querySelector("textarea").value).toBe("worker_processes 1;");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
  });

  test("a reload that fails again reports the failure once more and stays locked", async () => {
    mocks.readServiceConfig
      .mockRejectedValueOnce(new Error("ssh down"))
      .mockRejectedValueOnce(new Error("ssh still down"));

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");
    expect(editor().dataset.failed).toBe("true");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);

    await act(async () => { buttonByText("editor-reload").click(); });
    await flush();

    expect(mocks.readServiceConfig).toHaveBeenCalledTimes(2);
    expect(editor().dataset.failed).toBe("true");
    expect(mocks.toast.error).toHaveBeenCalledTimes(2);
  });

  test("writing the config marks it saved without re-reading the file", async () => {
    mocks.readServiceConfig.mockResolvedValue({ content: "a" });
    mocks.writeServiceConfig.mockResolvedValue({});

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");

    await typeInto(host.querySelector("textarea"), "b");
    expect(editor().dataset.dirty).toBe("true");

    await act(async () => { buttonByText("editor-save").click(); });
    await flush();

    expect(mocks.writeServiceConfig).toHaveBeenCalledWith("nginx", "b");
    expect(editor().dataset.dirty).toBe("false");
    expect(host.querySelector("textarea").value).toBe("b");
    expect(mocks.readServiceConfig).toHaveBeenCalledTimes(1);
  });
});

describe("GatewayPage connection tab", () => {
  test("saving disables the connection fields until the request settles", async () => {
    let resolveSave;
    mocks.updateConfig.mockImplementation(
      () => new Promise((resolve) => { resolveSave = resolve; }),
    );
    mocks.getConfig.mockResolvedValue({
      is_configured: true, host: "gw.example.edu", ssh_port: 22, ssh_user: "root", public_key: "ssh-ed25519 AAAA",
    });

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();

    const inputs = [...host.querySelectorAll("form input")];
    expect(inputs).toHaveLength(3);
    expect(inputs.every((input) => !input.disabled)).toBe(true);

    await submitConnectionForm();
    await flush();

    expect(mocks.updateConfig).toHaveBeenCalledTimes(1);
    expect(inputs.every((input) => input.disabled)).toBe(true);
    expect(buttonByText("GatewayPage.saving")).toBeTruthy();

    await act(async () => {
      resolveSave({ is_configured: true, host: "gw.example.edu", ssh_port: 22, ssh_user: "root", public_key: "ssh-ed25519 AAAA" });
    });
    await flush();

    expect(inputs.every((input) => !input.disabled)).toBe(true);
    expect(mocks.toast.success).toHaveBeenCalledWith("GatewayPage.toastConnectionSaved");
  });

  test("copying the public key without a Clipboard API reports failure instead of throwing", async () => {
    mocks.getConfig.mockResolvedValue({
      is_configured: true, host: "gw.example.edu", ssh_port: 22, ssh_user: "root", public_key: "ssh-ed25519 AAAA",
    });
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    /* 舊式複製也失敗時才算複製失敗，不能只靠測試環境沒有 execCommand */
    document.execCommand = vi.fn(() => false);
    try {
      await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
      await flush();

      await act(async () => { buttonByTextIncludes("GatewayPage.copy").click(); });
      await flush();

      expect(mocks.toast.error).toHaveBeenCalledWith("GatewayPage.toastCopyFailed");
      expect(mocks.toast.success).not.toHaveBeenCalled();
    } finally {
      delete document.execCommand;
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else delete navigator.clipboard;
    }
  });

  test("copying the public key without a Clipboard API succeeds through the legacy copy", async () => {
    mocks.getConfig.mockResolvedValue({
      is_configured: true, host: "gw.example.edu", ssh_port: 22, ssh_user: "root", public_key: "ssh-ed25519 AAAA",
    });
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    let copiedValue;
    document.execCommand = vi.fn((command) => {
      expect(command).toBe("copy");
      copiedValue = document.querySelector("textarea")?.value;
      return true;
    });
    try {
      await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
      await flush();

      await act(async () => { buttonByTextIncludes("GatewayPage.copy").click(); });
      await flush();

      expect(copiedValue).toBe("ssh-ed25519 AAAA");
      expect(document.execCommand).toHaveBeenCalledWith("copy");
      expect(document.querySelector("textarea")).toBeNull();
      expect(mocks.toast.success).toHaveBeenCalledWith("GatewayPage.toastPublicKeyCopied");
      expect(mocks.toast.error).not.toHaveBeenCalled();
    } finally {
      delete document.execCommand;
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else delete navigator.clipboard;
    }
  });

  test("copying the public key reports failure when the clipboard write rejects", async () => {
    mocks.getConfig.mockResolvedValue({
      is_configured: true, host: "gw.example.edu", ssh_port: 22, ssh_user: "root", public_key: "ssh-ed25519 AAAA",
    });
    const writeText = vi.fn().mockRejectedValue(new Error("denied"));
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    /* 寫入失敗後改走舊式複製，舊式複製也失敗時才提示失敗 */
    document.execCommand = vi.fn(() => false);
    try {
      await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
      await flush();

      await act(async () => { buttonByTextIncludes("GatewayPage.copy").click(); });
      await flush();

      expect(writeText).toHaveBeenCalledWith("ssh-ed25519 AAAA");
      expect(mocks.toast.error).toHaveBeenCalledWith("GatewayPage.toastCopyFailed");
    } finally {
      delete document.execCommand;
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else delete navigator.clipboard;
    }
  });

  test("copying the public key succeeds when the clipboard write resolves", async () => {
    mocks.getConfig.mockResolvedValue({
      is_configured: true, host: "gw.example.edu", ssh_port: 22, ssh_user: "root", public_key: "ssh-ed25519 AAAA",
    });
    const writeText = vi.fn().mockResolvedValue(undefined);
    const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    try {
      await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
      await flush();

      await act(async () => { buttonByTextIncludes("GatewayPage.copy").click(); });
      await flush();

      expect(writeText).toHaveBeenCalledWith("ssh-ed25519 AAAA");
      expect(mocks.toast.success).toHaveBeenCalledWith("GatewayPage.toastPublicKeyCopied");
    } finally {
      if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
      else delete navigator.clipboard;
    }
  });
});

describe("GatewayPage nginx refetch", () => {
  test("a failed config refetch keeps unsaved editor text and locks writing", async () => {
    mocks.readServiceConfig
      .mockResolvedValueOnce({ content: "server {};" })
      .mockRejectedValueOnce(new Error("ssh timeout"));

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");

    await typeInto(host.querySelector("textarea"), "server { edited; }");
    expect(editor().dataset.dirty).toBe("true");

    await act(async () => { buttonByText("editor-reload").click(); });
    await flush();

    expect(mocks.readServiceConfig).toHaveBeenCalledTimes(2);
    expect(editor()).not.toBeNull();
    expect(host.querySelector("textarea").value).toBe("server { edited; }");
    expect(editor().dataset.dirty).toBe("true");
    expect(editor().dataset.failed).toBe("true");
  });

  test("a failed config refetch keeps the loaded text when there are no unsaved edits", async () => {
    mocks.readServiceConfig
      .mockResolvedValueOnce({ content: "server {};" })
      .mockRejectedValueOnce(new Error("ssh timeout"));

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");
    expect(host.querySelector("textarea").value).toBe("server {};");

    await act(async () => { buttonByText("editor-reload").click(); });
    await flush();

    expect(mocks.readServiceConfig).toHaveBeenCalledTimes(2);
    expect(host.querySelector("textarea").value).toBe("server {};");
    expect(editor().dataset.dirty).toBe("false");
    expect(editor().dataset.failed).toBe("true");
  });

  test("a status refetch after a status failure keeps the editor mounted while pending", async () => {
    let resolveStatus;
    mocks.getServiceStatus
      .mockRejectedValueOnce(new Error("ssh timeout"))
      .mockImplementationOnce(() => new Promise((resolve) => { resolveStatus = resolve; }));
    mocks.readServiceConfig.mockResolvedValue({ content: "server {};" });

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");
    expect(editor()).not.toBeNull();

    await act(async () => { buttonByText("editor-reload").click(); });
    await flush();

    expect(editor()).not.toBeNull();
    expect(host.querySelector("textarea").value).toBe("server {};");

    await act(async () => { resolveStatus({ active: true, status_text: "active (running)" }); });
    await flush();
    expect(editor()).not.toBeNull();
  });

  test("returning to the nginx tab waits for the first fetch instead of editing stale cached content", async () => {
    /* 正式環境的 QueryClient：快取保留、staleTime 5 秒；createTestQueryClient 的 gcTime 是 0，測不到回來重抓 */
    const client = createQueryClient();
    let resolveSecond;
    mocks.readServiceConfig
      .mockResolvedValueOnce({ content: "OLD" })
      .mockImplementationOnce(() => new Promise((resolve) => { resolveSecond = resolve; }));
    const nowSpy = vi.spyOn(Date, "now");
    let fakeNow = Date.now();
    nowSpy.mockImplementation(() => fakeNow);
    try {
      await act(async () => { root.render(withQueryClient(<GatewayPage />, client)); });
      await flush();
      await openTab("nginx");
      expect(host.querySelector("textarea").value).toBe("OLD");

      await openTab("connection");
      fakeNow += 60_000;
      await openTab("nginx");

      expect(mocks.readServiceConfig).toHaveBeenCalledTimes(2);
      expect(editor()).toBeNull();

      await act(async () => { resolveSecond({ content: "NEW" }); });
      await flush();

      expect(editor()).not.toBeNull();
      expect(host.querySelector("textarea").value).toBe("NEW");
      expect(editor().dataset.failed).toBe("false");
      expect(editor().dataset.dirty).toBe("false");
    } finally {
      nowSpy.mockRestore();
      client.clear();
    }
  });
});

describe("GatewayPage service action toasts", () => {
  /* 全域 t mock 只回傳 key、吃掉參數；這組測試要用插值版的 t，確認傳進去的
     action 是翻譯標籤而不是 API 用的代碼（例如 restart） */
  function useInterpolatingT() {
    const previous = mocks.t;
    mocks.t = (key, params) => (params ? `${key}:${params.action}` : key);
    return () => { mocks.t = previous; };
  }

  test("a successful nginx restart reports the translated action label, not the API code", async () => {
    const restoreT = useInterpolatingT();
    try {
      mocks.readServiceConfig.mockResolvedValue({ content: "server {};" });
      mocks.controlService.mockResolvedValue({ success: true });

      await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
      await flush();
      await openTab("nginx");

      await act(async () => { buttonByTextIncludes("GatewayPage.actionRestart").click(); });
      await flush();

      expect(mocks.controlService).toHaveBeenCalledWith("nginx", "restart");
      expect(mocks.toast.success).toHaveBeenCalledWith("GatewayPage.toastServiceActionSuccess:GatewayPage.actionRestart");
    } finally {
      restoreT();
    }
  });

  test("a failed nginx restart without output reports the translated action label", async () => {
    const restoreT = useInterpolatingT();
    try {
      mocks.readServiceConfig.mockResolvedValue({ content: "server {};" });
      mocks.controlService.mockResolvedValue({ success: false });

      await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
      await flush();
      await openTab("nginx");

      await act(async () => { buttonByTextIncludes("GatewayPage.actionRestart").click(); });
      await flush();

      expect(mocks.toast.error).toHaveBeenCalledWith("GatewayPage.toastServiceActionFailed:GatewayPage.actionRestart");
    } finally {
      restoreT();
    }
  });

  test("a thrown nginx action without a message reports the translated action label", async () => {
    const restoreT = useInterpolatingT();
    try {
      mocks.readServiceConfig.mockResolvedValue({ content: "server {};" });
      mocks.controlService.mockRejectedValue({});

      await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
      await flush();
      await openTab("nginx");

      await act(async () => { buttonByTextIncludes("GatewayPage.actionRestart").click(); });
      await flush();

      expect(mocks.toast.error).toHaveBeenCalledWith("GatewayPage.toastActionFailed:GatewayPage.actionRestart");
    } finally {
      restoreT();
    }
  });

  test("a timed-out nginx action refreshes status and logs and warns it may still be running", async () => {
    mocks.readServiceConfig.mockResolvedValue({ content: "server {};" });
    mocks.controlService.mockRejectedValue({ status: 408, timeout: true });

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("nginx");
    expect(mocks.getServiceStatus).toHaveBeenCalledTimes(1);
    expect(mocks.getServiceLogs).toHaveBeenCalledTimes(1);

    await act(async () => { buttonByTextIncludes("GatewayPage.actionRestart").click(); });
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledWith("GatewayPage.toastActionTimeout");
    expect(mocks.getServiceStatus).toHaveBeenCalledTimes(2);
    expect(mocks.getServiceLogs).toHaveBeenCalledTimes(2);
  });

  test("a timed-out WireGuard action refreshes overview, status and logs", async () => {
    mocks.getWireGuardOverview.mockResolvedValue({
      mode: "kernel", interface: "wg0", authorized_sessions: 3, live_peers: 2, recent_handshakes: 1,
      transfer_rx_bytes: 0, transfer_tx_bytes: 0, expired_sessions: 0, inspection_available: true,
      session_ttl_seconds: 3600, reconcile_enabled: true,
    });
    mocks.controlService.mockRejectedValue({ status: 408, timeout: true });

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("wireguard");
    expect(mocks.getWireGuardOverview).toHaveBeenCalledTimes(1);
    expect(mocks.getServiceStatus).toHaveBeenCalledTimes(1);
    expect(mocks.getServiceLogs).toHaveBeenCalledTimes(1);

    await act(async () => { buttonByTextIncludes("GatewayPage.actionStop").click(); });
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledWith("GatewayPage.toastActionTimeout");
    expect(mocks.getWireGuardOverview).toHaveBeenCalledTimes(2);
    expect(mocks.getServiceStatus).toHaveBeenCalledTimes(2);
    expect(mocks.getServiceLogs).toHaveBeenCalledTimes(2);
  });

  test("a successful WireGuard stop reports the translated action label", async () => {
    const restoreT = useInterpolatingT();
    try {
      mocks.getWireGuardOverview.mockResolvedValue({
        mode: "kernel", interface: "wg0", authorized_sessions: 3, live_peers: 2, recent_handshakes: 1,
        transfer_rx_bytes: 0, transfer_tx_bytes: 0, expired_sessions: 0, inspection_available: true,
        session_ttl_seconds: 3600, reconcile_enabled: true,
      });
      mocks.controlService.mockResolvedValue({ success: true });

      await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
      await flush();
      await openTab("wireguard");

      await act(async () => { buttonByTextIncludes("GatewayPage.actionStop").click(); });
      await flush();

      expect(mocks.controlService).toHaveBeenCalledWith("wireguard", "stop");
      expect(mocks.toast.success).toHaveBeenCalledWith("GatewayPage.toastServiceActionSuccess:GatewayPage.actionStop");
    } finally {
      restoreT();
    }
  });
});

describe("GatewayPage config load failure", () => {
  test("a failed config load shows a retry state instead of an unconfigured form", async () => {
    mocks.getConfig
      .mockRejectedValueOnce(new Error("gateway config unavailable"))
      .mockResolvedValueOnce({
        is_configured: true, host: "gw.example.edu", ssh_port: 22, ssh_user: "root", public_key: "ssh-ed25519 AAAA",
      });

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledWith("gateway config unavailable");
    expect(host.querySelector("form")).toBeNull();
    expect(host.textContent).not.toContain("GatewayPage.keypairNotGenerated");
    const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("Error.retry"));
    expect(retry).toBeTruthy();

    await act(async () => { retry.click(); });
    await flush();

    expect(mocks.getConfig).toHaveBeenCalledTimes(2);
    expect([...host.querySelectorAll("form input")]).toHaveLength(3);
    expect(host.textContent).toContain("ssh-ed25519 AAAA");
  });
});

describe("GatewayPage WireGuard tab", () => {
  test("an overview failure shows the retry state; retrying loads the metrics", async () => {
    mocks.getWireGuardOverview
      .mockRejectedValueOnce(new Error("503"))
      .mockResolvedValueOnce({
        mode: "kernel", interface: "wg0", authorized_sessions: 3, live_peers: 2, recent_handshakes: 1,
        transfer_rx_bytes: 0, transfer_tx_bytes: 0, expired_sessions: 0, inspection_available: true,
        session_ttl_seconds: 3600, reconcile_enabled: true,
      });

    await act(async () => { root.render(withQueryClient(<GatewayPage />)); });
    await flush();
    await openTab("wireguard");

    expect(mocks.toast.error).toHaveBeenCalledWith("Error.generic");
    const retry = [...host.querySelectorAll("button")].find((b) => b.textContent.includes("Error.retry"));
    await act(async () => { retry.click(); });
    await flush();

    expect(mocks.getWireGuardOverview).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain("GatewayPage.wireGuardAuthorizedSessions");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
  });
});
