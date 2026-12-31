// @vitest-environment happy-dom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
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

/* t 必須是穩定參考：頁面的載入 effect 依賴 t */
const translation = { t: (key) => key, i18n: { language: "zh-TW" } };
vi.mock("react-i18next", async (original) => ({ ...await original(),
  useTranslation: () => translation,
}));
vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn() } }));
vi.mock("../../../../services/courses", () => ({ CoursesService: courses }));
vi.mock("../../../../services/resources", () => ({ ResourcesService: resources }));
vi.mock("../../../../services/quickPractice", () => ({ QuickPracticeService: { listMySessions: vi.fn().mockResolvedValue([]) } }));
vi.mock("../../resources/TerminalDialog", () => ({ default: () => null }));
vi.mock("../../resources/VncDialog", () => ({ default: () => null }));

const { default: StudentCoursePage } = await import("./StudentCoursePage");
const { default: StudentWeekPage } = await import("../../courses/StudentWeekPage");
const { createTestQueryClient, withQueryClient } = await import("../../../../queries/testing");
const { courseKeys } = await import("../../../../queries/courses");

let host, root, client;
function Location() { return <output>{useLocation().pathname}</output>; }
/* TanStack Query 以 macrotask 批次通知，等一個 timer tick 再看畫面 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}
async function render(path) {
  client = createTestQueryClient();
  await act(async () => root.render(withQueryClient(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/courses/:classId" element={<StudentCoursePage />} />
        <Route path="/courses/:classId/weeks/:weekId" element={<StudentWeekPage />} />
        <Route path="*" element={null} />
      </Routes>
      <Location />
    </MemoryRouter>,
    client,
  )));
  /* 兩段載入：課程清單回來才知道要抓哪門課的任務與機器 */
  await flush();
  await flush();
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.clearAllMocks();
  courses.listSchedule.mockResolvedValue([]);
  courses.getClass.mockResolvedValue({ id: "class-1", title: "Linux course" });
  courses.getAiAssignments.mockResolvedValue([]);
  courses.getWeeklyTasks.mockResolvedValue([]);
  courses.getPracticeMachines.mockResolvedValue([]);
  resources.list.mockResolvedValue([]);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => { await act(async () => root.unmount()); host.remove(); });

it("shows the load-failure notice when only the course list fails", async () => {
  courses.listClasses.mockRejectedValue(new Error("500"));
  await render("/courses/1");
  expect(host.textContent).toContain("StudentCoursePage.noticeTitle");
});

it("shows the load-failure notice instead of an empty task state when AI assignments fail", async () => {
  courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux course" }]);
  courses.getAiAssignments.mockRejectedValue(new Error("500"));
  await render("/courses/class-1");
  expect(host.textContent).toContain("StudentCoursePage.noticeTitle");
  expect(host.textContent).not.toContain("StudentCoursePage.emptyNoTasksTitle");
});

it("shows the load-failure notice instead of empty states when weekly tasks fail", async () => {
  courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux course" }]);
  courses.getWeeklyTasks.mockRejectedValue(new Error("500"));
  await render("/courses/class-1");
  expect(host.textContent).toContain("StudentCoursePage.noticeTitle");
  expect(host.textContent).not.toContain("StudentCoursePage.emptyNoTasksTitle");
  expect(host.textContent).not.toContain("StudentCoursePage.thisWeekNone");
});

it("shows the load-failure notice when the schedule fails", async () => {
  courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux course" }]);
  courses.listSchedule.mockRejectedValue(new Error("500"));
  await render("/courses/class-1");
  expect(host.textContent).toContain("StudentCoursePage.noticeTitle");
});

it("shows the load-failure notice when practice machines fail", async () => {
  courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux course" }]);
  courses.getPracticeMachines.mockRejectedValue(new Error("500"));
  await render("/courses/class-1");
  expect(host.textContent).toContain("StudentCoursePage.noticeTitle");
});

