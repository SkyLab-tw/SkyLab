// @vitest-environment happy-dom
import React, { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const disableTotp = vi.fn();
const deleteAccount = vi.fn();
const updateProfile = vi.fn();
const requestEmailChange = vi.fn();
const retrySession = vi.fn();
const updateUser = vi.fn();
const logout = vi.fn();
const defaultUser = {
  email: "amy@x.edu",
  full_name: "Amy",
  totp_enabled: true,
  totp_required: false,
  auth_source: "local",
  role: "student",
  is_superuser: false,
};
/* 用真正的 context 模擬 AuthContext：只有 context value 改變時子元件才會
   重繪（直接再 render 同一個元素會被跳過），Harness 靠它更新使用者。 */
const AuthMockContext = React.createContext({
  user: defaultUser,
  updateUser,
  logout,
  retrySession,
});

/* t 必須是穩定參考 */
const translation = { t: (key) => key, i18n: { language: "zh-TW" } };
vi.mock("react-i18next", async (original) => ({ ...await original(), useTranslation: () => translation }));
vi.mock("../../../contexts/AuthContext", () => ({
  useAuth: () => React.useContext(AuthMockContext),
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => ({ success: vi.fn(), error: vi.fn() }) }));
vi.mock("../../../services/account", () => ({
  AccountService: {
    disableTotp: (...args) => disableTotp(...args),
    delete: (...args) => deleteAccount(...args),
    update: (...args) => updateProfile(...args),
    requestEmailChange: (...args) => requestEmailChange(...args),
  },
}));
vi.mock("../../../components/TotpEnrollment/TotpEnrollment", () => ({ default: () => null }));
vi.mock("../../../components/FileDropzone/FileDropzone", () => ({ default: () => null }));
vi.mock("./AppearanceTab", () => ({ default: () => null }));

const { default: AccountSettingsPage } = await import("./AccountSettingsPage");

let host, root;
beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  updateProfile.mockResolvedValue(defaultUser);
  requestEmailChange.mockResolvedValue({});
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

/* 以 context 提供使用者，Harness.setUser 模擬 AuthContext 重抓後的更新，
   子元件會跟著 context value 重繪，本地狀態不重掛載。 */
function Harness() {
  const [user, setUser] = useState(defaultUser);
  Harness.setUser = (patch) => setUser((prev) => ({ ...prev, ...patch }));
  return (
    <AuthMockContext.Provider value={{ user, updateUser, logout, retrySession }}>
      <AccountSettingsPage />
    </AuthMockContext.Provider>
  );
}

const buttonByText = (scope, text) => [...scope.querySelectorAll("button")].find((b) => b.textContent.includes(text));
const dialog = () => document.body.querySelector("[role='dialog'], [role='alertdialog']");
const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function typeInto(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

it("opens the delete-account dialog in the shared Modal, gates the button on the confirm word and closes on Escape", async () => {
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "DangerZoneTab.deleteAccount").click());

  const box = dialog();
  expect(box).toBeTruthy();
  expect(box.getAttribute("role")).toBe("alertdialog");
  expect(box.getAttribute("aria-modal")).toBe("true");
  expect(document.getElementById(box.getAttribute("aria-labelledby")).textContent).toContain("DangerZoneTab.confirmTitle");
  const confirm = buttonByText(box, "DangerZoneTab.confirmDelete");
  expect(confirm.disabled).toBe(true);

  await act(async () => typeInto(box.querySelector("input"), "DangerZoneTab.confirmWord"));
  expect(buttonByText(dialog(), "DangerZoneTab.confirmDelete").disabled).toBe(false);

  await act(async () => window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" })));
  await act(async () => wait(200));
  expect(dialog()).toBeNull();

  /* 取消後重開：確認字已清空，按鈕回到停用 */
  await act(async () => buttonByText(host, "DangerZoneTab.deleteAccount").click());
  expect(dialog().querySelector("input").value).toBe("");
  expect(buttonByText(dialog(), "DangerZoneTab.confirmDelete").disabled).toBe(true);
});

it("closes the delete-account dialog when the backend refuses the deletion", async () => {
  deleteAccount.mockRejectedValue(new Error("無法刪除仍擁有已配置資源的使用者"));
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "DangerZoneTab.deleteAccount").click());

  const box = dialog();
  await act(async () => typeInto(box.querySelector("input"), "DangerZoneTab.confirmWord"));
  await act(async () => buttonByText(dialog(), "DangerZoneTab.confirmDelete").click());
  await act(async () => wait(200));

  expect(deleteAccount).toHaveBeenCalledTimes(1);
  expect(logout).not.toHaveBeenCalled();
  /* 被拒就收起確認框；再開時確認字已清空、按鈕回到停用 */
  expect(dialog()).toBeNull();
  await act(async () => buttonByText(host, "DangerZoneTab.deleteAccount").click());
  expect(dialog().querySelector("input").value).toBe("");
  expect(buttonByText(dialog(), "DangerZoneTab.confirmDelete").disabled).toBe(true);
});

