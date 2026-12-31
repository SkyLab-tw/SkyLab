// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 一週上好幾次的班級在班級工作頁：頁首寫出每個時段，每週內容與總覽的課次
 * 標出是星期幾，儲存每週內容時用課次的 id 指定是哪一次上課。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeAll, expect, test, vi } from "vitest";
import { Overview, WeeklyContent } from "./ClassWorkspacePage";
import { classSubtitle } from "../classWeeks";
import { withQueryClient } from "../../../queries/testing";
import { TeachingClassesService } from "../../../services/teachingClasses";
import i18n from "../../../i18n";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), info: vi.fn(), success: vi.fn(), warning: vi.fn() } }));
vi.mock("../../../components/ConfirmDialog/ConfirmProvider", () => ({ useConfirm: () => vi.fn() }));

// en／ja 語系檔用到才載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
  vi.useRealTimers();
  vi.restoreAllMocks();
});

async function flush() {
  for (let tick = 0; tick < 2; tick += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
    for (let i = 0; i < 5; i += 1) await Promise.resolve();
  }
}

async function mount(element) {
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(withQueryClient(element));
  });
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return container;
}

const TUE = { id: "s-tue", weekday: 1, start_time: "13:10:00", end_time: "16:00:00" };
const THU = { id: "s-thu", weekday: 3, start_time: "09:10:00", end_time: "12:00:00" };

/** 班級工作頁整理過的課次（normalizeClass 之後）：每週二 13:10、週四 09:10；2026-09-08 是週二 */
function meeting(id, week, date, slot, overrides = {}) {
  return {
    id, week, week_number: week, date, session_date: date,
    weekday: slot.weekday, start_time: slot.start_time, end_time: slot.end_time,
    label_detail: "weekday", title: "", status: "draft", target_node_key: null, files: [],
    ...overrides,
  };
}

const WEEKS = [
  meeting("w1-tue", 1, "2026-09-08", TUE, { title: "Linux 權限" }),
  meeting("w1-thu", 1, "2026-09-10", THU),
  meeting("w2-tue", 2, "2026-09-15", TUE),
  meeting("w2-thu", 2, "2026-09-17", THU, { title: "防火牆", target_node_key: "web" }),
];

test("頁首寫出班級每週的每個上課時段", () => {
  const item = { students: [{}, {}], weeks: WEEKS, schedule_slots: [THU, TUE] };

  expect(classSubtitle(item, i18n.getFixedT("zh-TW", "teaching")))
    .toBe("2 位學生 · 4 個課次 · 每週二 13:10–16:00、週四 09:10–12:00");
  // 一週一次的班級跟以前一樣
  expect(classSubtitle({ ...item, schedule_slots: [TUE] }, i18n.getFixedT("zh-TW", "teaching")))
    .toBe("2 位學生 · 4 個課次 · 每週二 13:10–16:00");
});

test("頁首的英文與日文也寫得出每個時段", async () => {
  const item = { students: [{}, {}], weeks: WEEKS, schedule_slots: [TUE, THU] };
  try {
    await i18n.changeLanguage("en");
    expect(classSubtitle(item, i18n.getFixedT("en", "teaching"))).toBe("Students: 2 · Sessions: 4 · Every Tue 13:10–16:00, Thu 09:10–12:00");
    expect(classSubtitle({ students: [{}], weeks: WEEKS.slice(0, 1), schedule_slots: [TUE] }, i18n.getFixedT("en", "teaching")))
      .toBe("Students: 1 · Sessions: 1 · Every Tue 13:10–16:00");
    await i18n.changeLanguage("ja");
    expect(classSubtitle(item, i18n.getFixedT("ja", "teaching"))).toBe("学生 2 名 ・4 回の授業 ・毎週火曜 13:10–16:00、木曜 09:10–12:00");
  } finally {
    await i18n.changeLanguage("zh-TW");
  }
});

test("每週內容：每個課次標出第幾週與星期幾", async () => {
  const container = await mount(<WeeklyContent item={{ id: "c1", status: "planning", nodes: [], weeks: WEEKS }} onRefresh={() => {}} />);

  const labels = [...container.querySelectorAll('[data-guide="class-weekly-row"] strong')].map((node) => node.textContent);
  expect(labels).toEqual(["第 1 週 · 週二", "第 1 週 · 週四", "第 2 週 · 週二", "第 2 週 · 週四"]);
});

