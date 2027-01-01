// @vitest-environment happy-dom
/*
 * 重設登入密碼：系統產生／自己指定用分段切換；自己指定時規則清單打字中不標紅、按送出才標；
 * 重設後的密碼框依「平台有沒有保管」講對話（系統產生的總覽看得到，自己指定的看不回來），
 * 還沒生效（要重新開機）才多一句說明。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const { service, toastApi, i18n, confirmApi } = vi.hoisted(() => ({
  i18n: { t: (key) => key, i18n: { language: "zh-TW" } },
  service: {
    getCredentials: vi.fn(),
    resetPassword: vi.fn(),
    regenerateSshKey: vi.fn(),
    addAuthorizedKey: vi.fn(),
    removeAuthorizedKey: vi.fn(),
  },
  toastApi: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
  confirmApi: { calls: [], result: false },
}));

vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => i18n }));
vi.mock("../../../../../services/resources", () => ({ ResourcesService: service }));
vi.mock("../../../../../hooks/useToast", () => ({ useToast: () => toastApi }));
vi.mock("../../../../../hooks/useDialogPresence", () => ({
  default: (value) => ({ open: Boolean(value), item: value || null, closing: false }),
}));
vi.mock("../../../../../components/ConfirmDialog/ConfirmProvider", () => ({
  useConfirm: () => async (options) => { confirmApi.calls.push(options); return confirmApi.result; },
}));
vi.mock("../../../../../components/Modal/Modal", () => ({
  default: ({ as: Tag = "div", onSubmit, title, children, actions }) => (
    <Tag role="dialog" onSubmit={onSubmit}>
      <h2>{title}</h2>
      {children}
      <div>{actions}</div>
    </Tag>
  ),
}));

import CredentialsCard from "./CredentialsCard";
import { withQueryClient } from "../../../../../queries/testing";

let host;
let root;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const CREDENTIALS = {
  vmid: 7, resource_type: "qemu", running: true, username: "student",
  has_login_password: true, has_custom_login_password: false,
  supports_password_reset: true, supports_ssh_keys: true, is_windows: false,
  requires_running: false, platform_public_key: null, authorized_keys: [],
};

async function renderCard(overrides = {}) {
  service.getCredentials.mockResolvedValue({ ...CREDENTIALS, ...overrides });
  await act(async () => root.render(withQueryClient(<CredentialsCard vmid={7} />)));
  await flush();
}

const button = (text) => [...host.querySelectorAll("button")].find((b) => b.textContent.includes(text));
const dialog = () => host.querySelector('form[role="dialog"]');
const passwordInput = () => dialog()?.querySelector("#cred-pw");
const rulesList = () => dialog()?.querySelector('[role="list"]');

async function openDialog() {
  await act(async () => { button("CredentialsCard.resetPassword").click(); });
}
async function typePassword(value) {
  const input = passwordInput();
  const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  await act(async () => {
    setValue.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}
async function submit() {
  await act(async () => { dialog().dispatchEvent(new Event("submit", { bubbles: true, cancelable: true })); });
  await flush();
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  confirmApi.calls = [];
  confirmApi.result = false;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

test("system-generated: one click, and the card says the password can be seen again on the overview", async () => {
  service.resetPassword.mockResolvedValue({
    vmid: 7, password: "Tq7#mWz2", applied_immediately: false, rebooting: true, message: "rebooting to apply",
  });
  await renderCard();
  await openDialog();

  /* 預設系統產生：沒有密碼欄，送出鈕直接講要做什麼；執行中的 VM 有重開機警告 */
  expect(passwordInput()).toBeNull();
  expect(dialog().textContent).toContain("CredentialsCard.generateHint");
  expect(dialog().textContent).toContain("CredentialsCard.rebootWarning");
  expect(button("CredentialsCard.submitGenerate")).toBeTruthy();

  await submit();

  expect(service.resetPassword).toHaveBeenCalledWith(7, null);
  expect(dialog()).toBeNull();
  expect(host.textContent).toContain("Tq7#mWz2");
  expect(host.textContent).toContain("CredentialsCard.secretStoredNote");
  expect(host.textContent).not.toContain("CredentialsCard.secretOnceNote");
  /* 還沒生效：留一句什麼時候生效 */
  expect(host.textContent).toContain("rebooting to apply");

  await act(async () => { button("CredentialsCard.secretDone").click(); });
  expect(host.textContent).not.toContain("Tq7#mWz2");
});

