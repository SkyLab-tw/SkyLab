// @vitest-environment happy-dom
/*
 * LDAP 存檔只送有變更的欄位；儲存期間欄位停用，不會被回應蓋掉途中輸入；
 * 逾時清空、啟用時過濾範本或 Email 屬性為空時，儲存與測試連線都要先擋下。
 */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  update: vi.fn(),
  test: vi.fn(),
  t: (key) => key,
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/ldapConfig", () => ({
  LdapConfigService: { get: mocks.get, update: mocks.update, test: mocks.test },
}));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({ useUnsavedChangesGuard: () => {} }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));

const { default: LdapPage } = await import("./LdapPage");

const CONFIG = {
  enabled: true,
  server_uri: "ldaps://old.example.edu",
  use_starttls: false,
  bind_dn: "cn=svc",
  bind_password_set: true,
  user_search_base: "ou=people",
  user_filter_template: "(uid={username})",
  email_attribute: "mail",
  name_attribute: "cn",
  teacher_group_dn: "",
  admin_group_dn: "",
  auto_create_users: true,
  connect_timeout_seconds: 5,
};

let host;
let root;

beforeEach(() => {
  vi.resetAllMocks();
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  mocks.get.mockResolvedValue({ ...CONFIG });
  mocks.update.mockImplementation(async (payload) => ({ ...CONFIG, ...payload }));
  mocks.test.mockResolvedValue({ ok: true, message: "" });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
});

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 10; i += 1) await Promise.resolve();
  });
}

async function renderPage() {
  await act(async () => root.render(withQueryClient(<LdapPage />)));
  await flush();
  await flush();
}

function inputByLabel(text) {
  const label = [...host.querySelectorAll("label")].find((el) => el.textContent.includes(text));
  return label?.querySelector("input") ?? null;
}

async function typeInto(input, value) {
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, value);
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function submit() {
  await act(async () => {
    host.querySelector("form").dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
  });
  await flush();
}

test("saving only sends the changed field and disables fields while the request is in flight", async () => {
  let resolveUpdate;
  mocks.update.mockImplementation(() => new Promise((resolve) => { resolveUpdate = resolve; }));
  await renderPage();

  const serverUri = inputByLabel("LdapTab.serverUri");
  await typeInto(serverUri, "ldaps://new.example.edu");
  await submit();

  expect(mocks.update).toHaveBeenCalledTimes(1);
  expect(mocks.update.mock.calls[0][0]).toEqual({ server_uri: "ldaps://new.example.edu" });
  expect(serverUri.disabled).toBe(true);

  resolveUpdate({ ...CONFIG, server_uri: "ldaps://new.example.edu" });
  await flush();

  expect(inputByLabel("LdapTab.serverUri").disabled).toBe(false);
  expect(inputByLabel("LdapTab.serverUri").value).toBe("ldaps://new.example.edu");
});

test("clearing the connect timeout blocks saving and testing instead of sending null", async () => {
  await renderPage();

  await typeInto(inputByLabel("LdapTab.connectTimeoutSeconds"), "");
  await submit();

  expect(mocks.update).not.toHaveBeenCalled();
  expect(mocks.toast.error).toHaveBeenCalledWith("LdapTab.toastInvalidConnectTimeout");

  await act(async () => {
    [...host.querySelectorAll("button")].find((b) => b.textContent.includes("LdapTab.testConnection")).click();
  });
  await flush();
  expect(mocks.test).not.toHaveBeenCalled();
});

test("clearing the email attribute while LDAP is enabled blocks saving", async () => {
  await renderPage();

  await typeInto(inputByLabel("LdapTab.emailAttribute"), "");
  await submit();

  expect(mocks.update).not.toHaveBeenCalled();
  expect(mocks.toast.error).toHaveBeenCalledWith("LdapTab.toastMissingUserSearchFields");
});
