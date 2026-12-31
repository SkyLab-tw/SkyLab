/* 課程、課表與作業發布日都以班級時區的日曆日為準；儀表板各頁共用這一個換算。
   時區預設 Asia/Taipei（班級 API 沒回傳時區時用），有值時用班級自己的時區。 */

const dateFormatters = new Map();
const clockFormatters = new Map();

function dateFormatter(timeZone) {
  let formatter = dateFormatters.get(timeZone);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat("en", {
      timeZone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    });
    dateFormatters.set(timeZone, formatter);
  }
  return formatter;
}

function clockFormatter(timeZone) {
  let formatter = clockFormatters.get(timeZone);
  if (!formatter) {
    formatter = new Intl.DateTimeFormat("en-GB", {
      timeZone,
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    });
    clockFormatters.set(timeZone, formatter);
  }
  return formatter;
}

/** 取指定時區（預設台北）的 YYYY-MM-DD（value 可為 Date 或 timestamp）。 */
export function taipeiDateKey(value, timeZone = "Asia/Taipei") {
  const parts = dateFormatter(timeZone || "Asia/Taipei").formatToParts(value);
  const values = Object.fromEntries(parts.map((part) => [part.type, part.value]));
  return `${values.year}-${values.month}-${values.day}`;
}

/** 取指定時區（預設台北）的 HH:MM（24 小時制；value 可為 Date 或 timestamp）。 */
export function taipeiClock(value, timeZone = "Asia/Taipei") {
  return clockFormatter(timeZone || "Asia/Taipei").format(value);
}