it("shows not-found for a course id that is not in my classes, without loading another course", async () => {
  courses.listClasses.mockResolvedValue([{ id: 2, title: "Course B" }, { id: 3, title: "Course C" }]);
  courses.listSchedule.mockResolvedValue([
    { id: 3, title: "Course C", state: "now", start_at: "2026-09-09T03:00:00Z", end_at: "2026-09-09T05:00:00Z" },
  ]);
  await render("/courses/1");
  expect(host.textContent).toContain("StudentCoursePage.notFoundTitle");
  expect(host.textContent).not.toContain("Course B");
  expect(host.textContent).not.toContain("Course C");
  expect(courses.getWeeklyTasks).not.toHaveBeenCalled();
  expect(courses.getAiAssignments).not.toHaveBeenCalled();
  /* 頁首的「返回我的課程」還在，空狀態不重複放同一顆鈕 */
  const back = [...host.querySelectorAll("button")].filter((button) => button.textContent.includes("StudentCoursePage.backToCourses"));
  expect(back).toHaveLength(1);
});

it("opens weeks with the class id from my class list", async () => {
  courses.listClasses.mockResolvedValue([{ id: 2, title: "Course B" }]);
  courses.getWeeklyTasks.mockResolvedValue([{ id: 9, week_number: 1, title: "Week one", session_date: "2026-09-09", checkpoints: [], files: [] }]);
  await render("/courses/2");
  expect(host.textContent).toContain("Course B");
  expect(courses.getWeeklyTasks).toHaveBeenCalledWith(2);

  const weekButton = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("Week one"));
  await act(async () => weekButton.click());
  expect(host.querySelector("output").textContent).toBe("/courses/2/weeks/9");
});

it("opens the current week's approved task content from the course overview", async () => {
  const items = [{ id: "backup", title: "Configure daily backups", description: "Run pg_dump at 02:00", detectable: "auto" }];
  courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux course" }]);
  courses.getAiAssignments.mockResolvedValue([{
    id: "assignment-1", teaching_class_week_id: "week-1", items,
    completion: { completed: false },
  }]);
  courses.getWeeklyTasks.mockResolvedValue([{
    id: "week-1", week_number: 1, title: "Backup week", session_date: "2026-09-09",
    checkpoints: items, files: [],
  }]);
  await render("/courses/class-1");
  expect(host.querySelector('[data-guide="home-tasks"] input[type="checkbox"]')).toBeTruthy();
  const openWeek = [...host.querySelectorAll("button")]
    .find((button) => button.textContent.includes("StudentCoursePage.openThisWeek"));
  await act(async () => openWeek.click());
  expect(host.querySelector("output").textContent).toBe("/courses/class-1/weeks/week-1");
  /* 週任務頁與課程頁共用快取：點進來當下就有內容，不再整頁載入 */
  expect(host.textContent).not.toContain("StudentWeekPage.loading");
  const feedback = host.querySelector('[data-guide="course-week-feedback"]');
  expect(feedback.textContent).toContain("Configure daily backups");
  expect(feedback.textContent).toContain("Run pg_dump at 02:00");
  expect(feedback.textContent).not.toContain("StudentWeekPage.noCheckpointsTitle");
});

it("checks a week off in place without reloading the course", async () => {
  courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux course" }]);
  courses.getAiAssignments.mockResolvedValue([{
    id: "assignment-1", teaching_class_week_id: "week-1", items: [],
    completion: { completed: false },
  }]);
  courses.getWeeklyTasks.mockResolvedValue([{
    id: "week-1", week_number: 1, title: "Backup week", session_date: "2026-09-09", checkpoints: [], files: [],
  }]);
  courses.updateAssignmentCompletion.mockResolvedValue({ completed: true });
  await render("/courses/class-1");

  const checkbox = host.querySelector('[data-guide="home-tasks"] input[type="checkbox"]');
  expect(checkbox.checked).toBe(false);
  await act(async () => checkbox.click());
  await flush();

  expect(courses.updateAssignmentCompletion).toHaveBeenCalledWith("class-1", "assignment-1", true);
  expect(courses.getAiAssignments).toHaveBeenCalledTimes(1);
  expect(client.getQueryData(courseKeys.aiAssignments("class-1"))[0].completion).toEqual({ completed: true });
  expect(host.querySelector('[data-guide="home-tasks"] input[type="checkbox"]').checked).toBe(true);
});

