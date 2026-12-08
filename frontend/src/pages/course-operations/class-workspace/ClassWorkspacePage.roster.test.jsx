// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 學生名單的工具列與鎖定狀態：標題、人數與機器數、搜尋、匯入／加入同一列；
 * 送出建機後（不是準備中）不擺停用鈕，改一行鎖定說明，也不留移除那一欄。
 * 班級可以上課（active）後例外：老師還能補加學生，只留一顆加入學生，
 * 補加的學生在名單上有標記、看得到機器建到哪裡，失敗了可以單獨重試。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { toast } from "sonner";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { Students } from "./ClassWorkspacePage";
import { withQueryClient } from "../../../queries/testing";
import { TeachingClassesService } from "../../../services/teachingClasses";
import i18n from "../../../i18n";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));

// en／ja 語系檔用到才載入；新加的 key 要檢查三語都有，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

const tr = (key, options) => i18n.t(`ClassWorkspacePage.${key}`, { ns: "teaching", ...options });
/* i18n.t 找不到 key 時回傳 key 本身，畫面與斷言會一起拿到同一個字串而誤過；先確認三個語系都有 */
const trChecked = (key, options) => {
  for (const lng of ["zh-TW", "en", "ja"]) {
    expect(i18n.getResource(lng, "teaching", `ClassWorkspacePage.${key}`), `${lng} teaching.json 缺少 ClassWorkspacePage.${key}`).toBeTypeOf("string");
  }
  return tr(key, options);
};

const STUDENTS = [
  { id: "s1", full_name: "Amy", email: "amy@example.com", joined_at: "2026-08-30T00:00:00Z", machines: [{ vmid: 101, status: "completed" }] },
  { id: "s2", full_name: "Ben", email: "ben@example.com", joined_at: "2026-08-30T00:00:00Z", machines: [{ vmid: 102, status: "completed" }] },
];

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
  vi.restoreAllMocks();
  Object.values(toast).forEach((fn) => fn.mockClear());
});

async function mount(status, overrides = {}, onRefresh = () => {}, { isAdmin = false } = {}) {
  const item = { id: "c1", status, students: STUDENTS, nodes: [{ id: "n1", name: "Web" }], readyMachines: 2, totalMachines: 2, lateJoin: { limit: 5, used: 0 }, ...overrides };
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(withQueryClient(<Students item={item} isAdmin={isAdmin} onRefresh={onRefresh} />));
  });
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return container;
}

/* 按鈕的 textContent 含圖示名稱（MIcon 的連字），所以比對用「包含」 */
const buttonLabels = (container) => [...container.querySelectorAll("button")].map((button) => button.textContent);
const findButton = (container, label) => [...container.querySelectorAll("button")].find((button) => button.textContent.includes(label));
const rowsOf = (container) => [...container.querySelectorAll('[data-guide="class-students-list"] article')];

async function settle() {
  for (let i = 0; i < 8; i += 1) await Promise.resolve();
}

async function click(button) {
  await act(async () => {
    button.click();
    await settle();
  });
}

test("準備中的班級：標題、人數、搜尋、匯入與加入在同一列，每列有移除鈕", async () => {
  const container = await mount("planning");
  const heading = container.querySelector("h2");
  expect(heading.textContent).toBe(tr("studentsTitle"));
  const toolbar = heading.closest("div").parentElement;
  expect(toolbar.textContent).toContain(tr("peopleCountUnit", { count: 2 }));
  expect(toolbar.textContent).toContain(tr("machinesReadyShort", { ready: 2, total: 2 }));
  expect(toolbar.querySelector('input[type="search"], input[placeholder]')).toBeTruthy();
  expect(toolbar.querySelector('[data-guide="class-students-actions"]')).toBeTruthy();
  expect(buttonLabels(toolbar).join("|")).toContain(tr("addStudentsBtn"));

  // 只有一個標題：名單面板不再重複「成員列表（N 人）」
  expect(container.querySelectorAll("h2")).toHaveLength(1);
  expect(container.querySelector('[data-guide="class-students-list"]').contains(heading)).toBe(false);
  expect(container.querySelectorAll('[data-guide="class-students-remove"]')).toHaveLength(2);
});

