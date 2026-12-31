// @vitest-environment happy-dom
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import AdminPage from "./AdminPage";
import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  listAll: vi.fn(),
  update: vi.fn(),
  getRegistrationPolicy: vi.fn(),
  listPendingRegistrations: vi.fn(),
  confirm: vi.fn(),
  t: (key, opts) => (opts && typeof opts.count === "number" ? `${key}:${opts.count}` : key),
  toast: { success: vi.fn(), error: vi.fn() },
}));

vi.mock("../../../services/users", () => ({
  UsersService: {
    listAll: mocks.listAll,
    update: mocks.update,
    getRegistrationPolicy: mocks.getRegistrationPolicy,
    listPendingRegistrations: mocks.listPendingRegistrations,
  },
}));
vi.mock("../../../services/userGroups", () => ({
  UserGroupsService: { list: () => Promise.resolve({ data: [], count: 0 }), members: () => Promise.resolve({ data: [], count: 0 }) },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { id: "me" } }) }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => mocks.toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => mocks.confirm }));
vi.mock("../../../components/PageHeader/PageHeader", () => ({ default: () => null }));
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));

let root;
let host;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

const user = (id, overrides = {}) => ({
  id, email: `${id}@example.edu`, full_name: `user-${id}`, role: "student",
  is_active: false, registration_status: "approved", created_at: "2026-09-01T00:00:00Z",
  ...overrides,
});

function checkboxOf(name) {
  const row = [...host.querySelectorAll('[data-guide="admin-user-row"]')].find((el) => el.textContent.includes(name));
  return row?.querySelector('input[type="checkbox"]');
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((button) => button.textContent.includes(text));
}

async function renderWith(list) {
  mocks.listAll.mockResolvedValue({ data: list, count: list.length, truncated: false });
  await act(async () => { root.render(withQueryClient(<AdminPage />)); });
  await flush();
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.getRegistrationPolicy.mockResolvedValue({ signup_enabled: true, approval_required: false, google_signup_enabled: true });
  mocks.listPendingRegistrations.mockResolvedValue({ data: [] });
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("AdminPage batch enable", () => {
  test("待驗證的帳號不列入啟用對象，只送已核准的停用帳號", async () => {
    const list = [
      user("me", { is_active: true, role: "admin" }),
      user("ok"),
      user("pending", { registration_status: "pending_email" }),
      user("review", { registration_status: "pending_review" }),
      user("already-on", { is_active: true }),
    ];
    await renderWith(list);
    mocks.update.mockImplementation(async (id, body) => ({ ...list.find((item) => item.id === id), ...body }));

    await act(async () => { checkboxOf("user-ok").click(); });
    await act(async () => { checkboxOf("user-pending").click(); });
    await act(async () => { checkboxOf("user-review").click(); });
    await act(async () => { checkboxOf("user-already-on").click(); });
    await flush();
    await act(async () => { buttonByText("AdminPage.batchEnable").click(); });
    await flush();

    expect(mocks.update).toHaveBeenCalledTimes(1);
    expect(mocks.update).toHaveBeenCalledWith("ok", { is_active: true });
    expect(mocks.toast.success).toHaveBeenCalledWith("AdminPage.batchDoneToast:1");
  });

  test("啟用失敗時 toast 附上第一筆錯誤原因", async () => {
    await renderWith([user("me", { is_active: true, role: "admin" }), user("ok")]);
    mocks.update.mockRejectedValue(new Error("registration approval required"));

    await act(async () => { checkboxOf("user-ok").click(); });
    await flush();
    await act(async () => { buttonByText("AdminPage.batchEnable").click(); });
    await flush();

    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error.mock.calls[0][0]).toContain("registration approval required");
    /* 失敗的保留勾選 */
    expect(host.textContent).toContain("AdminPage.selectedCount:1");
  });
});
