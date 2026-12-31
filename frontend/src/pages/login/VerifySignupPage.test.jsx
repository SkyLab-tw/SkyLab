// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  confirmSignup: vi.fn(),
}));

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../services/account", () => ({
  AccountService: { confirmSignup: mocks.confirmSignup },
}));
vi.mock("./PageShell", () => ({
  default: ({ children }) => <div>{children}</div>,
}));
vi.mock("../../components/PasswordRules/PasswordRules", () => ({ default: () => null }));
vi.mock("./views/PasswordField", () => ({
  default: ({ id, value, onChange, disabled }) => (
    <input id={id} value={value} disabled={disabled} onChange={onChange} />
  ),
}));

import VerifySignupPage from "./VerifySignupPage";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

function typeInto(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

async function setPasswords(password, confirm) {
  const [first, second] = host.querySelectorAll("input");
  await act(async () => typeInto(first, password));
  await act(async () => typeInto(second, confirm));
}

const STRONG = "Abcdef1!";

async function renderAt(url) {
  window.history.replaceState(null, "", url);
  await act(async () => root.render(<VerifySignupPage />));
}

test("pasting a new link in the same tab replaces the token and clears the inputs", async () => {
  mocks.confirmSignup.mockRejectedValue({ status: 400, message: "expired" });
  await renderAt("/verify-signup#token=old");
  await setPasswords(STRONG, STRONG);
  await act(async () => host.querySelector("form").requestSubmit());
  expect(mocks.confirmSignup).toHaveBeenCalledWith("old", STRONG);
  expect(host.querySelector("[role='alert']")).not.toBeNull();

  /* 同一個分頁把新連結貼進網址列：只做錨點跳轉，元件不會重新掛載 */
  window.location.hash = "token=new";
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(window.location.hash).toBe("");
  expect(host.querySelector("[role='alert']")).toBeNull();
  expect(host.querySelectorAll("input")[0].value).toBe("");
  expect(host.querySelectorAll("input")[1].value).toBe("");

  mocks.confirmSignup.mockResolvedValue({ message: "ok" });
  await setPasswords(STRONG, STRONG);
  await act(async () => host.querySelector("form").requestSubmit());
  expect(mocks.confirmSignup).toHaveBeenLastCalledWith("new", STRONG);
});

test("re-dispatching the same token does not clear what was typed", async () => {
  await renderAt("/verify-signup#token=same");
  await setPasswords(STRONG, STRONG);

  window.location.hash = "token=same";
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });

  expect(host.querySelectorAll("input")[0].value).toBe(STRONG);
});