test("送出建機、等待審核中：名單整個鎖住，不擺停用的匯入／加入鈕，改一行鎖定說明；移除欄連空欄都不留", async () => {
  const container = await mount("pending_review");
  expect(container.querySelector('[data-guide="class-students-actions"]')).toBeNull();
  expect(container.textContent).toContain(tr("rosterLockedNote"));
  expect(buttonLabels(container).some((label) => label.includes(tr("importCsvBtn")))).toBe(false);
  expect(buttonLabels(container).some((label) => label.includes(tr("addStudentsBtn")))).toBe(false);
  expect([...container.querySelectorAll("button")].some((button) => button.disabled)).toBe(false);

  const rows = rowsOf(container);
  expect(rows).toHaveLength(2);
  // 學生、VMID、機器、加入日期，沒有第 5 格
  expect(rows[0].children).toHaveLength(4);
  expect(container.querySelector('[data-guide="class-students-remove"]')).toBeNull();
});

/* 老師自己也拿一套和學生相同的機器：建立班級時預設就有，名單還能改的時候可以取消 */
const instructorToggle = (container) => container.querySelector('[data-guide="class-instructor-machine"] input[type="checkbox"]');

test("準備中的班級：名單上方可以決定老師要不要一套機器，改了立刻存並更新班級", async () => {
  const saved = { id: "c1", instructor_machine: null };
  const save = vi.spyOn(TeachingClassesService, "setInstructorMachine").mockResolvedValue(saved);
  const onRefresh = vi.fn();
  const container = await mount("planning", { instructorMachine: { user_id: "t1", machines: [] } }, onRefresh);

  expect(instructorToggle(container).checked).toBe(true);
  // 放在名單面板外面：一位學生都還沒有（面板是空狀態）時也看得到
  expect(container.querySelector('[data-guide="class-students-list"]').contains(instructorToggle(container))).toBe(false);

  await act(async () => {
    instructorToggle(container).click();
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });

  expect(save).toHaveBeenCalledWith("c1", false);
  expect(onRefresh).toHaveBeenCalledWith(saved);
});

test("沒有老師那一套的草稿（修正前建的班級）：顯示成沒勾，可以自己勾起來", async () => {
  const container = await mount("planning");

  expect(instructorToggle(container).checked).toBe(false);
  expect(instructorToggle(container).disabled).toBe(false);
});

test("送出建機後有老師那一套：不擺勾選，在機器數旁邊註明含老師的一套", async () => {
  const container = await mount("active", {
    instructorMachine: { user_id: "t1", machines: [{ vmid: 90, status: "completed" }] },
    readyMachines: 3,
    totalMachines: 3,
  });

  expect(instructorToggle(container)).toBeNull();
  expect(container.querySelector("h2").closest("div").textContent).toContain(trChecked("instructorSetIncluded"));
});

test("送出建機後沒有老師那一套：不多寫那句註明", async () => {
  const container = await mount("active");

  expect(instructorToggle(container)).toBeNull();
  expect(container.textContent).not.toContain(trChecked("instructorSetIncluded"));
});

/* ── 班級可以上課後補加學生 ── */

const CAT_BUILDING = { id: "s3", full_name: "Cat", email: "cat@example.com", joined_at: "2026-12-06T00:00:00Z", late_joined: true, machines: [] };
const DAN_FAILED = { id: "s4", full_name: "Dan", email: "dan@example.com", joined_at: "2026-12-06T00:00:00Z", late_joined: true, machines: [{ vmid: 104, status: "failed" }] };

test("可以上課的班級：只留一顆加入學生，沒有匯入與移除，說明還能補加幾位", async () => {
  const container = await mount("active", { lateJoin: { limit: 5, used: 1 } });
  const actions = container.querySelector('[data-guide="class-students-actions"]');

  expect(findButton(actions, tr("addStudentsBtn")).disabled).toBe(false);
  expect(buttonLabels(container).some((label) => label.includes(tr("importCsvBtn")))).toBe(false);
  expect(buttonLabels(container).some((label) => label.includes(tr("importGroupBtn")))).toBe(false);
  expect(actions.textContent).toContain(trChecked("lateJoinNote", { count: 4 }));
  expect(container.textContent).not.toContain(tr("rosterLockedNote"));
  expect(container.querySelector('[data-guide="class-students-remove"]')).toBeNull();
  // 名單照樣是鎖定的四欄
  expect(rowsOf(container)[0].children).toHaveLength(4);
});

test("老師補加到上限：加入鈕停用，並說明原因", async () => {
  const container = await mount("active", { lateJoin: { limit: 5, used: 5 } });

  expect(findButton(container, tr("addStudentsBtn")).disabled).toBe(true);
  expect(container.textContent).toContain(trChecked("lateJoinLimitReached", { limit: 5 }));
});

