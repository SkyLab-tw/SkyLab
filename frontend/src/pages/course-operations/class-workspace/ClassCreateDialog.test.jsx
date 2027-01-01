// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 班級工作頁的「編輯課表」：準備中的班級可以改每週的上課時段，一週上幾次就幾列。
 * 既有的時段要帶著 id 送出，它各週的主題、教材與 AI 導師檢查才留得住。
 */

import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeAll, beforeEach, expect, test, vi } from "vitest";

import ClassCreateDialog from "./ClassCreateDialog";
import { TeachingClassesService } from "../../../services/teachingClasses";
import i18n from "../../../i18n";

// en／ja 語系檔用到才載入；這裡要檢查三語都有 key，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* 固定現在時間：夾具的結束日是 2027-01-10，實際日期過去後會被「已經結束」的檢查擋下。
   只假造 Date，計時器仍用真的。 */
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(2026, 8, 7, 12, 0) });
});

afterEach(() => {
  vi.useRealTimers();
});

/* i18n.t 找不到 key 時回傳 key 本身，比對 t(key) 抓不到漏翻；先確認三個語系都有 */
const tt = (key, options) => {
  for (const lng of ["zh-TW", "en", "ja"]) {
    expect(i18n.getResource(lng, "teaching", key), `${lng} teaching.json 缺少 ${key}`).toBeTypeOf("string");
  }
  return i18n.t(key, { ns: "teaching", ...options });
};

const TUE = { id: "s-tue", weekday: 1, start_time: "13:10:00", end_time: "16:00:00" };
const THU = { id: "s-thu", weekday: 3, start_time: "09:10:00", end_time: "12:00:00" };

/** 班級工作頁整理過的班級（normalizeClass 之後的樣子） */
function classItem(overrides = {}) {
  return {
    id: "c1",
    name: "網路實務",
    term: "115-1",
    location: "A201",
    start_date: "2026-09-07",
    end_date: "2027-01-10",
    startDate: "2026-09-07",
    endDate: "2027-01-10",
    schedule_slots: [TUE, THU],
    bootLeadMinutes: 10,
    shutdownGraceMinutes: 30,
    ...overrides,
  };
}

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
  vi.restoreAllMocks();
});

async function flush() {
  for (let i = 0; i < 5; i += 1) await Promise.resolve();
}

function mount(props = {}) {
  const handlers = { onClose: vi.fn(), onUpdated: vi.fn() };
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => root.render(<ClassCreateDialog {...handlers} {...props} />));
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  // 對話框經 portal 掛在 body 上
  const slotField = () => document.body.querySelector('[data-guide="class-schedule-slots"]');
  return {
    ...handlers,
    slotField,
    rows: () => [...slotField().querySelectorAll("[data-slot-row]")],
    async submit() {
      const form = document.body.querySelector("form");
      await act(async () => {
        form.dispatchEvent(new window.Event("submit", { bubbles: true, cancelable: true }));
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

test("saves the edited slots with their ids so their meetings keep their content", async () => {
  const saved = { id: "c1" };
  const update = vi.spyOn(TeachingClassesService, "update").mockResolvedValue(saved);
  const create = vi.spyOn(TeachingClassesService, "create").mockResolvedValue({ id: "c2" });
  const view = mount({ item: classItem() });

  setValue(view.rows()[1].querySelector("select"), "4");
  await view.submit();

  expect(update).toHaveBeenCalledWith("c1", expect.objectContaining({
    slots: [
      { id: "s-tue", weekday: 1, start_time: "13:10", end_time: "16:00" },
      { id: "s-thu", weekday: 4, start_time: "09:10", end_time: "12:00" },
    ],
  }));
  // 這個對話框只編輯既有班級，不走建立班級的路徑
  expect(create).not.toHaveBeenCalled();
  expect(view.onUpdated).toHaveBeenCalledWith(saved);
});

test("does not save a schedule that cannot work, and points at the slots", async () => {
  const update = vi.spyOn(TeachingClassesService, "update").mockResolvedValue({ id: "c1" });
  const view = mount({ item: classItem() });
  // 週四的下課改成比上課早
  setValue(view.rows()[1].querySelectorAll('input[type="time"]')[1], "08:00");

  await view.submit();

  expect(update).not.toHaveBeenCalled();
  expect(view.onUpdated).not.toHaveBeenCalled();
  expect(view.slotField().querySelector('[role="alert"]').textContent).toContain(tt("ScheduleSlotsField.problemEndNotAfterStart"));
  expect(view.slotField().contains(document.activeElement)).toBe(true);
});

test("shows the generic save failure when the rejection has no message", async () => {
  vi.spyOn(TeachingClassesService, "update").mockRejectedValue({});
  const view = mount({ item: classItem() });

  await view.submit();

  const alert = [...document.body.querySelectorAll('[role="alert"]')].find((element) => element.textContent.includes(tt("ClassCreateDialog.saveFailed")));
  expect(alert).toBeTruthy();
  expect(view.onUpdated).not.toHaveBeenCalled();
});
