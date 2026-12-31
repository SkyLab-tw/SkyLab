// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  user: null,
  createAdmin: vi.fn(),
  apiPostForm: vi.fn(),
  getLoginMethods: vi.fn(),
  loginTotp: vi.fn(),
  setTokens: vi.fn(),
  getAccessToken: vi.fn(),
  toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn() },
}));

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock("../../services/setup", () => ({
  SetupService: { createAdmin: mocks.createAdmin },
}));
vi.mock("../../services/api", () => ({
  apiPostForm: mocks.apiPostForm,
}));
vi.mock("../../services/auth", () => ({
  AuthStorage: {
    setTokens: mocks.setTokens,
    getAccessToken: mocks.getAccessToken,
  },
  getLoginMethods: mocks.getLoginMethods,
  loginTotp: mocks.loginTotp,
  turnstileHeaders: (token) => (token ? { "X-Turnstile-Token": token } : {}),
}));
vi.mock("../../contexts/AuthContext", () => ({
  useAuth: () => ({ user: mocks.user }),
}));
vi.mock("../../components/Turnstile/Turnstile", async () => {
  const { createElement } = await import("react");
  return {
    default: ({ onToken }) =>
      createElement(
        "button",
        {
          type: "button",
          "data-testid": "turnstile",
          onClick: () => onToken("turnstile-token-123"),
        },
        "Turnstile",
      ),
  };
});
vi.mock("../../hooks/useToast", () => ({ useToast: () => mocks.toast }));

import { AdminStep } from "./SetupPage";

let container;
let root;

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.resetAllMocks();
  mocks.user = null;
  mocks.getAccessToken.mockReturnValue(null);
  mocks.getLoginMethods.mockResolvedValue({ turnstile_site_key: "" });
  mocks.createAdmin.mockResolvedValue({
    email: "admin@example.edu",
    full_name: null,
    created: true,
    default_admin_disabled: false,
  });
  mocks.apiPostForm.mockResolvedValue({ access_token: "access", refresh_token: "refresh" });
  mocks.loginTotp.mockResolvedValue({ access_token: "access", refresh_token: "refresh" });
  container = document.createElement("div");
  document.body.appendChild(container);
  root = createRoot(container);
});

afterEach(() => {
  act(() => root.unmount());
  container.remove();
});

