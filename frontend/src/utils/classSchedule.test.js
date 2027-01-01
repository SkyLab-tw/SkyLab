import { afterEach, beforeAll, describe, expect, it } from "vitest";

import i18n from "../i18n";
import {
  clockLabel,
  countedInWeeks,
  describeSchedule,
  meetingLabel,
  scheduleLines,
} from "./classSchedule";

const TUE = { weekday: 1, start_time: "13:10:00", end_time: "16:00:00" };
const THU = { weekday: 3, start_time: "09:10:00", end_time: "12:00:00" };

beforeAll(() => i18n.loadLanguages(["en", "ja"]));
afterEach(() => i18n.changeLanguage("zh-TW"));

describe("describing a class's weekly schedule", () => {
  it("reads a once-a-week class as one phrase", () => {
    expect(describeSchedule([TUE])).toBe("每週二 13:10–16:00");
  });
});

describe("labelling one meeting", () => {
  const meeting = { week_number: 3, weekday: 1, start_time: "13:10:00" };

  it("only needs the week number when the class meets once a week", () => {
    expect(meetingLabel({ ...meeting, label_detail: "week" })).toBe("第 3 週");
  });
});

describe("shortening a clock time", () => {
  it("drops the seconds", () => {
    expect(clockLabel("09:10:00")).toBe("09:10");
    expect(clockLabel("09:10")).toBe("09:10");
    expect(clockLabel(null)).toBe("");
  });
});

describe("listing the schedule one slot per line", () => {
  it("gives each slot its own phrase, in the same order as the sentence", () => {
    expect(scheduleLines([THU, TUE])).toEqual(["每週二 13:10–16:00", "週四 09:10–12:00"]);
    expect(scheduleLines([THU, TUE], { compact: true })).toEqual(["每週二 13:10", "週四 09:10"]);
    expect(scheduleLines(undefined)).toEqual([]);
  });
});

describe("countedInWeeks", () => {
  it("counts a once-a-week class in weeks: every meeting is its own week", () => {
    expect(countedInWeeks([{ label_detail: "week" }, { label_detail: "week" }])).toBe(true);
    // 舊資料沒有 label_detail 的當成一週一次
    expect(countedInWeeks([{}, {}])).toBe(true);
    expect(countedInWeeks([])).toBe(true);
    expect(countedInWeeks(undefined)).toBe(true);
  });
});
