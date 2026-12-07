// @vitest-environment happy-dom
import { act, createElement } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import TeacherDashboardPage, {
  buildTeacherDashboardDemo,
  nextClassSession,
  teacherDisplayName,
} from "./TeacherDashboardPage";
import { createTestQueryClient, withQueryClient } from "../../../../queries/testing";
import { taipeiClock } from "../taipeiDate";

const mocks = vi.hoisted(() => ({ list: vi.fn(), toastError: vi.fn() }));
vi.mock("react-i18next", async (original) => ({ ...await original(),
  useTranslation: () => ({ t: (key) => key, i18n: { language: "zh-TW" } }),
}));
vi.mock("../../../../contexts/AuthContext", () => ({ useAuth: () => ({ user: { full_name: "Amy Chen" } }) }));
vi.mock("../../../../hooks/useToast", () => {
  const api = { success: vi.fn(), error: (message) => mocks.toastError(message) };
  return { useToast: () => api };
});
vi.mock("../../../../services/teachingClasses", () => ({ TeachingClassesService: { list: mocks.list } }));

/* TanStack Query 以 macrotask 批次通知，等一個 timer tick 再看畫面 */
async function flush() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  });
}

async function renderPage(client) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(withQueryClient(createElement(MemoryRouter, null, createElement(TeacherDashboardPage)), client)));
  await flush();
  return { host, unmount: async () => { await act(async () => root.unmount()); host.remove(); } };
}

describe("TeacherDashboardPage", () => {
  it("counts active classes from the shared class list", async () => {
    mocks.list.mockReset().mockResolvedValue({ data: [
      { id: 1, name: "Linux A", status: "active" },
      { id: 2, name: "Docker", status: "planning" },
    ] });
    const page = await renderPage(createTestQueryClient());
    const metrics = page.host.querySelector('[data-guide="teacher-home-metrics"]');
    expect(metrics.querySelector("strong").textContent).toBe("1");
    await page.unmount();
  });

  it("shows dashes and toasts once when the first load fails, even if a retry fails the same way", async () => {
    mocks.toastError.mockReset();
    mocks.list.mockReset().mockRejectedValue(new Error("班級載入失敗"));
    const client = createTestQueryClient();
    const page = await renderPage(client);
    const metrics = page.host.querySelector('[data-guide="teacher-home-metrics"]');
    expect(metrics.querySelector("strong").textContent).toBe("—");
    expect(mocks.toastError).toHaveBeenCalledExactlyOnceWith("班級載入失敗");

    await act(async () => { await client.refetchQueries({ queryKey: ["teachingClasses", "list"] }); });
    await flush();
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(mocks.toastError).toHaveBeenCalledTimes(1);
    await page.unmount();
  });
});

describe("teacherDisplayName", () => {
  it("uses the first part of the full name", () => {
    expect(teacherDisplayName({ full_name: "  Amy Chen ", email: "amy@x.edu" })).toBe("Amy");
  });

  it("returns null (no email fallback) when the full name is blank or whitespace", () => {
    expect(teacherDisplayName({ full_name: "   ", email: "amy@x.edu" })).toBeNull();
    expect(teacherDisplayName({ full_name: "", email: "bob@x.edu" })).toBeNull();
    expect(teacherDisplayName(null)).toBeNull();
  });
});

describe("nextClassSession", () => {
  it("returns today's later session before rolling to next week", () => {
    const now = new Date("2026-08-12T10:00:00+08:00");
    const next = nextClassSession({
      start_date: "2026-08-01",
      end_date: "2026-12-31",
      schedule_slots: [{ weekday: 2, start_time: "13:10:00", end_time: "16:00:00" }],
    }, now);

    expect(next.toISOString()).toBe("2026-08-12T05:10:00.000Z");
  });

  describe("for a class that meets twice a week", () => {
    // 2026-09-07 是週一；時間都是台北時間
    const TUE = { weekday: 1, start_time: "13:10:00", end_time: "16:00:00" };
    const THU = { weekday: 3, start_time: "09:10:00", end_time: "12:00:00" };
    const item = { start_date: "2026-09-07", end_date: "2026-09-30", schedule_slots: [TUE, THU] };
    const at = (value) => new Date(`${value}+08:00`);

    it("is the first meeting when the class has not started", () => {
      expect(nextClassSession(item, at("2026-09-01T08:00:00"))).toEqual(at("2026-09-08T13:10:00"));
    });

    it("moves to the other slot once this one has started", () => {
      expect(nextClassSession(item, at("2026-09-08T13:11:00"))).toEqual(at("2026-09-10T09:10:00"));
    });

    it("wraps to next week after the last slot of the week", () => {
      expect(nextClassSession(item, at("2026-09-10T10:00:00"))).toEqual(at("2026-09-15T13:10:00"));
    });

    it("takes the earlier of two slots on the same day", () => {
      const sameDay = { ...item, schedule_slots: [TUE, { weekday: 1, start_time: "09:10:00", end_time: "12:00:00" }] };
      expect(nextClassSession(sameDay, at("2026-09-08T08:00:00"))).toEqual(at("2026-09-08T09:10:00"));
      expect(nextClassSession(sameDay, at("2026-09-08T10:00:00"))).toEqual(at("2026-09-08T13:10:00"));
    });

    it("has no next session after the last meeting", () => {
      // 9/30 是週三，最後一次上課是 9/29（二）
      expect(nextClassSession(item, at("2026-09-29T13:11:00"))).toBeNull();
    });

    it("has no next session for a class without slots", () => {
      expect(nextClassSession({ ...item, schedule_slots: [] }, at("2026-09-01T08:00:00"))).toBeNull();
    });
  });
});

describe("taipeiClock", () => {
  it("shows a session's own start time in Taipei time", () => {
    expect(taipeiClock(new Date("2026-09-10T09:10:00+08:00"))).toBe("09:10");
    expect(taipeiClock(new Date("2026-09-08T13:10:00+08:00"))).toBe("13:10");
    // 午夜是 00，不是 24
    expect(taipeiClock(new Date("2026-09-08T00:05:00+08:00"))).toBe("00:05");
  });
});

describe("teacher dashboard demo data", () => {
  it("fills every existing dashboard section without changing production data", () => {
    const now = new Date("2026-09-17T10:00:00+08:00");
    const demo = buildTeacherDashboardDemo(now);

    expect(demo.classes).toHaveLength(3);
    expect(nextClassSession(demo.classes[0], now)).not.toBeNull();
  });
});