function typeInto(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  act(() => {
    setter.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function renderStep(props) {
  await act(async () => {
    root.render(<AdminStep onBack={vi.fn()} onNext={vi.fn()} {...props} />);
  });
}

async function submitForm() {
  await act(async () => {
    container.querySelector("form").dispatchEvent(
      new Event("submit", { bubbles: true, cancelable: true }),
    );
  });
}

function buttonByText(text) {
  return [...container.querySelectorAll("button")].find((button) =>
    button.textContent.includes(text),
  );
}

function fillCreateForm() {
  typeInto(container.querySelector('input[type="email"]'), "admin@example.edu");
  const passwords = [...container.querySelectorAll('input[type="password"]')];
  typeInto(passwords[0], "Str0ng!Passw0rd");
  typeInto(passwords[1], "Str0ng!Passw0rd");
}

describe("AdminStep 建立管理員後先取得登入 token", () => {
  test("createAdmin 成功後以剛建帳號登入並存 token，再往下一步", async () => {
    const onSaved = vi.fn();
    await renderStep({ alreadyDone: false, onSaved });

    fillCreateForm();
    await submitForm();

    expect(mocks.createAdmin).toHaveBeenCalledTimes(1);
    expect(mocks.apiPostForm).toHaveBeenCalledWith(
      "/api/v1/login/access-token",
      { username: "admin@example.edu", password: "Str0ng!Passw0rd" },
      { headers: {} },
    );
    expect(mocks.setTokens).toHaveBeenCalledWith({
      access_token: "access",
      refresh_token: "refresh",
    });
    expect(onSaved).toHaveBeenCalledWith({
      email: "admin@example.edu",
      password: "Str0ng!Passw0rd",
    });
  });

  test("自動登入失敗後切到登入表單，再次登入不會再呼叫 createAdmin", async () => {
    mocks.apiPostForm
      .mockRejectedValueOnce({ status: 401, message: "bad credentials" })
      .mockResolvedValueOnce({ access_token: "access", refresh_token: "refresh" });
    const onSaved = vi.fn();
    await renderStep({ alreadyDone: false, onSaved });

    fillCreateForm();
    await submitForm();

    expect(onSaved).not.toHaveBeenCalled();
    expect(container.textContent).toContain("SetupPage.adminLoginFailed");
    expect(container.textContent).toContain("SetupPage.adminLoginTitle");
    // 登入表單只剩一欄密碼，且信箱已帶入剛建好的帳號
    expect(container.querySelectorAll('input[type="password"]').length).toBe(1);
    expect(container.querySelector('input[type="email"]').value).toBe("admin@example.edu");

    typeInto(container.querySelector('input[type="password"]'), "Str0ng!Passw0rd");
    await submitForm();

    expect(mocks.createAdmin).toHaveBeenCalledTimes(1);
    expect(mocks.apiPostForm).toHaveBeenCalledTimes(2);
    expect(mocks.setTokens).toHaveBeenCalledWith({
      access_token: "access",
      refresh_token: "refresh",
    });
    expect(onSaved).toHaveBeenCalledWith({
      email: "admin@example.edu",
      password: "Str0ng!Passw0rd",
    });
  });

  test("回 totp_required 時出現驗證碼步驟，驗證通過後往下一步", async () => {
    mocks.apiPostForm.mockResolvedValueOnce({
      totp_required: true,
      totp_token: "challenge",
    });
    const onSaved = vi.fn();
    await renderStep({ alreadyDone: false, onSaved });

    fillCreateForm();
    await submitForm();

    expect(onSaved).not.toHaveBeenCalled();
    expect(container.textContent).toContain("LoginPage.totpTitle");
    const codeInput = container.querySelector('input[inputmode="numeric"]');
    expect(codeInput).toBeTruthy();

    typeInto(codeInput, "123456");
    await submitForm();

    expect(mocks.loginTotp).toHaveBeenCalledWith("challenge", "123456");
    expect(onSaved).toHaveBeenCalledWith({
      email: "admin@example.edu",
      password: "Str0ng!Passw0rd",
    });
  });

  test("TOTP 挑戰後按返回登入回到登入表單，再登入不會重建管理員", async () => {
    mocks.apiPostForm.mockResolvedValueOnce({
      totp_required: true,
      totp_token: "challenge",
    });
    const onSaved = vi.fn();
    await renderStep({ alreadyDone: false, onSaved });

    fillCreateForm();
    await submitForm();

    expect(container.textContent).toContain("LoginPage.totpTitle");
    act(() => {
      buttonByText("LoginPage.backToLogin").click();
    });

    expect(container.textContent).toContain("SetupPage.adminLoginTitle");
    expect(container.querySelector('input[type="email"]').value).toBe(
      "admin@example.edu",
    );
    expect(container.querySelectorAll('input[type="password"]').length).toBe(1);

    typeInto(container.querySelector('input[type="password"]'), "Str0ng!Passw0rd");
    await submitForm();

    expect(mocks.createAdmin).toHaveBeenCalledTimes(1);
    expect(mocks.apiPostForm).toHaveBeenCalledTimes(2);
    expect(onSaved).toHaveBeenCalledWith({
      email: "admin@example.edu",
      password: "Str0ng!Passw0rd",
    });
  });
});

describe("AdminStep 管理員已建立但沒有登入身分", () => {
  test("alreadyDone 且無 token 時顯示登入表單而不是下一步", async () => {
    const onNext = vi.fn();
    await renderStep({ alreadyDone: true, onNext });

    expect(container.textContent).toContain("SetupPage.adminLoginTitle");
    expect(container.textContent).not.toContain("SetupPage.next");
    expect(container.textContent).not.toContain("SetupPage.adminReconfigure");
  });

  test("登入成功會存 token 並往下", async () => {
    const onSaved = vi.fn();
    await renderStep({ alreadyDone: true, onSaved });

    typeInto(container.querySelector('input[type="email"]'), "admin@example.edu");
    typeInto(container.querySelector('input[type="password"]'), "Str0ng!Passw0rd");
    await submitForm();

    expect(mocks.apiPostForm).toHaveBeenCalledWith(
      "/api/v1/login/access-token",
      { username: "admin@example.edu", password: "Str0ng!Passw0rd" },
      { headers: {} },
    );
    expect(mocks.setTokens).toHaveBeenCalledWith({
      access_token: "access",
      refresh_token: "refresh",
    });
    expect(onSaved).toHaveBeenCalledWith({
      email: "admin@example.edu",
      password: "Str0ng!Passw0rd",
    });
  });

  test("已經有 token 時顯示已完成畫面，點下一步往下", async () => {
    mocks.getAccessToken.mockReturnValue("access");
    const onNext = vi.fn();
    await renderStep({ alreadyDone: true, onNext });

    expect(container.textContent).not.toContain("SetupPage.adminLoginTitle");
    expect(container.textContent).toContain("SetupPage.adminDoneNotice");
    expect(container.textContent).not.toContain("SetupPage.adminReconfigure");

    act(() => {
      buttonByText("SetupPage.next").click();
    });
    expect(onNext).toHaveBeenCalledTimes(1);
  });

  test("有 Turnstile token 時登入請求帶 X-Turnstile-Token 標頭", async () => {
    mocks.getLoginMethods.mockResolvedValue({ turnstile_site_key: "site-key" });
    const onSaved = vi.fn();
    await renderStep({ alreadyDone: true, onSaved });

    typeInto(container.querySelector('input[type="email"]'), "admin@example.edu");
    typeInto(container.querySelector('input[type="password"]'), "Str0ng!Passw0rd");
    act(() => {
      container.querySelector('[data-testid="turnstile"]').click();
    });
    await submitForm();

    expect(mocks.apiPostForm).toHaveBeenCalledWith(
      "/api/v1/login/access-token",
      { username: "admin@example.edu", password: "Str0ng!Passw0rd" },
      { headers: { "X-Turnstile-Token": "turnstile-token-123" } },
    );
    expect(onSaved).toHaveBeenCalledTimes(1);
  });
});
