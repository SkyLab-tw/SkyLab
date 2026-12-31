// @vitest-environment happy-dom

globalThis.IS_REACT_ACT_ENVIRONMENT = true;

/*
 * 每週上課時段：一週上幾次就幾列，各列自己的星期與時間。
 * 建立班級第一步與班級工作頁的「編輯課表」共用這個欄位。
 */

import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, beforeAll, beforeEach, expect, test, vi } from "vitest";

import ScheduleSlotsField from "./ScheduleSlotsField";
import { MAX_SLOTS } from "./classScheduleForm";
import i18n from "../../i18n";

// en／ja 語系檔用到才載入；這裡要檢查三語都有 key，先全部載入
beforeAll(() => i18n.loadLanguages(["en", "ja"]));

/* 固定現在時間在夾具的開始日中午：結束日 2027-09-19 還沒過，不必靠未來日期避開
   「已經結束」的檢查。只假造 Date，計時器仍用真的。 */
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"], now: new Date(2027, 8, 6, 12, 0) });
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

const TUE_PM = { key: "a", id: "a", weekday: 1, startTime: "13:10", endTime: "16:00" };
const THU_AM = { key: "b", id: "b", weekday: 3, startTime: "09:10", endTime: "12:00" };

/** 2027-09-06 是週一；兩週。現在時間由上面的 beforeEach 固定在開始日中午，結束日還沒過 */
function form(overrides = {}) {
  return {
    name: "Linux 實務", term: "115-1", location: "",
    startDate: "2027-09-06", endDate: "2027-09-19",
    slots: [TUE_PM], bootLeadMinutes: 10, shutdownGraceMinutes: 30,
    ...overrides,
  };
}

let cleanup = null;
afterEach(() => {
  cleanup?.();
  cleanup = null;
});

function mount(initial, props = {}) {
  const state = { form: initial };
  function Harness() {
    const [value, setValue] = useState(initial);
    state.form = value;
    return <ScheduleSlotsField form={value} onChange={setValue} {...props} />;
  }
  const container = document.createElement("div");
  document.body.appendChild(container);
  const root = createRoot(container);
  act(() => root.render(<Harness />));
  cleanup = () => {
    act(() => root.unmount());
    container.remove();
  };
  return {
    container,
    current: () => state.form,
    rows: () => [...container.querySelectorAll("[data-slot-row]")],
    button: (label) => [...container.querySelectorAll("button")].find((item) => item.textContent.includes(label) || item.getAttribute("aria-label") === label),
  };
}

function setValue(element, value) {
  const proto = element instanceof window.HTMLSelectElement ? window.HTMLSelectElement.prototype : window.HTMLInputElement.prototype;
  act(() => {
    Object.getOwnPropertyDescriptor(proto, "value").set.call(element, value);
    element.dispatchEvent(new window.Event(element instanceof window.HTMLSelectElement ? "change" : "input", { bubbles: true }));
  });
}

test("shows one row per weekly slot with its own weekday and time", () => {
  const view = mount(form({ slots: [TUE_PM, THU_AM] }));

  const rows = view.rows();
  expect(rows).toHaveLength(2);
  expect(rows[0].querySelector("select").value).toBe("1");
  expect(rows[1].querySelector("select").value).toBe("3");
  expect([...rows[1].querySelectorAll('input[type="time"]')].map((input) => input.value)).toEqual(["09:10", "12:00"]);
});

