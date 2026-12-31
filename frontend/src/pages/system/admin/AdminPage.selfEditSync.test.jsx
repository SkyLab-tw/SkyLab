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
  updateUser: vi.fn(),
  t: (key) => key,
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
/* 編輯學生會掛 AI 額度區塊：全域預設一律回固定值，不要打真服務 */
vi.mock("../../../services/quotas", () => ({
  QuotasService: { getGlobal: () => Promise.resolve({ ai_rpm_student: 10, ai_rpm_teacher: 30, ai_max_in_progress: 3 }) },
}));
vi.mock("react-i18next", async (importOriginal) => ({
  ...await importOriginal(),
  useTranslation: () => ({ t: mocks.t }),
}));
vi.mock("../../../contexts/AuthContext", () => ({
  useAuth: () => ({ user: { id: "me" }, updateUser: mocks.updateUser }),
}));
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

const ME = {
  id: "me", email: "me@example.edu", full_name: "user-me", role: "admin",
  is_active: true, totp_required: false, totp_enabled: false, created_at: "2026-09-01T00:00:00Z",
};
const OTHER = {
  id: "other", email: "other@example.edu", full_name: "user-other", role: "student",
  is_active: true, totp_required: false, totp_enabled: false, created_at: "2026-09-01T00:00:00Z",
};

function dialog() {
  return document.body.querySelector("[role='dialog']");
}

async function openEdit(email) {
  const row = [...host.querySelectorAll("[data-guide='admin-user-row']")].find((el) => el.textContent.includes(email));
  const editBtn = row.querySelector('button[title="AdminPage.editTitle"]');
  await act(async () => { editBtn.click(); });
  await flush();
  expect(dialog()).toBeTruthy();
}

async function saveDialog() {
  const saveBtn = [...dialog().querySelectorAll("button")].find((b) => b.textContent === "AdminPage.save");
  await act(async () => { saveBtn.click(); });
  await flush();
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.getRegistrationPolicy.mockResolvedValue({ signup_enabled: true, approval_required: false, google_signup_enabled: true });
  mocks.listPendingRegistrations.mockResolvedValue({ data: [] });
  mocks.listAll.mockResolvedValue({ data: [ME, OTHER], count: 2, truncated: false });
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
});

describe("AdminPage 編輯自己的帳號同步登入狀態", () => {
  test("勾選強制兩步驟驗證後儲存，登入狀態補上 totp_setup_required", async () => {
    mocks.update.mockResolvedValue({ ...ME, totp_required: true });
    await act(async () => { root.render(withQueryClient(<AdminPage />)); });
    await flush();

    await openEdit("me@example.edu");
    const totpCheckbox = [...dialog().querySelectorAll('input[type="checkbox"]')]
      .find((input) => input.closest("label")?.textContent.includes("AdminPage.fieldTotpRequired"));
    await act(async () => { totpCheckbox.click(); });
    await saveDialog();

    expect(mocks.update).toHaveBeenCalledWith("me", expect.objectContaining({ totp_required: true }));
    expect(mocks.updateUser).toHaveBeenCalledTimes(1);
    expect(mocks.updateUser.mock.calls[0][0]).toMatchObject({
      id: "me", totp_required: true, totp_enabled: false, totp_setup_required: true,
    });
  });

  test("編輯自己時密碼欄停用且不顯示重設兩步驟驗證按鈕", async () => {
    mocks.listAll.mockResolvedValue({ data: [{ ...ME, totp_enabled: true }, OTHER], count: 2, truncated: false });
    await act(async () => { root.render(withQueryClient(<AdminPage />)); });
    await flush();

    await openEdit("me@example.edu");
    const passwordInput = dialog().querySelector('input[type="password"]');
    expect(passwordInput.disabled).toBe(true);
    expect([...dialog().querySelectorAll("button")].some((b) => b.textContent.includes("AdminPage.totpReset"))).toBe(false);
  });

  test("編輯自己時 Email 欄停用，提示說明要到帳號設定變更", async () => {
    await act(async () => { root.render(withQueryClient(<AdminPage />)); });
    await flush();

    await openEdit("me@example.edu");
    const emailInput = dialog().querySelector('input[type="email"]');
    expect(emailInput.disabled).toBe(true);
    expect(emailInput.title).toBe("AdminPage.selfEmailLockedHint");
    // 角色欄仍用原本的提示，說明的是不能改角色或停用自己的帳號
    expect(dialog().querySelector("select").title).toBe("AdminPage.selfEditLockedHint");
  });

  test("編輯別人時不動登入狀態", async () => {
    mocks.update.mockResolvedValue({ ...OTHER, full_name: "user-other" });
    await act(async () => { root.render(withQueryClient(<AdminPage />)); });
    await flush();

    await openEdit("other@example.edu");
    await saveDialog();

    expect(mocks.updateUser).not.toHaveBeenCalled();
  });
});
