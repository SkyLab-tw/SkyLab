import { describe, expect, it } from "vitest";
import {
  MAX_SLOTS,
  addSlot,
  classSchedulePayload,
  countMeetings,
  createClassScheduleForm,
  removeSlot,
  rocTermOf,
  scheduleProblem,
  updateSlot,
} from "./classScheduleForm";

const TUE_PM = { key: "a", id: "a", weekday: 1, startTime: "13:10", endTime: "16:00" };
const THU_AM = { key: "b", id: "b", weekday: 3, startTime: "09:10", endTime: "12:00" };
const MON_AM = { key: "m", id: "m", weekday: 0, startTime: "09:10", endTime: "12:00" };
const WED_AM = { key: "w", id: "w", weekday: 2, startTime: "09:10", endTime: "12:00" };
const FRI_AM = { key: "f", id: "f", weekday: 4, startTime: "09:10", endTime: "12:00" };

/** 固定在開始日的中午，免得測試結果跟著執行當下的時間走 */
const BEFORE_END = new Date(2026, 8, 7, 12, 0);

/** 2026-09-07 是週一 */
function form(overrides = {}) {
  return {
    name: "Linux 實務",
    term: "115-1",
    location: "",
    startDate: "2026-09-07",
    endDate: "2026-09-20",
    slots: [TUE_PM],
    bootLeadMinutes: 10,
    shutdownGraceMinutes: 30,
    ...overrides,
  };
}

describe("class schedule form", () => {
  it("uses the same normalized fields for setup and management editing", () => {
    expect(
      createClassScheduleForm({
        name: "Linux 實務",
        term: "115-1",
        location: "A201",
        start_date: "2026-09-07",
        end_date: "2027-01-11",
        schedule_slots: [
          { id: "s1", weekday: 0, start_time: "09:10:00", end_time: "12:00:00" },
          { id: "s2", weekday: 3, start_time: "14:10:00", end_time: "16:00:00" },
        ],
        boot_lead_minutes: 15,
        shutdown_grace_minutes: 60,
      }),
    ).toEqual({
      name: "Linux 實務",
      term: "115-1",
      location: "A201",
      startDate: "2026-09-07",
      endDate: "2027-01-11",
      slots: [
        { key: "s1", id: "s1", weekday: 0, startTime: "09:10", endTime: "12:00" },
        { key: "s2", id: "s2", weekday: 3, startTime: "14:10", endTime: "16:00" },
      ],
      bootLeadMinutes: 15,
      shutdownGraceMinutes: 60,
    });
  });

  it("defaults the shutdown grace when the class predates the field", () => {
    expect(createClassScheduleForm({ name: "X" }).shutdownGraceMinutes).toBe(30);
  });

  it("starts on the next Monday with one slot that day and ends four months later", () => {
    const created = createClassScheduleForm(null, new Date(2026, 9, 7));
    expect(created.startDate).toBe("2026-10-12");
    expect(created.endDate).toBe("2027-02-12");
    expect(created.slots).toEqual([
      { key: "new-1", id: null, weekday: 0, startTime: "13:10", endTime: "16:00" },
    ]);
  });

  it("builds the same form twice so an untouched form is not seen as edited", () => {
    const today = new Date(2026, 9, 7);
    expect(createClassScheduleForm(null, today)).toEqual(createClassScheduleForm(null, today));
  });

  it("clamps the default end date to the last day of the target month", () => {
    // 10/30 + 4 個月：舊寫法 setMonth 會溢位成 3/2
    expect(createClassScheduleForm(null, new Date(2028, 9, 30)).endDate).toBe("2029-02-28");
    expect(createClassScheduleForm(null, new Date(2028, 6, 31)).endDate).toBe("2028-11-30");
    expect(createClassScheduleForm(null, new Date(2028, 0, 31)).endDate).toBe("2028-05-31");
  });

  it("derives the default term from the start date's academic year", () => {
    expect(createClassScheduleForm(null, new Date(2026, 9, 12)).term).toBe("115-1");
    expect(createClassScheduleForm(null, new Date(2027, 1, 15)).term).toBe("115-2");
    expect(createClassScheduleForm(null, new Date(2027, 0, 11)).term).toBe("115-1");
    expect(createClassScheduleForm(null, new Date(2026, 7, 3)).term).toBe("115-1");
    expect(createClassScheduleForm(null, new Date(2026, 6, 27)).term).toBe("114-2");
  });

  it("maps every month boundary of the ROC academic year", () => {
    expect(rocTermOf(new Date(2026, 6, 31))).toBe("114-2");
    expect(rocTermOf(new Date(2026, 7, 1))).toBe("115-1");
    expect(rocTermOf(new Date(2027, 0, 31))).toBe("115-1");
    expect(rocTermOf(new Date(2027, 1, 1))).toBe("115-2");
  });

  it("keeps an existing class's term", () => {
    expect(createClassScheduleForm({ term: "113-2" }, new Date(2026, 9, 12)).term).toBe("113-2");
  });

  it("builds one consistent API payload without the internal class code", () => {
    expect(
      classSchedulePayload({
        name: " Linux 實務 ",
        term: " 115-1 ",
        location: " ",
        startDate: "2026-09-07",
        endDate: "2027-01-11",
        slots: [
          { key: "s1", id: "s1", weekday: "0", startTime: "09:10", endTime: "12:00" },
          { key: "new-2", id: null, weekday: 3, startTime: "14:10", endTime: "16:00" },
        ],
        bootLeadMinutes: "15",
        shutdownGraceMinutes: "60",
      }),
    ).toEqual({
      name: "Linux 實務",
      term: "115-1",
      location: null,
      start_date: "2026-09-07",
      end_date: "2027-01-11",
      // 既有的時段帶 id（它各週的內容留著），新增的不帶
      slots: [
        { id: "s1", weekday: 0, start_time: "09:10", end_time: "12:00" },
        { weekday: 3, start_time: "14:10", end_time: "16:00" },
      ],
      boot_lead_minutes: 15,
      shutdown_grace_minutes: 60,
    });
  });
});

