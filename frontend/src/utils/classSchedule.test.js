import { afterEach, beforeAll, describe, expect, it } from "vitest";

import i18n from "../i18n";
import { clockLabel, compareMeetings, countedInWeeks, currentMeeting, describeSchedule, meetingLabel, scheduleLines } from "./classSchedule";

const TUE = { weekday: 1, start_time: "13:10:00", end_time: "16:00:00" };
const THU = { weekday: 3, start_time: "09:10:00", end_time: "12:00:00" };

beforeAll(() => i18n.loadLanguages(["en", "ja"]));
afterEach(() => i18n.changeLanguage("zh-TW"));

describe("describing a class's weekly schedule", () => {
  it("reads a once-a-week class as one phrase", () => {
    expect(describeSchedule([TUE])).toBe("每週二 13:10–16:00");
  });

  it("lists every slot of a class that meets several times a week", () => {
    expect(describeSchedule([TUE, THU])).toBe("每週二 13:10–16:00、週四 09:10–12:00");
  });

  it("orders the slots by weekday, then by start time", () => {
    const tueMorning = { weekday: 1, start_time: "09:10:00", end_time: "12:00:00" };
    expect(describeSchedule([THU, TUE, tueMorning])).toBe(
      "每週二 09:10–12:00、週二 13:10–16:00、週四 09:10–12:00",
    );
  });

  it("takes the form's field names too", () => {
    expect(describeSchedule([{ weekday: 4, startTime: "08:10", endTime: "10:00" }])).toBe("每週五 08:10–10:00");
  });

  it("can leave out the end times where there is little room", () => {
    expect(describeSchedule([TUE], { compact: true })).toBe("每週二 13:10");
    expect(describeSchedule([THU, TUE], { compact: true })).toBe("每週二 13:10、週四 09:10");
  });

  it("is empty for a class without slots", () => {
    expect(describeSchedule([])).toBe("");
    expect(describeSchedule(undefined)).toBe("");
  });

  it("reads naturally in English and Japanese", async () => {
    await i18n.changeLanguage("en");
    expect(describeSchedule([TUE, THU])).toBe("Every Tue 13:10–16:00, Thu 09:10–12:00");
    expect(describeSchedule([TUE, THU], { compact: true })).toBe("Every Tue 13:10, Thu 09:10");
    await i18n.changeLanguage("ja");
    expect(describeSchedule([TUE, THU])).toBe("毎週火曜 13:10–16:00、木曜 09:10–12:00");
    expect(describeSchedule([TUE, THU], { compact: true })).toBe("毎週火曜 13:10、木曜 09:10");
  });
});

describe("labelling one meeting", () => {
  const meeting = { week_number: 3, weekday: 1, start_time: "13:10:00" };

  it("only needs the week number when the class meets once a week", () => {
    expect(meetingLabel({ ...meeting, label_detail: "week" })).toBe("第 3 週");
  });

  it("adds the weekday when the class meets several times a week", () => {
    expect(meetingLabel({ ...meeting, label_detail: "weekday" })).toBe("第 3 週 · 週二");
  });

  it("adds the time when two meetings fall on the same day", () => {
    expect(meetingLabel({ ...meeting, label_detail: "weekday_time" })).toBe("第 3 週 · 週二 13:10");
  });

  it("reads the week number from pages that renamed it", () => {
    expect(meetingLabel({ week: 5, weekday: 3, label_detail: "weekday" })).toBe("第 5 週 · 週四");
  });

  it("is the week number alone when the meeting carries no detail", () => {
    expect(meetingLabel({ week_number: 2 })).toBe("第 2 週");
  });

  it("reads naturally in English and Japanese", async () => {
    await i18n.changeLanguage("en");
    expect(meetingLabel({ ...meeting, label_detail: "weekday" })).toBe("Week 3 · Tue");
    expect(meetingLabel({ ...meeting, label_detail: "weekday_time" })).toBe("Week 3 · Tue 13:10");
    await i18n.changeLanguage("ja");
    expect(meetingLabel({ ...meeting, label_detail: "week" })).toBe("第 3 週");
    expect(meetingLabel({ ...meeting, label_detail: "weekday_time" })).toBe("第 3 週 · 火曜 13:10");
  });
});

describe("ordering meetings", () => {
  it("goes by date, then by start time on the same day", () => {
    const tueAfternoon = { id: "b", week_number: 1, session_date: "2026-09-08", start_time: "13:10:00" };
    const tueMorning = { id: "a", week_number: 1, session_date: "2026-09-08", start_time: "09:10:00" };
    const thursday = { id: "c", week_number: 1, session_date: "2026-09-10", start_time: "09:10:00" };
    const nextWeek = { id: "d", week_number: 2, session_date: "2026-09-15", start_time: "09:10:00" };
    const sorted = [nextWeek, thursday, tueAfternoon, tueMorning].sort(compareMeetings);
    expect(sorted.map((item) => item.id)).toEqual(["a", "b", "c", "d"]);
  });

  it("falls back to the week number for meetings without a date", () => {
    const sorted = [{ id: "b", week_number: 2 }, { id: "a", week_number: 1 }].sort(compareMeetings);
    expect(sorted.map((item) => item.id)).toEqual(["a", "b"]);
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

describe("currentMeeting", () => {
  // 每週二 13:10、週四 09:10；2026-09-08 是週二
  const meeting = (id, session_date, start_time) => ({ id, session_date, start_time });
  const weeks = [
    meeting("w1-tue", "2026-09-08", "13:10:00"),
    meeting("w1-thu", "2026-09-10", "09:10:00"),
    meeting("w2-tue", "2026-09-15", "13:10:00"),
    meeting("w2-thu", "2026-09-17", "09:10:00"),
  ];
  const pick = (today, clock = "12:00") => currentMeeting(weeks, today, clock)?.id;

  it("is today's meeting all day on a class day, even before class starts", () => {
    expect(pick("2026-09-08", "08:00")).toBe("w1-tue");
    expect(pick("2026-09-10", "23:00")).toBe("w1-thu");
  });

  it("stays on the most recent meeting between class days", () => {
    // 週三：上一次是週二那一堂；週五到下週一：週四那一堂
    expect(pick("2026-09-09")).toBe("w1-tue");
    expect(pick("2026-09-14")).toBe("w1-thu");
  });

  it("is the first meeting before the course starts", () => {
    expect(pick("2026-09-01")).toBe("w1-tue");
  });

  it("is the last meeting after the course ends", () => {
    expect(pick("2026-12-01")).toBe("w2-thu");
  });

  it("follows the clock when two meetings fall on the same day", () => {
    const sameDay = [
      meeting("am", "2026-09-08", "09:10:00"),
      meeting("pm", "2026-09-08", "13:10:00"),
    ];
    // 上午那堂還沒開始也先看上午；下午那堂開始後才換過去
    expect(currentMeeting(sameDay, "2026-09-08", "08:00").id).toBe("am");
    expect(currentMeeting(sameDay, "2026-09-08", "12:00").id).toBe("am");
    expect(currentMeeting(sameDay, "2026-09-08", "13:10").id).toBe("pm");
  });

  it("is nothing for a class without meetings", () => {
    expect(currentMeeting([], "2026-09-08", "12:00")).toBeNull();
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

  it("counts a class that meets several times a week in sessions", () => {
    expect(countedInWeeks([{ label_detail: "weekday" }, { label_detail: "weekday" }])).toBe(false);
    expect(countedInWeeks([{ label_detail: "weekday_time" }])).toBe(false);
  });
});
