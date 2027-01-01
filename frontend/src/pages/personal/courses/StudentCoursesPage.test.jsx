// @vitest-environment happy-dom
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { CoursesService } from "../../../services/courses";
import { withQueryClient } from "../../../queries/testing";
import StudentCoursesPage from "./StudentCoursesPage";

const translation = { t: (key) => key, i18n: { language: "zh-TW" } };
vi.mock("react-i18next", async (original) => ({ ...await original(),
  useTranslation: () => translation,
}));

let host, root;

/* TanStack Query 以 macrotask 批次通知，等一個 timer tick 再看畫面 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function render() {
  await act(async () => {
    root.render(withQueryClient(<MemoryRouter initialEntries={["/courses"]}>
      <Routes><Route path="/courses" element={<StudentCoursesPage />} /></Routes>
    </MemoryRouter>));
  });
  await flush();
}

beforeEach(() => {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  vi.spyOn(CoursesService, "listClasses").mockResolvedValue([{ id: "class-1", title: "Course" }]);
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.restoreAllMocks();
  vi.clearAllMocks();
});

test("課表讀取失敗時票券不猜狀態，並顯示讀取失敗提示", async () => {
  vi.spyOn(CoursesService, "listSchedule").mockRejectedValue(new Error("500"));
  await render();
  const ticket = host.querySelector("button");
  expect(ticket.textContent).toContain("Course");
  expect(ticket.getAttribute("data-state")).toBeNull();
  expect(ticket.textContent).not.toContain("CourseTicket.status.unscheduled");
  expect(host.textContent).toContain("Error.generic");
});

test("課表載入成功但沒有這門課時才標成未排課", async () => {
  vi.spyOn(CoursesService, "listSchedule").mockResolvedValue([]);
  await render();
  const ticket = host.querySelector("button");
  expect(ticket.getAttribute("data-state")).toBe("unscheduled");
  expect(ticket.textContent).toContain("CourseTicket.status.unscheduled");
  expect(host.textContent).not.toContain("Error.generic");
});

test("課表載入成功但沒有已結束班級時標成課程已結束，而不是未排課", async () => {
  vi.spyOn(CoursesService, "listClasses").mockResolvedValue([
    { id: "class-1", title: "Course", ended: true },
  ]);
  vi.spyOn(CoursesService, "listSchedule").mockResolvedValue([]);
  await render();
  const ticket = host.querySelector("button");
  expect(ticket.getAttribute("data-state")).toBe("finished");
  expect(ticket.textContent).toContain("CourseTicket.status.finished");
  expect(ticket.textContent).not.toContain("CourseTicket.status.ended");
  expect(ticket.textContent).not.toContain("CourseTicket.status.unscheduled");
  expect(host.textContent).not.toContain("Error.generic");
});

test("課表讀取失敗時已結束班級仍標成課程已結束，並顯示讀取失敗提示", async () => {
  vi.spyOn(CoursesService, "listClasses").mockResolvedValue([
    { id: "class-1", title: "Course", ended: true },
  ]);
  vi.spyOn(CoursesService, "listSchedule").mockRejectedValue(new Error("500"));
  await render();
  const ticket = host.querySelector("button");
  expect(ticket.getAttribute("data-state")).toBe("finished");
  expect(ticket.textContent).toContain("CourseTicket.status.finished");
  expect(ticket.textContent).not.toContain("CourseTicket.status.ended");
  expect(ticket.textContent).not.toContain("CourseTicket.status.unscheduled");
  expect(host.textContent).toContain("Error.generic");
});

test("課表回傳 ended 的進行中班級仍顯示今天已結束", async () => {
  vi.spyOn(CoursesService, "listClasses").mockResolvedValue([
    { id: "class-1", title: "Course", ended: false },
  ]);
  vi.spyOn(CoursesService, "listSchedule").mockResolvedValue([
    { id: "class-1", state: "ended" },
  ]);
  await render();
  const ticket = host.querySelector("button");
  expect(ticket.getAttribute("data-state")).toBe("ended");
  expect(ticket.textContent).toContain("CourseTicket.status.ended");
  expect(ticket.textContent).not.toContain("CourseTicket.status.finished");
  expect(host.textContent).not.toContain("Error.generic");
});

test("課表的班級時區會用來換算票券的時間", async () => {
  vi.spyOn(CoursesService, "listSchedule").mockResolvedValue([
    { id: "class-1", state: "later", session_date: "2026-06-01", start_at: "2026-06-01T00:00:00Z", end_at: "2026-06-01T01:00:00Z", timezone: "Asia/Tokyo" },
  ]);
  await render();
  const ticket = host.querySelector("button");
  expect(ticket.textContent).toContain("09:00–10:00");
  expect(ticket.textContent).not.toContain("08:00–09:00");
});
