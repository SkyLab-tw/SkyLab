// @vitest-environment happy-dom

/* 使用者對話框的「AI API 額度」（每分鐘點數、同時進行數）：收合區、留空＝依預設（提示字寫出預設值）、
   無限制送 0、管理者不顯示也不送、清單標記合成一顆、後端 422 時不關對話框 */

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
  getGlobal: vi.fn(),
  confirm: vi.fn(),
  /* 帶值的字串寫成「key:值」；摘要的分隔號直接給「・」，斷言才讀得懂 */
  t: (key, opts) => {
    if (key === "AdminPage.aiSummaryJoin") return "・";
    const value = opts?.value ?? opts?.summary;
    return value != null ? `${key}:${value}` : key;
  },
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
vi.mock("../../../services/quotas", () => ({ QuotasService: { getGlobal: mocks.getGlobal } }));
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
  registration_status: "approved",
  ai_rpm_override: null,
  ai_max_in_progress_override: null,
  created_at: "2026-09-02T00:00:00Z",
};
const DEFAULTS = { ai_rpm_student: 10, ai_rpm_teacher: 30, ai_max_in_progress: 3 };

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
  mocks.listAll.mockResolvedValue({ data: [ME, STUDENT], count: 2, truncated: false });
  mocks.getGlobal.mockResolvedValue(DEFAULTS);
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
const section = () => dialog().querySelector('[data-guide="admin-user-ai-quota"]');
const sectionToggle = () => section().querySelector("button[aria-expanded]");
const rpmInput = () => dialog().querySelector("#admin-user-ai_rpm_override");
const inProgressInput = () => dialog().querySelector("#admin-user-ai_max_in_progress_override");
const unlimitedBox = (input) => input.closest("div").querySelector('input[type="checkbox"]');
const roleSelect = () => dialog().querySelector("select");
const userRow = (email) => [...host.querySelectorAll("[data-guide='admin-user-row']")].find((tr) => tr.textContent.includes(email));

function typeInto(input, value) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
  setter.call(input, value);
  input.dispatchEvent(new Event("input", { bubbles: true }));
}

