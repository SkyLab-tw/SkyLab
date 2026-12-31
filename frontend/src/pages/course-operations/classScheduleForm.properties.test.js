import * as fc from "fast-check";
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
} from "./classScheduleForm";

const DAY_MS = 86_400_000;
/* 2000～2099 年的本地日期（中午，避開夏令時間切換的那一小時） */
const localDay = fc.integer({ min: 0, max: 36_500 }).map((offset) => {
  const date = new Date(2000, 0, 1, 12);
  date.setDate(date.getDate() + offset);
  return date;
});
const isoOf = (stamp) => new Date(stamp).toISOString().slice(0, 10);
const isoDay = fc.integer({ min: Date.UTC(2000, 0, 1) / DAY_MS, max: Date.UTC(2099, 11, 31) / DAY_MS }).map((day) => isoOf(day * DAY_MS));

const time = fc.integer({ min: 0, max: 23 * 60 + 58 }).map((minutes) =>
  `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`);
const slotTimes = fc.tuple(time, time).filter(([a, b]) => a !== b).map(([a, b]) => (a < b ? [a, b] : [b, a]));
const slot = fc.tuple(fc.integer({ min: 0, max: 6 }), slotTimes, fc.option(fc.uuid(), { nil: null })).map(([weekday, [startTime, endTime], id]) => ({
  key: id ?? `k-${weekday}-${startTime}`,
  id,
  weekday,
  startTime,
  endTime,
}));
const slots = fc.uniqueArray(slot, { minLength: 1, maxLength: MAX_SLOTS, selector: (item) => item.key });

function form(overrides) {
  return { name: "Linux", term: "115-1", location: "", bootLeadMinutes: 10, shutdownGraceMinutes: 30, ...overrides };
}

/* 逐日數：開始日到結束日（含頭尾）每一天看是星期幾，週一是 0 */
function bruteForceMeetings({ startDate, endDate, slots: list }) {
  let total = 0;
  for (let stamp = Date.parse(startDate); stamp <= Date.parse(endDate); stamp += DAY_MS) {
    const weekday = (new Date(stamp).getUTCDay() + 6) % 7;
    total += list.filter((item) => Number(item.weekday) === weekday).length;
  }
  return total;
}

const lastDayOfMonth = (year, month) => new Date(year, month + 1, 0).getDate();

describe("createClassScheduleForm properties", () => {
  // Regression: f287487e 預設結束日用 setMonth(+4)，10/31 會溢位到 3 月；要停在目標月份的最後一天
  it("ends the default term exactly four calendar months after the start, clamped to the month end", async () => {
    await fc.assert(
      fc.property(localDay, (today) => {
        const created = createClassScheduleForm(null, today);
        const [sy, sm, sd] = created.startDate.split("-").map(Number);
        const [ey, em, ed] = created.endDate.split("-").map(Number);
        const months = (ey - sy) * 12 + (em - sm);
        expect(months).toBe(4);
        expect(ed).toBe(Math.min(sd, lastDayOfMonth(ey, em - 1)));
      }),
    );
  });

  it("starts on the coming Monday (today included) and is saveable as created", async () => {
    await fc.assert(
      fc.property(localDay, (today) => {
        const created = createClassScheduleForm(null, today);
        const start = new Date(`${created.startDate}T12:00:00`);
        expect(start.getDay()).toBe(1);
        const daysAhead = Math.round((start - new Date(today.getFullYear(), today.getMonth(), today.getDate(), 12)) / DAY_MS);
        expect(daysAhead).toBeGreaterThanOrEqual(0);
        expect(daysAhead).toBeLessThan(7);
        // 預設的時段就在開始日那天，整份課表一建好就能存（以建立當下為準，不用實際時間）
        expect(created.slots).toHaveLength(1);
        expect(created.slots[0].weekday).toBe(0);
        expect(scheduleProblem(created, today)).toBeNull();
        expect(created.term).toBe(rocTermOf(start));
      }),
    );
  });

  it("is deterministic for the same day so an untouched form is never seen as edited", async () => {
    await fc.assert(
      fc.property(localDay, (today) => {
        expect(createClassScheduleForm(null, new Date(today))).toEqual(createClassScheduleForm(null, new Date(today)));
      }),
    );
  });

  it("round-trips a saved class through the payload unchanged", async () => {
    const savedSlot = fc.tuple(fc.uuid(), fc.integer({ min: 0, max: 6 }), slotTimes).map(([id, weekday, [start, end]]) => ({
      id,
      weekday,
      start_time: `${start}:00`,
      end_time: `${end}:00`,
    }));
    await fc.assert(
      fc.property(
        fc.uniqueArray(savedSlot, { minLength: 1, maxLength: MAX_SLOTS, selector: (item) => item.id }),
        isoDay,
        isoDay,
        fc.constantFrom(0, 5, 10, 15, 30),
        fc.constantFrom(0, 10, 30, 60),
        (scheduleSlots, a, b, boot, grace) => {
          const [startDate, endDate] = a <= b ? [a, b] : [b, a];
          const item = {
            name: "Linux 實務", term: "115-1", location: "A201", start_date: startDate, end_date: endDate,
            schedule_slots: scheduleSlots, boot_lead_minutes: boot, shutdown_grace_minutes: grace,
          };
          const payload = classSchedulePayload(createClassScheduleForm(item));
          expect(payload).toEqual({
            name: "Linux 實務", term: "115-1", location: "A201", start_date: startDate, end_date: endDate,
            slots: scheduleSlots.map((saved) => ({
              id: saved.id, weekday: saved.weekday, start_time: saved.start_time.slice(0, 5), end_time: saved.end_time.slice(0, 5),
            })),
            boot_lead_minutes: boot,
            shutdown_grace_minutes: grace,
          });
        },
      ),
    );
  });
});

