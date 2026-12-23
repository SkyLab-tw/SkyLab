import * as fc from "fast-check";
import { afterAll, afterEach, beforeAll, describe, expect, it } from "vitest";
import i18n from "../i18n";
import {
  formatDate,
  formatDateTime,
  formatExpiryDate,
  formatMonthDay,
  formatShortDateTime,
  formatTime,
} from "./formatDate";

/* 不同 ICU 版本在日期與時間之間可能放 U+202F，比對前統一成一般空白 */
const plain = (value) => value?.replace(/\s/g, " ");
const pad = (n) => String(n).padStart(2, "0");

const ORIGINAL_TZ = process.env.TZ;

/* 正負時區、半小時時區、午夜切換日光節約的時區（Santiago、Havana、Beirut）都放進來 */
const TIME_ZONES = [
  "UTC", "Asia/Taipei", "Asia/Tokyo", "Asia/Kolkata", "Australia/Lord_Howe", "Pacific/Kiritimati",
  "Europe/London", "America/St_Johns", "America/New_York", "America/Los_Angeles", "America/Santiago",
  "America/Havana", "Asia/Beirut", "Pacific/Honolulu", "Pacific/Pago_Pago", "Etc/GMT+12", "Etc/GMT-14",
];

/* 月份 1–12 的天數；setUTCFullYear 收字面的年份（不會把 0–99 年當成 19xx） */
const daysInMonth = (year, month) => {
  const date = new Date(0);
  date.setUTCFullYear(year, month, 0);
  return date.getUTCDate();
};

/* 一個存在的日曆日：年月日都從 UTC 的天數算，與待測程式走本地時區的路徑無關 */
const calendarDay = (minYear, maxYear) => fc
  .record({ year: fc.integer({ min: minYear, max: maxYear }), month: fc.integer({ min: 1, max: 12 }), day: fc.integer({ min: 1, max: 31 }) })
  .map(({ year, month, day }) => ({ year, month, day: Math.min(day, daysInMonth(year, month)) }));

const isoDay = ({ year, month, day }) => `${String(year).padStart(4, "0")}-${pad(month)}-${pad(day)}`;

