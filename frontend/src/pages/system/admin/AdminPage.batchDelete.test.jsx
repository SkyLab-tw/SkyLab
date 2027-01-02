// @vitest-environment happy-dom
import { act } from "react";
import { beforeEach, describe, expect, test, vi } from "vitest";

import AdminPage from "./AdminPage";
import { withQueryClient } from "../../../queries/testing";
import { flush, host, root, setupRoot } from "../../../testUtils";

const mocks = vi.hoisted(() => ({
  listAll: vi.fn(),
  deleteUser: vi.fn(),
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
    delete: mocks.deleteUser,
    update: mocks.update,
    getRegistrationPolicy: mocks.getRegistrationPolicy,
    listPendingRegistrations: mocks.listPendingRegistrations,
  },
}));
/* 群組清單與這裡要測的行為無關：一律回空清單 */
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

const user = (id, role = "student") => ({
  id, email: `${id}@example.edu`, full_name: `user-${id}`, role, is_active: true, created_at: "2026-09-01T00:00:00Z",
});

/* 該使用者那一列的勾選框（列由 data-guide 標記） */
function checkboxOf(name) {
  const row = [...host.querySelectorAll('[data-guide="admin-user-row"]')].find((el) => el.textContent.includes(name));
  return row?.querySelector('input[type="checkbox"]');
}

function buttonByText(text) {
  return [...host.querySelectorAll("button")].find((button) => button.textContent.includes(text));
}

/* 假後端：刪除成功的帳號從伺服器清單拿掉，批量刪除後的重抓才會跟真的一樣 */
let serverUsers;

async function renderWith(list) {
  serverUsers = [...list];
  mocks.listAll.mockImplementation(async () => ({ data: [...serverUsers], count: serverUsers.length, truncated: false }));
  await act(async () => { root.render(withQueryClient(<AdminPage />)); });
  await flush();
}

function deleteOnServer(failIds = []) {
  mocks.deleteUser.mockImplementation(async (id) => {
    if (failIds.includes(id)) throw new Error("still owns resources");
    serverUsers = serverUsers.filter((item) => item.id !== id);
    return {};
  });
}

/* 依 id 給不同的失敗訊息；沒列到的 id 刪除成功並從伺服器清單拿掉 */
function deleteWithErrors(errorsById) {
  mocks.deleteUser.mockImplementation(async (id) => {
    if (errorsById[id]) throw new Error(errorsById[id]);
    serverUsers = serverUsers.filter((item) => item.id !== id);
    return {};
  });
}

beforeEach(() => {
  vi.resetAllMocks();
  mocks.getRegistrationPolicy.mockResolvedValue({ signup_enabled: true, approval_required: false, google_signup_enabled: true });
  mocks.listPendingRegistrations.mockResolvedValue({ data: [] });
});

setupRoot();

