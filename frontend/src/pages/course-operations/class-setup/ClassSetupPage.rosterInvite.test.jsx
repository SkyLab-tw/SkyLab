// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 建立班級第二步：學生還沒註冊、老師卻要先把機器建好。
 * 找不到帳號的信箱先退回輸入框（打錯的要先看到），平台有開放註冊時多一個「先加入名單」：
 * 確認後才替這些信箱留帳號並排進名單，名單上標出誰還沒註冊。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeAll, expect, test, vi } from "vitest";

const toast = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn(), info: vi.fn() }));
vi.mock("../../../hooks/useToast", () => ({ useToast: () => toast }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => async () => true }));
vi.mock("../../../contexts/UnsavedChangesContext", () => ({
  useUnsavedChanges: () => ({ confirmLeave: async () => true }),
  useUnsavedChangesGuard: () => {},
}));

import ClassSetupPage from "./ClassSetupPage";
import { withQueryClient } from "../../../queries/testing";
import { TeachingClassesService } from "../../../services/teachingClasses";
import { CourseEnvironmentsService } from "../../../services/courseEnvironments";
import i18n from "../../../i18n";

// en／ja 語系檔用到才載入；這裡要檢查三語都有 key，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* i18n.t 找不到 key 時會回傳 key 本身，單純比對 t(key) 抓不到漏翻；先確認三個語系都有這個 key */
const tt = (key, options) => {
  for (const lng of ["zh-TW", "en", "ja"]) {
    expect(i18n.getResource(lng, "teaching", key), `${lng} teaching.json 缺少 ${key}`).toBeTypeOf("string");
  }
  return i18n.t(key, { ns: "teaching", ...options });
};

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
  vi.restoreAllMocks();
  Object.values(toast).forEach((fn) => fn.mockClear());
});

/* TanStack Query 的通知走 setTimeout(0)：先等一個 timer tick 再清 microtask */
async function flush() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  for (let i = 0; i < 5; i += 1) await Promise.resolve();
}

function baseClass(overrides = {}) {
  return {
    id: "c1",
    name: "網路實務",
    start_date: "2026-12-07",
    end_date: "2027-01-10",
    weekday: 0,
    start_time: "13:10:00",
    end_time: "16:00:00",
    students: [],
    machine_nodes: [],
    weeks: [],
    ...overrides,
  };
}

const NEW_STUDENT = { id: "s9", email: "new@example.edu", full_name: null, registered: false };

let currentSearch = "";
function LocationProbe() {
  currentSearch = useLocation().search;
  return null;
}

async function mount(savedClass = baseClass()) {
  vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
  vi.spyOn(TeachingClassesService, "get").mockResolvedValue(savedClass);
  window.scrollTo = vi.fn();
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={["/class-setup?classId=c1&step=2"]}>
        <ClassSetupPage />
        <LocationProbe />
      </MemoryRouter>,
    ));
  });
  await act(async () => {
    await flush();
    await flush();
  });
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return container;
}

function typeInto(textarea, value) {
  const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
  act(() => {
    setter.call(textarea, value);
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
}

function findButton(root, label) {
  return [...root.querySelectorAll("button")].find((button) => button.textContent.includes(label));
}

async function clickAndSettle(button) {
  await act(async () => {
    button.click();
    await flush();
    await flush();
  });
}

async function submitEmails(container, value) {
  typeInto(container.querySelector("textarea"), value);
  await clickAndSettle(findButton(container, tt("ClassSetupPage.saveAndNextBtn")));
}

const inviteNotice = (container) => container.querySelector('[data-guide="class-unregistered-invite"]');

test("找不到帳號的信箱先退回輸入框，並說明可以先加入名單", async () => {
  const addStudents = vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
    added: 0, not_found: ["new@example.edu"], invalid_role: [], invite_available: true, class: baseClass(),
  });
  const container = await mount();

  await submitEmails(container, "new@example.edu");

  // 第一次不帶旗標：打錯的信箱不會默默變成一個帳號和一套機器
  expect(addStudents).toHaveBeenCalledWith("c1", ["new@example.edu"]);
  expect(currentSearch).toContain("step=2");
  expect(container.querySelector("textarea").value).toBe("new@example.edu");
  expect(inviteNotice(container).textContent).toContain(tt("UnregisteredInvite.title", { count: 1 }));
});

