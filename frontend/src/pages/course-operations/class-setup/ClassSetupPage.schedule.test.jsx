// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 建立班級第一步的課表：一週可以上好幾次，各次的星期與時間自己填。
 * 後面幾步看到的課表摘要與課次名稱也要分得出是哪一次上課。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, test, vi } from "vitest";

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

// en／ja 語系檔改為用到才載入；這裡要檢查三語都有 key，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* 固定現在時間：夾具的結束日是 2027-01-10，實際日期過去後會被「已經結束」的檢查擋下。
   只假造 Date，setTimeout 等計時器仍用真的，不影響 flush 等待。 */
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(2026, 8, 7, 12, 0) });
});

afterEach(() => {
  vi.useRealTimers();
});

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

const TUE = { id: "s-tue", weekday: 1, start_time: "13:10:00", end_time: "16:00:00" };
const THU = { id: "s-thu", weekday: 3, start_time: "09:10:00", end_time: "12:00:00" };

function baseClass(overrides = {}) {
  return {
    id: "c1",
    name: "網路實務",
    start_date: "2026-09-07",
    end_date: "2027-01-10",
    schedule_slots: [TUE, THU],
    students: [],
    machine_nodes: [],
    weeks: [],
    ...overrides,
  };
}

let currentSearch = "";
function LocationProbe() {
  currentSearch = useLocation().search;
  return null;
}

