import * as fc from "fast-check";
import { afterAll, beforeAll, describe, expect, it } from "vitest";
import i18n from "../i18n";
import {
  clockLabel,
  compareMeetings,
  countedInWeeks,
  currentMeeting,
  describeSchedule,
  meetingLabel,
  scheduleLines,
  weekdayShort,
} from "./classSchedule";
import { joinList } from "./joinList";

const LANGUAGES = ["zh-TW", "en", "ja"];
const pad = (n) => String(n).padStart(2, "0");

beforeAll(() => i18n.loadLanguages(["en", "ja"]));
afterAll(() => i18n.changeLanguage("zh-TW"));

const clock = fc.record({ h: fc.integer({ min: 0, max: 23 }), m: fc.integer({ min: 0, max: 59 }) })
  .map(({ h, m }) => `${pad(h)}:${pad(m)}`);

/* 每週時段：同一個星期＋上課時間不重複（後端也不允許同一時間兩段） */
const slotsArb = fc.uniqueArray(
  fc.record({ weekday: fc.integer({ min: 0, max: 6 }), start: clock, end: clock }),
  { maxLength: 7, selector: (slot) => `${slot.weekday}@${slot.start}` },
);

const snake = (slot) => ({ weekday: slot.weekday, start_time: `${slot.start}:00`, end_time: `${slot.end}:00` });
const camel = (slot) => ({ weekday: slot.weekday, startTime: slot.start, endTime: slot.end });

/* 依上課日、上課時間排好的課次（呼叫端傳給 currentMeeting 的形狀） */
const meetingsArb = fc
  .array(
    fc.record({
      session_date: fc.date({ min: new Date("2026-09-01T00:00:00Z"), max: new Date("2026-09-30T00:00:00Z"), noInvalidDate: true })
        .map((date) => date.toISOString().slice(0, 10)),
      start_time: clock.map((time) => `${time}:00`),
    }),
    { maxLength: 10 },
  )
  .map((meetings) => meetings
    .map((meeting, index) => ({ ...meeting, week_number: index + 1 }))
    .sort(compareMeetings)
    .map((meeting, index) => ({ ...meeting, id: index })));

/* 某一個時間點：班級時區的日期（YYYY-MM-DD）與時鐘（HH:MM） */
const momentArb = fc.record({
  today: fc.date({ min: new Date("2026-08-25T00:00:00Z"), max: new Date("2026-10-05T00:00:00Z"), noInvalidDate: true })
    .map((date) => date.toISOString().slice(0, 10)),
  clock,
});

const before = (a, b) => a.today < b.today || (a.today === b.today && a.clock <= b.clock);

describe("scheduleLines properties", () => {
  it("does not depend on the order the slots arrive in", async () => {
    await fc.assert(
      fc.property(slotsArb.chain((slots) => fc.tuple(fc.constant(slots), fc.shuffledSubarray(slots, { minLength: slots.length }))), ([slots, shuffled]) => {
        expect(scheduleLines(shuffled.map(snake))).toEqual(scheduleLines(slots.map(snake)));
        expect(scheduleLines(shuffled.map(snake), { compact: true })).toEqual(scheduleLines(slots.map(snake), { compact: true }));
      }),
    );
  });

  it("reads the form's camelCase slots the same as the backend's snake_case slots", async () => {
    for (const lng of LANGUAGES) {
      await i18n.changeLanguage(lng);
      await fc.assert(
        fc.property(slotsArb, (slots) => {
          expect(scheduleLines(slots.map(camel))).toEqual(scheduleLines(slots.map(snake)));
        }),
      );
    }
  });

  it("gives one phrase per slot, ordered by weekday, and the compact phrase is the start of the full one", async () => {
    for (const lng of LANGUAGES) {
      await i18n.changeLanguage(lng);
      await fc.assert(
        fc.property(slotsArb, (slots) => {
          const full = scheduleLines(slots.map(snake));
          const compact = scheduleLines(slots.map(snake), { compact: true });
          expect(full).toHaveLength(slots.length);
          expect(compact).toHaveLength(slots.length);
          compact.forEach((line, index) => expect(full[index].startsWith(line)).toBe(true));
          /* 每一句都寫著那個時段的星期與開始時間，依星期排 */
          const weekdays = slots.map((slot) => slot.weekday).sort((a, b) => a - b);
          full.forEach((line, index) => expect(line).toContain(weekdayShort(weekdays[index])));
          expect(describeSchedule(slots.map(snake))).toBe(joinList(full));
        }),
      );
    }
  });
});