test("teacher on a class with limit 0 is told only admins can add", async () => {
  const container = await mount("active", { lateJoin: { limit: 0, used: 0 } });

  expect(findButton(container, tr("addStudentsBtn")).disabled).toBe(true);
  expect(container.textContent).toContain(trChecked("lateJoinAdminOnly"));
  expect(container.textContent).not.toContain(trChecked("lateJoinLimitReached", { limit: 0 }));
});

test("管理員不受補加上限限制", async () => {
  const container = await mount("active", { lateJoin: { limit: 0, used: 0 } }, undefined, { isAdmin: true });

  expect(findButton(container, tr("addStudentsBtn")).disabled).toBe(false);
  expect(container.textContent).toContain(trChecked("lateJoinNoteUnlimited"));
});

test("補加的學生：姓名旁有標記，機器欄顯示建到哪裡，建失敗的那位才有重試", async () => {
  const container = await mount("active", { students: [...STUDENTS, CAT_BUILDING, DAN_FAILED], lateJoin: { limit: 5, used: 2 } });
  const rows = rowsOf(container);

  expect(rows[0].textContent).not.toContain(trChecked("lateJoinBadge"));
  expect(rows[2].textContent).toContain(tr("lateJoinBadge"));
  expect(rows[2].textContent).toContain(trChecked("lateJoinBuilding", { ready: 0, total: 1 }));
  expect(rows[3].textContent).toContain(tr("lateJoinBadge"));
  expect(rows[3].textContent).toContain(trChecked("lateJoinMachineFailed", { ready: 0, total: 1 }));
  expect(buttonLabels(container).filter((label) => label.includes(trChecked("lateJoinRetryBtn")))).toHaveLength(1);
  expect(findButton(rows[3], tr("lateJoinRetryBtn"))).toBeTruthy();
});

test("補加的學生機器都建好、只有網路設定失敗：顯示網路設定失敗，可以重試；都好了就照一般就緒", async () => {
  const students = [
    ...STUDENTS,
    { ...CAT_BUILDING, machines: [{ vmid: 103, status: "completed" }], late_join_failed: true },
    { ...DAN_FAILED, machines: [{ vmid: 104, status: "completed" }] },
  ];
  const container = await mount("active", { students, lateJoin: { limit: 5, used: 2 } });
  const rows = rowsOf(container);

  expect(rows[2].textContent).toContain(trChecked("lateJoinNetworkFailed"));
  expect(findButton(rows[2], tr("lateJoinRetryBtn"))).toBeTruthy();
  expect(rows[3].textContent).toContain(tr("readyCountLabel", { ready: 1, total: 1 }));
  expect(findButton(rows[3], tr("lateJoinRetryBtn"))).toBeUndefined();
});

test("補加的學生機器都建好、網路還沒套完：顯示設定網路中，不是就緒、也沒有重試", async () => {
  const built = (extra) => ({ ...CAT_BUILDING, machines: [{ vmid: 103, status: "completed" }], ...extra });
  const students = [
    ...STUDENTS,
    built({ id: "s3", email: "cat@example.com", late_join_pending: true }),
    /* 上一次網路設定失敗、這次又在套：以還在套為準 */
    built({ id: "s4", email: "dan@example.com", full_name: "Dan", late_join_pending: true, late_join_failed: true }),
  ];
  const container = await mount("active", { students, lateJoin: { limit: 5, used: 2 } });
  const rows = rowsOf(container);

  for (const row of rows.slice(2)) {
    expect(row.textContent).toContain(trChecked("lateJoinNetworkPending"));
    expect(row.textContent).not.toContain(tr("readyCountLabel", { ready: 1, total: 1 }));
    expect(row.textContent).not.toContain(tr("lateJoinNetworkFailed"));
    expect(findButton(row, tr("lateJoinRetryBtn"))).toBeUndefined();
  }
});

test("按重試：送出那位學生的重試、用回應更新班級並提示", async () => {
  const retry = vi.spyOn(TeachingClassesService, "retryStudentMachines").mockResolvedValue({ id: "c1" });
  const onRefresh = vi.fn();
  const container = await mount("active", { students: [...STUDENTS, CAT_BUILDING, DAN_FAILED], lateJoin: { limit: 5, used: 2 } }, onRefresh);

  await click(findButton(rowsOf(container)[3], tr("lateJoinRetryBtn")));

  expect(retry).toHaveBeenCalledWith("c1", "s4");
  expect(onRefresh).toHaveBeenCalledWith({ id: "c1" });
  expect(toast.success).toHaveBeenCalledWith(trChecked("lateJoinRetryStarted"));
});

