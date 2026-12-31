// @vitest-environment happy-dom
/*
 * 帳號設定頁的未儲存攔截：個人資料與密碼表單編輯中切分頁會卸載
 * 目前分頁，內容直接消失，所以編輯狀態要回報給全站的
 * UnsavedChangesContext，切分頁前先經 confirmLeave 確認。
 * 兩個表單同時掛著時，後者不能把前者的 dirty 登記蓋掉。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  setDirty: vi.fn(),
  confirmLeave: vi.fn(),
  update: vi.fn(),
  updatePassword: vi.fn(),
  requestEmailChange: vi.fn(),
  disableTotp: vi.fn(),
  deleteAccount: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

const user = {
  email: "amy@x.edu",
  full_name: "Amy",
  totp_enabled: false,
  totp_required: false,
  auth_source: "local",
  role: "student",
  is_superuser: false,
};

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t, i18n: { language: "zh-TW" } }),
}));
vi.mock("../../../contexts/AuthContext", () => ({
  useAuth: () => ({
    user,
    updateUser: vi.fn(),
    logout: vi.fn(),
    retrySession: vi.fn(),
  }),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../services/account", () => ({
  AccountService: {
    update: mocks.update,
    updatePassword: mocks.updatePassword,
    requestEmailChange: mocks.requestEmailChange,
    disableTotp: mocks.disableTotp,
    delete: mocks.deleteAccount,
  },
}));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({
  useUnsavedChangesOptional: () => ({
    setDirty: mocks.setDirty,
    confirmLeave: mocks.confirmLeave,
  }),
}));
vi.mock("../../../components/TotpEnrollment/TotpEnrollment", () => ({ default: () => null }));
vi.mock("../../../components/FileDropzone/FileDropzone", () => ({ default: () => null }));
vi.mock("./AppearanceTab", () => ({ default: () => null }));
vi.mock("./AppearanceSettings", () => ({ AppearanceResetButton: () => null }));

const { default: AccountSettingsPage } = await import("./AccountSettingsPage");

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

function typeInto(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

const buttonByText = (scope, text) => [...scope.querySelectorAll("button")]
  .find((button) => button.textContent.includes(text));

const tabButton = (key) => host.querySelector(`[data-guide-tab="account-${key}"]`);

beforeEach(() => {
  vi.clearAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.confirmLeave.mockResolvedValue(true);
  mocks.update.mockResolvedValue(user);
  mocks.updatePassword.mockResolvedValue({});
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("AccountSettingsPage leave guard", () => {
  test("editing the profile name reports dirty and blocks the tab switch when the user cancels", async () => {
    await act(async () => { root.render(<AccountSettingsPage />); });
    await flush();

    await act(async () => { buttonByText(host, "ProfileTab.edit").click(); });
    await act(async () => { typeInto(host.querySelectorAll("input")[0], "Amy changed"); });
    await flush();
    expect(mocks.setDirty).toHaveBeenLastCalledWith(true);

    mocks.confirmLeave.mockResolvedValue(false);
    await act(async () => { tabButton("appearance").click(); });
    await flush();

    expect(mocks.confirmLeave).toHaveBeenCalledTimes(1);
    expect(tabButton("profile").getAttribute("aria-selected")).toBe("true");
    expect(host.querySelector('[data-guide="account-profile-card"]')).toBeTruthy();
  });

  test("typing a password reports dirty even though the profile form is clean", async () => {
    await act(async () => { root.render(<AccountSettingsPage />); });
    await flush();
    expect(mocks.setDirty).toHaveBeenLastCalledWith(false);

    await act(async () => { typeInto(host.querySelector('input[type="password"]'), "current-pw"); });
    await flush();

    expect(mocks.setDirty).toHaveBeenLastCalledWith(true);
  });

  test("cancelling the profile edit clears the dirty report", async () => {
    await act(async () => { root.render(<AccountSettingsPage />); });
    await flush();

    await act(async () => { buttonByText(host, "ProfileTab.edit").click(); });
    await act(async () => { typeInto(host.querySelectorAll("input")[0], "Amy changed"); });
    await flush();
    expect(mocks.setDirty).toHaveBeenLastCalledWith(true);

    await act(async () => { buttonByText(host, "ProfileTab.cancel").click(); });
    await flush();
    expect(mocks.setDirty).toHaveBeenLastCalledWith(false);
  });

  test("switching tabs with no edits succeeds when the guard allows leaving", async () => {
    await act(async () => { root.render(<AccountSettingsPage />); });
    await flush();
    expect(mocks.setDirty).toHaveBeenLastCalledWith(false);

    await act(async () => { tabButton("appearance").click(); });
    await flush();

    /* 頁面一律委託 confirmLeave，由守衛依 dirty 決定是否跳框：
       乾淨時守衛直接放行，切換照常完成 */
    expect(mocks.confirmLeave).toHaveBeenCalledTimes(1);
    expect(tabButton("appearance").getAttribute("aria-selected")).toBe("true");
  });
});