describe("editing the weekly slots", () => {
  it("adds a slot on the next free weekday with the same time", () => {
    const next = addSlot(form());
    expect(next.slots).toEqual([
      TUE_PM,
      { key: "new-1", id: null, weekday: 2, startTime: "13:10", endTime: "16:00" },
    ]);
  });

  it("skips weekdays that already have a slot and wraps past Sunday", () => {
    const sunday = { ...TUE_PM, key: "s", id: "s", weekday: 6 };
    const monday = { ...TUE_PM, key: "m", id: "m", weekday: 0 };
    expect(addSlot(form({ slots: [monday, sunday] })).slots.at(-1).weekday).toBe(1);
  });

  it("gives every added slot its own key", () => {
    const twice = addSlot(addSlot(form()));
    expect(new Set(twice.slots.map((slot) => slot.key)).size).toBe(3);
    // 移除後再新增也不會撞到還在的 key
    const again = addSlot(removeSlot(twice, "new-1"));
    expect(new Set(again.slots.map((slot) => slot.key)).size).toBe(3);
  });

  it("stops adding at the limit", () => {
    let current = form();
    for (let index = 0; index < 10; index += 1) current = addSlot(current);
    expect(current.slots).toHaveLength(MAX_SLOTS);
  });

  it("removes a slot but never the last one", () => {
    const two = form({ slots: [TUE_PM, THU_AM] });
    expect(removeSlot(two, "a").slots).toEqual([THU_AM]);
    expect(removeSlot(form(), "a").slots).toEqual([TUE_PM]);
  });

  it("updates only the slot that was edited", () => {
    const two = form({ slots: [TUE_PM, THU_AM] });
    expect(updateSlot(two, "b", { startTime: "10:10" }).slots).toEqual([
      TUE_PM,
      { ...THU_AM, startTime: "10:10" },
    ]);
  });
});

describe("counting the meetings in the range", () => {
  it("counts one meeting per slot per week", () => {
    expect(countMeetings(form())).toBe(2);
    expect(countMeetings(form({ slots: [TUE_PM, THU_AM] }))).toBe(4);
  });

  it("includes both ends of the range", () => {
    // 9/8（二）到 9/15（二）
    expect(countMeetings(form({ startDate: "2026-09-08", endDate: "2026-09-15" }))).toBe(2);
  });

  it("is zero when no class day falls in the range", () => {
    // 9/9（三）到 9/14（一）沒有週二
    expect(countMeetings(form({ startDate: "2026-09-09", endDate: "2026-09-14" }))).toBe(0);
  });

  it("is zero while a date is missing or the range is backwards", () => {
    expect(countMeetings(form({ startDate: "" }))).toBe(0);
    expect(countMeetings(form({ startDate: "2026-09-20", endDate: "2026-09-07" }))).toBe(0);
  });

  it("counts two slots on the same day as two meetings", () => {
    const tueAm = { ...TUE_PM, key: "c", id: "c", startTime: "09:10", endTime: "12:00" };
    expect(countMeetings(form({ slots: [tueAm, TUE_PM] }))).toBe(4);
  });
});