it("submits the TOTP-disable form with the six digits and closes the dialog", async () => {
  disableTotp.mockResolvedValue({});
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "TwoFactorSection.disable").click());

  const form = dialog();
  expect(form.tagName).toBe("FORM");
  await act(async () => typeInto(form.querySelector("input"), "123 456"));
  await act(async () => buttonByText(form, "TwoFactorSection.confirmDisable").click());

  expect(disableTotp).toHaveBeenCalledWith("123456");
  expect(updateUser).toHaveBeenCalledWith({ totp_enabled: false });
  await act(async () => wait(200));
  expect(dialog()).toBeNull();
});

it("keeps the TOTP-disable dialog open on Escape while the request is in flight", async () => {
  let resolve;
  disableTotp.mockReturnValue(new Promise((r) => { resolve = r; }));
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "TwoFactorSection.disable").click());
  await act(async () => typeInto(dialog().querySelector("input"), "123456"));
  await act(async () => buttonByText(dialog(), "TwoFactorSection.confirmDisable").click());

  await act(async () => window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" })));
  await act(async () => wait(200));
  expect(dialog()).toBeTruthy();

  await act(async () => resolve({}));
  await act(async () => wait(200));
  expect(dialog()).toBeNull();
});

it("sends null instead of a whitespace-only name when saving the profile", async () => {
  updateProfile.mockResolvedValue({ ...defaultUser, full_name: null });
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "ProfileTab.edit").click());
  await act(async () => typeInto(host.querySelectorAll("input")[0], "   "));
  await act(async () => buttonByText(host, "ProfileTab.save").click());
  await act(async () => wait(200));

  expect(updateProfile).toHaveBeenCalledWith({ full_name: null });
  expect(requestEmailChange).not.toHaveBeenCalled();
});

it("does not send a profile update when the trimmed name matches the current name", async () => {
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "ProfileTab.edit").click());
  await act(async () => typeInto(host.querySelectorAll("input")[0], "  Amy  "));
  await act(async () => buttonByText(host, "ProfileTab.save").click());
  await act(async () => wait(200));

  expect(updateProfile).not.toHaveBeenCalled();
});

it("clears the pending-email notice when the window regains focus after verification", async () => {
  const card = () => host.querySelector('[data-guide="account-profile-card"]');
  await act(async () => root.render(<Harness />));
  await act(async () => buttonByText(host, "ProfileTab.edit").click());
  await act(async () => typeInto(card().querySelectorAll("input")[1], "new@x.edu"));
  /* 改 Email 要先驗目前的密碼與驗證碼（預設使用者已啟用兩步驟驗證） */
  await act(async () => typeInto(card().querySelector('input[autocomplete="current-password"]'), "secret"));
  await act(async () => typeInto(card().querySelector('input[autocomplete="one-time-code"]'), "123456"));
  await act(async () => buttonByText(host, "ProfileTab.save").click());
  await act(async () => wait(200));

  expect(requestEmailChange).toHaveBeenCalledWith({
    email: "new@x.edu",
    currentPassword: "secret",
    totpCode: "123456",
  });
  expect(host.textContent).toContain("ProfileTab.emailPending");

  await act(async () => window.dispatchEvent(new Event("focus")));
  expect(retrySession).toHaveBeenCalled();

  await act(async () => Harness.setUser({ email: "new@x.edu" }));
  expect(host.textContent).not.toContain("ProfileTab.emailPending");
  expect(host.textContent).toContain("new@x.edu");
});