describe("AdminPage batch delete", () => {
  test("勾選後批量列有刪除鈕；確認後逐筆刪除並從清單移除", async () => {
    await renderWith([user("me"), user("a"), user("b")]);
    expect(buttonByText("AdminPage.delete")).toBeUndefined();

    await act(async () => { checkboxOf("user-a").click(); });
    await act(async () => { checkboxOf("user-b").click(); });
    await flush();
    expect(host.textContent).toContain("AdminPage.selectedCount:2");

    mocks.confirm.mockResolvedValue(true);
    deleteOnServer();
    await act(async () => { buttonByText("AdminPage.delete").click(); });
    await flush();

    expect(mocks.confirm).toHaveBeenCalledTimes(1);
    const [{ title, message, danger }] = mocks.confirm.mock.calls[0];
    expect(title).toBe("AdminPage.batchDeleteTitle:2");
    expect(message).toContain("user-a");
    expect(message).toContain("user-b");
    expect(danger).toBe(true);
    expect(mocks.deleteUser.mock.calls.map(([id]) => id).sort()).toEqual(["a", "b"]);
    expect(host.textContent).not.toContain("user-a");
    expect(host.textContent).not.toContain("user-b");
    expect(mocks.toast.success).toHaveBeenCalledWith("TrashToast.movedCount:2", expect.objectContaining({ action: expect.objectContaining({ label: "TrashToast.undo" }) }));
    expect(buttonByText("AdminPage.delete")).toBeUndefined();
    /* 刪完整份重抓一次 */
    expect(mocks.listAll).toHaveBeenCalledTimes(2);
  });

  test("取消確認就不刪", async () => {
    await renderWith([user("me"), user("a")]);
    await act(async () => { checkboxOf("user-a").click(); });
    await flush();
    mocks.confirm.mockResolvedValue(false);
    await act(async () => { buttonByText("AdminPage.delete").click(); });
    await flush();
    expect(mocks.deleteUser).not.toHaveBeenCalled();
    expect(host.textContent).toContain("user-a");
  });

  test("部分失敗：成功的消失、失敗的留在清單並保留勾選，錯誤原因進 toast", async () => {
    await renderWith([user("me"), user("a"), user("b")]);
    await act(async () => { checkboxOf("user-a").click(); });
    await act(async () => { checkboxOf("user-b").click(); });
    await flush();

    mocks.confirm.mockResolvedValue(true);
    deleteOnServer(["b"]);
    await act(async () => { buttonByText("AdminPage.delete").click(); });
    await flush();

    expect(host.textContent).not.toContain("user-a");
    expect(host.textContent).toContain("user-b");
    expect(host.textContent).toContain("AdminPage.selectedCount:1");
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error.mock.calls[0][0]).toContain("still owns resources");
  });

  test("全數失敗（兩位教師皆有班級紀錄）：兩人都保留勾選、清單不變，錯誤 toast 帶兩筆原因", async () => {
    await renderWith([user("me"), user("t1", "teacher"), user("t2", "teacher")]);
    await act(async () => { checkboxOf("user-t1").click(); });
    await act(async () => { checkboxOf("user-t2").click(); });
    await flush();

    mocks.confirm.mockResolvedValue(true);
    deleteWithErrors({
      t1: "teacher t1 has class records",
      t2: "teacher t2 has class records",
    });
    await act(async () => { buttonByText("AdminPage.delete").click(); });
    await flush();

    expect(host.textContent).toContain("user-t1");
    expect(host.textContent).toContain("user-t2");
    expect(host.textContent).toContain("AdminPage.selectedCount:2");
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    const errorText = mocks.toast.error.mock.calls[0][0];
    expect(errorText).toContain("user-t1: teacher t1 has class records");
    expect(errorText).toContain("user-t2: teacher t2 has class records");
  });

  test("部分成功（教師有班級紀錄失敗）：成功者仍有回收桶提示、失敗者保留勾選且錯誤進 toast", async () => {
    await renderWith([user("me"), user("a"), user("t1", "teacher")]);
    await act(async () => { checkboxOf("user-a").click(); });
    await act(async () => { checkboxOf("user-t1").click(); });
    await flush();

    mocks.confirm.mockResolvedValue(true);
    deleteWithErrors({ t1: "teacher t1 has class records" });
    await act(async () => { buttonByText("AdminPage.delete").click(); });
    await flush();

    expect(host.textContent).not.toContain("user-a");
    expect(host.textContent).toContain("user-t1");
    expect(host.textContent).toContain("AdminPage.selectedCount:1");
    expect(mocks.toast.success).toHaveBeenCalledWith("TrashToast.movedCount:1", expect.objectContaining({ action: expect.objectContaining({ label: "TrashToast.undo" }) }));
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    expect(mocks.toast.error.mock.calls[0][0]).toContain("user-t1: teacher t1 has class records");
  });

  test("多種不同錯誤：仍持有資源與教師班級錯誤同時出現在 toast", async () => {
    await renderWith([user("me"), user("a"), user("t1", "teacher")]);
    await act(async () => { checkboxOf("user-a").click(); });
    await act(async () => { checkboxOf("user-t1").click(); });
    await flush();

    mocks.confirm.mockResolvedValue(true);
    deleteWithErrors({
      a: "still owns resources",
      t1: "teacher t1 has class records",
    });
    await act(async () => { buttonByText("AdminPage.delete").click(); });
    await flush();

    expect(host.textContent).toContain("user-a");
    expect(host.textContent).toContain("user-t1");
    expect(host.textContent).toContain("AdminPage.selectedCount:2");
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    const errorText = mocks.toast.error.mock.calls[0][0];
    expect(errorText).toContain("user-a: still owns resources");
    expect(errorText).toContain("user-t1: teacher t1 has class records");
  });

  test("錯誤無訊息時顯示 AdminPage.toastDeleteFailed 後援", async () => {
    await renderWith([user("me"), user("a"), user("b")]);
    await act(async () => { checkboxOf("user-a").click(); });
    await act(async () => { checkboxOf("user-b").click(); });
    await flush();

    mocks.confirm.mockResolvedValue(true);
    mocks.deleteUser.mockImplementation(async (id) => {
      if (id === "a") throw new Error("");
      throw {};
    });
    await act(async () => { buttonByText("AdminPage.delete").click(); });
    await flush();

    expect(host.textContent).toContain("user-a");
    expect(host.textContent).toContain("user-b");
    expect(host.textContent).toContain("AdminPage.selectedCount:2");
    expect(mocks.toast.success).not.toHaveBeenCalled();
    expect(mocks.toast.error).toHaveBeenCalledTimes(1);
    const errorText = mocks.toast.error.mock.calls[0][0];
    expect(errorText).toContain("user-a: AdminPage.toastDeleteFailed");
    expect(errorText).toContain("user-b: AdminPage.toastDeleteFailed");
  });
});