test("copying the new password without a Clipboard API succeeds through the legacy copy", async () => {
  service.resetPassword.mockResolvedValue({
    vmid: 7, password: "Tq7#mWz2", applied_immediately: true, rebooting: false, message: "applied now",
  });
  await renderCard();
  await openDialog();
  await submit();

  Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
  let copiedValue;
  document.execCommand = vi.fn((command) => {
    expect(command).toBe("copy");
    /* 舊式複製的 textarea 直接掛在 body 下，和畫面上的新增金鑰欄位分開抓 */
    copiedValue = document.querySelector("body > textarea")?.value;
    return true;
  });
  try {
    await act(async () => { button("CredentialsCard.copy").click(); });
    await flush();

    expect(copiedValue).toBe("Tq7#mWz2");
    expect(document.execCommand).toHaveBeenCalledWith("copy");
    expect(document.querySelector("body > textarea")).toBeNull();
    expect(button("CredentialsCard.copied")).toBeTruthy();
    expect(toastApi.error).not.toHaveBeenCalled();
  } finally {
    delete document.execCommand;
    delete navigator.clipboard;
  }
});

test("own password: rules are not flagged while typing, only after submitting; then it is sent", async () => {
  service.resetPassword.mockResolvedValue({
    vmid: 7, password: "abcdefgh", applied_immediately: true, rebooting: false, message: "applied now",
  });
  await renderCard({ running: false });
  await openDialog();
  expect(dialog().textContent).not.toContain("CredentialsCard.rebootWarning");

  await act(async () => { button("CredentialsCard.modeCustom").click(); });
  expect(button("CredentialsCard.submitCustom")).toBeTruthy();
  await typePassword("abc 12");

  /* 打字途中：清單照常顯示，但欄位不標紅、送出鈕不停用 */
  expect(rulesList().textContent).toContain("PasswordRules.noWhitespace");
  expect(passwordInput().getAttribute("aria-invalid")).toBeNull();
  expect(button("CredentialsCard.submitCustom").disabled).toBe(false);

  await submit();
  expect(service.resetPassword).not.toHaveBeenCalled();
  expect(passwordInput().getAttribute("aria-invalid")).toBe("true");

  await typePassword("abcdefgh");
  await submit();

  expect(service.resetPassword).toHaveBeenCalledWith(7, "abcdefgh");
  /* 自己指定的平台不保存；馬上生效就不再重複 toast 的那句 */
  expect(host.textContent).toContain("CredentialsCard.secretOnceNote");
  expect(host.textContent).not.toContain("applied now");
});

test("Windows machines also need the complexity rules before the password can be sent", async () => {
  await renderCard({ is_windows: true, running: false });
  await openDialog();
  await act(async () => { button("CredentialsCard.modeCustom").click(); });
  await typePassword("abcdefg1");

  await submit();

  expect(service.resetPassword).not.toHaveBeenCalled();
  expect(rulesList().textContent).toContain("PasswordRules.windowsAddOneType");
});

test("focusing the tab again refetches, so a container started elsewhere stops saying start it first", async () => {
  await renderCard({ resource_type: "lxc", running: false, requires_running: true });
  expect(host.textContent).toContain("CredentialsCard.requiresRunning");
  expect(button("CredentialsCard.resetPassword").disabled).toBe(true);

  /* 別處把容器開機了：這份快取還停在關機 */
  service.getCredentials.mockResolvedValue({ ...CREDENTIALS, resource_type: "lxc", running: true, requires_running: true });
  const callsBefore = service.getCredentials.mock.calls.length;
  await act(async () => { window.dispatchEvent(new Event("focus")); });
  await flush();
  await flush();

  expect(service.getCredentials.mock.calls.length).toBeGreaterThan(callsBefore);
  expect(host.textContent).not.toContain("CredentialsCard.requiresRunning");
  expect(button("CredentialsCard.resetPassword").disabled).toBe(false);
});

