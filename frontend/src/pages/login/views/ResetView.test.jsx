// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import ResetView from "./ResetView";
import { AccountService } from "../../../services/account";

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../../services/account", () => ({
  AccountService: {
    resetPassword: vi.fn(),
    requestPasswordRecovery: vi.fn(),
  },
}));

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  vi.clearAllMocks();
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function setInput(input, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function submitForm(form) {
  await act(async () => {
    form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await act(async () => {});
}

test("返回按鈕呼叫 onDone，清掉 token 回登入", async () => {
  const onDone = vi.fn();
  await act(async () => root.render(<ResetView token="tok" onDone={onDone} />));
  const back = [...host.querySelectorAll("button")].find((node) =>
    node.textContent.includes("LoginPage.backToLogin"),
  );
  expect(back).toBeTruthy();
  await act(async () => back.click());
  expect(onDone).toHaveBeenCalledTimes(1);
});

test("重設失敗後出現重新寄送重設連結的表單，可直接重新申請", async () => {
  const rejected = new Error("無效的 token");
  rejected.status = 400;
  AccountService.resetPassword.mockRejectedValueOnce(rejected);
  AccountService.requestPasswordRecovery.mockResolvedValueOnce({});
  const onDone = vi.fn();
  await act(async () => root.render(<ResetView token="expired" onDone={onDone} />));

  await setInput(host.querySelector("#reset-password"), "Strong1!pass");
  await setInput(host.querySelector("#reset-confirm"), "Strong1!pass");
  await submitForm(host.querySelector("form"));

  expect(host.textContent).toContain("無效的 token");
  const requestForm = host.querySelector("#reset-request-email")?.closest("form");
  expect(requestForm).not.toBeNull();
  expect(requestForm.textContent).toContain("LoginPage.requestNewResetLink");

  await setInput(host.querySelector("#reset-request-email"), "user@example.com");
  await submitForm(requestForm);
  expect(AccountService.requestPasswordRecovery).toHaveBeenCalledExactlyOnceWith("user@example.com");
  expect(host.textContent).toContain("LoginPage.resetLinkSent");
});

test("兩次密碼不一致時只顯示不一致錯誤，不出現重新寄送重設連結的表單", async () => {
  await act(async () => root.render(<ResetView token="valid" onDone={vi.fn()} />));

  await setInput(host.querySelector("#reset-password"), "Strong1!pass");
  await setInput(host.querySelector("#reset-confirm"), "Strong1!passX");
  await submitForm(host.querySelector("form"));

  expect(host.textContent).toContain("LoginPage.passwordMismatch");
  expect(host.querySelector("#reset-request-email")).toBeNull();
  expect(AccountService.resetPassword).not.toHaveBeenCalled();
});