describe("compareMeetings properties", () => {
  const meeting = fc.record(
    {
      session_date: fc.option(fc.constantFrom("2026-09-08", "2026-09-10", "2026-09-15"), { nil: undefined }),
      start_time: fc.option(fc.constantFrom("09:10:00", "13:10:00", "13:10"), { nil: null }),
      week_number: fc.option(fc.integer({ min: 1, max: 18 }), { nil: undefined }),
    },
    { requiredKeys: [] },
  );

  it("is a consistent ordering: reflexive, antisymmetric and transitive", async () => {
    await fc.assert(
      fc.property(meeting, meeting, meeting, (a, b, c) => {
        expect(compareMeetings(a, a)).toBe(0);
        /* 用相加比對：Math.sign(0) 與 -Math.sign(0) 是 +0 與 -0，Object.is 會當成不同 */
        expect(Math.sign(compareMeetings(a, b)) + Math.sign(compareMeetings(b, a))).toBe(0);
        if (compareMeetings(a, b) <= 0 && compareMeetings(b, c) <= 0) {
          expect(compareMeetings(a, c)).toBeLessThanOrEqual(0);
        }
      }),
    );
  });
});

describe("currentMeeting properties", () => {
  it("is one of the meetings, and nothing only when there are none", async () => {
    await fc.assert(
      fc.property(meetingsArb, momentArb, (meetings, { today, clock: now }) => {
        const current = currentMeeting(meetings, today, now);
        if (!meetings.length) expect(current).toBeNull();
        else expect(meetings).toContain(current);
      }),
    );
  });

  it("is today's meeting on a class day and otherwise the latest past one (or the first)", async () => {
    await fc.assert(
      fc.property(meetingsArb, momentArb, (meetings, { today, clock: now }) => {
        if (!meetings.length) return;
        const current = currentMeeting(meetings, today, now);
        if (meetings.some((m) => m.session_date === today)) {
          expect(current.session_date).toBe(today);
        } else if (meetings.some((m) => m.session_date < today)) {
          expect(current.session_date < today).toBe(true);
          expect(meetings.some((m) => m.session_date > current.session_date && m.session_date < today)).toBe(false);
        } else {
          expect(current).toBe(meetings[0]);
        }
      }),
    );
  });

  it("never moves back to an earlier meeting as time goes on", async () => {
    await fc.assert(
      fc.property(meetingsArb, momentArb, momentArb, (meetings, a, b) => {
        if (!meetings.length) return;
        const [earlier, later] = before(a, b) ? [a, b] : [b, a];
        const first = currentMeeting(meetings, earlier.today, earlier.clock);
        const second = currentMeeting(meetings, later.today, later.clock);
        expect(meetings.indexOf(second)).toBeGreaterThanOrEqual(meetings.indexOf(first));
      }),
    );
  });
});

describe("countedInWeeks properties", () => {
  const meetings = fc.array(
    fc.record({ label_detail: fc.constantFrom("week", "weekday", "weekday_time", undefined, null) }, { requiredKeys: [] }),
    { maxLength: 6 },
  );

  it("counts a combined list in weeks only when both halves are, in any order", async () => {
    await fc.assert(
      fc.property(meetings, meetings, (a, b) => {
        expect(countedInWeeks([...a, ...b])).toBe(countedInWeeks(a) && countedInWeeks(b));
        expect(countedInWeeks([...b, ...a])).toBe(countedInWeeks([...a, ...b]));
      }),
    );
  });
});

describe("meetingLabel and clockLabel properties", () => {
  it("falls back to the week-only label for any unknown level of detail", async () => {
    await fc.assert(
      fc.property(
        fc.integer({ min: 1, max: 30 }),
        /* Object.prototype 上的名稱（toString、constructor…）後端不會送，查表會拿到函式，另外在回報裡說明 */
        fc.string({ maxLength: 12 }).filter((text) => !["week", "weekday", "weekday_time"].includes(text) && !(text in Object.prototype)),
        (week, detail) => {
          expect(meetingLabel({ week_number: week, weekday: 1, label_detail: detail }))
            .toBe(meetingLabel({ week_number: week, label_detail: "week" }));
          expect(meetingLabel({ week_number: week, label_detail: "week" })).toContain(String(week));
        },
      ),
    );
  });

  it("is idempotent, total and at most five characters long", async () => {
    await fc.assert(
      fc.property(fc.oneof(fc.string({ unit: "binary" }), fc.constant(null), fc.constant(undefined), fc.integer()), (value) => {
        const label = clockLabel(value);
        expect(label.length).toBeLessThanOrEqual(5);
        expect(clockLabel(label)).toBe(label);
      }),
    );
  });
});
