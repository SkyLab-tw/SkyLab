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
  auth.totpLogin.mockImplementationOnce(
    () => new Promise((_, reject) => setTimeout(() => reject(new Error("驗證碼錯誤")), 20)),
  );
  await act(async () => root.render(<TotpStepView totpToken="challenge" onBack={vi.fn()} />));

  const input = host.querySelector("#totp-code");
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, "123456");
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  // 送出前先把焦點移開，確認失敗後是元件把焦點送回來
  input.blur();
  expect(document.activeElement).not.toBe(input);

  // 記錄每次聚焦當下輸入框是否停用：停用時 focus() 沒有作用，
  // 只有等重新啟用後聚焦才算真的拿回焦點
  const focusStates = [];
  const realFocus = input.focus.bind(input);
  input.focus = (...args) => {
    focusStates.push(input.disabled);
    if (!input.disabled) realFocus(...args);
  };

  // 不包 act 送出，讓 React 以非同步排程重繪，才測得到停用狀態下聚焦無效
  globalThis.IS_REACT_ACT_ENVIRONMENT = false;
  try {
    host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    await vi.waitFor(() => expect(host.textContent).toContain("驗證碼錯誤"));
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(auth.totpLogin).toHaveBeenCalledExactlyOnceWith("challenge", "123456");
    expect(host.textContent).toContain("驗證碼錯誤");
    expect(input.value).toBe("");
    expect(input.disabled).toBe(false);
    expect(document.activeElement).toBe(input);
    expect(focusStates).toEqual([false]);
  } finally {
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  }
});
