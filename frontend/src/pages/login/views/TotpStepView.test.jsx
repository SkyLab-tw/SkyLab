// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import TotpStepView from "./TotpStepView";

const auth = vi.hoisted(() => ({ totpLogin: vi.fn() }));

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => auth }));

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

test("驗證碼錯誤後輸入框清空、重新啟用並拿回焦點", async () => {
  auth.totpLogin.mockRejectedValueOnce(new Error("驗證碼錯誤"));
  await act(async () => root.render(<TotpStepView totpToken="challenge" onBack={vi.fn()} />));

  const input = host.querySelector("#totp-code");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, "123456");
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  // 送出前先把焦點移開，確認失敗後是元件把焦點送回來
  input.blur();
  expect(document.activeElement).not.toBe(input);

  await act(async () => {
    host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await act(async () => {});

  expect(auth.totpLogin).toHaveBeenCalledExactlyOnceWith("challenge", "123456");
  expect(host.textContent).toContain("驗證碼錯誤");
  expect(input.value).toBe("");
  expect(input.disabled).toBe(false);
  expect(document.activeElement).toBe(input);
});
