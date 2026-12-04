// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 學生名單的工具列與鎖定狀態：標題、人數與機器數、搜尋、匯入／加入同一列；
 * 送出建機後（不是準備中）不擺停用鈕，改一行鎖定說明，也不留移除那一欄。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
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
});

async function mount(status, overrides = {}, onRefresh = () => {}) {
  const item = { id: "c1", status, students: STUDENTS, nodes: [{ id: "n1", name: "Web" }], readyMachines: 2, totalMachines: 2, ...overrides };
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
  return container;
}

const buttonLabels = (container) => [...container.querySelectorAll("button")].map((button) => button.textContent);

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

test("送出建機後：不擺停用的匯入／加入鈕，改一行鎖定說明；移除欄連空欄都不留", async () => {
  const container = await mount("active");
  expect(container.querySelector('[data-guide="class-students-actions"]')).toBeNull();
  expect(container.textContent).toContain(tr("rosterLockedNote"));
  expect(buttonLabels(container).some((label) => label.includes(tr("importCsvBtn")))).toBe(false);
  expect([...container.querySelectorAll("button")].some((button) => button.disabled)).toBe(false);

  const rows = container.querySelectorAll('[data-guide="class-students-list"] article');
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
