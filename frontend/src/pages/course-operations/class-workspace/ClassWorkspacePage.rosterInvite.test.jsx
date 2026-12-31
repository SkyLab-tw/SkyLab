// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 第一堂課學生還沒註冊、老師卻要先建機：加入學生時找不到帳號的信箱可以「先加入名單」。
 * 分兩步：先把找不到的退回來讓老師看過（打錯的信箱加進去就是一套沒有人的機器），確認後才加；
 * 名單上看得出誰還沒註冊。平台沒開放註冊時不提供。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { Students } from "./ClassWorkspacePage";
import { withQueryClient } from "../../../queries/testing";
import { TeachingClassesService } from "../../../services/teachingClasses";
import i18n from "../../../i18n";

const toast = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn() }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));

// en／ja 語系檔用到才載入；新加的 key 要檢查三語都有，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* i18n.t 找不到 key 時回傳 key 本身，畫面與斷言會一起拿到同一個字串而誤過；先確認三個語系都有 */
const tt = (key, options) => {
  for (const lng of ["zh-TW", "en", "ja"]) {
    expect(i18n.getResource(lng, "teaching", key), `${lng} teaching.json 缺少 ${key}`).toBeTypeOf("string");
  }
  return i18n.t(key, { ns: "teaching", ...options });
};

const AMY = { id: "s1", full_name: "Amy", email: "amy@example.com", registered: true, joined_at: "2026-12-01T00:00:00Z", machines: [] };

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
  vi.restoreAllMocks();
  Object.values(toast).forEach((fn) => fn.mockClear());
});

async function mount(students = [AMY], onRefresh = vi.fn()) {
  const item = { id: "c1", status: "planning", students, nodes: [{ id: "n1", name: "Web" }], readyMachines: 0, totalMachines: students.length };
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(withQueryClient(<Students item={item} onRefresh={onRefresh} />));
  });
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return { container, onRefresh };
}

async function settle() {
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

const dialogTextarea = () => document.body.querySelector("textarea");
const inviteNotice = () => document.body.querySelector('[data-guide="class-unregistered-invite"]');

function findButton(root, label) {
  return [...root.querySelectorAll("button")].find((button) => button.textContent.includes(label));
}

async function openAddDialog(container) {
  await act(async () => {
    findButton(container, tt("ClassWorkspacePage.addStudentsBtn")).click();
    await settle();
  });
}

function typeInto(textarea, value) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
  act(() => {
    setter.call(textarea, value);
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

async function submitAddDialog() {
  await act(async () => {
    dialogTextarea().closest("form").requestSubmit();
    await settle();
  });
}

async function addEmails(container, value) {
  await openAddDialog(container);
  typeInto(dialogTextarea(), value);
  await submitAddDialog();
}

test("找不到帳號的信箱留在視窗裡，說明可以先加入名單，其他照常加入", async () => {
  const addStudents = vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
    added: 1, not_found: ["new@example.com"], invalid_role: [], invite_available: true, class: { id: "c1" },
  });
  const { container, onRefresh } = await mount();

  await addEmails(container, "ben@example.com\nnew@example.com");

  // 第一次不帶旗標：打錯的信箱不會默默變成帳號
  expect(addStudents).toHaveBeenCalledWith("c1", ["ben@example.com", "new@example.com"]);
  expect(onRefresh).toHaveBeenCalledWith({ id: "c1" });
  expect(dialogTextarea().value).toBe("new@example.com");
  expect(inviteNotice().textContent).toContain(tt("UnregisteredInvite.title", { count: 1 }));
});

test("按「先加入」才帶旗標送出，加完關掉視窗並更新名單", async () => {
  const addStudents = vi.spyOn(TeachingClassesService, "addStudents")
    .mockResolvedValueOnce({ added: 0, not_found: ["new@example.com"], invalid_role: [], invite_available: true, class: { id: "c1" } })
    .mockResolvedValueOnce({ added: 1, not_found: [], invalid_role: [], invited: ["new@example.com"], invalid_email: [], class: { id: "c1", v: 2 } });
  const { container, onRefresh } = await mount();
  await addEmails(container, "new@example.com");

  await act(async () => {
    findButton(inviteNotice(), tt("UnregisteredInvite.action", { count: 1 })).click();
    await settle();
  });

  expect(addStudents).toHaveBeenLastCalledWith("c1", ["new@example.com"], { inviteUnregistered: true });
  expect(onRefresh).toHaveBeenLastCalledWith({ id: "c1", v: 2 });
  expect(toast.success).toHaveBeenLastCalledWith(tt("UnregisteredInvite.addedMsg", { count: 1 }));
  expect(inviteNotice()).toBeNull();
});

test("老師把打錯的信箱改掉後，那一個不會被先加入", async () => {
  vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
    added: 0, not_found: ["typo@example.com", "new@example.com"], invalid_role: [], invite_available: true, class: { id: "c1" },
  });
  const { container } = await mount();
  await addEmails(container, "typo@example.com\nnew@example.com");
  expect(inviteNotice().textContent).toContain(tt("UnregisteredInvite.title", { count: 2 }));

  typeInto(dialogTextarea(), "fixed@example.com\nnew@example.com");

  expect(inviteNotice().textContent).toContain(tt("UnregisteredInvite.title", { count: 1 }));
});

