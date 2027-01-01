// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

const account = vi.hoisted(() => ({ setupTotp: vi.fn(), confirmTotp: vi.fn() }));
const toastMock = vi.hoisted(() => ({ error: vi.fn() }));

vi.mock("react-i18next", () => ({ useTranslation: () => ({ t: (key) => key }) }));
vi.mock("../../services/account", () => ({ AccountService: account }));
vi.mock("../../hooks/useToast", () => ({ useToast: () => toastMock }));
vi.mock("qrcode", () => ({ default: { toDataURL: vi.fn(async () => "data:image/png;base64,AA==") } }));

import TotpEnrollment from "./TotpEnrollment";

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

let host;
let root;

beforeEach(() => {
  account.setupTotp.mockReset();
  account.confirmTotp.mockReset();
  toastMock.error.mockReset();
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn().mockResolvedValue(undefined) },
  });
  account.setupTotp.mockResolvedValue({
    secret: "ABCDEFGHIJKLMNOP",
    otpauth_uri: "otpauth://totp/x",
    account: "a@b.c",
    issuer: "SkyLab",
  });
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  document.body.innerHTML = "";
});

function typeInto(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

test("after a rejected code the cleared input gets focus back", async () => {
  account.confirmTotp.mockRejectedValue(new Error("invalid"));
  await act(async () => root.render(<TotpEnrollment onConfirmed={() => {}} />));

  const input = document.querySelector("input[autocomplete='one-time-code']");
  await act(async () => typeInto(input, "123456"));
  input.blur();
  expect(document.activeElement).not.toBe(input);

  await act(async () => document.querySelector("form").requestSubmit());

  expect(account.confirmTotp).toHaveBeenCalledWith("123456");
  expect(input.disabled).toBe(false);
  expect(input.value).toBe("");
  expect(document.activeElement).toBe(input);
});

async function renderWithSecret() {
  await act(async () => root.render(<TotpEnrollment onConfirmed={() => {}} />));
  return document.querySelector('button[aria-label="TotpEnrollment.copy"]');
}

test("copying the key writes the ungrouped secret to the clipboard", async () => {
  const copyButton = await renderWithSecret();
  await act(async () => copyButton.click());
  expect(navigator.clipboard.writeText).toHaveBeenCalledWith("ABCDEFGHIJKLMNOP");
  expect(toastMock.error).not.toHaveBeenCalled();
});

test("when the clipboard is unavailable, copying reports failure and selects the key", async () => {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
  /* 舊式複製也失敗時才算複製失敗，不能只靠測試環境沒有 execCommand */
  document.execCommand = vi.fn(() => false);
  try {
    const copyButton = await renderWithSecret();
    await act(async () => copyButton.click());
    expect(toastMock.error).toHaveBeenCalledWith("TotpEnrollment.copyFailed");
    expect(window.getSelection().toString()).toBe("ABCD EFGH IJKL MNOP");
  } finally {
    delete document.execCommand;
  }
});

test("without a Clipboard API, copying the key succeeds through the legacy copy", async () => {
  Object.defineProperty(navigator, "clipboard", { configurable: true, value: undefined });
  let copiedValue;
  document.execCommand = vi.fn((command) => {
    expect(command).toBe("copy");
    copiedValue = document.querySelector("textarea")?.value;
    return true;
  });
  try {
    const copyButton = await renderWithSecret();
    await act(async () => copyButton.click());
    expect(copiedValue).toBe("ABCDEFGHIJKLMNOP");
    expect(toastMock.error).not.toHaveBeenCalled();
  } finally {
    delete document.execCommand;
  }
});

function renderWithPendingSetup(props = {}) {
  let resolveSetup;
  account.setupTotp.mockReturnValueOnce(
    new Promise((resolve) => {
      resolveSetup = resolve;
    }),
  );
  return { resolveSetup, render: () => root.render(<TotpEnrollment onConfirmed={() => {}} {...props} />) };
}

const PENDING_SETUP = {
  secret: "ABCDEFGHIJKLMNOP",
  otpauth_uri: "otpauth://totp/x",
  account: "a@b.c",
  issuer: "SkyLab",
};

test("when the key arrives the code input is focused without scrolling the page", async () => {
  const { resolveSetup, render } = renderWithPendingSetup();
  await act(async () => render());
  const input = document.querySelector("input[autocomplete='one-time-code']");
  const focusSpy = vi.spyOn(input, "focus");
  await act(async () => resolveSetup(PENDING_SETUP));
  expect(document.activeElement).toBe(input);
  expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true });
});

test("with autoFocus off, the arriving key does not steal focus", async () => {
  const { resolveSetup, render } = renderWithPendingSetup({ autoFocus: false });
  await act(async () => render());
  const input = document.querySelector("input[autocomplete='one-time-code']");
  const focusSpy = vi.spyOn(input, "focus");
  await act(async () => resolveSetup(PENDING_SETUP));
  expect(document.activeElement).not.toBe(input);
  expect(focusSpy).not.toHaveBeenCalled();
});