test("opening the password dialog refetches first, so the reboot warning follows the current state", async () => {
  await renderCard({ running: false });
  service.getCredentials.mockResolvedValue({ ...CREDENTIALS, running: true });
  await openDialog();
  await flush();

  expect(dialog().textContent).toContain("CredentialsCard.rebootWarning");
});

test("a timed-out reset is not reported as a failure: it may still be applying", async () => {
  service.resetPassword.mockRejectedValue({ timeout: true, status: 408, message: "Request timed out" });
  await renderCard();
  await openDialog();
  const callsBefore = service.getCredentials.mock.calls.length;

  await submit();

  expect(toastApi.warning).toHaveBeenCalledWith("CredentialsCard.resetTimeout");
  expect(toastApi.error).not.toHaveBeenCalled();
  expect(dialog()).toBeNull();
  /* 重抓憑證，看後端做完後的狀態 */
  expect(service.getCredentials.mock.calls.length).toBeGreaterThan(callsBefore);
});

test("a proxy 504 on reset is not reported as a failure: it may still be applying", async () => {
  service.resetPassword.mockRejectedValue({ status: 504, message: "HTTP 504" });
  await renderCard();
  await openDialog();
  const callsBefore = service.getCredentials.mock.calls.length;

  await submit();

  expect(toastApi.warning).toHaveBeenCalledWith("CredentialsCard.resetTimeout");
  expect(toastApi.error).not.toHaveBeenCalled();
  expect(dialog()).toBeNull();
  /* 重抓憑證，看後端做完後的狀態 */
  expect(service.getCredentials.mock.calls.length).toBeGreaterThan(callsBefore);
});

test("a timed-out key regeneration warns and refetches credentials instead of reporting failure", async () => {
  confirmApi.result = true;
  service.regenerateSshKey.mockRejectedValue({ timeout: true, status: 408, message: "Request timed out" });
  await renderCard();
  const callsBefore = service.getCredentials.mock.calls.length;

  await act(async () => { button("CredentialsCard.regenerateKey").click(); });
  await flush();

  expect(toastApi.warning).toHaveBeenCalledWith("CredentialsCard.keyChangeTimeout");
  expect(toastApi.error).not.toHaveBeenCalled();
  expect(service.getCredentials.mock.calls.length).toBeGreaterThan(callsBefore);
});

test("a timed-out key removal warns and refetches credentials instead of reporting failure", async () => {
  confirmApi.result = true;
  service.removeAuthorizedKey.mockRejectedValue({ timeout: true, status: 408, message: "Request timed out" });
  await renderCard({ authorized_keys: ["ssh-ed25519 AAAAC3NzaC1lZQ user@host"] });
  const callsBefore = service.getCredentials.mock.calls.length;

  await act(async () => { host.querySelector('button[title="CredentialsCard.removeKey"]').click(); });
  await flush();

  expect(toastApi.warning).toHaveBeenCalledWith("CredentialsCard.keyChangeTimeout");
  expect(toastApi.error).not.toHaveBeenCalled();
  expect(service.getCredentials.mock.calls.length).toBeGreaterThan(callsBefore);
});

