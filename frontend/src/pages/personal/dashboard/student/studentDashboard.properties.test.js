import * as fc from "fast-check";
import { afterEach, describe, expect, it } from "vitest";
import { compareMeetings } from "../../../../utils/classSchedule";
import {
  assignmentsUntilToday,
  buildPracticeMachines,
  pickCurrentWeek,
  practiceMachineActionLabel,
} from "./studentDashboard";

const ORIGINAL_TZ = process.env.TZ;
afterEach(() => {
  if (ORIGINAL_TZ === undefined) delete process.env.TZ;
  else process.env.TZ = ORIGINAL_TZ;
});

/* 執行測試的機器在哪個時區都一樣：課程與作業一律以台北的日曆日為準 */
const TIME_ZONES = ["UTC", "Asia/Taipei", "America/Los_Angeles", "Pacific/Kiritimati", "Etc/GMT+12"];
const pad = (n) => String(n).padStart(2, "0");

const instantArb = fc.date({ min: new Date("2026-08-20T00:00:00Z"), max: new Date("2026-10-10T00:00:00Z"), noInvalidDate: true });

const weeksArb = fc.array(
  fc.record({
    session_date: instantArb.map((date) => date.toISOString().slice(0, 10)),
    start_time: fc.record({ h: fc.integer({ min: 7, max: 21 }), m: fc.constantFrom(0, 10, 30) }).map(({ h, m }) => `${pad(h)}:${pad(m)}:00`),
  }),
  { maxLength: 10 },
).map((weeks) => weeks.map((week, index) => ({ ...week, id: `w${index}`, week_number: index + 1 })));

const assignmentsArb = fc.array(
  fc.record({
    id: fc.uuid(),
    approved_at: fc.oneof(
      instantArb.map((date) => date.toISOString()),
      fc.constant(null),
      fc.constant(undefined),
    ),
  }),
  { maxLength: 10 },
);

/* 台北的日曆日，另外用固定的 +8 小時算，不經待測程式的 Intl 路徑 */
const taipeiDay = (value) => new Date(new Date(value).getTime() + 8 * 3_600_000).toISOString().slice(0, 10);

describe("pickCurrentWeek properties", () => {
  it("does not depend on the order of the weeks or on the viewer's time zone", async () => {
    await fc.assert(
      fc.property(
        weeksArb.chain((weeks) => fc.tuple(fc.constant(weeks), fc.shuffledSubarray(weeks, { minLength: weeks.length }))),
        instantArb,
        fc.constantFrom(...TIME_ZONES),
        ([weeks, shuffled], now, tz) => {
          process.env.TZ = "Asia/Taipei";
          const expected = pickCurrentWeek(weeks, now);
          process.env.TZ = tz;
          const actual = pickCurrentWeek(shuffled, now);
          /* 同一天同一時間的兩筆課次排序時不分先後，比對它們的日期與時間 */
          expect(actual && [actual.session_date, actual.start_time]).toEqual(expected && [expected.session_date, expected.start_time]);
        },
      ),
    );
  });

  it("never moves back to an earlier meeting as time goes on", async () => {
    await fc.assert(
      fc.property(weeksArb, instantArb, instantArb, (weeks, a, b) => {
        const [earlier, later] = a <= b ? [a, b] : [b, a];
        const sorted = [...weeks].sort(compareMeetings);
        const first = pickCurrentWeek(weeks, earlier);
        const second = pickCurrentWeek(weeks, later);
        if (!weeks.length) {
          expect(first).toBeNull();
          return;
        }
        expect(compareMeetings(first, second)).toBeLessThanOrEqual(0);
        expect(sorted).toContain(second);
      }),
    );
  });
});

describe("assignmentsUntilToday properties", () => {
  it("keeps undated assignments and those approved up to the end of today in Taipei, oldest first", async () => {
    await fc.assert(
      fc.property(assignmentsArb, instantArb, fc.constantFrom(...TIME_ZONES), (assignments, now, tz) => {
        process.env.TZ = tz;
        const kept = assignmentsUntilToday(assignments, now);
        const today = taipeiDay(now);
        const expected = assignments.filter((a) => !a.approved_at || taipeiDay(a.approved_at) <= today);
        expect(new Set(kept)).toEqual(new Set(expected));
        expect(kept).toHaveLength(expected.length);
        const times = kept.map((a) => (a.approved_at ? new Date(a.approved_at).getTime() : 0));
        for (let i = 1; i < times.length; i += 1) expect(times[i]).toBeGreaterThanOrEqual(times[i - 1]);
      }),
    );
  });

  it("only ever adds assignments as time goes on", async () => {
    await fc.assert(
      fc.property(assignmentsArb, instantArb, instantArb, (assignments, a, b) => {
        const [earlier, later] = a <= b ? [a, b] : [b, a];
        const before = new Set(assignmentsUntilToday(assignments, earlier));
        const after = new Set(assignmentsUntilToday(assignments, later));
        for (const item of before) expect(after.has(item)).toBe(true);
      }),
    );
  });
});

describe("buildPracticeMachines properties", () => {
  it("keeps one entry per class machine in order and matches live resources by numeric VMID", async () => {
    const vmid = fc.option(fc.integer({ min: 100, max: 110 }), { nil: null });
    await fc.assert(
      fc.property(
        fc.array(fc.record({ vmid, name: fc.string({ maxLength: 5 }), role: fc.string({ maxLength: 5 }), resource_type: fc.constantFrom("lxc", "qemu") }), { maxLength: 6 }),
        fc.uniqueArray(fc.record({ vmid: fc.integer({ min: 100, max: 110 }), name: fc.string({ maxLength: 5 }), status: fc.constantFrom("running", "stopped"), type: fc.constantFrom("lxc", "qemu") }), { maxLength: 6, selector: (r) => r.vmid }),
        fc.boolean(),
        (classMachines, resources, vmidAsString) => {
          /* 即時資源的 vmid 有時是字串 */
          const live = resources.map((r) => ({ ...r, vmid: vmidAsString ? String(r.vmid) : r.vmid }));
          const merged = buildPracticeMachines(classMachines, live);
          expect(merged).toHaveLength(classMachines.length);
          merged.forEach((machine, index) => {
            const source = classMachines[index];
            const resource = source.vmid == null ? undefined : resources.find((r) => r.vmid === source.vmid);
            expect(machine.classMachineName).toBe(source.name);
            expect(machine.classMachineRole).toBe(source.role);
            expect(machine.name).toBe(resource ? resource.name : source.name);
            expect(machine.type).toBe(resource ? resource.type : source.resource_type);
            expect(machine.status).toBe(resource?.status);
          });
        },
      ),
    );
  });
});

describe("practiceMachineActionLabel properties", () => {
  it("is total and says 'configuring' for every machine without a VMID, whatever its status", async () => {
    const t = (key) => key;
    await fc.assert(
      fc.property(
        fc.oneof(fc.constant(null), fc.constant(undefined), fc.record({ vmid: fc.option(fc.integer(), { nil: undefined }), status: fc.option(fc.string({ maxLength: 8 }), { nil: undefined }) }, { requiredKeys: [] })),
        fc.option(fc.integer(), { nil: null }),
        (machine, openingId) => {
          const label = practiceMachineActionLabel(machine, openingId, t);
          if (machine?.vmid == null) expect(label).toBe("studentDashboard.actionConfiguring");
          else expect(label.startsWith("studentDashboard.action")).toBe(true);
        },
      ),
    );
  });
});