async function chooseRole(value) {
  await act(async () => {
    const select = roleSelect();
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value").set.call(select, value);
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await flush();
}

async function openEdit(user) {
  mocks.listAll.mockResolvedValue({ data: [ME, user], count: 2, truncated: false });
  await act(async () => { root.render(withQueryClient(<AdminPage />)); });
  await flush();
  const editBtn = userRow(user.email).querySelector('button[title="AdminPage.editTitle"]');
  await act(async () => { editBtn.click(); });
  await flush();
  expect(dialog()).toBeTruthy();
}

async function submitDialog() {
  const saveBtn = [...dialog().querySelectorAll("button")].find((b) => b.textContent === "AdminPage.save");
  await act(async () => { saveBtn.click(); });
  await flush();
}

describe("AdminPage：使用者的 AI API 額度", () => {
  test("沒有覆寫：收合著、右側寫依預設；展開後提示字寫出預設值，填數字送出、清單出現標記", async () => {
    mocks.update.mockImplementation(async (_id, body) => ({ ...STUDENT, ...body }));
    await openEdit(STUDENT);

    expect(sectionToggle().getAttribute("aria-expanded")).toBe("false");
    expect(sectionToggle().textContent).toContain("AdminPage.aiQuotaAllDefault");

    await act(async () => sectionToggle().click());
    expect(rpmInput().value).toBe("");
    expect(rpmInput().placeholder).toBe("AdminPage.aiRpmDefault:10");
    expect(inProgressInput().placeholder).toBe("AdminPage.aiInProgressDefault:3");

    await act(async () => typeInto(rpmInput(), "25"));
    expect(sectionToggle().textContent).toContain("AdminPage.aiSummaryRpm:25");
    await submitDialog();

    expect(mocks.update).toHaveBeenCalledTimes(1);
    expect(mocks.update.mock.calls[0][0]).toBe("s1");
    expect(mocks.update.mock.calls[0][1]).toMatchObject({ ai_rpm_override: 25 });
    expect(mocks.update.mock.calls[0][1]).not.toHaveProperty("ai_max_in_progress_override");
    expect(mocks.toast.success).toHaveBeenCalledWith("AdminPage.toastUpdated");
    expect(userRow("student@example.edu").textContent).toContain("AdminPage.aiOverrideTag:AdminPage.aiSummaryRpm:25");
  });

  test("有覆寫的帳號一打開就展開；清空送 null（回到預設）", async () => {
    const withOverride = { ...STUDENT, ai_rpm_override: 40 };
    mocks.update.mockImplementation(async (_id, body) => ({ ...withOverride, ...body }));
    await openEdit(withOverride);

    expect(sectionToggle().getAttribute("aria-expanded")).toBe("true");
    expect(sectionToggle().textContent).toContain("AdminPage.aiSummaryRpm:40");
    expect(rpmInput().value).toBe("40");

    await act(async () => typeInto(rpmInput(), ""));
    await submitDialog();

    expect(mocks.update.mock.calls[0][1]).toHaveProperty("ai_rpm_override", null);
  });

  test("沒動就不送覆寫欄位", async () => {
    mocks.update.mockImplementation(async (_id, body) => ({ ...STUDENT, ...body }));
    await openEdit({ ...STUDENT, ai_rpm_override: 40 });
    await submitDialog();

    expect(mocks.update.mock.calls[0][1]).not.toHaveProperty("ai_rpm_override");
    expect(mocks.update.mock.calls[0][1]).not.toHaveProperty("ai_max_in_progress_override");
  });

  test("勾無限制送 0，清單標記合成一顆", async () => {
    mocks.update.mockImplementation(async (_id, body) => ({ ...STUDENT, ...body }));
    await openEdit(STUDENT);
    await act(async () => sectionToggle().click());

    await act(async () => unlimitedBox(rpmInput()).click());
    await act(async () => unlimitedBox(inProgressInput()).click());
    expect(rpmInput().disabled).toBe(true);
    expect(rpmInput().placeholder).toBe("LimitField.unlimited");
    await submitDialog();

    expect(mocks.update.mock.calls[0][1]).toMatchObject({ ai_rpm_override: 0, ai_max_in_progress_override: 0 });
    const tags = [...userRow("student@example.edu").querySelectorAll("span")].filter((el) => el.textContent.startsWith("AdminPage.aiOverrideTag"));
    expect(tags).toHaveLength(1);
    expect(tags[0].textContent).toBe("AdminPage.aiOverrideTag:AdminPage.aiSummaryRpmUnlimited・AdminPage.aiSummaryInProgressUnlimited");
  });

  test("已是無限制的帳號：勾選框勾著；同時進行數可另填數字、沒有上限", async () => {
    const unlimited = { ...STUDENT, ai_rpm_override: 0 };
    mocks.update.mockImplementation(async (_id, body) => ({ ...unlimited, ...body }));
    await openEdit(unlimited);

    expect(unlimitedBox(rpmInput()).checked).toBe(true);
    expect(rpmInput().disabled).toBe(true);
    expect(inProgressInput().hasAttribute("max")).toBe(false);

    await act(async () => typeInto(inProgressInput(), "8"));
    await submitDialog();

    expect(mocks.update.mock.calls[0][1]).toEqual(expect.objectContaining({ ai_max_in_progress_override: 8 }));
    expect(mocks.update.mock.calls[0][1]).not.toHaveProperty("ai_rpm_override");
    expect(userRow("student@example.edu").textContent)
      .toContain("AdminPage.aiOverrideTag:AdminPage.aiSummaryRpmUnlimited・AdminPage.aiSummaryInProgress:8");
  });

  test("點數的預設值跟著表單裡選的角色；預設是 0 時寫無限制", async () => {
    mocks.getGlobal.mockResolvedValue({ ...DEFAULTS, ai_max_in_progress: 0 });
    await openEdit(STUDENT);
    await act(async () => sectionToggle().click());

    await chooseRole("teacher");
    expect(rpmInput().placeholder).toBe("AdminPage.aiRpmDefault:30");
    expect(inProgressInput().placeholder).toBe("AdminPage.aiInProgressDefault:QuotasTab.unlimited");
  });

  test("角色選管理者時整塊不顯示，也不送覆寫", async () => {
    mocks.update.mockImplementation(async (_id, body) => ({ ...STUDENT, ...body }));
    await openEdit({ ...STUDENT, ai_rpm_override: 40 });
    await act(async () => typeInto(rpmInput(), "60"));

    await chooseRole("admin");
    expect(section()).toBeNull();
    await submitDialog();

    expect(mocks.update.mock.calls[0][1]).toMatchObject({ role: "admin" });
    expect(mocks.update.mock.calls[0][1]).not.toHaveProperty("ai_rpm_override");
  });

  test("管理者的列不顯示 AI 標記（管理員本來就不受限）", async () => {
    const otherAdmin = { ...STUDENT, id: "a2", email: "admin2@example.edu", role: "admin", ai_rpm_override: 40 };
    mocks.listAll.mockResolvedValue({ data: [ME, otherAdmin], count: 2, truncated: false });
    await act(async () => { root.render(withQueryClient(<AdminPage />)); });
    await flush();

    expect(userRow("admin2@example.edu").textContent).not.toContain("AdminPage.aiOverrideTag");
  });

  test("後端回 422：顯示錯誤、對話框不關、輸入保留", async () => {
    /* 前端 max 會擋 >1000；這裡模擬前端放行、後端仍回 422 */
    mocks.update.mockRejectedValue(new Error("ai_rpm_override: value rejected"));
    await openEdit(STUDENT);
    await act(async () => sectionToggle().click());

    await act(async () => typeInto(rpmInput(), "500"));
    await submitDialog();

    expect(mocks.toast.error).toHaveBeenCalledWith("ai_rpm_override: value rejected");
    expect(dialog()).toBeTruthy();
    expect(rpmInput().value).toBe("500");
  });

  test("收合時額度欄位無效，送出被擋下時展開該區塊讓使用者看到無效欄位", async () => {
    mocks.update.mockResolvedValue({ ...STUDENT });
    await openEdit(STUDENT);
    await act(async () => sectionToggle().click());
    await act(async () => typeInto(rpmInput(), "2000"));
    await act(async () => sectionToggle().click());
    expect(sectionToggle().getAttribute("aria-expanded")).toBe("false");

    /* 瀏覽器在收合（inert）的欄位無效時取消送出並觸發 invalid；happy-dom 不做原生驗證，人工觸發同一事件 */
    await act(async () => {
      rpmInput().dispatchEvent(new Event("invalid", { bubbles: true }));
    });
    await flush();
    /* 展開是延後到驗證結束之後才遞增，再等一個 timer 讓重繪完成 */
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    await flush();

    expect(sectionToggle().getAttribute("aria-expanded")).toBe("true");
    expect(mocks.update).not.toHaveBeenCalled();
  });

  test("收合時額度欄位無效：展開後只提示一次，不送出也不反覆重掛", async () => {
    mocks.update.mockResolvedValue({ ...STUDENT });
    await openEdit(STUDENT);
    await act(async () => sectionToggle().click());
    await act(async () => typeInto(rpmInput(), "2000"));
    await act(async () => sectionToggle().click());
    expect(sectionToggle().getAttribute("aria-expanded")).toBe("false");

    /* 模擬真瀏覽器：查驗與提示都會再派發不冒泡的 invalid，且欄位視為無效。
       測完把原型方法還原，避免影響其他測試 */
    const originalValidity = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "validity");
    const originalCheckValidity = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "checkValidity");
    const originalReportValidity = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "reportValidity");
    const checkValidityMock = vi.fn(function () {
      this.dispatchEvent(new Event("invalid", { bubbles: false, cancelable: true }));
      return false;
    });
    const reportValidityMock = vi.fn(function () {
      this.dispatchEvent(new Event("invalid", { bubbles: false, cancelable: true }));
      return false;
    });
    Object.defineProperty(HTMLInputElement.prototype, "validity", {
      configurable: true,
      get: () => ({ valid: false }),
    });
    Object.defineProperty(HTMLInputElement.prototype, "checkValidity", {
      configurable: true,
      writable: true,
      value: checkValidityMock,
    });
    Object.defineProperty(HTMLInputElement.prototype, "reportValidity", {
      configurable: true,
      writable: true,
      value: reportValidityMock,
    });
    try {
      await act(async () => {
        rpmInput().dispatchEvent(new Event("invalid", { bubbles: true }));
      });
      await flush();
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
      await flush();

      expect(sectionToggle().getAttribute("aria-expanded")).toBe("true");
      expect(dialog()).toBeTruthy();
      expect(reportValidityMock).toHaveBeenCalledTimes(1);
      expect(checkValidityMock).not.toHaveBeenCalled();
      expect(mocks.update).not.toHaveBeenCalled();
    } finally {
      if (originalValidity) Object.defineProperty(HTMLInputElement.prototype, "validity", originalValidity);
      else delete HTMLInputElement.prototype.validity;
      if (originalCheckValidity) Object.defineProperty(HTMLInputElement.prototype, "checkValidity", originalCheckValidity);
      else delete HTMLInputElement.prototype.checkValidity;
      if (originalReportValidity) Object.defineProperty(HTMLInputElement.prototype, "reportValidity", originalReportValidity);
      else delete HTMLInputElement.prototype.reportValidity;
    }
  });

  test("收合時派發 invalid 的當下不立即換掉欄位節點", async () => {
    mocks.update.mockResolvedValue({ ...STUDENT });
    await openEdit(STUDENT);
    await act(async () => sectionToggle().click());
    await act(async () => typeInto(rpmInput(), "2000"));
    await act(async () => sectionToggle().click());
    expect(sectionToggle().getAttribute("aria-expanded")).toBe("false");

    const before = rpmInput();
    before.dispatchEvent(new Event("invalid", { bubbles: true }));
    expect(document.contains(before)).toBe(true);
    expect(rpmInput()).toBe(before);

    await flush();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    await flush();
    expect(sectionToggle().getAttribute("aria-expanded")).toBe("true");
    expect(mocks.update).not.toHaveBeenCalled();
  });

  test("區塊已展開時派發 invalid 不重新掛載欄位", async () => {
    mocks.update.mockResolvedValue({ ...STUDENT });
    await openEdit(STUDENT);
    await act(async () => sectionToggle().click());
    await act(async () => typeInto(rpmInput(), "2000"));
    expect(sectionToggle().getAttribute("aria-expanded")).toBe("true");

    const before = rpmInput();
    await act(async () => {
      before.dispatchEvent(new Event("invalid", { bubbles: true }));
    });
    await flush();
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 0)); });
    await flush();

    expect(rpmInput()).toBe(before);
    expect(sectionToggle().getAttribute("aria-expanded")).toBe("true");
    expect(dialog()).toBeTruthy();
    expect(mocks.update).not.toHaveBeenCalled();
  });

  test("送出中取消鈕停用，等待回應期間不能關掉視窗", async () => {
    let resolveUpdate;
    mocks.update.mockReturnValue(new Promise((resolve) => { resolveUpdate = resolve; }));
    await openEdit(STUDENT);

    const saveBtn = [...dialog().querySelectorAll("button")].find((b) => b.textContent === "AdminPage.save");
    const cancelBtn = [...dialog().querySelectorAll("button")].find((b) => b.textContent === "AdminPage.cancel");
    await act(async () => { saveBtn.click(); });
    await flush();

    expect(mocks.update).toHaveBeenCalledTimes(1);
    expect(cancelBtn.disabled).toBe(true);
    expect(dialog()).toBeTruthy();

    await act(async () => { resolveUpdate({ ...STUDENT }); });
    /* 關閉有 150ms 離場動畫，等動畫結束才卸載 */
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 200)); });
    await flush();
    expect(dialog()).toBeNull();
  });
});