it("only accepts https or site-relative avatar URLs", async () => {
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "ProfileTab.edit").click());

  const avatarInput = host.querySelectorAll("input")[2];
  /* 預設使用者沒有頭像，值沒改過時不驗證；先輸入一個值再檢查 pattern */
  await act(async () => typeInto(avatarInput, "https://example.com/avatar.png"));
  expect(avatarInput.getAttribute("pattern")).toBe("https://.+|/.*");
  expect(host.textContent).toContain("ProfileTab.avatarUrlHint");
});

it("keeps an already-saved http avatar editable until the URL changes", async () => {
  await act(async () => root.render(<Harness />));
  await act(async () => Harness.setUser({ avatar_url: "http://img.example.com/me.png" }));
  await act(async () => buttonByText(host, "ProfileTab.edit").click());

  const avatarInput = host.querySelectorAll("input")[2];
  expect(avatarInput.getAttribute("pattern")).toBeNull();
  expect(avatarInput.checkValidity()).toBe(true);

  await act(async () => typeInto(avatarInput, "http://img.example.com/other.png"));
  expect(avatarInput.checkValidity()).toBe(false);
});

it("refocuses the code field after a rejected TOTP-disable attempt", async () => {
  let rejectDisable;
  disableTotp.mockReturnValue(new Promise((_, reject) => { rejectDisable = reject; }));
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "TwoFactorSection.disable").click());
  await act(async () => typeInto(dialog().querySelector("input"), "123456"));
  await act(async () => buttonByText(dialog(), "TwoFactorSection.confirmDisable").click());

  /* 請求進行中輸入框已重繪成 disabled，焦點先離開它 */
  expect(dialog().querySelector("input").disabled).toBe(true);
  dialog().querySelector("input").blur();
  if (document.activeElement === dialog().querySelector("input")) {
    /* happy-dom 對 disabled 元素呼叫 blur() 不移焦點，改讓 body 取得焦點模擬焦點流失 */
    document.body.focus();
  }
  expect(document.activeElement).not.toBe(dialog().querySelector("input"));

  await act(async () => { rejectDisable(new Error("bad code")); });
  await act(async () => wait(200));

  expect(dialog()).toBeTruthy();
  expect(dialog().querySelector("input").value).toBe("");
  expect(document.activeElement).toBe(dialog().querySelector("input"));
});

it("hides the password form for LDAP accounts and keeps it, with a hint, for Google accounts", async () => {
  await act(async () => root.render(<Harness />));
  await act(async () => Harness.setUser({ auth_source: "ldap" }));
  expect(host.textContent).toContain("PasswordTab.passwordManaged");
  expect(host.textContent).not.toContain("PasswordTab.currentLabel");

  await act(async () => Harness.setUser({ auth_source: "google" }));
  expect(host.textContent).toContain("PasswordTab.currentLabel");
  expect(host.textContent).toContain("PasswordTab.googleHint");
});

it("disables delete-account for administrators", async () => {
  await act(async () => root.render(<Harness />));
  await act(async () => Harness.setUser({ role: "admin", is_superuser: true }));

  expect(buttonByText(host, "DangerZoneTab.deleteAccount").disabled).toBe(true);
  expect(host.textContent).toContain("DangerZoneTab.adminCannotDelete");
});