test("平台沒有開放註冊時不提供先加入，照舊只提示找不到", async () => {
  vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
    added: 0, not_found: ["new@example.com"], invalid_role: [], invite_available: false, class: { id: "c1" },
  });
  const { container } = await mount();

  await addEmails(container, "new@example.com");

  expect(inviteNotice()).toBeNull();
  expect(toast.success).toHaveBeenCalledWith(expect.stringContaining(tt("ClassWorkspacePage.notFoundList", { list: "new@example.com" })));
});

test("不是有效 Email 的值留在視窗裡讓老師修", async () => {
  vi.spyOn(TeachingClassesService, "addStudents")
    .mockResolvedValueOnce({ added: 0, not_found: ["11056001", "new@example.com"], invalid_role: [], invite_available: true, class: { id: "c1" } })
    .mockResolvedValueOnce({ added: 1, not_found: [], invalid_role: [], invited: ["new@example.com"], invalid_email: ["11056001"], class: { id: "c1" } });
  const { container } = await mount();
  await addEmails(container, "11056001\nnew@example.com");

  await act(async () => {
    findButton(inviteNotice(), tt("UnregisteredInvite.action", { count: 2 })).click();
    await settle();
  });

  expect(dialogTextarea().value).toBe("11056001");
  expect(toast.warning).toHaveBeenCalledWith(tt("UnregisteredInvite.invalidEmailMsg", { count: 1, list: "11056001" }));
});

test("讀不出 Email 的值、停用或待審的帳號不會默默略過：提示裡說出原因", async () => {
  vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
    added: 1,
    not_found: [],
    invalid_role: [],
    invalid_email: ["11056001"],
    unavailable: [{ email: "off@example.com", reason: "inactive" }, { email: "wait@example.com", reason: "pending_review" }],
    invite_available: false,
    class: { id: "c1" },
  });
  const { container } = await mount();

  await addEmails(container, "ben@example.com\n11056001\noff@example.com\nwait@example.com");

  const [message] = toast.success.mock.calls.at(-1);
  expect(message).toContain(tt("RosterRefusal.invalidEmail", { list: "11056001" }));
  expect(message).toContain(tt("RosterRefusal.inactive", { list: "off@example.com" }));
  expect(message).toContain(tt("RosterRefusal.pending_review", { list: "wait@example.com" }));
});

test("匯入 CSV 有信箱還沒有帳號時，帶進加入學生的視窗讓老師決定", async () => {
  vi.spyOn(TeachingClassesService, "importStudents").mockResolvedValue({
    added: 3, not_found: ["a@example.com", "b@example.com"], invalid_role: [], invite_available: true, class: { id: "c1" },
  });
  const { container } = await mount();
  const fileInput = container.querySelector('input[type="file"]');
  Object.defineProperty(fileInput, "files", { configurable: true, value: [new File(["a"], "roster.csv", { type: "text/csv" })] });

  await act(async () => {
    fileInput.dispatchEvent(new Event("change", { bubbles: true }));
    await settle();
  });

  expect(dialogTextarea().value).toBe("a@example.com\nb@example.com");
  expect(inviteNotice().textContent).toContain(tt("UnregisteredInvite.title", { count: 2 }));
});

test("加入送出中：標題列的 × 與取消都不能關視窗，請求完成才關", async () => {
  let resolveAdd;
  const addStudents = vi.spyOn(TeachingClassesService, "addStudents")
    .mockImplementation(() => new Promise((resolve) => { resolveAdd = resolve; }));
  const { container } = await mount();

  await openAddDialog(container);
  typeInto(dialogTextarea(), "ben@example.com");
  await act(async () => {
    dialogTextarea().closest("form").requestSubmit();
    await settle();
  });
  expect(addStudents).toHaveBeenCalledTimes(1);

  const closeButton = document.body.querySelector(`button[aria-label="${tt("ClassWorkspacePage.closeAriaLabel")}"]`);
  const cancelButton = findButton(document.body, tt("ClassWorkspacePage.cancelBtn"));
  expect(closeButton.disabled).toBe(true);
  expect(cancelButton.disabled).toBe(true);

  await act(async () => {
    resolveAdd({ added: 1, not_found: [], invalid_role: [], class: { id: "c1" } });
    await settle();
  });
  /* 關閉有離場動畫：等視窗卸載，期間 × 與取消應已恢復可用 */
  for (let attempt = 0; attempt < 10 && dialogTextarea(); attempt += 1) {
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 100)); });
  }
  expect(dialogTextarea()).toBeNull();
});

test("名單上還沒註冊的學生有標記，已註冊的沒有", async () => {
  const { container } = await mount([
    AMY,
    { id: "s2", full_name: null, email: "new@example.com", registered: false, joined_at: "2026-12-01T00:00:00Z", machines: [] },
  ]);
  const rows = [...container.querySelectorAll('[data-guide="class-students-list"] article')];

  expect(rows[0].textContent).not.toContain(tt("UnregisteredInvite.badge"));
  expect(rows[1].textContent).toContain(tt("UnregisteredInvite.badge"));
});