describe("buildUserPayload 的 AI API 額度", () => {
  const form = { email: "a@example.edu", full_name: "", password: "", role: "student", is_active: true, totp_required: false };

  test("新增使用者（沒有 user）不送覆寫", () => {
    expect(buildUserPayload({ ...form, ai_rpm_override: 10 })).not.toHaveProperty("ai_rpm_override");
  });

  test("值相同不送；改值送數字；留空送 null；0 是無限制", () => {
    const user = { ai_rpm_override: 10, ai_max_in_progress_override: 5 };
    expect(buildUserPayload({ ...form, ai_rpm_override: 10 }, { user })).not.toHaveProperty("ai_rpm_override");
    expect(buildUserPayload({ ...form, ai_rpm_override: " 12 " }, { user }).ai_rpm_override).toBe(12);
    expect(buildUserPayload({ ...form, ai_rpm_override: "" }, { user }).ai_rpm_override).toBeNull();
    expect(buildUserPayload({ ...form, ai_rpm_override: 0 }, { user }).ai_rpm_override).toBe(0);
    expect(buildUserPayload({ ...form, ai_rpm_override: "" }, { user: { ai_rpm_override: null } })).not.toHaveProperty("ai_rpm_override");
    expect(buildUserPayload({ ...form, ai_max_in_progress_override: 5 }, { user })).not.toHaveProperty("ai_max_in_progress_override");
  });

  test("角色是管理者時不送", () => {
    const user = { ai_rpm_override: 10 };
    expect(buildUserPayload({ ...form, role: "admin", ai_rpm_override: "" }, { user })).not.toHaveProperty("ai_rpm_override");
  });
});