test("按「先加入」後學生排進名單並標成尚未註冊，輸入框清空，留在第二步讓老師確認", async () => {
  const addStudents = vi.spyOn(TeachingClassesService, "addStudents")
    .mockResolvedValueOnce({ added: 0, not_found: ["new@example.edu"], invalid_role: [], invite_available: true, class: baseClass() })
    .mockResolvedValueOnce({
      added: 1, not_found: [], invalid_role: [], invited: ["new@example.edu"], invalid_email: [],
      class: baseClass({ students: [NEW_STUDENT] }),
    });
  const container = await mount();
  await submitEmails(container, "new@example.edu");

  await clickAndSettle(findButton(inviteNotice(container), tt("UnregisteredInvite.action", { count: 1 })));

  expect(addStudents).toHaveBeenLastCalledWith("c1", ["new@example.edu"], { inviteUnregistered: true });
  expect(container.querySelector("textarea").value).toBe("");
  expect(container.querySelector("textarea").getAttribute("aria-invalid")).toBe("false");
  expect(inviteNotice(container)).toBeNull();
  expect(toast.success).toHaveBeenCalledWith(tt("UnregisteredInvite.addedMsg", { count: 1 }));
  const roster = container.querySelector('[data-guide="class-setup-roster"]');
  expect(roster.textContent).toContain("new@example.edu");
  expect(roster.textContent).toContain(tt("UnregisteredInvite.badge"));
  expect(currentSearch).toContain("step=2");
});

test("先加入時剛好有人用那個信箱註冊、帳號卻還在等審核：留在輸入框並說出原因", async () => {
  vi.spyOn(TeachingClassesService, "addStudents")
    .mockResolvedValueOnce({ added: 0, not_found: ["new@example.edu", "wait@example.edu"], invalid_role: [], invite_available: true, class: baseClass() })
    .mockResolvedValueOnce({
      added: 1, not_found: [], invalid_role: [], invited: ["new@example.edu"], invalid_email: [],
      unavailable: [{ email: "wait@example.edu", reason: "pending_review" }],
      class: baseClass({ students: [NEW_STUDENT] }),
    });
  const container = await mount();
  await submitEmails(container, "new@example.edu\nwait@example.edu");

  await clickAndSettle(findButton(inviteNotice(container), tt("UnregisteredInvite.action", { count: 2 })));

  expect(container.querySelector("textarea").value).toBe("wait@example.edu");
  expect(container.querySelector("textarea").getAttribute("aria-invalid")).toBe("true");
  const [message] = toast.warning.mock.calls.at(-1);
  expect(message).toContain(tt("UnregisteredInvite.addedMsg", { count: 1 }));
  expect(message).toContain(tt("RosterRefusal.pending_review", { list: "wait@example.edu" }));
});

test("平台沒有開放註冊時不提供先加入", async () => {
  vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
    added: 0, not_found: ["new@example.edu"], invalid_role: [], invite_available: false, class: baseClass(),
  });
  const container = await mount();

  await submitEmails(container, "new@example.edu");

  expect(inviteNotice(container)).toBeNull();
  expect(container.querySelector("textarea").value).toBe("new@example.edu");
});

test("讀不出 Email 的值、停用或待審的帳號留在輸入框，說出原因，不會默默進下一步", async () => {
  vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
    added: 1,
    not_found: [],
    invalid_role: [],
    invalid_email: ["11056001"],
    unavailable: [{ email: "off@example.edu", reason: "inactive" }, { email: "wait@example.edu", reason: "pending_review" }],
    invite_available: false,
    class: baseClass(),
  });
  const container = await mount();

  await submitEmails(container, "ok@example.edu\n11056001\noff@example.edu\nwait@example.edu");

  expect(currentSearch).toContain("step=2");
  expect(container.querySelector("textarea").value).toBe("11056001\noff@example.edu\nwait@example.edu");
  const [message] = toast.warning.mock.calls.at(-1);
  expect(message).toContain(tt("RosterRefusal.invalidEmail", { list: "11056001" }));
  expect(message).toContain(tt("RosterRefusal.inactive", { list: "off@example.edu" }));
  expect(message).toContain(tt("RosterRefusal.pending_review", { list: "wait@example.edu" }));
});

test("匯入 CSV 時整班都還沒註冊：全部退回輸入框，一次先加入", async () => {
  vi.spyOn(TeachingClassesService, "importStudents").mockResolvedValue({
    added: 0, not_found: ["a@example.edu", "b@example.edu"], invalid_role: [], invite_available: true, class: baseClass(),
  });
  const container = await mount();
  const fileInput = container.querySelector('input[type="file"]');
  Object.defineProperty(fileInput, "files", { configurable: true, value: [new File(["a"], "roster.csv", { type: "text/csv" })] });

  await act(async () => {
    fileInput.dispatchEvent(new Event("change", { bubbles: true }));
    await flush();
  });

  expect(container.querySelector("textarea").value).toBe("a@example.edu\nb@example.edu");
  expect(inviteNotice(container).textContent).toContain(tt("UnregisteredInvite.title", { count: 2 }));
});

test("已註冊的學生不標記", async () => {
  const container = await mount(baseClass({
    students: [{ id: "s1", email: "amy@example.edu", full_name: "Amy", registered: true }, NEW_STUDENT],
  }));
  const rows = [...container.querySelectorAll('[data-guide="class-setup-roster"] li')];

  expect(rows[0].textContent).not.toContain(tt("UnregisteredInvite.badge"));
  expect(rows[1].textContent).toContain(tt("UnregisteredInvite.badge"));
});