async function mount(url) {
  window.scrollTo = vi.fn();
  vi.spyOn(CourseEnvironmentsService, "listPublished").mockResolvedValue([]);
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(withQueryClient(
      <MemoryRouter initialEntries={[url]}>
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
  const slotField = () => container.querySelector('[data-guide="class-schedule-slots"]');
  return {
    container,
    slotField,
    rows: () => [...slotField().querySelectorAll("[data-slot-row]")],
    button: (label) => [...container.querySelectorAll("button")].find((item) => item.textContent.includes(label)),
    async saveAndNext() {
      const button = [...container.querySelectorAll("button")]
        .find((item) => item.textContent.includes(tt("ClassSetupPage.saveAndNextBtn")));
      await act(async () => {
        button.click();
        await flush();
        await flush();
      });
    },
  };
}

function setValue(element, value) {
  const isSelect = element instanceof window.HTMLSelectElement;
  const proto = isSelect ? window.HTMLSelectElement.prototype : window.HTMLInputElement.prototype;
  act(() => {
    Object.getOwnPropertyDescriptor(proto, "value").set.call(element, value);
    element.dispatchEvent(new window.Event(isSelect ? "change" : "input", { bubbles: true }));
  });
}

describe("ClassSetupPage 第一步的課表", () => {
  test("可以排一週上兩次：新增時段後儲存，兩個時段一起送出", async () => {
    const create = vi.spyOn(TeachingClassesService, "create").mockResolvedValue(baseClass());
    const view = await mount("/class-setup");
    setValue(view.container.querySelector("input"), "網路實務");
    expect(view.rows()).toHaveLength(1);

    act(() => view.button(tt("ScheduleSlotsField.addSlot")).click());
    expect(view.rows()).toHaveLength(2);
    setValue(view.rows()[1].querySelector("select"), "3");
    setValue(view.rows()[1].querySelectorAll('input[type="time"]')[0], "09:10");
    setValue(view.rows()[1].querySelectorAll('input[type="time"]')[1], "12:00");
    await view.saveAndNext();

    // 新班級預設從下週一開始、週一 13:10–16:00
    expect(create).toHaveBeenCalledWith(expect.objectContaining({
      slots: [
        { weekday: 0, start_time: "13:10", end_time: "16:00" },
        { weekday: 3, start_time: "09:10", end_time: "12:00" },
      ],
    }));
    expect(create.mock.calls[0][0]).not.toHaveProperty("weekday");
    expect(currentSearch).toBe("?classId=c1&step=2");
  });

  test("課表有問題時不送出：停在第一步，說明原因並把游標帶到時段欄位", async () => {
    const create = vi.spyOn(TeachingClassesService, "create").mockResolvedValue(baseClass());
    const view = await mount("/class-setup");
    setValue(view.container.querySelector("input"), "網路實務");
    // 下課 12:00 早於上課 13:10
    setValue(view.rows()[0].querySelectorAll('input[type="time"]')[1], "12:00");

    await view.saveAndNext();

    expect(create).not.toHaveBeenCalled();
    expect(currentSearch).not.toContain("classId");
    expect(view.slotField().querySelector('[role="alert"]').textContent).toContain(tt("ScheduleSlotsField.problemEndNotAfterStart"));
    expect(view.slotField().contains(document.activeElement)).toBe(true);
  });

  test("回到既有班級的第一步，每個時段各一列", async () => {
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    const view = await mount("/class-setup?classId=c1&step=1");

    const rows = view.rows();
    expect(rows.map((row) => row.querySelector("select").value)).toEqual(["1", "3"]);
    expect([...rows[1].querySelectorAll('input[type="time"]')].map((input) => input.value)).toEqual(["09:10", "12:00"]);
  });

  test("改其中一個時段後儲存：既有的時段帶著 id 送出，它各週的內容才留得住", async () => {
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    const update = vi.spyOn(TeachingClassesService, "update").mockResolvedValue(baseClass());
    const view = await mount("/class-setup?classId=c1&step=1");

    setValue(view.rows()[1].querySelector("select"), "4");
    await view.saveAndNext();

    expect(update).toHaveBeenCalledWith("c1", expect.objectContaining({
      slots: [
        { id: "s-tue", weekday: 1, start_time: "13:10", end_time: "16:00" },
        { id: "s-thu", weekday: 4, start_time: "09:10", end_time: "12:00" },
      ],
    }));
  });

  test("草稿摘要列出每個時段", async () => {
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(baseClass());
    const view = await mount("/class-setup?classId=c1&step=2");

    expect(view.container.textContent).toContain("每週二 13:10、週四 09:10");
  });
});

describe("ClassSetupPage 第四步的課次", () => {
  const weeks = [
    { id: "w1", week_number: 1, session_date: "2026-09-08", weekday: 1, start_time: "13:10:00", end_time: "16:00:00", label_detail: "weekday", title: "", status: "draft", files: [] },
    { id: "w2", week_number: 1, session_date: "2026-09-10", weekday: 3, start_time: "09:10:00", end_time: "12:00:00", label_detail: "weekday", title: "", status: "draft", files: [] },
  ];
  const ready = () => baseClass({
    weeks,
    students: [{ id: "u1", email: "s1@example.edu" }],
    machine_nodes: [{ node_key: "web" }],
    course_version_id: "v1",
    course_environment: { id: "e1", name: "Linux" },
  });

  test("一週上兩次的班級，每個課次標出是星期幾", async () => {
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(ready());
    const view = await mount("/class-setup?classId=c1&step=4");

    const labels = [...view.container.querySelectorAll('[data-guide="class-setup-weeks"] strong')].map((node) => node.textContent);
    expect(labels).toEqual(["第 1 週 · 週二", "第 1 週 · 週四"]);
  });

  test("一週上兩次的班級，數課次時說幾次上課，不說成幾週", async () => {
    // 第 1 週有兩次上課，其中一次填了主題並發布
    const twoMeetings = { ...ready(), weeks: [{ ...weeks[0], title: "Linux 權限", status: "published" }, weeks[1]] };
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(twoMeetings);

    const stepFour = await mount("/class-setup?classId=c1&step=4");
    expect(stepFour.container.textContent).toContain(tt("ClassSetupPage.sessionsConfiguredCount", { done: 1, total: 2 }));
    expect(tt("ClassSetupPage.sessionsConfiguredCount", { done: 1, total: 2 })).toBe("1/2 次上課已設定");
    expect(stepFour.container.textContent).not.toContain("1/2 週已設定");
    cleanup();

    const stepFive = await mount("/class-setup?classId=c1&step=5");
    expect(stepFive.container.textContent).toContain("已設定 1/2 次上課 · 學生可見 1 次");
    expect(tt("ClassSetupPage.sessionsSetSummary", { done: 1, total: 2, visible: 1 })).toBe("已設定 1/2 次上課 · 學生可見 1 次");
  });

  test("一週一次的班級照舊說幾週", async () => {
    const onceAWeek = ready();
    onceAWeek.schedule_slots = [TUE];
    onceAWeek.weeks = [{ ...onceAWeek.weeks[0], label_detail: "week", title: "Linux 權限" }];
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(onceAWeek);

    const view = await mount("/class-setup?classId=c1&step=4");

    expect(view.container.textContent).toContain("1/1 週已設定");
  });

  test("儲存時用課次的 id 指定是哪一次上課", async () => {
    vi.spyOn(TeachingClassesService, "get").mockResolvedValue(ready());
    const replaceWeeks = vi.spyOn(TeachingClassesService, "replaceWeeks").mockResolvedValue(ready());
    const view = await mount("/class-setup?classId=c1&step=4");

    setValue(view.container.querySelectorAll('[data-guide="class-setup-weeks"] input')[1], "防火牆");
    await view.saveAndNext();

    expect(replaceWeeks).toHaveBeenCalledWith("c1", [
      expect.objectContaining({ id: "w1", title: "" }),
      expect.objectContaining({ id: "w2", title: "防火牆" }),
    ]);
    expect(replaceWeeks.mock.calls[0][1][0]).not.toHaveProperty("week_number");
  });
});
