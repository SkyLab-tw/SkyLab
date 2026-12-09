// @vitest-environment happy-dom

/* 使用者對話框的 AI 每分鐘額度覆寫：設定、清除（回到角色預設）、後端 422 時不關對話框 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, test, vi } from "vitest";

import AdminPage, { buildUserPayload } from "./AdminPage";
import { withQueryClient } from "../../../queries/testing";

const mocks = vi.hoisted(() => ({
  listAll: vi.fn(),
  update: vi.fn(),
  getRegistrationPolicy: vi.fn(),
  listPendingRegistrations: vi.fn(),
  confirm: vi.fn(),
  t: (key, opts) => (opts?.value != null ? `${key}:${opts.value}` : key),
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
vi.mock("../../../components/LoadingState/LoadingState", () => ({ default: () => <div data-testid="loading" /> }));

const ME = { id: "me", email: "me@example.edu", full_name: "user-me", role: "admin", is_active: true, created_at: "2026-09-01T00:00:00Z" };
const STUDENT = {
  id: "s1",
  email: "student@example.edu",
  full_name: "user-student",
  role: "student",
  is_active: true,
  totp_required: false,
  auth_source: "local",
  ai_rpm_override: null,
  created_at: "2026-09-02T00:00:00Z",
};

let root;
let host;

async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.getRegistrationPolicy.mockResolvedValue({ signup_enabled: true, approval_required: false, google_signup_enabled: true });
  mocks.listPendingRegistrations.mockResolvedValue({ data: [] });
  mocks.listAll.mockResolvedValue([ME, STUDENT]);
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

const dialog = () => document.body.querySelector("[role='dialog']");
const overrideInput = () => dialog().querySelector('input[data-field="ai_rpm_override"]');
const userRow = (email) => [...host.querySelectorAll("[data-guide='admin-user-row']")].find((tr) => tr.textContent.includes(email));

function typeInto(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

async function openEdit(user) {
  mocks.listAll.mockResolvedValue([ME, user]);
  await act(async () => { root.render(withQueryClient(<AdminPage />)); });
  await flush();
  const editBtn = userRow(user.email).querySelector('button[title="AdminPage.editTitle"]');
  await act(async () => { editBtn.click(); });
  expect(dialog()).toBeTruthy();
}

async function submitDialog() {
  const saveBtn = [...dialog().querySelectorAll("button")].find((b) => b.textContent === "AdminPage.save");
  await act(async () => { saveBtn.click(); });
  await flush();
}

describe("AdminPage：使用者 AI 額度覆寫", () => {
  test("設定覆寫：PATCH body 帶數字，列表顯示標記", async () => {
    mocks.update.mockImplementation(async (_id, body) => ({ ...STUDENT, ...body }));
    await openEdit(STUDENT);
    expect(overrideInput().value).toBe("");

    await act(async () => typeInto(overrideInput(), "25"));
    await submitDialog();

    expect(mocks.update).toHaveBeenCalledTimes(1);
    expect(mocks.update.mock.calls[0][0]).toBe("s1");
    expect(mocks.update.mock.calls[0][1]).toMatchObject({ ai_rpm_override: 25 });
    expect(mocks.toast.success).toHaveBeenCalledWith("AdminPage.toastUpdated");
    expect(userRow("student@example.edu").textContent).toContain("AdminPage.aiRpmOverrideTag:25");
  });

  test("清除覆寫：PATCH body 送 null（回到角色預設）", async () => {
    const withOverride = { ...STUDENT, ai_rpm_override: 40 };
    mocks.update.mockImplementation(async (_id, body) => ({ ...withOverride, ...body }));
    await openEdit(withOverride);
    expect(overrideInput().value).toBe("40");

    await act(async () => typeInto(overrideInput(), ""));
    await submitDialog();

    expect(mocks.update.mock.calls[0][1]).toHaveProperty("ai_rpm_override", null);
  });

  test("沒動覆寫欄位就不送 ai_rpm_override", async () => {
    mocks.update.mockImplementation(async (_id, body) => ({ ...STUDENT, ...body }));
    await openEdit({ ...STUDENT, ai_rpm_override: 40 });
    await submitDialog();

    expect(mocks.update.mock.calls[0][1]).not.toHaveProperty("ai_rpm_override");
  });

  test("後端回 422：顯示錯誤、對話框不關、輸入保留", async () => {
    /* 前端 max 會擋 >1000；這裡模擬前端放行、後端仍回 422 */
    mocks.update.mockRejectedValue(new Error("ai_rpm_override: value rejected"));
    await openEdit(STUDENT);

    await act(async () => typeInto(overrideInput(), "500"));
    await submitDialog();

    expect(mocks.toast.error).toHaveBeenCalledWith("ai_rpm_override: value rejected");
    expect(dialog()).toBeTruthy();
    expect(overrideInput().value).toBe("500");
  });
});

describe("buildUserPayload 的 AI 額度覆寫", () => {
  const form = { email: "a@example.edu", full_name: "", password: "", role: "student", is_active: true, totp_required: false };

  test("新增使用者（沒有 user）不送覆寫", () => {
    expect(buildUserPayload({ ...form, ai_rpm_override: "10" })).not.toHaveProperty("ai_rpm_override");
  });

  test("值相同不送；改值送數字；清空送 null", () => {
    const user = { ai_rpm_override: 10 };
    expect(buildUserPayload({ ...form, ai_rpm_override: "10" }, { user })).not.toHaveProperty("ai_rpm_override");
    expect(buildUserPayload({ ...form, ai_rpm_override: " 12 " }, { user }).ai_rpm_override).toBe(12);
    expect(buildUserPayload({ ...form, ai_rpm_override: "" }, { user }).ai_rpm_override).toBeNull();
    expect(buildUserPayload({ ...form, ai_rpm_override: "" }, { user: { ai_rpm_override: null } })).not.toHaveProperty("ai_rpm_override");
  });
});
