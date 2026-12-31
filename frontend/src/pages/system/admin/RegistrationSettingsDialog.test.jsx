// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import RegistrationSettingsDialog from "./RegistrationSettingsDialog";

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({
  useConfirm: () => vi.fn().mockResolvedValue(true),
}));

let root;
let host;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function render(policy, onSave) {
  await act(async () => {
    root.render(
      <RegistrationSettingsDialog policy={policy} saving={false} onClose={() => {}} onSave={onSave} />,
    );
  });
  await flush();
}

function dialog() {
  return document.body.querySelector("[role='dialog']");
}

function policyCheckbox(key) {
  const label = [...dialog().querySelectorAll("label")].find((el) => el.textContent.includes(key));
  return label?.querySelector("input[type='checkbox']") ?? null;
}

function domainInput() {
  return dialog().querySelector("#admin-student-email-domain");
}

function saveButton() {
  return dialog().querySelector("button[type='submit']");
}

function setInputValue(input, value) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  document.body.innerHTML = "";
});

describe("RegistrationSettingsDialog", () => {
  test("only sends the fields that changed from the opening snapshot", async () => {
    const onSave = vi.fn();
    await render(
      {
        signup_enabled: true,
        approval_required: false,
        google_signup_enabled: false,
        student_email_domain: "old.edu.tw",
      },
      onSave,
    );

    await act(async () => { setInputValue(domainInput(), "new.edu.tw"); });
    await act(async () => { saveButton().click(); });
    await flush();

    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSave).toHaveBeenCalledWith({ student_email_domain: "new.edu.tw" });
  });

  test("only sends the toggled switch, not the untouched switches", async () => {
    const onSave = vi.fn();
    await render(
      {
        signup_enabled: true,
        approval_required: false,
        google_signup_enabled: false,
        student_email_domain: "old.edu.tw",
      },
      onSave,
    );

    await act(async () => { policyCheckbox("AdminPage.googleSignupEnabled").click(); });
    await act(async () => { saveButton().click(); });
    await flush();

    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSave).toHaveBeenCalledWith({ google_signup_enabled: true });
  });

  test("sends a cleared domain as null and nothing else", async () => {
    const onSave = vi.fn();
    await render(
      {
        signup_enabled: false,
        approval_required: false,
        google_signup_enabled: true,
        student_email_domain: "old.edu.tw",
      },
      onSave,
    );

    await act(async () => { setInputValue(domainInput(), "  "); });
    await act(async () => { saveButton().click(); });
    await flush();

    expect(onSave).toHaveBeenCalledTimes(1);
    expect(onSave).toHaveBeenCalledWith({ student_email_domain: null });
  });
});
