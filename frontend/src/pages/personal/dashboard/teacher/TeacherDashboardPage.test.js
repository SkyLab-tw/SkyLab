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
import { taipeiClock, taipeiDateKey } from "../taipeiDate";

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
    /* 面板也要顯示讀取失敗，不能把失敗說成「尚無近期班級」 */
    const panel = page.host.querySelector('[data-guide="teacher-home-classes"]');
    expect(panel.textContent).toContain("TeacherDashboardPage.loadError");
    expect(panel.textContent).not.toContain("TeacherDashboardPage.noUpcomingClasses");
    expect([...panel.querySelectorAll("button")].some((button) => button.textContent.includes("Error.retry"))).toBe(true);

    await act(async () => { await client.refetchQueries({ queryKey: ["teachingClasses", "list"] }); });
    await flush();
    expect(mocks.list).toHaveBeenCalledTimes(2);
    expect(mocks.toastError).toHaveBeenCalledTimes(1);
    await page.unmount();
  });

  it("excludes archived classes from upcoming even when their end_date has not passed", async () => {
    mocks.list.mockReset().mockResolvedValue({ data: [
      { id: 1, name: "Archived class", status: "archived", start_date: "2020-01-01", end_date: "2099-12-31", schedule_slots: [{ weekday: 1, start_time: "09:10:00", end_time: "12:00:00" }] },
      { id: 2, name: "Active class", status: "active", start_date: "2020-01-01", end_date: "2099-12-31", schedule_slots: [{ weekday: 1, start_time: "09:10:00", end_time: "12:00:00" }] },
    ] });
    const page = await renderPage(createTestQueryClient());
    const panel = page.host.querySelector('[data-guide="teacher-home-classes"]');
    expect(panel.textContent).toContain("Active class");
    expect(panel.textContent).not.toContain("Archived class");
    await page.unmount();
  });

  it("retries the class list from the panel when the first load fails", async () => {
    mocks.list.mockReset().mockRejectedValue(new Error("班級載入失敗"));
    const page = await renderPage(createTestQueryClient());
    const panel = page.host.querySelector('[data-guide="teacher-home-classes"]');
    const retryButton = [...panel.querySelectorAll("button")].find((button) => button.textContent.includes("Error.retry"));
    expect(retryButton).toBeDefined();
    await act(async () => { retryButton.click(); });
    await flush();
    expect(mocks.list).toHaveBeenCalledTimes(2);
    await page.unmount();
  });
});

/* 假時鐘版本：先把系統時間定住再掛載，等 0ms 讓查詢回來 */
async function renderPageWithClock(client) {
  globalThis.IS_REACT_ACT_ENVIRONMENT = true;
  const host = document.createElement("div");
  document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(withQueryClient(createElement(MemoryRouter, null, createElement(TeacherDashboardPage)), client)));
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  return { host, unmount: async () => { await act(async () => root.unmount()); host.remove(); } };
}

describe("TeacherDashboardPage clock", () => {
  it("moves past a session that has started without new class data", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-09-08T08:00:00+08:00"));
    try {
      /* 同一個回應物件：輪詢拿回相同內容時 select 會沿用舊結果，只有頁面的時鐘能推動重算 */
      const payload = { data: [
        { id: 1, name: "Tuesday class", status: "active", start_date: "2026-09-01", end_date: "2026-12-31", schedule_slots: [{ weekday: 1, start_time: "13:10:00", end_time: "16:00:00" }], member_count: 10, machine_nodes: [], ready_machines: 0, total_machines: 0 },
      ] };
      mocks.list.mockReset().mockResolvedValue(payload);
      const page = await renderPageWithClock(createTestQueryClient());
      const panel = page.host.querySelector('[data-guide="teacher-home-classes"]');
      expect(panel.textContent).toContain("9/8");
      expect(panel.textContent).toContain("13:10");

      await act(async () => { await vi.advanceTimersByTimeAsync(6 * 3600_000); });
      expect(panel.textContent).toContain("9/15");
      expect(panel.textContent).not.toContain("9/8");
      await page.unmount();
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows the Taipei calendar date next to the Taipei clock time", async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-09-08T08:00:00+08:00"));
    try {
      /* 週二 00:30 台北時間在 UTC 與西半球是前一天：日期必須跟時間一樣用台北日曆日 */
      mocks.list.mockReset().mockResolvedValue({ data: [
        { id: 1, name: "Early class", status: "active", start_date: "2026-09-01", end_date: "2026-12-31", schedule_slots: [{ weekday: 1, start_time: "00:30:00", end_time: "02:00:00" }], member_count: 10, machine_nodes: [], ready_machines: 0, total_machines: 0 },
      ] });
      const page = await renderPageWithClock(createTestQueryClient());
      const panel = page.host.querySelector('[data-guide="teacher-home-classes"]');
      expect(panel.textContent).toContain("9/15");
      expect(panel.textContent).toContain("00:30");
      await page.unmount();
    } finally {
      vi.useRealTimers();
    }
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

  it("takes the class time zone instead of always using Taipei", () => {
    expect(taipeiClock(new Date("2026-09-08T00:00:00Z"), "Asia/Tokyo")).toBe("09:00");
    expect(taipeiDateKey(new Date("2026-09-07T15:30:00Z"), "Asia/Tokyo")).toBe("2026-09-08");
    expect(taipeiDateKey(new Date("2026-09-07T15:30:00Z"))).toBe("2026-09-07");
  });
});

describe("nextClassSession with a class time zone", () => {
  it("computes a Tokyo 09:00 session as 00:00Z and shows 09:00", () => {
    const item = {
      start_date: "2026-09-01",
      end_date: "2026-12-31",
      timezone: "Asia/Tokyo",
      schedule_slots: [{ weekday: 1, start_time: "09:00:00", end_time: "12:00:00" }],
    };
    // 2026-09-08 是週二；東京 08:00 時今天的課還沒開始
    const next = nextClassSession(item, new Date("2026-09-07T23:00:00Z"));
    expect(next.toISOString()).toBe("2026-09-08T00:00:00.000Z");
    expect(taipeiClock(next, "Asia/Tokyo")).toBe("09:00");
    expect(taipeiDateKey(next, "Asia/Tokyo")).toBe("2026-09-08");
  });

  it("counts a class as today's when it is already past midnight in Tokyo", () => {
    const item = {
      start_date: "2026-09-01",
      end_date: "2026-12-31",
      timezone: "Asia/Tokyo",
      schedule_slots: [{ weekday: 1, start_time: "09:00:00", end_time: "12:00:00" }],
    };
    // 東京 9/8 00:30（15:30Z）：台北還在 9/7 23:30，當天的課仍是今天
    const next = nextClassSession(item, new Date("2026-09-07T15:30:00Z"));
    expect(next.toISOString()).toBe("2026-09-08T00:00:00.000Z");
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
