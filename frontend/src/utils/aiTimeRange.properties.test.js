import * as fc from "fast-check";
import { afterEach, describe, expect, it, vi } from "vitest";
import { presetToRange } from "./aiTimeRange";

const ORIGINAL_TZ = process.env.TZ;
const DAY = 86_400_000;
const PRESET_DAYS = { "7d": 7, "30d": 30, "90d": 90 };

const TIME_ZONES = ["UTC", "Asia/Taipei", "America/New_York", "Europe/London", "Australia/Lord_Howe", "America/Santiago"];

const preset = fc.oneof(
  fc.constantFrom("7d", "30d", "90d"),
  /* 沒有對應的代號一律當 90 天 */
  fc.oneof(fc.string({ maxLength: 5 }), fc.constant(undefined), fc.constant(null)),
);

describe("presetToRange properties", () => {
  afterEach(() => {
    vi.useRealTimers();
    if (ORIGINAL_TZ === undefined) delete process.env.TZ;
    else process.env.TZ = ORIGINAL_TZ;
  });

  it("ends now and starts the preset's number of calendar days earlier", async () => {
    await fc.assert(
      fc.property(
        preset,
        fc.date({ min: new Date("2000-01-01T00:00:00Z"), max: new Date("2090-01-01T00:00:00Z"), noInvalidDate: true }),
        fc.constantFrom(...TIME_ZONES),
        (code, now, tz) => {
          process.env.TZ = tz;
          vi.useFakeTimers({ now });
          const { startDate, endDate } = presetToRange(code);
          vi.useRealTimers();
          const days = Object.hasOwn(PRESET_DAYS, String(code)) ? PRESET_DAYS[code] : 90;
          const start = new Date(startDate);
          const end = new Date(endDate);
          expect(end.getTime()).toBe(now.getTime());
          expect(start.toISOString()).toBe(startDate);
          /* 以本地日曆往前推：跨日光節約時實際長度最多差一小時，UTC 則剛好 N 天 */
          const drift = Math.abs(end - start - days * DAY);
          expect(drift).toBeLessThanOrEqual(tz === "UTC" ? 0 : 3_600_000);
        },
      ),
    );
  });

  it("gives longer presets a range that contains the shorter ones", async () => {
    await fc.assert(
      fc.property(fc.date({ min: new Date("2000-01-01T00:00:00Z"), max: new Date("2090-01-01T00:00:00Z"), noInvalidDate: true }), (now) => {
        vi.useFakeTimers({ now });
        const [week, month, quarter] = ["7d", "30d", "90d"].map((code) => presetToRange(code));
        vi.useRealTimers();
        expect(new Set([week.endDate, month.endDate, quarter.endDate]).size).toBe(1);
        expect(quarter.startDate < month.startDate && month.startDate < week.startDate).toBe(true);
      }),
    );
  });
});