describe("formatDate properties", () => {
  let previousLanguage;
  beforeAll(async () => {
    previousLanguage = i18n.language;
    await i18n.changeLanguage("zh-TW");
  });
  afterEach(() => {
    if (ORIGINAL_TZ === undefined) delete process.env.TZ;
    else process.env.TZ = ORIGINAL_TZ;
  });
  afterAll(async () => {
    await i18n.changeLanguage(previousLanguage);
  });

  // Regression: 749d6247 純日期字串被 new Date() 當成 UTC 午夜，負時區的使用者看到前一天
  it("shows a date-only string as that literal calendar day in every time zone", async () => {
    await fc.assert(
      fc.property(calendarDay(1000, 9999), fc.constantFrom(...TIME_ZONES), (day, tz) => {
        process.env.TZ = tz;
        const text = isoDay(day);
        expect(formatDate(text)).toBe(`${day.year}/${pad(day.month)}/${pad(day.day)}`);
        expect(formatMonthDay(text)).toBe(`${day.month}/${day.day}`);
        expect(formatExpiryDate(text).date).toBe(formatDate(text));
      }),
    );
  });

  // Regression: 749d6247 純日期的 02-31 不能進位成下個月，要當成無效日期
  it("rejects exactly the date-only strings whose day does not exist", async () => {
    await fc.assert(
      fc.property(
        fc.integer({ min: 1000, max: 9999 }),
        fc.integer({ min: 0, max: 13 }),
        fc.integer({ min: 0, max: 39 }),
        fc.constantFrom(...TIME_ZONES),
        (year, month, day, tz) => {
          process.env.TZ = tz;
          const text = `${year}-${pad(month)}-${pad(day)}`;
          const exists = month >= 1 && month <= 12 && day >= 1 && day <= daysInMonth(year, month);
          expect(formatDate(text) !== "—").toBe(exists);
          expect(formatExpiryDate(text) !== null).toBe(exists);
        },
      ),
    );
  });

  // 純日期照字面顯示也包含西元 100 年以前：new Date(50, 0, 1) 會把兩位數年份當成 1950
  // 已知反例："0050-01-01" 顯示成 "1950/01/01"（toValidDate 用 new Date(year, …) 建構）
  it.fails("keeps the literal year of date-only strings before year 100", async () => {
    await fc.assert(
      fc.property(calendarDay(1, 99), (day) => {
        process.env.TZ = "UTC";
        const year = Number(formatDate(isoDay(day)).split("/")[0]);
        expect(year).toBe(day.year);
      }),
      { examples: [[{ year: 50, month: 1, day: 1 }]] },
    );
  });

  // Regression: 749d6247 到期日另附截止時刻：後端以到期日 00:00 UTC 為界，負時區落在前一天要連月日一起標
  it("labels the cutoff as 00:00 UTC of the expiry day, with the earlier day where it falls before", async () => {
    await fc.assert(
      fc.property(calendarDay(1971, 2100), fc.constantFrom(...TIME_ZONES), (day, tz) => {
        process.env.TZ = tz;
        const cutoffAt = new Date(Date.UTC(day.year, day.month - 1, day.day));
        const expiry = formatExpiryDate(isoDay(day));
        const cutoff = plain(expiry.cutoff);
        const local = `${pad(cutoffAt.getHours())}:${pad(cutoffAt.getMinutes())}`;
        if (cutoffAt.getTimezoneOffset() > 0) {
          /* 本地時間比 UTC 慢：00:00 UTC 是前一天 */
          const before = new Date(Date.UTC(day.year, day.month - 1, day.day - 1));
          expect(cutoff).toBe(`${pad(before.getUTCMonth() + 1)}/${pad(before.getUTCDate())} ${local} 截止`);
        } else {
          expect(cutoff).toBe(`${local} 截止`);
        }
        expect(plain(expiry.text)).toBe(`${expiry.date}（${cutoff}）`);
      }),
    );
  });

  it("formats fixed-offset zones with the offset applied to 00:00 UTC", async () => {
    await fc.assert(
      fc.property(calendarDay(1971, 2100), fc.integer({ min: -12, max: 14 }), (day, hoursEast) => {
        /* Etc/GMT 的正負號與一般說法相反：Etc/GMT-8 是 UTC+8；IANA 只有 Etc/GMT+12～Etc/GMT-14 */
        process.env.TZ = hoursEast === 0 ? "Etc/GMT" : `Etc/GMT${hoursEast > 0 ? "-" : "+"}${Math.abs(hoursEast)}`;
        const cutoff = plain(formatExpiryDate(isoDay(day)).cutoff);
        const hour = pad(((hoursEast % 24) + 24) % 24);
        if (hoursEast < 0) expect(cutoff).toMatch(new RegExp(`^\\d{2}/\\d{2} ${hour}:00 截止$`));
        else expect(cutoff).toBe(`${hour}:00 截止`);
      }),
    );
  });

  it("gives the same text for a timestamp, a Date and its ISO string", async () => {
    await fc.assert(
      fc.property(
        fc.integer({ min: -8.64e15, max: 8.64e15 }),
        fc.constantFrom(...TIME_ZONES),
        (ms, tz) => {
          process.env.TZ = tz;
          const date = new Date(ms);
          for (const format of [formatDate, formatDateTime, formatShortDateTime, formatMonthDay, formatTime]) {
            expect(format(date)).toBe(format(ms));
            expect(format(date.toISOString())).toBe(format(ms));
          }
        },
      ),
      { numRuns: 60 },
    );
  });

  it("never throws and returns the fallback for empty or invalid values", async () => {
    const value = fc.oneof(
      fc.string({ unit: "binary", maxLength: 30 }),
      fc.double(),
      fc.constant(null),
      fc.constant(undefined),
      fc.constant(new Date(Number.NaN)),
      fc.date({ noInvalidDate: false }),
    );
    await fc.assert(
      fc.property(value, (input) => {
        /* 純日期字串另有規則（上面檢查過），這裡只認一般的無效值 */
        const dateOnly = typeof input === "string" && /^\d{4}-\d{2}-\d{2}$/.test(input);
        const invalid = input == null || input === ""
          || (!dateOnly && Number.isNaN(new Date(input).getTime()));
        for (const format of [formatDate, formatDateTime, formatShortDateTime, formatMonthDay, formatTime]) {
          const out = format(input, "FALLBACK");
          expect(typeof out).toBe("string");
          if (invalid) expect(out).toBe("FALLBACK");
        }
        const expiry = formatExpiryDate(input);
        expect(expiry === null || typeof expiry.date === "string").toBe(true);
        if (invalid) expect(expiry).toBeNull();
      }),
    );
  });
});
