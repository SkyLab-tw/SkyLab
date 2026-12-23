import * as fc from "fast-check";
import { afterEach, describe, expect, it } from "vitest";
import { effectiveExpiryIso, isExpiryFromWindow, localDateIso, parseDateOnly } from "./lifecycleFormat";

const ORIGINAL_TZ = process.env.TZ;
afterEach(() => {
  if (ORIGINAL_TZ === undefined) delete process.env.TZ;
  else process.env.TZ = ORIGINAL_TZ;
});

/* 使用者可能在的時區：有半小時、45 分、夏令時間、換日線兩側 */
const TIME_ZONES = [
  "Asia/Taipei", "UTC", "America/Los_Angeles", "America/New_York", "Europe/London", "Europe/Berlin",
  "Asia/Kolkata", "Asia/Kathmandu", "Australia/Adelaide", "Pacific/Auckland", "Pacific/Kiritimati", "Pacific/Pago_Pago",
  "America/St_Johns", "Asia/Tehran",
];
const timeZone = fc.constantFrom(...TIME_ZONES);
const DAY_MS = 86_400_000;
const instant = fc.integer({ min: Date.UTC(2000, 0, 1), max: Date.UTC(2099, 11, 31) });
const isoDate = fc.integer({ min: Date.UTC(2000, 0, 1) / DAY_MS, max: Date.UTC(2099, 11, 31) / DAY_MS })
  .map((day) => new Date(day * DAY_MS).toISOString().slice(0, 10));

/* 不靠 Date 的本地時區：用 Intl 算某個時區裡的日曆日 */
function calendarDayIn(zone, stamp) {
  return new Intl.DateTimeFormat("en-CA", { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date(stamp));
}

/* 某時區裡那一天的 23:59:59（後端 expiry_service.end_of_day 存的值） */
function endOfDayIn(zone, iso) {
  const [y, m, d] = iso.split("-").map(Number);
  const wanted = Date.UTC(y, m - 1, d, 23, 59, 59);
  let guess = wanted;
  for (let round = 0; round < 3; round += 1) {
    const parts = Object.fromEntries(
      new Intl.DateTimeFormat("en-US", { timeZone: zone, hourCycle: "h23", year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric" })
        .formatToParts(new Date(guess))
        .map((part) => [part.type, part.value]),
    );
    const shown = Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day), Number(parts.hour), Number(parts.minute), Number(parts.second));
    guess += wanted - shown;
  }
  return new Date(guess).toISOString();
}

describe("effectiveExpiryIso properties", () => {
  // Regression: 2f11db1e 時段迄原本用 UTC 日期拆，台灣的 11/08 03:00 寫成 11/07，跟總覽的本地時間差一天
  it("splits the window end into the calendar day of the browser's time zone", async () => {
    await fc.assert(
      fc.property(timeZone, instant, (zone, stamp) => {
        process.env.TZ = zone;
        expect(effectiveExpiryIso({ window_end_at: new Date(stamp).toISOString() })).toBe(calendarDayIn(zone, stamp));
      }),
    );
  });

  // Regression: 257a211c 選的日期存成選的人當地那天的最後一刻，在同一個時區讀回來要是選的那天
  it("reads back the day that was picked in the same time zone", async () => {
    await fc.assert(
      fc.property(timeZone, isoDate, (zone, picked) => {
        const stored = endOfDayIn(zone, picked);
        process.env.TZ = zone;
        expect(effectiveExpiryIso({ window_end_at: stored })).toBe(picked);
        // 到期日也定在同一天：以到期日為準
        expect(isExpiryFromWindow({ expiry_date: picked, window_end_at: stored })).toBe(false);
      }),
    );
  });

  // Regression: 7b0db07e 到期日與核准時段要取較早者，其他畫面只看其中一個
  it("takes the earlier of the TTL date and the window end, and says which one it came from", async () => {
    await fc.assert(
      fc.property(timeZone, fc.option(isoDate, { nil: null }), fc.option(instant, { nil: null }), (zone, expiry, windowEnd) => {
        process.env.TZ = zone;
        const resource = { expiry_date: expiry, window_end_at: windowEnd == null ? null : new Date(windowEnd).toISOString() };
        const windowDay = windowEnd == null ? null : calendarDayIn(zone, windowEnd);
        const effective = effectiveExpiryIso(resource);
        const candidates = [expiry, windowDay].filter(Boolean);
        if (!candidates.length) {
          expect(effective).toBeNull();
          expect(isExpiryFromWindow(resource)).toBe(false);
          return;
        }
        for (const day of candidates) expect(effective <= day).toBe(true);
        expect(candidates).toContain(effective);
        // 同一天以到期日為準（它帶實際截止時刻）
        expect(isExpiryFromWindow(resource)).toBe(windowDay !== null && (expiry === null || windowDay < expiry));
      }),
    );
  });

  it("accepts a full timestamp as the TTL date and ignores an unreadable window end", async () => {
    await fc.assert(
      fc.property(isoDate, fc.constantFrom("T00:00:00Z", "T23:59:59+08:00", " 12:00"), fc.constantFrom("not a date", "", "2026-13-45T99:00"), (expiry, suffix, junk) => {
        expect(effectiveExpiryIso({ expiry_date: expiry + suffix, window_end_at: junk })).toBe(expiry);
        expect(isExpiryFromWindow({ expiry_date: expiry + suffix, window_end_at: junk })).toBe(false);
      }),
    );
  });
});

describe("parseDateOnly / localDateIso properties", () => {
  it("round-trips a plain date in any time zone without shifting a day", async () => {
    await fc.assert(
      fc.property(timeZone, isoDate, (zone, iso) => {
        process.env.TZ = zone;
        expect(localDateIso(parseDateOnly(iso))).toBe(iso);
      }),
    );
  });
});
