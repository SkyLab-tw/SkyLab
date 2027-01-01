// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import RegistrationSettingsDialog from "./RegistrationSettingsDialog";
import { flush } from "../../../testUtils";

vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: (key) => key }),
}));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({
  useConfirm: () => vi.fn().mockResolvedValue(true),
}));

let root;
let host;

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

function saveButton() {
  return dialog().querySelector("button[type='submit']");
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
});
