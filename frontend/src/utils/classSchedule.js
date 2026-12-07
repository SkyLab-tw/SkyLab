import i18n from "../i18n";
import { joinList } from "./joinList";

/*
 * 班級課表在畫面上的說法，老師與學生的頁面共用：
 * 「每週二 13:10–16:00、週四 09:10–12:00」與課次的「第 3 週 · 週二」。
 * 星期一律是後端的編號（週一 = 0）。
 */

function text(key, params) {
  return i18n.t(`ClassSchedule.${key}`, { ns: "common", ...params });
}

/** "13:10:00" → "13:10" */
export function clockLabel(value) {
  return String(value ?? "").slice(0, 5);
}

function slotStart(slot) {
  return clockLabel(slot.start_time ?? slot.startTime);
}

function slotEnd(slot) {
  return clockLabel(slot.end_time ?? slot.endTime);
}

/** 「週二」這種短的星期名稱 */
export function weekdayShort(weekday) {
  return text(`weekdayShort${Number(weekday)}`);
}

/**
 * 班級每週的上課時段，每個時段一句：["每週二 13:10–16:00", "週四 09:10–12:00"]。
 * 後端回來的（snake_case）與表單裡還沒存的（camelCase）都收，依星期、上課時間排。
 * 位置窄的地方用 compact，只寫上課時間：「每週二 13:10」。
 */
export function scheduleLines(slots, { compact = false } = {}) {
  const ordered = [...(slots ?? [])].sort(
    (a, b) => Number(a.weekday) - Number(b.weekday) || slotStart(a).localeCompare(slotStart(b)),
  );
  return ordered.map((slot, index) =>
    text(`${index === 0 ? "slotFirst" : "slotNext"}${compact ? "Compact" : ""}`, {
      weekday: weekdayShort(slot.weekday),
      start: slotStart(slot),
      end: slotEnd(slot),
    }),
  );
}

/**
 * 班級每週的上課時段，一句話：一個時段「每週二 13:10–16:00」，
 * 好幾個「每週二 13:10–16:00、週四 09:10–12:00」。
 */
export function describeSchedule(slots, options) {
  return joinList(scheduleLines(slots, options));
}

const MEETING_KEYS = {
  week: "meetingWeek",
  weekday: "meetingWeekday",
  weekday_time: "meetingWeekdayTime",
};

/**
 * 一個課次的名稱。要寫到多細由後端決定（label_detail）：一週一次只要「第 3 週」，
 * 一週好幾次加星期「第 3 週 · 週二」，同一天兩段再加時間「第 3 週 · 週二 13:10」。
 */
export function meetingLabel(meeting) {
  return text(MEETING_KEYS[meeting.label_detail] ?? MEETING_KEYS.week, {
    week: meeting.week_number ?? meeting.week,
    weekday: meeting.weekday == null ? "" : weekdayShort(meeting.weekday),
    time: clockLabel(meeting.start_time),
  });
}

/** 課次的先後：上課日、同一天看上課時間；沒有日期的看第幾週 */
export function compareMeetings(a, b) {
  return (
    String(a.session_date ?? "").localeCompare(String(b.session_date ?? "")) ||
    clockLabel(a.start_time).localeCompare(clockLabel(b.start_time)) ||
    (a.week_number ?? 0) - (b.week_number ?? 0)
  );
}

/**
 * 「目前」是哪一個課次（班級總覽、學生的課程頁共用）。weeks 依上課日、上課時間排好；today（YYYY-MM-DD）與
 * clock（HH:MM）都是班級時區的現在。
 * 上課日當天整天都是當天的課（上課前也是）；一天有兩段時，下一段開始了才換過去。
 * 不是上課日就停在最近上過的那一次；還沒開課是第一次；沒有課次回 null。
 */
export function currentMeeting(weeks, today, clock) {
  const todays = weeks.filter((week) => week.session_date === today);
  if (todays.length) {
    return [...todays].reverse().find((week) => clockLabel(week.start_time) <= clock) ?? todays[0];
  }
  return [...weeks].reverse().find((week) => week.session_date < today)
    ?? weeks.find((week) => week.session_date > today)
    ?? null;
}

/**
 * 數課次時說「N 週」還是「N 次上課」。一週一次的班級每個課次就是一週，照舊說週；
 * 一週上好幾次時課次數比週數多，要說次。看課次的 label_detail（後端依班級有幾個時段決定）。
 */
export function countedInWeeks(meetings) {
  return (meetings ?? []).every((meeting) => (meeting.label_detail ?? "week") === "week");
}
