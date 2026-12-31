// @vitest-environment happy-dom

/*
 * 一週上好幾次的課，學生看到的每次上課要分得出是哪一次：
 * 課程頁的每週內容、「本週課程」與單週頁的頁首都帶星期（「第 1 週 · 週四」）。
 * 這裡用真的翻譯檔，直接比畫面上的字。
 */

import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

const courses = {
  listClasses: vi.fn(),
  listSchedule: vi.fn(),
  getClass: vi.fn(),
  getAiAssignments: vi.fn(),
  getWeeklyTasks: vi.fn(),
  getPracticeMachines: vi.fn(),
  updateAssignmentCompletion: vi.fn(),
};
const resources = { list: vi.fn(), get: vi.fn(), start: vi.fn() };

vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn() } }));
vi.mock("../../../../services/courses", () => ({ CoursesService: courses }));
vi.mock("../../../../services/resources", () => ({ ResourcesService: resources }));
vi.mock("../../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: vi.fn().mockResolvedValue([]) } }));
vi.mock("../../resources/TerminalDialog", () => ({ default: () => null }));
vi.mock("../../resources/VncDialog", () => ({ default: () => null }));

const { default: StudentCoursePage } = await import("./StudentCoursePage");
const { default: StudentWeekPage } = await import("../../courses/StudentWeekPage");
const { createTestQueryClient, withQueryClient } = await import("../../../../queries/testing");
const { default: i18n } = await import("../../../../i18n");

let host, root;
/* TanStack Query 以 macrotask 批次通知，等一個 timer tick 再看畫面 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}
async function render(path) {
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/courses/:classId" element={<StudentCoursePage />} />
        <Route path="/courses/:classId/weeks/:weekId" element={<StudentWeekPage />} />
      </Routes>
    </MemoryRouter>,
    createTestQueryClient(),
  )));
  await flush();
  await flush();
}

/* 每週二 13:10–16:00、週四 09:10–12:00 的課；2026-09-08 是週二 */
const meeting = (id, date, weekday, start, title, end = "16:00:00") => ({
  id, week_number: 1, session_date: date, weekday, start_time: start, end_time: end,
  label_detail: "weekday", title, checkpoints: [], files: [],
});
const TUESDAY = meeting("w1-tue", "2026-09-08", 1, "13:10:00", "Linux 權限");
const THURSDAY = meeting("w1-thu", "2026-09-10", 3, "09:10:00", "防火牆", "12:00:00");

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  // 只換掉 Date：2026-09-10（四）台北時間上午十點
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-09-10T10:00:00+08:00"));
  courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux 實務" }]);
  courses.listSchedule.mockResolvedValue([]);
  courses.getClass.mockResolvedValue({ id: "class-1", title: "Linux 實務" });
  courses.getAiAssignments.mockResolvedValue([]);
  courses.getWeeklyTasks.mockResolvedValue([TUESDAY, THURSDAY]);
  courses.getPracticeMachines.mockResolvedValue([]);
  resources.list.mockResolvedValue([]);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.useRealTimers();
});

it("lists each meeting of a twice-a-week course with its weekday", async () => {
  await render("/courses/class-1");

  const rows = [...host.querySelectorAll('[data-guide="course-week-open"]')].map((row) => row.textContent);
  expect(rows).toHaveLength(2);
  expect(rows[0]).toContain("第 1 週 · 週二 · 2026-09-08");
  expect(rows[1]).toContain("第 1 週 · 週四 · 2026-09-10");
  // 同一週的兩次上課是兩列：數的是幾次上課，不是幾週
  expect(host.textContent).toContain("2 次上課的任務");
  expect(host.textContent).not.toContain("2 週任務");
});

it("says which meeting is this week's class", async () => {
  await render("/courses/class-1");

  // 今天是週四：本週課程是週四那一次，不是整週都停在週二
  expect(host.textContent).toContain("第 1 週 · 週四：防火牆");
});

it("shows the time of the meeting named in this week's panel, not the next one from the schedule", async () => {
  // 週三：本週進度停在最近上過的週二那次，課表 API 卻回下一次（週四）的時段
  vi.setSystemTime(new Date("2026-09-09T10:00:00+08:00"));
  courses.listSchedule.mockResolvedValue([{
    id: "class-1", state: "upcoming",
    start_at: "2026-09-10T09:10:00+08:00", end_at: "2026-09-10T12:00:00+08:00",
    teacher: "王老師", location: "資訊館 301",
  }]);
  await render("/courses/class-1");

  expect(host.textContent).toContain("第 1 週 · 週二：Linux 權限");
  expect(host.textContent).toContain("13:10–16:00");
  expect(host.textContent).not.toContain("09:10–12:00");
  // 老師與地點仍取課表
  expect(host.textContent).toContain("王老師");
  expect(host.textContent).toContain("資訊館 301");
});

it("names the meeting in the header of its own page", async () => {
  await render("/courses/class-1/weeks/w1-thu");

  const header = host.querySelector('[data-guide="course-week-header"]');
  expect(header.textContent).toContain("防火牆");
  expect(header.textContent).toContain("第 1 週 · 週四 · 2026年9月10日");
});

it("keeps the plain week number for a once-a-week course", async () => {
  courses.getWeeklyTasks.mockResolvedValue([{ ...TUESDAY, label_detail: "week" }]);
  await render("/courses/class-1");

  const [row] = [...host.querySelectorAll('[data-guide="course-week-open"]')].map((item) => item.textContent);
  expect(row).toContain("第 1 週 · 2026-09-08");
  expect(row).not.toContain("週二");
  expect(host.textContent).toContain("1 週任務");
});

it("counts sessions in English and Japanese too", async () => {
  await i18n.loadLanguages(["en", "ja"]);
  const t = (lng, count) => i18n.t("StudentCoursePage.sessionsSummary", { ns: "personal", lng, count });
  expect(t("en", 2)).toBe("Tasks for 2 sessions");
  expect(t("en", 1)).toBe("Tasks for 1 session");
  expect(t("ja", 2)).toBe("授業 2 回分のタスク");
});