it("does not expand a week row when checking it off, and the week button is not an expander", async () => {
  courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux course" }]);
  courses.getAiAssignments.mockResolvedValue([{
    id: "assignment-1", teaching_class_week_id: "week-1", items: [],
    completion: { completed: false },
  }]);
  courses.getWeeklyTasks.mockResolvedValue([{
    id: "week-1", week_number: 1, title: "Backup week", session_date: "2026-09-09", checkpoints: [], files: [],
  }]);
  courses.updateAssignmentCompletion.mockResolvedValue({ completed: true });
  await render("/courses/class-1");

  const checkbox = host.querySelector('[data-guide="home-tasks"] input[type="checkbox"]');
  await act(async () => checkbox.click());
  await flush();

  expect(courses.updateAssignmentCompletion).toHaveBeenCalledWith("class-1", "assignment-1", true);
  expect(host.querySelector('[id^="assignment-detail-"]')).toBeNull();
  const weekButton = [...host.querySelectorAll("button")].find((button) => button.textContent.includes("Backup week"));
  expect(weekButton.getAttribute("aria-expanded")).toBeNull();
  expect(weekButton.getAttribute("aria-controls")).toBeNull();
});

it("marks only the items that wait for the teacher, not every AI-checkable item", async () => {
  courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux course" }]);
  courses.getAiAssignments.mockResolvedValue([{
    id: "assignment-1", title: "Server setup", teaching_class_week_id: null,
    items: [
      { id: "a", title: "Install nginx", detectable: "auto" },
      { id: "b", title: "Harden SSH", detectable: "auto" },
      { id: "c", title: "Explain the firewall rules", detectable: "manual" },
    ],
    completion: { completed: false },
  }]);
  courses.getWeeklyTasks.mockResolvedValue([]);
  await render("/courses/class-1");

  const toggle = [...host.querySelectorAll("button")].find((button) => button.getAttribute("aria-expanded") === "false");
  await act(async () => toggle.click());
  const items = [...host.querySelectorAll('[class*="aiRequirementItem"]')];
  expect(items).toHaveLength(3);
  // AI 能直接檢查是預設，不掛徽章；只有要等老師確認的那一項標出來
  expect(items.map((item) => item.querySelector('[class*="aiCheckBadge"]')?.textContent ?? null)).toEqual([
    null, null, "how_to_regStudentCoursePage.detectableManual",
  ]);
});

it("picks this week's class by the class time zone from the schedule", async () => {
  /* 東京 9/30 00:30、台北 9/29 23:30：課表回傳 Asia/Tokyo 時，本週應是 9/30 那一次，
     不是用台北日曆日停在 9/23 那一次。開啟本週導向本週那一課的 id，拿來驗證選到的課次 */
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-09-29T15:30:00Z"));
  try {
    courses.listClasses.mockResolvedValue([{ id: "class-1", title: "Linux course" }]);
    courses.listSchedule.mockResolvedValue([{
      id: "class-1", timezone: "Asia/Tokyo", state: "upcoming",
      start_at: "2026-09-30T00:00:00Z", end_at: "2026-09-30T02:00:00Z",
    }]);
    courses.getWeeklyTasks.mockResolvedValue([
      { id: "week-prev", week_number: 1, title: "Previous topic", session_date: "2026-09-23", start_time: "09:00:00", end_time: "11:00:00", checkpoints: [], files: [] },
      { id: "week-tokyo-today", week_number: 2, title: "Tokyo today topic", session_date: "2026-09-30", start_time: "09:00:00", end_time: "11:00:00", checkpoints: [], files: [] },
    ]);
    await render("/courses/class-1");
    const openThisWeek = [...host.querySelectorAll("button")]
      .find((button) => button.textContent.includes("StudentCoursePage.openThisWeek"));
    await act(async () => openThisWeek.click());
    expect(host.querySelector("output").textContent).toBe("/courses/class-1/weeks/week-tokyo-today");
  } finally {
    vi.useRealTimers();
  }
});

it("shows the guide demo course without calling the course APIs", async () => {
  await render("/courses/demo");
  expect(courses.listClasses).not.toHaveBeenCalled();
  expect(courses.getWeeklyTasks).not.toHaveBeenCalled();
  expect(host.textContent).toContain("StudentCoursePage.guideDemoCourseTitle");
});