describe("what stops the schedule from being saved", () => {
  it("accepts a normal schedule", () => {
    expect(scheduleProblem(form(), BEFORE_END)).toBeNull();
    expect(scheduleProblem(form({ slots: [TUE_PM, THU_AM] }), BEFORE_END)).toBeNull();
  });

  it("needs both dates in order", () => {
    expect(scheduleProblem(form({ endDate: "" }))).toBe("dates_missing");
    expect(scheduleProblem(form({ startDate: "2026-09-20", endDate: "2026-09-07" }))).toBe("date_order");
  });

  it("needs a start and an end time on every slot", () => {
    expect(scheduleProblem(form({ slots: [{ ...TUE_PM, endTime: "" }] }))).toBe("time_missing");
  });

  it("needs the end after the start", () => {
    expect(scheduleProblem(form({ slots: [{ ...TUE_PM, endTime: "13:10" }] }))).toBe("end_not_after_start");
    expect(scheduleProblem(form({ slots: [{ ...TUE_PM, endTime: "09:00" }] }))).toBe("end_not_after_start");
  });

  it("rejects overlapping slots on the same day but lets them touch", () => {
    const overlapping = { ...TUE_PM, key: "c", id: "c", startTime: "15:00", endTime: "17:00" };
    const touching = { ...TUE_PM, key: "c", id: "c", startTime: "16:00", endTime: "18:00" };
    expect(scheduleProblem(form({ slots: [TUE_PM, overlapping] }))).toBe("overlap");
    expect(scheduleProblem(form({ slots: [TUE_PM, touching] }), BEFORE_END)).toBeNull();
    // 不同天同一個時間沒有問題
    expect(scheduleProblem(form({ slots: [TUE_PM, { ...TUE_PM, key: "c", id: "c", weekday: 2 }] }), BEFORE_END)).toBeNull();
  });

  it("rejects a range without any class day", () => {
    expect(scheduleProblem(form({ startDate: "2026-09-09", endDate: "2026-09-14" }))).toBe("no_sessions");
  });

  it("rejects a period longer than 104 weeks, however the year was typed", () => {
    expect(scheduleProblem(form({ endDate: "2036-09-07" }))).toBe("too_long");
  });

  it("counts weeks from the Monday of the first class, not from the start date", () => {
    // 2026-01-05 是週一，週一三五上課：加 727 天（2028-01-02）是第 104 週，可以；加 728 天落進第 105 週
    const slots = [MON_AM, WED_AM, FRI_AM];
    expect(scheduleProblem(form({ startDate: "2026-01-05", endDate: "2028-01-02", slots }), new Date(2026, 0, 5, 12, 0))).toBeNull();
    expect(scheduleProblem(form({ startDate: "2026-01-05", endDate: "2028-01-03", slots }))).toBe("too_long");
    // 週三開學時第 1 週的週一比開始日早兩天：加 725 天（同一個 2028-01-02）仍是第 104 週，加 726 天就進第 105 週
    expect(scheduleProblem(form({ startDate: "2026-01-07", endDate: "2028-01-02", slots }), new Date(2026, 0, 7, 12, 0))).toBeNull();
    expect(scheduleProblem(form({ startDate: "2026-01-07", endDate: "2028-01-03", slots }))).toBe("too_long");
  });

  it("rejects a schedule whose last class has already ended", () => {
    // 結束日 2026-09-20（週日），所有時段裡最晚的下課時間是週二的 16:00
    expect(scheduleProblem(form({ slots: [TUE_PM, THU_AM] }), new Date(2026, 8, 20, 16, 0))).toBe("already_ended");
    expect(scheduleProblem(form({ slots: [TUE_PM, THU_AM] }), new Date(2026, 8, 20, 15, 59))).toBeNull();
  });

  it("reports an earlier problem instead of already_ended", () => {
    const overlapping = { ...TUE_PM, key: "c", id: "c", startTime: "15:00", endTime: "17:00" };
    expect(scheduleProblem(form({ slots: [TUE_PM, overlapping] }), new Date(2027, 0, 1))).toBe("overlap");
  });
});
