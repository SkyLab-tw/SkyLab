import * as fc from "fast-check";
import { afterEach, describe, expect, it } from "vitest";
import { browserTimeZone } from "./timeZone";

const ORIGINAL_TZ = process.env.TZ;

const TIME_ZONES = [
  "UTC", "Asia/Taipei", "Asia/Tokyo", "Asia/Kolkata", "Asia/Kathmandu", "Australia/Lord_Howe",
  "Pacific/Kiritimati", "Pacific/Chatham", "Europe/London", "Europe/Berlin", "America/St_Johns",
  "America/New_York", "America/Los_Angeles", "America/Santiago", "Pacific/Honolulu", "Etc/GMT+12", "Etc/GMT-14",
];

const dayParts = (date, timeZone) => new Intl.DateTimeFormat("en-CA", {
  timeZone, year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
}).format(date);

describe("browserTimeZone properties", () => {
  afterEach(() => {
    if (ORIGINAL_TZ === undefined) delete process.env.TZ;
    else process.env.TZ = ORIGINAL_TZ;
  });

  // Regression: 257a211c 管理員調整到期與核准延期時，後端以瀏覽器帶來的時區那一天計；
  // 帶出去的時區必須和畫面拆日期用的本地時區是同一個，選的那天存回來才不會差一天
  it("names a zone in which every instant falls on the same local day and time as the page sees it", async () => {
    await fc.assert(
      fc.property(
        fc.constantFrom(...TIME_ZONES),
        fc.date({ min: new Date("1971-01-01T00:00:00Z"), max: new Date("2100-12-31T00:00:00Z"), noInvalidDate: true }),
        (tz, instant) => {
          process.env.TZ = tz;
          const zone = browserTimeZone();
          expect(typeof zone).toBe("string");
          expect(dayParts(instant, zone)).toBe(dayParts(instant, undefined));
          const local = `${instant.getFullYear()}-${String(instant.getMonth() + 1).padStart(2, "0")}-${String(instant.getDate()).padStart(2, "0")}`;
          expect(dayParts(instant, zone).startsWith(local)).toBe(true);
        },
      ),
    );
  });

  it("returns an IANA name the backend's zoneinfo can look up (no offsets or abbreviations)", async () => {
    await fc.assert(
      fc.property(fc.constantFrom(...TIME_ZONES), (tz) => {
        process.env.TZ = tz;
        expect(browserTimeZone()).toMatch(/^(UTC|[A-Z][A-Za-z_]+(\/[A-Za-z0-9_+-]+)+)$/);
      }),
    );
  });
});