it("shows credential fields when the email changes and blocks saving without them", async () => {
  /* 個資卡與下方的改密碼卡都有目前密碼欄位，查詢限定在個資卡內 */
  const card = () => host.querySelector('[data-guide="account-profile-card"]');
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "ProfileTab.edit").click());
  expect(card().querySelector('input[autocomplete="current-password"]')).toBeNull();

  await act(async () => typeInto(card().querySelectorAll("input")[1], "new@x.edu"));
  const passwordInput = card().querySelector('input[autocomplete="current-password"]');
  const codeInput = card().querySelector('input[autocomplete="one-time-code"]');
  expect(passwordInput).toBeTruthy();
  expect(codeInput).toBeTruthy();

  /* 密碼與驗證碼都沒填：不送出，密碼欄位標紅 */
  await act(async () => buttonByText(host, "ProfileTab.save").click());
  expect(requestEmailChange).not.toHaveBeenCalled();
  expect(passwordInput.className).toContain("fieldInvalid");

  /* 只填密碼：驗證碼沒填仍不送出，驗證碼欄位標紅 */
  await act(async () => typeInto(passwordInput, "secret"));
  await act(async () => buttonByText(host, "ProfileTab.save").click());
  expect(requestEmailChange).not.toHaveBeenCalled();
  expect(codeInput.className).toContain("fieldInvalid");

  /* 驗證碼帶空白也照收，送出時只留數字 */
  await act(async () => typeInto(codeInput, "123 456"));
  await act(async () => buttonByText(host, "ProfileTab.save").click());
  await act(async () => wait(200));
  expect(requestEmailChange).toHaveBeenCalledWith({
    email: "new@x.edu",
    currentPassword: "secret",
    totpCode: "123456",
  });
});

it("keeps the new email and clears the credentials when the backend rejects the email change", async () => {
  const card = () => host.querySelector('[data-guide="account-profile-card"]');
  requestEmailChange.mockRejectedValue(new Error("密碼錯誤"));
  await act(async () => root.render(<AccountSettingsPage />));
  await act(async () => buttonByText(host, "ProfileTab.edit").click());
  await act(async () => typeInto(card().querySelectorAll("input")[1], "new@x.edu"));
  await act(async () => typeInto(card().querySelector('input[autocomplete="current-password"]'), "wrong"));
  await act(async () => typeInto(card().querySelector('input[autocomplete="one-time-code"]'), "123456"));
  await act(async () => buttonByText(host, "ProfileTab.save").click());
  await act(async () => wait(200));

  expect(requestEmailChange).toHaveBeenCalledTimes(1);
  /* 錯誤留在表單上、新的 Email 還在、密碼與驗證碼已清掉、仍停在編輯中 */
  expect(host.textContent).toContain("密碼錯誤");
  expect(card().querySelectorAll("input")[1].value).toBe("new@x.edu");
  expect(card().querySelector('input[autocomplete="current-password"]').value).toBe("");
  expect(card().querySelector('input[autocomplete="one-time-code"]').value).toBe("");
  expect(buttonByText(host, "ProfileTab.save")).toBeTruthy();
});

it("does not ask for a verification code when two-factor authentication is off", async () => {
  const card = () => host.querySelector('[data-guide="account-profile-card"]');
  await act(async () => root.render(<Harness />));
  await act(async () => Harness.setUser({ totp_enabled: false }));
  await act(async () => buttonByText(host, "ProfileTab.edit").click());
  await act(async () => typeInto(card().querySelectorAll("input")[1], "new@x.edu"));

  expect(card().querySelector('input[autocomplete="current-password"]')).toBeTruthy();
  expect(card().querySelector('input[autocomplete="one-time-code"]')).toBeNull();

  await act(async () => typeInto(card().querySelector('input[autocomplete="current-password"]'), "secret"));
  await act(async () => buttonByText(host, "ProfileTab.save").click());
  await act(async () => wait(200));

  expect(requestEmailChange).toHaveBeenCalledWith({
    email: "new@x.edu",
    currentPassword: "secret",
    totpCode: undefined,
  });
});

it("does not show email-change credentials for sign-in-service accounts", async () => {
  await act(async () => root.render(<Harness />));
  await act(async () => Harness.setUser({ auth_source: "google" }));
  await act(async () => buttonByText(host, "ProfileTab.edit").click());

  expect(host.textContent).not.toContain("ProfileTab.emailChangePasswordLabel");
  expect(host.textContent).not.toContain("ProfileTab.emailChangeCodeLabel");
});