test("重試被拒：提示後端的訊息，沒有訊息時提示重試失敗", async () => {
  vi.spyOn(TeachingClassesService, "retryStudentMachines")
    .mockRejectedValueOnce(new Error("網路設定又失敗了"))
    .mockRejectedValueOnce({});
  const onRefresh = vi.fn();
  const container = await mount("active", { students: [...STUDENTS, DAN_FAILED], lateJoin: { limit: 5, used: 1 } }, onRefresh);

  await click(findButton(container, tr("lateJoinRetryBtn")));
  expect(toast.error).toHaveBeenLastCalledWith("網路設定又失敗了");

  await click(findButton(container, tr("lateJoinRetryBtn")));
  expect(toast.error).toHaveBeenLastCalledWith(trChecked("lateJoinRetryFailed"));
  expect(onRefresh).not.toHaveBeenCalled();
});

test("封存的班級：補加的學生只留標記，機器被回收也不顯示建立失敗、沒有重試", async () => {
  const reclaimed = { ...DAN_FAILED, machines: [{ vmid: 104, status: "reclaimed" }] };
  const container = await mount("archived", { students: [...STUDENTS, reclaimed] });
  const rows = rowsOf(container);

  expect(rows[2].textContent).toContain(trChecked("lateJoinBadge"));
  expect(rows[2].textContent).toContain(tr("readyCountLabel", { ready: 0, total: 1 }));
  expect(container.textContent).not.toContain(trChecked("lateJoinMachineFailed", { ready: 0, total: 1 }));
  expect(buttonLabels(container).some((label) => label.includes(tr("lateJoinRetryBtn")))).toBe(false);
  expect(container.textContent).toContain(tr("rosterLockedNote"));
  expect(container.querySelector('[data-guide="class-students-actions"]')).toBeNull();
});

test("可以上課的班級：加入視窗說明加入後的後果，送出鈕寫加入並建立機器", async () => {
  const container = await mount("active");

  await click(findButton(container, tr("addStudentsBtn")));

  expect(document.body.textContent).toContain(trChecked("lateJoinDialogNote"));
  expect(buttonLabels(document.body)).toContain(trChecked("lateJoinSubmitBtn"));
  // 輸入框指向那段說明，報讀輸入框時會一起念出後果
  const noteId = document.body.querySelector("textarea").getAttribute("aria-describedby");
  expect(noteId).toBeTruthy();
  // 警示圖示是 aria-hidden，報讀時不念；說明只看其餘的文字
  const note = document.getElementById(noteId);
  const spoken = [...note.childNodes].filter((node) => node.getAttribute?.("aria-hidden") !== "true").map((node) => node.textContent).join("");
  expect(spoken).toBe(trChecked("lateJoinDialogNote"));
});

test("準備中的班級：加入視窗沒有補加的說明，輸入框也不指向它", async () => {
  const container = await mount("planning");

  await click(findButton(container, tr("addStudentsBtn")));

  expect(document.body.textContent).not.toContain(trChecked("lateJoinDialogNote"));
  expect(document.body.querySelector("textarea").hasAttribute("aria-describedby")).toBe(false);
});

test("可以上課的班級：加入時不提供先加入名單，查不到的信箱照舊列在提示裡", async () => {
  /* 後端在可以上課的班級一律回 invite_available: false；這裡故意給 true，確認畫面本身也不提供先加入 */
  const addStudents = vi.spyOn(TeachingClassesService, "addStudents").mockResolvedValue({
    added: 1, not_found: ["new@example.com"], invalid_role: [], invited: [], invalid_email: [], invite_available: true, class: { id: "c1" },
  });
  const onRefresh = vi.fn();
  const container = await mount("active", {}, onRefresh);
  await click(findButton(container, tr("addStudentsBtn")));

  const textarea = document.body.querySelector("textarea");
  const setValue = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, "value").set;
  act(() => {
    setValue.call(textarea, "cat@example.com\nnew@example.com");
    textarea.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => {
    textarea.closest("form").requestSubmit();
    await settle();
  });

  expect(addStudents).toHaveBeenCalledWith("c1", ["cat@example.com", "new@example.com"]);
  expect(addStudents).toHaveBeenCalledTimes(1);
  expect(onRefresh).toHaveBeenCalledWith({ id: "c1" });
  expect(document.body.querySelector('[data-guide="class-unregistered-invite"]')).toBeNull();
  const message = toast.success.mock.lastCall[0];
  expect(message).toContain(trChecked("lateJoinAddedToast", { count: 1 }));
  expect(message).toContain(tr("notFoundList", { list: "new@example.com" }));
});