test("a timed-out key addition warns and refetches credentials instead of reporting failure", async () => {
  service.addAuthorizedKey.mockRejectedValue({ timeout: true, status: 408, message: "Request timed out" });
  await renderCard();
  const callsBefore = service.getCredentials.mock.calls.length;
  const textarea = host.querySelector("form textarea");
  expect(textarea).toBeTruthy();
  const setValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value").set;
  await act(async () => {
    setValue.call(textarea, "ssh-ed25519 AAAA test");
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => { button("CredentialsCard.addKey").click(); });
  await flush();

  expect(service.addAuthorizedKey).toHaveBeenCalledWith(7, "ssh-ed25519 AAAA test");
  expect(toastApi.warning).toHaveBeenCalledWith("CredentialsCard.keyChangeTimeout");
  expect(toastApi.error).not.toHaveBeenCalled();
  expect(service.getCredentials.mock.calls.length).toBeGreaterThan(callsBefore);
});

test("QEMU key changes warn that the old key is not removed from the machine at once", async () => {
  confirmApi.result = true;
  service.regenerateSshKey.mockResolvedValue({
    ssh_private_key: "NEW-KEY", applied_immediately: false, message: "reboot to apply",
  });
  service.removeAuthorizedKey.mockResolvedValue({
    authorized_keys: [], applied_immediately: false, message: "reboot to apply",
  });
  await renderCard({ authorized_keys: ["ssh-ed25519 AAAAC3NzaC1lZQ user@host"] });

  await act(async () => { button("CredentialsCard.regenerateKey").click(); });
  await flush();
  expect(confirmApi.calls[0].message).toBe("CredentialsCard.regenerateMessageQemu");

  await act(async () => { host.querySelector('button[title="CredentialsCard.removeKey"]').click(); });
  await flush();
  expect(confirmApi.calls[1].message).toBe("CredentialsCard.removeKeyMessageQemu");
});

test("unsupported password reset disables the button and shows the reason", async () => {
  await renderCard({ supports_password_reset: false });
  expect(button("CredentialsCard.resetPassword").disabled).toBe(true);
  expect(host.textContent).toContain("CredentialsCard.passwordResetUnsupported");

  await act(async () => { button("CredentialsCard.resetPassword").click(); });
  await flush();
  expect(dialog()).toBeNull();
  expect(service.resetPassword).not.toHaveBeenCalled();
});

test("LXC key changes keep the immediate-invalidation wording", async () => {
  confirmApi.result = true;
  service.regenerateSshKey.mockResolvedValue({
    ssh_private_key: "NEW-KEY", applied_immediately: true, message: "applied now",
  });
  await renderCard({ resource_type: "lxc", running: true, requires_running: true });

  await act(async () => { button("CredentialsCard.regenerateKey").click(); });
  await flush();
  expect(confirmApi.calls[0].message).toBe("CredentialsCard.regenerateMessage");
});

test("platform key with an options prefix is still recognised, and another key sharing the prefix stays removable", async () => {
  await renderCard({
    platform_public_key: "ssh-ed25519 AAAAPLATFORM user@host",
    authorized_keys: [
      "restrict ssh-ed25519 AAAAPLATFORM user@host",
      "restrict ssh-ed25519 AAAARESTRICTED other@host",
    ],
  });

  /* 只看類型 + base64：帶選項前綴的那把是平台金鑰，前綴相同但 base64 不同的仍可刪 */
  expect(host.textContent.split("CredentialsCard.platformKey").length - 1).toBe(1);
  expect(host.querySelectorAll('button[title="CredentialsCard.removeKey"]').length).toBe(1);
});

test("platform key matches even when the trailing comment differs", async () => {
  await renderCard({
    platform_public_key: "ssh-ed25519 AAAAPLATFORM user@host",
    authorized_keys: ["ssh-ed25519 AAAAPLATFORM someone-else@host"],
  });

  expect(host.textContent).toContain("CredentialsCard.platformKey");
  expect(host.querySelector('button[title="CredentialsCard.removeKey"]')).toBeNull();
});

test("comment and blank lines are not listed as keys", async () => {
  await renderCard({
    platform_public_key: "ssh-ed25519 AAAAPLATFORM user@host",
    authorized_keys: [
      "# ssh-ed25519 AAAAPLATFORM disabled",
      "",
      "   ",
      "ssh-ed25519 AAAAPLATFORM user@host",
    ],
  });

  expect(host.textContent).not.toContain("# ssh-ed25519");
  expect(host.textContent).not.toContain("disabled");
  expect(host.textContent).toContain("CredentialsCard.platformKey");
  expect(host.querySelector('button[title="CredentialsCard.removeKey"]')).toBeNull();
});

test("a list with only comment lines shows the no-keys message", async () => {
  await renderCard({
    platform_public_key: "ssh-ed25519 AAAAPLATFORM user@host",
    authorized_keys: ["# an old, disabled key"],
  });

  expect(host.textContent).toContain("CredentialsCard.noKeys");
  expect(host.textContent).not.toContain("# an old");
});