test("lists the seven weekdays by their full names", () => {
  const view = mount(form());

  const options = [...view.rows()[0].querySelectorAll("option")].map((option) => option.textContent);
  expect(options).toEqual(["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]);
});

test("adds a slot row", () => {
  const view = mount(form());

  act(() => view.button(tt("ScheduleSlotsField.addSlot")).click());

  expect(view.rows()).toHaveLength(2);
  expect(view.current().slots).toHaveLength(2);
  // 新的一列排在下一個還沒有課的星期，時間先照上一列
  expect(view.current().slots[1]).toMatchObject({ id: null, weekday: 2, startTime: "13:10", endTime: "16:00" });
});

test("stops offering another slot at the limit", () => {
  const slots = Array.from({ length: MAX_SLOTS }, (_, index) => ({ ...TUE_PM, key: `s${index}`, id: `s${index}`, weekday: index }));
  const view = mount(form({ slots }));

  expect(view.button(tt("ScheduleSlotsField.addSlot")).disabled).toBe(true);
});

test("removes a slot row, but the only row cannot be removed", () => {
  const view = mount(form({ slots: [TUE_PM, THU_AM] }));
  const removeLabel = tt("ScheduleSlotsField.removeSlot");
  const removeButtons = () => [...view.container.querySelectorAll(`button[aria-label="${removeLabel}"]`)];
  expect(removeButtons()).toHaveLength(2);

  act(() => removeButtons()[0].click());

  expect(view.current().slots).toEqual([THU_AM]);
  // 至少要留一個時段：只剩一列時不給移除
  expect(removeButtons()).toHaveLength(0);
});

test("editing a row changes only that slot", () => {
  const view = mount(form({ slots: [TUE_PM, THU_AM] }));
  const row = view.rows()[1];

  setValue(row.querySelector("select"), "4");
  setValue(view.rows()[1].querySelectorAll('input[type="time"]')[0], "10:10");

  expect(view.current().slots).toEqual([TUE_PM, { ...THU_AM, weekday: 4, startTime: "10:10" }]);
});

test("tells the teacher how many meetings the schedule makes", () => {
  const view = mount(form({ slots: [TUE_PM, THU_AM] }));

  // 兩週、每週兩次
  expect(view.container.textContent).toContain(tt("ScheduleSlotsField.meetingCount", { count: 4 }));
  expect(tt("ScheduleSlotsField.meetingCount", { count: 4 })).toBe("期間內共 4 次上課");
});

test("the count follows the slots as they change", () => {
  const view = mount(form());
  expect(view.container.textContent).toContain("期間內共 2 次上課");

  act(() => view.button(tt("ScheduleSlotsField.addSlot")).click());

  expect(view.container.textContent).toContain("期間內共 4 次上課");
});

test.each([
  ["a slot ends before it starts", { slots: [{ ...TUE_PM, endTime: "12:00" }] }, "ScheduleSlotsField.problemEndNotAfterStart"],
  ["two slots on the same day overlap", { slots: [TUE_PM, { ...TUE_PM, key: "c", id: "c", startTime: "15:00", endTime: "17:00" }] }, "ScheduleSlotsField.problemOverlap"],
  ["a time is left empty", { slots: [{ ...TUE_PM, startTime: "" }] }, "ScheduleSlotsField.problemTimeMissing"],
  ["no class day falls in the range", { startDate: "2027-09-08", endDate: "2027-09-13" }, "ScheduleSlotsField.problemNoSessions"],
  ["the period runs for more than 104 weeks", { endDate: "2036-09-07" }, "ScheduleSlotsField.problemTooLong"],
  ["the last class has already ended", { startDate: "2020-09-07", endDate: "2020-09-20" }, "ScheduleSlotsField.problemAlreadyEnded"],
  ["the end date is before the start date", { startDate: "2027-09-20", endDate: "2027-09-06" }, "ScheduleSlotsField.problemDateOrder"],
])("says what is wrong when %s", (_, overrides, key) => {
  const view = mount(form(overrides));

  const alert = view.container.querySelector('[role="alert"]');
  expect(alert?.textContent).toContain(tt(key));
  // 有問題時不顯示次數，免得一邊說不能存、一邊又報一個數字
  expect(view.container.textContent).not.toContain("次上課");
});

test("a normal schedule shows no problem", () => {
  const view = mount(form());

  expect(view.container.querySelector('[role="alert"]')).toBeNull();
});

test("every control is disabled while saving", () => {
  const view = mount(form({ slots: [TUE_PM, THU_AM] }), { disabled: true });

  const controls = [...view.container.querySelectorAll("select, input, button")];
  expect(controls.length).toBeGreaterThan(0);
  expect(controls.every((control) => control.disabled)).toBe(true);
});

test("English uses the singular for a single meeting", () => {
  tt("ScheduleSlotsField.meetingCount", { count: 1 });
  const t = i18n.getFixedT("en", "teaching");
  expect(t("ScheduleSlotsField.meetingCount", { count: 1 })).toBe("1 session in this period");
  expect(t("ScheduleSlotsField.meetingCount", { count: 30 })).toBe("30 sessions in this period");
});