test("每週內容：一週上兩次的班級數的是幾次上課，一週一次的照舊說幾週", async () => {
  const published = WEEKS.map((week, index) => (index === 0 ? { ...week, status: "published" } : week));
  const twice = await mount(<WeeklyContent item={{ id: "c1", status: "planning", nodes: [], weeks: published }} onRefresh={() => {}} />);
  const header = twice.querySelector('[data-guide="class-weekly-list"]').textContent;
  expect(header).toContain("每週上課內容（4 次上課）");
  expect(header).toContain("學生可見 1 次");
  cleanup();

  const weekly = published.filter((week) => week.weekday === 1).map((week) => ({ ...week, label_detail: "week" }));
  const once = await mount(<WeeklyContent item={{ id: "c1", status: "planning", nodes: [], weeks: weekly }} onRefresh={() => {}} />);
  const onceHeader = once.querySelector('[data-guide="class-weekly-list"]').textContent;
  expect(onceHeader).toContain("每週上課內容（2 週）");
  expect(onceHeader).toContain("學生可見 1 週");
});

test("每週內容：數課次的英文與日文", async () => {
  const t = (lng, key, count) => i18n.t(key, { ns: "teaching", lng, count });
  expect(t("en", "ClassWorkspacePage.weeklyContentHeaderSessions", 4)).toBe("Weekly Class Content (4 sessions)");
  expect(t("en", "ClassWorkspacePage.weeklyContentHeaderSessions", 1)).toBe("Weekly Class Content (1 session)");
  expect(t("en", "ClassWorkspacePage.sessionsVisibleCount", 2)).toBe("2 sessions visible");
  expect(t("en", "ClassWorkspacePage.sessionsVisibleCount", 1)).toBe("1 session visible");
  expect(t("ja", "ClassWorkspacePage.weeklyContentHeaderSessions", 4)).toBe("毎週の授業内容（4 回）");
  expect(t("ja", "ClassWorkspacePage.sessionsVisibleCount", 2)).toBe("学生に表示 2 回");
});

test("每週內容：發布開關的名稱也分得出是哪一次上課", async () => {
  const container = await mount(<WeeklyContent item={{ id: "c1", status: "planning", nodes: [], weeks: WEEKS }} onRefresh={() => {}} />);

  const names = [...container.querySelectorAll('[data-guide="class-weekly-row"] [aria-label]')].map((node) => node.getAttribute("aria-label"));
  expect(names).toContain("第 1 週 · 週四學生可見");
});

test("儲存每週內容：用課次的 id 指定是哪一次上課，不再送第幾週與日期", async () => {
  const replaceWeeks = vi.spyOn(TeachingClassesService, "replaceWeeks").mockResolvedValue({ id: "c1", weeks: [] });
  const container = await mount(<WeeklyContent item={{ id: "c1", status: "planning", nodes: [], weeks: WEEKS }} onRefresh={() => {}} />);

  const saveButton = container.querySelector("button[class*='btnPrimary']");
  await act(async () => {
    saveButton.click();
    await flush();
  });

  expect(replaceWeeks).toHaveBeenCalledWith("c1", [
    { id: "w1-tue", title: "Linux 權限", target_node_key: null, status: "draft", files: [] },
    { id: "w1-thu", title: "", target_node_key: null, status: "draft", files: [] },
    { id: "w2-tue", title: "", target_node_key: null, status: "draft", files: [] },
    // 這次上課的任務指定了機器：照原樣送回，不因為存一次每週內容就被清掉
    { id: "w2-thu", title: "防火牆", target_node_key: "web", status: "draft", files: [] },
  ]);
});

test("總覽：上課日當天顯示當天那一次上課", async () => {
  // 2026-09-17（四）台北時間上午十點：這天有週四 09:10 的課
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-09-17T10:00:00+08:00"));
  vi.spyOn(TeachingClassesService, "capacityPreview").mockResolvedValue({
    ready: true, issues: [], machine_count: 1, cpu_cores: 2, memory_mb: 2048, disk_gb: 16, ip_count: 1,
  });
  const item = {
    id: "c1", status: "planning", timezone: "Asia/Taipei",
    students: [{ id: "s1", email: "s1@example.edu", machines: [] }],
    nodes: [{ id: "n1", name: "Web" }],
    course_environment: { id: "env-1", name: "Web" },
    weeks: WEEKS, jobs: [], instructorMachine: null,
    startDate: "2026-09-07", endDate: "2026-09-30", bootLeadMinutes: 10, shutdownGraceMinutes: 30,
  };

  const container = await mount(
    <Overview item={item} template={null} onProvision={() => {}} onNavigate={() => {}} onRetry={() => {}} onReset={() => {}} onReclaim={() => {}} provisioning={false} recovering={false} lifecycleBusy={false} />,
  );

  const card = container.querySelector('[data-guide="class-overview-week"]');
  expect(card.textContent).toContain("第 2 週 · 週四");
  expect(card.textContent).toContain("防火牆");
});