describe("rocTermOf properties", () => {
  // Regression: f287487e 預設學期原本一律寫「民國年-1」，2～7 月開課也寫成第一學期、1 月開課學年度多一年
  it("changes term only on Aug 1 and Feb 1, always to the next term", async () => {
    await fc.assert(
      fc.property(localDay, (day) => {
        const next = new Date(day);
        next.setDate(next.getDate() + 1);
        const [year, semester] = rocTermOf(day).split("-").map(Number);
        const boundary = next.getDate() === 1 && (next.getMonth() === 7 || next.getMonth() === 1);
        if (!boundary) expect(rocTermOf(next)).toBe(rocTermOf(day));
        else expect(rocTermOf(next)).toBe(semester === 1 ? `${year}-2` : `${year + 1}-1`);
      }),
    );
  });

  it("names the academic year that started on the most recent Aug 1", async () => {
    await fc.assert(
      fc.property(localDay, (day) => {
        const [year] = rocTermOf(day).split("-").map(Number);
        const academicStart = new Date(year + 1911, 7, 1);
        const nextStart = new Date(year + 1912, 7, 1);
        expect(day >= academicStart && day < nextStart).toBe(true);
      }),
    );
  });
});

describe("slot editing properties", () => {
  it("adds a slot on a free weekday with the last slot's times, keeps keys unique and stops at the limit", async () => {
    await fc.assert(
      fc.property(slots, (list) => {
        const before = form({ startDate: "2026-09-07", endDate: "2026-12-31", slots: list });
        const after = addSlot(before);
        if (list.length >= MAX_SLOTS) {
          expect(after).toBe(before);
          return;
        }
        expect(after.slots.slice(0, -1)).toEqual(list);
        const added = after.slots.at(-1);
        expect(added.id).toBeNull();
        expect([added.startTime, added.endTime]).toEqual([list.at(-1).startTime, list.at(-1).endTime]);
        const taken = new Set(list.map((item) => item.weekday));
        if (taken.size < 7) expect(taken.has(added.weekday)).toBe(false);
        expect(new Set(after.slots.map((item) => item.key)).size).toBe(after.slots.length);
      }),
    );
  });

  it("keeps a saveable schedule saveable after adding a slot", async () => {
    await fc.assert(
      fc.property(slots, isoDay, fc.integer({ min: 6, max: 400 }), (list, startDate, length) => {
        const endDate = isoOf(Date.parse(startDate) + length * DAY_MS);
        const before = form({ startDate, endDate, slots: list });
        // 以開始日為準：期間再遠也不會被「已經結束」擋下
        const now = new Date(startDate);
        if (scheduleProblem(before, now) !== null) return;
        expect(scheduleProblem(addSlot(before), now)).toBeNull();
      }),
    );
  });

  it("never removes the last slot and only removes the slot asked for", async () => {
    await fc.assert(
      fc.property(slots, fc.nat(), (list, pick) => {
        const target = list[pick % list.length].key;
        const after = removeSlot(form({ slots: list }), target);
        if (list.length === 1) expect(after.slots).toEqual(list);
        else expect(after.slots).toEqual(list.filter((item) => item.key !== target));
        expect(after.slots.length).toBeGreaterThanOrEqual(1);
      }),
    );
  });
});

describe("countMeetings / scheduleProblem properties", () => {
  it("agrees with counting the class days one by one", async () => {
    await fc.assert(
      fc.property(slots, isoDay, fc.integer({ min: -3, max: 800 }), (list, startDate, length) => {
        const endDate = isoOf(Date.parse(startDate) + length * DAY_MS);
        const schedule = form({ startDate, endDate, slots: list });
        expect(countMeetings(schedule)).toBe(length < 0 ? 0 : bruteForceMeetings(schedule));
      }),
    );
  });

  it("never counts fewer meetings when the end date moves later", async () => {
    await fc.assert(
      fc.property(slots, isoDay, fc.nat({ max: 400 }), fc.nat({ max: 60 }), (list, startDate, length, extra) => {
        const end = (days) => isoOf(Date.parse(startDate) + days * DAY_MS);
        expect(countMeetings(form({ startDate, endDate: end(length + extra), slots: list })))
          .toBeGreaterThanOrEqual(countMeetings(form({ startDate, endDate: end(length), slots: list })));
      }),
    );
  });

  it("gives the same verdict whatever order the slots are listed in", async () => {
    await fc.assert(
      fc.property(slots, isoDay, fc.integer({ min: -3, max: 30 }), fc.nat(), (list, startDate, length, seed) => {
        const endDate = isoOf(Date.parse(startDate) + length * DAY_MS);
        const shuffled = [...list].sort((a, b) => ((a.key.length * 31 + seed) % 7) - ((b.key.length * 31 + seed) % 7)).reverse();
        expect(scheduleProblem(form({ startDate, endDate, slots: shuffled }))).toBe(
          scheduleProblem(form({ startDate, endDate, slots: list })),
        );
      }),
    );
  });

  it("flags an overlap exactly when two slots on the same weekday share time", async () => {
    await fc.assert(
      fc.property(slots, (list) => {
        const schedule = form({ startDate: "2026-09-07", endDate: "2026-12-31", slots: list });
        const overlapping = list.some((a, i) => list.some((b, j) => i < j && a.weekday === b.weekday
          && Math.max(minutes(a.startTime), minutes(b.startTime)) < Math.min(minutes(a.endTime), minutes(b.endTime))));
        expect(scheduleProblem(schedule) === "overlap").toBe(overlapping);
      }),
    );
  });
});

function minutes(hhmm) {
  const [h, m] = hhmm.split(":").map(Number);
  return h * 60 + m;
}
